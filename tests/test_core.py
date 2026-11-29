import csv
import time

import pytest
from googleapiclient.errors import HttpError
import httplib2

from gmail_cleaner import apply as ap
from gmail_cleaner import cluster, db, report, scan, suggest
from gmail_cleaner.gmailapi import is_retryable, retry_call
from gmail_cleaner.ratelimit import RateLimiter
from conftest import FakeClient, make_msg


def http_err(status, content=b""):
    return HttpError(httplib2.Response({"status": status}), content)


# ---- rate limiter / retry ---------------------------------------------------
def test_rate_limiter_waits_for_quota():
    t = [0.0]
    slept = []

    def sleep(s):
        slept.append(s)
        t[0] += s

    rl = RateLimiter(100, clock=lambda: t[0], sleep=sleep)
    rl.acquire(100)  # initial bucket is full
    assert slept == []
    rl.acquire(250)  # bigger than one second of quota still passes
    assert sum(slept) == pytest.approx(2.5, abs=0.01)


def test_retry_backoff_on_429_then_success():
    calls, slept = [], []

    def fn():
        calls.append(1)
        if len(calls) < 3:
            raise http_err(429)
        return "ok"

    assert retry_call(fn, sleep=slept.append) == "ok"
    assert len(calls) == 3 and len(slept) == 2 and slept[1] > slept[0] * 0.9


def test_retry_gives_up_on_non_retryable():
    with pytest.raises(HttpError):
        retry_call(lambda: (_ for _ in ()).throw(http_err(400)), sleep=lambda s: None)
    assert is_retryable(http_err(503)) and not is_retryable(http_err(404))
    assert is_retryable(http_err(403, b"userRateLimitExceeded")) and not is_retryable(http_err(403, b"forbidden"))


# ---- scan -------------------------------------------------------------------
def test_scan_parses_and_resumes(conn):
    msgs = [make_msg(i, list_unsub="<https://x.example/u>", one_click=True) for i in range(7)]
    c = FakeClient(msgs)
    r1 = scan.run_scan(c, conn, limit=4, batch_size=2, show_progress=False)
    assert r1["fetched"] == 4
    r2 = scan.run_scan(c, conn, batch_size=2, show_progress=False)
    assert r2["fetched"] == 3 and r2["skipped"] >= 4  # did not refetch the first 4
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 7
    fetched = [i for call in c.fetch_calls for i in call]
    assert len(fetched) == len(set(fetched)) == 7
    row = conn.execute("SELECT * FROM messages WHERE id='m0'").fetchone()
    assert (row["sender_email"], row["sender_name"], row["has_list_unsub"], row["has_one_click"]) == \
        ("news@acme.com", "Acme", 1, 1)
    assert row["label_ids"] == ",INBOX,UNREAD,"


def test_parse_handles_encoded_and_missing_headers():
    m = {"id": "x", "internalDate": "5000", "payload": {"headers": [
        {"name": "From", "value": "=?utf-8?q?Caf=C3=A9?= <A@B.com>"}]}}
    p = scan.parse_message(m)
    assert p["sender_name"] == "Café" and p["sender_email"] == "a@b.com" and p["date_ts"] == 5
    assert scan.parse_message({"id": "y", "payload": {}})["sender_email"] == "(unknown)"


# ---- report / cluster / suggest ---------------------------------------------
def seed(conn, n=30):
    now = int(time.time())
    msgs = [make_msg(i, subject=f"Big sale {i}% off today", list_unsub="<https://a.com/u>", one_click=True,
                     ts=now - i * 86400 * 10) for i in range(n)]
    msgs += [make_msg(100 + i, sender="shop@store.co.uk", name="=cmd()", subject=f"Your order #{i} receipt",
                      labels=("INBOX",)) for i in range(5)]
    scan.run_scan(FakeClient(msgs, page_size=50), conn, show_progress=False)


def test_normalize_and_company():
    assert cluster.normalize_subject("Re: Your order #12345 shipped") == "your order # shipped"
    assert cluster.normalize_subject("Code 8f3a9c1b2d") == "code #"
    assert cluster.guess_company("x@mail.acme.co.uk") == "Acme"
    assert cluster.guess_company("x@gmail.com") == ""


def test_report_keywords_company_and_preserves_edits(conn, tmp_path):
    seed(conn)
    cluster.run_cluster(conn)
    suggest.run_suggest(conn)
    out = str(tmp_path / "senders.csv")
    report.write_report(conn, out)
    rows = list(csv.DictReader(open(out)))
    top = rows[0]
    assert top["sender"] == "news@acme.com" and top["company"] == "Acme"
    assert "sale" in top["top_keywords"] and top["suggested_action"] == "trash"
    assert top["total_count"] == "30" and top["count_last_90d"] == "10" and top["is_mailing_list"] == "1"
    shop = next(r for r in rows if r["sender"] == "shop@store.co.uk")
    assert shop["company"] == "Store" and shop["name"].startswith("'=")  # formula neutralised
    assert shop["suggested_action"] == "keep"
    # user edits survive a re-run
    rows[0]["action"], rows[0]["older_than"] = "trash", "1y"
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=report.COLUMNS)
        w.writeheader()
        w.writerows(rows)
    report.write_report(conn, out)
    again = list(csv.DictReader(open(out)))[0]
    assert (again["action"], again["older_than"]) == ("trash", "1y")


