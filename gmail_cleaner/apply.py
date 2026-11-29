"""Apply decisions from senders.csv. Dry-run unless execute=True. Never permanently deletes.

Trash = adding the TRASH label via batchModify (50 units per 1000 messages, recoverable for
30 days) instead of 1000 separate messages.trash calls (5000 units).
"""
from __future__ import annotations

import csv
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlparse

from . import db

BASE_ACTIONS = {"trash", "archive", "unsub", "filter", "keep"}
_AGE = re.compile(r"^(\d+)([dwmy])$")
_AGE_SECS = {"d": 86400, "w": 7 * 86400, "m": 30 * 86400, "y": 365 * 86400}
_URL = re.compile(r"<([^>]+)>")
MODIFY_CHUNK = 1000


@dataclass
class PlanRow:
    sender: str
    action: str  # trash | archive | unsub | filter | filter:trash | label:<name> | keep
    cutoff: int | None = None


@dataclass
class Summary:
    counts: dict = field(default_factory=dict)  # action -> [senders, messages]
    manual_unsub: list = field(default_factory=list)  # (sender, target) needing a human
    run_id: str = ""
    protected_skipped: int = 0  # messages left alone because protect flagged them

    def add(self, action: str, messages: int) -> None:
        c = self.counts.setdefault(action, [0, 0])
        c[0] += 1
        c[1] += messages


def parse_older_than(value: str, now: float) -> int | None:
    value = (value or "").strip().lower()
    if not value:
        return None
    m = _AGE.match(value)
    if not m:
        raise ValueError(f"bad older_than {value!r} (use e.g. 30d, 6m, 1y)")
    return int(now - int(m.group(1)) * _AGE_SECS[m.group(2)])


def valid_action(a: str) -> bool:
    return a in BASE_ACTIONS or a == "filter:trash" or (a.startswith("label:") and len(a) > 6)


def load_plan(path: str, now: float | None = None) -> list[PlanRow]:
    now = now or time.time()
    rows, errors = [], []
    with open(path, newline="", encoding="utf-8") as f:
        for i, r in enumerate(csv.DictReader(f), start=2):
            action = (r.get("action") or "").strip()
            if not action:
                continue
            if not valid_action(action):
                errors.append(f"line {i}: unknown action {action!r}")
                continue
            try:
                cutoff = parse_older_than(r.get("older_than", ""), now)
            except ValueError as exc:
                errors.append(f"line {i}: {exc}")
                continue
            rows.append(PlanRow(r["sender"], action, cutoff))
    if errors:
        raise ValueError("invalid senders.csv:\n  " + "\n  ".join(errors))
    return rows


def _select(conn, sender: str, extra: str, cutoff: int | None, include_starred: bool,
            include_protected: bool = True) -> tuple[list[sqlite3.Row], int]:
    """Returns (rows to act on, number skipped because they are protected)."""
    where = f"sender_email=? AND {extra}"
    args: list = [sender]
    if cutoff is not None:
        where += " AND date_ts < ?"
        args.append(cutoff)
    if not include_starred:
        where += " AND label_ids NOT LIKE '%,STARRED,%'"
    cols = "id, label_ids LIKE '%,INBOX,%' AS had_inbox"
    if include_protected:
        return conn.execute(f"SELECT {cols} FROM messages WHERE {where}", args).fetchall(), 0
    rows = conn.execute(f"SELECT {cols} FROM messages WHERE {where} AND protected=0", args).fetchall()
    skipped = conn.execute(f"SELECT COUNT(*) FROM messages WHERE {where} AND protected=1", args).fetchone()[0]
    return rows, skipped


def _log(conn, run_id, action, rows, detail=None):
    now = int(time.time())
    with conn:
        conn.executemany(
            "INSERT INTO actions (run_id, ts, message_id, action, had_inbox, detail) VALUES (?,?,?,?,?,?)",
            [(run_id, now, r["id"], action, int(r["had_inbox"]), detail) for r in rows],
        )


def _local_labels(conn, ids, add: str | None, remove: list[str]):
    with conn:
        for part in db.chunks(ids, 500):
            q = ",".join("?" * len(part))
            for lb in remove:
                conn.execute(f"UPDATE messages SET label_ids=replace(label_ids, ',{lb},', ',') WHERE id IN ({q})", part)
            if add:
                conn.execute(
                    f"UPDATE messages SET label_ids=label_ids||'{add},' "
                    f"WHERE id IN ({q}) AND label_ids NOT LIKE '%,{add},%'", part)


def _modify(client, conn, ids, add: list[str], remove: list[str]):
    for part in db.chunks(ids, MODIFY_CHUNK):
        client.batch_modify(part, add, remove)
    _local_labels(conn, ids, add[0] if add else None, remove)


