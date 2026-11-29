import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gmail_cleaner import db  # noqa: E402


class FakeClient:
    """In-memory stand-in for GmailClient."""

    def __init__(self, messages: list[dict], page_size: int = 3):
        self.messages = messages  # raw API-shaped dicts
        self.page_size = page_size
        self.fetch_calls: list[list[str]] = []
        self.modified: list[tuple] = []
        self.filters: list[tuple] = []
        self.deleted_filters: list[str] = []
        self.labels: dict[str, str] = {}

    def profile_total(self):
        return len(self.messages)

    query_results: dict = {}

    def list_ids(self, query, page_token):
        if query in self.query_results:  # canned Gmail-search answers for protect tests
            return list(self.query_results[query]), None
        start = int(page_token or 0)
        ids = [m["id"] for m in self.messages[start:start + self.page_size]]
        nxt = start + self.page_size
        return ids, (str(nxt) if nxt < len(self.messages) else None)

    def fetch_metadata(self, ids):
        self.fetch_calls.append(list(ids))
        by_id = {m["id"]: m for m in self.messages}
        return {i: by_id[i] for i in ids}, set()

    def batch_modify(self, ids, add, remove):
        self.modified.append((list(ids), list(add), list(remove)))

    def ensure_label(self, name):
        return self.labels.setdefault(name, f"Label_{len(self.labels) + 1}")

    def create_filter(self, from_addr, add, remove):
        self.filters.append((from_addr, add, remove))
        return f"filter{len(self.filters)}"

    def delete_filter(self, fid):
        self.deleted_filters.append(fid)


def make_msg(i, sender="news@acme.com", name="Acme", subject="Weekly digest #1", labels=("INBOX", "UNREAD"),
             list_unsub=None, one_click=False, ts=1_700_000_000):
    headers = [{"name": "From", "value": f"{name} <{sender}>"}, {"name": "Subject", "value": subject}]
    if list_unsub:
        headers.append({"name": "List-Unsubscribe", "value": list_unsub})
    if one_click:
        headers.append({"name": "List-Unsubscribe-Post", "value": "List-Unsubscribe=One-Click"})
    return {"id": f"m{i}", "threadId": f"t{i}", "labelIds": list(labels), "sizeEstimate": 1000,
            "internalDate": str(ts * 1000), "payload": {"headers": headers}}


@pytest.fixture
def conn(tmp_path):
    return db.connect(str(tmp_path / "t.db"))
