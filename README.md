# LabLord

A crazy-simple repair-shop manager for an electronics repair engineer: customers, their repair tickets, and the parts inventory used in repairs — with a dashboard that surfaces pending repairs, delayed payments, and out-of-stock parts so no repair goes unforgotten, unpaid, or unfed.

Single shop, single user. Python + SQLite, CLI-first, with a server-rendered web UI (Bottle + Jinja2 + htmx + Monosharp).

## Status

**LabLord v0.2** adds a shared device catalogue, bulk editing with preview and confirmation, and private change history. Repairs and parts inventory share one database across the CLI and web app.

**Upgrading:** Stop older writers and back up the shop before the first launch or CLI read. Opening the shop upgrades it to schema v9. To roll back, use the previous version with its pre-upgrade copy, not the upgraded database.

Loopback-only, single user, no telemetry. Provision the local operator before starting the updated web service.

## Quickstart

```bash
# Requires Python 3.11+ with venv support. On Debian: apt-get install python3 python3-venv
sh bin/setup-venv
bin/lablord demo
```

Dependencies are pinned in `requirements.txt` and installed only into `.venv`; `sh bin/setup-venv --dev` also installs Playwright for the optional browser checks. No system-wide Python libraries are required.

The demo login is `demo:demo` (username `demo`, password `demo`). Never enter real customer information or images in the public demo. `lablord demo` creates the demo database on first run, opens the browser, and keeps the temporary server running until Ctrl+C. Use `--no-browser` on a headless machine or `--port 9000` to choose another port. To create the demo without serving it, run `bin/lablord init --demo`.

When you're ready to set up your shop:

```bash
bin/lablord init          # new shop only; skip for an existing database
bin/lablord auth setup    # once, at an interactive terminal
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

For a portable single-directory setup, keep the shop in `data/` and move it with the checkout while LabLord is stopped. Git ignores `data/` and `.venv/`, so a clone or Git-only transfer does not include shop records or the virtualenv. If the checkout moves, rerun `sh bin/setup-venv` and update any explicit `--data-dir` used by the agent and the web launcher.

## Commands

```text
lablord [--data-dir PATH] COMMAND
  customers list   [--search Q] [--json]
  customers add    --name N [--company --phone --mail --location --notes] [--json]
  customers show   ID [--json]
  customers edit   ID [--name --company --phone --mail --location --notes]
  customers delete ID [--cascade] [--expected-revision REV --yes]
  tickets   list   [--search Q] [--status open|waiting|overdue|closed] [--picked-up | --awaiting-pickup] [--unpaid] [--customer ID] [--json]
  tickets   new    --customer ID [--device-type --brand --model --serial --issue --diagnosis-report] [--json]
  tickets   show   ID [--json]
  tickets   edit   ID [--device-type --brand --model --serial --issue --diagnosis-report --report] [--diagnosis X --parts Y --repair Z]
  tickets   set    ID (--status open|waiting|closed | --picked-up yes|no | --paid yes|no | --repaired yes|no)
  tickets   parts  list TID [--json]
  tickets   parts  add TID --part ID [--qty N]
  tickets   parts  set-qty TID --part ID --qty N [--expected-qty OLD]
  tickets   parts  remove TID --part ID
  tickets   delete ID [--expected-revision REV --yes] [--expected-photos SNAPSHOT]
  parts     list   [--search Q] [--category C] [--location L] [--stock in|out] [--limit N] [--json]
  parts     add    --name N [--category --location --qty --value --package --notes --datasheet]
  parts     show   ID [--json]
  parts     edit   ID [--name --category --location --value --package --notes --datasheet]
  parts     adjust ID DELTA
  parts     delete ID [--expected-revision REV --yes]
  categories list|add|show|edit|delete   (add: --name N [--notes]; delete: [--yes])
  locations  list|add|show|edit|delete   (same shape as categories)
  stats     [--json]
  devices   list [--search TEXT] [--json]
  devices   show ID [--json]
  history   {customers,tickets,parts} ID [--before EVENT_ID] [--json]
  backup    NEW_DIRECTORY     # database, checksums and original photos
  restore   BACKUP_DIRECTORY --to NEW_DIRECTORY
  photos-cleanup [--yes]      # remove unreferenced files after reviewing backup
  export    [--out PATH]        # .sql -> SQL dump, else JSON; no --out prints JSON
  init      [--demo] [--force [--yes]]   # fresh DB in data/ (or demo/ with --demo)
  demo      [--port 18743] [--no-browser] # ensure demo DB, introduce, open browser, serve
  seed      [--force [--yes]]   # requires a scratch --data-dir; refuses the configured shop
  auth      setup | passwd  # configure or reset browser credentials locally
  serve     [--port 18743] [--unix-socket PATH] # web UI; requires initialized DB
  service   install [--scope user|system] [--port 18743] [--user USER]
  service   start|stop [--scope user|system]
  service   status [--scope user|system] [--json]
