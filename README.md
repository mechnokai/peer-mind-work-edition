# peer-mind-work-edition

`peer-mind-work-edition` packages the **peer-mind 2** living memory runtime and the OpenCode `peer-context` plugin for teams and individuals using **OneDrive** as the folder sync backend and **local-only git** (with no remote git repository).

## What It Includes

- **Living memory runtime (`runtime/`)**: Python context engine (`context_engine`), canonical Markdown/git adapter (`peermind_adapter`), and bounded JSON CLI (`peermind_runtime`). It handles per-turn active retrieval, deterministic post-turn memory extraction, atomic Markdown writes, revision history, and SQLite FTS5 indexing.
- **OpenCode plugin (`runtime/plugin/`)**: TypeScript `peer-context` plugin that hooks into OpenCode `context`, `title`, and session idle events to assemble active memory, split static/dynamic context, and trigger post-turn write-backs.
- **Starter memory template (`template-memory/`)**: Clean Markdown starter files and `.gitignore` ready to copy into your OneDrive memory folder.
- **Agent setup guide (`AGENTS.md`)**: Mandatory setup verification and discrepancy checks for AI agents assisting with configuration or troubleshooting.
- **Reference material (`handoff/`, `RESEARCH.md`)**: Architecture specifications, synthetic fixtures, and prior-art notes.

## Architecture for OneDrive + Local Git

- **Canonical memory (`memoryDir`)**: Stored as plain Markdown files inside a OneDrive-synced folder so your memories sync across your machines without needing a private git remote.
- **Local git history (`syncGit: true`, no `gitRemote`)**: The memory folder is initialized as a local git repository (`git init -b main`). When `gitRemote` is omitted in `opencode.json`, `peer-context` skips `git fetch` / `git pull` on turn start and passes `--git-local` to `post-turn` so updates are committed locally without attempting `git push`.
- **Derived SQLite index (`indexDb`)**: Stored **outside** OneDrive in a local machine directory (for example `~/.local/share/peer-mind/index.sqlite` on macOS/Linux or `%LOCALAPPDATA%\peer-mind\index.sqlite` on Windows). Never put `index.sqlite` inside OneDrive, because OneDrive syncing SQLite WAL, SHM, and lock files across machines causes database corruption and sync conflicts.

## Setup Instructions

### 1. Clone and Build the Runtime and Plugin

#### macOS / Linux

```bash
git clone https://github.com/mechnokai/peer-mind-work-edition.git
cd peer-mind-work-edition/runtime

python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .

cd plugin
npm install
npm run build
```

#### Windows (PowerShell)

```powershell
git clone https://github.com/mechnokai/peer-mind-work-edition.git
cd peer-mind-work-edition\runtime

python -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -e .

cd plugin
npm install
npm run build
```

### 2. Initialize Your OneDrive Memory Folder (Local Git, No Remote)

Copy `template-memory/` to a folder inside your OneDrive directory, then initialize local git there.

#### macOS / Linux

```bash
# Adjust the OneDrive path if your organization uses a named OneDrive folder
MEMORY_DIR="$HOME/Library/CloudStorage/OneDrive-Personal/peer-mind"
mkdir -p "$MEMORY_DIR"
cp -R template-memory/. "$MEMORY_DIR/"

git -C "$MEMORY_DIR" init -b main
git -C "$MEMORY_DIR" config user.name "PeerMind"
git -C "$MEMORY_DIR" config user.email "peermind@local"
git -C "$MEMORY_DIR" add .
git -C "$MEMORY_DIR" commit -m "chore: initialize starter memory"

# Create the local directory for indexDb OUTSIDE OneDrive
mkdir -p "$HOME/.local/share/peer-mind"
```

#### Windows (PowerShell)

```powershell
$MemoryDir = "$env:OneDrive\peer-mind"
New-Item -ItemType Directory -Force -Path $MemoryDir | Out-Null
Copy-Item -Recurse -Force template-memory\* $MemoryDir\
Copy-Item -Force template-memory\.gitignore $MemoryDir\.gitignore

git -C $MemoryDir init -b main
git -C $MemoryDir config user.name "PeerMind"
git -C $MemoryDir config user.email "peermind@local"
git -C $MemoryDir add .
git -C $MemoryDir commit -m "chore: initialize starter memory"

# Create the local directory for indexDb OUTSIDE OneDrive
New-Item -ItemType Directory -Force -Path "$env:LOCALAPPDATA\peer-mind" | Out-Null
```

