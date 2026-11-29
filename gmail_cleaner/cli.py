"""CLI entry point: python -m gmail_cleaner <command>. Read-only / dry-run by default."""
from __future__ import annotations

import click

from . import db
from .ratelimit import RateLimiter


def _client(ctx):
    from .auth import get_service
    from .gmailapi import GmailClient
    o = ctx.obj
    service = get_service(o["credentials"], o["token"])
    return GmailClient(service, RateLimiter(o["rate"]))


@click.group()
@click.option("--db", "db_path", default="gmail.db", show_default=True)
@click.option("--credentials", default="credentials.json", show_default=True)
@click.option("--token", default="token.json", show_default=True)
@click.option("--rate", default=200.0, show_default=True, help="Quota units/sec (Gmail allows ~250/user).")
@click.pass_context
def main(ctx, db_path, credentials, token, rate):
    """Clean up a very large Gmail mailbox. No LLM calls; dry-run by default."""
    ctx.obj = {"db": db_path, "credentials": credentials, "token": token, "rate": rate}


@main.command()
@click.option("--limit", type=int, help="Stop after N new messages (try 50000 first).")
@click.option("--query", help="Gmail search query, e.g. 'older_than:1y'.")
@click.option("--batch-size", default=50, show_default=True, type=click.IntRange(1, 100))
@click.pass_context
def scan(ctx, limit, query, batch_size):
    """Read-only: index message headers into SQLite. Resumable; re-run to continue."""
    from .scan import run_scan
    from .scheduled import LockHeld, file_lock
    conn = db.connect(ctx.obj["db"])
    try:
        with file_lock(ctx.obj["db"] + ".lock"):
            res = run_scan(_client(ctx), conn, query=query, limit=limit, batch_size=batch_size)
    except LockHeld:
        raise click.ClickException("Another scan (maybe the scheduled one) is running. Try again later.")
    except KeyboardInterrupt:
        raise click.ClickException("Interrupted. Progress is checkpointed; re-run `scan` to resume.")
    click.echo(f"fetched={res['fetched']} already_known={res['skipped']} deleted_meanwhile={res['gone']}")


@main.command()
@click.option("--log-dir", default="logs", show_default=True)
@click.option("--max-minutes", default=60.0, show_default=True, help="Stop cleanly after this long; resumes next run.")
@click.option("--max-failures", default=3, show_default=True, help="Consecutive failures before auto-pause.")
@click.pass_context
def scheduled(ctx, log_dir, max_minutes, max_failures):
    """For cron: read-only scan + protect with a lock, pause switch, circuit breaker, log and backup.

    Never trashes, archives, unsubscribes or creates filters, and never opens a browser.
    """
    from .scheduled import run_scheduled

    def factory():
        from .auth import get_service
        from .gmailapi import GmailClient
        o = ctx.obj
        return GmailClient(get_service(o["credentials"], o["token"], interactive=False), RateLimiter(o["rate"]))

    raise SystemExit(run_scheduled(ctx.obj["db"], factory, log_dir=log_dir,
                                   max_minutes=max_minutes, max_failures=max_failures))


@main.command()
@click.pass_context
def status(ctx):
    """Show scheduled-run health: pause state, last success, failures, database size."""
    from .scheduled import pause_file
    conn = db.connect(ctx.obj["db"])
    pf = pause_file(ctx.obj["db"])
    click.echo(f"state:                 {'PAUSED - ' + pf.read_text().strip() if pf.exists() else 'active'}")
    click.echo(f"last successful run:   {db.get_meta(conn, 'last_success') or 'never'}")
    click.echo(f"consecutive failures:  {db.get_meta(conn, 'consecutive_failures') or 0}")
    click.echo(f"messages in database:  {conn.execute('SELECT COUNT(*) FROM messages').fetchone()[0]}")


@main.command()
@click.pass_context
def resume(ctx):
    """Clear the PAUSE switch and failure counter so scheduled runs start again."""
    from .scheduled import pause_file
    conn = db.connect(ctx.obj["db"])
    pf = pause_file(ctx.obj["db"])
    if pf.exists():
        pf.unlink()
    db.set_meta(conn, "consecutive_failures", "0")
    click.echo("resumed")


@main.command()
@click.option("--out", default="senders.csv", show_default=True)
@click.pass_context
def report(ctx, out):
    """Write senders.csv ranked by message count (keeps any action/older_than you already entered)."""
    from .cluster import run_cluster
    from .report import write_report
    conn = db.connect(ctx.obj["db"])
    if not conn.execute("SELECT 1 FROM sender_info LIMIT 1").fetchone():
        run_cluster(conn)  # fills company/top_keywords hints
    click.echo(f"wrote {write_report(conn, out)} senders to {out}")


