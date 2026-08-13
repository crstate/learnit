from __future__ import annotations

import math
import os
import sqlite3
import uuid
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator

from . import compression, database, storage
from .version import APP_VERSION


APP_ROOT = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(APP_ROOT / "templates"))
templates.env.globals["app_version"] = APP_VERSION


class UploadFileSpec(BaseModel):
    path: str
    size: int = Field(ge=0)

    @field_validator("path")
    @classmethod
    def valid_path(cls, value: str) -> str:
        try:
            return storage.validate_relative_path(value)
        except storage.InvalidPath as error:
            raise ValueError(str(error)) from error


class UploadManifest(BaseModel):
    course_name: str
    files: list[UploadFileSpec] = Field(min_length=1, max_length=100_000)

    @field_validator("course_name")
    @classmethod
    def valid_course_name(cls, value: str) -> str:
        try:
            return storage.validate_course_name(value)
        except storage.InvalidPath as error:
            raise ValueError(str(error)) from error


class ProgressUpdate(BaseModel):
    position: float = Field(ge=0)
    duration: float = Field(ge=0)

    @field_validator("position", "duration")
    @classmethod
    def finite_number(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("Playback values must be finite numbers.")
        return value


class CompletionUpdate(BaseModel):
    completed: bool


def _course_summary(row: sqlite3.Row) -> dict:
    lessons = row["lesson_count"]
    completed = row["completed_count"]
    percent = round((completed / lessons) * 100) if lessons else 0
    return {**dict(row), "progress_percent": percent}


def _list_courses(db_path: Path) -> list[dict]:
    with database.connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT c.*, COUNT(l.id) AS lesson_count,
                   COALESCE(SUM(l.completed), 0) AS completed_count
            FROM courses c
            LEFT JOIN lessons l ON l.course_id = c.id
            GROUP BY c.id
            ORDER BY c.name COLLATE NOCASE
            """
        ).fetchall()
        continue_rows = connection.execute(
            """
            SELECT id, course_id, title, section, position, duration, last_watched_at
            FROM lessons
            WHERE completed = 0
              AND position > 0
              AND duration > 0
              AND position < duration
              AND last_watched_at IS NOT NULL
            ORDER BY course_id, last_watched_at DESC, id DESC
            """
        ).fetchall()
    continue_by_course: dict[int, dict] = {}
    for row in continue_rows:
        continue_by_course.setdefault(row["course_id"], dict(row))
    courses = []
    for row in rows:
        course = _course_summary(row)
        course["continue_lesson"] = continue_by_course.get(row["id"])
        courses.append(course)
    return courses


def _get_course(db_path: Path, course_id: int) -> tuple[dict, list[dict]]:
    with database.connect(db_path) as connection:
        course_row = connection.execute(
            """
            SELECT c.*, COUNT(l.id) AS lesson_count,
                   COALESCE(SUM(l.completed), 0) AS completed_count
            FROM courses c
            LEFT JOIN lessons l ON l.course_id = c.id
            WHERE c.id = ?
            GROUP BY c.id
            """,
            (course_id,),
        ).fetchone()
        if course_row is None:
            raise HTTPException(status_code=404, detail="Course not found.")
        lesson_rows = connection.execute(
            "SELECT * FROM lessons WHERE course_id = ? ORDER BY ordinal",
            (course_id,),
        ).fetchall()
    return _course_summary(course_row), [dict(row) for row in lesson_rows]


def _sections(lessons: list[dict]) -> list[dict]:
    grouped: dict[str, list[dict]] = {}
    for lesson in lessons:
        grouped.setdefault(lesson["section"], []).append(lesson)
    return [{"name": name, "lessons": items} for name, items in grouped.items()]


def _get_lesson(db_path: Path, lesson_id: int) -> tuple[dict, dict, dict | None, dict | None, list[dict]]:
    with database.connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT l.*, c.name AS course_name, c.storage_dir
            FROM lessons l JOIN courses c ON c.id = l.course_id
            WHERE l.id = ?
            """,
            (lesson_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Lesson not found.")
        lesson = dict(row)
        siblings = [dict(item) for item in connection.execute(
            "SELECT id, title, section, completed, ordinal FROM lessons WHERE course_id = ? ORDER BY ordinal",
            (lesson["course_id"],),
        ).fetchall()]
    index = next(i for i, item in enumerate(siblings) if item["id"] == lesson_id)
    previous_lesson = siblings[index - 1] if index > 0 else None
    next_lesson = siblings[index + 1] if index + 1 < len(siblings) else None
    course = {"id": lesson["course_id"], "name": lesson["course_name"]}
    return lesson, course, previous_lesson, next_lesson, siblings


def _cleanup_stale_uploads(db_path: Path, uploads_root: Path) -> None:
    with database.connect(db_path) as connection:
        stale = connection.execute(
            "SELECT id FROM upload_sessions WHERE created_at < datetime('now', '-24 hours')"
        ).fetchall()
        for row in stale:
            storage.remove_tree(uploads_root / row["id"])
            connection.execute("DELETE FROM upload_sessions WHERE id = ?", (row["id"],))
        active = {row["id"] for row in connection.execute("SELECT id FROM upload_sessions")}
    for child in uploads_root.iterdir():
        if child.is_dir() and child.name not in active:
            storage.remove_tree(child)


def create_app(
    data_dir: str | Path | None = None,
    *,
    compression_enabled: bool = True,
    ffmpeg_binary: str = "ffmpeg",
    ffprobe_binary: str = "ffprobe",
) -> FastAPI:
    configured_data = Path(data_dir or os.getenv("DATA_DIR", "/data")).resolve()
    db_path = configured_data / "app.db"
    courses_root = configured_data / "courses"
    uploads_root = configured_data / ".uploads"
    trash_root = configured_data / ".trash"
    compatibility_root = configured_data / ".compatible"
    compression_worker = compression.CompressionWorker(
        db_path,
        courses_root,
        compatibility_root,
        ffmpeg_binary=ffmpeg_binary,
        ffprobe_binary=ffprobe_binary,
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        for directory in (configured_data, courses_root, uploads_root, trash_root, compatibility_root):
            directory.mkdir(parents=True, exist_ok=True)
        database.initialize(db_path)
        _cleanup_stale_uploads(db_path, uploads_root)
        compression.recover_interrupted_jobs(db_path, courses_root)
        if compression_enabled:
            compression_worker.start()
        try:
            yield
        finally:
            if compression_enabled:
                await compression_worker.stop()

    application = FastAPI(title="LearnIT", lifespan=lifespan)
    application.state.db_path = db_path
    application.state.courses_root = courses_root
    application.state.uploads_root = uploads_root
    application.state.trash_root = trash_root
    application.state.compatibility_root = compatibility_root
    application.state.compression_worker = compression_worker
    application.mount("/static", StaticFiles(directory=str(APP_ROOT / "static")), name="static")

    @application.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; script-src 'self'; "
            "img-src 'self' data:; media-src 'self' blob:; connect-src 'self'"
        )
        return response

    @application.get("/", response_class=HTMLResponse)
    async def library_page(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="library.html",
            context={"courses": _list_courses(db_path)},
        )

    @application.get("/courses/{course_id}", response_class=HTMLResponse)
    async def course_page(request: Request, course_id: int):
        course, lessons = _get_course(db_path, course_id)
        return templates.TemplateResponse(
            request=request,
            name="course.html",
            context={"course": course, "sections": _sections(lessons)},
        )

    @application.get("/lessons/{lesson_id}", response_class=HTMLResponse)
    async def lesson_page(request: Request, lesson_id: int):
        lesson, course, previous_lesson, next_lesson, siblings = _get_lesson(db_path, lesson_id)
        return templates.TemplateResponse(
            request=request,
            name="watch.html",
            context={
                "lesson": lesson,
                "course": course,
                "previous_lesson": previous_lesson,
                "next_lesson": next_lesson,
                "sections": _sections(siblings),
                "resume_position": 0 if lesson["completed"] else lesson["position"],
            },
        )

    @application.get("/health")
    async def health():
        try:
            with database.connect(db_path) as connection:
                connection.execute("SELECT 1").fetchone()
            return {"status": "ok"}
        except sqlite3.Error as error:
            raise HTTPException(status_code=503, detail="Database unavailable.") from error

    @application.get("/api/compression")
    async def get_compression_status():
        return compression.compression_status(db_path)

    @application.post("/api/uploads", status_code=201)
    async def create_upload(manifest: UploadManifest):
        paths = [item.path for item in manifest.files]
        if len(paths) != len(set(paths)):
            raise HTTPException(status_code=422, detail="The upload manifest contains duplicate paths.")
        if not any(storage.video_media_type(path) for path in paths):
            supported = ", ".join(sorted(storage.SUPPORTED_VIDEO_TYPES))
            raise HTTPException(
                status_code=422,
                detail=f"No supported videos were found. Supported extensions: {supported}.",
            )
        try:
            storage_paths = storage.build_storage_paths(paths)
        except storage.InvalidPath as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

        upload_id = str(uuid.uuid4())
        stage = uploads_root / upload_id
        connection = database.connect(db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            duplicate = connection.execute(
                "SELECT 1 FROM courses WHERE name = ? UNION SELECT 1 FROM upload_sessions WHERE course_name = ?",
                (manifest.course_name, manifest.course_name),
            ).fetchone()
            if duplicate:
                raise HTTPException(status_code=409, detail="A course with this name already exists.")
            reserved_storage = {
                row["storage_dir"].casefold()
                for row in connection.execute(
                    """
                    SELECT storage_dir FROM courses
                    UNION ALL
                    SELECT storage_dir FROM upload_sessions WHERE storage_dir IS NOT NULL
                    """
                )
            }
            reserved_storage.update(child.name.casefold() for child in courses_root.iterdir())
            preferred_storage = storage.normalize_storage_component(manifest.course_name, "course")
            storage_dir = storage.unique_storage_component(preferred_storage, reserved_storage)
            final_path = storage.safe_course_directory(courses_root, storage_dir)
            if final_path.exists():
                raise HTTPException(status_code=409, detail="A course storage directory already exists.")
            stage.mkdir(mode=0o750)
            connection.execute(
                "INSERT INTO upload_sessions(id, course_name, storage_dir) VALUES (?, ?, ?)",
                (upload_id, manifest.course_name, storage_dir),
            )
            connection.executemany(
                """
                INSERT INTO upload_files(upload_id, relative_path, storage_path, file_size)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (upload_id, item.path, storage_paths[item.path], item.size)
                    for item in manifest.files
                ],
            )
            connection.commit()
        except HTTPException:
            connection.rollback()
            storage.remove_tree(stage)
            raise
        except (sqlite3.Error, OSError) as error:
            connection.rollback()
            storage.remove_tree(stage)
            raise HTTPException(status_code=500, detail="Could not create the upload session.") from error
        finally:
            connection.close()
        return {
            "upload_id": upload_id,
            "file_count": len(manifest.files),
            "total_bytes": sum(item.size for item in manifest.files),
        }

    @application.put("/api/uploads/{upload_id}/files")
    async def upload_file(request: Request, upload_id: str, path: str = Query(...)):
        try:
            normalized = storage.validate_relative_path(path)
            uuid.UUID(upload_id)
        except (storage.InvalidPath, ValueError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

        with database.connect(db_path) as connection:
            file_row = connection.execute(
                """
                SELECT f.file_size, f.uploaded, f.storage_path FROM upload_files f
                JOIN upload_sessions s ON s.id = f.upload_id
                WHERE f.upload_id = ? AND f.relative_path = ?
                """,
                (upload_id, normalized),
            ).fetchone()
        if file_row is None:
            raise HTTPException(status_code=404, detail="Upload session or declared file not found.")
        if file_row["uploaded"]:
            raise HTTPException(status_code=409, detail="This file was already uploaded.")

        expected_size = file_row["file_size"]
        try:
            destination = storage.safe_child(uploads_root / upload_id, file_row["storage_path"])
        except storage.InvalidPath as error:
            raise HTTPException(status_code=409, detail="The upload storage path is invalid.") from error
        destination.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        try:
            with destination.open("xb") as output:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > expected_size:
                        raise HTTPException(status_code=413, detail="The uploaded file is larger than declared.")
                    output.write(chunk)
            if written != expected_size:
                raise HTTPException(status_code=400, detail="The uploaded file size does not match the manifest.")
            with database.connect(db_path) as connection:
                changed = connection.execute(
                    "UPDATE upload_files SET uploaded = 1 WHERE upload_id = ? AND relative_path = ? AND uploaded = 0",
                    (upload_id, normalized),
                ).rowcount
                if changed != 1:
                    raise HTTPException(status_code=409, detail="The upload session changed while writing the file.")
        except HTTPException:
            destination.unlink(missing_ok=True)
            raise
        except (OSError, sqlite3.Error) as error:
            destination.unlink(missing_ok=True)
            raise HTTPException(status_code=500, detail="Could not store the uploaded file.") from error
        return {"path": normalized, "bytes": written}

    @application.post("/api/uploads/{upload_id}/complete", status_code=201)
    async def complete_upload(upload_id: str):
        try:
            uuid.UUID(upload_id)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Invalid upload ID.") from error

        stage = uploads_root / upload_id
        connection = database.connect(db_path)
        final_path: Path | None = None
        moved = False
        try:
            connection.execute("BEGIN IMMEDIATE")
            session = connection.execute(
                "SELECT course_name, storage_dir FROM upload_sessions WHERE id = ?", (upload_id,)
            ).fetchone()
            if session is None:
                raise HTTPException(status_code=404, detail="Upload session not found.")
            files = connection.execute(
                """
                SELECT relative_path, storage_path, file_size, uploaded
                FROM upload_files WHERE upload_id = ?
                """,
                (upload_id,),
            ).fetchall()
            if not files or any(not row["uploaded"] for row in files):
                raise HTTPException(status_code=409, detail="Not all declared files have been uploaded.")
            for row in files:
                candidate = storage.safe_child(stage, row["storage_path"], must_exist=True)
                if not candidate.is_file() or candidate.stat().st_size != row["file_size"]:
                    raise HTTPException(status_code=409, detail="An uploaded file is missing or has changed.")

            course_name = session["course_name"]
            storage_dir = session["storage_dir"]
            final_path = storage.safe_course_directory(courses_root, storage_dir)
            if final_path.exists() or connection.execute(
                "SELECT 1 FROM courses WHERE name = ?", (course_name,)
            ).fetchone():
                raise HTTPException(status_code=409, detail="A course with this name already exists.")

            video_files = [row for row in files if storage.video_media_type(row["relative_path"])]
            video_files.sort(key=lambda row: storage.natural_key(row["relative_path"]))
            storage.atomic_move(stage, final_path)
            moved = True
            cursor = connection.execute(
                "INSERT INTO courses(name, storage_dir) VALUES (?, ?)", (course_name, storage_dir)
            )
            course_id = cursor.lastrowid
            lesson_records = []
            for ordinal, row in enumerate(video_files):
                original_path = row["relative_path"]
                storage_path = row["storage_path"]
                pure_path = PurePosixPath(original_path)
                section = " / ".join(pure_path.parent.parts) if pure_path.parent.parts else "Course lessons"
                lesson_records.append((
                    course_id,
                    storage_path,
                    pure_path.stem,
                    section,
                    storage.video_media_type(original_path),
                    row["file_size"],
                    ordinal,
                ))
            connection.executemany(
                """
                INSERT INTO lessons(course_id, relative_path, title, section, media_type, file_size, ordinal)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                lesson_records,
            )
            connection.execute(
                """
                INSERT INTO compression_jobs(lesson_id, source_relative_path, source_size)
                SELECT id, relative_path, file_size FROM lessons WHERE course_id = ?
                """,
                (course_id,),
            )
            connection.execute("DELETE FROM upload_sessions WHERE id = ?", (upload_id,))
            connection.commit()
        except HTTPException:
            connection.rollback()
            if moved and final_path is not None and final_path.exists() and not stage.exists():
                storage.atomic_move(final_path, stage)
            raise
        except (OSError, sqlite3.Error) as error:
            connection.rollback()
            if moved and final_path is not None and final_path.exists() and not stage.exists():
                storage.atomic_move(final_path, stage)
            raise HTTPException(status_code=500, detail="Could not finalize the course.") from error
        finally:
            connection.close()
        compression_worker.wake()
        return {"course_id": course_id, "lesson_count": len(video_files)}

    @application.delete("/api/uploads/{upload_id}", status_code=204)
    async def cancel_upload(upload_id: str):
        try:
            uuid.UUID(upload_id)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Invalid upload ID.") from error
        with database.connect(db_path) as connection:
            exists = connection.execute("SELECT 1 FROM upload_sessions WHERE id = ?", (upload_id,)).fetchone()
            if not exists:
                raise HTTPException(status_code=404, detail="Upload session not found.")
            connection.execute("DELETE FROM upload_sessions WHERE id = ?", (upload_id,))
        storage.remove_tree(uploads_root / upload_id)
        return Response(status_code=204)

    @application.put("/api/lessons/{lesson_id}/progress")
    async def update_progress(lesson_id: int, update: ProgressUpdate):
        with database.connect(db_path) as connection:
            current = connection.execute(
                "SELECT position, duration, completed, manual_completion FROM lessons WHERE id = ?",
                (lesson_id,),
            ).fetchone()
            if current is None:
                raise HTTPException(status_code=404, detail="Lesson not found.")
            duration = update.duration if update.duration > 0 else current["duration"]
            supplied_position = min(update.position, duration) if duration > 0 else update.position
            position = max(current["position"], supplied_position)
            if current["manual_completion"] is not None:
                completed = bool(current["manual_completion"])
            else:
                completed = bool(current["completed"] or (duration > 0 and position / duration >= 0.9))
            connection.execute(
                """
                UPDATE lessons
                SET position = ?, duration = ?, completed = ?,
                    updated_at = CURRENT_TIMESTAMP,
                    last_watched_at = strftime('%Y-%m-%d %H:%M:%f', 'now')
                WHERE id = ?
                """,
                (position, duration, int(completed), lesson_id),
            )
        return {"position": position, "duration": duration, "completed": completed}

    @application.put("/api/lessons/{lesson_id}/completion")
    async def update_completion(lesson_id: int, update: CompletionUpdate):
        with database.connect(db_path) as connection:
            changed = connection.execute(
                """
                UPDATE lessons
                SET completed = ?, manual_completion = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (int(update.completed), int(update.completed), lesson_id),
            ).rowcount
            if changed != 1:
                raise HTTPException(status_code=404, detail="Lesson not found.")
        return {"completed": update.completed, "manual": True}

    async def video_response(lesson_id: int, range_header: str | None, user_agent: str, head_only: bool):
        with database.connect(db_path) as connection:
            lesson = connection.execute(
                """
                SELECT l.id, l.course_id, l.relative_path, l.media_type, c.storage_dir
                FROM lessons l JOIN courses c ON c.id = l.course_id WHERE l.id = ?
                """,
                (lesson_id,),
            ).fetchone()
        if lesson is None:
            raise HTTPException(status_code=404, detail="Lesson not found.")
        try:
            course_dir = storage.safe_course_directory(courses_root, lesson["storage_dir"], must_exist=True)
            file_path = storage.safe_child(course_dir, lesson["relative_path"], must_exist=True)
        except (storage.InvalidPath, FileNotFoundError, OSError) as error:
            raise HTTPException(status_code=404, detail="Lesson file not found.") from error
        if not file_path.is_file():
            raise HTTPException(status_code=404, detail="Lesson file not found.")

        media_type = lesson["media_type"]
        if storage.needs_ios_remux(lesson["relative_path"], user_agent):
            compatible_path = compatibility_root / f"course-{lesson['course_id']}" / f"lesson-{lesson['id']}.mp4"
            try:
                file_path = await asyncio.to_thread(storage.ensure_ios_mp4, file_path, compatible_path)
                media_type = "video/mp4"
            except storage.MediaCompatibilityError as error:
                raise HTTPException(status_code=415, detail=str(error)) from error

        total = file_path.stat().st_size
        start, end, status_code = 0, max(total - 1, 0), 200
        headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, no-cache"}
        if range_header is not None:
            try:
                if not range_header.startswith("bytes=") or "," in range_header or total == 0:
                    raise ValueError
                value = range_header[6:]
                first, separator, last = value.partition("-")
                if not separator:
                    raise ValueError
                if first:
                    start = int(first)
                    end = int(last) if last else total - 1
                    if start < 0 or start >= total or end < start:
                        raise ValueError
                    end = min(end, total - 1)
                else:
                    suffix = int(last)
                    if suffix <= 0:
                        raise ValueError
                    start = max(total - suffix, 0)
                    end = total - 1
                status_code = 206
                headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            except (ValueError, TypeError):
                return Response(
                    status_code=416,
                    headers={"Accept-Ranges": "bytes", "Content-Range": f"bytes */{total}"},
                )
        length = end - start + 1 if total else 0
        headers["Content-Length"] = str(length)
        if head_only:
            return Response(status_code=status_code, headers=headers, media_type=media_type)
        return StreamingResponse(
            storage.iter_file(file_path, start, length),
            status_code=status_code,
            headers=headers,
            media_type=media_type,
        )

    @application.get("/api/lessons/{lesson_id}/video")
    async def stream_video(request: Request, lesson_id: int):
        return await video_response(
            lesson_id, request.headers.get("range"), request.headers.get("user-agent", ""), False
        )

    @application.head("/api/lessons/{lesson_id}/video")
    async def head_video(request: Request, lesson_id: int):
        return await video_response(
            lesson_id, request.headers.get("range"), request.headers.get("user-agent", ""), True
        )

    @application.delete("/api/courses/{course_id}", status_code=204)
    async def delete_course(course_id: int):
        await compression_worker.cancel_course(course_id)
        connection = database.connect(db_path)
        original: Path | None = None
        trashed: Path | None = None
        try:
            connection.execute("BEGIN IMMEDIATE")
            course = connection.execute(
                "SELECT storage_dir FROM courses WHERE id = ?", (course_id,)
            ).fetchone()
            if course is None:
                raise HTTPException(status_code=404, detail="Course not found.")
            original = storage.safe_course_directory(courses_root, course["storage_dir"])
            if original.exists():
                trashed = trash_root / f"course-{course_id}-{uuid.uuid4()}"
                storage.atomic_move(original, trashed)
            connection.execute("DELETE FROM courses WHERE id = ?", (course_id,))
            connection.commit()
        except HTTPException:
            connection.rollback()
            raise
        except (OSError, sqlite3.Error, storage.InvalidPath) as error:
            connection.rollback()
            if trashed is not None and trashed.exists() and original is not None and not original.exists():
                storage.atomic_move(trashed, original)
            raise HTTPException(status_code=500, detail="Could not delete the course.") from error
        finally:
            connection.close()
            await compression_worker.release_course(course_id)
        if trashed is not None:
            storage.remove_tree(trashed)
        storage.remove_tree(compatibility_root / f"course-{course_id}")
        return Response(status_code=204)

    @application.exception_handler(404)
    async def not_found(request: Request, exception: HTTPException):
        if request.url.path.startswith("/api/"):
            return JSONResponse(status_code=404, content={"detail": exception.detail})
        return templates.TemplateResponse(
            request=request,
            name="404.html",
            context={"message": exception.detail},
            status_code=404,
        )

    return application


app = create_app()
