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


# ---- real client: Gmail's concurrency limit -----------------------------------
class _Req:
    def __init__(self, mid):
        self.mid = mid


class _Batch:
    def __init__(self, svc):
        self.svc, self.items = svc, []

    def add(self, req, request_id, callback):
        self.items.append((req.mid, callback))

    def execute(self):
        self.svc.batch_sizes.append(len(self.items))
        for n, (mid, cb) in enumerate(self.items):
            if len(self.items) > self.svc.limit and n >= self.svc.limit:  # over the concurrency wall
                cb(mid, None, http_err(429, b"Too many concurrent requests for user."))
            else:
                cb(mid, {"id": mid}, None)


class _FakeService:
    def __init__(self, limit):
        self.limit, self.batch_sizes = limit, []

    def new_batch_http_request(self):
        return _Batch(self)

    def users(self):
        return self

    def messages(self):
        return self

    def get(self, id, **kw):
        return _Req(id)


def test_fetch_metadata_adapts_to_concurrency_limit():
    from gmail_cleaner.gmailapi import GmailClient
    svc = _FakeService(limit=8)
    client = GmailClient(svc, RateLimiter(1e9), sleep=lambda s: None, start_batch=50, max_batch=50)
    ids = [f"m{i}" for i in range(200)]
    results, gone = client.fetch_metadata(ids)
    assert set(results) == set(ids) and not gone
    assert client.batch_cap <= 12  # shrank from 50 toward the real limit
    assert max(svc.batch_sizes[-5:]) <= 12  # and later batches stay under the wall


# ---- protection layer ---------------------------------------------------------
from gmail_cleaner import protect  # noqa: E402


def _protect_fixture(conn):
    msgs = [make_msg(i, sender="promo@shop.com", subject=f"Sale {i}") for i in range(10)]   # m0..m9
    msgs += [make_msg(20, sender="me@gmail.com", subject="scan", labels=("SENT",))]
    msgs += [make_msg(30, sender="friend@x.org", subject="My Passport copy")]
    scan.run_scan(FakeClient(msgs, page_size=50), conn, show_progress=False)


def test_protect_flags_attachments_sent_photos_and_rules(conn, tmp_path):
    _protect_fixture(conn)
    rules = tmp_path / "protect.txt"
    rules.write_text("# mine\nkeyword:passport\ndomain:shop.com  # whole domain\nquery:from:bank\n")
    c = FakeClient([])
    c.query_results = {
        "has:attachment": ["m1", "m2"],
        next(q for n, q in protect.DEFAULT_QUERIES if n == "google-photos"): ["m3"],
        "from:bank": [],
    }
    res = protect.run_protect(c, conn, str(rules))
    flagged = {r["id"] for r in conn.execute("SELECT id FROM messages WHERE protected=1")}
    assert {"m1", "m2", "m3", "m20", "m30"} <= flagged  # attachment, photos, SENT, keyword
    assert len(flagged) == 12  # domain rule protects all 10 promo@shop.com + SENT + keyword
    assert res["protected_total"] == 12 and res["attachments"] == 2
    assert {r["id"] for r in conn.execute("SELECT id FROM messages WHERE has_attachment=1")} == {"m1", "m2"}
    # recompute from scratch: dropping the rules file un-protects the domain
    protect.run_protect(c, conn, None)
    assert conn.execute("SELECT COUNT(*) FROM messages WHERE protected=1").fetchone()[0] == 4  # m1 m2 m3 + Sent


def test_apply_skips_protected_for_trash_not_archive(conn, tmp_path):
    _protect_fixture(conn)
    c = FakeClient([])
    c.query_results = {"has:attachment": ["m1", "m2"]}
    protect.run_protect(c, conn, None)
    plan = ap.load_plan(write_plan(tmp_path, [["promo@shop.com", "trash", ""]]))
    s = ap.run_apply(c, conn, plan, execute=True)
    assert s.counts["trash"][1] == 8 and s.protected_skipped == 2
    assert conn.execute("SELECT COUNT(*) FROM messages WHERE label_ids LIKE '%,TRASH,%'").fetchone()[0] == 8
    # override flag trashes the rest
    s2 = ap.run_apply(c, conn, plan, execute=True, include_protected=True)
    assert s2.counts["trash"][1] == 2
    # archive ignores protection (nothing leaves the mailbox)
    other = ap.load_plan(write_plan(tmp_path, [["friend@x.org", "archive", ""]]))
    assert ap.run_apply(c, conn, other, execute=False).counts["archive"][1] == 1


def test_staleness_detection_and_bad_rules(conn, tmp_path):
    _protect_fixture(conn)
    assert "never been run" in protect.protect_staleness(conn)
    protect.run_protect(FakeClient([]), conn, None)
    assert protect.protect_staleness(conn) is None
    scan.run_scan(FakeClient([make_msg(99)], page_size=5), conn, show_progress=False)
    assert "re-run" in protect.protect_staleness(conn)
    bad = tmp_path / "bad.txt"
    bad.write_text("whatever:thing\n")
    with pytest.raises(ValueError, match="line 1"):
        protect.parse_rules(str(bad))


