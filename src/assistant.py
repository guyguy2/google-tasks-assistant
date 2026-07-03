"""Google Tasks personal assistant: pushes new Google Tasks to Todoist."""

import json
import logging
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

logger = logging.getLogger("assistant")

STATE_FILE = Path(__file__).parent.parent / "state.json"
TASKLIST = "@default"  # "My Tasks" list ID
WALMART_SCRIPT = "~/dev/automation/claude-chrome-walmart/walmart_cart.applescript"
WALMART_TRIGGER = re.compile(r"walmart|add to cart", re.IGNORECASE)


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
            seen = set(json.loads(STATE_FILE.read_text()).get("seen", []))
            logger.info(f"Loaded {len(seen)} seen task ID(s) from {STATE_FILE.name}")
            return seen
        except Exception as e:
            logger.error(f"Failed to parse seen tasks from state file: {e}")
            return set()
    logger.info("No existing state file found; starting with empty seen set.")
    return set()


def save_seen(seen: set) -> None:
    try:
        STATE_FILE.write_text(json.dumps({"seen": sorted(seen)}, indent=2))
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


def add_to_cart(item: str) -> None:
    logger.info(f"Executing AppleScript to add '{item}' to Walmart cart using AppleScript path: {WALMART_SCRIPT}")
    try:
        subprocess.run(["osascript", WALMART_SCRIPT, item], check=True)
        logger.info(f"Successfully added '{item}' to Walmart cart.")
    except subprocess.CalledProcessError as e:
        logger.error(f"AppleScript execution failed with code {e.returncode}.")
        raise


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
            if WALMART_TRIGGER.search(title):
                item = WALMART_TRIGGER.sub("", title).strip(" :-,").strip()
                item = re.sub(r"\s+", " ", item)
                item_name = item or title
                logger.info(f"Task matches Walmart trigger. Routing '{item_name}' to Walmart cart.")
                add_to_cart(item_name)
                print(f"  [walmart] {item_name}")
            else:
                logger.info("Routing task to Todoist.")
                send_to_todoist(title, task.get("due"), task.get("notes"), todoist_cache)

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

  3. Automatic Authentication Recovery:
     If the Google Workspace CLI (gws) encounters authentication or permission
     issues, the assistant automatically prompts you to log in and re-authorize
     the 'tasks' scope.

  4. Idempotency & De-duplication:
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
  - osascript (macOS): Required for Chrome integration (Walmart auto-routing)""")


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

