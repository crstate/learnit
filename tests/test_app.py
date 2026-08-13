from __future__ import annotations

import asyncio
import sqlite3
from types import SimpleNamespace
from pathlib import Path

from app.main import create_app
from app import storage
from conftest import ASGITestClient


def test_first_start_creates_database_and_directories(client: ASGITestClient, data_dir: Path):
    assert client.get("/health").json() == {"status": "ok"}
    assert (data_dir / "app.db").is_file()
    assert (data_dir / "courses").is_dir()
    assert (data_dir / ".uploads").is_dir()
    assert (data_dir / ".trash").is_dir()
    assert (data_dir / ".compatible").is_dir()
    assert "Your library is empty" in client.get("/").text


def test_learnit_title_brand_and_favicon_are_consistent(client: ASGITestClient, upload_course):
    result = upload_course("Branded Course", {"Lesson.mp4": b"video"})
    course_page = client.get(f"/courses/{result['course_id']}").text
    lesson_id = int(course_page.split('href="/lessons/', 1)[1].split('"', 1)[0])

    for path in ("/", f"/courses/{result['course_id']}", f"/lessons/{lesson_id}", "/missing"):
        page = client.get(path).text
        assert page.count("<title>LearnIT</title>") == 1
        assert page.count("<title>") == 1
        assert 'aria-label="LearnIT library"' in page
        assert ">LearnIT</span>" in page
        assert 'rel="icon" href="http://testserver/static/favicon.svg"' in page

    favicon = client.get("/static/favicon.svg")
    assert favicon.status_code == 200
    assert favicon.headers["content-type"].startswith("image/svg+xml")
    assert b"<svg" in favicon.content


def test_folder_upload_preserves_all_files_and_indexes_natural_order(
    client: ASGITestClient, data_dir: Path, upload_course
):
    result = upload_course(
        "Python Course",
        {
            "02 Basics/10 Loops.mp4": b"video-ten",
            "02 Basics/2 Variables.webm": b"video-two",
            "01 Start/Welcome.m4v": b"welcome",
            "01 Start/slides.pdf": b"%PDF-preserved",
            "README.txt": b"also preserved",
        },
    )
    assert result["lesson_count"] == 3
    course_root = data_dir / "courses" / "Python Course"
    assert (course_root / "01 Start" / "slides.pdf").read_bytes() == b"%PDF-preserved"
    assert (course_root / "README.txt").read_bytes() == b"also preserved"

    page = client.get(f"/courses/{result['course_id']}")
    assert page.status_code == 200
    assert "01 Start" in page.text
    assert "02 Basics" in page.text
    assert "slides.pdf" not in page.text
    assert page.text.index("Welcome") < page.text.index("Variables") < page.text.index("Loops")


def test_root_and_deep_sections_are_displayed(client: ASGITestClient, upload_course):
    result = upload_course(
        "Nested",
        {
            "Trailer.mp4": b"root",
            "Module 1/Topic A/Lesson.mp4": b"nested",
        },
    )
    page = client.get(f"/courses/{result['course_id']}").text
    assert "Course lessons" in page
    assert "Module 1 / Topic A" in page


def test_common_video_containers_are_indexed(client: ASGITestClient, upload_course):
    files = {
        "01 Matroska.MKV": b"mkv",
        "02 QuickTime.mov": b"mov",
        "03 AVI.avi": b"avi",
        "04 Ogg.ogv": b"ogv",
        "05 MPEG.mpg": b"mpg",
        "06 MPEG Long.mpeg": b"mpeg",
        "07 Transport.ts": b"ts",
    }
    result = upload_course("Containers", files)
    assert result["lesson_count"] == len(files)
    page = client.get(f"/courses/{result['course_id']}").text
    for title in ("Matroska", "QuickTime", "AVI", "Ogg", "MPEG", "Transport"):
        assert title in page


def test_duplicate_course_is_rejected_without_changing_existing(client: ASGITestClient, upload_course):
    result = upload_course("Duplicate", {"one.mp4": b"original"})
    response = client.post(
        "/api/uploads",
        json={"course_name": "duplicate", "files": [{"path": "two.mp4", "size": 3}]},
    )
    assert response.status_code == 409
    assert client.get(f"/api/lessons/{result['course_id']}/video").status_code in {200, 404}


def test_manifest_and_file_path_validation(client: ASGITestClient):
    invalid_paths = ["../escape.mp4", "/absolute.mp4", "folder/../escape.mp4", "folder\\file.mp4", "a//b.mp4"]
    for path in invalid_paths:
        response = client.post(
            "/api/uploads",
            json={"course_name": "Unsafe", "files": [{"path": path, "size": 1}]},
        )
        assert response.status_code == 422, path

    response = client.post(
        "/api/uploads",
        json={
            "course_name": "Repeated",
            "files": [{"path": "video.mp4", "size": 1}, {"path": "video.mp4", "size": 1}],
        },
    )
    assert response.status_code == 422

    response = client.post(
        "/api/uploads",
        json={"course_name": "Documents", "files": [{"path": "notes.pdf", "size": 4}]},
    )
    assert response.status_code == 422


