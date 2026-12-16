# LabLord agent guide

## Start here

Read README.md. The core package is the single authority for state rules; CLI, web, and agent skills are thin adapters over it. Make small, tested changes.

## Layout

- `src/lablord/` — core package. `core.py` owns repair CRUD, state rules, and ticket-parts rules; `inventory.py` owns parts/categories/locations CRUD, validation, search, and stock rules. Every interface calls them; none reimplements the rules.
- `photos.py` validates private ticket originals and generates previews. `backup.py` snapshots SQLite and originals together; SQL/JSON alone are incomplete. Use demo:demo only through `demo`, never `serve`.
- `src/lablord/fixtures/demo.json` — bundled synthetic six-month demo fixture; imported only by fresh demo initialization.
- `src/lablord/service.py` — user/system systemd unit rendering and service commands.
- `src/lablord/web/` — Bottle app, Jinja2 templates, local assets (htmx, Inter, favicon, style.css, shared app.js and ticket-only ticket-update.js). `app.py` wires the site and request guard; `auth.py` protects browser sessions. Shared HTTP helpers live in `common.py`; `customers.py`, `tickets.py` and `inventory.py` handle their own pages and actions. Handlers are testable functions; routes are thin wrappers.
- `bin/setup-venv` — creates or updates the ignored project `.venv` from pinned `requirements.txt`; `--dev` adds Playwright for optional browser checks. No system-wide Python libraries.
- `bin/lablord` — entry script; resolves symlinks, re-executes under the project `.venv/bin/python`, and finds the app-relative data dir.
- `config.py` — user config (shop name, data path).
- `data/` (live), `demo/` (sandbox) and `.venv/` are gitignored; never commit a database or the virtualenv. `init` creates fresh storage, `init --demo` imports the JSON fixture, and `serve` refuses an uninitialized database.
- `skills/lablord/` — agent skill that operates via the CLI only.
- `tests/browser_check.py` — optional Playwright acceptance script, not part of unittest discovery.

## Constraints

- Python, stdlib-first; ordinary CLI operations import no third-party modules. Project dependencies are pinned in `requirements.txt` and installed only into `.venv` by `bin/setup-venv`; photo processing uses Pillow and the web uses Bottle, Jinja2 and MarkupSafe. Use the project `.venv` for all app Python commands; do not install app dependencies system-wide or into another venv.
- SQLite one file per data dir (`lablord.db`, schema v8, twelve tables); prices as integer cents (never float); `tickets.customer_id` nullable; older repair DBs migrate in `connect()`.
- Repair state rules (server-enforced): toggles settable only while closed; picked-up yes→no auto-reopens and resets repaired; prices locked only while closed AND paid; any price edit clears paid; total derived, never writable.
- Ticket-parts rules (server-enforced): add consumes stock atomically, remove restores; lines lock under the same closed+paid rule; deleting an open ticket restores its parts, a closed ticket keeps them consumed; a part used in any ticket cannot be deleted. `parts_cents` stays manual.
- Inventory rules: quantity whole 0…1,000,000,000 (SQLite CHECK/triggers + core validation); `adjust_quantity`/`_move_stock` atomic conditional UPDATE; category/location deletes SET NULL; names unique case-insensitively; search `ifold`, ANDed terms, 500-char cap.
- `devices.py` owns device paths. Link models only inside the ticket transaction. Never infer a physical unit from the model. The demo and seed paths add sample models; real stores learn from tickets.
- `history.py` installs connection-local change triggers after migration. Keep tracked field projections and record links in sync with any new business fields. Exercise logs, rollback, private print rules and old backups when changing writes.
- Transactions: `db.transaction()` starts an immediate write transaction and joins an existing one; core writes use `db.atomic`; `_move_stock` is the single shared stock-movement helper and joins its caller's transaction.
- Parameterized queries for search; validation at every trust boundary; tests for non-trivial logic (stdlib unittest).
- Web: server-rendered HTML (Bottle + Jinja2 + htmx + Monosharp), loopback-only, Host + Origin/CSRF guards, framing headers via `after_request` (error pages too), full-page 400/404/405, latin-1→UTF-8 `.decode()` recode of all form/query values (invalid UTF-8 → 400), Jinja2 autoescape, no-JS fallback, no telemetry. Fresh DB connection per request. White-only (`color-scheme: light`).
- Keep styles in `src/lablord/web/static/style.css`. Preserve the pinned Monosharp layers and MIT notice. Update the served checksum in `PROVENANCE.md` after CSS edits, and the upstream commit and checksum when re-vendoring.
- Keep public files self-contained; do not reference private notes or local checkouts.
- Do not add a dependency, push, tag, publish, or create a remote without explicit owner authorization.

## Change workflow

1. Make the smallest coherent change with a test.
2. Run the `.venv` test command in README.md (it sets `PYTHONPATH` to `src` for discovery). For installation or shared CLI/web changes, also run `.venv/bin/python tests/workflow_smoke.py`.
3. Use an explicit scratch `--data-dir` for experiments; never seed or initialize the shop store as part of a repair task.
4. For UI changes, run the optional `tests/browser_check.py` against a fresh scratch store populated with `seed` (not `init --demo`); check the 320px/200%-zoom/no-JS paths. Install its Playwright tooling with `sh bin/setup-venv --dev`.
5. Commit traceably when committing is part of the requested workflow.
