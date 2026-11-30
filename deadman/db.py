"""SQLite 저장소. 데이터는 %LOCALAPPDATA%\\DeadmanSwitch 에 둔다 (DMS_DATA_DIR 로 변경 가능)."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    id                     INTEGER PRIMARY KEY CHECK (id = 1),
    owner_name             TEXT    NOT NULL DEFAULT '',
    interval_hours         INTEGER NOT NULL DEFAULT 24,
    response_window_hours  INTEGER NOT NULL DEFAULT 48,
    template               TEXT    NOT NULL,
    sms_provider           TEXT    NOT NULL DEFAULT 'console',
    solapi_api_key         TEXT    NOT NULL DEFAULT '',
    solapi_api_secret      TEXT    NOT NULL DEFAULT '',
    sms_sender             TEXT    NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS state (
    id                  INTEGER PRIMARY KEY CHECK (id = 1),
    status              TEXT NOT NULL DEFAULT 'disarmed',
    last_checkin_at     TEXT,
    prompt_started_at   TEXT,
    unanswered_seconds  REAL NOT NULL DEFAULT 0,
    last_tick_at        TEXT,
    triggered_at        TEXT,
    funeral_info        TEXT,
    sent_at             TEXT
);

CREATE TABLE IF NOT EXISTS contacts (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    name    TEXT NOT NULL,
    phone   TEXT NOT NULL UNIQUE,
    memo    TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS dispatches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id  INTEGER,
    name        TEXT NOT NULL,
    phone       TEXT NOT NULL UNIQUE,
    text        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    error       TEXT,
    provider_id TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      TEXT NOT NULL,
    kind    TEXT NOT NULL,
    detail  TEXT NOT NULL DEFAULT ''
);
"""

DEFAULT_TEMPLATE = """[부고] {owner_name}님께서 별세하셨기에 삼가 알려드립니다.

빈소: {funeral_hall}
발인: {departure}
장지: {burial}
상주: {chief_mourner}

{note}"""


def data_dir() -> Path:
    base = os.getenv("DMS_DATA_DIR") or os.path.join(
        os.getenv("LOCALAPPDATA") or os.path.expanduser("~"), "DeadmanSwitch"
    )
    path = Path(base)
    path.mkdir(parents=True, exist_ok=True)
    return path


def default_db_path() -> str:
    return str(data_dir() / "deadman.sqlite3")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def parse_iso(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def connect(db_path: str) -> sqlite3.Connection:
    # 발송은 UI를 멈추지 않도록 작업 스레드에서 돌린다. 연결은 작업마다 새로 연다.
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db(db_path: str) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO settings (id, template) VALUES (1, ?)", (DEFAULT_TEMPLATE,)
        )
        conn.execute("INSERT OR IGNORE INTO state (id) VALUES (1)")
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def log_event(conn: sqlite3.Connection, kind: str, detail: str = "") -> None:
    conn.execute(
        "INSERT INTO events (at, kind, detail) VALUES (?, ?, ?)", (iso(now_utc()), kind, detail)
    )
