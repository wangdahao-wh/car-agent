"""会话元数据存储（sessions.sqlite）。

只存列表页所需的元数据（title / 时间）；消息本体由 LangGraph
checkpoint 托管（graph.sqlite），见 SDD 5.1 / 5.2。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
DB_PATH = ROOT / "data" / "sessions.sqlite"


def _iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = _conn()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id         TEXT PRIMARY KEY,
                user_id    TEXT NOT NULL,
                title      TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def create_session(session_id: str, title: str, user_id: str = "default") -> None:
    now = _iso()
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO sessions (id, user_id, title, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, user_id, title, now, now),
        )
        conn.commit()
    finally:
        conn.close()


def list_sessions() -> list[dict]:
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT id, title, updated_at FROM sessions ORDER BY updated_at DESC"
        ).fetchall()
        return [
            {"id": r["id"], "title": r["title"], "updated_at": r["updated_at"]}
            for r in rows
        ]
    finally:
        conn.close()


def get_session(session_id: str) -> dict | None:
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT id, title, created_at, updated_at FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "title": row["title"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
    finally:
        conn.close()


def touch(session_id: str, title: str | None = None) -> None:
    conn = _conn()
    try:
        if title is not None:
            conn.execute(
                "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?",
                (title, _iso(), session_id),
            )
        else:
            conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (_iso(), session_id),
            )
        conn.commit()
    finally:
        conn.close()


def delete_session(session_id: str) -> None:
    conn = _conn()
    try:
        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        conn.commit()
    finally:
        conn.close()
