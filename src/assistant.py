"""Google Tasks personal assistant: pushes new Google Tasks to Todoist."""

import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

logger = logging.getLogger("assistant")

STATE_FILE = Path(__file__).parent.parent / "state.json"
TASKLIST = "@default"  # "My Tasks" list ID
WALMART_SCRIPT = "~/dev/automation/claude-chrome-walmart/walmart_cart.applescript"
WALMART_TIMEOUT_SECONDS = 120
# subprocess's `timeout` uses a monotonic clock, which pauses across macOS sleep -
# so a run spanning a system sleep can return a "clean" result after several real
# hours without ever raising TimeoutExpired. Compare wall-clock time (time.time(),
# which keeps advancing through sleep) against this budget to catch and discard
# results from a run that most likely straddled a sleep.
WALMART_WALL_CLOCK_BUFFER_SECONDS = 60
WALMART_MAX_ATTEMPTS = 3
WALMART_RESULT_PATTERN = re.compile(r"(\d+)/(\d+) items added to cart")
WALMART_TRIGGER = re.compile(
    r"walmart|add\s+.*\s+to\s+(?:the\s+)?(?:walmart\s+)?cart|add\s+to\s+(?:the\s+)?(?:walmart\s+)?cart",
    re.IGNORECASE
)
# Leftover text extract_walmart_item() returns when the title is pure trigger
# noise (e.g. "Walmart.", "Walmart Cart") with no actual item in it - in that
# case the real item list lives in the task's notes/details instead.
WALMART_BARE_LEFTOVERS = {"walmart", "cart", "walmart cart"}

OBSIDIAN_VAULT_DIR = "~/Google Drive/My Drive/ObsidianVault"
OBSIDIAN_TIMEOUT_SECONDS = 240  # ~10x the observed ~23s baseline; single attempt, no retry loop
OBSIDIAN_MAX_BUDGET_USD = 2.00  # ~2.4x the observed ~$0.82 baseline; passed to `claude -p --max-budget-usd`
OBSIDIAN_TRIGGER = re.compile(r"\bobsidian\b", re.IGNORECASE)
# Leftover text extract_obsidian_question() can return when the title is pure
# trigger noise ("Obsidian", "Obsidian Vault") with no real question - the question
# then lives in notes instead. Mirrors WALMART_BARE_LEFTOVERS.
OBSIDIAN_BARE_LEFTOVERS = {"", "vault", "notes", "note", "question", "query"}
GOOGLE_TASKS_NOTES_MAX_CHARS = 8192  # documented Google Tasks API limit on Task.notes
OBSIDIAN_ANSWER_HEADER = "\n\n--- Obsidian answer ---\n"
OBSIDIAN_ANSWER_HEADER_BARE = "Obsidian answer:\n"
OBSIDIAN_TRUNCATION_SUFFIX = "\n...[truncated]"


def setup_logging() -> None:
    logs_dir = Path(__file__).parent.parent / "logs"
    logs_dir.mkdir(exist_ok=True)
    today = date.today().isoformat()
    log_file = logs_dir / f"{today}.log"

    logger.setLevel(logging.INFO)

    if not logger.handlers:
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        formatter = logging.Formatter(
            fmt="%(asctime)s - %(levelname)s - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)


def load_seen() -> set:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text())
            raw_seen = data.get("seen", {})
            
            # Backward compatibility: support list format
            if isinstance(raw_seen, list):
                today_str = date.today().isoformat()
                raw_seen = {tid: today_str for tid in raw_seen}
            
            # Prune entries older than 30 days
            today = date.today()
            pruned_seen = {}
            seen_set = set()
            
            for tid, date_str in raw_seen.items():
                try:
                    added_date = date.fromisoformat(date_str)
                    if (today - added_date).days <= 30:
                        pruned_seen[tid] = date_str
                        seen_set.add(tid)
                except (ValueError, TypeError):
                    # If date format is invalid, keep it (defaulting to today's date)
                    pruned_seen[tid] = today.isoformat()
                    seen_set.add(tid)
            
            # If any tasks were pruned, or we migrated from a list format, save it
            if len(pruned_seen) < len(raw_seen) or isinstance(data.get("seen"), list):
                STATE_FILE.write_text(json.dumps({"seen": pruned_seen}, indent=2))
                logger.info(f"Pruned/Migrated seen tasks in {STATE_FILE.name}")
                
            logger.info(f"Loaded {len(seen_set)} seen task ID(s) from {STATE_FILE.name}")
            return seen_set
        except Exception as e:
            logger.error(f"Failed to parse seen tasks from state file: {e}")
            return set()
    logger.info("No existing state file found; starting with empty seen set.")
    return set()


