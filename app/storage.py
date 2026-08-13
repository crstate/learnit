from __future__ import annotations

import asyncio
import mimetypes
import os
import re
import shutil
import subprocess
import threading
import unicodedata
import uuid
from pathlib import Path, PurePosixPath


SUPPORTED_VIDEO_TYPES = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".m4v": "video/x-m4v",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".ogv": "video/ogg",
    ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
    ".ts": "video/mp2t",
}
CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")
NATURAL_PARTS = re.compile(r"(\d+)")
NON_STORAGE_CHARACTERS = re.compile(r"[^a-z0-9]+")
MAX_PATH_BYTES = 4096
MAX_SEGMENT_BYTES = 255
STREAM_CHUNK_SIZE = 1024 * 1024
IOS_REMUX_EXTENSIONS = {".mkv", ".avi", ".mpg", ".mpeg", ".ts"}
APPLE_MOBILE = re.compile(r"iPhone|iPad|iPod|Macintosh.*Mobile", re.IGNORECASE)
_REMUX_LOCKS: dict[str, threading.Lock] = {}
_REMUX_LOCKS_GUARD = threading.Lock()


class InvalidPath(ValueError):
    pass


class MediaCompatibilityError(RuntimeError):
    pass


def validate_course_name(name: str) -> str:
    if not isinstance(name, str) or not name or not name.strip():
        raise InvalidPath("The course folder needs a name.")
    if name in {".", ".."} or "/" in name or "\\" in name:
        raise InvalidPath("The course name must be a single folder name.")
    if CONTROL_CHARACTERS.search(name):
        raise InvalidPath("The course name contains unsupported characters.")
    if len(name.encode("utf-8")) > MAX_SEGMENT_BYTES:
        raise InvalidPath("The course name is too long.")
    return name


def validate_relative_path(raw_path: str) -> str:
    if not isinstance(raw_path, str) or not raw_path:
        raise InvalidPath("A file path is required.")
    if "\\" in raw_path or CONTROL_CHARACTERS.search(raw_path):
        raise InvalidPath("The file path contains unsupported characters.")
    if len(raw_path.encode("utf-8")) > MAX_PATH_BYTES:
        raise InvalidPath("The file path is too long.")

    path = PurePosixPath(raw_path)
    parts = path.parts
    if path.is_absolute() or not parts or any(part in {"", ".", ".."} for part in parts):
        raise InvalidPath("The file path must stay inside the course folder.")
    if any(len(part.encode("utf-8")) > MAX_SEGMENT_BYTES for part in parts):
        raise InvalidPath("A folder or file name is too long.")
    # PurePosixPath normalizes repeated separators and dot segments; reject them
    # instead of silently accepting a path different from the manifest.
    normalized = "/".join(parts)
    if normalized != raw_path:
        raise InvalidPath("The file path is not normalized.")
    return normalized


def _ascii_text(value: str) -> str:
    replacements = str.maketrans({
        "ß": "ss", "ẞ": "SS", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE",
        "ø": "o", "Ø": "O", "ł": "l", "Ł": "L", "đ": "d", "Đ": "D",
    })
    normalized = unicodedata.normalize("NFKD", value.translate(replacements))
    output: list[str] = []
    for character in normalized:
        if ord(character) < 128:
            output.append(character)
        elif unicodedata.combining(character):
            continue
        else:
            # Unsupported scripts and typographic punctuation remain word boundaries
            # instead of silently joining the surrounding ASCII text.
            output.append(" ")
    return "".join(output)


def _snake_text(value: str, fallback: str) -> str:
    converted = NON_STORAGE_CHARACTERS.sub("_", _ascii_text(value).lower()).strip("_")
    return converted or fallback


def normalize_storage_component(name: str, fallback: str, *, file_name: bool = False) -> str:
    """Create a portable ASCII snake_case name while retaining a final extension."""
    if file_name:
        dot = name.rfind(".")
        if 0 < dot < len(name) - 1:
            stem = _snake_text(name[:dot], fallback)
            extension = _snake_text(name[dot + 1 :], "")[:32]
            if extension:
                stem = stem[: MAX_SEGMENT_BYTES - len(extension) - 1].rstrip("_") or fallback
                candidate = f"{stem}.{extension}"
            else:
                candidate = stem
        else:
            candidate = _snake_text(name, fallback)
    else:
        candidate = _snake_text(name, fallback)
    return candidate[:MAX_SEGMENT_BYTES].rstrip("_.") or fallback


def unique_storage_component(
    preferred: str,
    used_names: set[str],
    *,
    file_name: bool = False,
) -> str:
    """Reserve a case-insensitively unique component, suffixing before an extension."""
    dot = preferred.rfind(".") if file_name else -1
    if dot > 0:
        stem, extension = preferred[:dot], preferred[dot:]
    else:
        stem, extension = preferred, ""
    number = 1
    while True:
        suffix = "" if number == 1 else f"_{number}"
        if len(extension) + len(suffix) >= MAX_SEGMENT_BYTES:
            extension = extension[: MAX_SEGMENT_BYTES - len(suffix) - 1]
        available = MAX_SEGMENT_BYTES - len(extension) - len(suffix)
        candidate_stem = stem[:available].rstrip("_") or "file"
        candidate = f"{candidate_stem}{suffix}{extension}"
        if candidate.casefold() not in used_names:
            used_names.add(candidate.casefold())
            return candidate
        number += 1


