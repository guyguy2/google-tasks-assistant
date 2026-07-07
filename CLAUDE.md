# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A minimal personal assistant that polls **Google Tasks** (added from an Android phone) and pushes each new task to **Todoist**. Pure Python stdlib glue over two external CLIs. No web server, no API keys used by the script itself.

## Commands

```sh
./run.sh                 # sync the default "My Tasks" list
./run.sh <TASKLIST_ID>   # sync a specific Google Tasks list
```

`run.sh` `cd`s to the project root and execs `uv run python src/assistant.py "$@"`, so it works from cron/launchd or any cwd. Run `src/assistant.py` directly only if the `uv`-managed `.venv` is already active.

Discover tasklist IDs: `gws tasks tasklists list --format json`

Run tests:
```sh
uv run python -m unittest tests/test_assistant.py
```

## Architecture

Single module: `src/assistant.py`. Flow is `sync()`:

1. `fetch_tasks()` shells out to `gws tasks tasks list` (Google Workspace CLI), filtering `showCompleted: false`.
2. For each task not already in the seen-set:
   - If the title matches `WALMART_TRIGGER` (contains "walmart" or "add to cart", case-insensitive), `extract_walmart_item()` strips the trigger phrase from the title. If the task has notes and the title's leftover is pure trigger noise (e.g. "Walmart.", "Walmart Cart" — see `WALMART_BARE_LEFTOVERS`), the notes are used instead of/alongside the title text. `split_items()` splits the combined text on newlines, commas, semicolons, or "and"/"&" to get the item list, then `add_to_cart()` shells out to `osascript walmart_cart.applescript <item>...` (drives the user's real, logged-in Chrome — see `.claude/skills/walmart-cart/SKILL.md`) instead of pushing to Todoist.
   - Otherwise, `send_to_todoist()` shells out to `td task add <title> --due <date>` (Todoist CLI).
   - Either way, `mark_task_title_done()` appends `" DONE"` to the Google Task's title via `gws tasks tasks patch`, so the source task visibly shows it was processed. Best-effort: failures are logged and swallowed, since the task is already pushed/carted and marked seen by this point.
3. The task ID is recorded so it is never pushed twice.

Key behaviors to preserve:

- **Dedup state** lives in `state.json` at the project root (`{"seen": [taskId, ...]}`). It is the only persistence and is **gitignored**. `save_seen()` is called after *every* successful push, so a crash mid-run never re-adds or loses an already-pushed task — re-running is always safe.
- **Walmart routing:** tasks are exclusive-or between Todoist and the cart — a Walmart-flavored task never also gets a Todoist entry. `add_to_cart()` requires the user's actual Chrome running and logged into walmart.com; it is not headless-safe the way `gws`/`td` calls are.
- **Walmart item extraction:** items can live in the title, the notes, or both — see `extract_walmart_item()`, `WALMART_BARE_LEFTOVERS`, and `split_items()` in `src/assistant.py`.
- **Auth recovery:** if `gws` returns `authError`/`insufficientPermissions`, `fetch_tasks()` runs `gws auth login --services tasks` once and retries. Other errors propagate as raw `CalledProcessError` (intentional, KISS).
- **Due date:** Google `due` is truncated to `YYYY-MM-DD`; tasks with no due date default to today.
- **Tasklist** defaults to the hardcoded `TASKLIST` ("My Tasks" list ID) and is overridable via `argv[1]` / `sync(tasklist)`.

## External dependencies (must be on PATH)

- `gws` — Google Workspace CLI, authenticated for the `tasks` scope.
- `td` — Todoist CLI, configured with the user's account.
- `uv` — runs the script and manages the `.venv`.
- `osascript` (macOS) — drives Chrome for Walmart-flavored tasks; requires Chrome running and logged into walmart.com. See `WALMART_SCRIPT` in `src/assistant.py`.

## Gotchas

- Pure stdlib by design — `pyproject.toml` has `dependencies = []`. Keep it that way unless a feature genuinely needs a package.
- `prompt.md` mentions routing tasks to Todoist **or** Obsidian; the Obsidian path was cut and the project is intentionally Todoist-only.
- Scheduling is installed and loaded — runs automatically every 20 minutes on business days and hours. Ready-to-edit templates live in `scheduling/`. See `TODO.md`.

## References

- `specs/google-tasks-personal-assistant.html` — the design/plan of record.
- `TODO.md` — current status snapshot and open follow-ups.
