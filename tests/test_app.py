from __future__ import annotations

import asyncio
import sqlite3
from types import SimpleNamespace
from pathlib import Path

import pytest

from app.main import create_app
from app import database, storage
from app.version import read_version
from conftest import ASGITestClient
from scripts.check_version import validate_release_tag


def test_first_start_creates_database_and_directories(client: ASGITestClient, data_dir: Path):
    assert client.get("/health").json() == {"status": "ok"}
    assert (data_dir / "app.db").is_file()
    assert (data_dir / "courses").is_dir()
    assert (data_dir / ".uploads").is_dir()
    assert (data_dir / ".trash").is_dir()
    assert (data_dir / ".compatible").is_dir()
    assert "Your library is empty" in client.get("/").text


def test_embedded_version_and_release_tag_validation(tmp_path: Path):
    repository_version = Path(__file__).resolve().parent.parent / "VERSION"
    assert read_version(repository_version) == "1.1.0"
    assert read_version(tmp_path / "missing-version") == "dev"
    empty_version = tmp_path / "empty-version"
    empty_version.write_text("\n", encoding="utf-8")
    assert read_version(empty_version) == "dev"

    assert validate_release_tag("v1.1.0", repository_version) == "1.1.0"
    with pytest.raises(ValueError, match="does not match VERSION"):
        validate_release_tag("v1.1.1", repository_version)
    invalid_version = tmp_path / "invalid-version"
    invalid_version.write_text("latest\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid semantic version"):
        validate_release_tag("vlatest", invalid_version)


def test_storage_names_are_ascii_snake_case_and_collision_safe():
    assert storage.normalize_storage_component("Corso Trading Avanzato", "course") == "corso_trading_avanzato"
    assert storage.normalize_storage_component(
        "Cos’è il Trading?.MKV", "file", file_name=True
    ) == "cos_e_il_trading.mkv"
    assert storage.normalize_storage_component("💡", "folder") == "folder"

    mappings = storage.build_storage_paths([
        "A B/Lèzione?.MP4",
        "A B/Lezione!.mp4",
        "A-B/Lezione!.mp4",
        "README",
        "read me",
    ])
    assert mappings == {
        "A B/Lezione!.mp4": "a_b/lezione.mp4",
        "A B/Lèzione?.MP4": "a_b/lezione_2.mp4",
        "A-B/Lezione!.mp4": "a_b_2/lezione.mp4",
        "read me": "read_me",
        "README": "readme",
    }

    long_stem = "a" * 250
    long_paths = storage.build_storage_paths([f"{long_stem}!.MP4", f"{long_stem}?.MP4"])
    assert all(path.endswith(".mp4") for path in long_paths.values())
    assert all(len(path.encode("ascii")) <= storage.MAX_SEGMENT_BYTES for path in long_paths.values())
    assert len(set(long_paths.values())) == 2
    odd_extension = storage.build_storage_paths(["x." + ("Y" * 250)])["x." + ("Y" * 250)]
    assert len(odd_extension.encode("ascii")) <= storage.MAX_SEGMENT_BYTES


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
        assert "LearnIT v1.1.0" in page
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
    course_root = data_dir / "courses" / "python_course"
    assert (course_root / "01_start" / "slides.pdf").read_bytes() == b"%PDF-preserved"
    assert (course_root / "readme.txt").read_bytes() == b"also preserved"

    with sqlite3.connect(data_dir / "app.db") as connection:
        connection.row_factory = sqlite3.Row
        course_row = connection.execute(
            "SELECT name, storage_dir FROM courses WHERE id = ?", (result["course_id"],)
        ).fetchone()
        lesson_rows = connection.execute(
            "SELECT relative_path, title, section FROM lessons WHERE course_id = ? ORDER BY ordinal",
            (result["course_id"],),
        ).fetchall()
    assert dict(course_row) == {"name": "Python Course", "storage_dir": "python_course"}
    assert [row["relative_path"] for row in lesson_rows] == [
        "01_start/welcome.m4v",
        "02_basics/2_variables.webm",
        "02_basics/10_loops.mp4",
    ]

    status = client.get("/api/compression")
    assert status.status_code == 200
    course_status = status.json()["courses"][0]
    assert course_status["course_id"] == result["course_id"]
    assert course_status["total"] == 3
    assert course_status["pending"] == 3
    assert f'data-compression-course="{result["course_id"]}"' in client.get("/").text
    assert f'data-compression-course="{result["course_id"]}"' in client.get(
        f"/courses/{result['course_id']}"
    ).text
    assert [row["title"] for row in lesson_rows] == ["Welcome", "2 Variables", "10 Loops"]
    assert [row["section"] for row in lesson_rows] == ["01 Start", "02 Basics", "02 Basics"]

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


