# LabLord

A crazy-simple repair-shop manager for an electronics repair engineer: customers, their repair tickets, and the parts inventory used in repairs — with a dashboard that surfaces pending repairs, delayed payments, and out-of-stock parts so no repair goes unforgotten, unpaid, or unfed.

Single shop, single user. Python + SQLite, CLI-first, with a server-rendered web UI (Bottle + Jinja2 + htmx + Monosharp).

## Status

Milestone 3 complete: one app merging the repair manager and the parts inventory — one CLI, one web app, one database, with parts consumed directly by repair tickets. Loopback-only, single user, no telemetry. Ready to self-host.

## Quickstart

```bash
# from the repo root; no install needed
bin/lablord --data-dir demo seed          # load synthetic demo data (repairs + inventory)
bin/lablord --data-dir demo customers list
bin/lablord --data-dir demo tickets list --picked-up --unpaid   # picked up but unpaid
bin/lablord --data-dir demo parts list --stock out              # parts to reorder
bin/lablord --data-dir demo tickets parts list 1                # parts used by ticket 1
bin/lablord --data-dir demo stats
```

Install the CLI on your PATH (optional):

```bash
ln -s "$PWD/bin/lablord" ~/.local/bin/lablord
lablord --data-dir ~/dev/lablord/demo stats   # use an absolute path from elsewhere
```

The default data dir is the app-relative `data/`. `--data-dir PATH` overrides it per command (flag > `config.py` > default); a relative path resolves against your current directory.

## Commands

```text
lablord [--data-dir PATH] COMMAND
  customers list   [--search Q] [--json]
  customers add    --name N [--phone --mail --location --notes]
  customers show   ID [--json]
  customers edit   ID [--name --phone --mail --location --notes]
  customers delete ID [--cascade] [--yes]
  tickets   list   [--search Q] [--status open|closed] [--picked-up] [--unpaid] [--customer ID] [--json]
  tickets   new    --customer ID [--device-type --brand --model --serial --issue]
  tickets   show   ID [--json]
  tickets   edit   ID [--device-type --brand --model --serial --issue --report] [--parts X --repair Y]
  tickets   set    ID (--status open|closed | --picked-up yes|no | --paid yes|no | --repaired yes|no)
  tickets   parts  list TID [--json]
  tickets   parts  add TID --part ID [--qty N]
  tickets   parts  remove TID --part ID
  tickets   delete ID [--yes]
  parts     list   [--search Q] [--category C] [--location L] [--stock in|out] [--limit N] [--json]
  parts     add    --name N [--category --location --qty --value --package --notes --datasheet]
  parts     show   ID [--json]
  parts     edit   ID [--name --category --location --value --package --notes --datasheet]
  parts     adjust ID DELTA
  parts     delete ID [--yes]
  categories list|add|show|edit|delete   (add: --name N [--notes]; delete: [--yes])
  locations  list|add|show|edit|delete   (same shape as categories)
  stats     [--json]
  export    [--out PATH]        # .sql -> SQL dump, else JSON; no --out prints JSON
  seed      [--force]           # synthetic data; refuses a non-empty DB unless --force
  serve     [--port 18743]       # web UI (needs the venv); loopback only
```

Exit codes: 0 ok, 1 error (stderr), 2 usage. `--json` gives machine-readable output for scripts and agents. `--category`/`--location` accept an id, a name, or `none`. Every destructive delete asks for confirmation; scripts and agents must pass `--yes`.

## State rules (enforced in the core, shared by every interface)

Repairs:

- A ticket is `open` or `closed`. Picked-up / paid / repaired toggles are settable only while closed.
- Picked-up yes→no means the device came back: the ticket auto-reopens and repaired resets to no.
- Prices lock only while closed AND paid. Reopen to edit a price; any price edit clears paid→no.
- `total = parts + repair` is derived, never stored or writable. Prices are integer cents (no float).
- A ticket requires a customer at creation. Deleting a customer keeps repairs anonymized by default (`customer_id` NULL); `--cascade` deletes their tickets too.

Parts in tickets (quantity consumption, no ledger):

- `tickets parts add` consumes stock atomically and refuses insufficient stock; adding a part already on the ticket increases its line quantity. `remove` returns the quantity to stock.
- Part lines are editable under the same lock as prices: closed AND paid locks them; reopen to edit.
- Deleting an OPEN ticket returns its parts to stock (work never finished); deleting a CLOSED ticket keeps them consumed. Customer `--cascade` applies the same rule per ticket.
- A part used in any ticket cannot be deleted; the error names how many tickets use it.
- `parts_cents` stays a manual price — using parts does not auto-price.

