#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["tomli"]
# ///
"""Resolve packages from packages.toml.

Two kinds of artifacts are supported:

  --kind mods (default)
    Fabric mods that run on the subservers. Pulls version metadata from
    Modrinth / GitHub Releases, intersects the supported MC versions across
    the *required* mods, picks the newest MC, and prints a JSON document to
    stdout. Optional mods do not constrain the MC choice and fall back to
    the newest patch <= target.

  --kind plugins
    Velocity proxy plugins. Each plugin is resolved independently to its
    newest release; there is no MC version intersection.

Usage:
    python3 scripts/resolve-packages.py                    # mods, auto-pick MC
    python3 scripts/resolve-packages.py --mc 26.1.1        # mods, pin MC
    python3 scripts/resolve-packages.py --no-hash          # skip sha512
    python3 scripts/resolve-packages.py --kind plugins     # velocity plugins
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import http.client
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import tomllib as tomli
except ModuleNotFoundError:
    import tomli

UA = "minecraft-server-resolve-packages/1.0"
DEFAULT_REGISTRY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "packages.toml")

# Loaded from packages.toml at startup; see that file for the schema.
LOADER: str = "fabric"
MODS: list[dict] = []
PLUGINS: list[dict] = []
MCDR_PLUGINS: list[dict] = []


def load_registry(path: str) -> None:
    global LOADER, MODS, PLUGINS, MCDR_PLUGINS
    with open(path, "rb") as fh:
        data = tomli.load(fh)
    LOADER = data.get("loader", "fabric")
    MODS = list(data.get("mods", []))
    PLUGINS = list(data.get("plugins", []))
    MCDR_PLUGINS = list(data.get("mcdr_plugins", []))


# ---------- helpers ----------
def log(msg: str) -> None:
    print(msg, file=sys.stderr)


RETRYABLE_ERRORS = (
    TimeoutError,
    ConnectionError,
    urllib.error.URLError,
    http.client.HTTPException,
)
HTTP_ATTEMPTS = 5
MAX_RATE_LIMIT_DELAY = 60
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_UNSTABLE_TAG_SNIPPETS = ("beta", "alpha", "rc", "snapshot")


def _get_header(headers, name: str) -> str | None:
    if not headers:
        return None
    target = name.lower()
    if hasattr(headers, "items"):
        for k, v in headers.items():
            if k.lower() == target:
                return str(v)
    return None


def _is_github_rate_limit(error: urllib.error.HTTPError) -> bool:
    if error.code != 403:
        return False
    remaining = _get_header(error.headers, "X-RateLimit-Remaining")
    if remaining is not None and remaining.strip() == "0":
        return True
    retry_after = _get_header(error.headers, "Retry-After")
    if retry_after is not None and retry_after.strip():
        return True
    return False


def _retry_delay(error: Exception, attempt: int) -> float:
    default_delay = 2 ** (attempt + 1)
    if not isinstance(error, urllib.error.HTTPError):
        return default_delay
    retry_after = _get_header(error.headers, "Retry-After")
    if retry_after is not None:
        try:
            secs = float(retry_after.strip())
            if secs > 0:
                return min(secs, MAX_RATE_LIMIT_DELAY)
        except ValueError:
            pass
    reset = _get_header(error.headers, "X-RateLimit-Reset")
    if reset is not None and (error.code == 429 or _is_github_rate_limit(error)):
        try:
            wait = float(reset.strip()) - time.time()
            if wait > 0:
                return min(max(1.0, wait), MAX_RATE_LIMIT_DELAY)
        except ValueError:
            pass
    return default_delay


def _retry_http(label: str, fn, attempts: int = HTTP_ATTEMPTS):
    for attempt in range(attempts):
        try:
            return fn()
        except RETRYABLE_ERRORS as error:
            if (
                isinstance(error, urllib.error.HTTPError)
                and error.code not in (408, 429)
                and not _is_github_rate_limit(error)
                and error.code < 500
            ):
                raise
            if attempt == attempts - 1:
                raise
            delay = _retry_delay(error, attempt)
            if isinstance(error, urllib.error.HTTPError):
                error.close()
            log(f"[retry] {label} failed ({error}), retrying in {delay}s")
            time.sleep(delay)


def _validate_https_url(url: object) -> str:
    if not isinstance(url, str) or not url or any(c in url for c in ("\r", "\n", "\x00")):
        raise ValueError(f"invalid download url: {url!r}")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(f"download url must use https://: {url!r}")
    return url


def _validate_filename(filename: object) -> str:
    if not isinstance(filename, str) or not filename or filename in (".", ".."):
        raise ValueError(f"invalid package filename: {filename!r}")
    if "\x00" in filename or "/" in filename or "\\" in filename:
        raise ValueError(f"invalid package filename: {filename!r}")
    if os.path.isabs(filename) or os.path.basename(filename) != filename:
        raise ValueError(f"invalid package filename: {filename!r}")
    if len(filename) >= 2 and filename[1] == ":" and filename[0].isalpha():
        raise ValueError(f"invalid package filename: {filename!r}")
    return filename


def _extract_github_sha256(asset: dict) -> str | None:
    digest = asset.get("digest")
    if not isinstance(digest, str):
        return None
    digest = digest.strip()
    if not digest:
        return None
    prefix, sep, value = digest.partition(":")
    if sep != ":" or prefix.lower() != "sha256":
        return None
    value = value.strip().lower()
    if not _SHA256_RE.fullmatch(value):
        raise ValueError(f"invalid sha256 digest for GitHub asset {asset.get('name')!r}: {digest!r}")
    return value


def _is_stable_github_release(release: dict, *, allow_prerelease: bool = False) -> bool:
    if release.get("draft"):
        return False
    if allow_prerelease:
        return True
    if release.get("prerelease"):
        return False
    tag = (release.get("tag_name") or "").lower()
    if any(s in tag for s in _UNSTABLE_TAG_SNIPPETS):
        return False
    return True


def http_get_json(url: str):
    headers = {"User-Agent": UA, "Accept": "application/json"}
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() == "https" and (parsed.hostname or "").lower() == "api.github.com":
        token = (os.environ.get("GITHUB_TOKEN") or "").strip() or (os.environ.get("GH_TOKEN") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)

    def _fetch():
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)

    return _retry_http(url, _fetch)


def parse_mc(v: str):
    parts = []
    for p in v.split("."):
        try:
            parts.append((0, int(p)))
        except ValueError:
            parts.append((1, p))
    return tuple(parts)


_BAD_SNIPPETS = ("snapshot", "pre", "-rc", "beta", "alpha")


def is_release_mc(v: str) -> bool:
    if not v:
        return False
    lv = v.lower()
    if any(s in lv for s in _BAD_SNIPPETS):
        return False
    # Snapshots like "24w03a"
    if re.match(r"^\d+w\d+[a-z]?$", lv):
        return False
    return True


def stream_sha512(url: str) -> str:
    url = _validate_https_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": UA})

    def _fetch() -> str:
        h = hashlib.sha512()
        with urllib.request.urlopen(req, timeout=120) as resp:
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()

    return _retry_http(url, _fetch)


# ---------- per-source fetchers ----------
def fetch_modrinth(project: str, loader: str | None = None) -> dict:
    """Return mc_version -> record dict (filename, url, sha512, version, _date)."""
    use_loader = loader if loader is not None else LOADER
    url = f'https://api.modrinth.com/v2/project/{project}/version?loaders=%5B%22{use_loader}%22%5D'
    versions = http_get_json(url)
    out: dict = {}
    for v in versions:
        if v.get("version_type") not in ("release", "beta"):
            continue
        files = v.get("files") or []
        primary = next((f for f in files if f.get("primary")), files[0] if files else None)
        if not primary:
            continue
        rec = {
            "filename": primary["filename"],
            "url": primary["url"],
            "sha512": primary["hashes"]["sha512"],
            "version": v["version_number"],
            "_date": v["date_published"],
        }
        for gv in v.get("game_versions", []):
            cur = out.get(gv)
            if not cur or rec["_date"] > cur["_date"]:
                out[gv] = rec
    return out


def fetch_fabric_loader(mc_version: str) -> str:
    """Return the latest stable Fabric Loader version that supports MC `mc_version`."""
    data = http_get_json(f"https://meta.fabricmc.net/v2/versions/loader/{mc_version}")
    stable = [d["loader"]["version"] for d in data if d["loader"].get("stable")]
    if not stable:
        # Fall back to whatever is newest if no loader is marked stable yet.
        stable = [d["loader"]["version"] for d in data]
    if not stable:
        raise SystemExit(f"no Fabric loader available for MC {mc_version}")
    return stable[0]  # API returns newest first


def fetch_fabric_installer() -> str:
    """Return the latest stable Fabric Installer version."""
    data = http_get_json("https://meta.fabricmc.net/v2/versions/installer")
    stable = [d["version"] for d in data if d.get("stable")]
    if not stable:
        stable = [d["version"] for d in data]
    if not stable:
        raise SystemExit("no Fabric installer versions returned")
    return stable[0]


def fetch_github(mod: dict) -> dict:
    repo = mod["repo"]
    pat = re.compile(mod["asset_re"])
    url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
    releases = http_get_json(url)
    out: dict = {}
    for r in releases:
        if not _is_stable_github_release(r):
            continue
        tag = r.get("tag_name", "")
        for a in r.get("assets", []):
            m = pat.match(a["name"])
            if not m:
                continue
            mc = m.groupdict().get("mc") or ""
            rec = {
                "filename": a["name"],
                "url": a["browser_download_url"],
                "sha512": None,  # filled later via stream_sha512 if needed
                "version": tag,
                "_date": r.get("published_at") or "",
            }
            sha256 = _extract_github_sha256(a)
            if sha256:
                rec["_sha256"] = sha256
            cur = out.get(mc)
            if not cur or rec["_date"] > cur["_date"]:
                out[mc] = rec
    return out


# ---------- core resolve ----------
def _fetch_one(mod: dict) -> tuple[str, dict]:
    name = mod["name"]
    log(f"[{name}] fetching ({mod['source']})")
    if mod["source"] == "modrinth":
        return name, fetch_modrinth(mod["project"])
    if mod["source"] == "github_release":
        return name, fetch_github(mod)
    raise ValueError(mod["source"])


def fetch_modrinth_latest(project: str, loader: str) -> dict:
    """Return the newest version record (filename/url/sha512/version) for `project`
    on `loader`, regardless of MC version.

    Prefers `release` channel; falls back to `beta` if no release exists (some
    upstream projects, e.g. Geyser, only tag betas on Modrinth even for
    production builds).
    """
    url = f'https://api.modrinth.com/v2/project/{project}/version?loaders=%5B%22{loader}%22%5D'
    versions = http_get_json(url)

    def _pick(channel: str):
        best = None
        for v in versions:
            if v.get("version_type") != channel:
                continue
            files = v.get("files") or []
            primary = next((f for f in files if f.get("primary")), files[0] if files else None)
            if not primary:
                continue
            if best is None or v["date_published"] > best["_date"]:
                best = {
                    "filename": primary["filename"],
                    "url":      primary["url"],
                    "sha512":   primary["hashes"]["sha512"],
                    "version":  v["version_number"],
                    "_date":    v["date_published"],
                }
        return best

    best = _pick("release") or _pick("beta")
    if best is None:
        raise SystemExit(f"no version for modrinth project {project!r} on loader {loader!r}")
    return best


def fetch_geysermc(project: str, artifact: str = "velocity") -> dict:
    """Fetch the latest build of a GeyserMC project (Geyser, Floodgate, ...)
    from download.geysermc.org. The `artifact` selects the loader-specific
    download (e.g. `velocity`, `paper`, `bungeecord`).
    """
    base = f"https://download.geysermc.org/v2/projects/{project}"
    proj = http_get_json(base)
    version = proj["versions"][-1]
    build_info = http_get_json(f"{base}/versions/{version}/builds/latest")
    build = build_info["build"]
    downloads = build_info.get("downloads") or {}
    if artifact not in downloads:
        raise SystemExit(
            f"geysermc project {project!r} has no {artifact!r} artifact "
            f"(available: {sorted(downloads)})"
        )
    name = downloads[artifact]["name"]
    sha256 = downloads[artifact].get("sha256")  # API returns sha256, not sha512
    if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256.strip()):
        raise RuntimeError(
            f"geysermc project {project!r} artifact {artifact!r} missing valid sha256: {sha256!r}"
        )
    sha256 = sha256.strip().lower()
    url = f"{base}/versions/{version}/builds/{build}/downloads/{artifact}"
    return {
        "filename": name,
        "url":      url,
        # sha512 will be filled at download time; the upstream-provided sha256
        # is not stored, but the downloader still validates by recomputing.
        "sha512":   None,
        "version":  f"{version}-b{build}",
        "_sha256":  sha256,
    }


def resolve_plugins() -> dict:
    """Resolve every [[plugins]] entry to its latest Velocity release.
    Returns a lock-shaped dict: {"loader": "velocity", "plugins": [...]}.
    """
    if not PLUGINS:
        raise SystemExit("no [[plugins]] configured")
    out: list[dict] = []
    def _one(p: dict) -> dict:
        log(f"[{p['name']}] fetching ({p['source']}, velocity)")
        if p["source"] == "modrinth":
            r = fetch_modrinth_latest(p["project"], loader="velocity")
        elif p["source"] == "github_release":
            vmap = fetch_github(p)
            if not vmap:
                raise SystemExit(f"no github asset for {p['name']}")
            # Pick newest by published date across all matched MC keys.
            r = max(vmap.values(), key=lambda x: x["_date"])
        elif p["source"] == "geysermc":
            r = fetch_geysermc(p["project"], artifact=p.get("artifact", "velocity"))
        else:
            raise ValueError(p["source"])
        entry = {
            "name":     p["name"],
            "filename": r["filename"],
            "url":      r["url"],
            "sha512":   r["sha512"],
            "version":  r["version"],
        }
        if r.get("_sha256"):
            entry["_sha256"] = r["_sha256"]
        return entry
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        out = list(ex.map(_one, PLUGINS))
    return {"loader": "velocity", "plugins": out}


def resolve_mcdr_plugins() -> dict:
    """Resolve MCDR from PyPI and plugins from their configured release sources.
    Returns a lock-shaped dict: {"mcdr_version": "...", "mcdr_plugins": [...]}.
    """
    if not MCDR_PLUGINS:
        raise SystemExit("no [[mcdr_plugins]] configured")
    def _one(p: dict) -> dict:
        log(f"[{p['name']}] fetching ({p['source']}, mcdr)")
        if p["source"] == "github_release":
            repo = p["repo"]
            pat = re.compile(p["asset_re"])
            pinned = bool(p.get("tag"))
            if pinned:
                tag = urllib.parse.quote(p["tag"], safe="")
                releases = [http_get_json(f"https://api.github.com/repos/{repo}/releases/tags/{tag}")]
            else:
                releases = http_get_json(f"https://api.github.com/repos/{repo}/releases?per_page=30")
            best = None
            for r in releases:
                if not _is_stable_github_release(r, allow_prerelease=pinned):
                    continue
                published_at = r.get("published_at") or ""
                for a in r.get("assets", []):
                    if not pat.match(a["name"]):
                        continue
                    cand = {
                        "name":     p["name"],
                        "filename": a["name"],
                        "url":      a["browser_download_url"],
                        "sha512":   None,
                        "version":  r["tag_name"],
                        "_date":    published_at,
                    }
                    sha256 = _extract_github_sha256(a)
                    if sha256:
                        cand["_sha256"] = sha256
                    if best is None or cand["_date"] > best["_date"]:
                        best = cand
            if best is None:
                raise SystemExit(f"no matching asset for mcdr plugin {p['name']}")
            best.pop("_date", None)
            return best
        elif p["source"] == "modrinth":
            r = fetch_modrinth_latest(p["project"], loader="mcdreforged")
            return {
                "name":     p["name"],
                "filename": r["filename"],
                "url":      r["url"],
                "sha512":   r["sha512"],
                "version":  r["version"],
            }
        else:
            raise ValueError(p["source"])
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        out = list(ex.map(_one, MCDR_PLUGINS))
    mcdr_version = http_get_json('https://pypi.org/pypi/mcdreforged/json')['info']['version']
    log(f'[mcdreforged] resolved {mcdr_version}')
    return {"mcdr_version": mcdr_version, "mcdr_plugins": out}


def collect(workers: int = 8) -> tuple[dict, set]:
    per_mod: dict = {}
    optional: set = {m["name"] for m in MODS if m.get("optional")}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for name, vmap in ex.map(_fetch_one, MODS):
            per_mod[name] = vmap
    return per_mod, optional


def expand_fuzzy(per_mod: dict) -> None:
    """For mods marked fuzzy=True, copy their X.Y record to every X.Y.* MC seen elsewhere."""
    all_mcs = {mc for vmap in per_mod.values() for mc in vmap if is_release_mc(mc)}
    for mod in MODS:
        if not mod.get("fuzzy"):
            continue
        vmap = per_mod[mod["name"]]
        additions = {}
        for mc, rec in list(vmap.items()):
            for cand in all_mcs:
                if cand == mc or not cand.startswith(mc + "."):
                    continue
                if cand not in vmap:
                    additions[cand] = rec
        vmap.update(additions)


def pick_mc(per_mod: dict, optional: set, pin: str | None) -> str:
    required_sets = []
    for mod in MODS:
        if mod["name"] in optional:
            continue
        mcs = {mc for mc in per_mod[mod["name"]] if is_release_mc(mc)}
        required_sets.append((mod["name"], mcs))
    if not required_sets:
        raise SystemExit("no required mods configured")
    common = set.intersection(*(s for _, s in required_sets))
    if pin:
        if pin not in common:
            log("ERROR: pinned MC not supported by all required mods")
            for n, s in required_sets:
                if pin not in s:
                    log(f"  missing in: {n} (has: {sorted(s, key=parse_mc)[-5:]})")
            raise SystemExit(2)
        return pin
    if not common:
        log("ERROR: no MC version satisfies all required mods")
        for n, s in required_sets:
            log(f"  {n}: {sorted(s, key=parse_mc)[-6:] or '(none)'}")
        raise SystemExit(1)
    return max(common, key=parse_mc)


def build_lock(per_mod: dict, optional: set, target_mc: str, fill_hash: bool) -> dict:
    mods_out = []
    for mod in MODS:
        name = mod["name"]
        vmap = per_mod[name]
        if target_mc in vmap:
            r = vmap[target_mc]
        elif name in optional:
            cand = [mc for mc in vmap if is_release_mc(mc) and parse_mc(mc) <= parse_mc(target_mc)]
            if not cand:
                log(f"  [optional skip] {name}: no version <= {target_mc}")
                continue
            best = max(cand, key=parse_mc)
            r = vmap[best]
            log(f"  [optional fallback] {name}: {best} jar -> running on {target_mc}")
        else:
            raise RuntimeError(f"required mod {name} has no record for {target_mc}")

        if fill_hash and r["sha512"] is None:
            log(f"  [hash] downloading {r['filename']} to compute sha512 …")
            r = dict(r)
            r["sha512"] = stream_sha512(r["url"])

        entry = {
            "name":     name,
            "filename": r["filename"],
            "url":      r["url"],
            "sha512":   r["sha512"],
            "version":  r["version"],
        }
        if r.get("_sha256"):
            entry["_sha256"] = r["_sha256"]
        mods_out.append(entry)
    return {
        "mc_version": target_mc,
        "loader":     LOADER,
        "mods":       mods_out,
    }


def _public_lock(lock: dict, key: str) -> dict:
    """Return a copy of `lock` with internal (`_`-prefixed) entry fields stripped."""
    out = dict(lock)
    out[key] = [
        {k: v for k, v in entry.items() if not k.startswith("_")}
        for entry in lock[key]
    ]
    return out


def _download_one(entry: dict, out_dir: str) -> dict:
    """Download a single jar, verify sha512/_sha256, and return public entry."""
    filename = _validate_filename(entry.get("filename"))
    url = _validate_https_url(entry.get("url"))
    out_root = os.path.realpath(out_dir)
    target = os.path.join(out_root, filename)
    resolved_target = os.path.realpath(target)
    if os.path.commonpath([out_root, resolved_target]) != out_root or os.path.dirname(resolved_target) != out_root:
        raise ValueError(f"resolved target path escapes out_dir: {filename!r}")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    expected_sha256 = entry.get("_sha256")

    def _fetch() -> tuple[str, str, str | None]:
        h512 = hashlib.sha512()
        h256 = hashlib.sha256() if expected_sha256 else None
        fd, tmp = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=out_root)
        try:
            with os.fdopen(fd, "wb") as fh:
                with urllib.request.urlopen(req, timeout=180) as resp:
                    while True:
                        chunk = resp.read(1 << 16)
                        if not chunk:
                            break
                        h512.update(chunk)
                        if h256 is not None:
                            h256.update(chunk)
                        fh.write(chunk)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        return tmp, h512.hexdigest(), (h256.hexdigest() if h256 is not None else None)

    tmp, digest, digest_sha256 = _retry_http(filename, _fetch)
    try:
        expected = entry.get("sha512")
        if expected and expected != digest:
            raise RuntimeError(f"sha512 mismatch for {filename}: expected {expected} got {digest}")
        if expected_sha256 and expected_sha256.lower() != digest_sha256:
            raise RuntimeError(
                f"sha256 mismatch for {filename}: expected {expected_sha256} got {digest_sha256}"
            )
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    log(f"  [ok] {filename} ({os.path.getsize(target)} bytes)")
    out = {k: v for k, v in entry.items() if not k.startswith("_")}
    out["sha512"] = digest
    return out


def download_all(lock: dict, out_dir: str, workers: int = 6, key: str = "mods") -> dict:
    seen_filenames: set[str] = set()
    for entry in lock[key]:
        fname = _validate_filename(entry.get("filename"))
        _validate_https_url(entry.get("url"))
        if fname in seen_filenames:
            raise ValueError(f"duplicate filename in {key}: {fname!r}")
        seen_filenames.add(fname)
    os.makedirs(out_dir, exist_ok=True)
    log(f"downloading {len(lock[key])} jars -> {out_dir}")
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(lambda e: _download_one(e, out_dir), lock[key]))
    lock = dict(lock)
    lock[key] = results
    return lock


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", choices=("mods", "plugins", "mcdr_plugins"), default="mods",
                    help="which package set to resolve (default: mods)")
    ap.add_argument("--mc", help="(mods) pin a specific MC version instead of auto-picking")
    ap.add_argument("--no-hash", action="store_true",
                    help="skip streaming GitHub-sourced jars to compute sha512 "
                         "(ignored when --download is set)")
    ap.add_argument("--download", metavar="DIR",
                    help="download all resolved jars into DIR (parallel); also fills sha512")
    ap.add_argument("--workers", type=int, default=8, help="parallel HTTP workers (default 8)")
    ap.add_argument("--registry", default=DEFAULT_REGISTRY,
                    help="path to packages.toml registry (default: ../packages.toml)")
    args = ap.parse_args()

    load_registry(args.registry)

    if args.kind == "plugins":
        lock = resolve_plugins()
        if args.download:
            lock = download_all(lock, args.download, workers=args.workers, key="plugins")
        json.dump(_public_lock(lock, "plugins"), sys.stdout, indent=2, ensure_ascii=False)
        print()
        return

    if args.kind == "mcdr_plugins":
        lock = resolve_mcdr_plugins()
        if args.download:
            lock = download_all(lock, args.download, workers=args.workers, key="mcdr_plugins")
        json.dump(_public_lock(lock, "mcdr_plugins"), sys.stdout, indent=2, ensure_ascii=False)
        print()
        return

    if not MODS:
        raise SystemExit("no [[mods]] configured")
    per_mod, optional = collect(workers=args.workers)
    expand_fuzzy(per_mod)
    target_mc = pick_mc(per_mod, optional, args.mc)
    log(f"=> resolved MC: {target_mc}")
    log(f"=> resolving Fabric loader / installer for MC {target_mc}")
    loader_v    = fetch_fabric_loader(target_mc)
    installer_v = fetch_fabric_installer()
    log(f"=> Fabric loader: {loader_v}, installer: {installer_v}")
    fill_hash = (not args.no_hash) and (args.download is None)
    lock = build_lock(per_mod, optional, target_mc, fill_hash=fill_hash)
    lock["fabric_loader_version"]    = loader_v
    lock["fabric_installer_version"] = installer_v
    if args.download:
        lock = download_all(lock, args.download, workers=args.workers, key="mods")
    json.dump(_public_lock(lock, "mods"), sys.stdout, indent=2, ensure_ascii=False)
    print()


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        log(f"HTTP error: {e.code} {e.reason} on {e.url}")
        sys.exit(3)