### 3. Configure `opencode.json`

Add the `peer-context` plugin, `agent.peer` model, and `peerContext` configuration block to your `opencode.json`. By default, `peer-mind-work-edition` uses `github-copilot/gemini-4-hydrogen` as the `peer` model and `gpt-6-luna` via GitHub Copilot (`https://api.githubcopilot.com`, `GITHUB_COPILOT_TOKEN`) as the post-conversation extraction model. When `GITHUB_COPILOT_TOKEN` is unset, `post-turn` automatically reads the active `github-copilot` credential from OpenCode's `opencode.db` or `auth.json` and exchanges it for a Copilot API token if needed. Notice that `gitRemote` is omitted so `peer-context` runs in local-only git mode, and `indexDb` points outside OneDrive.

#### macOS / Linux example

```json
{
  "plugin": [
    "/path/to/peer-mind-work-edition/runtime/plugin"
  ],
  "agent": {
    "peer": {
      "model": "github-copilot/gemini-4-hydrogen"
    }
  },
  "peerContext": {
    "memoryDir": "/Users/YOUR_USER/Library/CloudStorage/OneDrive-Personal/peer-mind",
    "indexDb": "/Users/YOUR_USER/.local/share/peer-mind/index.sqlite",
    "pythonBin": "/path/to/peer-mind-work-edition/runtime/.venv/bin/python",
    "pythonPath": "/path/to/peer-mind-work-edition/runtime",
    "agent": "peer",
    "syncGit": true,
    "enablePostTurn": true,
    "gitAuthorName": "PeerMind",
    "gitAuthorEmail": "peermind@local",
    "extractorBaseUrl": "https://api.githubcopilot.com",
    "extractorModel": "gpt-6-luna",
    "extractorApiKeyEnv": "GITHUB_COPILOT_TOKEN"
  }
}
```

#### Windows example

```json
{
  "plugin": [
    "C:\\path\\to\\peer-mind-work-edition\\runtime\\plugin"
  ],
  "agent": {
    "peer": {
      "model": "github-copilot/gemini-4-hydrogen"
    }
  },
  "peerContext": {
    "memoryDir": "C:\\Users\\YOUR_USER\\OneDrive\\peer-mind",
    "indexDb": "C:\\Users\\YOUR_USER\\AppData\\Local\\peer-mind\\index.sqlite",
    "pythonBin": "C:\\path\\to\\peer-mind-work-edition\\runtime\\.venv\\Scripts\\python.exe",
    "pythonPath": "C:\\path\\to\\peer-mind-work-edition\\runtime",
    "agent": "peer",
    "syncGit": true,
    "enablePostTurn": true,
    "gitAuthorName": "PeerMind",
    "gitAuthorEmail": "peermind@local",
    "extractorBaseUrl": "https://api.githubcopilot.com",
    "extractorModel": "gpt-6-luna",
    "extractorApiKeyEnv": "GITHUB_COPILOT_TOKEN"
  }
}
```

### 4. Verify the Setup

Run a quick reindex and assembly check against your memory folder and local `indexDb`:

```bash
cd peer-mind-work-edition/runtime
PYTHONPATH=. .venv/bin/python -m peermind_runtime.cli reindex \
  --memory-dir "$MEMORY_DIR" \
  --index-db "$HOME/.local/share/peer-mind/index.sqlite"

PYTHONPATH=. .venv/bin/python -m peermind_runtime.cli assemble \
  --memory-dir "$MEMORY_DIR" \
  --index-db "$HOME/.local/share/peer-mind/index.sqlite" \
  --session-id setup-check \
  --turn-id turn-1 \
  --prompt "What is our memory sync architecture?"
```

Verify that:
- `index.sqlite` exists in your local directory outside OneDrive, and no `*.sqlite*` or `.cache/` files exist inside `$MEMORY_DIR`.
- `git -C "$MEMORY_DIR" status` reports a clean working tree on branch `main`.
- `opencode.json` omits `gitRemote`.

See [AGENTS.md](AGENTS.md) for the full Setup Verification & Discrepancy Check checklist.

## Running Tests and Builds

### Python runtime tests

```bash
cd runtime
.venv/bin/python -m pytest
```

### Plugin tests and build

```bash
cd runtime/plugin
npm install
npm test
npm run build
```