```

Exit codes: 0 ok, 1 error (stderr), 2 usage. `--json` gives machine-readable output for scripts and agents. `--category`/`--location` accept an unambiguous ID or name, explicit `id:ID` / `name:NAME`, or `none`. Use the explicit form if a name looks like an ID (or is literally `none`). Interactive deletes ask for confirmation. **Script change:** Before deleting a customer, ticket or part with `--yes`, run the corresponding `show ID --json`, review that record and affected work, and pass `--expected-revision` with its `delete_revision`. A new edit, linked repair, photo change or stock movement affecting that confirmation can invalidate it. If refused, review again; never fetch and retry automatically. `init --force` also requires `--yes` in non-interactive use.

For agent intake, install `skills/lablord/` into your Hermes profile's skills directory. The agent CLI and web UI use the same app-relative `data/` directory by default. If you choose a different store, point both at it with `--data-dir`. `customers add --json` and `tickets new --json` return `{"id": ...}`; follow with `show --json` to verify the new record. `tickets list --awaiting-pickup` matches the web UI's closed, not-picked-up view.

For code changes and container troubleshooting, also install `skills/lablord-dev/`. Keep operations and development separate: do not run fixtures or smoke tests against the shop directory.

## Devices

Use **Devices** to search the catalogue by type, brand or model. Open a row to see the repairs for that model. **New repair** on a model page fills in the three device fields, not the customer or serial. **View model repairs** on a saved repair links back to the catalogue.

At intake or when editing a repair, open any dropdown to browse or type to narrow the results. Type filters brand; type and brand filter model. You can also start in Model and choose a full path. Use the arrow keys and Enter to choose, Escape to close, or leave your own text in the field. New entries are written only when you save the repair details. Without JavaScript the inputs still accept free text, and Devices still supports search and starting a repair.

A model is a type/brand/model combination, not a physical unit. Case and repeated spaces do not create duplicate paths. Incomplete paths remain distinct. The catalogue keeps previously used entries even when their last repair is moved or deleted. Changing a ticket does not rename a shared model. Serials remain on the individual repair and are never used to merge customers or visits.

### Manage Devices

Use **Devices → Manage Devices** for catalogue-wide changes. For a single model, **Manage this model** on its page preselects it. To change only one visit, edit that repair instead.

- **Move to category:** select one or several models, then choose or type a category. Filtering does not clear checked rows. Brands and model names stay intact.
- **Rename category / brand:** select one model to identify the shared label. This affects every model using it, including archived entries. A rename cannot combine two existing categories or brands. Use **Move to category** to group models under an existing category. **Rename model** changes just the selected catalogue entry and its repairs.
- **Merge duplicates:** select the duplicates and choose a different active model to keep. Their repairs take the destination path, including any blank fields. Duplicate labels are archived, not deleted. Customers, serials, charges, statuses and individual repair visits stay separate. Ordinary moves and renames refuse duplicate paths.
- **Archive unused:** hide entries with zero repairs from suggestions, Devices and CLI lookups. To use that exact path again choose **Archived → Restore**. Restoring a label does not reverse a merge.

**Preview changes** lists the before/after paths and affected repair numbers. Check them before **Confirm changes**. The server rechecks the proposal under a write lock and saves the batch together or not at all. If the selection, destination or repairs changed, preview again. See **Catalogue history** for timestamped operations, including changes to unused labels, and **History** on each changed repair for its actual field differences. Keep private information out of catalogue labels; unlike repair notes, they are reusable and their history remains after a ticket is deleted.

## State rules (enforced in the core, shared by every interface)

Repairs:

- Company is optional and searchable in customers and repairs. Customer notes are for internal descriptions.
- Diagnosis report (`--diagnosis-report`) is internal. Only the final report (`--report`) appears on the customer printout, with the three charges. Private fields are still available to the operator, exports and backups.
- Waiting for parts (`--status waiting`) remains open. Use `--status open` to resume work. The overdue filter shows open tickets at least seven full days from intake, including waiting tickets.
- Paid and picked-up times are recorded in UTC on each transition to yes, cleared on reversal. Historical flags without reliable timestamps keep unknown dates.
- A ticket is `open` or `closed`. Picked-up / paid / repaired toggles are settable only while closed.
- Picked-up yes→no means the device came back: the ticket auto-reopens and repaired resets to no.
- Prices lock only while closed AND paid. Reopen to edit a price; any price edit clears paid→no.
- `total = diagnosis + parts + labour` is derived, never stored or writable. Prices are integer cents (no float).
- A ticket requires a customer at creation. Deleting a customer retains repairs and attached photos by default (`customer_id` NULL); `--cascade` deletes their tickets too.
- Both unlinking and cascading check the customer and linked work under the write lock. `--expected-cascade` with `cascade_snapshot` is accepted as an alias for the customer revision.

Parts in tickets (quantity consumption, no ledger):

- `tickets parts add` consumes stock atomically and refuses insufficient stock; adding a part already on the ticket increases its line quantity. `remove` returns the quantity to stock.
- `tickets parts set-qty` changes an existing line to a positive quantity and moves only the difference in stock in the same transaction. Use `--expected-qty` to refuse a change if the line was edited since you read it.
- Part lines are editable under the same lock as prices: closed AND paid locks them; reopen to edit.
- Deleting an OPEN ticket returns its parts to stock (work never finished); deleting a CLOSED ticket keeps them consumed. Customer `--cascade` applies the same rule per ticket.
- If a ticket's open/closed state at deletion differs from the state shown in the prompt, LabLord refuses the deletion. Review the current stock consequence before confirming again.
- A part used in any ticket cannot be deleted; the error names how many tickets use it.
- `parts_cents` stays a manual price — using parts does not auto-price.

Inventory:

- Quantity is a whole number 0…1,000,000,000 (validated by the app and SQLite triggers installed on first open, including existing v5 stores); `parts adjust` is atomic and refuses a result outside that range.
- Deleting a category/location keeps its parts (uncategorized/unplaced). Names are unique case-insensitively.
- Search is case- and accent-insensitive, ANDs all terms, and is capped at 500 characters.

Definitions: pending repairs = open tickets; pending payments = picked-up + unpaid; repair rate = repaired yes / all closed tickets (`n/a` when there are no closed tickets); out of stock = parts with quantity 0.

## Data model

One SQLite file (`lablord.db`) per data dir, twelve tables: `customers`, `tickets` (device fields, reported issue, repair report, status, picked_up/paid/repaired, parts_cents/repair_cents, nullable customer_id), `locations`, `categories`, `components` (name, value, package, notes, datasheet_url, quantity, nullable category/location), `ticket_parts` (ticket_id, component_id, quantity; one line per part per ticket), `ticket_photos` (metadata and storage keys), `record_history` (field changes), `device_types`, `device_brands`, `device_models` and `ticket_devices` (one optional model link per repair). The v8 upgrade indexes existing device text without rewriting tickets or inferring units. The v9 upgrade adds an archive flag; all existing models start active and repair data is unchanged. Schema version tracked via `PRAGMA user_version` (v9; stop older writers and back up before first use, including CLI reads, because opening an older store migrates it automatically); foreign keys enforced per connection.

The v4 migration prevents IDs from being reused going forward. It cannot recover IDs already deleted before migration, so close old tabs and discard old record links before upgrading.

## Demo / dev sandbox

`demo/` is a gitignored sandbox for demonstration, development, and manual testing, separate from the live `data/` store. `lablord init --demo` loads `src/lablord/fixtures/demo.json`: 65 synthetic customers, 183 tickets across six months, 57 parts, and stock levels that reflect parts used in repairs. Demo and seed stores also include sample catalogue entries with no repairs. The six-month ticket history ends yesterday (UTC) each time you initialize it.

`lablord demo` initializes that database only when it is missing, prints a short introduction and URL, opens the browser, and serves until Ctrl+C. Existing stores must have the `demo_fixture` marker created by `init --demo`, even in the default `demo/` directory. If an older demo lacks the marker, use a fresh directory. To reset an existing demo, stop any server using it first:

```bash
bin/lablord init --demo --force --yes
```

For an isolated copy, run `bin/lablord --data-dir /path/to/scratch init --demo`. Initialization refuses to replace an existing database without `--force`.

## Repair photos

Pillow, with JPEG, PNG and WebP support, is installed into `.venv` by `sh bin/setup-venv`. The regular repair CLI does not import Pillow; photo operations do. Use Create & add photos to save a new repair first or open Photos on an existing ticket. Check the repair and device before selecting Intake, During repair, Final or Other. Photos are optional even on closed or paid tickets. Use synthetic images in tests. Originals retain metadata, possibly GPS and serial numbers. Keep originals, thumbnails, previews, captions and backups private. Photos are not printed on customer summaries. Convert unsupported formats such as HEIC before upload.

A duplicate upload checks the saved original before reporting success and does not replace a caption. If the original is missing or damaged, recover it from a verified backup.

Removing a customer link does not erase identifying photos. Before `--yes`, check `photo_count` and the linked repairs. For tickets with photos pass `--expected-photos` from `tickets show ID --json` (`photo_snapshot`). For a customer, confirm the revision even when retaining repairs. If anything changes, review again. Deleting a repair removes its photo references. After verifying backups, run `lablord photos-cleanup` during maintenance to remove orphaned files. Never clean up a partially restored store. Reset/reseed is refused while photos are attached or files remain in photo storage. Use a fresh directory if in doubt. Backups keep deleted photos until rotated under your retention policy.

## Private record history

Open **History** on a saved customer, repair ticket or inventory part to see the newest changes first. The panel starts collapsed and scrolls independently; **Collapse History** closes it. Phones stack Before and After vertically. Changes made together share a timestamp heading. A stock entry shows the movement and links to the repair that used or returned the part. Without JavaScript, the disclosure offers a separate read-only page. Original RepairFlow notes are under the ticket’s History, not in the printable report.

Use `bin/lablord history tickets 12` or `bin/lablord history parts 3 --json` for the same record changes. Use `--before` with the returned `next` event ID for older entries. Times are stored in UTC and displayed in the server’s local time zone. The source identifies the interface, not a person. Older shops start recording at upgrade; the app cannot recreate previous edits. LabLord records changes through its own connections, not external SQL edits. This is not a tamper-proof ledger.

**Privacy:** History includes old phone numbers, notes, reports and charges. Protect the database, backups and exports accordingly. Deleting a customer or ticket redacts personal field values in that record’s history, not surviving related records or earlier backups. Stock movements, status facts and references can remain. A deleted record can no longer be opened in History. Use a fresh directory for synthetic data; do not use reseeding as a privacy wipe.

## Backup

Before upgrading, stop writers and make a protected copy of the complete original store, including any SQLite sidecars. Keep it until the upgrade and restore drill pass. Do not start a previous binary against the newer schema. Starting with v5, use a unique new backup directory outside the data directory:

```bash
umask 077
bin/lablord backup /private/backup-001
bin/lablord restore /private/backup-001 --to /private/restore-check
bin/lablord --data-dir /private/restore-check stats
```

This captures the database and referenced originals together. Both backup and restore check the required schema, relationships and sample reads. Restore verifies the files, rebuilds previews and assigns the restored store a new identity. Treat a backup as an archive: never use it as `--data-dir`, even for inspection. Restore to a new directory first. If initialization reports leftover SQLite journal, WAL or SHM files, preserve the entire directory for recovery; do not delete the sidecar files or force a reset. The operator credential is intentionally not included; configure access separately. Inspect the restored tickets and their photos before switching stores. Keep another protected copy off the device.

SQL and JSON exports include metadata but **not image bytes**. They are not a full backup. Use `lablord export --out backup.sql` for a database-only dump; choose a new output filename each time. Export never overwrites an existing file. SQL export refuses text containing a zero byte, which SQLite's dump would truncate. The JSON export is for inspection. Restore into a fresh data dir, then verify the database (`integrity_check` should print `ok`; `foreign_key_check` should print nothing):

```bash
umask 077
mkdir -p /path/to/restore
sqlite3 -bail /path/to/restore/lablord.db < backup.sql
sqlite3 /path/to/restore/lablord.db 'PRAGMA integrity_check; PRAGMA foreign_key_check;'
```

Stop LabLord before switching to a restored store or copying `lablord.db`. Copying a live database mid-write can tear. SQL dumps omit the old form identity. On SQL-restored stores without a persistent identity, forms expire on every server restart. Copy pending notes before closing old tabs, open a fresh page and verify the customer and device before editing a restored record.

## Browser access and upgrades

Save open drafts and back up the shop before an upgrade. Stage a complete release rather than replacing templates under a running server. From the checkout, run `bin/lablord auth setup` as the service user against the existing initialized store, then restart under the existing supervisor. Do not initialize an existing shop. For another store use `bin/lablord --data-dir PATH auth setup`. The normal `serve` command has no default password, even for demo data. Only `lablord demo` enables `demo:demo`, in memory, without changing `.operator`. Use the default dedicated demo directory or a fresh `init --demo` store. Both listeners return 503 until configured. Verify `/login` and sign in before resuming work. Existing CLI operations do not require browser credentials.

Use a unique passphrase of at least 15 characters. The accepted range is 6–256 characters; short passwords are much easier to guess if the credential file is copied. The owner-only `.operator` file contains the username and salted scrypt hash, not the password. Keep the data directory private. SQL and JSON exports omit credentials; provision a new operator on a fresh restore. A full directory backup contains credentials and must be protected. Run `bin/lablord auth passwd` locally to reset the password. Login hashing needs about 128 MiB of available memory. Five consecutive failures trigger a 30-second cooldown.

Use the user menu to view the profile or log out. There is no idle or absolute timeout. Lock the workstation when unattended. Browser session cookies, logout, server restart, credential replacement and the 64-session limit determine when sign-in is needed. After an interrupted edit in the same store, use the sign-in link in a new tab, resume, review and explicitly save again. A restored or reset store rejects previous forms, even if a repair number matches. Copy any notes before reopening and verify the customer and device before re-entering them. With JavaScript off, copy pending edits before leaving a form or restarting. No writes are automatically replayed.

Keep the default loopback or private socket with an SSH tunnel. Sign-in does not encrypt HTTP. Do not expose this service directly on a LAN or the internet. A separate HTTPS deployment requires an explicit origin and proxy review. To roll back, stop the service, preserve the current store and credentials, restore the previous source and keep the older unauthenticated app isolated.

## Web UI

```bash
bin/lablord demo   # http://127.0.0.1:18743
```

Server-rendered pages (dashboard, customers, tickets, parts, categories, locations) with htmx live search and inline updates; every form also works without JavaScript. The ticket page separates repair details, status/payments, and repair report/parts-used into sharp panels; part actions preserve drafts elsewhere and a print summary uses saved values only. The web layer is a thin adapter over the same core rules as the CLI. Binds 127.0.0.1 only; Host + Origin/CSRF guards; framing headers on every response; UTF-8 form handling; no telemetry.

Start a repair from the dashboard or a customer record. Search the repair list by ticket number (`#123`), customer, device, or serial, or use the Open, Awaiting pickup, and Picked up unpaid views. On a ticket, use the status, payment, and pickup dropdowns to record the handoff. With more than 200 parts in inventory, select **Choose a part…** to load the picker on demand. Save prices, repair details, and the repair report separately. If another window or the CLI changed that section while you were editing, the app leaves your draft on the page without overwriting the saved record. Copy the draft before reloading and reconcile it with the saved values. The print summary uses saved values only. If charges change before payment or pickup, review the new prices before continuing, including when reversing pickup. Locked fields and their total show saved charges; rejected draft amounts are labelled separately. If a selected part changes name, value or package, reselect it before use.

