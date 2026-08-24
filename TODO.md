# TODO — Google Tasks Assistant

Status snapshot and follow-ups for the assistant in `src/assistant.py` (run via `run.sh`).
Plan reference: `specs/google-tasks-personal-assistant.html`.

## Current state

- **Multi-Route Intent Dispatcher**: Single source of truth in `classify_route()` matching in prioritized order:
  - 📋 **Todoist Escape Hatch**: Explicit `Todoist:` / `Todoist -` prefix forces the task to Todoist with prefix stripped.
  - ℹ️ **Help Cheatsheet**: Whole-title match on "help" / "what can I ask you" appends the static `HELP_TEXT` guide to the task's notes.
  - 🤖 **Agent / Autonomous Automation**: Triggers on `agent:`, `do:`, `claude:`, `gemini:`, `agy:`, or bare keywords (`Agent`, `Do`); executes headless `claude -p` with full tool permissions (`--dangerously-skip-permissions`) to generate and run AppleScripts, shell commands, or UI actions; appends result summary to notes.
  - 💻 **Terminal / Shell Execution**: Triggers on `terminal:`, `shell:`, `sh:`, `bash:`, `cmd:`, `run:`, or bare keywords (`Terminal`, `sh`); runs shell commands via subprocess; captures stdout, stderr, and exit codes into task notes.
  - 🛒 **Walmart Cart Automation**: Anchored shopping phrases (`Walmart:`, `Buy ... at walmart`, `add ... to cart`); extracts items and quantities (up to 5); drives Chrome via `walmart_cart.applescript` + `walmart_pick_and_click.js`; records `NOMATCH` out-of-stock reasons in notes.
  - 🧠 **Obsidian Vault Q&A**: Triggers on leading `obsidian:` / `ask obsidian:` or explicit `obsidian vault` / `obsidian notes` references; answers questions against the local vault via headless `claude -p`; appends answers to notes.
  - 📋 **Todoist (Default Fallback)**: All other tasks sync to Todoist with title, due date, and notes, intelligently merging into existing tasks without creating duplicates.
- **Preflight & Fail-Fast Auth**:
  - `_check_gws_auth()` preflights `gws auth status` token validity before touching Google Tasks.
  - List-fetch auth errors fail fast via `sys.exit`.
  - Per-task patch auth errors annotate the task title with ` - gws auth needed` (`_mark_gws_auth_needed`) and raise `GwsAuthError` to cleanly abort unattended launchd runs.
  - `_clean_task_title()` strips trailing marker suffixes across subsequent polls.
- **Robust Persistence & Concurrency**:
  - `state.json` tracks `{taskId: dateAdded}` atomically via temporary file replacement (`_write_state()`).
  - Automatic 30-day pruning and legacy list format migration in `load_seen()`.
  - Non-blocking single-instance execution lock via `fcntl.flock` on `assistant.lock` in `single_instance_lock()`.
- **API Guardrails & Boundaries**:
  - Full Google Tasks pagination (`maxResults=100` with `nextPageToken` loop, capped by `MAX_PAGES=100`).
  - Google Tasks notes length cap probed against live API: 8192 UTF-16 code units (`build_updated_notes()` counts and truncates in UTF-16 units without corrupting surrogate pairs).
  - All subprocess calls bounded by explicit timeouts (`CLI_TIMEOUT_SECONDS`, `WALMART_TIMEOUT_SECONDS`, `OBSIDIAN_TIMEOUT_SECONDS`, `TERMINAL_TIMEOUT_SECONDS`, `AGENT_TIMEOUT_SECONDS`).
- **Execution & Deployment**:
  - Pure Python stdlib with zero third-party dependencies (`pyproject.toml` `dependencies = []`).
  - Execution wrapped via `run.sh` with `uv run`.
  - Automated scheduling via macOS `launchd` plist generator (`scheduling/generate_plist.py`) running every 20 minutes during business hours (Mon–Fri 9am–5pm).
  - Daily timestamped logging under `logs/YYYY-MM-DD.log`.
- **Test Suite**: 143 mock-based unit tests, all passing (`uv run python -m unittest tests/test_assistant.py`).