def build_storage_paths(relative_paths: list[str]) -> dict[str, str]:
    """Map validated browser paths to deterministic, collision-free storage paths."""
    mappings: dict[str, str] = {}
    directory_mappings: dict[tuple[tuple[str, ...], str], str] = {}
    used_by_parent: dict[tuple[str, ...], set[str]] = {}

    for relative_path in sorted(relative_paths, key=natural_key):
        original_parts = PurePosixPath(validate_relative_path(relative_path)).parts
        original_parent: tuple[str, ...] = ()
        storage_parent: tuple[str, ...] = ()
        storage_parts: list[str] = []

        for original_part in original_parts[:-1]:
            mapping_key = (original_parent, original_part)
            storage_part = directory_mappings.get(mapping_key)
            if storage_part is None:
                preferred = normalize_storage_component(original_part, "folder")
                storage_part = unique_storage_component(
                    preferred,
                    used_by_parent.setdefault(storage_parent, set()),
                )
                directory_mappings[mapping_key] = storage_part
            storage_parts.append(storage_part)
            original_parent += (original_part,)
            storage_parent += (storage_part,)

        preferred_file = normalize_storage_component(original_parts[-1], "file", file_name=True)
        storage_file = unique_storage_component(
            preferred_file,
            used_by_parent.setdefault(storage_parent, set()),
            file_name=True,
        )
        storage_path = "/".join((*storage_parts, storage_file))
        if len(storage_path.encode("utf-8")) > MAX_PATH_BYTES:
            raise InvalidPath("The normalized file path is too long.")
        mappings[relative_path] = validate_relative_path(storage_path)
    return mappings


def safe_child(base: Path, relative_path: str, *, must_exist: bool = False) -> Path:
    normalized = validate_relative_path(relative_path)
    root = base.resolve()
    candidate = root.joinpath(*PurePosixPath(normalized).parts).resolve(strict=must_exist)
    if not candidate.is_relative_to(root):
        raise InvalidPath("The file path leaves the course folder.")
    return candidate


def safe_course_directory(courses_root: Path, storage_dir: str, *, must_exist: bool = False) -> Path:
    name = validate_course_name(storage_dir)
    root = courses_root.resolve()
    candidate = (root / name).resolve(strict=must_exist)
    if candidate.parent != root:
        raise InvalidPath("Invalid course storage directory.")
    return candidate


def video_media_type(relative_path: str) -> str | None:
    return SUPPORTED_VIDEO_TYPES.get(PurePosixPath(relative_path).suffix.lower())


def needs_ios_remux(relative_path: str, user_agent: str) -> bool:
    return bool(APPLE_MOBILE.search(user_agent)) and PurePosixPath(relative_path).suffix.lower() in IOS_REMUX_EXTENSIONS


def ensure_ios_mp4(source: Path, destination: Path) -> Path:
    """Remux a compatible source to MP4 without decoding or re-encoding."""
    key = str(destination)
    with _REMUX_LOCKS_GUARD:
        lock = _REMUX_LOCKS.setdefault(key, threading.Lock())
    with lock:
        if (
            destination.is_file()
            and destination.stat().st_size > 0
            and destination.stat().st_mtime_ns >= source.stat().st_mtime_ns
        ):
            return destination

        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
        command = [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            str(temporary),
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=1800, check=False)
            if result.returncode != 0 or not temporary.is_file() or temporary.stat().st_size == 0:
                detail = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "unknown ffmpeg error"
                raise MediaCompatibilityError(f"Could not prepare an iOS-compatible MP4: {detail}")
            os.replace(temporary, destination)
        except (OSError, subprocess.SubprocessError) as error:
            raise MediaCompatibilityError("Could not prepare an iOS-compatible MP4.") from error
        finally:
            temporary.unlink(missing_ok=True)
        return destination


def fallback_media_type(path: Path) -> str:
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def natural_key(value: str) -> tuple:
    key: list[tuple[int, object]] = []
    for segment in value.replace("\\", "/").split("/"):
        for part in NATURAL_PARTS.split(segment.casefold()):
            if part:
                key.append((0, int(part)) if part.isdigit() else (1, part))
        key.append((2, ""))
    return tuple(key)


async def iter_file(path: Path, start: int, length: int):
    remaining = length
    with path.open("rb") as video:
        video.seek(start)
        while remaining > 0:
            chunk = video.read(min(STREAM_CHUNK_SIZE, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk
            await asyncio.sleep(0)


def remove_tree(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)


def atomic_move(source: Path, destination: Path) -> None:
    os.replace(source, destination)
