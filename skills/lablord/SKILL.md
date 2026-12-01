---
name: lablord
description: Operate the LabLord repair-shop app (customers, repair tickets, delayed payments) through its CLI. Use when managing repairs or customers, or chasing unpaid pickups, in a LabLord data dir.
---

# LabLord

LabLord is a single-shop repair manager: customers and repair tickets in one SQLite file. Operate it ONLY through the `lablord` CLI — never open or edit the database directly.

## Setup

- CLI: `lablord` (symlinked from the repo `bin/lablord`). If not on PATH, run `<repo>/bin/lablord`.
- Always pass `--data-dir PATH` to choose the store. Use `--data-dir <repo>/demo` for experiments; never seed or modify the live `data/` dir unless the user asks.
- Add `--json` to list/show/stats for machine-readable output; parse it rather than scraping text.

## Core workflows

- Find a customer: `lablord --data-dir D customers list --search NAME --json`
- Register a repair: `lablord --data-dir D tickets new --customer ID --device-type T --brand B --model M --serial S --issue "..."`
- Advance state: `tickets set ID --status closed`, then `--paid yes`, `--picked-up yes`, `--repaired yes|no`.
- Chase delayed payments: `tickets list --picked-up --unpaid --json` (picked up but not paid).
- Dashboard numbers: `stats --json` (pending repairs, pending payments, repair rate).
- Export/backup: `export --out backup.sql` (restorable; the JSON export is for inspection).

## Rules the core enforces (do not fight them)

- Toggles (picked-up/paid/repaired) are only settable on a CLOSED ticket.
- Picked-up yes→no auto-reopens the ticket and resets repaired.
- Prices lock while closed AND paid; reopen first to edit a price. Any price edit clears paid.
- Prices are integer cents via `--parts`/`--repair` decimal strings (e.g. 12.34); negatives and more than two decimals are rejected.
- A ticket requires a customer at creation. Deleting a customer keeps repairs anonymized by default; `--cascade` deletes them.

## Exit codes

0 ok, 1 error (message on stderr), 2 usage. On error, read stderr and adjust; do not retry blindly.
