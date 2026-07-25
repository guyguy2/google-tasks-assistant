# TODO — Google Tasks Assistant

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
- Help routing implemented: a task titled exactly "help" / "what can I ask you" gets the static `HELP_TEXT` route guide appended to its notes.
- Routing consolidated in `classify_route()` — one source of truth for the `sync()` loop and the Todoist-prefetch filter. Triggers are anchored (not bare substrings), with a `Todoist:` escape prefix for titles they can't disambiguate.
- Per-task failure isolation: one bad task is logged, counted, and left unseen; the batch continues. `sync()` returns the failed count and `__main__` exits non-zero, which is the only failure signal launchd gets.
- All `gws`/`td` subprocess calls bounded by `CLI_TIMEOUT_SECONDS`.
- Overlapping runs prevented by an `fcntl.flock` single-instance lock (`assistant.lock`); a losing run logs a WARNING and exits 0.
- Google Tasks' notes cap probed against the live API: 8192 UTF-16 code units (not characters, not bytes). `build_updated_notes()` counts and truncates in those units.
- 79 unit tests, all passing (`uv run python -m unittest tests/test_assistant.py`).

## Open work

Collated from a 3-agent review (Claude, Grok, AGY) of `src/assistant.py` + `tests/test_assistant.py`.
Items reference symbol names only — line numbers drifted with every change and were dropped.

### P3 — quality / maintainability

- [ ] **Misc.**
  - Hardcoded absolute paths, no validation: `WALMART_SCRIPT`, `OBSIDIAN_VAULT_DIR`, `TASKLIST`. Minor per CLAUDE.md's personal-script framing.
  - PII (shopping items, vault questions) logged plaintext at INFO into unrotated per-day logs (`logs/`); no retention policy. (Claude)
  - Redundant post-loop `save_seen()` in `sync()` — already called inside the loop after every successful push. (AGY)
  - No `--check-deps` diagnostic for silent launchd/OAuth failures flagged in CLAUDE.md. (AGY)

### Testing gaps to backfill

- [ ] `fetch_tasks()` reauth-success-retry path (the `gws auth login --services tasks` branch) — only the non-TTY failure is covered.
- [ ] Non-auth `gws` error handling in `sync()`.

### Future enhancements

- [ ] **OS-level notifications**: Trigger native macOS notifications for successful syncs, Walmart cart additions, and auth failures.

## Completed

