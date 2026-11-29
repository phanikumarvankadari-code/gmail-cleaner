"""SQLite storage. label_ids is stored as ',A,B,' so membership is LIKE '%,A,%'."""
from __future__ import annotations

import sqlite3
from typing import Iterable, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    thread_id TEXT,
    sender_email TEXT NOT NULL,
    sender_name TEXT,
    subject TEXT,
    date_ts INTEGER,
    label_ids TEXT NOT NULL DEFAULT ',',
    has_list_unsub INTEGER NOT NULL DEFAULT 0,
    has_one_click INTEGER NOT NULL DEFAULT 0,
    size_estimate INTEGER,
    list_unsub TEXT,
    has_attachment INTEGER NOT NULL DEFAULT 0,
    protected INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_sender ON messages(sender_email);
CREATE TABLE IF NOT EXISTS clusters (
    sender_email TEXT NOT NULL,
    template TEXT NOT NULL,
    n INTEGER NOT NULL,
    PRIMARY KEY (sender_email, template)
);
CREATE TABLE IF NOT EXISTS sender_info (
    sender_email TEXT PRIMARY KEY,
    keywords TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS suggestions (
    sender_email TEXT PRIMARY KEY,
    label TEXT,
    action TEXT,
    confidence REAL,
    backend TEXT
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    message_id TEXT,
    action TEXT NOT NULL,
    had_inbox INTEGER NOT NULL DEFAULT 0,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_actions_run ON actions(run_id);
"""

MESSAGE_COLS = (
    "id", "thread_id", "sender_email", "sender_name", "subject", "date_ts",
    "label_ids", "has_list_unsub", "has_one_click", "size_estimate", "list_unsub",
)


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a database was first created."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
    for col in ("has_attachment", "protected"):
        if col not in have:
            conn.execute(f"ALTER TABLE messages ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
    conn.commit()


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    with conn:
        conn.execute("INSERT INTO meta (key, value) VALUES (?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def chunks(seq, n: int) -> Iterator[list]:
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def known_ids(conn: sqlite3.Connection, ids: Iterable[str]) -> set[str]:
    found: set[str] = set()
    for part in chunks(ids, 500):
        q = ",".join("?" * len(part))
        found.update(r[0] for r in conn.execute(f"SELECT id FROM messages WHERE id IN ({q})", part))
    return found


def insert_messages(conn: sqlite3.Connection, rows: list[dict]) -> None:
    cols = ",".join(MESSAGE_COLS)
    ph = ",".join(f":{c}" for c in MESSAGE_COLS)
    with conn:  # one transaction per batch = the checkpoint
        conn.executemany(f"INSERT OR IGNORE INTO messages ({cols}) VALUES ({ph})", rows)


def encode_labels(labels: Iterable[str]) -> str:
    labels = list(labels)
    return "," + ",".join(labels) + "," if labels else ","
