# LabLord

A crazy-simple repair-shop manager for an electronics repair engineer: customers, their repair tickets, and the parts inventory used in repairs — with a dashboard that surfaces pending repairs, delayed payments, and out-of-stock parts so no repair goes unforgotten, unpaid, or unfed.

Single shop, single user. Python + SQLite, CLI-first, with a server-rendered web UI (Bottle + Jinja2 + htmx + Monosharp).

## Status

Milestone 3 complete: one app merging the repair manager and the parts inventory — one CLI, one web app, one database, with parts consumed directly by repair tickets. Loopback-only, single user, no telemetry. Ready to self-host.

## Quickstart

```bash
# Debian with root in the host or image build:
apt-get update && apt-get install -y --no-install-recommends python3 python3-bottle python3-jinja2
# In an unprivileged Debian container, instead run: sh bin/setup-debian-deps
bin/lablord demo
```

`lablord demo` creates the demo database on first run, opens the browser, and keeps the temporary server running until Ctrl+C. Use `--no-browser` on a headless machine or `--port 9000` to choose another port. To create the demo without serving it, run `bin/lablord init --demo`.

When you're ready to set up your shop:

```bash
bin/lablord init
bin/lablord serve
```

Install the CLI on your PATH (optional):

```bash
mkdir -p ~/.local/bin
ln -s "$PWD/bin/lablord" ~/.local/bin/lablord
lablord demo
lablord --data-dir ~/dev/lablord/demo stats   # use an absolute path from elsewhere
```

`lablord init` creates the app-relative `data/` database; `lablord init --demo` creates the app-relative `demo/` database. The global `--data-dir PATH` overrides either default (flag > `config.py` > default); a relative path resolves against your current directory. Regular CLI commands and `serve` refuse a missing database instead of silently creating storage. `seed` is an explicit fixture initializer for testing.

For a portable single-directory setup, keep the shop in `data/` and move it with the checkout while LabLord is stopped. Git ignores `data/`, so a clone or Git-only transfer does not include shop records. If the checkout moves, update any explicit `--data-dir` used by the agent and the web launcher.

## Commands

```text
lablord [--data-dir PATH] COMMAND
  customers list   [--search Q] [--json]
  customers add    --name N [--phone --mail --location --notes] [--json]
  customers show   ID [--json]
  customers edit   ID [--name --phone --mail --location --notes]
  customers delete ID [--cascade [--expected-cascade SNAPSHOT]] [--yes]
  tickets   list   [--search Q] [--status open|closed] [--picked-up | --awaiting-pickup] [--unpaid] [--customer ID] [--json]
  tickets   new    --customer ID [--device-type --brand --model --serial --issue] [--json]
  tickets   show   ID [--json]
  tickets   edit   ID [--device-type --brand --model --serial --issue --report] [--parts X --repair Y]
  tickets   set    ID (--status open|closed | --picked-up yes|no | --paid yes|no | --repaired yes|no)
  tickets   parts  list TID [--json]
  tickets   parts  add TID --part ID [--qty N]
  tickets   parts  set-qty TID --part ID --qty N [--expected-qty OLD]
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
  init      [--demo] [--force [--yes]]   # fresh DB in data/ (or demo/ with --demo)
  demo      [--port 18743] [--no-browser] # ensure demo DB, introduce, open browser, serve
  seed      [--force [--yes]]   # small smoke fixture; refuses a non-empty DB unless --force
  serve     [--port 18743]       # web UI; loopback; requires initialized DB
  service   install [--scope user|system] [--port 18743] [--user USER]
  service   start|stop [--scope user|system]
  service   status [--scope user|system] [--json]
```

Exit codes: 0 ok, 1 error (stderr), 2 usage. `--json` gives machine-readable output for scripts and agents. `--category`/`--location` accept an unambiguous ID or name, explicit `id:ID` / `name:NAME`, or `none`. Use the explicit form if a name looks like an ID (or is literally `none`). Every destructive delete asks for confirmation; scripts and agents must pass `--yes`. `init --force` also requires `--yes` in non-interactive use.

