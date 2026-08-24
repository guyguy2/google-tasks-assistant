# Google Tasks Personal Assistant

A minimalist, zero-third-party-dependency personal automation assistant in pure Python. It polls **Google Tasks** (created via phone, voice typing, Android assistant, or web) and routes them into actionable workflows:

- 📋 **Todoist**: Syncs tasks with due dates, notes, and smart merging.
- 🤖 **Agent / Autonomous Automation**: Autonomously determines and executes AppleScripts, UI actions, or shell commands via headless Claude Code (`claude -p`).
- 💻 **Terminal / Shell**: Executes shell commands and appends stdout, stderr, and exit codes directly into the task description.
- 🛒 **Walmart Cart**: Automatically adds grocery items and quantities to your Walmart shopping cart via browser automation.
- 🧠 **Obsidian Vault Q&A**: Answers questions against your local Obsidian vault using headless Claude Code (`claude -p`).
- ℹ️ **Help Guide**: Generates an interactive route cheatsheet in the task notes when asked.

```mermaid
flowchart LR
    subgraph IN["📱 Voice / Mobile Input"]
        GT["Google Tasks"]
    end

    subgraph CORE["⚙️ assistant.py"]
        R["Intent Router"]
    end

    subgraph OUT["🚀 Automated Actions"]
        TD["📋 Todoist<br>Task Sync"]
        AG["🤖 Agent<br>Autonomous Actions"]
        SH["💻 Terminal<br>Shell Execution"]
        WM["🛒 Walmart<br>Cart Automation"]
        OB["🧠 Obsidian<br>Vault Q&A"]
        HP["ℹ️ Help<br>Cheatsheet"]
    end

    GT --> R
    R --> TD
    R --> AG
    R --> SH
    R --> WM
    R --> OB
    R --> HP
```

---

## ⚡ Routing & Triggers Cheatsheet

Routing is determined from the task title (evaluated in priority order):

| Route | Trigger Examples | Behavior |
| :--- | :--- | :--- |
| **Todoist Escape Hatch** | `Todoist: read Walmart report`<br>`Todoist: buy obsidian stone` | Forces the task to Todoist, stripping the `Todoist: ` prefix. |
| **Help Guide** | `help`<br>`what can I ask you` | Appends a full routing cheatsheet to the Google Task's notes. |
| **Agent / Automation** | `do: open Spotify and play jazz`<br>`agent: open Notes and create note`<br>`claude: export calendar`<br>`gemini: run report` | Autonomously determines the required AppleScripts, UI clicks, or shell commands and executes them directly via headless `claude -p`. Appends the result summary to the task notes. Prompts can also go in the task notes with bare title (`Agent`, `Do`). |
| **Terminal / Shell** | `terminal. run ls -l`<br>`sh: git status`<br>`run: uv run pytest`<br>`terminal: uptime`<br>`cmd: df -h` | Runs the command in a shell subprocess. Captures stdout, stderr, and return code and appends them to the task description. If the title is bare (`Terminal`, `sh`), the command is read from the task notes. |
| **Walmart Cart** | `walmart: milk, 2 yogurts`<br>`buy bananas at walmart`<br>`add eggs and bread to cart` | Parses items and quantities (up to 5 per item) and adds them directly to your online Walmart cart. Notes are updated if an item is out of stock. |
| **Obsidian Vault Q&A** | `obsidian: summarize project X`<br>`ask obsidian: what did I write about taxes?` | Answers the question using local Obsidian vault notes via headless `claude -p` and saves the answer into the task notes. |
| **Todoist (Default)** | `Call doctor tomorrow`<br>`Review PR #42` | Creates or updates a task in Todoist with matching title, due date, and notes. Merges into existing tasks without creating duplicates. |

---

## 🚀 Key Features & Architecture

