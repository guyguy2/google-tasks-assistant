"""Google Tasks personal assistant: pushes new Google Tasks to Todoist."""

import contextlib
import fcntl
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

logger = logging.getLogger("assistant")


# Suffix _mark_gws_auth_needed() appends to a task's title. sync() strips it back off the
# title it reads (see GWS_AUTH_MARKER_PATTERN) before routing on a later poll - otherwise a
# Help title stops whole-title-matching HELP_TRIGGER, and an Obsidian title bills a `claude
# -p` call on a question string with this junk stuck to the end.
GWS_AUTH_MARKER_SUFFIX = " - gws auth needed"
# One suffix strip, not repeated: matches only a single trailing occurrence, so if auth
# flaps across polls the marker doesn't pile up ("... - gws auth needed - gws auth needed").
GWS_AUTH_MARKER_PATTERN = re.compile(re.escape(GWS_AUTH_MARKER_SUFFIX) + r"$")


class GwsAuthError(RuntimeError):
    """Raised when a gws call fails auth/permissions mid-run (list-fetch auth failures
    exit directly via sys.exit instead - see _fetch_tasks_page). No automatic re-auth is
    attempted: launchd runs have no TTY for the OAuth consent flow. Deliberately left
    uncaught by the per-task try/except in sync() so it aborts the whole run rather than
    being logged as one more failed task - once gws is confirmed dead, every remaining
    gws call in the batch would fail the same way."""

STATE_FILE = Path(__file__).parent.parent / "state.json"
LOCK_FILE = Path(__file__).parent.parent / "assistant.lock"
TASKLIST = os.environ.get("TASKLIST_ID", "@default")  # "@default" is Google Tasks API's primary "My Tasks" list alias
# Every `gws`/`td` call gets this; a hung CLI would otherwise block the whole run
# with no launchd recovery. Walmart and Obsidian have their own, longer budgets.
CLI_TIMEOUT_SECONDS = 60
# 100 pages x maxResults 100 = 10k tasks, far past any real list. A bound so a
# `nextPageToken` that never clears cannot spin the poll forever (each page is its
# own `gws` call, so an unbounded loop burns CLI_TIMEOUT_SECONDS per iteration).
MAX_PAGES = 100
WALMART_SCRIPT = os.environ.get(
    "WALMART_SCRIPT",
    str(Path.home() / "dev/automation/claude-chrome-walmart/walmart_cart.applescript"),
)
WALMART_TIMEOUT_SECONDS = 120
# subprocess's `timeout` uses a monotonic clock, which pauses across macOS sleep -
# so a run spanning a system sleep can return a "clean" result after several real
# hours without ever raising TimeoutExpired. Compare wall-clock time (time.time(),
# which keeps advancing through sleep) against this budget to catch and discard
# results from a run that most likely straddled a sleep.
WALMART_WALL_CLOCK_BUFFER_SECONDS = 60
WALMART_MAX_ATTEMPTS = 3
# One line per item, in argv order, alongside the human-readable report - see
# walmart_pick_and_click.js/walmart_cart.applescript. NOMATCH means the picker found no
# in-stock item on the search results page it was confident matched the search term (e.g.
# out of stock) and deliberately clicked nothing, rather than guessing at an unrelated
# product. FAIL is a genuine error (CAPTCHA, sign-in wall, a script exception).
WALMART_RESULT_LINE_PATTERN = re.compile(r"^RESULT\|(OK|NOMATCH|FAIL)\|(.*)$", re.MULTILINE)
WALMART_NO_ACTION_HEADER = "\n\n--- Walmart: no action taken ---\n"
WALMART_NO_ACTION_HEADER_BARE = "Walmart: no action taken:\n"
# Caps a per-item quantity like "5 yogurts" - no retry/confirmation loop guards the
# real-money AppleScript add-to-cart calls, so an unbounded number (typo, voice-to-text
# misfire) must not be able to cart dozens of an item unattended.
WALMART_MAX_QUANTITY = 5
# Leading count: "5 yogurts" -> qty 5, name "yogurts". Requires whitespace after the
# digits, so a size/percentage glued to a word ("2% milk") never matches.
WALMART_QUANTITY_PATTERN = re.compile(r"^(\d+)\s+(.+)$")
# When the word right after the number is a physical unit, the number describes the
# size of ONE item, not a count of items - "5 lb bag of dog food" means one 5-pound
# bag, not five "lb bag of dog food" searches. Only weight/volume units are listed;
# "dozen" is deliberately absent since "2 dozen eggs" as a qty-2 search still lands
# the right product.
WALMART_QUANTITY_UNIT_WORDS = {
    "lb", "lbs", "pound", "pounds",
    "oz", "ounce", "ounces",
    "gallon", "gallons", "gal",
    "quart", "quarts", "qt",
    "liter", "liters", "litre", "litres", "l",
    "kg", "g", "gram", "grams",
    "ml",
}
# Anchored to shopping-shaped phrasings rather than a bare "walmart" substring, so real
# tasks like "Read Walmart earnings report" or "Call Walmart" don't get driven into Chrome.
# The trailing form deliberately requires on/at/from ("pretzels at walmart"), since bare
# "<something> walmart" is what made "Call Walmart" try to cart the word "Call".
WALMART_TRIGGER = re.compile(
    r"^\s*walmart\b"                                                     # "Walmart: milk", "Walmart Cart. ...", "Walmart."
    r"|\b(?:on|at|from)\s+walmart\b\s*[.!?]*\s*$"                        # "buy pretzels at Walmart"
    r"|^\s*(?:add|buy|order|get|grab|pick\s+up|purchase)\b.*\bwalmart\b"  # "Buy walmart milk"
    r"|^\s*add\b.*\bto\s+(?:the\s+)?(?:walmart\s+)?cart\b",              # "add milk and bread to the cart"
    re.IGNORECASE
)
# Leftover text extract_walmart_item() returns when the title is pure trigger
# noise (e.g. "Walmart.", "Walmart Cart") with no actual item in it - in that
# case the real item list lives in the task's notes/details instead.
WALMART_BARE_LEFTOVERS = {"walmart", "cart", "walmart cart"}
# "and"/"&" separates items ("milk and bread"), so it is a split point everywhere -
# including inside a comma part, since "milk, bread and eggs" is normal phone typing.
WALMART_CONJUNCTION = r"\s+(?:and|&)\s+"
# Product names that contain a conjunction. Stored as halves rather than literals so one
# entry covers both the "and" and "&" spellings; they are masked out before the split, so
# "mac and cheese and ham" yields two items instead of three.
WALMART_NON_SPLIT_PHRASES = (
    ("peanut butter", "jelly"),
    ("strawberries", "cream"),
    ("cookies", "cream"),
    ("peaches", "cream"),
    ("salt", "vinegar"),
    ("sweet", "sour"),
    ("mac", "cheese"),
    ("pb", "j"),
)
# Longest first: `re` alternation is leftmost-first, not longest-match, so a phrase that
# prefixes another would otherwise shadow it.
WALMART_NON_SPLIT_PATTERN = re.compile(
    r"\b(?:{})\b".format("|".join(
        f"{re.escape(left)}{WALMART_CONJUNCTION}{re.escape(right)}"
        for left, right in sorted(WALMART_NON_SPLIT_PHRASES, key=lambda p: -len(p[0] + p[1]))
    )),
    re.IGNORECASE,
)