def test_laya_backend_is_not_silently_faked(conn):
    seed(conn)
    cluster.run_cluster(conn)
    with pytest.raises(NotImplementedError):
        suggest.run_suggest(conn, "laya")


# ---- apply / undo -----------------------------------------------------------
def write_plan(tmp_path, rows):
    p = tmp_path / "plan.csv"
    with open(p, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["sender", "action", "older_than"])
        w.writerows(rows)
    return str(p)


def test_apply_dry_run_changes_nothing(conn, tmp_path):
    seed(conn)
    plan = ap.load_plan(write_plan(tmp_path, [["news@acme.com", "trash", ""]]))
    c = FakeClient([])
    s = ap.run_apply(c, conn, plan, execute=False)
    assert s.counts["trash"] == [1, 30]
    assert c.modified == [] and conn.execute("SELECT COUNT(*) FROM actions").fetchone()[0] == 0


def test_apply_execute_and_undo_roundtrip(conn, tmp_path):
    seed(conn)
    plan = ap.load_plan(write_plan(tmp_path, [["news@acme.com", "trash", "100d"], ["shop@store.co.uk", "archive", ""]]))
    c = FakeClient([])
    s = ap.run_apply(c, conn, plan, execute=True)
    trashed = conn.execute("SELECT COUNT(*) FROM messages WHERE label_ids LIKE '%,TRASH,%'").fetchone()[0]
    assert trashed == s.counts["trash"][1] > 0 and trashed < 30  # older_than respected
    assert all("TRASH" in add for ids, add, rem in c.modified if "INBOX" in rem and add)
    assert conn.execute("SELECT COUNT(*) FROM messages WHERE sender_email='shop@store.co.uk' "
                        "AND label_ids LIKE '%,INBOX,%'").fetchone()[0] == 0
    # undo
    dry = ap.run_undo(c, conn, s.run_id, execute=False)
    assert dry["untrash"] == trashed and dry["unarchive"] == 5
    ap.run_undo(c, conn, s.run_id, execute=True)
    assert conn.execute("SELECT COUNT(*) FROM messages WHERE label_ids LIKE '%,TRASH,%'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM messages WHERE label_ids LIKE '%,INBOX,%'").fetchone()[0] == 35


def test_starred_protected_and_batches_capped(conn, tmp_path):
    msgs = [make_msg(i, labels=("INBOX", "STARRED") if i == 0 else ("INBOX",)) for i in range(1205)]
    scan.run_scan(FakeClient(msgs, page_size=500), conn, batch_size=100, show_progress=False)
    plan = ap.load_plan(write_plan(tmp_path, [["news@acme.com", "trash", ""]]))
    c = FakeClient([])
    ap.run_apply(c, conn, plan, execute=True)
    assert sum(len(ids) for ids, _, _ in c.modified) == 1204  # starred one skipped
    assert max(len(ids) for ids, _, _ in c.modified) <= 1000


def test_unsub_one_click_vs_manual_and_filters(conn, tmp_path):
    scan.run_scan(FakeClient([
        make_msg(1, sender="a@one.com", list_unsub="<https://one.com/u?x=1>", one_click=True),
        make_msg(2, sender="b@man.com", list_unsub="<mailto:u@man.com>, <http://man.com/u>"),
    ]), conn, show_progress=False)
    plan = ap.load_plan(write_plan(tmp_path, [
        ["a@one.com", "unsub", ""], ["b@man.com", "unsub", ""], ["a@one.com", "filter:trash", ""]]))
    posted = []
    c = FakeClient([])
    s = ap.run_apply(c, conn, plan, execute=True, http_post=lambda u: posted.append(u) or 200)
    assert posted == ["https://one.com/u?x=1"]  # only https + one-click is POSTed
    assert s.manual_unsub[0][0] == "b@man.com"
    assert c.filters == [("a@one.com", ["TRASH"], ["INBOX"])]
    ap.run_undo(c, conn, s.run_id, execute=True)
    assert c.deleted_filters == ["filter1"]


def test_bad_plan_rejected(tmp_path):
    with pytest.raises(ValueError, match="unknown action"):
        ap.load_plan(write_plan(tmp_path, [["a@b.com", "delete-forever", ""]]))
    with pytest.raises(ValueError, match="older_than"):
        ap.load_plan(write_plan(tmp_path, [["a@b.com", "trash", "soon"]]))