def save_seen(seen: set) -> None:
    try:
        # Load existing dict to preserve original add dates
        existing_seen = {}
        if STATE_FILE.exists():
            try:
                data = json.loads(STATE_FILE.read_text())
                raw = data.get("seen", {})
                if isinstance(raw, dict):
                    existing_seen = raw
                elif isinstance(raw, list):
                    today_str = date.today().isoformat()
                    existing_seen = {tid: today_str for tid in raw}
            except Exception:
                pass

        today_str = date.today().isoformat()
        new_seen = {}
        for tid in seen:
            new_seen[tid] = existing_seen.get(tid, today_str)

        # Sort keys to keep state.json deterministic and readable
        sorted_seen = {k: new_seen[k] for k in sorted(new_seen.keys())}
        STATE_FILE.write_text(json.dumps({"seen": sorted_seen}, indent=2))
        logger.info(f"Saved {len(seen)} seen task ID(s) to {STATE_FILE.name}")
    except Exception as e:
        logger.error(f"Failed to write state file {STATE_FILE.name}: {e}")
        raise


def _gws_tasks_list(params: dict) -> subprocess.CompletedProcess:
    logger.info(f"Running command: gws tasks tasks list with params: {json.dumps(params)}")
    return subprocess.run(
        ["gws", "tasks", "tasks", "list", "--params", json.dumps(params), "--format", "json"],
        capture_output=True,
        text=True,
        check=True,
    )


def _get_error_reason(e: subprocess.CalledProcessError) -> str | None:
    for text in (e.stdout, e.stderr):
        if not text:
            continue
        try:
            start = text.find("{")
            end = text.rfind("}")
            if start != -1 and end != -1 and start < end:
                output = json.loads(text[start:end+1])
                return output.get("error", {}).get("reason")
        except Exception:
            pass
    return None


def _parse_error_message(e: subprocess.CalledProcessError) -> str:
    for text in (e.stdout, e.stderr):
        if not text:
            continue
        try:
            start = text.find("{")
            end = text.rfind("}")
            if start != -1 and end != -1 and start < end:
                output = json.loads(text[start:end+1])
                msg = output.get("error", {}).get("message")
                if msg:
                    return msg
        except Exception:
            pass
    return (e.stderr or e.stdout or str(e)).strip()