OBSIDIAN_VAULT_DIR = os.environ.get(
    "OBSIDIAN_VAULT_DIR",
    str(Path.home() / "Google Drive/My Drive/ObsidianVault"),
)
OBSIDIAN_TIMEOUT_SECONDS = 240  # ~10x the observed ~23s baseline; single attempt, no retry loop
OBSIDIAN_MAX_BUDGET_USD = 2.00  # ~2.4x the observed ~$0.82 baseline; passed to `claude -p --max-budget-usd`
# Pinned so the model can't drift with the user's global ~/.claude/settings.json (which is "opus":
# a 2-token reply there measured $0.117, i.e. every vault Q&A paid Opus rates for session bootstrap).
OBSIDIAN_MODEL = "sonnet"
# Leading trigger word, or an explicit "obsidian vault"/"obsidian notes" reference anywhere.
# A bare "obsidian" substring would bill a `claude -p` call for "buy obsidian polish stone".
OBSIDIAN_TRIGGER = re.compile(
    r"^\s*(?:ask\s+)?obsidian\b"
    r"|\bobsidian\s+(?:vault|notes)\b",
    re.IGNORECASE
)
# Leftover text extract_obsidian_question() can return when the title is pure
# trigger noise ("Obsidian", "Obsidian Vault") with no real question - the question
# then lives in notes instead. Mirrors WALMART_BARE_LEFTOVERS.
OBSIDIAN_BARE_LEFTOVERS = {"", "vault", "notes", "note", "question", "query"}
# Google Tasks caps Task.notes at 8192 UTF-16 code units, not characters and not bytes.
# Probed against the live API: 8192 "a" and 8192 "é" (16KB of UTF-8) are both accepted,
# 8193 "a" and 8192 emoji (8192 characters, but 16384 UTF-16 units) are both rejected with
# "Request contains an invalid argument". Counting characters would let an answer carrying
# astral-plane characters past the cap and into a permanent 400 - which, since the notes
# write is load-bearing for Obsidian, re-bills the ~$0.82 claude -p call on every poll.
GOOGLE_TASKS_NOTES_MAX_UNITS = 8192
OBSIDIAN_ANSWER_HEADER = "\n\n--- Obsidian answer ---\n"
OBSIDIAN_ANSWER_HEADER_BARE = "Obsidian answer:\n"
OBSIDIAN_TRUNCATION_SUFFIX = "\n...[truncated]"

TERMINAL_TRIGGER = re.compile(
    r"^\s*(?:terminal|shell)\b"
    r"|^\s*(?:sh|bash|cmd)\b[\s:.\-,]"
    r"|^\s*(?:sh|bash|cmd)\s*[:.\-]?[?!.]*\s*$"
    r"|^\s*run\s*[:.\-,]\s*.+"
    r"|^\s*run\s*[:.\-]?[?!.]*\s*$",
    re.IGNORECASE,
)
TERMINAL_BARE_LEFTOVERS = {"", "terminal", "shell", "sh", "bash", "cmd", "run", "command"}
TERMINAL_TIMEOUT_SECONDS = 120
TERMINAL_ANSWER_HEADER = "\n\n--- Terminal output ---\n"
TERMINAL_ANSWER_HEADER_BARE = "Terminal output:\n"

AGENT_TRIGGER = re.compile(
    r"^\s*(?:agent|claude|gemini|agy)\b"
    r"|^\s*do\s*[:.\-,]\s*.+"
    r"|^\s*do\s*[:.\-]?[?!.]*\s*$",
    re.IGNORECASE,
)
AGENT_BARE_LEFTOVERS = {"", "agent", "do", "claude", "gemini", "agy", "task", "command", "prompt", "instruction"}
AGENT_TIMEOUT_SECONDS = int(os.environ.get("AGENT_TIMEOUT_SECONDS", "300"))
AGENT_MAX_BUDGET_USD = float(os.environ.get("AGENT_MAX_BUDGET_USD", "1.00"))
AGENT_MODEL = os.environ.get("AGENT_MODEL", "sonnet")
AGENT_ANSWER_HEADER = "\n\n--- Agent output ---\n"
AGENT_ANSWER_HEADER_BARE = "Agent output:\n"

# Escape hatch: an explicit "Todoist: " prefix forces the Todoist route and is stripped from
# the created task's title. The anchored triggers above still can't tell "Walmart: milk" from
# "Walmart earnings report", so this is the way to say "just make it a task".
TODOIST_TRIGGER = re.compile(r"^\s*todoist\s*[:\-]\s*(.+)$", re.IGNORECASE)

# Whole-title match only (not a substring match like WALMART_TRIGGER/OBSIDIAN_TRIGGER) -
# "help" and "ask" are common words that could otherwise hijack real tasks like
# "Help me buy milk".
HELP_TRIGGER = re.compile(r"^\s*(help|what can i ask(?:\s+you)?)\s*[?!.]*\s*$", re.IGNORECASE)
HELP_ANSWER_HEADER = "\n\n--- Help ---\n"
HELP_ANSWER_HEADER_BARE = ""  # HELP_TEXT is self-descriptive; no header needed when notes were empty
HELP_TEXT = (
    "Here's what you can ask me:\n\n"
    "Agent / Autonomous Automation - start the title with \"agent:\", \"do:\",\n"
    "  \"claude:\", \"gemini:\", or \"agy:\" (e.g. \"do: open Spotify and play jazz\",\n"
    "  \"agent: open Notes and write a poem\", \"claude: export today's calendar\").\n"
    "  Prompts can also go in the notes with title \"Agent\", \"Do\", \"Claude\", etc.\n"
    "  Claude Code autonomously runs AppleScript/commands and appends results to notes.\n\n"
    "Terminal / Shell - start the title with \"terminal:\", \"sh:\", \"bash:\",\n"
    "  \"cmd:\", or \"run:\" (e.g. \"terminal. run ls -l\", \"sh: git status\",\n"
    "  \"run: uv run pytest\", \"terminal: uptime\").\n"
    "  Commands can also go in the notes with title \"Terminal\" or \"sh\".\n"
    "  Output & exit code are appended to the task's notes.\n\n"
    "Walmart cart - start the title with \"walmart\", start it with a buying verb\n"
    "  and mention walmart, end it with \"at/on/from walmart\", or say\n"
    "  \"add ... to cart\".\n"
    "  e.g. \"Walmart: milk, eggs\" / \"Buy bananas at walmart\" / \"Add bananas to cart\"\n"
    "  Items can also (or instead) go in the notes.\n"
    "  Not triggered: \"walmart\" elsewhere in the title, e.g. \"Call Walmart\".\n\n"
    "Obsidian vault Q&A - start the title with \"obsidian\" (or \"ask obsidian\"),\n"
    "  or mention \"obsidian vault\" / \"obsidian notes\" anywhere in it.\n"
    "  e.g. \"Obsidian: what did I write about X?\"\n"
    "  The question can also (or instead) go in the notes.\n"
    "  Not triggered: \"obsidian\" as an ordinary word, e.g. \"buy obsidian polish\".\n\n"
    "Todoist - the default. Anything that doesn't match the above becomes\n"
    "  a Todoist task with the same title, due date, and notes. No keyword needed.\n"
    "  To force it, start the title with \"Todoist: \" - the prefix is stripped,\n"
    "  so \"Todoist: read Walmart earnings report\" becomes a plain task.\n\n"
    "Help - title \"help\" or \"what can I ask you\" shows this message."
)


