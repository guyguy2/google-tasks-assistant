# TODO — Google Tasks → Todoist Assistant

Status snapshot and follow-ups for the assistant in `src/assistant.py` (run via `run.sh`).
Plan reference: `specs/google-tasks-personal-assistant.html`.

## Current state

- Core script implemented and run end-to-end (`state.json` tracks 4 synced task IDs).
- `run.sh` wraps execution with `uv run`; forwards an optional tasklist ID argument.
- `assistant.py` accepts an optional tasklist override (`sync(tasklist)` / `argv[1]`), defaulting to the hardcoded "My Tasks" list.
- Pure stdlib, zero third-party deps (`pyproject.toml` `dependencies = []`).
- Git initialized (`main`); `.env`, `state.json`, `.venv` are gitignored.

## Actionable

- [ ] **Decide on scheduling.** Manual-only today (run `./run.sh` by hand). Scaffolds are committed in `scheduling/` — pick one and install when ready:
  - `scheduling/com.guy.gtasks-todoist.plist.example` — launchd, recommended on macOS (catches up after sleep/wake).
  - `scheduling/cron.example` — simpler, but skips intervals missed during sleep.
- [ ] **Pre-fetch Todoist tasks.** Cache the list of active tasks *once* before entering the sync loop to avoid calling `td task list --json` on every item ($O(N)$ CLI calls).
- [x] **Timestamped logging.** Implement daily logging under the project root's `logs/` directory (e.g. `logs/YYYY-MM-DD.log`) using Python's standard `logging` module.
- [x] **TTY checks for Auth Prompts.** Check `sys.stdout.isatty()` before running interactive commands (like GWS auth login retries) to prevent silent hangs in background execution.
- [x] **Unit Tests.** Implement a comprehensive unit test suite in `tests/test_assistant.py` with mock-based validation of GWS tasks, Todoist syncing, and Walmart routing.

## Known limitations (accepted, KISS)

- **No error handling.** A `gws`/`td` failure surfaces a raw `CalledProcessError`. Re-running is always safe: state is saved after every successful push, so a crash never re-adds or loses an already-pushed task. Revisit (add logging) once running unattended on a schedule.
- **`state.json` grows unbounded.** Harmless for a long time; trim old IDs if it ever matters.

---

Future enhancements
- [ ] **OS-level notifications**: Trigger native macOS notifications for successful syncs, Walmart cart additions, and auth failures.
- [ ] **`state.json` pruning**: Automatically prune old seen Google Task IDs (e.g., older than 30 days) to keep the file compact.