def fetch_tasks(tasklist: str = TASKLIST) -> list[dict]:
    params = {"tasklist": tasklist, "showCompleted": False}
    try:
        result = _gws_tasks_list(params)
    except subprocess.CalledProcessError as e:
        reason = _get_error_reason(e)
        error_msg = _parse_error_message(e)
        logger.warning(f"Failed to fetch tasks. Reason: {reason or 'unknown'}, Message: {error_msg}")

        if reason in ("authError", "insufficientPermissions"):
            if not sys.stdout.isatty():
                logger.error("Authentication required, but running in a non-interactive shell (no TTY). Cannot prompt for login.")
                sys.exit(
                    "GWS auth issue. Run `gws auth login --services tasks` manually, "
                    "since execution is non-interactive."
                )

            print("GWS auth issue. Re-authenticating with tasks scope...")
            logger.info("Attempting interactive GWS authentication...")
            try:
                subprocess.run(
                    ["gws", "auth", "login", "--services", "tasks"],
                    check=True,
                    timeout=120,
                )
                logger.info("Interactive GWS authentication succeeded.")
            except subprocess.TimeoutExpired:
                logger.error("Timed out waiting for GWS OAuth consent (120s).")
                sys.exit(
                    "Timed out waiting for GWS OAuth consent (120s). "
                    "Run `gws auth login --services tasks` manually, then retry."
                )
            except subprocess.CalledProcessError as auth_err:
                auth_msg = _parse_error_message(auth_err)
                logger.error(f"Interactive GWS authentication failed: {auth_msg}")
                sys.exit(f"Error during authentication: {auth_msg}")

            try:
                logger.info("Retrying Google Tasks fetch after successful re-auth...")
                result = _gws_tasks_list(params)
            except subprocess.CalledProcessError as err:
                err_msg = _parse_error_message(err)
                logger.error(f"Failed to fetch tasks after re-auth: {err_msg}")
                sys.exit(f"Error: {err_msg}")
        else:
            logger.error(f"Fatal GWS tasks list error: {error_msg}")
            sys.exit(f"Error: {error_msg}")

    try:
        items = json.loads(result.stdout).get("items", [])
        logger.info(f"Retrieved {len(items)} task(s) from Google Tasks.")
        return items
    except json.JSONDecodeError as je:
        logger.error(f"Failed to parse JSON response from gws tasks: {je}")
        sys.exit(f"Error parsing task list JSON: {je}")


