from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import shutil
import sqlite3
from collections import deque
from contextlib import suppress
from pathlib import Path, PurePosixPath

from . import database, storage


MAX_ATTEMPTS = 3
MINIMUM_SAVING_RATIO = 0.05
MAX_WIDTH = 1920
MAX_HEIGHT = 1080
MINIMUM_FREE_SPACE = 256 * 1024 * 1024
TEXT_SUBTITLE_CODECS = {"ass", "ssa", "subrip", "text", "mov_text", "webvtt"}
RETRY_DELAYS = {1: "+1 minute", 2: "+5 minutes"}
logger = logging.getLogger("learnit.compression")


class CompressionError(RuntimeError):
    pass


def compression_status(db_path: Path) -> dict:
    with database.connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT c.id AS course_id,
                   COUNT(j.lesson_id) AS total,
                   COALESCE(SUM(j.status = 'pending'), 0) AS pending,
                   COALESCE(SUM(j.status = 'processing'), 0) AS processing,
                   COALESCE(SUM(j.status = 'completed'), 0) AS optimized,
                   COALESCE(SUM(j.status = 'skipped'), 0) AS skipped,
                   COALESCE(SUM(j.status = 'failed'), 0) AS failed,
                   MAX(CASE WHEN j.status = 'processing' THEN l.id END) AS active_lesson_id,
                   MAX(CASE WHEN j.status = 'processing' THEN l.title END) AS active_lesson_title,
                   MAX(CASE WHEN j.status = 'processing' THEN j.progress END) AS active_progress
            FROM courses c
            LEFT JOIN lessons l ON l.course_id = c.id
            LEFT JOIN compression_jobs j ON j.lesson_id = l.id
            GROUP BY c.id
            ORDER BY c.id
            """
        ).fetchall()

    courses = []
    for row in rows:
        item = dict(row)
        total = item["total"] or 0
        finished = item["optimized"] + item["skipped"] + item["failed"]
        active_fraction = (item["active_progress"] or 0) / 100 if item["processing"] else 0
        item["finished"] = finished
        item["percent"] = round(((finished + active_fraction) / total) * 100) if total else 100
        courses.append(item)
    return {"courses": courses}


def _temporary_relative_path(target_relative_path: str, lesson_id: int) -> str:
    target = PurePosixPath(target_relative_path)
    name = f".{target.name}.learnit-{lesson_id}.tmp"
    return storage.validate_relative_path(str(target.parent / name))


def _safe_unlink(course_root: Path, relative_path: str | None) -> None:
    if not relative_path:
        return
    try:
        storage.safe_child(course_root, relative_path).unlink(missing_ok=True)
    except (OSError, storage.InvalidPath):
        pass


def recover_interrupted_jobs(db_path: Path, courses_root: Path) -> None:
    """Reconcile files left around a crash at either side of the DB commit."""
    with database.connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT j.lesson_id, j.status, j.source_relative_path, j.target_relative_path,
                   l.relative_path, c.storage_dir
            FROM compression_jobs j
            JOIN lessons l ON l.id = j.lesson_id
            JOIN courses c ON c.id = l.course_id
            WHERE j.target_relative_path IS NOT NULL
            """
        ).fetchall()

        for row in rows:
            try:
                course_root = storage.safe_course_directory(
                    courses_root, row["storage_dir"], must_exist=True
                )
            except (OSError, storage.InvalidPath):
                continue
            temporary = _temporary_relative_path(row["target_relative_path"], row["lesson_id"])
            _safe_unlink(course_root, temporary)
            if row["status"] == "completed" and row["relative_path"] == row["target_relative_path"]:
                if row["source_relative_path"] != row["relative_path"]:
                    _safe_unlink(course_root, row["source_relative_path"])
            else:
                _safe_unlink(course_root, row["target_relative_path"])
                connection.execute(
                    """
                    UPDATE compression_jobs
                    SET target_relative_path = NULL, updated_at = CURRENT_TIMESTAMP
                    WHERE lesson_id = ?
                    """,
                    (row["lesson_id"],),
                )


def _probe_command(ffprobe_binary: str, source: Path) -> list[str]:
    return [
        ffprobe_binary,
        "-v", "error",
        "-show_streams",
        "-show_format",
        "-of", "json",
        str(source),
    ]


def _duration(metadata: dict) -> float:
    candidates = [metadata.get("format", {}).get("duration")]
    candidates.extend(stream.get("duration") for stream in metadata.get("streams", []))
    for candidate in candidates:
        try:
            value = float(candidate)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value > 0:
            return value
    raise CompressionError("The video duration could not be determined.")