Customer, part, category, and location edit forms also keep your draft and refuse to overwrite newer edits. Stock movements alone do not block a part details save.

Open repair pages check for saved changes when you return to the tab and about every ten seconds while the tab is visible. A banner offers to reload the ticket without refreshing or locking the form automatically. Save or copy any draft before reloading. Without JavaScript, refresh manually.

## Deploy (self-host)

One process plus one data file. From a checkout:

Set up the virtualenv with `sh bin/setup-venv` from Quickstart. In a container, keep the checkout and its app-relative `data/` on a persistent mount and run the web server in the foreground under the host's container supervisor. Initialize a new store once, then start the server:

```bash
bin/lablord init          # new shop only; skip for an existing database
bin/lablord auth setup    # once, at an interactive terminal
bin/lablord serve
```

The default listener is `127.0.0.1:18743` (`DEFAULT_PORT` in `config.py`). Use `--data-dir` or `--port` only when intentionally overriding a default. Keep the listener on loopback: the app rejects non-loopback Host and Origin headers by design. To use it from another machine, tunnel the port over SSH (`ssh -L 18743:127.0.0.1:18743 user@host`) and open `http://127.0.0.1:18743`.

### Hermes s6 container

For the Hermes container layout with the checkout at `/opt/data/lablord`, run `sh bin/setup-venv` once in the checkout, then run `sh deploy/s6/register` inside the container. It registers `lablord serve` in the unprivileged Hermes s6 tree using the checkout's `.venv`. For autostart after container restart or recreation, install a host-owned copy of `deploy/s6/register` as an executable, read-only bind mount at `/etc/cont-init.d/03-lablord` in the host's container configuration. The hook runs after the Hermes service directory is prepared and drops privileges before registering the service. Do not mount a hook that the container's `hermes` user can edit. A runtime registration alone is not a boot configuration.

