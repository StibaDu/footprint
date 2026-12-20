from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from .config import db_path
from .crypto import decrypt_json, decrypt_text, encrypt_json, encrypt_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    id INTEGER PRIMARY KEY,
    data_enc TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_enc TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exposures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    source_type TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    details_enc TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new',
    decision_at TEXT,
    found_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    next_check_at TEXT,
    UNIQUE(profile_id, source_type, source_id, url)
);

CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    exposure_id INTEGER REFERENCES exposures(id) ON DELETE SET NULL,
    kind TEXT NOT NULL,
    target_name TEXT NOT NULL,
    target_domain TEXT NOT NULL DEFAULT '',
    recipient_email TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT 'email',
    subject_enc TEXT NOT NULL DEFAULT '',
    body_enc TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'de',
    legal_basis TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft',
    status_detail_enc TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    approved_at TEXT,
    sent_at TEXT,
    message_id TEXT,
    follow_up_at TEXT,
    recheck_at TEXT,
    completed_at TEXT,
    metadata_enc TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
    direction TEXT NOT NULL,
    from_addr TEXT NOT NULL DEFAULT '',
    to_addr TEXT NOT NULL DEFAULT '',
    subject_enc TEXT NOT NULL DEFAULT '',
    body_enc TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL DEFAULT '',
    in_reply_to TEXT NOT NULL DEFAULT '',
    sent_at TEXT,
    received_at TEXT,
    classification TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_unique
    ON messages(request_id, direction, message_id)
    WHERE message_id != '';

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    summary_enc TEXT NOT NULL DEFAULT '',
    log_enc TEXT NOT NULL DEFAULT ''
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(db_path(), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(SCHEMA)


# ---------------------------------------------------------------------------
# Profile and settings helpers
# ---------------------------------------------------------------------------

def get_profile(conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
    def _read(c: sqlite3.Connection) -> dict[str, Any] | None:
        row = c.execute("SELECT id, data_enc, created_at, updated_at FROM profiles ORDER BY id LIMIT 1").fetchone()
        if not row:
            return None
        data = decrypt_json(row["data_enc"])
        data["id"] = row["id"]
        data["created_at"] = row["created_at"]
        data["updated_at"] = row["updated_at"]
        return data

    if conn is not None:
        return _read(conn)
    with get_conn() as c:
        return _read(c)


def save_profile(data: dict[str, Any]) -> dict[str, Any]:
    clean = {k: v for k, v in data.items() if k not in {"id", "created_at", "updated_at"}}
    now = now_iso()
    with get_conn() as conn:
        existing = conn.execute("SELECT id, created_at FROM profiles ORDER BY id LIMIT 1").fetchone()
        if existing:
            conn.execute(
                "UPDATE profiles SET data_enc = ?, updated_at = ? WHERE id = ?",
                (encrypt_json(clean), now, existing["id"]),
            )
            profile_id = existing["id"]
            created = existing["created_at"]
        else:
            cur = conn.execute(
                "INSERT INTO profiles (data_enc, created_at, updated_at) VALUES (?, ?, ?)",
                (encrypt_json(clean), now, now),
            )
            profile_id = cur.lastrowid
            created = now
    result = dict(clean)
    result.update({"id": profile_id, "created_at": created, "updated_at": now})
    return result


def get_setting(key: str, default: Any = None) -> Any:
    with get_conn() as conn:
        row = conn.execute("SELECT value_enc FROM settings WHERE key = ?", (key,)).fetchone()
    if not row:
        return default
    return decrypt_json(row["value_enc"], default)


def set_setting(key: str, value: Any) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO settings(key, value_enc, updated_at) VALUES(?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value_enc = excluded.value_enc, updated_at = excluded.updated_at
            """,
            (key, encrypt_json(value), now_iso()),
        )


def delete_setting(key: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))


def get_mail_config() -> dict[str, Any] | None:
    cfg = get_setting("mail_config")
    return cfg if isinstance(cfg, dict) and cfg.get("email") else None


def get_mac_sender() -> str:
    value = get_setting("mac_sender_email", "")
    return value.strip() if isinstance(value, str) else ""


# ---------------------------------------------------------------------------
# Exposure helpers
# ---------------------------------------------------------------------------

def exposure_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["details"] = decrypt_json(item.pop("details_enc", ""), {})
    return item


def get_exposure(conn: sqlite3.Connection, exposure_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM exposures WHERE id = ?", (exposure_id,)).fetchone()
    return exposure_row_to_dict(row) if row else None


def upsert_exposure(
    conn: sqlite3.Connection,
    *,
    profile_id: int,
    source_type: str,
    source_id: str,
    source_name: str,
    title: str,
    url: str = "",
    details: dict[str, Any] | None = None,
    status: str | None = None,
) -> tuple[int, bool]:
    """Insert or refresh an exposure. Returns (id, created). Keeps user decisions intact."""
    now = now_iso()
    details_enc = encrypt_json(details or {})
    existing = conn.execute(
        "SELECT id, status, details_enc FROM exposures WHERE profile_id = ? AND source_type = ? AND source_id = ? AND url = ?",
        (profile_id, source_type, source_id, url),
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE exposures SET title = ?, source_name = ?, details_enc = ?, last_seen_at = ? WHERE id = ?",
            (title, source_name, details_enc, now, existing["id"]),
        )
        return existing["id"], False
    cur = conn.execute(
        """
        INSERT INTO exposures(profile_id, source_type, source_id, source_name, title, url, details_enc,
                              status, found_at, last_seen_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (profile_id, source_type, source_id, source_name, title, url, details_enc, status or "new", now, now),
    )
    return cur.lastrowid, True


# ---------------------------------------------------------------------------
# Request helpers
# ---------------------------------------------------------------------------

def request_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["subject"] = decrypt_text(item.pop("subject_enc", ""))
    item["body"] = decrypt_text(item.pop("body_enc", ""))
    item["status_detail"] = decrypt_text(item.pop("status_detail_enc", ""))
    item["metadata"] = decrypt_json(item.pop("metadata_enc", ""), {})
    return item


def get_request(conn: sqlite3.Connection, request_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
    return request_row_to_dict(row) if row else None


def create_request(
    conn: sqlite3.Connection,
    *,
    profile_id: int,
    exposure_id: int | None,
    kind: str,
    target_name: str,
    target_domain: str = "",
    recipient_email: str = "",
    channel: str = "email",
    subject: str = "",
    body: str = "",
    language: str = "de",
    legal_basis: str = "",
    metadata: dict[str, Any] | None = None,
) -> int:
    now = now_iso()
    cur = conn.execute(
        """
        INSERT INTO requests(profile_id, exposure_id, kind, target_name, target_domain, recipient_email, channel,
                             subject_enc, body_enc, language, legal_basis, status, created_at, updated_at,
                             metadata_enc)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?)
        """,
        (
            profile_id,
            exposure_id,
            kind,
            target_name,
            target_domain,
            recipient_email,
            channel,
            encrypt_text(subject) or "",
            encrypt_text(body) or "",
            language,
            legal_basis,
            now,
            now,
            encrypt_json(metadata or {}),
        ),
    )
    return cur.lastrowid


def update_request_fields(conn: sqlite3.Connection, request_id: int, **fields: Any) -> None:
    if not fields:
        return
    columns: list[str] = []
    values: list[Any] = []
    for key, value in fields.items():
        if key == "subject":
            columns.append("subject_enc = ?")
            values.append(encrypt_text(value) or "")
        elif key == "body":
            columns.append("body_enc = ?")
            values.append(encrypt_text(value) or "")
        elif key == "status_detail":
            columns.append("status_detail_enc = ?")
            values.append(encrypt_text(value) or "")
        elif key == "metadata":
            columns.append("metadata_enc = ?")
            values.append(encrypt_json(value))
        else:
            columns.append(f"{key} = ?")
            values.append(value)
    columns.append("updated_at = ?")
    values.append(now_iso())
    values.append(request_id)
    conn.execute(f"UPDATE requests SET {', '.join(columns)} WHERE id = ?", values)


def list_requests(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM requests ORDER BY updated_at DESC, id DESC").fetchall()
    return [request_row_to_dict(r) for r in rows]


def message_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["subject"] = decrypt_text(item.pop("subject_enc", ""))
    item["body"] = decrypt_text(item.pop("body_enc", ""))
    return item


def add_message(
    conn: sqlite3.Connection,
    *,
    request_id: int,
    direction: str,
    from_addr: str = "",
    to_addr: str = "",
    subject: str = "",
    body: str = "",
    message_id: str = "",
    in_reply_to: str = "",
    sent_at: str | None = None,
    received_at: str | None = None,
    classification: str = "",
) -> int | None:
    try:
        cur = conn.execute(
            """
            INSERT INTO messages(request_id, direction, from_addr, to_addr, subject_enc, body_enc, message_id,
                                 in_reply_to, sent_at, received_at, classification, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request_id,
                direction,
                from_addr,
                to_addr,
                encrypt_text(subject) or "",
                encrypt_text(body) or "",
                message_id,
                in_reply_to,
                sent_at,
                received_at,
                classification,
                now_iso(),
            ),
        )
        return cur.lastrowid
    except sqlite3.IntegrityError:
        return None


# ---------------------------------------------------------------------------
# Run helpers
# ---------------------------------------------------------------------------

def create_run(conn: sqlite3.Connection, kind: str) -> int:
    cur = conn.execute("INSERT INTO runs(kind, status, started_at) VALUES (?, 'running', ?)", (kind, now_iso()))
    return cur.lastrowid


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    status: str,
    summary: str,
    log_lines: list[str] | None = None,
) -> None:
    conn.execute(
        "UPDATE runs SET status = ?, finished_at = ?, summary_enc = ?, log_enc = ? WHERE id = ?",
        (status, now_iso(), encrypt_json({"text": summary}), encrypt_json(log_lines or []), run_id),
    )


def run_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    summary = decrypt_json(item.pop("summary_enc", ""), {})
    logs = decrypt_json(item.pop("log_enc", ""), [])
    item["summary"] = summary.get("text", "") if isinstance(summary, dict) else str(summary)
    item["log"] = logs if isinstance(logs, list) else []
    return item