def test_undeclared_incomplete_and_size_mismatched_uploads(client: ASGITestClient, data_dir: Path):
    response = client.post(
        "/api/uploads",
        json={"course_name": "Partial", "files": [{"path": "video.mp4", "size": 5}]},
    )
    upload_id = response.json()["upload_id"]

    undeclared = client.put(
        f"/api/uploads/{upload_id}/files", params={"path": "other.mp4"}, content=b"12345"
    )
    assert undeclared.status_code == 404
    assert client.post(f"/api/uploads/{upload_id}/complete").status_code == 409

    short = client.put(
        f"/api/uploads/{upload_id}/files", params={"path": "video.mp4"}, content=b"1234"
    )
    assert short.status_code == 400
    assert not (data_dir / ".uploads" / upload_id / "video.mp4").exists()
    assert client.delete(f"/api/uploads/{upload_id}").status_code == 204
    assert not (data_dir / ".uploads" / upload_id).exists()


def test_full_and_range_video_streaming(client: ASGITestClient, upload_course):
    payload = b"0123456789"
    course = upload_course("Ranges", {"clip.mp4": payload})
    course_page = client.get(f"/courses/{course['course_id']}").text
    marker = '/lessons/'
    lesson_id = int(course_page.split(marker, 1)[1].split('"', 1)[0])
    url = f"/api/lessons/{lesson_id}/video"

    full = client.get(url)
    assert full.status_code == 200
    assert full.content == payload
    assert full.headers["accept-ranges"] == "bytes"
    assert full.headers["content-length"] == "10"

    bounded = client.get(url, headers={"Range": "bytes=2-5"})
    assert bounded.status_code == 206
    assert bounded.content == b"2345"
    assert bounded.headers["content-range"] == "bytes 2-5/10"

    assert client.get(url, headers={"Range": "bytes=7-"}).content == b"789"
    assert client.get(url, headers={"Range": "bytes=-3"}).content == b"789"

    head = client.head(url, headers={"Range": "bytes=1-3"})
    assert head.status_code == 206
    assert head.content == b""
    assert head.headers["content-length"] == "3"
    assert head.headers["content-range"] == "bytes 1-3/10"

    for bad_range in ("bytes=20-30", "bytes=5-2", "bytes=0-1,3-4", "items=0-1", "bytes=-0"):
        response = client.get(url, headers={"Range": bad_range})
        assert response.status_code == 416, bad_range
        assert response.headers["content-range"] == "bytes */10"


def test_ios_gets_cached_mp4_remux_without_reencoding(
    client: ASGITestClient, data_dir: Path, upload_course, monkeypatch
):
    result = upload_course("iOS Course", {"Lesson.mkv": b"original-matroska"})
    page = client.get(f"/courses/{result['course_id']}").text
    lesson_id = int(page.split('href="/lessons/', 1)[1].split('"', 1)[0])
    calls = []

    def fake_ffmpeg(command, **kwargs):
        calls.append(command)
        Path(command[-1]).write_bytes(b"ios-compatible-mp4")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(storage.subprocess, "run", fake_ffmpeg)
    ios_headers = {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Mobile/15E148 Safari/604.1",
        "Range": "bytes=0-2",
    }
    response = client.get(f"/api/lessons/{lesson_id}/video", headers=ios_headers)
    assert response.status_code == 206
    assert response.content == b"ios"
    assert response.headers["content-type"].startswith("video/mp4")
    assert len(calls) == 1

    # The second Apple request reuses the persistent compatibility cache.
    response = client.get(
        f"/api/lessons/{lesson_id}/video",
        headers={"User-Agent": "Mozilla/5.0 (iPad) Mobile/15E148 Safari/604.1"},
    )
    assert response.content == b"ios-compatible-mp4"
    assert len(calls) == 1
    assert (data_dir / ".compatible" / f"course-{result['course_id']}" / f"lesson-{lesson_id}.mp4").is_file()

    # Other clients continue receiving the untouched original.
    response = client.get(f"/api/lessons/{lesson_id}/video")
    assert response.content == b"original-matroska"
    assert response.headers["content-type"].startswith("video/x-matroska")

    watch_page = client.get(f"/lessons/{lesson_id}").text
    assert "playsinline" in watch_page
    assert f'src="/api/lessons/{lesson_id}/video"' in watch_page
    assert "<source" not in watch_page
    assert 'id="fullscreen-button"' in watch_page
    assert '<details class="course-sidebar">' in watch_page
    assert "On iPhone" not in watch_page

    assert client.delete(f"/api/courses/{result['course_id']}").status_code == 204
    assert not (data_dir / ".compatible" / f"course-{result['course_id']}").exists()


