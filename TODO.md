# TODO — Google Tasks → Todoist Assistant

Status snapshot and follow-ups for the assistant in `src/assistant.py` (run via `run.sh`).
Plan reference: `specs/google-tasks-personal-assistant.html`.

## Current state

- Core script implemented and has run end-to-end (`state.json` tracks 2 synced task IDs).
- `run.sh` wraps execution with `uv run`; forwards an optional tasklist ID argument.
- `assistant.py` accepts an optional tasklist override (`sync(tasklist)` / `argv[1]`), defaulting to the hardcoded "My Tasks" list.
- All three plan phases (scaffold / core script / e2e validation) are effectively complete.

## Actionable

- [ ] **Remove dead `openai` dependency.** Plan specifies pure stdlib; `pyproject.toml` still lists `openai>=2.44.0` (leftover from the dropped Claude-classification design), and uv installed it into `.venv`. Script imports only `json`, `subprocess`, `sys`, `pathlib`.
  - Fix: set `dependencies = []` in `pyproject.toml`, then `uv sync` (or `uv lock`) to drop it from the env/lock.
- [ ] **Decide on scheduling.** No cron/launchd configured — manual-only today. Plan documents both options.
  - cron entry should call `run.sh` (not raw `python3`) so uv resolves the env:
    `*/15 * * * * /path/to/google-tasks-assistant/run.sh >> /tmp/assistant.log 2>&1`
  - launchd is the macOS-recommended path (survives sleep/wake).
- [ ] **Initialize git.** Project is not a git repo; no version control or commit history. `.gitignore` already excludes `state.json`.

## Observations / recommendations

- **Obsidian routing was cut.** Original `prompt.md` asked for "Todoist *or* Obsidian based on the task." The 2026-06-29 amendment simplified to Todoist-only and removed classification. Confirm this matches intent; if Obsidian routing is still wanted, it is unbuilt.
- **No error handling.** A `gws` or `td` failure surfaces a raw `CalledProcessError` traceback. Acceptable per the plan's KISS stance. Note: state is saved after every successful push, so a mid-run crash never re-adds or loses already-pushed tasks — safe to just re-run.
- **`run.sh` only consumes the first argument.** Extra args beyond a single tasklist ID are silently ignored. Fine for current scope; revisit if more flags are added.
- **`requires-python = ">=3.13"`** while local Python is 3.14 — compatible, no action needed.
- **Plan checkboxes never flipped.** All status markers in the HTML plan remain `[]` despite the work being done — cosmetic only.
- **`state.json` grows unbounded.** Harmless for a long time (fast JSON parse); the plan already notes you can periodically trim old IDs if desired.
- **Tasklist is configurable.** To target a different list, pass its ID: `./run.sh <TASKLIST_ID>`. Discover IDs via `gws tasks tasklists list --format json`.