Inventory:

- Quantity is a whole number 0…1,000,000,000; `parts adjust` is atomic and refuses a result outside that range.
- Deleting a category/location keeps its parts (uncategorized/unplaced). Names are unique case-insensitively.
- Search is case- and accent-insensitive, ANDs all terms, and is capped at 500 characters.

Definitions: pending repairs = open tickets; pending payments = picked-up + unpaid; repair rate = repaired yes / all closed tickets (`n/a` when there are no closed tickets); out of stock = parts with quantity 0.

## Data model

One SQLite file (`lablord.db`) per data dir, six tables: `customers`, `tickets` (device fields, reported issue, repair report, status, picked_up/paid/repaired, parts_cents/repair_cents, nullable customer_id), `locations`, `categories`, `components` (name, value, package, notes, datasheet_url, quantity, nullable category/location), and `ticket_parts` (ticket_id, component_id, quantity; one line per part per ticket). Schema version tracked via `PRAGMA user_version` (v4; older repair DBs migrate automatically); foreign keys enforced per connection.

The v4 migration prevents IDs from being reused going forward. It cannot recover IDs already deleted before migration, so close old tabs and discard old record links before upgrading.

## Demo / dev sandbox

`demo/` is a gitignored sandbox for demonstration, development, and manual testing, separate from the live `data/` store. Seed it with `--data-dir demo seed` (customers, tickets, categories, locations, parts, and parts used on the open demo ticket); reset by deleting `demo/lablord.db` or re-seeding with `--force`. Run demo commands from the repo root or pass an absolute `--data-dir`.

## Backup

Use `lablord export --out backup.sql` for a restorable backup of the whole merged database; the SQL dump includes the schema version. SQL export refuses text containing a zero byte, which SQLite's dump would truncate. The JSON export covers all six tables and is for inspection. Export refuses to overwrite the live database file. Restore into a fresh data dir with:

```bash
mkdir -p /path/to/restore
sqlite3 /path/to/restore/lablord.db < backup.sql
```

Or stop the app before copying `lablord.db` — copying a live database mid-write can tear.

## Web UI

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python bin/lablord --data-dir demo serve   # http://127.0.0.1:18743
```

Server-rendered pages (dashboard, customers, tickets, parts, categories, locations) with htmx live search and inline updates; every form also works without JavaScript. The ticket page separates repair details, status/payments, and repair report/parts-used into sharp panels; part actions preserve drafts elsewhere and a print summary uses saved values only. The web layer is a thin adapter over the same core rules as the CLI. Binds 127.0.0.1 only; Host + Origin/CSRF guards; framing headers on every response; UTF-8 form handling; no telemetry.

Start a repair from the dashboard or a customer record. Search the repair list by ticket number (`#123`), customer, device, or serial, or use the Open, Awaiting pickup, and Picked up unpaid views. On a ticket, use the status, payment, and pickup dropdowns to record the handoff. Save prices, repair details, and the repair report separately. The print summary uses saved values only.

## Deploy (self-host)

One process plus one data file. From a checkout:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python bin/lablord --data-dir /path/to/data serve --port 18743
```

The loopback port defaults to 18743 (`DEFAULT_PORT` in `config.py`). Point `--data-dir` at a persistent directory and back it up with `export`. Keep it on loopback: the app rejects non-loopback Host and Origin headers by design, and auth is not built in. To use it from another machine, tunnel the port over SSH (`ssh -L 18743:127.0.0.1:18743 user@host`) and open `http://127.0.0.1:18743`. Optional systemd user service:

```ini
[Unit]
Description=LabLord repair shop
[Service]
WorkingDirectory=%h/dev/lablord
ExecStart=%h/dev/lablord/.venv/bin/python %h/dev/lablord/bin/lablord --data-dir %h/dev/lablord/data serve --port 18743
UMask=0077
Restart=on-failure
[Install]
WantedBy=default.target
```

The CLI itself needs no dependencies (system Python); only `serve` needs the venv.

## Development

```bash
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
```

Tests use fresh temp databases, never `data/`. The CLI tests also run on system Python; the web tests need the venv (Bottle/Jinja2). `tests/browser_check.py` is an optional Playwright acceptance script (not part of discovery). See `AGENTS.md` for constraints and `skills/lablord/SKILL.md` for the agent operating guide.

## License

MIT — see LICENSE.