- **Pure Python Standard Library**: Zero third-party dependencies (`dependencies = []`).
- **Atomic State & Deduplication**: Synced task IDs are saved atomically to `state.json` after every successful push, preventing duplicate actions across crashes or retries. Automatically prunes records older than 30 days.
- **Single-Instance Run Lock**: Bounded by an `fcntl.flock` lock (`assistant.lock`). Prevents concurrent runs from clobbering state while cleanly handling macOS system sleep.
- **Task List Pagination**: Fully paginates Google Tasks using `gws` page tokens (`maxResults=100`) to process lists of any size.
- **Fail-Fast Auth Recovery**: If Google Workspace credentials expire, runs exit cleanly (without hanging unattended) and annotate the task title with `- gws auth needed`.
- **Visible Done Renaming**: Completed tasks are appended with ` DONE` in Google Tasks for clear status visibility on your mobile device.

---

## 🛠️ Prerequisites & Dependencies

Ensure the following tools are installed and available on your `$PATH`:

1. **Python 3.13+** with [`uv`](https://github.com/astral-sh/uv)
2. **[Google Workspace CLI (`gws`)](https://github.com/google/workspace-cli)** — Authenticated for Google Tasks:
   ```sh
   gws auth login --services tasks
   ```
3. **[Todoist CLI (`td`)](https://github.com/sachaos/todoist)** — Configured and authenticated with your Todoist account.
4. **`osascript` (macOS)** — Drives Google Chrome for Walmart cart automation (requires Chrome logged into walmart.com).
5. **[Claude Code CLI (`claude`)](https://docs.anthropic.com/en/docs/agents-and-tools/claude-code)** — Authenticated via Claude subscription/OAuth for Obsidian vault queries.

---

## 📥 Installation & Setup

1. **Clone the repository**:
   ```sh
   git clone https://github.com/<your-username>/google-tasks-assistant.git
   cd google-tasks-assistant
   ```

2. **Initialize Python environment**:
   ```sh
   uv sync
   ```

3. **Verify Google Tasks list IDs**:
   ```sh
   gws tasks tasklists list --format json
   ```

---

## 💻 Usage

### Run Manually

Sync the default **"My Tasks"** list:
```sh
./run.sh
```

Sync a specific task list by ID:
```sh
./run.sh <TASKLIST_ID>
```

Show usage and help:
```sh
./run.sh --help
```

---

## ⏰ Automated Scheduling

### Option 1: macOS `launchd` (Recommended)

Generate and install a `launchd` plist to run the sync every 20 minutes during business hours (Monday–Friday, 9:00 AM – 5:00 PM):

```sh
uv run python scheduling/generate_plist.py
launchctl load ~/Library/LaunchAgents/com.guy.gtasks-todoist.plist
```

Check launchd logs under `logs/launchd-out.log` and `logs/launchd-err.log`.

### Option 2: Cron

Add an entry using `crontab -e`:

```cron
*/20 9-17 * * 1-5 /path/to/google-tasks-assistant/run.sh >/dev/null 2>&1
```

---

## 🧪 Running Tests

Execute the comprehensive mock-based test suite:

```sh
uv run python -m unittest tests/test_assistant.py
```

---

## 📁 Repository Structure

```
├── CLAUDE.md                   # Development guide and architectural invariants
├── TODO.md                     # Status snapshot and open follow-up backlog
├── pyproject.toml              # Project metadata (Python >=3.13, zero dependencies)
├── run.sh                      # Shell wrapper resolving paths and executing assistant via uv
├── src/
│   └── assistant.py            # Core personal assistant script
├── scheduling/
│   ├── generate_plist.py       # Helper to generate macOS launchd configuration
│   ├── com.guy.gtasks-todoist.plist.example
│   └── cron.example
├── tests/
│   └── test_assistant.py       # Comprehensive unit test suite (125+ tests)
└── logs/                       # Daily runtime logs (gitignored)
```

---

## 📄 License

MIT License. Feel free to modify and adapt for your personal workflows.
