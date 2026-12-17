# Decisions

## Memory Sync Architecture
<!-- scope: decisions, triggers: onedrive, sqlite, git, sync -->
- Store canonical Markdown memory files in OneDrive and track revisions with local-only git (`syncGit: true`, no `gitRemote`).
- Keep the derived SQLite index (`indexDb`) outside OneDrive in a local directory to prevent WAL/SHM sync corruption.
