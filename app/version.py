from __future__ import annotations

from pathlib import Path


VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"


def read_version(version_file: Path = VERSION_FILE) -> str:
    try:
        version = version_file.read_text(encoding="utf-8").strip()
    except OSError:
        return "dev"
    return version or "dev"


APP_VERSION = read_version()
