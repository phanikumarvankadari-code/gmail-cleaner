"""Protection layer: flag messages that must never be trashed (attachments, sent mail, albums...).

Gmail's own search does the heavy lifting (e.g. `has:attachment`): one listing pass costs ~5 units
per 500 matches, far cheaper than fetching every message's structure. Flags are recomputed from
scratch each run, so removing a rule un-protects its messages.

protect.txt (optional, one rule per line, '#' comments):
    sender:alice@example.com     protect everything from this address
    domain:myschool.edu          protect a whole domain (and its subdomains)
    keyword:passport             protect messages whose subject contains this word
    query:from:bank has:attachment   any Gmail search query
"""
from __future__ import annotations

import os
import sqlite3

from . import db

DEFAULT_QUERIES = [
    ("attachments", "has:attachment"),
    ("google-photos", 'from:(photos-noreply@google.com OR noreply-photos@google.com) '
                      'OR "photos.app.goo.gl" OR "photos.google.com/share"'),
    ("drive-shares", "from:(drive-shares-dm-noreply@google.com OR drive-shares-noreply@google.com)"),
]
PROTECTED_LABELS = ("SENT", "DRAFT", "STARRED")
RULE_KINDS = {"sender", "domain", "keyword", "query"}
_DOMAIN_SQL = "substr(sender_email, instr(sender_email, '@') + 1)"


def parse_rules(path: str | None) -> list[tuple[str, str]]:
    if not path or not os.path.exists(path):
        return []
    rules, errors = [], []
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, start=1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            kind, _, value = line.partition(":")
            kind, value = kind.strip().lower(), value.strip()
            if kind not in RULE_KINDS or not value:
                errors.append(f"line {n}: expected sender:/domain:/keyword:/query: <value>, got {line!r}")
            else:
                rules.append((kind, value.lower() if kind != "query" else value))
    if errors:
        raise ValueError("invalid protect file:\n  " + "\n  ".join(errors))
    return rules


def _query_ids(client, query: str) -> set[str]:
    ids: set[str] = set()
    token = None
    while True:
        page, token = client.list_ids(query, token)
        ids.update(page)
        if not token:
            return ids


def _flag_ids(conn, ids: set[str], also_attachment: bool = False) -> int:
    n = 0
    col = "protected=1, has_attachment=1" if also_attachment else "protected=1"
    for part in db.chunks(sorted(ids), 500):
        q = ",".join("?" * len(part))
        n += conn.execute(f"UPDATE messages SET {col} WHERE id IN ({q})", part).rowcount
    return n


def run_protect(client, conn: sqlite3.Connection, rules_path: str | None = None) -> dict:
    """Returns {rule_name: messages_matched, ..., 'protected_total': N}. Idempotent."""
    rules = parse_rules(rules_path)
    # Gather everything from Gmail first, so a failed call leaves existing flags untouched.
    gmail_sets = {name: _query_ids(client, q) for name, q in DEFAULT_QUERIES}
    for kind, value in rules:
        if kind == "query":
            gmail_sets[f"query:{value}"] = _query_ids(client, value)

    out: dict = {}
    with conn:
        conn.execute("UPDATE messages SET protected=0, has_attachment=0")
        for name, ids in gmail_sets.items():
            out[name] = _flag_ids(conn, ids, also_attachment=(name == "attachments"))
        for lb in PROTECTED_LABELS:
            out[f"label:{lb}"] = conn.execute(
                "UPDATE messages SET protected=1 WHERE label_ids LIKE ?", (f"%,{lb},%",)).rowcount
        for kind, value in rules:
            if kind == "sender":
                n = conn.execute("UPDATE messages SET protected=1 WHERE sender_email=?", (value,)).rowcount
            elif kind == "domain":
                d = value.replace("%", "").replace("_", "")
                n = conn.execute(
                    f"UPDATE messages SET protected=1 WHERE {_DOMAIN_SQL}=? OR {_DOMAIN_SQL} LIKE ?",
                    (d, f"%.{d}")).rowcount
            elif kind == "keyword":
                n = conn.execute(
                    "UPDATE messages SET protected=1 WHERE instr(lower(subject), ?) > 0", (value,)).rowcount
            else:
                continue
            out[f"{kind}:{value}"] = n
    out["protected_total"] = conn.execute("SELECT COUNT(*) FROM messages WHERE protected=1").fetchone()[0]
    db.set_meta(conn, "protect_msg_count", str(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]))
    return out


def protect_staleness(conn: sqlite3.Connection) -> str | None:
    """Reason protection can't be trusted right now, or None if it is current."""
    stored = db.get_meta(conn, "protect_msg_count")
    if stored is None:
        return "`protect` has never been run"
    now = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    if int(stored) != now:
        return f"the database changed since `protect` ran ({stored} -> {now} messages); re-run `protect`"
    return None
