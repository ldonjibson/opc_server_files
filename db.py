"""
db.py
Shared SQLite access layer used by both webhook_server.py and processor.py.

Schema:
    payloads(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        received_at TEXT NOT NULL,      -- ISO-8601 UTC timestamp
        source_ip   TEXT,
        headers     TEXT,               -- JSON-encoded request headers
        payload     TEXT NOT NULL,      -- JSON-encoded request body (raw text if not JSON)
        processed   INTEGER NOT NULL DEFAULT 0,
        processed_at TEXT,
        error       TEXT                -- last processing error, if any
    )
"""

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

DEFAULT_DB_PATH = "webhook_data.db"

# SQLite connections aren't thread-safe by default; one lock per process is
# enough for a low/medium-traffic webhook receiver.
_lock = threading.Lock()


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def get_conn(db_path: str = DEFAULT_DB_PATH):
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path: str = DEFAULT_DB_PATH) -> None:
    with _lock, get_conn(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS payloads (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                received_at  TEXT NOT NULL,
                source_ip    TEXT,
                headers      TEXT,
                payload      TEXT NOT NULL,
                processed    INTEGER NOT NULL DEFAULT 0,
                processed_at TEXT,
                error        TEXT
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_payloads_processed ON payloads(processed)"
        )


def insert_payload(
    payload_text: str,
    headers_text: str = "",
    source_ip: str = "",
    db_path: str = DEFAULT_DB_PATH,
) -> int:
    """Insert a raw payload row and return its new row id."""
    with _lock, get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO payloads (received_at, source_ip, headers, payload, processed)
            VALUES (?, ?, ?, ?, 0)
            """,
            (utcnow_iso(), source_ip, headers_text, payload_text),
        )
        return cur.lastrowid


def fetch_unprocessed(limit: int = 200, db_path: str = DEFAULT_DB_PATH):
    with _lock, get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, received_at, source_ip, headers, payload
            FROM payloads
            WHERE processed = 0
            ORDER BY id ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def mark_processed(row_id: int, error: str = None, db_path: str = DEFAULT_DB_PATH) -> None:
    with _lock, get_conn(db_path) as conn:
        conn.execute(
            """
            UPDATE payloads
            SET processed = 1, processed_at = ?, error = ?
            WHERE id = ?
            """,
            (utcnow_iso(), error, row_id),
        )


def fetch_payloads(
    status: str = "all", limit: int = 50, db_path: str = DEFAULT_DB_PATH
):
    """status: 'all' | 'pending' | 'processed'"""
    where = ""
    if status == "pending":
        where = "WHERE processed = 0"
    elif status == "processed":
        where = "WHERE processed = 1"

    with _lock, get_conn(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT id, received_at, source_ip, headers, payload,
                   processed, processed_at, error
            FROM payloads
            {where}
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def fetch_payload_by_id(row_id: int, db_path: str = DEFAULT_DB_PATH):
    with _lock, get_conn(db_path) as conn:
        row = conn.execute(
            """
            SELECT id, received_at, source_ip, headers, payload,
                   processed, processed_at, error
            FROM payloads
            WHERE id = ?
            """,
            (row_id,),
        ).fetchone()
        return dict(row) if row else None


def counts(db_path: str = DEFAULT_DB_PATH) -> dict:
    with _lock, get_conn(db_path) as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM payloads").fetchone()["c"]
        pending = conn.execute(
            "SELECT COUNT(*) AS c FROM payloads WHERE processed = 0"
        ).fetchone()["c"]
        return {"total": total, "pending": pending, "processed": total - pending}