def setup_logging() -> None:
    logs_dir = Path(__file__).parent.parent / "logs"
    logs_dir.mkdir(exist_ok=True)
    today = date.today().isoformat()
    log_file = logs_dir / f"{today}.log"

    logger.setLevel(logging.INFO)

    if not logger.handlers:
        formatter = logging.Formatter(
            fmt="%(asctime)s - %(levelname)s - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"
        )

        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

        console_handler = logging.StreamHandler(sys.stderr)
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)


@contextlib.contextmanager
def single_instance_lock():
    """Yield True if this process won the run lock, False if another run holds it.

    A single Walmart task can burn 3x120s, so a run can outlast the 20-minute
    launchd interval and overlap the next one - two processes then read and write
    `state.json` independently and the later save silently drops the earlier one's
    task IDs, re-pushing them next poll.

    `flock` needs no stale-lock policy: the kernel releases the lock when the fd
    closes, including on SIGKILL, crash, or power loss. That deliberately avoids a
    timestamp-based staleness check, which would be wrong here for the reason
    documented at WALMART_WALL_CLOCK_BUFFER_SECONDS - a run straddling a macOS
    sleep looks arbitrarily old in wall-clock terms while being perfectly alive.

    The lock file is never deleted. Unlinking it would let a third process create a
    fresh inode and lock that while the holder still owns the old one.
    """
    with open(LOCK_FILE, "a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.seek(0)
            holder = handle.read().strip() or "unknown"
            # WARNING, not INFO: contention is normal, but a run wedged for hours
            # looks identical to a normal overlap, and exit status can't say so.
            logger.warning(f"Another assistant run (pid {holder}) holds {LOCK_FILE.name}; skipping this run.")
            yield False
            return

        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        yield True


def _normalize_seen(raw) -> dict:
    """Normalize the `seen` field to `{taskId: dateAdded}` dict form.

    Accepts the current dict shape or the legacy list of task IDs (migrated with
    today's date). Anything else becomes an empty dict.
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, list):
        today_str = date.today().isoformat()
        return {tid: today_str for tid in raw}
    return {}


def _write_state(seen_map: dict) -> None:
    """Writes `{"seen": seen_map}` to state.json atomically.

    Every write goes through here: a torn state.json makes load_seen() fall back to an
    empty set, which re-pushes the whole task list (duplicate Todoist entries, a re-driven
    cart, re-billed Obsidian calls). The temp file must share state.json's directory, since
    os.replace() is only atomic within one filesystem.
    """
    content = json.dumps({"seen": seen_map}, indent=2)
    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=f".{STATE_FILE.stem}.",
        suffix=".tmp",
        dir=STATE_FILE.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as tmp_file:
            tmp_file.write(content)
        os.replace(tmp_path, STATE_FILE)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def load_seen() -> set:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text())
            raw_seen = _normalize_seen(data.get("seen", {}))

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
                _write_state(pruned_seen)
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
                existing_seen = _normalize_seen(data.get("seen", {}))
            except Exception:
                pass

        today_str = date.today().isoformat()
        new_seen = {}
        for tid in seen:
            new_seen[tid] = existing_seen.get(tid, today_str)

        # Sort keys to keep state.json deterministic and readable
        sorted_seen = {k: new_seen[k] for k in sorted(new_seen.keys())}
        _write_state(sorted_seen)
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
        timeout=CLI_TIMEOUT_SECONDS,
    )


def _error_payload(e: subprocess.CalledProcessError) -> dict:
    """The `error` object from the first of stdout/stderr that carries a JSON blob.

    CLIs wrap their JSON in human-readable noise, so this takes the outermost
    braces rather than parsing the whole stream. First parseable chunk wins; in
    practice a failing `gws`/`td` call writes its error to one stream only.
    """
    for text in (e.stdout, e.stderr):
        if not text:
            continue
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or start >= end:
            continue
        try:
            return json.loads(text[start:end + 1]).get("error") or {}
        except Exception:
            continue
    return {}


def _get_error_reason(e: subprocess.CalledProcessError) -> str | None:
    return _error_payload(e).get("reason")


def _parse_error_message(e: subprocess.CalledProcessError) -> str:
    return _error_payload(e).get("message") or (e.stderr or e.stdout or str(e)).strip()


def _check_gws_auth() -> None:
    """Verifies gws can reach and authenticate before sync() touches Google Tasks at all,
    via `gws auth status`'s `token_valid` field. This is a preflight check, up front -
    the per-page/per-task auth handling elsewhere (_fetch_tasks_page, mark_task_title_done)
    only reacts *after* a real API call has already failed. No interactive `gws auth
    login` attempt here either, for the same reason as everywhere else: a launchd run has
    no TTY for the OAuth consent flow, so an invalid/unreachable token fails fast instead.
    """
    try:
        result = subprocess.run(
            ["gws", "auth", "status"],
            capture_output=True,
            text=True,
            check=True,
            timeout=CLI_TIMEOUT_SECONDS,
        )
    except subprocess.CalledProcessError as e:
        error_msg = _parse_error_message(e)
        logger.error(f"gws auth status failed: {error_msg}")
        sys.exit(
            f"GWS auth needed. Run `gws auth login --services tasks` manually, then retry. ({error_msg})"
        )
    except subprocess.TimeoutExpired:
        logger.error(f"gws auth status timed out after {CLI_TIMEOUT_SECONDS}s.")
        sys.exit("gws auth status timed out; gws may be unreachable. Retry manually.")

    try:
        status = json.loads(result.stdout)
    except json.JSONDecodeError as je:
        logger.error(f"Failed to parse gws auth status JSON: {je}")
        sys.exit(f"Error parsing gws auth status JSON: {je}")

    if not status.get("token_valid"):
        logger.error(f"GWS auth token invalid (user: {status.get('user')}).")
        sys.exit("GWS auth needed. Run `gws auth login --services tasks` manually, then retry.")

    logger.info(
        f"GWS auth OK: authenticated as {status.get('user')} with {status.get('scope_count')} scope(s)."
    )


def _fetch_tasks_page(params: dict) -> subprocess.CompletedProcess:
    try:
        return _gws_tasks_list(params)
    except subprocess.CalledProcessError as e:
        reason = _get_error_reason(e)
        error_msg = _parse_error_message(e)
        logger.warning(f"Failed to fetch tasks. Reason: {reason or 'unknown'}, Message: {error_msg}")

        if reason in ("authError", "insufficientPermissions"):
            # No interactive `gws auth login` attempt: launchd runs have no TTY for the
            # OAuth consent flow to complete, so it used to hang or fail silently. Fail
            # fast instead. No task is in hand yet at this call site (the list fetch
            # itself is what's failing), so there is nothing to write a marker on here -
            # see mark_task_title_done/GwsAuthError for the per-task marker.
            logger.error(f"GWS auth needed: {error_msg}")
            sys.exit(
                "GWS auth needed. Run `gws auth login --services tasks` manually, then retry."
            )
        else:
            logger.error(f"Fatal GWS tasks list error: {error_msg}")
            sys.exit(f"Error: {error_msg}")


def fetch_tasks(tasklist: str = TASKLIST) -> list[dict]:
    params = {"tasklist": tasklist, "showCompleted": False, "maxResults": 100}
    all_items = []
    page_count = 0

    while page_count < MAX_PAGES:
        page_count += 1
        result = _fetch_tasks_page(params)

        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError as je:
            logger.error(f"Failed to parse JSON response from gws tasks: {je}")
            sys.exit(f"Error parsing task list JSON: {je}")

        items = data.get("items", [])
        all_items.extend(items)

        next_page_token = data.get("nextPageToken")
        if not next_page_token:
            break
        params["pageToken"] = next_page_token
    else:
        logger.warning(f"Reached maximum page limit ({MAX_PAGES}) while fetching tasks.")

    logger.info(f"Retrieved {len(all_items)} task(s) from Google Tasks across {page_count} page(s).")
    return all_items


def fetch_todoist_tasks() -> dict[str, dict]:
    logger.info("Pre-fetching all active Todoist tasks...")
    try:
        result = subprocess.run(
            ["td", "task", "list", "--json"],
            capture_output=True,
            text=True,
            check=True,
            timeout=CLI_TIMEOUT_SECONDS,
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


def send_to_todoist(title: str, due: str | None, notes: str | None = None, todoist_cache: dict | None = None) -> None:
    due_date = due[:10] if due else date.today().isoformat()

    # sync() always passes the batch's pre-fetched cache; a None cache (direct call)
    # just means "no existing task known", not "go look one up" - a per-task lookup
    # would be one `td task list` CLI call per item.
    existing_task = (todoist_cache or {}).get(title.strip().lower())

    if existing_task:
        task_id = existing_task.get("id")
        if not task_id:
            # Cached with a null id by the create branch below: this same run just created
            # a task with this title, so there is nothing to reconcile against Todoist.
            logger.info(f"Todoist task '{title}' was already created earlier in this run; skipping update.")
            print(f"  [todoist] (already created this run) {title}")
            return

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
                subprocess.run(cmd, check=True, timeout=CLI_TIMEOUT_SECONDS)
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
            subprocess.run(cmd, check=True, timeout=CLI_TIMEOUT_SECONDS)
            logger.info(f"Successfully created Todoist task.")
            print(f"  [todoist] (created) {title}")
            
            # Update in-memory cache
            if todoist_cache is not None:
                key = title.strip().lower()
                todoist_cache[key] = {
                    # `td task add` doesn't report the new id; a null id tells the "existing"
                    # branch above that this title was created in this same run.
                    "id": None,
                    "content": title,
                    "description": notes.strip() if notes else "",
                    "due": {"date": due_date}
                }
        except subprocess.CalledProcessError as e:
            err_msg = _parse_error_message(e)
            logger.error(f"Failed to create Todoist task: {err_msg}")
            raise

def classify_route(title: str) -> str:
    """Returns the route a task title takes: "todoist", "help", "agent", "terminal", "walmart" or "obsidian".
    Single source of truth for both the sync() loop and its Todoist-prefetch filter -
    they must never disagree about where a task is going."""
    if TODOIST_TRIGGER.match(title):
        return "todoist"  # explicit escape hatch, checked first so it beats every trigger
    if HELP_TRIGGER.match(title):
        return "help"
    if AGENT_TRIGGER.match(title):
        return "agent"
    if TERMINAL_TRIGGER.match(title):
        return "terminal"
    if WALMART_TRIGGER.search(title):
        return "walmart"
    if OBSIDIAN_TRIGGER.search(title):
        return "obsidian"
    return "todoist"


def strip_todoist_prefix(title: str) -> str:
    """Removes an explicit "Todoist: " escape prefix so it doesn't end up in the task title."""
    match = TODOIST_TRIGGER.match(title)
    return match.group(1).strip() if match else title


def extract_agent_prompt(title: str) -> str:
    """Extracts the prompt/instruction part from an Agent-trigger task title.
    Returns an empty string if the title is bare trigger noise (e.g. 'agent', 'do', 'claude', 'gemini')."""
    item = re.sub(r"\s+", " ", title).strip()

    # 1. Leading "agent", "claude", "gemini", "agy", optionally followed by punctuation
    match = re.search(
        r"^\s*(?:agent|claude|gemini|agy)\b[\s:.\-,]*(.*)$",
        item,
        re.IGNORECASE,
    )
    if match:
        extracted = match.group(1).strip()
        if extracted.lower() in AGENT_BARE_LEFTOVERS:
            return ""
        return extracted

    # 2. Leading "do" with explicit separator (: - . ,)
    match = re.search(r"^\s*do\s*[:.\-,]\s*(.*)$", item, re.IGNORECASE)
    if match:
        extracted = match.group(1).strip()
        if extracted.lower() in AGENT_BARE_LEFTOVERS:
            return ""
        return extracted

    return ""


def extract_terminal_command(title: str) -> str:
    """Extracts the command part from a Terminal-trigger task title.
    Returns an empty string if the title is bare trigger noise (e.g. 'Terminal', 'sh')."""
    item = re.sub(r"\s+", " ", title).strip()

    # 1. Leading "terminal" or "shell", optionally followed by punctuation and/or "run"/"cmd"/"command"
    match = re.search(
        r"^\s*(?:terminal|shell)\b[\s:.\-,]*(?:(?:run|cmd|command)\b[\s:.\-,]*)?(.*)$",
        item,
        re.IGNORECASE,
    )
    if match:
        extracted = match.group(1).strip()
        if extracted.lower() in TERMINAL_BARE_LEFTOVERS:
            return ""
        return extracted

    # 2. Leading "sh", "bash", "cmd", optionally followed by punctuation and/or "run"
    match = re.search(
        r"^\s*(?:sh|bash|cmd)\b[\s:.\-,]*(?:run\b[\s:.\-,]*)?(.*)$",
        item,
        re.IGNORECASE,
    )
    if match:
        extracted = match.group(1).strip()
        if extracted.lower() in TERMINAL_BARE_LEFTOVERS:
            return ""
        return extracted

    # 3. Leading "run" with explicit separator (: - . ,)
    match = re.search(r"^\s*run\s*[:.\-,]\s*(.*)$", item, re.IGNORECASE)
    if match:
        extracted = match.group(1).strip()
        if extracted.lower() in TERMINAL_BARE_LEFTOVERS:
            return ""
        return extracted

    return ""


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

    # 5. Match "<something> on/at/from walmart" or "<something> walmart". Looser than
    # WALMART_TRIGGER (which requires the preposition) on purpose: by the time we get here
    # the task has already been routed, and this also runs over notes-derived text.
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

    # No separator - strip a *leading* trigger word only. Stripping "obsidian" mid-sentence
    # would mangle a question that legitimately mentions it ("what's in my obsidian vault"
    # -> "what's in my vault"), and such titles reach here via the trigger's vault/notes rule.
    stripped = re.sub(r"^\s*(?:ask\s+)?obsidian\b", "", item, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", stripped).strip(" ?.:-,")

def _split_on_conjunctions(text: str) -> list[str]:
    """Split on "and"/"&", leaving the WALMART_NON_SPLIT_PHRASES compounds intact.

    Masks each known compound to a sentinel, splits, then restores - so the compound
    is invisible to the split no matter where it sits in the string.
    """
    kept: list[str] = []

    def hide(match: re.Match) -> str:
        kept.append(match.group(0))
        return f"\x00{len(kept) - 1}\x00"

    masked = WALMART_NON_SPLIT_PATTERN.sub(hide, text)
    return [
        re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], piece)
        for piece in re.split(WALMART_CONJUNCTION, masked, flags=re.IGNORECASE)
    ]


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
        parts = [item_str]

    items = []
    for part in parts:
        for piece in _split_on_conjunctions(part):
            clean_part = piece.strip()
            # "or" is not a split point, so a leading one still has to be trimmed here
            clean_part = re.sub(r"^(?:and|or|&)\s+", "", clean_part, flags=re.IGNORECASE)
            clean_part = clean_part.strip(" :-.,!?")
            if clean_part:
                items.append(clean_part)

    return items


