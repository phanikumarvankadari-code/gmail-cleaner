"""Unattended (cron) runs: read-only scan + protect, with safety rails.

This module can never trash, archive, unsubscribe or create filters. Safeguards:
  * lock file        - overlapping runs (cron vs. a manual scan) skip instead of fighting over quota
  * PAUSE file       - kill switch: if it exists, nothing runs. `gmail_cleaner resume` removes it
  * circuit breaker  - N consecutive failures create PAUSE automatically
  * auth failures    - an expired/revoked token pauses immediately (cron must never open a browser)
  * runtime cap      - a run stops cleanly after --max-minutes and continues next time
  * DB backup        - copy of gmail.db before every run; the newest few are kept
  * rotating log     - logs/gmail_cleaner.log (1 MB x 5)
"""
from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import sqlite3
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import db


class LockHeld(RuntimeError):
    pass


@contextlib.contextmanager
def file_lock(path: str):
    """Non-blocking exclusive lock; raises LockHeld if another process has it."""
    f = open(path, "w")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise LockHeld(f"another scan holds {path}") from exc
        yield
    finally:
        f.close()  # closing releases the lock


def pause_file(db_path: str) -> Path:
    return Path(db_path).resolve().parent / "PAUSE"


def setup_logging(log_dir: str) -> logging.Logger:
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    log = logging.getLogger(f"gmail_cleaner.scheduled.{Path(log_dir).resolve()}")
    for h in list(log.handlers):
        log.removeHandler(h)
        h.close()
    h = RotatingFileHandler(Path(log_dir) / "gmail_cleaner.log", maxBytes=1_000_000, backupCount=5,
                            encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(h)
    log.setLevel(logging.INFO)
    log.propagate = False
    return log


def backup_db(conn: sqlite3.Connection, db_path: str, keep: int = 7) -> Path:
    bdir = Path(db_path).resolve().parent / "backups"
    bdir.mkdir(exist_ok=True)
    dest = bdir / f"{Path(db_path).stem}-{time.strftime('%Y%m%d-%H%M%S')}.db"
    out = sqlite3.connect(dest)
    try:
        conn.backup(out)
    finally:
        out.close()
    for old in sorted(bdir.glob(f"{Path(db_path).stem}-*.db"))[:-keep]:
        old.unlink()
    return dest


def _write_pause(db_path: str, reason: str) -> None:
    pause_file(db_path).write_text(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {reason}\n", encoding="utf-8")


def run_scheduled(db_path: str, client_factory, *, log_dir: str = "logs", max_minutes: float = 60,
                  max_failures: int = 3, rules_file: str | None = "protect.txt") -> int:
    """Returns a process exit code: 0 ok/skipped, 1 failed, 2 needs manual sign-in."""
    from .auth import AuthRequired
    from .protect import run_protect
    from .scan import run_scan

    log = setup_logging(log_dir)
    try:
        pf = pause_file(db_path)
        if pf.exists():
            log.warning("PAUSED, not running: %s (fix the cause, then `gmail_cleaner resume`)",
                        pf.read_text(encoding="utf-8").strip())
            return 0
        try:
            with file_lock(db_path + ".lock"):
                return _locked_run(db_path, client_factory, log, max_minutes, max_failures,
                                   rules_file, AuthRequired, run_scan, run_protect)
        except LockHeld as exc:
            log.info("skipped: %s", exc)
            return 0
    finally:
        for h in list(log.handlers):
            h.close()


def _locked_run(db_path, client_factory, log, max_minutes, max_failures, rules_file,
                AuthRequired, run_scan, run_protect) -> int:
    conn = db.connect(db_path)
    started = time.time()
    try:
        before = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        backup = backup_db(conn, db_path)
        log.info("start: %d messages in db, backup %s", before, backup.name)
        client = client_factory()
        res = run_scan(client, conn, show_progress=False, deadline=started + max_minutes * 60)
        prot = run_protect(client, conn, rules_file if rules_file and os.path.exists(rules_file) else None)
        db.set_meta(conn, "consecutive_failures", "0")
        db.set_meta(conn, "last_success", time.strftime("%Y-%m-%d %H:%M:%S"))
        log.info("ok: fetched=%d already_known=%d deleted_meanwhile=%d stopped_early=%s protected=%d (%.0fs)",
                 res["fetched"], res["skipped"], res["gone"], res["stopped_early"],
                 prot["protected_total"], time.time() - started)
        return 0
    except AuthRequired as exc:
        log.error("sign-in needed: %s", exc)
        _write_pause(db_path, f"auth: {exc}")
        return 2
    except Exception as exc:  # noqa: BLE001 - the circuit breaker must see every failure
        if type(exc).__name__ == "RefreshError":  # revoked/expired refresh token: retrying is pointless
            log.error("token refresh failed (expired or revoked): %s", exc)
            _write_pause(db_path, f"auth: refresh failed: {exc}")
            return 2
        fails = int(db.get_meta(conn, "consecutive_failures") or 0) + 1
        db.set_meta(conn, "consecutive_failures", str(fails))
        log.exception("failed (%d/%d consecutive)", fails, max_failures)
        if fails >= max_failures:
            _write_pause(db_path, f"circuit breaker: {fails} consecutive failures, last: {exc!r}"[:500])
            log.error("circuit breaker tripped: scheduled runs are PAUSED until `gmail_cleaner resume`")
        return 1
    finally:
        conn.close()
