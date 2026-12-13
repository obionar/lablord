# LabLord agent guide

## Start here

Read README.md. The core package is the single authority for state rules; CLI, web, and agent skills are thin adapters over it. Make small, tested changes.

## Layout

- `src/lablord/` — core package. `core.py` owns repair CRUD, state rules, and ticket-parts rules; `inventory.py` owns parts/categories/locations CRUD, validation, search, and stock rules. Every interface calls them; none reimplements the rules.
- `src/lablord/fixtures/demo.json` — bundled synthetic six-month demo fixture; imported only by fresh demo initialization.
- `src/lablord/service.py` — user/system systemd unit rendering and service commands.
- `src/lablord/web/` — Bottle app, Jinja2 templates, vendored static (htmx, pinned Monosharp, Inter font, favicon, app.css). `app.py` holds repair handlers, the merged shell/security, and all routes; `inventory.py` holds inventory page/action handlers. Handlers are testable functions; routes are thin wrappers.
- `.venv/` — gitignored virtualenv for the web deps (`requirements.txt`); only `serve` needs it.
- `bin/lablord` — entry script; resolves symlinks so the installed CLI finds the app-relative data dir.
- `config.py` — user config (shop name, data path).
- `data/` (live) and `demo/` (sandbox) are gitignored; never commit a database. `init` creates fresh storage, `init --demo` imports the JSON fixture, and `serve` refuses an uninitialized database.
- `skills/lablord/` — agent skill that operates via the CLI only.
- `tests/browser_check.py` — optional Playwright acceptance script, not part of unittest discovery.

## Constraints

- Python, stdlib-first; the CLI has zero third-party deps. Web adds only pinned Jinja2 + Bottle and vendored static files.
- SQLite one file per data dir (`lablord.db`, schema v4, six tables); prices as integer cents (never float); `tickets.customer_id` nullable; older repair DBs migrate in `connect()`.
- Repair state rules (server-enforced): toggles settable only while closed; picked-up yes→no auto-reopens and resets repaired; prices locked only while closed AND paid; any price edit clears paid; total derived, never writable.
- Ticket-parts rules (server-enforced): add consumes stock atomically, remove restores; lines lock under the same closed+paid rule; deleting an open ticket restores its parts, a closed ticket keeps them consumed; a part used in any ticket cannot be deleted. `parts_cents` stays manual.
- Inventory rules: quantity whole 0…1,000,000,000 (CHECK + core validation); `adjust_quantity`/`_move_stock` atomic conditional UPDATE; category/location deletes SET NULL; names unique case-insensitively; search `ifold`, ANDed terms, 500-char cap.
- Transactions: `db.transaction()` starts an immediate write transaction and joins an existing one; core writes use `db.atomic`; `_move_stock` is the single shared stock-movement helper and joins its caller's transaction.
- Parameterized queries for search; validation at every trust boundary; tests for non-trivial logic (stdlib unittest).
- Web: server-rendered HTML (Bottle + Jinja2 + htmx + Monosharp), loopback-only, Host + Origin/CSRF guards, framing headers via `after_request` (error pages too), full-page 400/404/405, latin-1→UTF-8 `.decode()` recode of all form/query values (invalid UTF-8 → 400), Jinja2 autoescape, no-JS fallback, no telemetry. Fresh DB connection per request. White-only (`color-scheme: light`).
- `src/lablord/web/static/monosharp.css` is a pinned copy of Monosharp; keep the commit and checksum in `PROVENANCE.md` current when re-vendoring.
- Keep public files self-contained; do not reference private notes or local checkouts.
- Do not add a dependency, push, tag, publish, or create a remote without explicit owner authorization.

## Change workflow

1. Make the smallest coherent change with a test.
2. Run `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v` (web tests need the venv).
3. Use `bin/lablord init --demo` (or `--data-dir demo`) for manual checks; never seed or initialize the live `data/` unless asked. `lablord demo` is the one-command demo server.
4. For UI changes, run `tests/browser_check.py` against a freshly seeded demo DB and check the 320px/200%-zoom/no-JS paths.
5. Commit traceably when committing is part of the requested workflow.
