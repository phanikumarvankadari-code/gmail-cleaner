"""Aggregate the message table into senders.csv, preserving any decisions already entered."""
from __future__ import annotations

import csv
import os
import sqlite3
import time
from datetime import datetime, timezone

from .cluster import guess_company

COLUMNS = [
    "sender", "name", "company", "top_keywords", "total_count", "count_last_90d", "last_seen", "is_mailing_list",
    "has_one_click_unsub", "total_size_mb", "unread_count", "in_inbox_count", "protected_count", "attachment_count", "sample_subject",
    "suggested_action", "confidence", "action", "older_than",
]

_STATS_SQL = """
WITH agg AS (
  SELECT sender_email,
         COUNT(*) AS total,
         SUM(date_ts >= :cut) AS recent,
         MAX(date_ts) AS last_seen,
         MAX(has_list_unsub) AS is_list,
         AVG(has_list_unsub) AS list_ratio,
         MAX(has_one_click) AS one_click,
         COALESCE(SUM(size_estimate), 0) AS size,
         SUM(label_ids LIKE '%,UNREAD,%') AS unread,
         SUM(label_ids LIKE '%,INBOX,%') AS inbox,
         SUM(protected) AS prot,
         SUM(has_attachment) AS att
  FROM messages GROUP BY sender_email),
latest AS (
  SELECT sender_email, sender_name, subject,
         ROW_NUMBER() OVER (PARTITION BY sender_email ORDER BY date_ts DESC) AS rn
  FROM messages)
SELECT a.*, l.sender_name, l.subject
FROM agg a JOIN latest l ON l.sender_email = a.sender_email AND l.rn = 1
ORDER BY a.total DESC, a.sender_email
"""


def sender_stats(conn: sqlite3.Connection, now: float | None = None) -> list[sqlite3.Row]:
    cut = int((now or time.time()) - 90 * 86400)
    return conn.execute(_STATS_SQL, {"cut": cut}).fetchall()


def _safe(text: str | None) -> str:
    """Stop spreadsheet apps from evaluating attacker-controlled sender names/subjects as formulas."""
    text = text or ""
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def read_decisions(path: str) -> dict[str, tuple[str, str]]:
    if not os.path.exists(path):
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        return {
            r["sender"]: (r.get("action", ""), r.get("older_than", ""))
            for r in csv.DictReader(f)
            if r.get("action") or r.get("older_than")
        }


def write_report(conn: sqlite3.Connection, path: str, now: float | None = None) -> int:
    decisions = read_decisions(path)  # never lose the user's edits on re-run
    sugg = {r["sender_email"]: r for r in conn.execute("SELECT * FROM suggestions")}
    kw = {r["sender_email"]: r["keywords"] for r in conn.execute("SELECT * FROM sender_info")}
    rows = sender_stats(conn, now)
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(COLUMNS)
        for r in rows:
            s = sugg.get(r["sender_email"])
            act, older = decisions.get(r["sender_email"], ("", ""))
            w.writerow([
                r["sender_email"], _safe(r["sender_name"]), guess_company(r["sender_email"]),
                kw.get(r["sender_email"], ""), r["total"], r["recent"] or 0,
                datetime.fromtimestamp(r["last_seen"], timezone.utc).strftime("%Y-%m-%d"),
                int(bool(r["is_list"])), int(bool(r["one_click"])),
                round(r["size"] / 1_048_576, 2), r["unread"] or 0, r["inbox"] or 0,
                r["prot"] or 0, r["att"] or 0,
                _safe(r["subject"]),
                s["action"] if s else "", f"{s['confidence']:.2f}" if s else "",
                act, older,
            ])
    os.replace(tmp, path)
    return len(rows)
