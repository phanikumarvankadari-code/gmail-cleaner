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

## Notes
- Full scan of 1M messages is roughly 6-7 hours at the default 200 units/sec (`--rate`). Ctrl-C is safe.
- `unsub` POSTs only to https one-click (RFC 8058) URLs; mailto / plain links are listed for you to do.
- `suggest --backend laya` is a stub until laya's local runtime/labels are verified.
- Tests: `.venv/bin/python -m pytest`
