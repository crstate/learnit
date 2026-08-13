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
