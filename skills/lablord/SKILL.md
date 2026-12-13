---
name: lablord
description: Operate the LabLord repair-shop app (customers, repair tickets, delayed payments, and the parts inventory with categories, locations, and stock) through its CLI. Use when managing repairs or customers, chasing unpaid pickups, finding or adjusting parts, or using parts in repair tickets, in a LabLord data dir.
---

# LabLord

LabLord is a single-shop repair manager with a parts inventory: customers, repair tickets, parts, categories, and locations in one SQLite file. Operate it ONLY through the `lablord` CLI — never open or edit the database directly.

## Setup

- CLI: `lablord` (symlinked from the repo `bin/lablord`). If not on PATH, run `<repo>/bin/lablord`.
- Real store: `lablord init` creates the default `data/` database; `lablord serve` runs it.
- Demo store: `lablord init --demo` creates a fresh JSON-seeded `demo/` database. `lablord demo` initializes it only when missing, opens the browser, and serves until Ctrl+C.
- Pass global `--data-dir PATH` before the command to use another location. Use a demo or temporary directory for experiments; never initialize, seed, or modify the live `data/` dir unless the user asks.
- Add `--json` to list/show/stats for machine-readable output; parse it rather than scraping text.

## Repair workflows

- Find a customer: `lablord --data-dir D customers list --search NAME --json`
- Register a repair: `lablord --data-dir D tickets new --customer ID --device-type T --brand B --model M --serial S --issue "..."`
- Advance state: `tickets set ID --status closed`, then `--paid yes`, `--picked-up yes`, `--repaired yes|no`.
- Chase delayed payments: `tickets list --picked-up --unpaid --json` (picked up but not paid).
- Dashboard numbers: `stats --json` (pending repairs, pending payments, repair rate, out-of-stock parts).

## Inventory workflows

- Find a part: `parts list --search "10k" --json` (case/accent-insensitive, terms ANDed; `--category`, `--location`, `--stock in|out`, `--limit`).
- Check stock or location: `parts list --stock out --json`, or `parts show ID --json`.
- Add a part: `parts add --name "10 kΩ resistor" --category Resistors --location "Drawer A1" --qty 100 --value "10 kΩ" --package 0805`.
- Adjust stock: `parts adjust ID -2` (signed whole number; refuses below zero or above 1,000,000,000).
- Edit details: `parts edit ID --value "2 kΩ"`; clear a text field with `--value ""`; clear category/location with `--category none` / `--location none`.
- Categories/locations: `categories list|add|show|edit|delete`, `locations list|add|show|edit|delete`; `--category`/`--location` accept an id or a name.

## Parts in repair tickets

- List parts used: `tickets parts list TID --json`
- Use a part: `tickets parts add TID --part ID [--qty N]` — consumes stock atomically; refuses insufficient stock. Adding the same part again increases its line quantity.
- Return a part: `tickets parts remove TID --part ID` — restores its quantity to stock.
- Quantity change = remove + add (each atomic). `parts_cents` on the ticket stays a manual price; using parts does not auto-price.

## Rules the core enforces (do not fight them)

- Toggles (picked-up/paid/repaired) are only settable on a CLOSED ticket. Picked-up yes→no auto-reopens and resets repaired.
- Prices AND ticket part lines lock while closed AND paid; reopen first to edit. Any price edit clears paid.
- Prices are integer cents via `--parts`/`--repair` decimal strings (e.g. 12.34); negatives and more than two decimals are rejected.
- A ticket requires a customer at creation. Deleting a customer keeps repairs anonymized by default; `--cascade` deletes them.
- Deleting an OPEN ticket returns its parts to stock; deleting a CLOSED ticket keeps them consumed.
- A part used in any ticket cannot be deleted (the error names the ticket count); remove it from tickets first.
- Deleting a category or location keeps its parts (uncategorized/unplaced). Names are unique case-insensitively.
- Datasheet URLs must start with `http://` or `https://`.

## Safety

- Every destructive delete requires `--yes` in non-interactive use: customers, tickets, parts, categories, and locations. Confirm the exact record with `show` first; `customers delete --cascade` also deletes their repairs.
- `export --out backup.sql` is a restorable backup of the whole merged DB (JSON export is for inspection); it refuses to overwrite the live database file.
- Stop processes using the database before `init --force`; non-interactive replacement also needs `--yes`. Use `init --demo` only for demo/temporary stores.
- `seed` refuses a non-empty database; `--force` destroys existing data and needs `--yes` non-interactively. It is the small smoke fixture, not the rich demo.
- `lablord demo` never overwrites an existing demo database. `serve` requires an initialized database.
- `service install|start|stop` defaults to the user systemd manager; `--scope system` is root-only and must target an intentional non-root runtime user.

## Exit codes

0 ok, 1 error (message on stderr), 2 usage. On error, read stderr and adjust; do not retry blindly.
