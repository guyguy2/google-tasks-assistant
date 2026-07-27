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

Collated from a second 3-agent review (Claude, Grok, AGY) of `src/assistant.py` + `tests/test_assistant.py`,
then re-verified against the source before being written down. Items reference symbol names only —
line numbers drifted with every change and were dropped.

### P1 — correctness / money / data loss

- [ ] **Processed tasks are never actually completed, so the 30-day prune re-runs them.**
  `mark_task_title_done()` patches only `title` (appends `" DONE"`); it never sets `status: "completed"`.
  The task therefore stays in the `showCompleted: false` result set forever, while `load_seen()` drops its
  ID after 30 days — so on day 31 the same task is processed a second time: the cart is re-driven, an
  Obsidian question is re-billed (~$0.82), and Todoist gets a fresh task titled "Call Bob DONE".
  Fix: either include `"status": "completed"` in the `gws tasks tasks patch` body (unverified that the
  API/CLI accepts `status` alongside title/notes in one patch), or stop pruning IDs for tasks that can
  still come back incomplete. **This is a product decision, not a mechanical fix:** completing the task
  removes it from the phone's list entirely, which contradicts CLAUDE.md's deliberate "source task visibly
  shows it was processed" `" DONE"` rename. Pick the prune-side fix to keep the visible-DONE behavior.
- [ ] **`gws tasks tasks list` is never paginated.**
  `_gws_tasks_list()` sends only `{"tasklist", "showCompleted": false}` — no `maxResults`, no
  `nextPageToken` loop, and `gws` does **not** auto-paginate unless asked (confirmed via
  `gws tasks tasks list --help`: pagination is the opt-in `--page-all` flag). The Tasks API pages at 20 by
  default (100 max), so once the incomplete list is longer than a page, the overflow is silently invisible
  to every poll. Compounds with the item above: because nothing is ever marked completed, the list only grows.
  Fix: pass a high `maxResults` in `--params` and loop on `nextPageToken`, or use `--page-all` — note that
  flag emits **NDJSON, one JSON object per page**, so `fetch_tasks()`'s single `json.loads(result.stdout)`
  has to become a per-line parse that concatenates each page's `items`.
- [ ] **`add_to_cart()` reads unparseable AppleScript output as success.**
  The guard is `if match and match.group(1) != match.group(2)` — when `WALMART_RESULT_PATTERN` does not
  match at all (output format drift, empty stdout on a zero exit), control falls straight through to the
  "Successfully added" log and `return`. Nothing was verified, the task is marked DONE and seen, and no
  retry happens.
  Fix: treat a non-match as a failed attempt (`continue`), same as the partial-failure branch, so it
  retries and ultimately raises.
- [ ] **`state.json` is written non-atomically.**
  `save_seen()` calls `STATE_FILE.write_text()` directly; a crash or launchd kill mid-write leaves
  truncated JSON. `load_seen()` catches the parse failure and returns an **empty** set, so the next run
  re-pushes every task in the list — duplicate Todoist entries, a re-driven cart, re-billed Obsidian calls.
  Fix: write to a temp file in the same directory and `os.replace()` it over `state.json`.
- [ ] **Todoist pre-fetch failure silently degrades into duplicate creation.**
  `fetch_todoist_tasks()` catches broad `Exception` and returns `{}`. Every Todoist-routed task in that
  run then takes the "no existing task" branch in `send_to_todoist()` and creates a new task even when one
  with the same title already exists. The only signal is a log line nobody reads.
  Fix: distinguish "no matching task" from "cache unavailable" — on a pre-fetch failure, skip Todoist-routed
  tasks for this run (leave them unseen) rather than pushing against an empty cache.
- [ ] **Obsidian answers are re-billed when only the notes write fails.**
  Documented under Known limitations, but the fix is concrete: `ask_obsidian()` succeeding followed by a
  permanently failing `mark_task_title_done()` re-pays ~$0.82 every 20 minutes.
  Fix: persist the answer to a local sidecar keyed by task ID before/at patch time, and have later polls
  replay only the notes write when a sidecar answer exists, never re-invoking `claude -p`.

### P2 — robustness / privacy

- [ ] **A bare Walmart title with no notes carts trigger noise.**
  The Obsidian route waits for a real question, but the Walmart route does not: title `"Walmart."` with
  empty notes still reaches `add_to_cart()` with whatever `extract_walmart_item()` left over.
  Fix: when the leftover is in `WALMART_BARE_LEFTOVERS` (or `split_items()` comes back empty) and there
  are no notes, leave the task unseen for a later poll, mirroring the Obsidian empty-question path.
- [ ] **Todoist cache collapses same-titled tasks.** `fetch_todoist_tasks()` keys by lowercased content, so
  N active tasks with the same title become one entry (last write wins) and an update can hit the wrong
  task. Fix: keep a list per title and only auto-update when the match is unique.
- [ ] **A task with a missing `id` is processed anyway.** `sync()` guards the empty title but not a falsy
  `tid`, so `None` reaches the patch call and `seen`, landing in `state.json` as a `"null"` key.
  Fix: `continue` (with a log line) when `task.get("id")` is falsy, mirroring the title guard.
