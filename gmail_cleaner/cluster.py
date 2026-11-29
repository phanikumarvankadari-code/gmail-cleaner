"""Deterministic clustering: per sender, group subjects by normalized template."""
from __future__ import annotations

import re
import sqlite3
from collections import Counter, defaultdict

TOP_TEMPLATES_PER_SENDER = 20

_PREFIX = re.compile(r"^\s*((re|fwd?|aw|sv)\s*:\s*)+", re.I)
_HEX = re.compile(r"\b[0-9a-f]{8,}\b", re.I)
_DIGITS = re.compile(r"\d+")
_SPACE = re.compile(r"\s+")


def normalize_subject(subject: str | None) -> str:
    s = _PREFIX.sub("", subject or "").lower()
    s = _HEX.sub("#", s)
    s = _DIGITS.sub("#", s)
    s = re.sub(r"(#[\s\-/.,:]*){2,}", "# ", s)
    return _SPACE.sub(" ", s).strip()[:120]


TOP_KEYWORDS = 5
_WORD = re.compile(r"[a-z][a-z'\-]{2,}")
STOPWORDS = frozenset("""
the and for you your with from this that are was were have has had not but all can will our out
get new now just here more about what when who how why its it's his her their they them then than
into onto off over under again hello dear thanks thank please via per one two re fwd
""".split())
FREE_MAIL = frozenset({
    "gmail", "googlemail", "yahoo", "ymail", "outlook", "hotmail", "live", "msn", "icloud", "me",
    "mac", "aol", "proton", "protonmail", "gmx", "mail", "zoho", "yandex", "fastmail",
})
_SLD = frozenset({"co", "com", "org", "net", "ac", "gov", "edu"})


def guess_company(email: str) -> str:
    """Company hint from the sender domain (acme.co.uk -> Acme). Blank for free mail providers."""
    if "@" not in email:
        return ""
    parts = email.rsplit("@", 1)[1].lower().split(".")
    if len(parts) < 2:
        return ""
    base = parts[-3] if len(parts) >= 3 and parts[-2] in _SLD else parts[-2]
    return "" if base in FREE_MAIL else base.replace("-", " ").title()


def extract_keywords(counter: Counter, k: int = TOP_KEYWORDS) -> str:
    return ", ".join(w for w, _ in counter.most_common(k))


def run_cluster(conn: sqlite3.Connection) -> int:
    per_sender: dict[str, Counter] = defaultdict(Counter)
    words: dict[str, Counter] = defaultdict(Counter)
    for sender, subject in conn.execute("SELECT sender_email, subject FROM messages"):
        tpl = normalize_subject(subject)
        per_sender[sender][tpl] += 1
        # count each word once per message so one long thread doesn't dominate
        words[sender].update({w for w in _WORD.findall(tpl) if w not in STOPWORDS})
    rows = [
        (sender, tpl, n)
        for sender, counter in per_sender.items()
        for tpl, n in counter.most_common(TOP_TEMPLATES_PER_SENDER)
    ]
    info = [(s, extract_keywords(c)) for s, c in words.items()]
    with conn:
        conn.execute("DELETE FROM clusters")
        conn.execute("DELETE FROM sender_info")
        conn.executemany("INSERT INTO clusters (sender_email, template, n) VALUES (?,?,?)", rows)
        conn.executemany("INSERT INTO sender_info (sender_email, keywords) VALUES (?,?)", info)
    return len(rows)
