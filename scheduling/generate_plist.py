import sys
from pathlib import Path

project_root = Path(__file__).resolve().parent.parent
run_sh_path = project_root / "run.sh"
logs_dir = project_root / "logs"

plist_template = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.user.google-tasks-assistant</string>

    <key>ProgramArguments</key>
    <array>
        <string>{run_sh_path}</string>
    </array>

    <key>RunAtLoad</key>
    <true/>

    <key>StandardOutPath</key>
    <string>{logs_dir}/launchd-out.log</string>
    <key>StandardErrorPath</key>
    <string>{logs_dir}/launchd-err.log</string>

    <key>StartCalendarInterval</key>
    <array>
{{intervals}}    </array>
</dict>
</plist>
"""

interval_template = """        <dict>
            <key>Weekday</key>
            <integer>{weekday}</integer>
            <key>Hour</key>
            <integer>{hour}</integer>
            <key>Minute</key>
            <integer>{minute}</integer>
        </dict>"""

intervals = []
# Weekdays 1-5 (Mon-Fri)
# Business hours 9 AM to 5 PM
# Every 20 minutes (0, 20, 40)
# Note: 9:00 AM to 5:00 PM means hours 9, 10, 11, 12, 13, 14, 15, 16 (at 0, 20, 40 mins) and hour 17 (at 0 mins)
for weekday in range(1, 6):
    for hour in range(9, 17):  # 9, 10, 11, 12, 13, 14, 15, 16
        for minute in (0, 20, 40):
            intervals.append(interval_template.format(weekday=weekday, hour=hour, minute=minute))
    # Add exactly 17:00 (5:00 PM)
    intervals.append(interval_template.format(weekday=weekday, hour=17, minute=0))

formatted_intervals = "\n".join(intervals)
plist_content = plist_template.format(intervals=formatted_intervals + "\n")

dest_path = Path.home() / "Library/LaunchAgents/com.user.google-tasks-assistant.plist"
try:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_text(plist_content, encoding="utf-8")
    print(f"Successfully generated plist at {dest_path}")
except Exception as e:
    sys.exit(f"Failed to generate plist: {e}")