- [ ] **Unverified: how `claude -p` parses a dash-leading question.** The question is the *value* of `-p`,
  so a question starting with `-` may be taken as a flag. Not reproduced — check first. If it is a real
  problem the fix is `-p=<question>` as one token; a `--` terminator would not help, since `--` would just
  become the value of `-p`.
- [ ] **No startup validation of the hardcoded paths.** `WALMART_SCRIPT`, `OBSIDIAN_VAULT_DIR`, `TASKLIST`
  are absolute constants; a missing script or vault only surfaces as an opaque subprocess error deep in a
  route, under launchd where nobody sees it. Fix: a `--check-deps` mode that verifies `gws`/`td`/`claude`/
  `osascript` are on PATH and that the script and vault paths exist, printing one diagnostic report — also
  the fastest way to check the unverified launchd OAuth path flagged in CLAUDE.md.
- [ ] **PII logged in the clear, forever.** Task titles, shopping lists, vault questions, and vault answers
  go to `logs/YYYY-MM-DD.log` at INFO with no rotation or retention.
  Fix: redact or truncate sensitive payloads at INFO (keep full detail at DEBUG) and add a retention sweep
  for old daily logs.

### P3 — maintainability

- [ ] **Redundant post-loop `save_seen()` in `sync()`** — already called inside the loop after every
  successful push, so it can only ever re-write identical state.
- [ ] **`sync()` writes `seen`/`save_seen()` outside the per-task `try`.** Confirmed: the routing and
  mark-done run inside the guarded block, but `seen.add(tid)` / `save_seen(seen)` sit after its `except`.
  A `save_seen()` re-raise therefore escapes to the outer handler and aborts the whole run with the push
  already done and the ID unpersisted, so the next poll duplicates it and the rest of the batch is dropped.
  Fix: bring the state write inside the guarded block, so a state-write failure is isolated like any other
  per-task failure.
- [ ] **`send_to_todoist()` always re-sends the due date on an update.** `if due:` appends `--due` without
  comparing to `existing_task["due"]["date"]`, producing needless `td task update` calls and a misleading
  "Changes: due date (...)" log line when nothing changed.
- [ ] **The seen-state list-to-dict migration is written twice**, independently, in `load_seen()` and
  `save_seen()`. Fix: one `_normalize_seen(raw) -> dict` helper used by both.
- [ ] **The `sync()` loop body is one ~90-line block covering four routes.** The mixed extraction, side
  effects, logging, and printing is what let the mark-done-`False` handling drift between routes.
  Fix: one small `_handle_<route>(task)` helper per route returning `(notes_or_None, handled_ok)`, called
  from the same loop — same module, no new files (the module split stays rejected).
- [ ] **CLAUDE.md's dedup-state bullet is stale.** It documents `{"seen": [taskId, ...]}`; the code has
  used `{taskId: dateAdded}` with a 30-day prune since the pruning change. Fix while fixing the prune bug
  above, so the prune's interaction with never-completed tasks is documented in the same pass.

### Testing gaps to backfill

- [ ] `fetch_tasks()` reauth-success-retry path — TTY true, first list raises `authError`, `gws auth login`
  succeeds, retry returns tasks; assert two list calls and one login call. Only the non-TTY failure is covered.
- [ ] Non-auth `gws` error handling in `fetch_tasks()`/`sync()` (asserts the log + `sys.exit` message).
- [ ] `add_to_cart()` with stdout that does not match `WALMART_RESULT_PATTERN` — pins the P1 bug above so
  it cannot regress; every current test's mock stdout matches the pattern.
- [ ] `fetch_todoist_tasks()` degrade path — `subprocess.run` raises, assert `{}` is returned, not a crash.
- [ ] `_gws_tasks_list()` `TimeoutExpired` propagation — CLAUDE.md says it aborts the run; nothing pins it.
- [ ] `single_instance_lock()` — acquire success (pid written), contention yields a clean exit 0, and the
  lock file is never unlinked. The whole reason the lock exists is unattended overlap.
- [ ] `sync()` return value — a failed route returns non-zero and a batch where the remaining tasks succeed
  still returns 0. That count is the only failure signal launchd gets.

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
- **Obsidian retry cost.** Unlike Walmart's free local AppleScript retries, each `claude -p` attempt costs real money (~$0.82 observed, capped at `OBSIDIAN_MAX_BUDGET_USD` per call). A permanently-broken Obsidian task retries every ~20 minutes until fixed or noticed. This loop now has **two** entry points: `ask_obsidian()` failing (free-ish, fails before billing much), and — since the answer-loss fix — `ask_obsidian()` *succeeding* and the notes write then failing permanently, which bills the full ~$0.82 on every iteration. The most plausible permanent trigger (`build_updated_notes()` overrunning the notes cap) is now closed — the limit was probed against the live API and is 8192 UTF-16 code units, which the code counts correctly. Non-zero exit status (see per-task failure isolation) remains the signal that some other permanent failure is looping. **No longer fully accepted:** the answer-sidecar item under Open work / P1 would make the notes-write retry free by replaying a stored answer instead of re-invoking `claude -p`.

## Explicitly NOT doing

- AGY proposed splitting into `state.py` / `parsers.py` / `services/*`. Rejected: conflicts with the deliberate single-module KISS design in CLAUDE.md.