def test_file_iterator_uses_bounded_chunks(tmp_path: Path, monkeypatch):
    source = tmp_path / "large.mp4"
    source.write_bytes(b"0123456789")
    monkeypatch.setattr(storage, "STREAM_CHUNK_SIZE", 4)

    async def collect():
        return [chunk async for chunk in storage.iter_file(source, 0, 10)]

    chunks = asyncio.run(collect())
    assert chunks == [b"0123", b"4567", b"89"]


def test_progress_resume_completion_and_navigation(client: ASGITestClient, upload_course):
    course = upload_course("Progress", {"01 First.mp4": b"first", "02 Second.mp4": b"second"})
    page = client.get(f"/courses/{course['course_id']}").text
    lesson_links = page.split('href="/lessons/')[1:]
    first_id = int(lesson_links[0].split('"', 1)[0])
    second_id = int(lesson_links[1].split('"', 1)[0])

    response = client.put(
        f"/api/lessons/{first_id}/progress", json={"position": 89, "duration": 100}
    )
    assert response.json()["completed"] is False
    watch = client.get(f"/lessons/{first_id}").text
    assert 'data-resume-position="89.0"' in watch
    assert f'/lessons/{second_id}' in watch
    assert "Next →" in watch

    response = client.put(
        f"/api/lessons/{first_id}/progress", json={"position": 90, "duration": 100}
    )
    assert response.json()["completed"] is True
    completed_watch = client.get(f"/lessons/{first_id}").text
    assert 'data-resume-position="0"' in completed_watch

    # Rewinding does not remove completion or the furthest position.
    response = client.put(
        f"/api/lessons/{first_id}/progress", json={"position": 10, "duration": 100}
    )
    assert response.json() == {"position": 90.0, "duration": 100.0, "completed": True}
    course_page = client.get(f"/courses/{course['course_id']}").text
    assert "1 of 2 lessons completed" in course_page
    assert "50%" in course_page

    # Manual state overrides the automatic 90% calculation without resetting progress.
    response = client.put(
        f"/api/lessons/{first_id}/completion", json={"completed": False}
    )
    assert response.json() == {"completed": False, "manual": True}
    response = client.put(
        f"/api/lessons/{first_id}/progress", json={"position": 100, "duration": 100}
    )
    assert response.json() == {"position": 100.0, "duration": 100.0, "completed": False}
    course_page = client.get(f"/courses/{course['course_id']}").text
    assert "0 of 2 lessons completed" in course_page
    assert "Mark complete" in course_page

    response = client.put(
        f"/api/lessons/{first_id}/completion", json={"completed": True}
    )
    assert response.json() == {"completed": True, "manual": True}
    assert "Mark incomplete" in client.get(f"/courses/{course['course_id']}").text


def test_invalid_lesson_ids_do_not_access_files(client: ASGITestClient):
    assert client.get("/api/lessons/999999/video").status_code == 404
    assert client.head("/api/lessons/999999/video").status_code == 404
    assert client.put(
        "/api/lessons/999999/progress", json={"position": 1, "duration": 2}
    ).status_code == 404
    assert client.put(
        "/api/lessons/999999/completion", json={"completed": True}
    ).status_code == 404


def test_course_delete_removes_files_rows_and_progress(client: ASGITestClient, data_dir: Path, upload_course):
    result = upload_course("Delete Me", {"Chapter/Lesson.mp4": b"contents"})
    with sqlite3.connect(data_dir / "app.db") as connection:
        lesson_id = connection.execute("SELECT id FROM lessons").fetchone()[0]
    client.put(f"/api/lessons/{lesson_id}/progress", json={"position": 9, "duration": 10})

    assert client.delete(f"/api/courses/{result['course_id']}").status_code == 204
    assert not (data_dir / "courses" / "Delete Me").exists()
    assert client.get(f"/courses/{result['course_id']}").status_code == 404
    assert client.get(f"/api/lessons/{lesson_id}/video").status_code == 404
    with sqlite3.connect(data_dir / "app.db") as connection:
        assert connection.execute("SELECT COUNT(*) FROM courses").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM lessons").fetchone()[0] == 0


def test_data_persists_across_application_restart(data_dir: Path):
    first_client = ASGITestClient(create_app(data_dir))
    response = first_client.post(
        "/api/uploads",
        json={"course_name": "Persistent", "files": [{"path": "Lesson.mp4", "size": 4}]},
    )
    upload_id = response.json()["upload_id"]
    first_client.put(
        f"/api/uploads/{upload_id}/files", params={"path": "Lesson.mp4"}, content=b"data"
    )
    result = first_client.post(f"/api/uploads/{upload_id}/complete").json()

    second_client = ASGITestClient(create_app(data_dir))
    library = second_client.get("/")
    assert library.status_code == 200
    assert "Persistent" in library.text
    assert second_client.get(f"/courses/{result['course_id']}").status_code == 200
