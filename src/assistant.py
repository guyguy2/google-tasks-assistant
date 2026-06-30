"""Google Tasks personal assistant: pushes new Google Tasks to Todoist."""

import json
import subprocess
import sys
from datetime import date
from pathlib import Path

STATE_FILE = Path(__file__).parent.parent / "state.json"
TASKLIST = "@default"  # "My Tasks" list ID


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
            subprocess.run(["gws", "auth", "login", "--services", "tasks"], check=True)
            result = _gws_tasks_list(params)
        else:
            raise
    return json.loads(result.stdout).get("items", [])


def send_to_todoist(title: str, due: str | None) -> None:
    due_date = due[:10] if due else date.today().isoformat()
    subprocess.run(["td", "task", "add", title, "--due", due_date], check=True)


def sync(tasklist: str = TASKLIST) -> None:
    seen = load_seen()
    synced = 0

    for task in fetch_tasks(tasklist):
        tid = task.get("id")
        title = (task.get("title") or "").strip()
        if not title or tid in seen:
            continue

        send_to_todoist(title, task.get("due"))
        seen.add(tid)
        save_seen(seen)
        synced += 1
        print(f"  [todoist] {title}")

    save_seen(seen)
    print(f"Synced {synced} new task(s).")


if __name__ == "__main__":
    sync(sys.argv[1] if len(sys.argv) > 1 else TASKLIST)