---

## Next session — start here

### 1. Blocking Decision: Processed Task Completion vs. Pruning
- **The Issue**: `mark_task_title_done()` appends `" DONE"` to the title but leaves `status` as incomplete (`showCompleted: false`). When `load_seen()` prunes seen IDs after 30 days, any task remaining on Google Tasks will be re-processed on day 31 (re-driving carts, re-billing Agent/Obsidian prompts, duplicating Todoist tasks).
- **Option A (Prune-side fix — Recommended)**: Keep seen IDs in `state.json` indefinitely or stop pruning incomplete tasks. Keeps the visible `" DONE"` title on the phone list.
- **Option B (Completion-side fix)**: Include `"status": "completed"` in the Google Tasks patch call. Removes processed tasks from the phone's active list.

### 2. High-Value Action Items (Suggested Batch Order)
1. **Todoist prefetch failure handling** (P1, `fetch_todoist_tasks` / `send_to_todoist`): Distinguish "cache unavailable" from "empty task list" so CLI/network failures don't silently create duplicate tasks.
2. **LLM Answer Sidecar** (P1, `ask_obsidian` / `run_agent_task` / `sync`): Persist generated answers to a local cache keyed by task ID before patching Google Tasks; on patch failure retries, replay the cached answer instead of re-billing Claude Code.
3. **Walmart bare title guard** (P2, `sync` walmart branch): If the title leftover is in `WALMART_BARE_LEFTOVERS` and notes are empty, leave the task unseen for a later poll instead of carting "Walmart".
4. **Missing `tid` guard & per-task state write isolation** (P2/P3): Skip tasks with falsy `id`, move `seen.add(tid)` / `save_seen(seen)` inside the guarded per-task block, and remove redundant post-loop `save_seen()`.
5. **Todoist cache collision fix & conditional `--due`** (P2/P3): Store list of tasks per lowercased title in cache; only add `--due` when the due date has actually changed.
6. **Remaining test gaps backfill**: Non-auth `gws` list error exit handling, `fetch_todoist_tasks` degrade path on subprocess failure, `_gws_tasks_list` timeout propagation.

---

## Open work

### P1 — Correctness, Cost & Data Loss

- [ ] **[BLOCKED ON A DECISION] Processed tasks are never marked completed in API, causing 30-day prune to re-run them.**
  `mark_task_title_done()` patches only `title` (appends `" DONE"`). The task stays in `showCompleted: false` forever. After 30 days `load_seen()` drops its ID, re-triggering the task on day 31.
  *Fix*: Either include `"status": "completed"` in the patch call, or retain processed task IDs indefinitely on disk.
- [ ] **Todoist pre-fetch failure silently degrades into duplicate creation.**
  `fetch_todoist_tasks()` catches broad `Exception` and returns `{}`. Every Todoist-routed task in that run takes the "create new task" branch in `send_to_todoist()`, creating duplicates even if matching tasks already exist.
  *Fix*: Distinguish empty cache from fetch failure (e.g. return `None` on error); skip Todoist-routed tasks during that run if the cache failed to load.
- [ ] **Obsidian and Agent LLM answers are re-billed if notes patch fails.**
  If `ask_obsidian()` or `run_agent_task()` succeeds but `mark_task_title_done()` fails, the task remains unseen and the next 20-minute poll re-runs `claude -p`, incurring additional budget/costs.
  *Fix*: Save generated answers to a local sidecar file/cache keyed by task ID before patching notes; subsequent retries replay the cached answer.

### P2 — Robustness, Safety & Privacy