The LabLord process owns the private browser socket at `/opt/data/lablord/.run/browser.sock`; `deploy/s6/browser-relay.py` is legacy only and is not started by the current hook. When upgrading from the two-service relay setup, replace the host-owned hook and recreate the container with a fresh supervisor tree. Do not start the old relay alongside the new listener. If Podman doesn't publish a port, forward to the socket through SSH: `ssh -N -L 127.0.0.1:18743:/HOST_DATA/lablord/.run/browser.sock USER@PODMAN_HOST`. Replace `/HOST_DATA` with the host's bind-mount source for `/opt/data`. On the Podman host, the SSH account must be able to access the owner-only socket. Open `http://127.0.0.1:18743` on the computer running the tunnel. This doesn't expose the web UI on a LAN interface.

### systemd hosts

For an initialized shop, install a systemd user service:

```bash
bin/lablord service install
bin/lablord service stop
bin/lablord service start
```

Prefer the user service for a checkout that a non-root user can edit. For a system-wide service, the installer runs Python as root even though the generated service runs as a non-root account. Use a root-owned checkout readable by the runtime user (for example `/opt/lablord`), including the launcher, `config.py`, source, and `.venv`; the virtualenv must be executable by the runtime account. No non-root user should be able to modify those files or replace them through an ancestor directory. Run the absolute trusted entrypoint with root's trusted `PATH` and environment; do not use a user-writable launcher, checkout, or dependencies with `sudo`. Keep the writable data directory separate and initialize it as the existing non-root runtime account (here `lablord`):

