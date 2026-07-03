"""Google Tasks personal assistant: pushes new Google Tasks to Todoist."""

import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

STATE_FILE = Path(__file__).parent.parent / "state.json"
TASKLIST = "@default"  # "My Tasks" list ID
WALMART_SCRIPT = "~/dev/automation/claude-chrome-walmart/walmart_cart.applescript"
WALMART_TRIGGER = re.compile(r"walmart|add to cart", re.IGNORECASE)


def load_seen() -> set:
    if STATE_FILE.exists():
        return set(json.loads(STATE_FILE.read_text()).get("seen", []))
    return set()


def save_seen(seen: set) -> None:
    STATE_FILE.write_text(json.dumps({"seen": sorted(seen)}, indent=2))


def _gws_tasks_list(params: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["gws", "tasks", "tasks", "list", "--params", json.dumps(params), "--format", "json"],
        capture_output=True,
        text=True,
        check=True,
    )


def fetch_tasks(tasklist: str = TASKLIST) -> list[dict]:
    params = {"tasklist": tasklist, "showCompleted": False}
    try:
        result = _gws_tasks_list(params)
    except subprocess.CalledProcessError as e:
        output = json.loads(e.stdout) if e.stdout.strip().startswith("{") else {}
        reason = output.get("error", {}).get("reason")
        if reason in ("authError", "insufficientPermissions"):
            print("GWS auth issue. Re-authenticating with tasks scope...")
            try:
                subprocess.run(
                    ["gws", "auth", "login", "--services", "tasks"],
                    check=True,
                    timeout=120,
                )
            except subprocess.TimeoutExpired:
                sys.exit(
                    "Timed out waiting for GWS OAuth consent (120s). "
                    "Run `gws auth login --services tasks` manually, then retry."
                )
            result = _gws_tasks_list(params)
        else:
            raise
    return json.loads(result.stdout).get("items", [])


def find_todoist_task(title: str) -> dict | None:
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
                return task
    except Exception as e:
        print(f"Warning: Failed to search Todoist tasks: {e}")
    return None


def send_to_todoist(title: str, due: str | None, notes: str | None = None) -> None:
    due_date = due[:10] if due else date.today().isoformat()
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
        if new_desc != existing_desc:
            cmd.extend(["--description", new_desc])
        if due:
            cmd.extend(["--due", due_date])
            
        if len(cmd) > 4:
            subprocess.run(cmd, check=True)
            print(f"  [todoist] (updated) {title}")
        else:
            print(f"  [todoist] (no changes) {title}")
    else:
        cmd = ["td", "task", "add", title, "--due", due_date]
        if notes:
            notes_clean = notes.strip()
            if notes_clean:
                cmd.extend(["--description", notes_clean])
        subprocess.run(cmd, check=True)
        print(f"  [todoist] (created) {title}")


def add_to_cart(item: str) -> None:
    subprocess.run(["osascript", WALMART_SCRIPT, item], check=True)


def sync(tasklist: str = TASKLIST) -> None:
    seen = load_seen()
    synced = 0

    for task in fetch_tasks(tasklist):
        tid = task.get("id")
        title = (task.get("title") or "").strip()
        if not title or tid in seen:
            continue

        if WALMART_TRIGGER.search(title):
            item = WALMART_TRIGGER.sub("", title).strip(" :-,").strip()
            add_to_cart(item or title)
            print(f"  [walmart] {item or title}")
        else:
            send_to_todoist(title, task.get("due"), task.get("notes"))

        seen.add(tid)
        save_seen(seen)
        synced += 1

    save_seen(seen)
    print(f"Synced {synced} new task(s).")


if __name__ == "__main__":
    sync(sys.argv[1] if len(sys.argv) > 1 else TASKLIST)
