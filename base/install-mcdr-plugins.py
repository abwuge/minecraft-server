#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

_PEP508_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")


def sanitize_requirements(text: str, source: str = "requirements.txt") -> list[str]:
    """Validate and clean lines from a plugin requirements.txt.

    Rejects pip CLI options (e.g. --index-url, --extra-index-url, --find-links,
    -r, -e), line continuations, and direct URL / path requirements so build-time
    dependency installation cannot be hijacked by an untrusted plugin archive.
    """
    cleaned: list[str] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            raise ValueError(f"{source}:{lineno}: line continuations are not allowed: {raw_line!r}")
        line = re.sub(r"\s+#.*$", "", line).strip()
        if not line:
            continue
        if line.startswith("-"):
            raise ValueError(f"{source}:{lineno}: pip CLI option is not allowed: {line!r}")
        tokens = line.split()
        if any(tok.startswith("-") for tok in tokens):
            raise ValueError(f"{source}:{lineno}: inline pip option is not allowed: {line!r}")
        req_part = line.split(";", 1)[0].strip()
        if "://" in req_part or "@" in req_part or "/" in req_part or "\\" in req_part:
            raise ValueError(f"{source}:{lineno}: direct URL or path requirement is not allowed: {line!r}")
        name = re.split(r"[\s\[<>=!~]", req_part, maxsplit=1)[0]
        if not _PEP508_NAME_RE.fullmatch(name):
            raise ValueError(f"{source}:{lineno}: invalid requirement specifier: {line!r}")
        cleaned.append(line)
    return cleaned


def _iter_plugin_files(plugins_dir: Path) -> list[Path]:
    return sorted(p for p in plugins_dir.iterdir() if p.is_file())


def collect_requirements(plugins_dir: Path) -> list[str]:
    requirements: set[str] = set()
    for plugin in _iter_plugin_files(plugins_dir):
        with zipfile.ZipFile(plugin) as archive:
            if "requirements.txt" in archive.namelist():
                raw = archive.read("requirements.txt").decode("utf-8")
                requirements.update(sanitize_requirements(raw, source=f"{plugin.name}:requirements.txt"))
    return sorted(requirements)


def validate_plugins(plugins_dir: Path) -> None:
    for plugin in _iter_plugin_files(plugins_dir):
        with zipfile.ZipFile(plugin) as archive:
            metadata = json.loads(archive.read("mcdreforged.plugin.json"))
        entrypoint = metadata.get("entrypoint", metadata["id"])
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import importlib,sys; sys.path.insert(0,sys.argv[1]); importlib.import_module(sys.argv[2])",
                str(plugin),
                entrypoint,
            ],
            check=True,
        )
        print(f"Validated {metadata['id']}@{metadata['version']}", flush=True)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Extract, install, and validate MCDR plugin dependencies.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--extract-requirements",
        metavar="OUTPUT",
        type=Path,
        help="extract sanitized requirements from plugin archives to OUTPUT and exit",
    )
    mode.add_argument(
        "--validate-only",
        action="store_true",
        help="validate plugin imports without running pip install",
    )
    parser.add_argument("plugins_dir", type=Path, help="directory containing MCDR plugin archives")
    args = parser.parse_args(argv)

    if args.extract_requirements is not None:
        requirements = collect_requirements(args.plugins_dir)
        content = ("\n".join(requirements) + "\n") if requirements else ""
        args.extract_requirements.write_text(content, encoding="utf-8")
        return

    if not args.validate_only:
        requirements = collect_requirements(args.plugins_dir)
        if requirements:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "requirements.txt"
                path.write_text("\n".join(requirements) + "\n", encoding="utf-8")
                subprocess.run([sys.executable, "-m", "pip", "install", "-r", str(path)], check=True)

    validate_plugins(args.plugins_dir)


if __name__ == "__main__":
    main()