def unsub_target(row: sqlite3.Row | None) -> tuple[str, str | None]:
    """Returns (kind, url): kind is 'one-click' (url set), 'manual', or 'none'."""
    if not row or not row["list_unsub"]:
        return "none", None
    targets = _URL.findall(row["list_unsub"])
    https = next((t for t in targets if urlparse(t).scheme == "https"), None)
    if https and row["has_one_click"]:
        return "one-click", https
    return "manual", https or next(iter(targets), None)


def default_post(url: str) -> int:
    import requests  # RFC 8058: POST List-Unsubscribe=One-Click, never follow redirects
    resp = requests.post(url, data={"List-Unsubscribe": "One-Click"}, timeout=20, allow_redirects=False)
    return resp.status_code


def run_apply(client, conn: sqlite3.Connection, plan: list[PlanRow], execute: bool = False,
              include_starred: bool = False, http_post=default_post, run_id: str | None = None,
              include_protected: bool = False) -> Summary:
    s = Summary(run_id=run_id or uuid.uuid4().hex[:12])
    order = {"unsub": 0}
    # unsub first (stop the inflow), then label/archive/trash, filters last
    plan = sorted(plan, key=lambda p: order.get(p.action, 1 if not p.action.startswith("filter") else 2))
    for p in plan:
        kind = p.action
        if kind == "keep":
            continue
        if kind == "unsub":
            row = conn.execute(
                "SELECT id, list_unsub, has_one_click FROM messages WHERE sender_email=? AND has_list_unsub=1 "
                "ORDER BY date_ts DESC LIMIT 1", (p.sender,)).fetchone()
            mode, url = unsub_target(row)
            s.add("unsub", 1 if mode != "none" else 0)
            if mode != "one-click":
                s.manual_unsub.append((p.sender, url or "no List-Unsubscribe header"))
            elif execute:
                status = http_post(url)
                _log(conn, s.run_id, "unsub", [{"id": row["id"], "had_inbox": 0}], f"{status} {url}")
            continue
        if kind.startswith("filter"):
            s.add(kind, 0)
            if execute:
                add = ["TRASH"] if kind == "filter:trash" else []
                fid = client.create_filter(p.sender, add, ["INBOX"])
                _log(conn, s.run_id, kind, [{"id": None, "had_inbox": 0}], fid)
            continue
        if kind == "trash":
            # protection applies to trash only: archive/label never remove a message from your mailbox
            rows, skipped = _select(conn, p.sender, "label_ids NOT LIKE '%,TRASH,%'", p.cutoff,
                                    include_starred, include_protected=include_protected)
            s.protected_skipped += skipped
        elif kind == "archive":
            rows, _ = _select(conn, p.sender, "label_ids LIKE '%,INBOX,%'", p.cutoff, include_starred)
        else:  # label:<name>
            rows, _ = _select(conn, p.sender, "1=1", p.cutoff, include_starred)
        s.add(kind, len(rows))
        if not execute or not rows:
            continue
        ids = [r["id"] for r in rows]
        if kind == "trash":
            _modify(client, conn, ids, ["TRASH"], ["INBOX"])
            _log(conn, s.run_id, "trash", rows)
        elif kind == "archive":
            _modify(client, conn, ids, [], ["INBOX"])
            _log(conn, s.run_id, "archive", rows)
        else:
            name = kind[6:]
            lid = client.ensure_label(name)
            _modify(client, conn, ids, [lid], [])
            _log(conn, s.run_id, "label", rows, lid)
    return s


def run_undo(client, conn: sqlite3.Connection, run_id: str, execute: bool = False) -> dict:
    """Reverse a run from the actions log. Unsubscribes cannot be undone."""
    out = {"untrash": 0, "unarchive": 0, "unlabel": 0, "filters_deleted": 0, "irreversible_unsub": 0}
    logs = conn.execute("SELECT * FROM actions WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
    if not logs:
        raise ValueError(f"no actions logged for run {run_id}")
    groups: dict[tuple, list[str]] = {}
    for a in logs:
        if a["action"] == "trash":
            groups.setdefault(("untrash", bool(a["had_inbox"])), []).append(a["message_id"])
        elif a["action"] == "archive":
            groups.setdefault(("unarchive", True), []).append(a["message_id"])
        elif a["action"] == "label":
            groups.setdefault(("unlabel", a["detail"]), []).append(a["message_id"])
        elif a["action"].startswith("filter"):
            out["filters_deleted"] += 1
            if execute:
                client.delete_filter(a["detail"])
        elif a["action"] == "unsub":
            out["irreversible_unsub"] += 1
    for (kind, arg), ids in groups.items():
        out[kind] += len(ids)
        if not execute:
            continue
        if kind == "untrash":
            _modify(client, conn, ids, ["INBOX"] if arg else [], ["TRASH"])
        elif kind == "unarchive":
            _modify(client, conn, ids, ["INBOX"], [])
        else:
            _modify(client, conn, ids, [], [arg])
    return out