def test_normalized_course_and_file_collisions_get_stable_suffixes(
    client: ASGITestClient, data_dir: Path, upload_course
):
    first = upload_course(
        "C++",
        {
            "A B/Lesson!.mp4": b"one",
            "A B/Lesson?.MP4": b"two",
            "A-B/Lesson!.mp4": b"three",
        },
    )
    second = upload_course("C#", {"Lesson.mp4": b"four"})

    assert (data_dir / "courses" / "c" / "a_b" / "lesson.mp4").read_bytes() == b"one"
    assert (data_dir / "courses" / "c" / "a_b" / "lesson_2.mp4").read_bytes() == b"two"
    assert (data_dir / "courses" / "c" / "a_b_2" / "lesson.mp4").read_bytes() == b"three"
    assert (data_dir / "courses" / "c_2" / "lesson.mp4").read_bytes() == b"four"
    assert "C++" in client.get(f"/courses/{first['course_id']}").text
    assert "C#" in client.get(f"/courses/{second['course_id']}").text


def test_open_upload_sessions_reserve_colliding_storage_directories(
    client: ASGITestClient, data_dir: Path
):
    upload_ids = []
    for course_name in ("A+B", "A#B"):
        response = client.post(
            "/api/uploads",
            json={"course_name": course_name, "files": [{"path": "Lesson.mp4", "size": 1}]},
        )
        assert response.status_code == 201
        upload_ids.append(response.json()["upload_id"])

    with sqlite3.connect(data_dir / "app.db") as connection:
        storage_dirs = [
            row[0] for row in connection.execute(
                "SELECT storage_dir FROM upload_sessions ORDER BY created_at, rowid"
            )
        ]
    assert storage_dirs == ["a_b", "a_b_2"]
    for upload_id in upload_ids:
        assert client.delete(f"/api/uploads/{upload_id}").status_code == 204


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