def _output_relative_path(course_root: Path, source_relative_path: str) -> str:
    source = PurePosixPath(source_relative_path)
    base_stem = source.stem if source.suffix.casefold() != ".mp4" else f"{source.stem}_optimized"
    preferred = storage.normalize_storage_component(f"{base_stem}.mp4", "video", file_name=True)
    parent_path = storage.safe_child(course_root, str(source.parent)) if source.parent.parts else course_root
    used = {child.name.casefold() for child in parent_path.iterdir()}
    name = storage.unique_storage_component(preferred, used, file_name=True)
    return storage.validate_relative_path(str(source.parent / name))


def _ffmpeg_command(
    ffmpeg_binary: str,
    source: Path,
    destination: Path,
    metadata: dict,
) -> tuple[list[str], int, int]:
    streams = metadata.get("streams", [])
    videos = [stream for stream in streams if stream.get("codec_type") == "video"]
    if not videos:
        raise CompressionError("No video stream was found.")
    audio = [stream for stream in streams if stream.get("codec_type") == "audio"]
    subtitles = [
        stream for stream in streams
        if stream.get("codec_type") == "subtitle"
        and stream.get("codec_name") in TEXT_SUBTITLE_CODECS
    ]
    command = [
        ffmpeg_binary,
        "-nostdin", "-hide_banner", "-loglevel", "warning", "-y",
        "-i", str(source),
        "-map", f"0:{videos[0]['index']}",
    ]
    for stream in audio:
        command.extend(("-map", f"0:{stream['index']}"))
    for stream in subtitles:
        command.extend(("-map", f"0:{stream['index']}"))
    command.extend([
        "-map_metadata", "0",
        "-map_chapters", "0",
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", "24",
        "-threads", "2",
        "-vf", (
            "scale=w='min(1920,iw)':h='min(1080,ih)':"
            "force_original_aspect_ratio=decrease:force_divisible_by=2,format=yuv420p"
        ),
        "-c:a", "aac",
        "-b:a", "128k",
    ])
    if subtitles:
        command.extend(("-c:s", "mov_text"))
    command.extend((
        "-movflags", "+faststart",
        "-progress", "pipe:1",
        "-nostats",
        "-f", "mp4",
        str(destination),
    ))
    return command, len(audio), len(subtitles)


