#!/usr/bin/env python3
"""Exercise a running LearnIT container using only the Python standard library."""

from __future__ import annotations

import argparse
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


COURSE_NAME = "LearnIt Container Smoke Course"
STORAGE_DIR = "learnit_container_smoke_course"
VIDEO = b"container-video-fixture-0123456789"
NOTE = b"preserved supporting file"


def request(base_url: str, path: str, *, method: str = "GET", body: bytes | None = None, headers=None):
    call = urllib.request.Request(base_url + path, data=body, headers=headers or {}, method=method)
    with urllib.request.urlopen(call, timeout=10) as response:
        return response.status, {key.lower(): value for key, value in response.headers.items()}, response.read()


def json_request(base_url: str, path: str, *, method: str, payload=None):
    body = None if payload is None else json.dumps(payload).encode()
    status, headers, content = request(
        base_url,
        path,
        method=method,
        body=body,
        headers={"Content-Type": "application/json"},
    )
    return status, headers, json.loads(content) if content else None


def create(base_url: str, data_dir: Path) -> None:
    files = {"01 Start/01 Welcome.mp4": VIDEO, "01 Start/notes.txt": NOTE}
    status, _, session = json_request(
        base_url,
        "/api/uploads",
        method="POST",
        payload={
            "course_name": COURSE_NAME,
            "files": [{"path": path, "size": len(content)} for path, content in files.items()],
        },
    )
    assert status == 201
    upload_id = session["upload_id"]
    for path, content in files.items():
        query = urllib.parse.urlencode({"path": path})
        status, _, _ = request(
            base_url,
            f"/api/uploads/{upload_id}/files?{query}",
            method="PUT",
            body=content,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert status == 200
    status, _, result = json_request(base_url, f"/api/uploads/{upload_id}/complete", method="POST")
    assert status == 201 and result["lesson_count"] == 1
    assert (data_dir / "courses" / STORAGE_DIR / "01_start" / "notes.txt").read_bytes() == NOTE
    print(f"created course {result['course_id']}")


def find_course(base_url: str) -> tuple[int, int]:
    _, _, library = request(base_url, "/")
    text = library.decode()
    course_id = None
    for card in re.findall(r'<article class="course-card">(.*?)</article>', text, re.DOTALL):
        if COURSE_NAME in card:
            match = re.search(r'href="/courses/(\d+)"', card)
            assert match
            course_id = int(match.group(1))
            break
    assert course_id is not None, "smoke course is missing from the library"
    _, _, course_page = request(base_url, f"/courses/{course_id}")
    lesson_match = re.search(rb'href="/lessons/(\d+)"', course_page)
    assert lesson_match
    return course_id, int(lesson_match.group(1))


def verify(base_url: str) -> None:
    course_id, lesson_id = find_course(base_url)
    status, headers, content = request(
        base_url,
        f"/api/lessons/{lesson_id}/video",
        headers={"Range": "bytes=10-14"},
    )
    assert status == 206
    assert content == VIDEO[10:15]
    assert headers["content-range"] == f"bytes 10-14/{len(VIDEO)}"
    status, _, progress = json_request(
        base_url,
        f"/api/lessons/{lesson_id}/progress",
        method="PUT",
        payload={"position": 90, "duration": 100},
    )
    assert status == 200 and progress["completed"] is True
    _, _, course_page = request(base_url, f"/courses/{course_id}")
    assert b"100%" in course_page
    print(f"verified persisted course {course_id}, lesson {lesson_id}, range streaming, and progress")


def delete(base_url: str, data_dir: Path) -> None:
    course_id, _ = find_course(base_url)
    status, _, _ = request(base_url, f"/api/courses/{course_id}", method="DELETE")
    assert status == 204
    assert not (data_dir / "courses" / STORAGE_DIR).exists()
    _, _, library = request(base_url, "/")
    assert COURSE_NAME.encode() not in library
    print(f"deleted course {course_id} and its files")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("create", "verify", "delete"))
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args()
    base_url = args.url.rstrip("/")
    status, _, health = request(base_url, "/health")
    assert status == 200 and json.loads(health) == {"status": "ok"}
    {"create": create, "verify": lambda url, _: verify(url), "delete": delete}[args.mode](base_url, args.data_dir)


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as error:
        raise SystemExit(f"HTTP {error.code}: {error.read().decode(errors='replace')}") from error