@main.command()
@click.pass_context
def cluster(ctx):
    """Group each sender's subjects into templates and extract top keywords."""
    from .cluster import run_cluster
    click.echo(f"{run_cluster(db.connect(ctx.obj['db']))} sender/template clusters")


@main.command()
@click.option("--backend", type=click.Choice(["rules", "laya"]), default="rules", show_default=True)
@click.option("--min-confidence", default=0.6, show_default=True)
@click.pass_context
def suggest(ctx, backend, min_confidence):
    """Fill suggested_action/confidence (run `cluster` first, then `report` to refresh the CSV)."""
    from .suggest import run_suggest
    conn = db.connect(ctx.obj["db"])
    try:
        n = run_suggest(conn, backend, min_confidence)
    except NotImplementedError as exc:
        raise click.ClickException(str(exc))
    click.echo(f"{n} suggestions stored; run `report` to add them to senders.csv")


@main.command()
@click.option("--file", "rules_file", default="protect.txt", show_default=True,
              help="Optional extra rules (sender:, domain:, keyword:, query:). See protect.example.txt.")
@click.pass_context
def protect(ctx, rules_file):
    """Flag messages that must never be trashed: attachments, sent mail, Photos/Drive shares, your rules.

    Run after `scan` finishes (and again after any new scan). Uses Gmail search, so it is cheap.
    """
    from .protect import run_protect
    conn = db.connect(ctx.obj["db"])
    try:
        res = run_protect(_client(ctx), conn, rules_file)
    except ValueError as exc:
        raise click.ClickException(str(exc))
    total = res.pop("protected_total")
    for name, n in res.items():
        click.echo(f"  {name:<40} {n}")
    click.echo(f"{total} messages protected from trash (of {conn.execute('SELECT COUNT(*) FROM messages').fetchone()[0]} scanned)")


@main.command()
@click.argument("csv_path", default="senders.csv")
@click.option("--execute", is_flag=True, help="Actually make changes. Without it, only prints counts.")
@click.option("--include-starred", is_flag=True, help="Allow trash/archive of starred messages.")
@click.option("--include-protected", is_flag=True, help="Allow trashing protected messages (attachments etc).")
@click.option("--skip-protect-check", is_flag=True, help="Execute even if `protect` is missing or stale.")
@click.pass_context
def apply(ctx, csv_path, execute, include_starred, include_protected, skip_protect_check):
    """Apply the `action` column: trash, archive, unsub, filter, filter:trash, label:<name>, keep."""
    from .apply import load_plan, run_apply
    conn = db.connect(ctx.obj["db"])
    try:
        plan = load_plan(csv_path)
    except ValueError as exc:
        raise click.ClickException(str(exc))
    if not plan:
        raise click.ClickException("No rows with an action. Fill the `action` column in the CSV first.")
    if any(p.action == "trash" for p in plan) and not include_protected:
        from .protect import protect_staleness
        problem = protect_staleness(conn)
        if problem and execute and not skip_protect_check:
            raise click.ClickException(
                f"Refusing to trash: {problem}. Run `protect` first (or pass --skip-protect-check).")
        if problem:
            click.echo(f"WARNING: {problem}. Protected messages may not be skipped yet.", err=True)
    client = _client(ctx) if execute else None
    s = run_apply(client, conn, plan, execute=execute, include_starred=include_starred,
                  include_protected=include_protected)
    click.echo(("EXECUTED" if execute else "DRY RUN (nothing changed)") + f"  run_id={s.run_id}")
    for action, (senders, msgs) in sorted(s.counts.items()):
        click.echo(f"  {action:<14} senders={senders:<6} messages={msgs}")
    if s.protected_skipped:
        click.echo(f"  kept safe (protected, not trashed): {s.protected_skipped} messages")
    for sender, target in s.manual_unsub:
        click.echo(f"  manual unsubscribe: {sender} -> {target}")
    if not execute:
        click.echo("Re-run with --execute to apply. Counts come from the local DB; re-scan if it is stale.")


@main.command()
@click.argument("run_id")
@click.option("--execute", is_flag=True)
@click.pass_context
def undo(ctx, run_id, execute):
    """Reverse a previous apply run (untrash, restore labels, delete filters)."""
    from .apply import run_undo
    conn = db.connect(ctx.obj["db"])
    try:
        out = run_undo(_client(ctx) if execute else None, conn, run_id, execute)
    except ValueError as exc:
        raise click.ClickException(str(exc))
    click.echo(("UNDONE" if execute else "DRY RUN") + f"  {out}")


if __name__ == "__main__":
    main()
