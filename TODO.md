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

## Known limitations (accepted, KISS)

- **No error handling.** A `gws`/`td` failure surfaces a raw `CalledProcessError`. Re-running is always safe: state is saved after every successful push, so a crash never re-adds or loses an already-pushed task. Revisit (add logging) once running unattended on a schedule.
- **`state.json` grows unbounded.** Harmless for a long time; trim old IDs if it ever matters.

---

Future enhancements
More actions on to-do list, like edit an existing task.
