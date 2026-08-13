from __future__ import annotations

import sqlite3
from pathlib import Path


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS courses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    storage_dir TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    relative_path TEXT NOT NULL,
    title TEXT NOT NULL,
    section TEXT NOT NULL,
    media_type TEXT NOT NULL,
    file_size INTEGER NOT NULL CHECK (file_size >= 0),
    ordinal INTEGER NOT NULL,
    position REAL NOT NULL DEFAULT 0 CHECK (position >= 0),
    duration REAL NOT NULL DEFAULT 0 CHECK (duration >= 0),
    completed INTEGER NOT NULL DEFAULT 0 CHECK (completed IN (0, 1)),
    manual_completion INTEGER CHECK (manual_completion IN (0, 1)),
    updated_at TEXT,
    last_watched_at TEXT,
    UNIQUE(course_id, relative_path)
);

CREATE INDEX IF NOT EXISTS idx_lessons_course_ordinal
    ON lessons(course_id, ordinal);

CREATE TABLE IF NOT EXISTS upload_sessions (
    id TEXT PRIMARY KEY,
    course_name TEXT NOT NULL COLLATE NOCASE,
    storage_dir TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_upload_sessions_course_name
    ON upload_sessions(course_name);

CREATE TABLE IF NOT EXISTS upload_files (
    upload_id TEXT NOT NULL REFERENCES upload_sessions(id) ON DELETE CASCADE,
    relative_path TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    file_size INTEGER NOT NULL CHECK (file_size >= 0),
    uploaded INTEGER NOT NULL DEFAULT 0 CHECK (uploaded IN (0, 1)),
    PRIMARY KEY(upload_id, relative_path)
);

CREATE TABLE IF NOT EXISTS compression_jobs (
    lesson_id INTEGER PRIMARY KEY REFERENCES lessons(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'processing', 'completed', 'skipped', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 3),
    progress REAL NOT NULL DEFAULT 0 CHECK (progress BETWEEN 0 AND 100),
    source_relative_path TEXT NOT NULL,
    target_relative_path TEXT,
    source_size INTEGER NOT NULL CHECK (source_size >= 0),
    output_size INTEGER,
    duration REAL,
    last_error TEXT,
    next_attempt_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_compression_jobs_queue
    ON compression_jobs(status, next_attempt_at, created_at);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db_path, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    return connection


def initialize(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(SCHEMA)
        lesson_columns = {row["name"] for row in connection.execute("PRAGMA table_info(lessons)")}
        if "manual_completion" not in lesson_columns:
            connection.execute(
                "ALTER TABLE lessons ADD COLUMN manual_completion INTEGER "
                "CHECK (manual_completion IN (0, 1))"
            )
        if "last_watched_at" not in lesson_columns:
            connection.execute("ALTER TABLE lessons ADD COLUMN last_watched_at TEXT")

        session_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(upload_sessions)")
        }
        if "storage_dir" not in session_columns:
            connection.execute("ALTER TABLE upload_sessions ADD COLUMN storage_dir TEXT")
            connection.execute(
                "UPDATE upload_sessions SET storage_dir = course_name WHERE storage_dir IS NULL"
            )

        file_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(upload_files)")
        }
        if "storage_path" not in file_columns:
            connection.execute("ALTER TABLE upload_files ADD COLUMN storage_path TEXT")
            connection.execute(
                "UPDATE upload_files SET storage_path = relative_path WHERE storage_path IS NULL"
            )

        connection.execute(
            """
            UPDATE lessons SET last_watched_at = updated_at
            WHERE last_watched_at IS NULL AND updated_at IS NOT NULL AND position > 0
            """
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_upload_sessions_storage_dir
            ON upload_sessions(storage_dir) WHERE storage_dir IS NOT NULL
            """
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_upload_files_storage_path
            ON upload_files(upload_id, storage_path) WHERE storage_path IS NOT NULL
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_lessons_continue
            ON lessons(course_id, completed, last_watched_at)
            """
        )
        # A process can disappear at any point during FFmpeg execution. Filesystem
        # reconciliation runs during application startup; the database half is
        # returned to the durable queue here.
        connection.execute(
            """
            UPDATE compression_jobs
            SET status = 'pending', progress = 0, next_attempt_at = NULL,
                last_error = 'Compression was interrupted and will resume.',
                updated_at = CURRENT_TIMESTAMP
            WHERE status = 'processing'
            """
        )
        # INSERT OR IGNORE is both the legacy migration and the invariant for
        # lessons created before compression support existed.
        connection.execute(
            """
            INSERT OR IGNORE INTO compression_jobs(
                lesson_id, source_relative_path, source_size
            )
            SELECT id, relative_path, file_size FROM lessons
            """
        )
