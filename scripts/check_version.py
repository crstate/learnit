#!/usr/bin/env python3
"""Ensure a Git release tag matches the repository VERSION file."""

from __future__ import annotations

import re
import sys
from pathlib import Path


SEMANTIC_VERSION = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?\Z")
VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"


def validate_release_tag(tag: str, version_file: Path = VERSION_FILE) -> str:
    version = version_file.read_text(encoding="utf-8").strip()
    if not SEMANTIC_VERSION.fullmatch(version):
        raise ValueError(f"VERSION contains an invalid semantic version: {version!r}")
    expected_tag = f"v{version}"
    if tag != expected_tag:
        raise ValueError(f"Release tag {tag!r} does not match VERSION ({expected_tag!r}).")
    return version


def main() -> int:
    if len(sys.argv) != 2:
        print(f"Usage: {Path(sys.argv[0]).name} <release-tag>", file=sys.stderr)
        return 2
    try:
        version = validate_release_tag(sys.argv[1])
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    print(f"Release version {version} matches tag {sys.argv[1]}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