def fetch_todoist_tasks() -> dict[str, dict]:
    logger.info("Pre-fetching all active Todoist tasks...")
    try:
        result = subprocess.run(
            ["td", "task", "list", "--json"],
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(result.stdout)
        if isinstance(data, dict):
            tasks = data.get("results", []) or data.get("items", []) or []
        else:
            tasks = data if isinstance(data, list) else []

        todoist_cache = {}
        for task in tasks:
            content = task.get("content", "") or ""
            key = content.strip().lower()
            if key:
                todoist_cache[key] = task
        logger.info(f"Successfully pre-fetched {len(todoist_cache)} active Todoist task(s).")
        return todoist_cache
    except Exception as e:
        logger.warning(f"Failed to pre-fetch Todoist tasks: {e}")
        print(f"Warning: Failed to pre-fetch Todoist tasks: {e}")
        return {}


def find_todoist_task(title: str) -> dict | None:
    logger.info(f"Searching Todoist for task with title: '{title}'")
    try:
        result = subprocess.run(
            ["td", "task", "list", "--json"],
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(result.stdout)
        if isinstance(data, dict):
            tasks = data.get("results", []) or data.get("items", []) or []
        else:
            tasks = data if isinstance(data, list) else []

        target_title = title.strip().lower()
        for task in tasks:
            content = task.get("content", "") or ""
            if content.strip().lower() == target_title:
                logger.info(f"Found matching task in Todoist. ID: {task.get('id')}")
                return task
        logger.info("No matching task found in Todoist.")
    except Exception as e:
        logger.warning(f"Failed to search Todoist tasks: {e}")
        print(f"Warning: Failed to search Todoist tasks: {e}")
    return None


def send_to_todoist(title: str, due: str | None, notes: str | None = None, todoist_cache: dict | None = None) -> None:
    due_date = due[:10] if due else date.today().isoformat()
    
    if todoist_cache is not None:
        existing_task = todoist_cache.get(title.strip().lower())
    else:
        existing_task = find_todoist_task(title)

    if existing_task:
        task_id = existing_task["id"]
        existing_desc = existing_task.get("description", "") or ""
        new_desc = existing_desc

        if notes:
            notes_clean = notes.strip()
            if notes_clean:
                if existing_desc:
                    if notes_clean not in existing_desc:
                        new_desc = f"{existing_desc}\n\n{notes_clean}"
                else:
                    new_desc = notes_clean

        cmd = ["td", "task", "update", task_id]
        changes = []
        if new_desc != existing_desc:
            cmd.extend(["--description", new_desc])
            changes.append("description")
        if due:
            cmd.extend(["--due", due_date])
            changes.append(f"due date ({due_date})")

        if len(cmd) > 4:
            logger.info(f"Updating Todoist task {task_id} ('{title}'). Changes: {', '.join(changes)}")
            try:
                subprocess.run(cmd, check=True)
                logger.info(f"Successfully updated Todoist task {task_id}.")
                print(f"  [todoist] (updated) {title}")
                
                # Update in-memory cache
                if todoist_cache is not None:
                    key = title.strip().lower()
                    if key in todoist_cache:
                        todoist_cache[key]["description"] = new_desc
                        todoist_cache[key]["due"] = {"date": due_date}
            except subprocess.CalledProcessError as e:
                err_msg = _parse_error_message(e)
                logger.error(f"Failed to update Todoist task {task_id}: {err_msg}")
                raise
        else:
            logger.info(f"No changes needed for existing Todoist task {task_id} ('{title}').")
            print(f"  [todoist] (no changes) {title}")
    else:
        cmd = ["td", "task", "add", title, "--due", due_date]
        if notes:
            notes_clean = notes.strip()
            if notes_clean:
                cmd.extend(["--description", notes_clean])
        logger.info(f"Creating new Todoist task: '{title}' (due: {due_date})")
        try:
            subprocess.run(cmd, check=True)
            logger.info(f"Successfully created Todoist task.")
            print(f"  [todoist] (created) {title}")
            
            # Update in-memory cache
            if todoist_cache is not None:
                key = title.strip().lower()
                todoist_cache[key] = {
                    "id": "new_task_placeholder",
                    "content": title,
                    "description": notes.strip() if notes else "",
                    "due": {"date": due_date}
                }
        except subprocess.CalledProcessError as e:
            err_msg = _parse_error_message(e)
            logger.error(f"Failed to create Todoist task: {err_msg}")
            raise

def extract_walmart_item(title: str) -> str:
    """Extracts the clean item name from a Walmart task title."""
    # 1. Normalize spacing
    item = re.sub(r"\s+", " ", title).strip()

    # 2. Match "add <something> to ... cart" or similar structures
    match = re.search(r"^add\s+(.+?)\s+to\s+(?:the\s+)?(?:walmart\s+)?cart$", item, re.IGNORECASE)
    if match:
        return match.group(1).strip()

    # 3. Match "buy <something> on/at/from walmart"
    match = re.search(r"^buy\s+(.+?)\s+(?:on|at|from)\s+walmart$", item, re.IGNORECASE)
    if match:
        return match.group(1).strip()

    # 4. Match "walmart: <something>" or "walmart - <something>"
    match = re.search(r"^walmart\s*[:\-]\s*(.+)$", item, re.IGNORECASE)
    if match:
        return match.group(1).strip()

    # 4b. Match "walmart cart" header followed by items, e.g.
    # "Walmart Cart. Activia, gogurt, cornflakes" or "Walmart Cart: milk, eggs"
    match = re.search(r"^walmart\s+cart\b[\s:.\-,]*(.+)$", item, re.IGNORECASE)
    if match and match.group(1).strip():
        return match.group(1).strip()

    # 5. Match "<something> on/at/from walmart" or "<something> walmart"
    match = re.search(r"^(.+?)\s+(?:on|at|from)?\s*walmart$", item, re.IGNORECASE)
    if match:
        return match.group(1).strip()

    # 6. Fallback: replace "add to cart" and "walmart" (case-insensitive)
    item = re.sub(r"\badd to cart\b", "", item, flags=re.IGNORECASE)
    item = re.sub(r"\bwalmart\b", "", item, flags=re.IGNORECASE)

    # Clean up prefix "add" or "buy" if left over
    item = re.sub(r"^(?:add|buy)\s+", "", item, flags=re.IGNORECASE)

    # Clean up trailing/leading prepositions and extra spaces/punctuation
    item = item.strip(" :-.,")
    while True:
        prev = item
        item = re.sub(r"^(?:to|the|on|at|from|for|in|cart)\s+", "", item, flags=re.IGNORECASE)
        item = re.sub(r"\s+(?:to|the|on|at|from|for|in|cart)$", "", item, flags=re.IGNORECASE)
        item = item.strip(" :-.,")
        if item == prev:
            break

    # If we somehow stripped everything, fall back to normalized original title
    return item or re.sub(r"\s+", " ", title).strip()

def extract_obsidian_question(title: str) -> str:
    """Extracts the question text from an Obsidian-trigger task title. May return a
    non-empty leftover that is itself noise (e.g. "Vault") - callers must additionally
    check the result against OBSIDIAN_BARE_LEFTOVERS, mirroring extract_walmart_item's
    WALMART_BARE_LEFTOVERS check."""
    item = re.sub(r"\s+", " ", title).strip()

    # "obsidian: <question>" / "obsidian - <question>" / "ask obsidian: <question>"
    match = re.search(r"^(?:ask\s+)?obsidian\s*[:\-]\s*(.+)$", item, re.IGNORECASE)
    if match:
        return match.group(1).strip()

    # No separator - strip the trigger word(s), see what's left.
    stripped = re.sub(r"^ask\s+obsidian\b", "", item, flags=re.IGNORECASE)
    stripped = re.sub(r"\bobsidian\b", "", stripped, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", stripped).strip(" ?.:-,")

def split_items(item_str: str) -> list[str]:
    """Splits a query string containing multiple items by newlines, commas, semicolons, or conjunctions."""
    if "\n" in item_str:
        items = []
        for line in item_str.split("\n"):
            line = line.strip()
            if line:
                items.extend(split_items(line))
        return items

    if ";" in item_str:
        parts = item_str.split(";")
    elif "," in item_str:
        parts = item_str.split(",")
    else:
        lower_str = item_str.lower().strip()
        non_split_phrases = {
            "mac and cheese",
            "cookies and cream",
            "peanut butter and jelly",
            "pb and j",
            "salt and vinegar",
            "sweet and sour",
            "strawberries and cream",
            "peaches and cream",
            "peaches & cream",
            "mac & cheese",
            "cookies & cream",
            "salt & vinegar",
            "sweet & sour"
        }
        if lower_str in non_split_phrases:
            return [item_str.strip()]
            
        match = re.search(r"\s+(?:and|&)\s+", item_str, re.IGNORECASE)
        if match:
            parts = re.split(r"\s+(?:and|&)\s+", item_str, flags=re.IGNORECASE)
        else:
            parts = [item_str]

    items = []
    for part in parts:
        clean_part = part.strip()
        clean_part = re.sub(r"^(?:and|or|&)\s+", "", clean_part, flags=re.IGNORECASE)
        clean_part = clean_part.strip(" :-.,")
        if clean_part:
            items.append(clean_part)
            
    return items


def add_to_cart(items: list[str]) -> None:
    for attempt in range(1, WALMART_MAX_ATTEMPTS + 1):
        logger.info(
            f"Executing AppleScript to add {items} to Walmart cart "
            f"(attempt {attempt}/{WALMART_MAX_ATTEMPTS}): {WALMART_SCRIPT}"
        )
        start = time.time()
        try:
            result = subprocess.run(
                ["osascript", WALMART_SCRIPT] + items,
                capture_output=True,
                text=True,
                timeout=WALMART_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            logger.warning(
                f"Walmart cart AppleScript timed out after {WALMART_TIMEOUT_SECONDS}s "
                f"(attempt {attempt}/{WALMART_MAX_ATTEMPTS})."
            )
            continue

        elapsed = time.time() - start
        if elapsed > WALMART_TIMEOUT_SECONDS + WALMART_WALL_CLOCK_BUFFER_SECONDS:
            logger.warning(
                f"Walmart cart AppleScript took {elapsed:.0f}s of wall-clock time, far "
                f"beyond its {WALMART_TIMEOUT_SECONDS}s budget (likely system sleep mid-run); "
                f"discarding result and retrying (attempt {attempt}/{WALMART_MAX_ATTEMPTS})."
            )
            continue

        if result.stdout:
            print(result.stdout, end="")
        if result.stderr:
            print(result.stderr, end="", file=sys.stderr)

        if result.returncode != 0:
            logger.warning(
                f"Walmart cart AppleScript exited with code {result.returncode} "
                f"(attempt {attempt}/{WALMART_MAX_ATTEMPTS})."
            )
            continue

        match = WALMART_RESULT_PATTERN.search(result.stdout or "")
        if match and match.group(1) != match.group(2):
            logger.warning(
                f"Walmart cart partial failure: {match.group(0)} "
                f"(attempt {attempt}/{WALMART_MAX_ATTEMPTS})."
            )
            continue

        logger.info(f"Successfully added {items} to Walmart cart.")
        return

    raise RuntimeError(f"Failed to add {items} to Walmart cart after {WALMART_MAX_ATTEMPTS} attempts.")


def ask_obsidian(question: str) -> str:
    """Runs `claude -p` headless against the Obsidian vault and returns the answer text.
    Raises RuntimeError on any failure - callers must NOT mark the originating task
    done/seen when this raises (mirrors add_to_cart's contract: a raise means retry on
    the next poll). Single attempt, no internal retry loop - each attempt costs real $."""
    env = os.environ.copy()
    env.pop("ANTHROPIC_API_KEY", None)  # force subscription/OAuth auth; a stray API key breaks this (verified)

    argv = [
        "claude", "-p", question,
        "--tools", "Read,Glob,Grep",
        "--permission-mode", "dontAsk",
        "--add-dir", OBSIDIAN_VAULT_DIR,
        "--output-format", "json",
        "--no-session-persistence",
        "--max-budget-usd", str(OBSIDIAN_MAX_BUDGET_USD),
    ]

    logger.info(f"Running claude -p against Obsidian vault. Question: {question!r}")
    try:
        result = subprocess.run(
            argv,
            cwd=OBSIDIAN_VAULT_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=OBSIDIAN_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"claude -p timed out after {OBSIDIAN_TIMEOUT_SECONDS}s for question: {question!r}")

    if result.returncode != 0:
        raise RuntimeError(f"claude -p exited {result.returncode}. stderr: {(result.stderr or '').strip()[:500]}")

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as je:
        raise RuntimeError(f"claude -p returned non-JSON output: {je}. stdout[:500]={result.stdout[:500]!r}")

    if data.get("is_error"):
        raise RuntimeError(f"claude -p reported an error: {data.get('result')!r}")

    answer = (data.get("result") or "").strip()
    if not answer:
        raise RuntimeError("claude -p returned success but an empty result.")

    logger.info(f"claude -p succeeded in {data.get('duration_ms', '?')}ms, cost ${data.get('total_cost_usd', '?')}")
    return answer


def build_updated_notes(original_notes: str, answer: str) -> str:
    """Appends the Obsidian answer to existing notes (never replaces - the original
    notes may themselves be the question, in the bare-title case). Truncates the
    ANSWER, never the user's original notes, to stay within Google Tasks' documented
    8192-character notes limit."""
    original = (original_notes or "").strip()
    prefix, header = (original, OBSIDIAN_ANSWER_HEADER) if original else ("", OBSIDIAN_ANSWER_HEADER_BARE)
    combined = f"{prefix}{header}{answer}"

    if len(combined) <= GOOGLE_TASKS_NOTES_MAX_CHARS:
        return combined

    budget = GOOGLE_TASKS_NOTES_MAX_CHARS - len(prefix) - len(header) - len(OBSIDIAN_TRUNCATION_SUFFIX)
    if budget <= 0:
        logger.warning("Original notes already at/near the 8192-char Tasks limit; cannot append Obsidian answer.")
        return original[:GOOGLE_TASKS_NOTES_MAX_CHARS]

    return f"{prefix}{header}{answer[:budget]}{OBSIDIAN_TRUNCATION_SUFFIX}"


def mark_task_title_done(tasklist: str, task_id: str, title: str, notes: str | None = None) -> None:
    """Appends ' DONE' to the Google Task's title after it's been successfully synced.
    If `notes` is not None, it's included in the same patch call (single combined gws
    call) so the Obsidian answer lands atomically with the DONE rename.
    Best-effort: the task is already pushed/asked and marked seen by this point, so a
    patch failure (title and/or notes) is logged and swallowed rather than failing the sync."""
    new_title = f"{title} DONE"
    params = {"tasklist": tasklist, "task": task_id}
    body = {"title": new_title}
    if notes is not None:
        body["notes"] = notes
    try:
        subprocess.run(
            ["gws", "tasks", "tasks", "patch", "--params", json.dumps(params), "--json", json.dumps(body)],
            capture_output=True,
            text=True,
            check=True,
        )
        logger.info(
            f"Marked task {task_id} done in title: '{new_title}'"
            + (" (notes updated)" if notes is not None else "")
        )
    except subprocess.CalledProcessError as e:
        err_msg = _parse_error_message(e)
        logger.warning(f"Failed to mark task {task_id} done in title/notes: {err_msg}")


def sync(tasklist: str = TASKLIST) -> None:
    setup_logging()
    logger.info(f"Starting sync process for tasklist ID: {tasklist}")

    try:
        seen = load_seen()
        synced = 0
        tasks = fetch_tasks(tasklist)

        # Pre-fetch Todoist tasks *only* if we have unseen, non-Walmart tasks to process
        unseen_todoist_tasks = [
            t for t in tasks
            if t.get("id") not in seen
            and (t.get("title") or "").strip()
            and not WALMART_TRIGGER.search(t.get("title", ""))
            and not OBSIDIAN_TRIGGER.search(t.get("title", ""))
        ]

        todoist_cache = {}
        if unseen_todoist_tasks:
            todoist_cache = fetch_todoist_tasks()

        for task in tasks:
            tid = task.get("id")
            title = (task.get("title") or "").strip()
            if not title:
                logger.info(f"Skipping task with empty title (ID: {tid})")
                continue
            if tid in seen:
                logger.info(f"Skipping already seen task: '{title}' (ID: {tid})")
                continue

            logger.info(f"Processing new task: '{title}' (ID: {tid})")
            notes_for_done = None  # only the Obsidian branch sets this
            if WALMART_TRIGGER.search(title):
                item_name = extract_walmart_item(title)
                notes = (task.get("notes") or "").strip()
                if notes:
                    if item_name.strip(" .:-,").lower() in WALMART_BARE_LEFTOVERS:
                        item_name = ""
                    item_text = f"{item_name}\n{notes}" if item_name else notes
                else:
                    item_text = item_name
                items = split_items(item_text)
                logger.info(f"Task matches Walmart trigger. Routing {items} to Walmart cart.")
                add_to_cart(items)
                for item in items:
                    print(f"  [walmart] {item}")
            elif OBSIDIAN_TRIGGER.search(title):
                notes = (task.get("notes") or "").strip()
                title_question = extract_obsidian_question(title)
                if title_question.strip(" ?.:-,").lower() in OBSIDIAN_BARE_LEFTOVERS:
                    title_question = ""
                question = f"{title_question}\n\n{notes}" if (title_question and notes) else (title_question or notes)

                if not question:
                    logger.info(
                        f"Obsidian task '{title}' (ID: {tid}) has no question in title or "
                        "notes yet; leaving unseen for a later poll."
                    )
                    continue  # not a failure - nothing to ask yet; no cost, no seen/DONE

                logger.info(f"Task matches Obsidian trigger. Asking: {question!r}")
                answer = ask_obsidian(question)
                print(f"  [obsidian] {title}")
                notes_for_done = build_updated_notes(notes, answer)
            else:
                logger.info("Routing task to Todoist.")
                send_to_todoist(title, task.get("due"), task.get("notes"), todoist_cache)

            if notes_for_done is not None:
                mark_task_title_done(tasklist, tid, title, notes=notes_for_done)
            else:
                mark_task_title_done(tasklist, tid, title)
            seen.add(tid)
            save_seen(seen)
            synced += 1

        save_seen(seen)
        logger.info(f"Sync process completed successfully. Synced {synced} task(s).")
        print(f"Synced {synced} new task(s).")
    except Exception as e:
        logger.exception("An error occurred during sync execution:")
        raise


def print_usage() -> None:
    print("""Google Tasks Personal Assistant

Usage:
  ./run.sh                 - Sync the default "My Tasks" list
  ./run.sh <TASKLIST_ID>   - Sync a specific Google Tasks list
  ./run.sh -h | --help     - Show this help message

What is possible:
  1. Google Tasks to Todoist Sync & Smart Merging:
     Fetches pending tasks from Google Tasks and creates them in Todoist.
     - Automatically matches due dates and preserves/appends task notes.
     - If a task with the same title already exists in Todoist, it updates
       the existing task (updating due date, appending new notes) instead
       of creating a duplicate.

  2. Walmart Auto-Routing:
     Tasks containing "walmart" or "add to cart" (case-insensitive) are
     automatically routed to Walmart. The script calls an AppleScript to
     open Google Chrome and add the item directly to your Walmart shopping
     cart, completely bypassing Todoist.

  3. Obsidian Vault Q&A Routing:
     Tasks containing "obsidian" (case-insensitive) have the rest of the
     title (and/or notes) treated as a question, answered by running
     `claude -p` headless, read-only, against the Obsidian vault. The
     answer is appended to the task's notes (original notes preserved).
     Bypasses both Todoist and Walmart. If no question is present yet,
     the task is left unprocessed for a later poll rather than failed.

  4. Automatic Authentication Recovery:
     If the Google Workspace CLI (gws) encounters authentication or permission
     issues, the assistant automatically prompts you to log in and re-authorize
     the 'tasks' scope.

  5. Idempotency & De-duplication:
     The assistant tracks processed task IDs in state.json and persists changes
     after each successfully processed task, preventing duplicates and ensuring
     runs are always safe to retry if interrupted.

How to discover tasklist IDs:
  Run the following command to list all your Google Tasks lists and their IDs:
  gws tasks tasklists list --format json

Dependencies:
  - gws: Google Workspace CLI (authenticated for 'tasks' scope)
  - td: Todoist CLI (authenticated)
  - uv: To manage the Python environment and run the script
  - osascript (macOS): Required for Chrome integration (Walmart auto-routing)
  - claude: Claude Code CLI (subscription/OAuth login; used headless via -p
    for Obsidian Vault Q&A routing)""")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help", "help"):
        print_usage()
        sys.exit(0)

    setup_logging()
    logger.info(f"Assistant run started with arguments: {sys.argv[1:]}")

    try:
        sync(sys.argv[1] if len(sys.argv) > 1 else TASKLIST)
        logger.info("Assistant run finished successfully.")
    except SystemExit as se:
        raise se
    except Exception as exc:
        logger.error(f"Assistant run failed with uncaught exception: {exc}", exc_info=True)
        sys.exit(f"Fatal error: {exc}")