def parse_item_quantity(item: str) -> tuple[str, int]:
    """Splits a leading count off an item string: "5 yogurts" -> ("yogurts", 5).

    No leading number, or a number stuck to a physical unit word (WALMART_QUANTITY_UNIT_WORDS,
    e.g. "5 lb bag of dog food"), returns the item unchanged with quantity 1. A parsed quantity
    is clamped to [1, WALMART_MAX_QUANTITY].
    """
    match = WALMART_QUANTITY_PATTERN.match(item.strip())
    if not match:
        return item, 1

    rest = match.group(2).strip()
    if not rest:
        return item, 1

    first_word = re.split(r"\s", rest, maxsplit=1)[0].strip(".,").lower()
    if first_word in WALMART_QUANTITY_UNIT_WORDS:
        return item, 1

    quantity = int(match.group(1))
    if quantity < 1:
        quantity = 1
    elif quantity > WALMART_MAX_QUANTITY:
        logger.warning(f"Quantity {quantity} for '{item}' exceeds cap; using {WALMART_MAX_QUANTITY}.")
        quantity = WALMART_MAX_QUANTITY

    return rest, quantity


def add_to_cart(items: list[str]) -> list[tuple[str, str]]:
    """Adds `items` to the Walmart cart. Returns a list of (item, reason) pairs for items
    the picker took no action on - e.g. out of stock, or no in-stock result it was
    confident matched the search (see walmart_pick_and_click.js). An empty list means
    every item was added. NOMATCH never triggers a retry (retrying won't restock a
    shelf); only a genuine failure (CAPTCHA, sign-in wall, script error, timeout) does,
    and raises RuntimeError if it persists after WALMART_MAX_ATTEMPTS attempts."""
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

        results = WALMART_RESULT_LINE_PATTERN.findall(result.stdout or "")
        if len(results) != len(items):
            logger.warning(
                f"Walmart cart AppleScript output didn't have one RESULT line per item "
                f"(expected {len(items)}, got {len(results)}); treating as failure. "
                f"stdout={result.stdout!r} (attempt {attempt}/{WALMART_MAX_ATTEMPTS})."
            )
            continue

        if any(status == "FAIL" for status, _ in results):
            logger.warning(
                f"Walmart cart genuine failure among {items} "
                f"(attempt {attempt}/{WALMART_MAX_ATTEMPTS})."
            )
            continue

        no_action = [
            (item, detail) for item, (status, detail) in zip(items, results) if status == "NOMATCH"
        ]
        # Logs the actual clicked-button label per item, not just the search term - this
        # is what makes a "searched X, got Y" mismatch (e.g. yogurt -> banana) visible in
        # the daily log instead of only in stdout, which isn't retained.
        added = [(item, detail) for item, (status, detail) in zip(items, results) if status == "OK"]
        logger.info(
            f"Successfully processed {items} for Walmart cart: added {added}"
            + (f"; no action taken on {no_action}" if no_action else "") + "."
        )
        return no_action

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
        "--model", OBSIDIAN_MODEL,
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


