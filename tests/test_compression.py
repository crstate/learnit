from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from app import compression, database


SOURCE_METADATA = {
    "streams": [
        {"index": 0, "codec_type": "video", "codec_name": "h264", "width": 2880, "height": 1800},
        {"index": 1, "codec_type": "audio", "codec_name": "aac"},
        {"index": 2, "codec_type": "audio", "codec_name": "ac3"},
        {"index": 3, "codec_type": "subtitle", "codec_name": "subrip"},
        {"index": 4, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle"},
    ],
    "format": {"duration": "120.0"},
}

OUTPUT_METADATA = {
    "streams": [
        {
            "index": 0,
            "codec_type": "video",
            "codec_name": "h264",
            "width": 1728,
            "height": 1080,
            "pix_fmt": "yuv420p",
        },
        {"index": 1, "codec_type": "audio", "codec_name": "aac"},
        {"index": 2, "codec_type": "audio", "codec_name": "aac"},
        {"index": 3, "codec_type": "subtitle", "codec_name": "mov_text"},
    ],
    "format": {"duration": "120.0"},
}


def make_job(tmp_path: Path, *, suffix: str = ".mkv", size: int = 1000):
    data_dir = tmp_path / "data"
    courses_root = data_dir / "courses"
    compatibility_root = data_dir / ".compatible"
    course_root = courses_root / "course"
    course_root.mkdir(parents=True)
    compatibility_root.mkdir()
    source = course_root / f"lesson{suffix}"
    source.write_bytes(b"x" * size)
    db_path = data_dir / "app.db"
    database.initialize(db_path)
    with database.connect(db_path) as connection:
        course_id = connection.execute(
            "INSERT INTO courses(name, storage_dir) VALUES ('Course', 'course')"
        ).lastrowid
        lesson_id = connection.execute(
            """
            INSERT INTO lessons(
                course_id, relative_path, title, section, media_type, file_size, ordinal,
                position, duration, completed, manual_completion
            ) VALUES (?, ?, 'Original title', 'Section', 'video/x-matroska', ?, 0,
                      42, 100, 1, 1)
            """,
            (course_id, source.name, size),
        ).lastrowid
    database.initialize(db_path)
    worker = compression.CompressionWorker(db_path, courses_root, compatibility_root)
    return worker, db_path, course_root, source, course_id, lesson_id


def test_ffmpeg_profile_maps_all_audio_and_text_subtitles(tmp_path: Path):
    command, audio_count, subtitle_count = compression._ffmpeg_command(
        "ffmpeg", tmp_path / "input.mkv", tmp_path / "output.tmp", SOURCE_METADATA
    )
    assert audio_count == 2
    assert subtitle_count == 1
    assert command.count("-map") == 4
    assert "0:4" not in command
    assert command[command.index("-crf") + 1] == "24"
    assert command[command.index("-preset") + 1] == "medium"
    assert command[command.index("-threads") + 1] == "2"
    assert command[command.index("-b:a") + 1] == "128k"
    assert command[command.index("-c:s") + 1] == "mov_text"
    assert "force_original_aspect_ratio=decrease" in command[command.index("-vf") + 1]


def test_output_path_avoids_existing_mp4_collision(tmp_path: Path):
    course_root = tmp_path / "course"
    course_root.mkdir()
    (course_root / "lesson.mp4").write_bytes(b"existing")

    result = compression._output_relative_path(course_root, "lesson.mkv")

    assert result == "lesson_2.mp4"


def test_successful_job_atomically_switches_path_and_preserves_progress(tmp_path: Path):
    worker, db_path, course_root, source, _, lesson_id = make_job(tmp_path)
    probes = iter((SOURCE_METADATA, OUTPUT_METADATA))

    async def fake_probe(_path):
        return next(probes)

    async def fake_transcode(job, command, temporary, duration, source_size):
        assert job["lesson_id"] == lesson_id
        assert duration == 120
        assert source_size == 1000
        assert "libx264" in command
        temporary.write_bytes(b"m" * 500)
        worker._set_progress(lesson_id, 50)
        return True, ""

    worker._probe = fake_probe
    worker._transcode = fake_transcode
    job = worker._claim_next_job()
    assert job is not None
    asyncio.run(worker.process_job(job))

    with database.connect(db_path) as connection:
        lesson = connection.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
        queued = connection.execute(
            "SELECT * FROM compression_jobs WHERE lesson_id = ?", (lesson_id,)
        ).fetchone()
    assert lesson["relative_path"] == "lesson.mp4"
    assert lesson["media_type"] == "video/mp4"
    assert lesson["file_size"] == 500
    assert lesson["position"] == 42
    assert lesson["duration"] == 100
    assert lesson["completed"] == 1
    assert lesson["manual_completion"] == 1
    assert queued["status"] == "completed"
    assert queued["attempts"] == 1
    assert queued["progress"] == 100
    assert queued["source_size"] == 1000
    assert queued["output_size"] == 500
    assert not source.exists()
    assert (course_root / "lesson.mp4").read_bytes() == b"m" * 500


def test_insufficient_saving_keeps_original(tmp_path: Path):
    worker, db_path, _, source, _, lesson_id = make_job(tmp_path)

    async def fake_probe(_path):
        return SOURCE_METADATA

    async def fake_transcode(*_args):
        return False, "The original is already sufficiently compact."

    worker._probe = fake_probe
    worker._transcode = fake_transcode
    asyncio.run(worker.process_job(worker._claim_next_job()))

    with database.connect(db_path) as connection:
        lesson = connection.execute("SELECT relative_path FROM lessons").fetchone()
        queued = connection.execute("SELECT * FROM compression_jobs").fetchone()
    assert lesson["relative_path"] == "lesson.mkv"
    assert queued["status"] == "skipped"
    assert queued["target_relative_path"] is None
    assert source.exists()


def test_exact_five_percent_saving_is_accepted(tmp_path: Path):
    worker, db_path, course_root, source, _, _ = make_job(tmp_path)
    probes = iter((SOURCE_METADATA, OUTPUT_METADATA))

    async def fake_probe(_path):
        return next(probes)

    async def fake_transcode(job, command, temporary, duration, source_size):
        temporary.write_bytes(b"m" * 950)
        return True, ""

    worker._probe = fake_probe
    worker._transcode = fake_transcode
    asyncio.run(worker.process_job(worker._claim_next_job()))
    with database.connect(db_path) as connection:
        queued = connection.execute("SELECT status, output_size FROM compression_jobs").fetchone()
    assert tuple(queued) == ("completed", 950)
    assert not source.exists()
    assert (course_root / "lesson.mp4").stat().st_size == 950


def test_failures_retry_three_times_then_keep_original(tmp_path: Path):
    worker, db_path, _, source, _, _ = make_job(tmp_path)

    async def broken_probe(_path):
        raise compression.CompressionError("unsupported source codec")

    worker._probe = broken_probe
    for attempt in range(1, 4):
        with database.connect(db_path) as connection:
            connection.execute(
                "UPDATE compression_jobs SET next_attempt_at = NULL WHERE status = 'pending'"
            )
        job = worker._claim_next_job()
        assert job is not None
        asyncio.run(worker.process_job(job))
        with database.connect(db_path) as connection:
            queued = connection.execute("SELECT * FROM compression_jobs").fetchone()
        assert queued["attempts"] == attempt
        assert queued["status"] == ("failed" if attempt == 3 else "pending")
    assert "unsupported source codec" in queued["last_error"]
    assert source.exists()


def test_low_disk_space_defers_without_consuming_attempt(tmp_path: Path, monkeypatch):
    worker, db_path, _, source, _, _ = make_job(tmp_path)
    monkeypatch.setattr(
        compression.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(total=1, used=1, free=0),
    )
    asyncio.run(worker.process_job(worker._claim_next_job()))
    with database.connect(db_path) as connection:
        queued = connection.execute("SELECT * FROM compression_jobs").fetchone()
    assert queued["status"] == "pending"
    assert queued["attempts"] == 0
    assert queued["next_attempt_at"] is not None
    assert source.exists()


def test_interrupted_job_is_requeued_without_consuming_attempt(tmp_path: Path):
    worker, db_path, _, _, _, lesson_id = make_job(tmp_path)
    job = worker._claim_next_job()
    assert job is not None
    worker._increment_attempt(lesson_id)

    worker._interrupt_job(lesson_id)

    with database.connect(db_path) as connection:
        queued = connection.execute("SELECT * FROM compression_jobs").fetchone()
    assert queued["status"] == "pending"
    assert queued["attempts"] == 0
    assert queued["next_attempt_at"] is not None


def test_recovery_removes_uncommitted_candidate_and_requeues(tmp_path: Path):
    worker, db_path, course_root, source, _, lesson_id = make_job(tmp_path)
    target = course_root / "lesson.mp4"
    temporary = course_root / f".lesson.mp4.learnit-{lesson_id}.tmp"
    target.write_bytes(b"candidate")
    temporary.write_bytes(b"partial")
    with database.connect(db_path) as connection:
        connection.execute(
            """
            UPDATE compression_jobs
            SET status = 'processing', target_relative_path = 'lesson.mp4', progress = 75
            WHERE lesson_id = ?
            """,
            (lesson_id,),
        )

    database.initialize(db_path)
    compression.recover_interrupted_jobs(db_path, worker.courses_root)
    with database.connect(db_path) as connection:
        queued = connection.execute("SELECT * FROM compression_jobs").fetchone()
    assert queued["status"] == "pending"
    assert queued["target_relative_path"] is None
    assert source.exists()
    assert not target.exists()
    assert not temporary.exists()


def test_status_summary_counts_queue_states(tmp_path: Path):
    worker, db_path, _, _, course_id, lesson_id = make_job(tmp_path)
    with database.connect(db_path) as connection:
        connection.execute(
            "UPDATE compression_jobs SET status = 'processing', progress = 40 WHERE lesson_id = ?",
            (lesson_id,),
        )
    status = compression.compression_status(db_path)["courses"][0]
    assert status == {
        "course_id": course_id,
        "total": 1,
        "pending": 0,
        "processing": 1,
        "optimized": 0,
        "skipped": 0,
        "failed": 0,
        "active_lesson_id": lesson_id,
        "active_lesson_title": "Original title",
        "active_progress": 40.0,
        "finished": 0,
        "percent": 40,
    }
