#!/usr/bin/env python3
"""Keep one version across the manifest and the package metadata.

`plugin.yaml` is the version the running plugin reports, so it stays the source
of truth; `pyproject.toml` mirrors it. Two subcommands keep both honest:

    version_files.py check    # exit 1 when the two disagree (CI guard)
    version_files.py bump 1.2.3  # write the version into both files
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "plugin.yaml"
PROJECT = ROOT / "pyproject.toml"

# (path, pattern matching the version line, template that renders it)
TARGETS = (
    (MANIFEST, re.compile(r"(?m)^version:[ \t]*\S+"), "version: {version}"),
    (PROJECT, re.compile(r'(?m)^version[ \t]*=[ \t]*"[^"]*"'), 'version = "{version}"'),
)
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")


def read_version(path: Path, pattern: re.Pattern[str]) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise SystemExit(f"{path.name}: missing — run this from the repository root") from None
    match = pattern.search(text)
    if match is None:
        raise SystemExit(f"{path.name}: no version line to read")
    return re.sub(r'^.*?[ \t:="]+|["\s]+$', "", match.group(0)) or ""


def check() -> None:
    versions = {path: read_version(path, pattern) for path, pattern, _ in TARGETS}
    distinct = set(versions.values())
    if len(distinct) == 1:
        print(f"versions agree on {distinct.pop()}")
        return
    for path, version in versions.items():
        print(f"{path.name}: {version}", file=sys.stderr)
    raise SystemExit("version drift: plugin.yaml and pyproject.toml disagree")


def bump(version: str) -> None:
    if not SEMVER.match(version):
        raise SystemExit(f"not a plain semver version: {version!r}")
    for path, pattern, template in TARGETS:
        text = path.read_text(encoding="utf-8")
        updated, replacements = pattern.subn(template.format(version=version), text, count=1)
        if replacements != 1:
            raise SystemExit(f"{path.name}: version line not found")
        path.write_text(updated, encoding="utf-8")
        # Read back: a release that silently wrote nothing is worse than a failure.
        written = read_version(path, pattern)
        if written != version:
            raise SystemExit(f"{path.name}: wrote {written!r}, expected {version!r}")
        print(f"{path.name}: {version}")


def main(argv: list[str]) -> None:
    match argv[1:]:
        case ["check"]:
            check()
        case ["bump", version]:
            bump(version)
        case _:
            raise SystemExit("usage: version_files.py check | bump <semver>")


if __name__ == "__main__":
    main(sys.argv)
