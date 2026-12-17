# AGENTS.md

Guidelines for AI coding assistants and agents working in `peer-mind-work-edition` or helping users set up and troubleshoot the `peer-context` OpenCode plugin and living memory runtime.

## Setup Verification & Discrepancy Check

Whenever an agent is helping a user set up, configure, or troubleshoot `peer-mind-work-edition`, run these mandatory checks before making changes or declaring setup complete:

1. **Verify `peerContext.indexDb` is outside OneDrive**:
   - Inspect `opencode.json` and check `peerContext.indexDb`.
   - Confirm `indexDb` points to a local, non-synced path outside the OneDrive-synced `memoryDir` (for example `~/.local/share/peer-mind/index.sqlite` on macOS/Linux or `%LOCALAPPDATA%/peer-mind/index.sqlite` on Windows).
   - Never store `index.sqlite` inside OneDrive. OneDrive syncing SQLite WAL, SHM, and lock files across machines causes database corruption and sync conflicts.

2. **Check `memoryDir` for stray SQLite or cache artifacts**:
   - Inspect `memoryDir` for any `*.sqlite`, `*.sqlite-wal`, `*.sqlite-shm`, or `.cache/` files or directories.
   - If any are found inside the OneDrive-synced `memoryDir`, warn the user immediately, update `peerContext.indexDb` in `opencode.json` to a local path outside OneDrive, and move or remove the stray database/cache files from `memoryDir` after ensuring the canonical Markdown files are intact (the runtime can rebuild `index.sqlite` from Markdown at any time).

3. **Verify local git initialization and `.gitignore` in `memoryDir`**:
   - Confirm `memoryDir` is initialized as a local git repository (`git init -b main` or `git -C <memoryDir> rev-parse --is-inside-work-tree`).
   - Confirm `memoryDir/.gitignore` exists and excludes at least:
     - `.cache/`
     - `*.sqlite*`
     - `.DS_Store`
     - `Thumbs.db`

4. **Verify `gitRemote` is omitted for OneDrive sync**:
   - Confirm `peerContext.gitRemote` is omitted (or unset) in `opencode.json` when using OneDrive as the sync backend with `syncGit: true`.
   - With `syncGit: true` and no `gitRemote`, `peer-context` skips `git fetch` / `git pull` on turn start and passes `--git-local` to `post-turn` so memory updates are committed locally without failing on missing git remotes.

5. **Verify default GitHub Copilot models**:
   - Confirm the `peer` agent model in `opencode.json` defaults to `github-copilot/gemini-4-hydrogen`.
   - Confirm post-conversation extraction uses `gpt-6-luna` via GitHub Copilot (`extractorBaseUrl: "https://api.githubcopilot.com"`, `extractorModel: "gpt-6-luna"`, `extractorApiKeyEnv: "GITHUB_COPILOT_TOKEN"`).
   - When `GITHUB_COPILOT_TOKEN` is not set in the environment, `post-turn` resolves the `github-copilot` credential from OpenCode's `opencode.db` or `auth.json`.

## Repository Conventions

- Canonical memory lives in plain Markdown files (`# Title`, `## Section`) inside `memoryDir`. SQLite (`indexDb`) is strictly a derived search and revision index.
- Never commit private memory files, API keys, or local `.sqlite` databases to this repository.
- Run Python tests from `runtime/` with `pytest` and plugin tests/build from `runtime/plugin/` with `npm test` and `npm run build`.