For agent intake, install `skills/lablord/` into your Hermes profile's skills directory. The agent CLI and web UI use the same app-relative `data/` directory by default. If you choose a different store, point both at it with `--data-dir`. `customers add --json` and `tickets new --json` return `{"id": ...}`; follow with `show --json` to verify the new record. `tickets list --awaiting-pickup` matches the web UI's closed, not-picked-up view.

For code changes and container troubleshooting, also install `skills/lablord-dev/`. Keep operations and development separate: do not run fixtures or smoke tests against the shop directory.

## State rules (enforced in the core, shared by every interface)

Repairs:

- A ticket is `open` or `closed`. Picked-up / paid / repaired toggles are settable only while closed.
- Picked-up yes→no means the device came back: the ticket auto-reopens and repaired resets to no.
- Prices lock only while closed AND paid. Reopen to edit a price; any price edit clears paid→no.
- `total = parts + repair` is derived, never stored or writable. Prices are integer cents (no float).
- A ticket requires a customer at creation. Deleting a customer keeps repairs anonymized by default (`customer_id` NULL); `--cascade` deletes their tickets too.
- Cascade deletion stops if the linked repair set or its open/closed state changes after confirmation. Agents should read `cascade_snapshot` from `customers show ID --json`, confirm that scope, and pass it as `--expected-cascade` on the delete command.

Parts in tickets (quantity consumption, no ledger):

- `tickets parts add` consumes stock atomically and refuses insufficient stock; adding a part already on the ticket increases its line quantity. `remove` returns the quantity to stock.
- `tickets parts set-qty` changes an existing line to a positive quantity and moves only the difference in stock in the same transaction. Use `--expected-qty` to refuse a change if the line was edited since you read it.
- Part lines are editable under the same lock as prices: closed AND paid locks them; reopen to edit.
- Deleting an OPEN ticket returns its parts to stock (work never finished); deleting a CLOSED ticket keeps them consumed. Customer `--cascade` applies the same rule per ticket.
- If a ticket's open/closed state at deletion differs from the state shown in the prompt, LabLord refuses the deletion. Review the current stock consequence before confirming again.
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

`demo/` is a gitignored sandbox for demonstration, development, and manual testing, separate from the live `data/` store. `lablord init --demo` loads `src/lablord/fixtures/demo.json`: 65 synthetic customers, 183 tickets across six months, 57 parts, and stock levels that reflect parts used in repairs. The six-month ticket history ends yesterday (UTC) each time you initialize it.

`lablord demo` initializes that database only when it is missing, prints a short introduction and URL, opens the browser, and serves until Ctrl+C. To reset an existing demo, stop any server using it first:

```bash
bin/lablord init --demo --force --yes
```

For an isolated copy, run `bin/lablord --data-dir /path/to/scratch init --demo`. Initialization refuses to replace an existing database without `--force`.

## Backup

Use `lablord export --out backup.sql` for a restorable backup of the whole merged database; the SQL dump includes the schema version. SQL export refuses text containing a zero byte, which SQLite's dump would truncate. The JSON export covers all six tables and is for inspection. Export refuses to overwrite the live database file. Restore into a fresh data dir with:

```bash
mkdir -p /path/to/restore
sqlite3 /path/to/restore/lablord.db < backup.sql
```

Or stop the app before copying `lablord.db` — copying a live database mid-write can tear.

## Web UI

```bash
bin/lablord demo   # http://127.0.0.1:18743
```

Server-rendered pages (dashboard, customers, tickets, parts, categories, locations) with htmx live search and inline updates; every form also works without JavaScript. The ticket page separates repair details, status/payments, and repair report/parts-used into sharp panels; part actions preserve drafts elsewhere and a print summary uses saved values only. The web layer is a thin adapter over the same core rules as the CLI. Binds 127.0.0.1 only; Host + Origin/CSRF guards; framing headers on every response; UTF-8 form handling; no telemetry.