- [ ] **Bare Walmart title with no notes carts trigger noise.**
  Title `"Walmart."` with empty notes extracts `"Walmart"`, passing it to `add_to_cart(["Walmart"])`.
  *Fix*: When the title leftover is in `WALMART_BARE_LEFTOVERS` (or `split_items()` is empty) and there are no notes, leave the task unseen for a later poll (mirroring Obsidian's behavior).
- [ ] **Todoist cache collapses tasks with identical titles.**
  `fetch_todoist_tasks()` keys by lowercased title; multiple active tasks with the same title overwrite each other in the cache dict.
  *Fix*: Group tasks as `dict[str, list[dict]]` and only perform auto-updates when the match is unambiguous.
- [ ] **Task with missing/null `id` reaches patch and state.**
  `sync()` checks `if not title:` but not `task.get("id")`, allowing `None` to reach `mark_task_title_done()` and state persistence as `"null"`.
  *Fix*: Add `if not tid: continue` with a warning log.
- [ ] **Unverified: Dash-prefixed questions in `claude -p`.**
  Questions or prompts starting with `-` (e.g. `-list items`) might be interpreted as CLI options by `claude -p`.
  *Fix*: Verify behavior with `claude -p`; format argument safely as `--` separator or `-p=<question>` if needed.
- [ ] **Dependency & environment health check (`--check-deps`).**
  Missing CLI tools (`gws`, `td`, `claude`, `osascript`) or missing paths (`WALMART_SCRIPT`, `OBSIDIAN_VAULT_DIR`) only surface during runtime errors.
  *Fix*: Add a `--check-deps` CLI option to validate PATH binaries, directory permissions, and auth tokens with a single diagnostic report.
- [ ] **Cleartext PII in logs without retention.**
  Task titles, shopping lists, vault notes, and agent outputs are written to `logs/YYYY-MM-DD.log` at INFO level with no automated log rotation or retention policy.
  *Fix*: Add a log retention cleanup sweep (e.g. keep last 30 days) and sanitize/truncate sensitive payloads at INFO level.

### P3 — Maintainability & Code Cleanliness

- [ ] **Redundant post-loop `save_seen()` in `sync()`.**
  `save_seen(seen)` is already called inside the loop after every processed task; the post-loop call at line 1444 is redundant.
- [ ] **`sync()` state update sits outside the per-task `try` block.**
  `seen.add(tid)` and `save_seen(seen)` sit after the per-task `except` block. A disk write exception escapes to the outer handler and aborts the entire run.
  *Fix*: Move the state write inside the guarded per-task block so state write failures are isolated like other route failures.
- [ ] **`send_to_todoist()` unconditionally re-sends `--due` on task update.**
  `if due:` appends `--due` without comparing against `existing_task["due"]["date"]`, causing unnecessary CLI updates and false "Changes: due date" log messages.
- [ ] **Monolithic `sync()` loop body.**
  The `sync()` loop body spans six distinct routes.
  *Fix*: Refactor into focused private route handlers (`_handle_todoist`, `_handle_agent`, `_handle_terminal`, `_handle_walmart`, `_handle_obsidian`, `_handle_help`) returning standardized result tuples `(notes_for_done, cosmetic_notes, handled_ok)`.

### Testing Gaps to Backfill

- [ ] Non-auth `gws` error handling in `fetch_tasks()` (asserting log output and `sys.exit` messaging).
- [ ] `fetch_todoist_tasks()` degrade path (verifying broad exception returns `{}` without crashing).
- [ ] `_gws_tasks_list()` `TimeoutExpired` exception propagation.

### Future Enhancements

- [ ] **macOS User Notifications**: Trigger native notifications via `osascript` for completed syncs, Walmart cart additions, agent completions, and auth requirements.
- [ ] **Terminal Command Safety Gate**: Allowlist or confirmation warnings for potentially destructive shell commands (`rm`, `dd`, `mkfs`).
- [ ] **Agent Usage Metrics**: Log aggregated execution duration and estimated USD cost across runs.

---

## Completed

- [x] **Autonomous Agent Execution Route**: Implemented `run_agent_task()`, `AGENT_TRIGGER`, `extract_agent_prompt()`, `--dangerously-skip-permissions` execution, prompt merging from title and notes, load-bearing notes update with `AGENT_ANSWER_HEADER`, and complete test suite.
- [x] **Terminal / Shell Command Execution Route**: Implemented `run_terminal_command()`, `TERMINAL_TRIGGER`, `extract_terminal_command()`, dot-run/colon trigger phrasings, unrecognized command feedback in notes, stdout/stderr/exit code capture, and unit tests.
- [x] **Preflight GWS Auth Token Check**: Implemented `_check_gws_auth()` to check `gws auth status` up front and fail fast with clean user guidance before attempting any API operations.
- [x] **Single-Instance Lock Unit Tests**: Comprehensive test suite implemented in `TestSingleInstanceLock` covering lock acquisition, PID tracking, contention refusal, exception handling, and lock file preservation.
- [x] **Sync Return Code Verification**: Unit tests verifying `sync()` returns failed task counts for proper non-zero process exit signaling under launchd.
- [x] **Test Suite Expansion**: Suite expanded from 93 to 143 unit tests covering all routes, triggers, edge cases, auth recovery, and concurrency locks.
- [x] **Google Tasks Pagination**: `fetch_tasks()` sends `maxResults: 100` and loops on `nextPageToken` bounded by `MAX_PAGES`.
- [x] **Walmart Cart Output Verification**: `add_to_cart()` parses `RESULT|STATUS|detail` lines per item, treating malformed stdout as a failure attempt rather than false success.
- [x] **Atomic State Persistence**: `_write_state()` uses same-directory temporary files and `os.replace()` for atomic updates on save and prune paths.
- [x] **Conjunction Splitting & Compound Product Protection**: `split_items()` and `_split_on_conjunctions()` preserve compound items (e.g. "mac and cheese", "peanut butter & jelly") across commas and conjunctions.
- [x] **Walmart Quantity Parsing & Unit Disambiguation**: `parse_item_quantity()` parses leading counts up to `WALMART_MAX_QUANTITY` (5) while preventing weight/volume units ("5 lb bag") from being treated as counts.
- [x] **Walmart Out-of-Stock / No-Match Handling**: `NOMATCH` results from `walmart_pick_and_click.js` are recorded as non-retrying cosmetic notes in Google Tasks.
- [x] **Single-Instance Concurrency Lock**: `single_instance_lock()` prevents overlapping runs using `fcntl.flock` on `assistant.lock`.
- [x] **Trigger Anchoring & Disambiguation**: Anchored regexes for Walmart, Obsidian, Terminal, and Agent routes; `Todoist:` escape prefix implemented.
- [x] **Per-Task Failure Isolation**: Per-task `try/except` wraps execution loop; one failed task does not halt the batch.
- [x] **Load-Bearing Notes Patch Error Handling**: `mark_task_title_done()` returns `bool`; Help, Obsidian, Terminal, and Agent routes leave task unseen if notes write fails.
- [x] **Subprocess Timeouts**: Explicit timeouts configured on all external CLI subprocess calls.
- [x] **Fail-Fast Auth Recovery**: Interactive prompts removed; per-task auth failures annotate task titles with ` - gws auth needed`.
- [x] **State Pruning & Migration**: 30-day retention pruning and migration from legacy list to dict format in `load_seen()`.
- [x] **Automated Scheduling**: macOS `launchd` plist generator (`scheduling/generate_plist.py`) and cron template.

---

## Known limitations (accepted, KISS)

- **Residual trigger false positives**: Titles starting with trigger words without an explicit route keyword (e.g., "Walmart earnings report") route to the trigger unless prefixed with `Todoist:`.
- **No automated GWS re-auth**: Scheduled background runs cannot present interactive OAuth consent prompts; manual `gws auth login --services tasks` is required upon token expiration.
- **Unattended `claude -p` execution under launchd**: Depends on existing Claude subscription / OAuth login in the user environment; headless background environment must have access to keychain/auth credentials.
- **LLM retry cost**: A failing notes write on an Obsidian or Agent task re-runs `claude -p` on subsequent polls until resolved (addressable via the P1 answer sidecar cache).
- **Unsandboxed Terminal execution**: Terminal execution runs with the permissions of the user running the assistant; destructive commands will execute if passed in task titles/notes.

---

## Explicitly NOT doing

- Splitting `src/assistant.py` into multiple files/modules (`state.py`, `parsers.py`, `services/*`). The single-module design is a deliberate KISS architectural invariant.
- Adding third-party package dependencies. Pure Python standard library with zero third-party dependencies is maintained.