- [x] **`split_items` over-splits on "and".** The conjunction split now runs inside every comma/semicolon part, which fixes the more common bug found on the way: "milk, bread and eggs" used to yield 2 items ("milk", "bread and eggs") while the Oxford-comma form worked. Compound names are masked to sentinels before the split and restored after, so they survive anywhere in the string instead of only as the entire string ("mac and cheese and ham" -> 2 items). The list shrank from 13 literals to 8 `(left, right)` halves, with each entry now covering both the "and" and "&" spelling. Trailing `!`/`?` are stripped from items. Residual (unlisted compounds like "fish and chips" still split) documented in CLAUDE.md's Gotchas.
- [x] **DRY: dead + duplicated Todoist code.** `find_todoist_task()` deleted; a `None` `todoist_cache` in `send_to_todoist()` now means "no existing task known" rather than triggering a per-task `td task list` lookup, which is what the pre-fetch cache exists to avoid. `_get_error_reason` / `_parse_error_message` kept as names (6 call sites) but now share one `_error_payload()` JSON extractor.
- [x] **No lock file / concurrent runs.** `__main__` wraps `sync()` in `single_instance_lock()` — `fcntl.flock(LOCK_EX|LOCK_NB)` on a gitignored `assistant.lock`. Losing the race logs a WARNING with the holder's pid and exits 0 (an overlap is expected; non-zero stays reserved for per-task failures). No stale-lock policy is needed or wanted: the kernel releases a `flock` when the fd closes, including on SIGKILL and power loss, so a timestamp check would only add the `WALMART_WALL_CLOCK_BUFFER_SECONDS` sleep-clock bug back in. The lock file is never unlinked. Verified live (normal run + a held-lock run that skipped cleanly).
- [x] **Trigger false positives.** Walmart and Obsidian triggers are anchored to intent-shaped phrasings instead of bare substrings, so "Read Walmart earnings report" / "Call Walmart" / "buy obsidian polish stone" now go to Todoist. `extract_obsidian_question()` strips a leading trigger only, so "what's in my obsidian vault about taxes" reaches `claude -p` intact. Routing moved into one `classify_route()` helper shared by the loop and the prefetch filter. Added a `Todoist:` escape prefix (stripped from the created task) for titles the anchors can't disambiguate. Dropped form: bare "pretzels Walmart" (trailing "walmart" now needs on/at/from).
- [x] **Batch no longer halts on one bad task.** The routing + mark-done section of the `sync()` loop is wrapped per task: a failure is logged with traceback, counted, and the task left unseen; the run continues. Summary line is now `Synced N new task(s), M failed.` so a partial sync is not silent.
- [x] **Answer loss when notes write fails.** `mark_task_title_done()` now returns `bool` instead of swallowing silently. Help/Obsidian treat `False` as a failure (task left unseen, retried next poll); Walmart/Todoist still ignore it, since there the patch is cosmetic and un-seeing would duplicate the push. Accepted cost: an Obsidian retry re-pays ~$0.82 and yields a different answer — better than losing it.
- [x] **Duplicate-title cache crash.** New Todoist tasks are cached with `"id": None`; the "existing" branch returns early on a null id instead of running `td task update new_task_placeholder`. Regression test added. (Narrower than first reported: `len(cmd) > 4` already gated the call, so only duplicates carrying a due date or new notes actually crashed.)
- [x] **Subprocess timeouts.** All `gws`/`td` calls pass `timeout=CLI_TIMEOUT_SECONDS` (60). `TimeoutExpired` handling decided per site: caught in `mark_task_title_done()`, propagated in `send_to_todoist()` (task retried), fatal in `_gws_tasks_list()` (launchd retries). `find_todoist_task()` deliberately untouched — dead code, slated for removal in P3.
- [x] **Decide on scheduling.** Configured and loaded a launchd agent plist at `~/Library/LaunchAgents/com.guy.gtasks-todoist.plist` (using `scheduling/generate_plist.py`) to run the sync script every 20 minutes during business days and hours.
- [x] **Pre-fetch Todoist tasks.** Cache the list of active tasks *once* before entering the sync loop to avoid calling `td task list --json` on every item ($O(N)$ CLI calls).
- [x] **Timestamped logging.** Implement daily logging under the project root's `logs/` directory (e.g. `logs/YYYY-MM-DD.log`) using Python's standard `logging` module.
- [x] **TTY checks for Auth Prompts.** Check `sys.stdout.isatty()` before running interactive commands (like GWS auth login retries) to prevent silent hangs in background execution.
- [x] **Unit Tests.** Implement a comprehensive unit test suite in `tests/test_assistant.py` with mock-based validation of GWS tasks, Todoist syncing, and Walmart routing.
- [x] **`state.json` pruning**: Seen Google Task IDs older than 30 days are pruned on load; the legacy list format is migrated to `{taskId: dateAdded}` (see `load_seen()`).

## Known limitations (accepted, KISS)

- **Residual trigger false positives.** A title that *starts* with a trigger word still routes on it: "Walmart earnings report" goes to the cart, "Obsidian polish stone" bills a `claude -p` call. Distinguishing those from "Walmart: milk" needs semantics, not regex. Workaround is the escape prefix: "Todoist: Walmart earnings report".
- **Keyring/Interactive Auth in non-TTY**: Since background daemon/scheduler execution runs in non-interactive environments, automated OAuth re-authentication is prevented via TTY checks and exits cleanly to avoid hanging. Manual execution is required to refresh auth if tokens expire.
- **Obsidian `claude -p` auth under launchd is unverified.** Validated interactively (manual terminal run); unattended scheduled runs use the same subscription/OAuth login but that path hasn't been confirmed to work with no GUI session present. If Obsidian tasks never complete via the scheduled job, check this first.
- **Obsidian retry cost.** Unlike Walmart's free local AppleScript retries, each `claude -p` attempt costs real money (~$0.82 observed, capped at `OBSIDIAN_MAX_BUDGET_USD` per call). A permanently-broken Obsidian task retries every ~20 minutes until fixed or noticed. This loop now has **two** entry points: `ask_obsidian()` failing (free-ish, fails before billing much), and — since the answer-loss fix — `ask_obsidian()` *succeeding* and the notes write then failing permanently, which bills the full ~$0.82 on every iteration. The most plausible permanent trigger (`build_updated_notes()` overrunning the notes cap) is now closed — the limit was probed against the live API and is 8192 UTF-16 code units, which the code counts correctly. Non-zero exit status (see per-task failure isolation) remains the signal that some other permanent failure is looping.

## Explicitly NOT doing

- AGY proposed splitting into `state.py` / `parsers.py` / `services/*`. Rejected: conflicts with the deliberate single-module KISS design in CLAUDE.md.
