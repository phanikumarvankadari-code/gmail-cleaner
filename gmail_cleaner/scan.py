"""Read-only scan: list IDs, fetch headers in batches, checkpoint every batch."""
from __future__ import annotations

import sqlite3
import time
from email.header import decode_header, make_header
from email.utils import parseaddr

from tqdm import tqdm

from . import db


def _decode(value: str) -> str:
    try:
        return str(make_header(decode_header(value)))
    except Exception:  # noqa: BLE001 - malformed headers are common
        return value


def parse_message(resp: dict) -> dict:
    headers = {h["name"].lower(): h["value"] for h in resp.get("payload", {}).get("headers", [])}
    name, addr = parseaddr(headers.get("from", ""))
    list_unsub = headers.get("list-unsubscribe", "")
    post = headers.get("list-unsubscribe-post", "")
    return {
        "id": resp["id"],
        "thread_id": resp.get("threadId"),
        "sender_email": addr.strip().lower() or "(unknown)",
        "sender_name": _decode(name).strip(),
        "subject": _decode(headers.get("subject", "")).strip(),
        "date_ts": int(resp.get("internalDate", 0)) // 1000,
        "label_ids": db.encode_labels(resp.get("labelIds", [])),
        "has_list_unsub": int(bool(list_unsub)),
        "has_one_click": int("list-unsubscribe=one-click" in post.lower()),
        "size_estimate": resp.get("sizeEstimate"),
        "list_unsub": list_unsub or None,
    }


def run_scan(client, conn: sqlite3.Connection, query: str | None = None, limit: int | None = None,
             batch_size: int = 50, show_progress: bool = True, deadline: float | None = None) -> dict:
    """Returns {'fetched', 'skipped', 'gone', 'stopped_early'}. Safe to interrupt and re-run.

    `deadline` is a time.time() value; the scan stops cleanly between batches once it passes.
    """
    stopped = False
    batch_size = max(1, min(batch_size, 100))  # Gmail batch limit is 100 calls
    have = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    total = limit
    if total is None and query is None:
        mailbox = client.profile_total()
        total = max(mailbox - have, 0) if mailbox else None
    fetched = skipped = gone_n = 0
    token = None
    bar = tqdm(total=total, unit="msg", desc="scan", disable=not show_progress)
    try:
        while True:
            ids, token = client.list_ids(query, token)
            seen = db.known_ids(conn, ids)
            new = [i for i in ids if i not in seen]
            skipped += len(ids) - len(new)
            for part in db.chunks(new, batch_size):
                if deadline is not None and time.time() > deadline:
                    stopped = True
                    break
                if limit is not None:
                    part = part[: limit - fetched]
                if not part:
                    break
                results, gone = client.fetch_metadata(part)
                db.insert_messages(conn, [parse_message(r) for r in results.values()])
                fetched += len(results)
                gone_n += len(gone)
                bar.update(len(part))
            if stopped or not token or (limit is not None and fetched + gone_n >= limit):
                break
    finally:
        bar.close()
    return {"fetched": fetched, "skipped": skipped, "gone": gone_n, "stopped_early": stopped}