class CompressionWorker:
    def __init__(
        self,
        db_path: Path,
        courses_root: Path,
        compatibility_root: Path,
        *,
        ffmpeg_binary: str = "ffmpeg",
        ffprobe_binary: str = "ffprobe",
    ) -> None:
        self.db_path = db_path
        self.courses_root = courses_root
        self.compatibility_root = compatibility_root
        self.ffmpeg_binary = ffmpeg_binary
        self.ffprobe_binary = ffprobe_binary
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._state_lock = asyncio.Lock()
        self._cancelled_courses: set[int] = set()
        self._active_course_id: int | None = None
        self._active_process: asyncio.subprocess.Process | None = None
        self._active_done = asyncio.Event()
        self._active_done.set()

    def start(self) -> None:
        if self._task is None:
            self._stop.clear()
            self._task = asyncio.create_task(self.run(), name="learnit-compression-worker")

    def wake(self) -> None:
        self._wake.set()

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        await self._terminate_active()
        if self._task is not None:
            await self._task
            self._task = None

    async def cancel_course(self, course_id: int) -> None:
        async with self._state_lock:
            self._cancelled_courses.add(course_id)
            active = self._active_course_id == course_id
        if active:
            await self._terminate_active()
            await self._active_done.wait()

    async def release_course(self, course_id: int) -> None:
        async with self._state_lock:
            self._cancelled_courses.discard(course_id)
        self.wake()

    async def _terminate_active(self) -> None:
        process = self._active_process
        if process is None or process.returncode is not None:
            return
        try:
            process.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            try:
                process.kill()
            except ProcessLookupError:
                return
            await process.wait()

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._claim_next_job()
            except sqlite3.Error:
                logger.exception("Could not read the compression queue")
                job = None
            if job is None:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass
                continue
            async with self._state_lock:
                if job["course_id"] in self._cancelled_courses:
                    self._requeue(job["lesson_id"], "Course deletion is in progress.")
                    continue
                self._active_course_id = job["course_id"]
                self._active_done.clear()
            try:
                await self.process_job(job)
            except Exception as error:
                logger.exception("Unexpected compression error for lesson %s", job["lesson_id"])
                self._record_failure(job["lesson_id"], str(error) or "Unexpected compression error.")
            finally:
                async with self._state_lock:
                    self._active_course_id = None
                    self._active_process = None
                    self._active_done.set()

    def _claim_next_job(self) -> dict | None:
        with database.connect(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT j.*, l.course_id, l.relative_path, l.title, c.storage_dir
                FROM compression_jobs j
                JOIN lessons l ON l.id = j.lesson_id
                JOIN courses c ON c.id = l.course_id
                WHERE j.status = 'pending'
                  AND (j.next_attempt_at IS NULL OR j.next_attempt_at <= CURRENT_TIMESTAMP)
                ORDER BY j.created_at, l.course_id, l.ordinal
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            changed = connection.execute(
                """
                UPDATE compression_jobs
                SET status = 'processing', progress = 0, started_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE lesson_id = ? AND status = 'pending'
                """,
                (row["lesson_id"],),
            ).rowcount
            return dict(row) if changed == 1 else None

    def _requeue(self, lesson_id: int, message: str, *, next_attempt: str | None = None) -> None:
        modifier = next_attempt or "+5 seconds"
        with database.connect(self.db_path) as connection:
            connection.execute(
                """
                UPDATE compression_jobs
                SET status = 'pending', progress = 0, last_error = ?,
                    next_attempt_at = datetime('now', ?), updated_at = CURRENT_TIMESTAMP
                WHERE lesson_id = ?
                """,
                (message[:1000], modifier, lesson_id),
            )

    def _record_failure(self, lesson_id: int, message: str) -> None:
        with database.connect(self.db_path) as connection:
            row = connection.execute(
                "SELECT attempts FROM compression_jobs WHERE lesson_id = ?", (lesson_id,)
            ).fetchone()
            if row is None:
                return
            attempts = row["attempts"]
            if attempts >= MAX_ATTEMPTS:
                connection.execute(
                    """
                    UPDATE compression_jobs
                    SET status = 'failed', progress = 0, last_error = ?,
                        next_attempt_at = NULL, finished_at = CURRENT_TIMESTAMP,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE lesson_id = ?
                    """,
                    (message[:1000], lesson_id),
                )
                logger.error("Compression failed permanently for lesson %s: %s", lesson_id, message)
            else:
                delay = RETRY_DELAYS.get(attempts, "+5 minutes")
                connection.execute(
                    """
                    UPDATE compression_jobs
                    SET status = 'pending', progress = 0, last_error = ?,
                        next_attempt_at = datetime('now', ?), updated_at = CURRENT_TIMESTAMP
                    WHERE lesson_id = ?
                    """,
                    (message[:1000], delay, lesson_id),
                )
                logger.warning(
                    "Compression attempt %s/%s failed for lesson %s: %s",
                    attempts,
                    MAX_ATTEMPTS,
                    lesson_id,
                    message,
                )

    def _interrupt_job(self, lesson_id: int) -> None:
        with database.connect(self.db_path) as connection:
            connection.execute(
                """
                UPDATE compression_jobs
                SET status = 'pending', attempts = MAX(attempts - 1, 0), progress = 0,
                    last_error = 'Compression was interrupted and will resume.',
                    next_attempt_at = datetime('now', '+5 seconds'),
                    updated_at = CURRENT_TIMESTAMP
                WHERE lesson_id = ?
                """,
                (lesson_id,),
            )

    async def _probe(self, source: Path) -> dict:
        try:
            process = await asyncio.create_subprocess_exec(
                *_probe_command(self.ffprobe_binary, source),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await process.communicate()
        except OSError as error:
            raise CompressionError("ffprobe could not be started.") from error
        if process.returncode != 0:
            detail = stderr.decode(errors="replace").strip().splitlines()
            raise CompressionError(detail[-1] if detail else "The source video could not be read.")
        try:
            metadata = json.loads(stdout)
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise CompressionError("ffprobe returned invalid metadata.") from error
        if not isinstance(metadata, dict):
            raise CompressionError("ffprobe returned invalid metadata.")
        return metadata

    def _increment_attempt(self, lesson_id: int) -> None:
        with database.connect(self.db_path) as connection:
            connection.execute(
                """
                UPDATE compression_jobs
                SET attempts = attempts + 1, last_error = NULL, next_attempt_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE lesson_id = ?
                """,
                (lesson_id,),
            )

    def _set_target(self, lesson_id: int, target: str, duration: float) -> None:
        with database.connect(self.db_path) as connection:
            connection.execute(
                """
                UPDATE compression_jobs
                SET target_relative_path = ?, duration = ?, updated_at = CURRENT_TIMESTAMP
                WHERE lesson_id = ?
                """,
                (target, duration, lesson_id),
            )

    def _set_progress(self, lesson_id: int, percent: float) -> None:
        with database.connect(self.db_path) as connection:
            connection.execute(
                """
                UPDATE compression_jobs SET progress = ?, updated_at = CURRENT_TIMESTAMP
                WHERE lesson_id = ? AND status = 'processing'
                """,
                (max(0, min(99.9, percent)), lesson_id),
            )

    async def _read_stderr(self, stream: asyncio.StreamReader) -> str:
        lines: deque[str] = deque(maxlen=20)
        while line := await stream.readline():
            lines.append(line.decode(errors="replace").strip())
        return "\n".join(line for line in lines if line)

    async def _transcode(
        self,
        job: dict,
        command: list[str],
        temporary: Path,
        duration: float,
        source_size: int,
    ) -> tuple[bool, str]:
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as error:
            raise CompressionError("ffmpeg could not be started.") from error
        self._active_process = process
        stderr_task = asyncio.create_task(self._read_stderr(process.stderr))
        oversized = False
        last_saved = -1
        try:
            while True:
                try:
                    line = await asyncio.wait_for(process.stdout.readline(), timeout=1)
                except asyncio.TimeoutError:
                    line = b""
                if temporary.exists() and temporary.stat().st_size > source_size * (1 - MINIMUM_SAVING_RATIO):
                    oversized = True
                    try:
                        process.terminate()
                    except ProcessLookupError:
                        pass
                    break
                if line:
                    key, _, value = line.decode(errors="replace").strip().partition("=")
                    if key == "out_time_us":
                        try:
                            percent = float(value) / 1_000_000 / duration * 100
                        except ValueError:
                            percent = 0
                        rounded = int(percent)
                        if rounded > last_saved:
                            self._set_progress(job["lesson_id"], percent)
                            last_saved = rounded
                elif process.returncode is not None:
                    break
                elif self._stop.is_set() or job["course_id"] in self._cancelled_courses:
                    try:
                        process.terminate()
                    except ProcessLookupError:
                        pass
                    break
            returncode = await process.wait()
            error_text = await stderr_task
        finally:
            if not stderr_task.done():
                stderr_task.cancel()
                with suppress(asyncio.CancelledError):
                    await stderr_task
            self._active_process = None
        if oversized:
            return False, "The original is already sufficiently compact."
        if self._stop.is_set() or job["course_id"] in self._cancelled_courses:
            raise asyncio.CancelledError
        if returncode != 0:
            detail = error_text.splitlines()[-1] if error_text else "ffmpeg exited with an error."
            raise CompressionError(detail)
        return True, ""

    async def process_job(self, job: dict) -> None:
        lesson_id = job["lesson_id"]
        target_relative: str | None = None
        temporary: Path | None = None
        target: Path | None = None
        try:
            course_root = storage.safe_course_directory(
                self.courses_root, job["storage_dir"], must_exist=True
            )
            source = storage.safe_child(course_root, job["relative_path"], must_exist=True)
            source_size = source.stat().st_size
            if shutil.disk_usage(course_root).free < source_size + MINIMUM_FREE_SPACE:
                logger.info("Compression is waiting for disk space for lesson %s", lesson_id)
                self._requeue(lesson_id, "Not enough free disk space; waiting before retry.", next_attempt="+5 minutes")
                return

            self._increment_attempt(lesson_id)
            logger.info("Optimizing lesson %s (%s)", lesson_id, job["title"])
            metadata = await self._probe(source)
            if self._stop.is_set() or job["course_id"] in self._cancelled_courses:
                raise asyncio.CancelledError
            duration = _duration(metadata)
            target_relative = _output_relative_path(course_root, job["relative_path"])
            temporary_relative = _temporary_relative_path(target_relative, lesson_id)
            target = storage.safe_child(course_root, target_relative)
            temporary = storage.safe_child(course_root, temporary_relative)
            self._set_target(lesson_id, target_relative, duration)
            command, audio_count, subtitle_count = _ffmpeg_command(
                self.ffmpeg_binary, source, temporary, metadata
            )
            useful, reason = await self._transcode(job, command, temporary, duration, source_size)
            if not useful:
                temporary.unlink(missing_ok=True)
                with database.connect(self.db_path) as connection:
                    connection.execute(
                        """
                        UPDATE compression_jobs
                        SET status = 'skipped', progress = 100, target_relative_path = NULL,
                            output_size = NULL, last_error = ?, finished_at = CURRENT_TIMESTAMP,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE lesson_id = ?
                        """,
                        (reason, lesson_id),
                    )
                logger.info("Kept the original for lesson %s because it is already compact", lesson_id)
                return

            output_metadata = await self._probe(temporary)
            self._verify_output(output_metadata, audio_count, subtitle_count)
            output_size = temporary.stat().st_size
            if output_size > source_size * (1 - MINIMUM_SAVING_RATIO):
                temporary.unlink(missing_ok=True)
                with database.connect(self.db_path) as connection:
                    connection.execute(
                        """
                        UPDATE compression_jobs
                        SET status = 'skipped', progress = 100, target_relative_path = NULL,
                            output_size = ?, last_error = 'The original is already sufficiently compact.',
                            finished_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                        WHERE lesson_id = ?
                        """,
                        (output_size, lesson_id),
                    )
                logger.info("Kept the original for lesson %s because the candidate saved less than 5%%", lesson_id)
                return

            os.replace(temporary, target)
            with database.connect(self.db_path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                changed = connection.execute(
                    """
                    UPDATE lessons
                    SET relative_path = ?, media_type = 'video/mp4', file_size = ?
                    WHERE id = ? AND relative_path = ?
                    """,
                    (target_relative, output_size, lesson_id, job["relative_path"]),
                ).rowcount
                if changed != 1:
                    raise CompressionError("The lesson changed while it was being optimized.")
                connection.execute(
                    """
                    UPDATE compression_jobs
                    SET status = 'completed', progress = 100, output_size = ?, last_error = NULL,
                        finished_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                    WHERE lesson_id = ?
                    """,
                    (output_size, lesson_id),
                )
                connection.commit()
            _safe_unlink(course_root, job["relative_path"])
            try:
                storage.remove_tree(self.compatibility_root / f"course-{job['course_id']}")
            except OSError:
                pass
            logger.info(
                "Optimized lesson %s: %s -> %s bytes",
                lesson_id,
                source_size,
                output_size,
            )
        except asyncio.CancelledError:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            if target is not None and target_relative is not None:
                target.unlink(missing_ok=True)
            self._interrupt_job(lesson_id)
        except (
            CompressionError,
            KeyError,
            OSError,
            sqlite3.Error,
            TypeError,
            ValueError,
            storage.InvalidPath,
        ) as error:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            # A target installed before a failed transaction is not referenced by
            # the lesson and is therefore safe to remove.
            if target is not None:
                with database.connect(self.db_path) as connection:
                    current = connection.execute(
                        "SELECT relative_path FROM lessons WHERE id = ?", (lesson_id,)
                    ).fetchone()
                if current is not None and current["relative_path"] != target_relative:
                    target.unlink(missing_ok=True)
            self._record_failure(lesson_id, str(error) or "Video compression failed.")

    @staticmethod
    def _verify_output(metadata: dict, audio_count: int, subtitle_count: int) -> None:
        streams = metadata.get("streams", [])
        videos = [stream for stream in streams if stream.get("codec_type") == "video"]
        audios = [stream for stream in streams if stream.get("codec_type") == "audio"]
        subtitles = [stream for stream in streams if stream.get("codec_type") == "subtitle"]
        if not videos or videos[0].get("codec_name") != "h264":
            raise CompressionError("The generated file does not contain H.264 video.")
        width = int(videos[0].get("width") or 0)
        height = int(videos[0].get("height") or 0)
        if width <= 0 or height <= 0 or width > MAX_WIDTH or height > MAX_HEIGHT:
            raise CompressionError("The generated video dimensions are invalid.")
        if videos[0].get("pix_fmt") != "yuv420p":
            raise CompressionError("The generated video has an incompatible pixel format.")
        if len(audios) != audio_count or any(stream.get("codec_name") != "aac" for stream in audios):
            raise CompressionError("One or more audio tracks were not preserved as AAC.")
        if len(subtitles) != subtitle_count or any(
            stream.get("codec_name") != "mov_text" for stream in subtitles
        ):
            raise CompressionError("One or more compatible subtitle tracks were not preserved.")
        _duration(metadata)