def test_old_database_is_migrated(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.db")
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, thread_id TEXT, sender_email TEXT NOT NULL, "
                "sender_name TEXT, subject TEXT, date_ts INTEGER, label_ids TEXT NOT NULL DEFAULT ',', "
                "has_list_unsub INTEGER NOT NULL DEFAULT 0, has_one_click INTEGER NOT NULL DEFAULT 0, "
                "size_estimate INTEGER, list_unsub TEXT)")
    raw.execute("INSERT INTO messages (id, sender_email) VALUES ('a', 'x@y.com')")
    raw.commit(); raw.close()
    conn = db.connect(path)
    row = conn.execute("SELECT protected, has_attachment FROM messages").fetchone()
    assert tuple(row) == (0, 0)


# ---- per-minute quota handling --------------------------------------------------
class _QuotaService(_FakeService):
    """Rejects the first `fail_batches` batches with Gmail's per-minute 403."""

    def __init__(self, fail_batches):
        super().__init__(limit=10_000)
        self.fail_batches = fail_batches

    def new_batch_http_request(self):
        svc = self
        b = _Batch(self)
        orig = b.execute

        def execute():
            if len(svc.batch_sizes) < svc.fail_batches:
                svc.batch_sizes.append(len(b.items))
                for mid, cb in b.items:
                    cb(mid, None, http_err(403, b'{"message": "Quota exceeded ... Units per minute per user", '
                                                b'"reason": "rateLimitExceeded"}'))
            else:
                orig()
        b.execute = execute
        return b


def test_minute_quota_waits_a_minute_and_slows_down():
    from gmail_cleaner.gmailapi import GmailClient, QUOTA_WAIT
    slept = []
    limiter = RateLimiter(200, sleep=lambda s: None)
    client = GmailClient(_QuotaService(fail_batches=2), limiter, sleep=slept.append)
    results, gone = client.fetch_metadata([f"m{i}" for i in range(5)])
    assert len(results) == 5
    assert sum(1 for s in slept if s >= QUOTA_WAIT * 0.9) == 2  # one full-minute wait per rejection
    assert limiter.rate == 50  # 200 -> 100 -> 50


def test_minute_quota_gives_up_eventually_with_clear_error():
    from gmail_cleaner.gmailapi import GmailClient
    client = GmailClient(_QuotaService(fail_batches=10 ** 6), RateLimiter(200, sleep=lambda s: None),
                         sleep=lambda s: None)
    with pytest.raises(RuntimeError, match="per minute"):
        client.fetch_metadata(["m1"])


# ---- scheduled (cron) runner ----------------------------------------------------
from gmail_cleaner import scheduled as sch  # noqa: E402
from gmail_cleaner.auth import AuthRequired  # noqa: E402


def _sched(tmp_path, factory, **kw):
    return sch.run_scheduled(str(tmp_path / "g.db"), factory, log_dir=str(tmp_path / "logs"),
                             rules_file=None, **kw)


def _log(tmp_path):
    return (tmp_path / "logs" / "gmail_cleaner.log").read_text()


def test_scheduled_success_logs_backs_up_and_resets_failures(tmp_path):
    msgs = [make_msg(i) for i in range(5)]
    assert _sched(tmp_path, lambda: FakeClient(msgs, page_size=50)) == 0
    conn = db.connect(str(tmp_path / "g.db"))
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 5
    assert db.get_meta(conn, "consecutive_failures") == "0" and db.get_meta(conn, "last_success")
    assert list((tmp_path / "backups").glob("g-*.db"))
    assert "ok: fetched=5" in _log(tmp_path)


def test_scheduled_respects_pause_and_lock(tmp_path):
    called = []
    factory = lambda: called.append(1) or FakeClient([])  # noqa: E731
    (tmp_path / "PAUSE").write_text("manual\n")
    assert _sched(tmp_path, factory) == 0 and not called and "PAUSED" in _log(tmp_path)
    (tmp_path / "PAUSE").unlink()
    with sch.file_lock(str(tmp_path / "g.db.lock")):  # a manual scan is running
        assert _sched(tmp_path, factory) == 0
    assert not called and "skipped" in _log(tmp_path)


def test_scheduled_circuit_breaker_trips_after_three_failures(tmp_path):
    def boom():
        raise RuntimeError("gmail is down")

    assert [_sched(tmp_path, boom) for _ in range(3)] == [1, 1, 1]
    assert (tmp_path / "PAUSE").exists() and "circuit breaker" in (tmp_path / "PAUSE").read_text()
    called = []
    assert _sched(tmp_path, lambda: called.append(1)) == 0 and not called  # now paused


def test_scheduled_auth_failure_pauses_immediately(tmp_path):
    def need_login():
        raise AuthRequired("No valid token")

    assert _sched(tmp_path, need_login) == 2
    assert "auth" in (tmp_path / "PAUSE").read_text()


def test_scheduled_runtime_cap_stops_cleanly(tmp_path):
    msgs = [make_msg(i) for i in range(20)]
    assert _sched(tmp_path, lambda: FakeClient(msgs, page_size=50), max_minutes=-1) == 0
    assert "stopped_early=True" in _log(tmp_path)
    assert not (tmp_path / "PAUSE").exists()
