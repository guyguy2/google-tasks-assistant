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

There are no tests, linters, or build step.

## Architecture

Single module: `src/assistant.py`. Flow is `sync()`:

1. `fetch_tasks()` shells out to `gws tasks tasks list` (Google Workspace CLI), filtering `showCompleted: false`.
2. For each task not already in the seen-set, `send_to_todoist()` shells out to `td task add <title> --due <date>` (Todoist CLI).
3. The task ID is recorded so it is never pushed twice.

Key behaviors to preserve:

- **Dedup state** lives in `state.json` at the project root (`{"seen": [taskId, ...]}`). It is the only persistence and is **gitignored**. `save_seen()` is called after *every* successful push, so a crash mid-run never re-adds or loses an already-pushed task — re-running is always safe.
- **Auth recovery:** if `gws` returns `authError`/`insufficientPermissions`, `fetch_tasks()` runs `gws auth login --services tasks` once and retries. Other errors propagate as raw `CalledProcessError` (intentional, KISS).
- **Due date:** Google `due` is truncated to `YYYY-MM-DD`; tasks with no due date default to today.
- **Tasklist** defaults to the hardcoded `TASKLIST` ("My Tasks" list ID) and is overridable via `argv[1]` / `sync(tasklist)`.

## External dependencies (must be on PATH)

- `gws` — Google Workspace CLI, authenticated for the `tasks` scope.
- `td` — Todoist CLI, configured with the user's account.
- `uv` — runs the script and manages the `.venv`.

## Gotchas

- Pure stdlib by design — `pyproject.toml` has `dependencies = []`. Keep it that way unless a feature genuinely needs a package.
- `prompt.md` mentions routing tasks to Todoist **or** Obsidian; the Obsidian path was cut and the project is intentionally Todoist-only.
- Scheduling is not installed — runs are manual today. Ready-to-edit templates live in `scheduling/` (launchd `.plist.example`, `cron.example`); neither is loaded. See `TODO.md`.

## References

- `specs/google-tasks-personal-assistant.html` — the design/plan of record.
- `TODO.md` — current status snapshot and open follow-ups.