def run_terminal_command(command: str, timeout: int = TERMINAL_TIMEOUT_SECONDS) -> str:
    """Executes a shell command via subprocess and returns formatted output.
    Captures stdout, stderr, and exit status. Never raises on non-zero exit codes -
    the output and exit status are returned so they can be written to the task notes."""
    command = (command or "").strip()
    if not command:
        return "Unrecognized command: no command specified."

    logger.info(f"Running terminal command: {command!r}")
    try:
        result = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        logger.warning(f"Terminal command timed out after {timeout}s: {command!r}")
        return f"Command timed out after {timeout}s"
    except Exception as e:
        logger.error(f"Terminal command failed to execute: {e}")
        return f"Command execution error: {e}"

    stdout = (result.stdout or "").strip()
    stderr = (result.stderr or "").strip()

    parts = []
    if result.returncode == 127 or "command not found" in stderr.lower() or "not recognized" in stderr.lower():
        parts.append(f"Unrecognized command: {command}")
        if stderr:
            parts.append(f"stderr:\n{stderr}")
        if stdout:
            parts.append(f"stdout:\n{stdout}")
    else:
        if stdout:
            parts.append(stdout)
        if stderr:
            parts.append(f"stderr:\n{stderr}")

    if result.returncode != 0:
        parts.append(f"(exit code: {result.returncode})")

    return "\n\n".join(parts) if parts else "(no output)"


