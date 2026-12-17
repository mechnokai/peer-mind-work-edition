"""Atomic daily session-note writer for canonical PeerMind sessions/YYYY-MM-DD.md files."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import re
import tempfile


def _clean_line(text: str, *, max_len: int) -> str:
    cleaned = text.replace("\u2014", ", ").replace("\u2013", "-").replace("--", "-")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = cleaned.lstrip("#*- ").strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .,;:-") + "."
    return cleaned


class SessionNoteWriter:
    """Writes concise runtime-derived session notes into sessions/YYYY-MM-DD.md atomically."""

    def __init__(self, memory_dir: str | Path) -> None:
        self.memory_dir = Path(memory_dir).resolve()
        self.sessions_dir = self.memory_dir / "sessions"

    def snapshot_file(self, rel_path: str) -> dict[Path, bytes | None]:
        target = (self.memory_dir / rel_path).resolve()
        if target.parent != self.sessions_dir:
            raise ValueError("Session note target must reside directly inside sessions/")
        return {target: target.read_bytes() if target.exists() else None}

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def restore_snapshot(self, snapshot: dict[Path, bytes | None]) -> None:
        for path, data in snapshot.items():
            if data is None:
                if path.exists():
                    path.unlink()
            else:
                self._atomic_write(path, data)

    def append_note(
        self,
        *,
        heading: str,
        summary: str,
        date_str: str | None = None,
    ) -> tuple[str, bool, dict[Path, bytes | None]]:
        day = date_str or datetime.now().strftime("%Y-%m-%d")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ValueError(f"Invalid session note date: {day!r}")

        clean_heading = _clean_line(heading, max_len=100) or "Session Update"
        clean_summary = _clean_line(summary, max_len=420)
        if not clean_summary:
            raise ValueError("Session note summary cannot be empty")
        if re.search(r"^\s*#{1,6}\s+", clean_summary, re.M):
            raise ValueError("Session note summary cannot contain Markdown headings")

        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        rel_path = f"sessions/{day}.md"
        target = self.sessions_dir / f"{day}.md"
        snapshot = self.snapshot_file(rel_path)
        existing = target.read_text(encoding="utf-8") if target.exists() else f"# {day}\n"

        normalize = lambda value: re.sub(r"\s+", " ", value.strip().lower())
        normalized_bullet = normalize(f"- {clean_summary}")
        if any(normalize(line) == normalized_bullet for line in existing.splitlines()):
            return rel_path, False, snapshot

        section_header = f"## {clean_heading}"
        lines = existing.splitlines()
        new_bullet = f"- {clean_summary}"

        if any(line.strip() == section_header for line in lines):
            out_lines: list[str] = []
            in_target = False
            inserted = False
            for idx, line in enumerate(lines):
                if line.strip() == section_header:
                    in_target = True
                    out_lines.append(line)
                    continue
                if in_target and line.startswith("## "):
                    if out_lines and out_lines[-1].strip() != "":
                        out_lines.append("")
                    out_lines.append(new_bullet)
                    out_lines.append("")
                    in_target = False
                    inserted = True
                out_lines.append(line)
            if in_target and not inserted:
                if out_lines and out_lines[-1].strip() != "":
                    pass
                out_lines.append(new_bullet)
            rendered = "\n".join(out_lines).rstrip() + "\n"
        else:
            base = existing.rstrip()
            rendered = f"{base}\n\n{section_header}\n\n{new_bullet}\n"

        self._atomic_write(target, rendered.encode("utf-8"))
        return rel_path, True, snapshot