Start a repair from the dashboard or a customer record. Search the repair list by ticket number (`#123`), customer, device, or serial, or use the Open, Awaiting pickup, and Picked up unpaid views. On a ticket, use the status, payment, and pickup dropdowns to record the handoff. Save prices, repair details, and the repair report separately. If another window or the CLI changed that section while you were editing, the app leaves your draft on the page without overwriting the saved record. Copy the draft before reloading and reconcile it with the saved values. The print summary uses saved values only.

Customer, part, category, and location edit forms also keep your draft and refuse to overwrite newer edits. Stock movements alone do not block a part details save.

Open repair pages check for saved changes when you return to the tab and about every ten seconds while the tab is visible. A banner offers to reload the ticket without refreshing or locking the form automatically. Save or copy any draft before reloading. Without JavaScript, refresh manually.

## Deploy (self-host)

One process plus one data file. From a checkout:

Install the Debian packages from Quickstart. In a container, keep the checkout and its app-relative `data/` on a persistent mount and run the web server in the foreground under the host's container supervisor. Initialize a new store once, then start the server:

```bash
bin/lablord init
bin/lablord serve
```

The default listener is `127.0.0.1:18743` (`DEFAULT_PORT` in `config.py`). Use `--data-dir` or `--port` only when intentionally overriding a default. Keep the listener on loopback: the app rejects non-loopback Host and Origin headers by design, and auth is not built in. To use it from another machine, tunnel the port over SSH (`ssh -L 18743:127.0.0.1:18743 user@host`) and open `http://127.0.0.1:18743`.

For an initialized shop, install a systemd user service:

```bash
bin/lablord service install
bin/lablord service stop
bin/lablord service start
```

For a system-wide service, use a checkout readable by the runtime user (for example `/opt/lablord`) and an existing non-root account (here `lablord`). Initialize a writable data directory as that user:

```bash
sudo install -d -o lablord -g lablord -m 700 /srv/lablord
sudo -u lablord bin/lablord --data-dir /srv/lablord init
sudo bin/lablord --data-dir /srv/lablord service install --scope system --user lablord
sudo bin/lablord service stop --scope system
```

`service install` writes and enables `lablord.service`, then starts or restarts it and waits for LabLord to bind its web listener. Reinstall an older LabLord-generated unit to adopt the readiness check. The unit records absolute paths. For a custom path or port, use `lablord --data-dir /path/to/data service install --port 9000`; `start` and `stop` use the installed settings. By default the unit goes under `~/.config/systemd/user/` (or `$XDG_CONFIG_HOME/systemd/user/`); system scope uses `/etc/systemd/system/`. A user service runs only while you are logged in; run `loginctl enable-linger $USER` once so it starts at boot and keeps running after logout.

Run `lablord service status --scope user --json` (or `--scope system`) to inspect the installed target, URL and runtime user when detectable. If the target is unknown, check your deployment rather than assuming it uses `data/`. The service does not change ordinary CLI defaults: pass `--data-dir` to CLI commands only if the installed service was configured with a different store. For the private system-wide store above, use `sudo -u lablord /opt/lablord/bin/lablord --data-dir /srv/lablord stats --json` from an authorized account. Do not loosen database permissions to give an agent access.

The launcher and generated systemd unit use `/usr/bin/python3`. The CLI needs only the standard library. The web app uses system-installed Debian packages, or the packages unpacked into `.deps/debian` by `sh bin/setup-debian-deps`. Neither path uses a project venv or pip.

## Development

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD/.deps/debian/usr/lib/python3/dist-packages:$PWD/src" \
  /usr/bin/python3 -m unittest discover -s tests -v
/usr/bin/python3 tests/workflow_smoke.py
```

Tests use fresh temp databases, never the shop directory. The workflow smoke test starts a scratch web server and verifies writes made through the CLI. `tests/browser_check.py` is optional and needs an environment that already provides Playwright and Chromium. See `AGENTS.md` for constraints and `skills/lablord/SKILL.md` for the agent operating guide.

## License

MIT — see LICENSE.