def run_agent_task(prompt: str, timeout: int = AGENT_TIMEOUT_SECONDS) -> str:
    """Runs `claude -p` headless with execution permissions to autonomously determine
    and execute AppleScripts, shell commands, or other tools to complete the user's task.
    Returns the agent's summary output text. Never raises on tool execution errors -
    returns the agent's explanation/output so it can be written to the task notes."""
    prompt = (prompt or "").strip()
    if not prompt:
        return "Unrecognized agent task: no prompt provided."

    env = os.environ.copy()
    env.pop("ANTHROPIC_API_KEY", None)  # force subscription/OAuth auth

    system_instruction = (
        "You are an autonomous macOS automation agent executing a task requested by the user. "
        "Determine the necessary shell commands, AppleScripts (using osascript), or tools to complete "
        "the user's request, execute them directly, and return a concise summary of what was done.\n\n"
        f"User request: {prompt}"
    )

    argv = [
        "claude", "-p", system_instruction,
        "--model", AGENT_MODEL,
        "--dangerously-skip-permissions",
        "--output-format", "json",
        "--no-session-persistence",
        "--max-budget-usd", str(AGENT_MAX_BUDGET_USD),
    ]

    logger.info(f"Running agent task with claude -p. Prompt: {prompt!r}")
    try:
        result = subprocess.run(
            argv,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        logger.warning(f"Agent task timed out after {timeout}s: {prompt!r}")
        return f"Agent task timed out after {timeout}s"
    except Exception as e:
        logger.error(f"Agent task failed to execute: {e}")
        return f"Agent task execution error: {e}"

    if result.returncode != 0:
        err = (result.stderr or "").strip()
        logger.warning(f"claude -p exited {result.returncode}. stderr: {err[:500]}")
        return f"Agent error (exit code {result.returncode}):\n{err or result.stdout or '(no output)'}"

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as je:
        logger.warning(f"claude -p returned non-JSON output: {je}. stdout[:500]={result.stdout[:500]!r}")
        return result.stdout.strip() or "(no output)"

    if data.get("is_error"):
        return f"Agent error: {data.get('result') or 'unknown error'}"

    answer = (data.get("result") or "").strip()
    if not answer:
        return "(Task completed with no output)"

    logger.info(f"Agent task succeeded in {data.get('duration_ms', '?')}ms, cost ${data.get('total_cost_usd', '?')}")
    return answer


def utf16_len(text: str) -> int:
    """Length in UTF-16 code units - the unit Google Tasks counts notes in."""
    return len(text.encode("utf-16-le")) // 2


def truncate_utf16(text: str, budget: int) -> str:
    """Cut `text` down to `budget` UTF-16 code units.

    Slicing the encoded bytes can land in the middle of a surrogate pair; decoding
    with errors="ignore" drops the orphaned half rather than emitting a lone
    surrogate, which json.dumps would happily send and the API would reject.
    """
    if utf16_len(text) <= budget:
        return text
    return text.encode("utf-16-le")[:budget * 2].decode("utf-16-le", errors="ignore")


def build_updated_notes(
    original_notes: str,
    answer: str,
    header: str = OBSIDIAN_ANSWER_HEADER,
    header_bare: str = OBSIDIAN_ANSWER_HEADER_BARE,
) -> str:
    """Appends `answer` to existing notes (never replaces - the original notes may
    themselves be the question, in the bare-title case). `header`/`header_bare`
    default to the Obsidian-answer headers; callers (e.g. the Help branch) pass
    their own to label the appended text correctly. Truncates the ANSWER, never
    the user's original notes, to stay within Google Tasks' 8192 UTF-16 code unit
    notes limit (see GOOGLE_TASKS_NOTES_MAX_UNITS - characters are not the unit)."""
    original = (original_notes or "").strip()
    prefix, chosen_header = (original, header) if original else ("", header_bare)
    combined = f"{prefix}{chosen_header}{answer}"

    if utf16_len(combined) <= GOOGLE_TASKS_NOTES_MAX_UNITS:
        return combined

    budget = (GOOGLE_TASKS_NOTES_MAX_UNITS - utf16_len(prefix) - utf16_len(chosen_header)
              - utf16_len(OBSIDIAN_TRUNCATION_SUFFIX))
    if budget <= 0:
        logger.warning("Original notes already at/near the 8192-unit Tasks limit; cannot append answer.")
        return truncate_utf16(original, GOOGLE_TASKS_NOTES_MAX_UNITS)

    return f"{prefix}{chosen_header}{truncate_utf16(answer, budget)}{OBSIDIAN_TRUNCATION_SUFFIX}"


def _mark_gws_auth_needed(tasklist: str, task_id: str, title: str) -> None:
    """Best-effort marker patch, tried once when a gws auth failure is first detected
    (from mark_task_title_done). Deliberately a separate, minimal call rather than
    reusing the patch that just failed - it might fail too if gws is completely dead,
    which is fine: GwsAuthError is about to abort the run either way, so failure here
    is only logged, never raised."""
    params = {"tasklist": tasklist, "task": task_id}
    body = {"title": f"{title}{GWS_AUTH_MARKER_SUFFIX}"}
    try:
        subprocess.run(
            ["gws", "tasks", "tasks", "patch", "--params", json.dumps(params), "--json", json.dumps(body)],
            capture_output=True,
            text=True,
            check=True,
            timeout=CLI_TIMEOUT_SECONDS,
        )
        logger.info(f"Marked task {task_id} title with 'gws auth needed'.")
    except Exception as marker_err:
        logger.warning(f"Best-effort 'gws auth needed' marker also failed for task {task_id}: {marker_err}")


def mark_task_title_done(tasklist: str, task_id: str, title: str, notes: str | None = None) -> bool:
    """Appends ' DONE' to the Google Task's title after it's been successfully synced.
    If `notes` is not None, it's included in the same patch call (single combined gws
    call) so the Obsidian/Help answer lands atomically with the DONE rename.

    Returns True on success, False on an ordinary (non-auth) failure. Raises GwsAuthError
    on an auth/permissions failure, after a best-effort attempt to mark the task itself
    with "- gws auth needed" - see GwsAuthError's docstring for why this one case
    propagates instead of returning False like every other failure here."""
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
            timeout=CLI_TIMEOUT_SECONDS,
        )
        logger.info(
            f"Marked task {task_id} done in title: '{new_title}'"
            + (" (notes updated)" if notes is not None else "")
        )
        return True
    except subprocess.TimeoutExpired:
        # Must not propagate: for Walmart/Todoist the work is already done and the task is
        # about to be marked seen; letting a hung patch escape would leave it unseen and
        # re-pushed on the next poll.
        logger.warning(f"Timed out after {CLI_TIMEOUT_SECONDS}s marking task {task_id} done in title/notes.")
        return False
    except subprocess.CalledProcessError as e:
        reason = _get_error_reason(e)
        err_msg = _parse_error_message(e)
        if reason in ("authError", "insufficientPermissions"):
            logger.error(f"GWS auth needed while marking task {task_id} done: {err_msg}")
            _mark_gws_auth_needed(tasklist, task_id, title)
            raise GwsAuthError(
                f"GWS auth needed. Run `gws auth login --services tasks` manually, then retry. ({err_msg})"
            ) from e
        logger.warning(f"Failed to mark task {task_id} done in title/notes: {err_msg}")
        return False


