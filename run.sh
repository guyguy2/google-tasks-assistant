#!/usr/bin/env sh
# Run the Google Tasks -> Todoist assistant via uv.
#
# Usage:
#   ./run.sh                 # sync the default "My Tasks" list
#   ./run.sh <TASKLIST_ID>   # sync a specific Google Tasks list
#
# Any arguments are forwarded to src/assistant.py.
set -eu

# Resolve the project root (directory containing this script) so it runs
# correctly from cron/launchd or any working directory.
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$SCRIPT_DIR"

exec uv run python src/assistant.py "$@"