```bash
sudo install -d -o lablord -g lablord -m 700 /srv/lablord
sudo -u lablord /opt/lablord/.venv/bin/python -I /opt/lablord/bin/lablord --data-dir /srv/lablord init
sudo -- /opt/lablord/.venv/bin/python -I /opt/lablord/bin/lablord --data-dir /srv/lablord service install --scope system --user lablord
sudo -- /opt/lablord/.venv/bin/python -I /opt/lablord/bin/lablord service stop --scope system
```

`service install` writes `lablord.service`, starts or restarts it, and waits for LabLord to verify that it can create files in the database directory and bind its web listener. It enables the service only after startup succeeds. On failure it tries to remove a new unit or restore the existing unit and its prior enablement and running state. If rollback is incomplete, check the reported error before retrying. Reinstall an older LabLord-generated unit to adopt the readiness check. The unit records absolute paths. For a custom path or port, use `lablord --data-dir /path/to/data service install --port 9000`; `start` and `stop` use the installed settings. By default the unit goes under `~/.config/systemd/user/` (or `$XDG_CONFIG_HOME/systemd/user/`); system scope uses `/etc/systemd/system/`. A user service runs only while you are logged in; run `loginctl enable-linger $USER` once so it starts at boot and keeps running after logout.

Run `lablord service status --scope user --json` (or `--scope system`) to inspect the installed target, URL and runtime user when detectable. If the target is unknown, check your deployment rather than assuming it uses `data/`. The service does not change ordinary CLI defaults: pass `--data-dir` to CLI commands only if the installed service was configured with a different store. For the private system-wide store above, use `sudo -u lablord /opt/lablord/.venv/bin/python -I /opt/lablord/bin/lablord --data-dir /srv/lablord stats --json` from an authorized account. Do not loosen database permissions to give an agent access.

