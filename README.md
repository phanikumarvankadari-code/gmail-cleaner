# gmail_cleaner

Local CLI to clean a very large Gmail mailbox through the Gmail API. No LLM calls, dry-run by default,
resumable, never permanently deletes (trash is recoverable for 30 days).

## Setup
```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt
```
Create an OAuth **Desktop app** client in Google Cloud Console (enable the Gmail API), download it as
`credentials.json` here. First run opens a browser and writes `token.json`.
Scopes: `gmail.modify` and `gmail.settings.basic` only.

## Workflow
```bash
.venv/bin/python -m gmail_cleaner scan --limit 50000     # sample first; re-run (no --limit) to continue
.venv/bin/python -m gmail_cleaner cluster                # subject templates + top keywords per sender
.venv/bin/python -m gmail_cleaner suggest                # rules-based suggested_action (optional)
.venv/bin/python -m gmail_cleaner protect                # flag attachments, Sent, Photos/Drive shares, your rules
.venv/bin/python -m gmail_cleaner report                 # writes senders.csv
# edit senders.csv: fill `action` (+ optional `older_than` like 30d, 6m, 1y)
.venv/bin/python -m gmail_cleaner apply senders.csv            # DRY RUN: prints counts
.venv/bin/python -m gmail_cleaner apply senders.csv --execute  # does it; prints a run_id
.venv/bin/python -m gmail_cleaner undo <run_id> --execute
```
`action` values: `trash`, `archive`, `unsub`, `filter` (skip inbox, future mail), `filter:trash`,
`label:<name>`, `keep`. Starred messages are skipped unless `--include-starred`.
`senders.csv` includes `company` (from the sender domain) and `top_keywords` (common subject words)
to help you recognise senders quickly. Re-running `report` keeps the actions you already entered.

## Protection
`protect` flags messages that `apply` will **not trash** (archive/label still work, since nothing leaves
your mailbox): anything with an attachment, Sent and Drafts, Starred, Google Photos album shares and
Drive shares, plus your own rules in `protect.txt` (copy `protect.example.txt`). `apply --execute`
refuses to trash if `protect` was never run or the database changed since (new scan); override with
`--skip-protect-check`, or trash protected mail on purpose with `--include-protected`.
`senders.csv` shows `protected_count` and `attachment_count` per sender.

## Scheduled scans (cron)
`gmail_cleaner scheduled` is what cron runs: an incremental **read-only** scan plus `protect`. It can never
trash, archive, unsubscribe or create filters, and it never opens a browser. Safeguards:

| Risk | Mechanism |
|---|---|
| Two scans at once (cron + manual) | lock file `gmail.db.lock`; the second run skips |
| Something is wrong and you want it off | create a file named `PAUSE` next to `gmail.db`; remove it with `gmail_cleaner resume` |
| Repeating failures | 3 consecutive failures create `PAUSE` automatically (circuit breaker) |
| Expired/revoked Google token (7-day limit in Testing mode) | pauses immediately; re-run `scan --limit 1` by hand to sign in, then `resume` |
| Runaway run | stops cleanly after `--max-minutes` (default 60) and continues next time |
| Per-minute Gmail quota | waits out the minute and halves its own rate |
| Data safety | `gmail.db` is copied to `backups/` before every run (newest 7 kept) |
| Visibility | `logs/gmail_cleaner.log` (rotating, 1 MB x 5), `logs/cron.out` for crashes; `gmail_cleaner status` |

Crontab line (every 3 hours at :15, throttled to 100 units/sec):
```
15 */3 * * * cd <project> && <project>/.venv/bin/python -m gmail_cleaner --rate 100 scheduled >> logs/cron.out 2>&1
```
cron does not run while the Mac is asleep, and does not catch up afterwards. `apply` is never scheduled.

## Notes
- Full scan of 1M messages is roughly 6-7 hours at the default 200 units/sec (`--rate`). Ctrl-C is safe.
- `unsub` POSTs only to https one-click (RFC 8058) URLs; mailto / plain links are listed for you to do.
- `suggest --backend laya` is a stub until laya's local runtime/labels are verified.
- Tests: `.venv/bin/python -m pytest`
