# LabLord agent guide

## Start here

Read README.md. The core package is the single authority for state rules; CLI, web, and agent skills are thin adapters over it. Make small, tested changes.

## Layout

- `src/lablord/` — core package. `core.py` owns CRUD and state rules; every interface calls it, none reimplements the rules.
- `src/lablord/web/` — Bottle app, Jinja2 templates, vendored static (htmx, monosharp.css). Handlers are testable functions; routes are thin wrappers.
- `.venv/` — gitignored virtualenv for the web deps (`requirements.txt`); only `serve` needs it.
- `bin/lablord` — entry script; resolves symlinks so the installed CLI finds the app-relative data dir.
- `config.py` — user config (shop name, data path).
- `data/` (live) and `demo/` (sandbox) are gitignored; never commit a database.
- `skills/lablord/` — agent skills that operate via the CLI only.

## Constraints

- Python, stdlib-first; milestone 1 has zero third-party deps. Web adds only pinned Jinja2 + Bottle and a vendored htmx file.
- SQLite one file per data dir; prices as integer cents (never float); `tickets.customer_id` nullable.
- State rules (server-enforced): toggles settable only while closed; picked-up yes→no auto-reopens and resets repaired; prices locked only while closed AND paid; any price edit clears paid; total derived, never writable.
- Parameterized queries for search; validation at every trust boundary; tests for non-trivial logic (stdlib unittest).
- Web: server-rendered HTML (Bottle + Jinja2 + htmx + Monosharp), loopback-only, Host + Origin/CSRF guards, Jinja2 autoescape, no-JS fallback, no telemetry. Fresh DB connection per request.
- Keep public files self-contained; do not reference private notes or local checkouts.
- Do not add a dependency, push, tag, publish, or create a remote without explicit owner authorization.

## Change workflow

1. Make the smallest coherent change with a test.
2. Run `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v` (web tests need the venv).
3. Use `--data-dir demo` for manual checks; never seed the live `data/`.
4. Commit traceably when committing is part of the requested workflow.