The launcher re-executes itself with the checkout's `.venv/bin/python`; the generated systemd unit runs that interpreter directly. Dependencies are pinned in `requirements.txt` and installed only into `.venv` by `sh bin/setup-venv`; Python 3.11+ and SQLite 3.35+ (`UPDATE … RETURNING`) are required. Ordinary CLI commands import no third-party modules; the web UI and photo features use Bottle, Jinja2, MarkupSafe and Pillow from the virtualenv.

When dependencies change, stop LabLord and rerun `sh bin/setup-venv`; a running process keeps already-imported modules. To recreate the environment, remove `.venv` and run the setup script again.

## Development

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD/src" .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python tests/workflow_smoke.py
```

Tests use fresh temp databases, never the shop directory. The workflow smoke test starts a scratch web server and verifies writes made through the CLI. `tests/browser_check.py` is optional and needs `sh bin/setup-venv --dev` plus a Chromium/Chrome executable (`CHROME=...` or on `PATH`); run it with `.venv/bin/python tests/browser_check.py`. Run `PYTHONPATH=src .venv/bin/python tests/browser_restore.py` for an isolated same-origin restart and restore test. Run `PYTHONPATH=src .venv/bin/python tests/browser_manage_devices.py` for isolated touch, bulk, merge, restore and no-JavaScript catalogue checks. See `AGENTS.md` for constraints and `skills/lablord/SKILL.md` for the agent operating guide.

## RepairFlow conversion (offline)

Use consistent SQLite snapshots, not a running database copied without its WAL. Supply one legacy `tickets` database, one single-shop `repairs` database, or both. Run from the checkout:

```bash
PYTHONPATH=src .venv/bin/python -m lablord.repairflow old.db newer.db
# Repeat with --output /private/new-directory to keep the converted store.
```

The default preview is disposable. The output directory must not exist. Keep it outside source control and sync folders. This does not merge into a running shop or provision an operator. Review the result with `bin/lablord --data-dir /private/new-directory stats` before any cutover.

IDs are local to each source; old IDs remain in notes and reports. Same-name customers stay separate. Deleted customers are skipped; dangling links abort conversion. Legacy work/contact history stays in the private import history; legacy quotes or transactions require manual reconciliation. For the newer format, diagnosis and labour are separate charges; parts use selling price. Closed free/waived work is settled at zero, with original figures in the report. Shipped and delivered count as picked up. Only completed repairs marked repaired get the repaired flag. Partial payments and photos require separate handling. Parts and payments are private history details, not inventory or a ledger. No accounts, tokens or audit tables are imported.

When upgrading a v5 conversion, the original combined RepairFlow text stays in a private, collapsed history. The upgrader splits labelled diagnosis and final text where possible, and splits the diagnosis charge out of labour only if the saved amounts match. The total is unchanged. Review inferred final reports before printing: explicitly approve the final report in the editor and save, or set `tickets edit ID --report TEXT` to supply the reviewed customer copy. Ambiguous history stays private. Do not reconvert or append the same tickets.

## License

MIT — see LICENSE.