def _clean_task_title(task: dict) -> str:
    """Task title, trimmed, with any trailing GWS_AUTH_MARKER_SUFFIX stripped.

    A task can reach here still carrying a marker from a prior best-effort
    _mark_gws_auth_needed() patch (load-bearing routes leave the task unseen after that,
    so a later poll re-reads the same title) - without stripping it, "help - gws auth
    needed" fails HELP_TRIGGER's whole-title match and falls through to Todoist, and an
    Obsidian question carries the junk into the billed claude -p call.
    """
    return GWS_AUTH_MARKER_PATTERN.sub("", (task.get("title") or "").strip()).strip()


def sync(tasklist: str = TASKLIST) -> int:
    """Processes every unseen task in `tasklist` and returns the number that failed.
    A per-task failure never aborts the batch; the caller turns a non-zero count into a
    non-zero exit status, which is the only failure signal launchd sees."""
    setup_logging()
    logger.info(f"Starting sync process for tasklist ID: {tasklist}")

    try:
        _check_gws_auth()
        seen = load_seen()
        synced = 0
        failed = 0
        tasks = fetch_tasks(tasklist)

        # Pre-fetch Todoist tasks *only* if we have unseen tasks that will actually use them
        unseen_todoist_tasks = [
            t for t in tasks
            if t.get("id") not in seen
            and _clean_task_title(t)
            and classify_route(_clean_task_title(t)) == "todoist"
        ]

        todoist_cache = {}
        if unseen_todoist_tasks:
            todoist_cache = fetch_todoist_tasks()

        for task in tasks:
            tid = task.get("id")
            title = _clean_task_title(task)
            if not title:
                logger.info(f"Skipping task with empty title (ID: {tid})")
                continue
            if tid in seen:
                logger.info(f"Skipping already seen task: '{title}' (ID: {tid})")
                continue

            logger.info(f"Processing new task: '{title}' (ID: {tid})")
            # One bad task must not abort the batch: on failure the task is left unseen so
            # the next poll retries it, and the remaining tasks still get processed.
            try:
                notes_for_done = None  # Obsidian, Terminal, and Help branches set this
                cosmetic_notes = None  # only the Walmart no-action case sets this
                route = classify_route(title)
                if route == "help":
                    notes = (task.get("notes") or "").strip()
                    notes_for_done = build_updated_notes(notes, HELP_TEXT, HELP_ANSWER_HEADER, HELP_ANSWER_HEADER_BARE)
                    print(f"  [help] {title}")
                elif route == "agent":
                    notes = (task.get("notes") or "").strip()
                    title_prompt = extract_agent_prompt(title)
                    if title_prompt.strip(" ?.:-,").lower() in AGENT_BARE_LEFTOVERS:
                        title_prompt = ""
                    prompt = f"{title_prompt}\n{notes}" if (title_prompt and notes) else (title_prompt or notes)
                    prompt = prompt.strip()

                    if not prompt:
                        logger.info(
                            f"Agent task '{title}' (ID: {tid}) has no prompt in title or "
                            "notes; returning unrecognized message in task body."
                        )
                        output = "Unrecognized agent task: no instruction provided in title or notes."
                        print(f"  [agent] {title} (no prompt provided)")
                    else:
                        logger.info(f"Task matches Agent trigger. Running agent prompt: {prompt!r}")
                        output = run_agent_task(prompt)
                        print(f"  [agent] {title}")

                    notes_for_done = build_updated_notes(
                        notes,
                        output,
                        header=AGENT_ANSWER_HEADER,
                        header_bare=AGENT_ANSWER_HEADER_BARE,
                    )
                elif route == "terminal":
                    notes = (task.get("notes") or "").strip()
                    title_cmd = extract_terminal_command(title)
                    if title_cmd.strip(" ?.:-,").lower() in TERMINAL_BARE_LEFTOVERS:
                        title_cmd = ""
                    command = f"{title_cmd}\n{notes}" if (title_cmd and notes) else (title_cmd or notes)
                    command = command.strip()

                    if not command:
                        logger.info(
                            f"Terminal task '{title}' (ID: {tid}) has no command in title or "
                            "notes; returning unrecognized message in task body."
                        )
                        output = "Unrecognized command: no command provided in title or notes."
                        print(f"  [terminal] {title} (unrecognized command)")
                    else:
                        logger.info(f"Task matches Terminal trigger. Running command: {command!r}")
                        output = run_terminal_command(command)
                        print(f"  [terminal] {title}")

                    notes_for_done = build_updated_notes(
                        notes,
                        output,
                        header=TERMINAL_ANSWER_HEADER,
                        header_bare=TERMINAL_ANSWER_HEADER_BARE,
                    )
                elif route == "walmart":
                    item_name = extract_walmart_item(title)
                    notes = (task.get("notes") or "").strip()
                    if notes:
                        if item_name.strip(" .:-,").lower() in WALMART_BARE_LEFTOVERS:
                            item_name = ""
                        item_text = f"{item_name}\n{notes}" if item_name else notes
                    else:
                        item_text = item_name
                    items = []
                    for raw_item in split_items(item_text):
                        name, quantity = parse_item_quantity(raw_item)
                        items.extend([name] * quantity)
                    logger.info(f"Task matches Walmart trigger. Routing {items} to Walmart cart.")
                    no_action = add_to_cart(items)
                    added_items = list(items)
                    for item, _ in no_action:
                        added_items.remove(item)
                    for item in added_items:
                        print(f"  [walmart] {item}")
                    if no_action:
                        # Cosmetic, not load-bearing: unlike Help/Obsidian, retrying this patch
                        # by leaving the task unseen would re-run add_to_cart() on the next poll
                        # and double-cart whatever DID succeed in this batch. A dropped note on a
                        # rare patch failure is strictly better than a silent duplicate purchase.
                        no_action_text = "\n".join(f"- {item}: {reason}" for item, reason in no_action)
                        cosmetic_notes = build_updated_notes(
                            (task.get("notes") or "").strip(),
                            no_action_text,
                            WALMART_NO_ACTION_HEADER,
                            WALMART_NO_ACTION_HEADER_BARE,
                        )
                        for item, reason in no_action:
                            print(f"  [walmart] no action on '{item}': {reason}")
                elif route == "obsidian":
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
                    # The Google Task keeps its original title (mark_task_title_done patches
                    # that one); only the Todoist copy drops the "Todoist: " escape prefix.
                    todoist_title = strip_todoist_prefix(title)
                    logger.info("Routing task to Todoist.")
                    send_to_todoist(todoist_title, task.get("due"), task.get("notes"), todoist_cache)

                if notes_for_done is not None:
                    # The answer only exists inside this patch call, so a failure here means
                    # it was never persisted: leave the task unseen and let a later poll redo it
                    # (for Obsidian that re-pays the ~$0.82 - still better than losing the answer).
                    if not mark_task_title_done(tasklist, tid, title, notes=notes_for_done):
                        logger.error(
                            f"Failed to write answer notes for task '{title}' (ID: {tid}); "
                            "leaving unseen so a later poll retries it."
                        )
                        print(f"  [error] {title}: failed to save answer, will retry next run")
                        failed += 1
                        continue
                else:
                    # Cosmetic rename only - the Walmart/Todoist work is already done, so a
                    # failure here must not un-see the task and cause a duplicate push.
                    try:
                        if cosmetic_notes is not None:
                            mark_task_title_done(tasklist, tid, title, notes=cosmetic_notes)
                        else:
                            mark_task_title_done(tasklist, tid, title)
                    except GwsAuthError:
                        # The push already happened; mark seen before the abort below so a
                        # later poll (once auth is fixed) doesn't re-cart/re-push it.
                        seen.add(tid)
                        save_seen(seen)
                        raise
            except GwsAuthError:
                logger.error(f"Aborting run: GWS auth needed (hit while processing task '{title}', ID: {tid}).")
                raise
            except Exception as e:
                logger.exception(f"Failed to process task '{title}' (ID: {tid}); leaving unseen for a later poll.")
                print(f"  [error] {title}: {e}")
                failed += 1
                continue

            seen.add(tid)
            save_seen(seen)
            synced += 1

        save_seen(seen)
        logger.info(f"Sync process completed. Synced {synced} task(s), {failed} failed.")
        print(f"Synced {synced} new task(s), {failed} failed.")
        return failed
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
     - Titles starting with "Todoist: " are forced down this route, with
       the prefix stripped, as an escape hatch from the routes below.

  2. Agent / Autonomous Automation:
     Titles starting with "agent:", "do:", "claude:", "gemini:", or "agy:"
     (e.g. "do: open Spotify and play jazz", "agent: open Notes and write a poem")
     are executed by Claude Code running headlessly with full tool execution permissions.
     Claude Code generates and executes AppleScripts, shell commands, or other tools
     autonomously and appends a summary of results to the task notes.
     Prompts can also be placed directly in the task notes with bare trigger titles.
     Bypasses Todoist and Walmart.

  3. Walmart Auto-Routing:
     Shopping-shaped titles are routed to Walmart: ones starting with
     "walmart", starting with a buying verb and mentioning walmart, ending
     in "at/on/from walmart", or saying "add ... to cart". The script calls
     an AppleScript to open Google Chrome and add the item directly to your
     Walmart shopping cart, completely bypassing Todoist. A stray mention
     ("Call Walmart") does not trigger it.

  4. Terminal / Shell Command Execution:
     Titles starting with "terminal", "shell", "sh", "bash", "cmd", or "run:"
     (e.g. "terminal. run ls -l", "sh: git status", "run: uv run pytest")
     have their command executed via subprocess. Output, error streams,
     and exit codes are captured and appended to the Google Task's notes/description
     (original notes preserved). If the title is a bare trigger ("Terminal", "sh"),
     the command can be placed directly in the task's notes.
     Bypasses Todoist and Walmart.

  5. Obsidian Vault Q&A Routing:
     Titles starting with "obsidian"/"ask obsidian", or mentioning
     "obsidian vault"/"obsidian notes", have the rest of the
     title (and/or notes) treated as a question, answered by running
     `claude -p` headless, read-only, against the Obsidian vault. The
     answer is appended to the task's notes (original notes preserved).
     Bypasses both Todoist and Walmart. If no question is present yet,
     the task is left unprocessed for a later poll rather than failed.

  6. Help:
     A task titled just "help" or "what can I ask you" gets a guide to
     all the routes above appended to its notes (original notes preserved),
     instead of being routed anywhere.

  7. Automatic Authentication Recovery:
     If the Google Workspace CLI (gws) encounters authentication or permission
     issues, the assistant automatically prompts you to log in and re-authorize
     the 'tasks' scope.

  8. Idempotency & De-duplication:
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
    for Obsidian Vault Q&A and Agent Autonomous Automation)""")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help", "help"):
        print_usage()
        sys.exit(0)

    setup_logging()
    logger.info(f"Assistant run started with arguments: {sys.argv[1:]}")

    try:
        with single_instance_lock() as acquired:
            if not acquired:
                # Exit 0: an overlapping run is expected, not a failure. Non-zero is
                # reserved for per-task failures so that signal stays meaningful.
                print("Another assistant run is in progress; skipping. See logs/.")
                sys.exit(0)

            failed = sync(sys.argv[1] if len(sys.argv) > 1 else TASKLIST)
            if failed:
                # Per-task errors no longer abort the run, so a non-zero exit is the only way
                # launchd (which nobody watches stdout for) sees that something went wrong.
                logger.error(f"Assistant run finished with {failed} failed task(s).")
                sys.exit(f"{failed} task(s) failed and were left unseen; they retry next run. See logs/.")
            logger.info("Assistant run finished successfully.")
    except SystemExit as se:
        raise se
    except Exception as exc:
        logger.error(f"Assistant run failed with uncaught exception: {exc}", exc_info=True)
        sys.exit(f"Fatal error: {exc}")

