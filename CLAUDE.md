# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A minimal personal assistant that polls **Google Tasks** (added from an Android phone) and routes each new task to **Todoist**, a **Walmart cart**, or an **Obsidian vault Q&A** (via headless `claude -p`), based on keywords in the title. Pure Python stdlib glue over external CLIs. No web server, no API keys used by the script itself — the Obsidian routing shells out to the `claude` CLI's own subscription/OAuth auth rather than using an API key.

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
   - Else if the title matches `OBSIDIAN_TRIGGER` (contains "obsidian", case-insensitive), `extract_obsidian_question()` strips the trigger word/phrase from the title to get the question; if that leftover is pure trigger noise (e.g. "Vault" — see `OBSIDIAN_BARE_LEFTOVERS`), the notes are used as the question instead (or appended after the title's question if both are present). If there's no question anywhere yet, the task is left unprocessed (not marked seen) for a later poll — not treated as a failure. Otherwise `ask_obsidian()` shells out to `claude -p <question>` (headless, read-only: `--tools "Read,Glob,Grep"`, `--permission-mode dontAsk`) against `OBSIDIAN_VAULT_DIR`, with `ANTHROPIC_API_KEY` stripped from the subprocess env so it authenticates via the user's Claude subscription/OAuth login, not an API key. `build_updated_notes()` appends the answer to the task's existing notes (never replaces them).
   - Otherwise, `send_to_todoist()` shells out to `td task add <title> --due <date>` (Todoist CLI).
   - In all three cases, `mark_task_title_done()` appends `" DONE"` to the Google Task's title via `gws tasks tasks patch`, so the source task visibly shows it was processed — for the Obsidian case, the same patch call also writes the updated `notes`. Best-effort: failures are logged and swallowed, since the task is already pushed/carted/asked and marked seen by this point.
3. The task ID is recorded so it is never pushed twice.

Key behaviors to preserve:

- **Dedup state** lives in `state.json` at the project root (`{"seen": [taskId, ...]}`). It is the only persistence and is **gitignored**. `save_seen()` is called after *every* successful push, so a crash mid-run never re-adds or loses an already-pushed task — re-running is always safe.
- **Routing is mutually exclusive**: a task goes to exactly one of Walmart cart / Obsidian vault / Todoist, checked in that order (a title matching both Walmart and Obsidian triggers routes to Walmart — undocumented edge case, first-match-wins, not worth disambiguating). The pre-loop Todoist-prefetch filter (`unseen_todoist_tasks` in `sync()`) must exclude both `WALMART_TRIGGER` and `OBSIDIAN_TRIGGER` titles, or it wastefully prefetches Todoist for tasks that will never use it.
- **Walmart routing:** `add_to_cart()` requires the user's actual Chrome running and logged into walmart.com; it is not headless-safe the way `gws`/`td` calls are.
- **Walmart item extraction:** items can live in the title, the notes, or both — see `extract_walmart_item()`, `WALMART_BARE_LEFTOVERS`, and `split_items()` in `src/assistant.py`.
- **Obsidian routing:** single attempt, no internal retry loop (unlike Walmart's 3 free AppleScript retries) — each `claude -p` attempt has a real dollar cost (~$0.82 observed for a moderate query), so a raise from `ask_obsidian()` is left to the next 20-minute poll to retry rather than retried inline. `OBSIDIAN_MAX_BUDGET_USD` is a hard per-call ceiling passed via `--max-budget-usd`. The answer is truncated (not the user's original notes) to stay within Google Tasks' 8192-char notes limit — see `build_updated_notes()`.
- **Auth recovery:** if `gws` returns `authError`/`insufficientPermissions`, `fetch_tasks()` runs `gws auth login --services tasks` once and retries. Other errors propagate as raw `CalledProcessError` (intentional, KISS).
- **Due date:** Google `due` is truncated to `YYYY-MM-DD`; tasks with no due date default to today.
- **Tasklist** defaults to the hardcoded `TASKLIST` ("My Tasks" list ID) and is overridable via `argv[1]` / `sync(tasklist)`.

## External dependencies (must be on PATH)

- `gws` — Google Workspace CLI, authenticated for the `tasks` scope.
- `td` — Todoist CLI, configured with the user's account.
- `uv` — runs the script and manages the `.venv`.
- `osascript` (macOS) — drives Chrome for Walmart-flavored tasks; requires Chrome running and logged into walmart.com. See `WALMART_SCRIPT` in `src/assistant.py`.
- `claude` — Claude Code CLI, authenticated via subscription/OAuth (not an API key); used headless (`-p`) for Obsidian vault Q&A routing. See `OBSIDIAN_VAULT_DIR` in `src/assistant.py`.

## Gotchas

- Pure stdlib by design — `pyproject.toml` has `dependencies = []`. Keep it that way unless a feature genuinely needs a package.
- `prompt.md` originally asked for routing tasks to Todoist **or** Obsidian. An early version implemented this via the Anthropic Python SDK + `ANTHROPIC_API_KEY` + `python-dotenv`, then cut it for a pure-stdlib, zero-deps design. Obsidian routing is now (re)implemented differently — shelling out to the `claude` CLI in headless mode, exactly like `gws`/`td`/`osascript` are already shelled out to — which preserves the no-API-key, zero-third-party-deps invariant.
- **Unverified risk:** whether `claude -p`'s OAuth/keychain auth succeeds when `run.sh` runs unattended under launchd (no GUI session) has not been confirmed — only validated in an interactive terminal's auth context. If Obsidian tasks silently never complete when run via the scheduled job but work fine when run manually, this is the first thing to check.
- Scheduling is installed and loaded — runs automatically every 20 minutes on business days and hours. Ready-to-edit templates live in `scheduling/`. See `TODO.md`.

## References

- `specs/google-tasks-personal-assistant.html` — the design/plan of record.
- `TODO.md` — current status snapshot and open follow-ups.
