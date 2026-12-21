FROM azul/zulu-openjdk:25-jre-headless AS system

ENV DEBIAN_FRONTEND=noninteractive

ARG TARGETARCH
# Reuse apt downloads across builds (BuildKit cache mounts).
RUN rm -f /etc/apt/apt.conf.d/docker-clean
RUN --mount=type=cache,id=apt-cache-${TARGETARCH},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lib-${TARGETARCH},target=/var/lib/apt,sharing=locked \
    set -eux; \
    for attempt in 1 2 3; do \
      if apt-get -o Acquire::Retries=3 -o Acquire::http::No-Cache=true -o Acquire::https::No-Cache=true update \
        && apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
          curl jq gettext-base ca-certificates tini \
          python3 python3-tomli; then \
        break; \
      fi; \
      if [ "$attempt" -eq 3 ]; then exit 1; fi; \
      rm -rf /var/lib/apt/lists/*; \
      sleep $((attempt * 5)); \
    done

# Architecture-independent artifact fetchers run once on the builder's native platform.
FROM --platform=$BUILDPLATFORM azul/zulu-openjdk:25-jre-headless AS builder

ENV DEBIAN_FRONTEND=noninteractive

ARG BUILDARCH
RUN rm -f /etc/apt/apt.conf.d/docker-clean
RUN --mount=type=cache,id=apt-cache-${BUILDARCH},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lib-${BUILDARCH},target=/var/lib/apt,sharing=locked \
    set -eux; \
    for attempt in 1 2 3; do \
      if apt-get -o Acquire::Retries=3 -o Acquire::http::No-Cache=true -o Acquire::https::No-Cache=true update \
        && apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
          curl jq gettext-base ca-certificates tini \
          python3 python3-tomli; then \
        break; \
      fi; \
      if [ "$attempt" -eq 3 ]; then exit 1; fi; \
      rm -rf /var/lib/apt/lists/*; \
      sleep $((attempt * 5)); \
    done

FROM builder AS velocity
ARG PACKAGE_REFRESH=manual

# Resolve the latest Velocity version + build from the PaperMC v3 ("fill") API
# at build time, so :latest images always carry the newest proxy. The v2 API
# is frozen and missing newer release lines (e.g. 3.5.0-SNAPSHOT).
# Done in python rather than curl/jq because the API ships gzipped / brotli
# responses and basic curl doesn't always decode them in the build sandbox.
RUN python3 - <<'PY'
import gzip, hashlib, http.client, json, os, re, sys, time, urllib.error, urllib.request
UA = "minecraft-server/1.0 (https://github.com/abwuge/minecraft-server)"
RETRYABLE = (TimeoutError, ConnectionError, urllib.error.URLError, http.client.HTTPException)
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

def retry(label, fn, attempts=5):
    for attempt in range(attempts):
        try:
            return fn()
        except RETRYABLE as error:
            if isinstance(error, urllib.error.HTTPError) and error.code not in (408, 429) and error.code < 500:
                raise
            if attempt == attempts - 1:
                raise
            if isinstance(error, urllib.error.HTTPError):
                error.close()
            delay = 2 ** (attempt + 1)
            print(f"{label} failed ({error}), retrying in {delay}s", file=sys.stderr)
            time.sleep(delay)

def version_key(v):
    main, _, suffix = v.partition("-")
    parts = []
    for p in main.split("."):
        m = re.match(r"^(\d+)(.*)$", p)
        if m:
            parts.append((1, int(m.group(1)), 1 if not m.group(2) else 0, m.group(2)))
        else:
            parts.append((0, 0, 0, p))
    return (tuple(parts), 1 if not suffix else 0, suffix)

def get(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/json",
        "Accept-Encoding": "identity",
    })
    def _fetch():
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                data = gzip.decompress(data)
            return json.loads(data)
    return retry(f"PaperMC request {url}", _fetch)

meta = get("https://fill.papermc.io/v3/projects/velocity")
group = max(meta["versions"].keys(), key=version_key)
version = meta["versions"][group][0]               # newest in that line, snapshots first
builds = get(f"https://fill.papermc.io/v3/projects/velocity/versions/{version}/builds")
b = builds[0]
dl = b["downloads"]["server:default"]
print(f"resolved {version} build {b['id']} -> {dl['name']}", file=sys.stderr)

def download_jar():
    expected = (dl.get("checksums") or {}).get("sha256")
    if not isinstance(expected, str) or not SHA256_RE.fullmatch(expected.strip()):
        raise RuntimeError(f"missing or invalid sha256 checksum for {dl['name']}: {expected!r}")
    expected = expected.strip().lower()
    tmp = "/opt/velocity.jar.tmp"
    h = hashlib.sha256()
    req = urllib.request.Request(dl["url"], headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=180) as r, open(tmp, "wb") as f:
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                h.update(chunk)
                f.write(chunk)
        if h.hexdigest() != expected:
            raise RuntimeError(f"sha256 mismatch for {dl['name']}: expected {expected} got {h.hexdigest()}")
        os.replace(tmp, "/opt/velocity.jar")
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise

retry(f"PaperMC download {dl['name']}", download_jar)
with open("/opt/velocity.version", "w") as f:
    f.write(f"{version} build {b['id']} ({dl['name']})\n")
PY
RUN touch -d @0 /opt/velocity.jar /opt/velocity.version

# Resolve and bake the latest Velocity plugins listed in packages.toml.
FROM builder AS plugins
ARG PACKAGE_REFRESH=manual
COPY scripts/resolve-packages.py /opt/proxy/resolve-packages.py
COPY packages.toml                /opt/proxy/packages.toml
RUN set -eux; \
    mkdir -p /opt/proxy/plugins; \
    /usr/bin/python3 /opt/proxy/resolve-packages.py \
        --kind plugins \
        --registry /opt/proxy/packages.toml \
        --download /opt/proxy/plugins \
        > /opt/proxy/plugins.resolved.json
RUN find /opt/proxy -exec touch -h -d @0 {} +

FROM system
WORKDIR /data
COPY --link --from=velocity /opt/velocity.jar /opt/velocity.version /opt/
COPY --link --from=plugins /opt/proxy/plugins /opt/proxy/plugins
COPY --link --from=plugins /opt/proxy/plugins.resolved.json /opt/proxy/plugins.resolved.json
COPY --link scripts/resolve-packages.py /opt/proxy/resolve-packages.py
COPY --link packages.toml /opt/proxy/packages.toml
COPY --link config/proxy /opt/proxy/templates
COPY --link scripts/mcnet-runtime.py /opt/mcnet/runtime.py
COPY --link config/windows-timezones.json /opt/mcnet/windows-timezones.json
COPY --link config/UNICODE-LICENSE.txt /opt/mcnet/UNICODE-LICENSE.txt
COPY --link --chmod=755 proxy/entrypoint.sh /usr/local/bin/entrypoint.sh

EXPOSE 25565 19132/udp
HEALTHCHECK --interval=5s --timeout=3s --start-period=30s --retries=20 \
  CMD python3 -c "import pathlib, sys; sys.exit(not any(len(cols) >= 4 and cols[1].endswith(':63DD') and cols[3] == '0A' for p in ('/proc/net/tcp', '/proc/net/tcp6') if pathlib.Path(p).exists() for row in pathlib.Path(p).read_text().splitlines()[1:] for cols in (row.split(),)))"
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