def test_existing_schema_and_open_upload_sessions_are_migrated(tmp_path: Path):
    data_dir = tmp_path / "legacy-data"
    data_dir.mkdir()
    db_path = data_dir / "app.db"
    with sqlite3.connect(db_path) as connection:
        connection.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE courses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                storage_dir TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE lessons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
                relative_path TEXT NOT NULL,
                title TEXT NOT NULL,
                section TEXT NOT NULL,
                media_type TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                ordinal INTEGER NOT NULL,
                position REAL NOT NULL DEFAULT 0,
                duration REAL NOT NULL DEFAULT 0,
                completed INTEGER NOT NULL DEFAULT 0,
                manual_completion INTEGER,
                updated_at TEXT,
                UNIQUE(course_id, relative_path)
            );
            CREATE TABLE upload_sessions (
                id TEXT PRIMARY KEY,
                course_name TEXT NOT NULL COLLATE NOCASE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE upload_files (
                upload_id TEXT NOT NULL REFERENCES upload_sessions(id) ON DELETE CASCADE,
                relative_path TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                uploaded INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(upload_id, relative_path)
            );
            INSERT INTO courses(id, name, storage_dir) VALUES (1, 'Legacy Course', 'Legacy Course');
            INSERT INTO lessons(
                course_id, relative_path, title, section, media_type, file_size, ordinal,
                position, duration, updated_at
            ) VALUES (1, 'Chapter One/Lesson File.mp4', 'Lesson File', 'Chapter One',
                      'video/mp4', 4, 0, 25, 100, '2025-01-02 03:04:05');
            INSERT INTO upload_sessions(id, course_name) VALUES (
                '00000000-0000-0000-0000-000000000001', 'Open Upload'
            );
            INSERT INTO upload_files(upload_id, relative_path, file_size) VALUES (
                '00000000-0000-0000-0000-000000000001', 'Folder/File.mp4', 10
            );
            """
        )

    database.initialize(db_path)
    with sqlite3.connect(db_path) as connection:
        connection.row_factory = sqlite3.Row
        lesson = connection.execute(
            "SELECT last_watched_at FROM lessons WHERE id = 1"
        ).fetchone()
        session = connection.execute(
            "SELECT storage_dir FROM upload_sessions"
        ).fetchone()
        upload_file = connection.execute(
            "SELECT storage_path FROM upload_files"
        ).fetchone()
        compression_job = connection.execute(
            "SELECT status, source_relative_path, source_size FROM compression_jobs"
        ).fetchone()
    assert lesson["last_watched_at"] == "2025-01-02 03:04:05"
    assert session["storage_dir"] == "Open Upload"
    assert upload_file["storage_path"] == "Folder/File.mp4"
    assert tuple(compression_job) == ("pending", "Chapter One/Lesson File.mp4", 4)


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


def test_library_continue_action_tracks_latest_incomplete_lesson_per_course(
    client: ASGITestClient, data_dir: Path, upload_course
):
    first_course = upload_course(
        "First Course", {"01 First.mp4": b"first", "02 Latest.mp4": b"latest"}
    )
    second_course = upload_course("Second Course", {"Only Lesson.mp4": b"only"})

    first_page = client.get(f"/courses/{first_course['course_id']}").text
    first_ids = [
        int(link.split('"', 1)[0]) for link in first_page.split('href="/lessons/')[1:]
    ]
    second_page = client.get(f"/courses/{second_course['course_id']}").text
    second_id = int(second_page.split('href="/lessons/', 1)[1].split('"', 1)[0])

    assert 'class="continue-link"' not in client.get("/").text
    client.put(f"/api/lessons/{first_ids[0]}/progress", json={"position": 20, "duration": 100})
    client.put(f"/api/lessons/{first_ids[1]}/progress", json={"position": 30, "duration": 100})
    client.put(f"/api/lessons/{second_id}/progress", json={"position": 40, "duration": 100})
    with sqlite3.connect(data_dir / "app.db") as connection:
        connection.execute(
            "UPDATE lessons SET last_watched_at = '2025-01-01 10:00:00.000' WHERE id = ?",
            (first_ids[0],),
        )
        connection.execute(
            "UPDATE lessons SET last_watched_at = '2025-01-01 11:00:00.000' WHERE id = ?",
            (first_ids[1],),
        )

    library = client.get("/").text
    assert library.count('class="continue-link"') == 2
    assert f'class="continue-link" href="/lessons/{first_ids[1]}"' in library
    assert f'class="continue-link" href="/lessons/{second_id}"' in library
    assert "02 Latest" in library
    assert "0:30" in library

    client.put(f"/api/lessons/{first_ids[1]}/completion", json={"completed": True})
    library = client.get("/").text
    assert f'class="continue-link" href="/lessons/{first_ids[0]}"' in library
    client.put(f"/api/lessons/{first_ids[0]}/completion", json={"completed": True})
    library = client.get("/").text
    assert f'href="/lessons/{first_ids[0]}"' not in library
    assert f'href="/lessons/{first_ids[1]}"' not in library

    with sqlite3.connect(data_dir / "app.db") as connection:
        watched = connection.execute(
            "SELECT last_watched_at FROM lessons WHERE id = ?", (second_id,)
        ).fetchone()[0]
    assert watched is not None


def test_legacy_paths_with_spaces_still_stream_and_delete(
    client: ASGITestClient, data_dir: Path
):
    assert client.get("/health").status_code == 200
    course_root = data_dir / "courses" / "Legacy Course"
    video_path = course_root / "Chapter One" / "Lesson File.mp4"
    video_path.parent.mkdir(parents=True)
    video_path.write_bytes(b"legacy")
    with sqlite3.connect(data_dir / "app.db") as connection:
        course_id = connection.execute(
            "INSERT INTO courses(name, storage_dir) VALUES (?, ?)",
            ("Legacy Course", "Legacy Course"),
        ).lastrowid
        lesson_id = connection.execute(
            """
            INSERT INTO lessons(
                course_id, relative_path, title, section, media_type, file_size, ordinal
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (course_id, "Chapter One/Lesson File.mp4", "Lesson File", "Chapter One", "video/mp4", 6, 0),
        ).lastrowid

    response = client.get(f"/api/lessons/{lesson_id}/video")
    assert response.status_code == 200
    assert response.content == b"legacy"
    assert client.delete(f"/api/courses/{course_id}").status_code == 204
    assert not course_root.exists()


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
    assert not (data_dir / "courses" / "delete_me").exists()
    assert client.get(f"/courses/{result['course_id']}").status_code == 404
    assert client.get(f"/api/lessons/{lesson_id}/video").status_code == 404
    with sqlite3.connect(data_dir / "app.db") as connection:
        assert connection.execute("SELECT COUNT(*) FROM courses").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM lessons").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM compression_jobs").fetchone()[0] == 0


def test_data_persists_across_application_restart(data_dir: Path):
    first_client = ASGITestClient(create_app(data_dir, compression_enabled=False))
    response = first_client.post(
        "/api/uploads",
        json={"course_name": "Persistent", "files": [{"path": "Lesson.mp4", "size": 4}]},
    )
    upload_id = response.json()["upload_id"]
    first_client.put(
        f"/api/uploads/{upload_id}/files", params={"path": "Lesson.mp4"}, content=b"data"
    )
    result = first_client.post(f"/api/uploads/{upload_id}/complete").json()

    second_client = ASGITestClient(create_app(data_dir, compression_enabled=False))
    library = second_client.get("/")
    assert library.status_code == 200
    assert "Persistent" in library.text
    assert second_client.get(f"/courses/{result['course_id']}").status_code == 200
