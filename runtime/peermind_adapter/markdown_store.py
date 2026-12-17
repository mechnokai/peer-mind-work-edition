"""Canonical Markdown store with staged, policy-checked write-back."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import tempfile

from context_engine.models import MemoryCandidate, MemoryRecord, content_hash, utc_now_iso
from peermind_adapter.manifest import FilePolicy, PeerMindManifest, SectionOverride

SUPERSEDED_RE = re.compile(r"^\*\*Status:\*\*\s*Superseded by\s+(.+?)\.?\s*$", re.I | re.M)
SUPERSEDES_RE = re.compile(r"^\*\*Supersedes:\*\*\s*(.+?)\.?\s*$", re.I | re.M)

@dataclass
class _ParsedSection:
    heading: str
    body: str
    level: int
    parent_heading: str | None = None
    @property
    def record_heading(self) -> str:
        return f"{self.parent_heading} > {self.heading}" if self.parent_heading else self.heading

def _parse_markdown_hierarchy(text: str) -> tuple[str, list[_ParsedSection]]:
    title, result, current, lines, parent = "", [], None, [], None
    for line in text.splitlines():
        if line.startswith("# ") and not title:
            title = line[2:].strip(); continue
        m = re.match(r"^(##|###)\s+(.+?)\s*$", line)
        if m:
            if current is not None:
                current.body = "\n".join(lines).strip(); result.append(current)
            level, heading = len(m.group(1)), m.group(2).strip()
            if level == 2: parent = heading
            current = _ParsedSection(heading, "", level, parent if level == 3 else None); lines = []
        elif current is not None: lines.append(line)
    if current is not None:
        current.body = "\n".join(lines).strip(); result.append(current)
    elif text.strip() and not result: result.append(_ParsedSection(title or "Document", text.strip(), 2))
    return title, result

def parse_markdown_sections(text: str) -> tuple[str, list[tuple[str, str]]]:
    title, sections = _parse_markdown_hierarchy(text)
    return title, [(s.record_heading, s.body) for s in sections]

class PeerMindMarkdownStore:
    def __init__(self, root_dir: str | Path, store_name: str = "peermind", namespace: str = "personal", manifest_name: str = "manifest.yaml", read_only: bool = False, recursive: bool = False) -> None:
        self.root_dir, self.store_name, self.namespace = Path(root_dir).resolve(), store_name, namespace
        self.manifest_path, self.read_only, self.recursive = self.root_dir / manifest_name, read_only, recursive

    def _load_manifest(self) -> PeerMindManifest: return PeerMindManifest.load(self.manifest_path)
    def snapshot(self) -> dict[Path, bytes | None]:
        return {p: (p.read_bytes() if p.exists() else None) for p in [*self.root_dir.glob("*.md"), self.manifest_path]}
    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as f: f.write(data); f.flush(); os.fsync(f.fileno())
            os.replace(name, path)
        finally:
            if os.path.exists(name): os.unlink(name)
    def restore_snapshot(self, snapshot: dict[Path, bytes | None]) -> None:
        for path, data in snapshot.items():
            if data is None:
                if path.exists(): path.unlink()
            else: self._atomic_write(path, data)
    @staticmethod
    def _protected_blocks(text: str) -> list[str]:
        starts = list(re.finditer(r"<!--\s*PEERMIND-PROTECTED(?:[: ]([^>]*))?\s*-->", text, re.I))
        ends = list(re.finditer(r"<!--\s*/PEERMIND-PROTECTED\s*-->", text, re.I))
        if len(starts) != len(ends) or any(s.start() > e.start() for s, e in zip(starts, ends)):
            raise ValueError("unrecognized or damaged protected Markdown markers")
        return [text[s.start():e.end()] for s, e in zip(starts, ends)]
    @classmethod
    def _validate_protected(cls, old: str, new: str) -> None:
        if cls._protected_blocks(old) != cls._protected_blocks(new): raise ValueError("protected human-authored region would be changed")

    def load_records(self) -> list[MemoryRecord]:
        if not self.root_dir.exists(): raise FileNotFoundError(self.root_dir)
        manifest, records = self._load_manifest(), []
        paths = sorted(self.root_dir.rglob("*.md")) if self.recursive else sorted(self.root_dir.glob("*.md"))
        for path in paths:
            rel = path.relative_to(self.root_dir)
            rel_path = rel.as_posix()
            subdir_tags = list(rel.parts[:-1]) if (self.recursive and len(rel.parts) > 1) else []
            fp = manifest.files.get(rel_path) or manifest.files.get(path.name, FilePolicy(scope=path.stem))
            if not fp.enabled: continue
            title, sections = _parse_markdown_hierarchy(path.read_text(encoding="utf-8"))
            date_heads = [s.heading for s in sections if s.level == 2 and re.fullmatch(r"As of \d{4}-\d{2}-\d{2}", s.heading)]
            latest = max(date_heads) if date_heads else None
            for s in sections:
                if not s.body.strip(): continue
                rid = f"{rel_path}#{s.record_heading}"
                ov = manifest.sections.get(rid) or manifest.sections.get(f"{path.name}#{s.record_heading}", SectionOverride())
                parent = (manifest.sections.get(f"{rel_path}#{s.parent_heading}") or manifest.sections.get(f"{path.name}#{s.parent_heading}", SectionOverride())) if s.parent_heading else SectionOverride()
                m = SUPERSEDED_RE.search(s.body); by = ov.superseded_by or (m.group(1).strip() if m else None)
                m = SUPERSEDES_RE.search(s.body); inline = [m.group(1).strip()] if m else []
                scope = ov.scope or parent.scope or fp.scope
                restricted = ov.restricted if ov.restricted is not None else (parent.restricted if parent.restricted is not None else fp.restricted)
                core = ov.fixed_core if ov.fixed_core is not None else (parent.fixed_core if parent.fixed_core is not None else fp.fixed_core)
                if fp.fixed_core_latest_date: core = s.heading == latest or s.parent_heading == latest
                current = ov.current if ov.current is not None else parent.current
                if current is True: by = None
                supersedes = list(dict.fromkeys(parent.supersedes + ov.supersedes + inline))
                opens = list(dict.fromkeys(fp.open_triggers + parent.open_triggers + ov.open_triggers))
                patterns = list(dict.fromkeys(fp.open_patterns + parent.open_patterns + ov.open_patterns))
                gate = ov.gate_id or parent.gate_id or fp.gate_id or (rid if restricted else None)
                sensitivity = "restricted" if restricted else (ov.sensitivity or parent.sensitivity or fp.sensitivity)
                records.append(MemoryRecord(id=rid, store=self.store_name, namespace=self.namespace, title=s.heading, text=s.body, heading_path=f"{title} > {s.parent_heading} > {s.heading}" if title and s.parent_heading else (f"{title} > {s.heading}" if title else s.heading), source_path=rel_path, triggers=list(dict.fromkeys([s.heading, s.record_heading] + fp.triggers + parent.triggers + ov.triggers)), tags=list(dict.fromkeys([scope] + fp.tags + parent.tags + ov.tags + subdir_tags)), revision_id=f"rev-{content_hash(f'{rid}:{s.body}:{by}')}", valid_from=ov.valid_from, valid_to=ov.valid_to, superseded_by=by, supersedes=supersedes, sensitivity=sensitivity, scope=scope, fixed_core=core, restricted=restricted, open_triggers=opens, gate_id=gate, metadata={"doc_title": title, "open_patterns": patterns, "current": current}))
        return records

    def apply_candidate(self, candidate: MemoryCandidate) -> MemoryRecord:
        if self.read_only: raise PermissionError(f"Store {self.store_name!r} is read-only")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.md", candidate.target_file): raise ValueError("target_file must be a safe direct Markdown filename")
        if any(c in candidate.section_heading for c in "\r\n") or re.search(r"(^|\n)\s*#{1,6}\s+", candidate.section_heading): raise ValueError("invalid section_heading")
        if re.search(r"^\s*#{1,6}\s+", candidate.text, re.M): raise ValueError("body contains an unsafe Markdown heading")
        records = {r.id: r for r in self.load_records()}; rid = candidate.record_id(); target = records.get(rid)
        if candidate.operation == "create" and target: raise ValueError("create requires a nonexisting target")
        if candidate.operation == "update" and not target: raise ValueError("update requires an existing target")
        if candidate.operation == "update" and candidate.expected_revision and target.revision_id != candidate.expected_revision: raise ValueError("stale expected_revision")
        old = None
        if candidate.operation == "supersede":
            if not candidate.supersedes_id or candidate.supersedes_id == rid: raise ValueError("invalid supersession target")
            if target is not None and candidate.current is not True: raise ValueError("supersede requires a new current target")
            old = records.get(candidate.supersedes_id)
            if not old or old.store != self.store_name: raise ValueError("supersedes_id is not in this writable store")
            if old.superseded_by: raise ValueError("target is already superseded")
            if candidate.expected_revision and old.revision_id != candidate.expected_revision: raise ValueError("stale expected_revision")
            if candidate.supersedes_id in old.supersedes or candidate.supersedes_id in candidate.supersedes: raise ValueError("duplicate or cyclic supersession")
        snapshot = self.snapshot(); changed: dict[Path, str] = {}
        target_path = self.root_dir / candidate.target_file
        raw = target_path.read_text(encoding="utf-8") if target_path.exists() else f"# {target_path.stem.replace('-', ' ').title()}\n"
        self._protected_blocks(raw)
        title, sections = _parse_markdown_hierarchy(raw)
        body = candidate.text.strip()
        if candidate.operation == "supersede" and candidate.supersedes_id and "**Supersedes:**" not in body: body = f"**Supersedes:** {candidate.supersedes_id.split('#', 1)[-1]}\n\n{body}"
        if old and old.source_path == candidate.target_file:
            for section in sections:
                if section.record_heading == old.id.split("#", 1)[-1]:
                    section.body = f"**Status:** Superseded by {rid}.\n\n{section.body}"
        for section in sections:
            if section.record_heading == candidate.section_heading:
                section.body = body
        if not any(s.record_heading == candidate.section_heading for s in sections):
            if " > " in candidate.section_heading:
                parent_heading, child_heading = candidate.section_heading.rsplit(" > ", 1)
                sections.append(_ParsedSection(child_heading, body, 3, parent_heading))
            else:
                sections.append(_ParsedSection(candidate.section_heading, body, 2))
        output = self._render_markdown(title or target_path.stem.title(), sections)
        self._validate_protected(raw, output)
        changed[target_path] = output
        manifest = self._load_manifest()
        if candidate.target_file not in manifest.files: manifest.files[candidate.target_file] = FilePolicy(scope=candidate.scope, restricted=candidate.restricted, fixed_core=candidate.fixed_core, sensitivity=candidate.sensitivity or ("restricted" if candidate.restricted else "standard"))
        ov = manifest.sections.get(rid, SectionOverride()); ov.scope, ov.fixed_core, ov.restricted, ov.sensitivity, ov.gate_id, ov.current = candidate.scope, candidate.fixed_core, candidate.restricted, candidate.sensitivity, candidate.gate_id, (True if candidate.operation == "supersede" and candidate.current is None else candidate.current)
        ov.open_triggers, ov.open_patterns, ov.triggers, ov.tags = list(candidate.open_triggers), list(candidate.open_patterns), list(candidate.triggers), list(candidate.tags)
        ov.supersedes = list(dict.fromkeys(ov.supersedes + candidate.supersedes + ([candidate.supersedes_id] if candidate.supersedes_id else []))); manifest.sections[rid] = ov
        if old:
            o = manifest.sections.get(old.id, SectionOverride()); o.superseded_by, o.current = rid, False; manifest.sections[old.id] = o
            if old.source_path != candidate.target_file:
                op = self.root_dir / old.source_path
                ot, os_ = _parse_markdown_hierarchy(op.read_text(encoding="utf-8"))
                for section in os_:
                    if section.record_heading == old.id.split('#', 1)[-1]:
                        section.body = f"**Status:** Superseded by {rid}.\n\n{section.body}"
                changed[op] = self._render_markdown(ot or op.stem.title(), os_)
                self._validate_protected(op.read_text(encoding="utf-8"), changed[op])
        fd, name = tempfile.mkstemp(prefix=".manifest.", dir=str(self.root_dir)); os.close(fd)
        try:
            manifest.save(Path(name)); changed[self.manifest_path] = Path(name).read_text(encoding="utf-8")
            for path, text in changed.items(): self._atomic_write(path, text.encode("utf-8"))
        except Exception:
            self.restore_snapshot(snapshot); raise
        finally:
            if os.path.exists(name): os.unlink(name)
        rec = next((r for r in self.load_records() if r.id == rid), None)
        if rec is None: self.restore_snapshot(snapshot); raise RuntimeError(f"failed to parse {rid}")
        policy_ok = rec.scope == candidate.scope and rec.restricted == candidate.restricted and rec.fixed_core == candidate.fixed_core
        if not policy_ok: self.restore_snapshot(snapshot); raise ValueError("reparsed record did not preserve candidate policy")
        return rec

    @staticmethod
    def _render_markdown(title: str, sections: list[_ParsedSection]) -> str:
        lines = [f"# {title}"]
        active_parent = None
        for section in sections:
            if section.level == 3:
                if section.parent_heading != active_parent:
                    lines.append(f"## {section.parent_heading}\n")
                    active_parent = section.parent_heading
                lines.append(f"### {section.heading}\n\n{section.body.strip()}")
            else:
                lines.append(f"## {section.heading}\n\n{section.body.strip()}")
                active_parent = section.heading
        return "\n\n".join(lines) + "\n"
