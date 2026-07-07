# TODO — Google Tasks → Todoist Assistant

Status snapshot and follow-ups for the assistant in `src/assistant.py` (run via `run.sh`).
Plan reference: `specs/google-tasks-personal-assistant.html`.

## Current state

- Core script implemented and run end-to-end (`state.json` tracks synced task IDs).
- `run.sh` wraps execution with `uv run`; forwards an optional tasklist ID argument.
- `assistant.py` accepts an optional tasklist override (`sync(tasklist)` / `argv[1]`), defaulting to the hardcoded "My Tasks" list.
- Pure stdlib, zero third-party deps (`pyproject.toml` `dependencies = []`).
- Git initialized (`main`); `.env`, `state.json`, `.venv`, and `logs/` are gitignored.
- Daily timestamped logging implemented under the project root (`logs/YYYY-MM-DD.log`).
- Launchd plist configuration generated and loaded to run every 20 minutes on business days and hours.
- Comprehensive mock-based unit tests implemented in `tests/test_assistant.py`.
- Obsidian vault Q&A routing implemented: "obsidian"-titled tasks are answered via headless `claude -p` against the vault and the answer is appended to the task's notes.

## Actionable

- [x] **Decide on scheduling.** Configured and loaded a launchd agent plist at `~/Library/LaunchAgents/com.guy.gtasks-todoist.plist` (using `scheduling/generate_plist.py`) to run the sync script every 20 minutes during business days and hours.
- [x] **Pre-fetch Todoist tasks.** Cache the list of active tasks *once* before entering the sync loop to avoid calling `td task list --json` on every item ($O(N)$ CLI calls).
- [x] **Timestamped logging.** Implement daily logging under the project root's `logs/` directory (e.g. `logs/YYYY-MM-DD.log`) using Python's standard `logging` module.
- [x] **TTY checks for Auth Prompts.** Check `sys.stdout.isatty()` before running interactive commands (like GWS auth login retries) to prevent silent hangs in background execution.
- [x] **Unit Tests.** Implement a comprehensive unit test suite in `tests/test_assistant.py` with mock-based validation of GWS tasks, Todoist syncing, and Walmart routing.

## Known limitations (accepted, KISS)

- **Keyring/Interactive Auth in non-TTY**: Since background daemon/scheduler execution runs in non-interactive environments, automated OAuth re-authentication is prevented via TTY checks and exits cleanly to avoid hanging. Manual execution is required to refresh auth if tokens expire.
- **`state.json` grows unbounded.** Harmless for a long time; trim old IDs if it ever matters.
- **Obsidian `claude -p` auth under launchd is unverified.** Validated interactively (manual terminal run); unattended scheduled runs use the same subscription/OAuth login but that path hasn't been confirmed to work with no GUI session present. If Obsidian tasks never complete via the scheduled job, check this first.
- **Obsidian retry cost.** Unlike Walmart's free local AppleScript retries, each `claude -p` attempt costs real money (~$0.82 observed, capped at `OBSIDIAN_MAX_BUDGET_USD` per call). A permanently-broken Obsidian task retries every ~20 minutes until fixed or noticed.

---

Future enhancements
- [ ] **OS-level notifications**: Trigger native macOS notifications for successful syncs, Walmart cart additions, and auth failures.
- [x] **`state.json` pruning**: Automatically prune old seen Google Task IDs (e.g., older than 30 days) to keep the file compact.
