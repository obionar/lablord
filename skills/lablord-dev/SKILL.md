---
name: lablord-dev
description: Use when fixing or testing LabLord code or deployment.
version: 1.0.0
author: LabLord maintainers
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [lablord, debian, repair, testing]
    related_skills: [lablord, test-driven-development]
---

# LabLord development

## When to Use

Use `lablord` for normal shop operations. Load this skill when a repair request actually needs a code fix, or for app setup and troubleshooting. Read the repo's `AGENTS.md` and load `references/setup.md` if present for the active checkout and store. Do not mix source changes with experimental writes to the shop.

## Build and verification

- Use the project's `.venv` for all LabLord Python commands; the Hermes interpreter is not necessarily the app interpreter. From the checkout, run `sh bin/setup-venv` to create or update `.venv` from the pinned `requirements.txt`; add `--dev` to install Playwright for optional browser checks. Python 3.11+ and SQLite 3.35+ are required. On Debian, `python3` and `python3-venv` are OS prerequisites; on Arch, the `python` package supplies them. Do not install app dependencies system-wide or into another venv, and do not modify Hermes's environment.
- Inspect `git status --short` and preserve existing changes. Reproduce the reported issue against a disposable store, write a failing regression test, and make the smallest fix. Keep business rules in `core.py` or `inventory.py` so CLI and web agree. Preserve immediate write transactions around compare-and-write operations, and preserve drafts on rejected web edits.
- From the repo root, run `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD/src" .venv/bin/python -m unittest discover -s tests -q`. Run `.venv/bin/python tests/workflow_smoke.py` for shared CLI/web behavior or deployment changes. It creates its own scratch store and shuts down its server. The optional `tests/browser_check.py` requires `sh bin/setup-venv --dev`, Chromium/Chrome (`CHROME=...` or on `PATH`), and a fresh `seed` fixture; run it with `.venv/bin/python tests/browser_check.py`.
- Use only scratch databases for schema experiments. If local setup says there is no compatibility requirement, do not add a migration or schema-version bump merely to support an unused development store. Never replace the configured store without explicit approval for that exact path. Once shop records exist, check compatibility and agree on a data change before touching them.
- Run `git diff --check` and inspect the scoped changes. Do not commit unrelated edits. After changing code, verify that the host-managed server has loaded it before claiming the deployed UI changed. For stale tabs, ask the operator to save or copy unsaved work before reloading. Do not loosen loopback or file-permission safeguards to make a task work.
- If a task is blocked on the host supervisor, mounts, privileges, or networking, report the exact blocked step. Do not attempt to manage the host through the unprivileged container.
