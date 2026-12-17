"""Optional manifest.yaml loader and updater for PeerMind Markdown stores."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any
import os
import tempfile

import yaml


def _format_manifest_time(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


@dataclass
class FilePolicy:
    scope: str = "general"
    enabled: bool = True
    fixed_core: bool = False
    restricted: bool = False
    open_triggers: list[str] = field(default_factory=list)
    open_patterns: list[str] = field(default_factory=list)
    gate_id: str | None = None
    sensitivity: str = "standard"
    triggers: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    fixed_core_latest_date: bool = False
    protected_markers: list[str] = field(default_factory=list)


@dataclass
class SectionOverride:
    superseded_by: str | None = None
    supersedes: list[str] = field(default_factory=list)
    current: bool | None = None
    scope: str | None = None
    fixed_core: bool | None = None
    restricted: bool | None = None
    open_triggers: list[str] = field(default_factory=list)
    open_patterns: list[str] = field(default_factory=list)
    gate_id: str | None = None
    triggers: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    valid_from: str | None = None
    valid_to: str | None = None
    sensitivity: str | None = None


@dataclass
class PeerMindManifest:
    version: int = 1
    files: dict[str, FilePolicy] = field(default_factory=dict)
    sections: dict[str, SectionOverride] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "PeerMindManifest":
        if not path.exists():
            return cls()
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ValueError(f"Manifest {path} must be a YAML mapping")

        files: dict[str, FilePolicy] = {}
        for fname, fdata in (raw.get("files") or {}).items():
            if not isinstance(fdata, dict):
                raise ValueError(f"Manifest file policy for {fname!r} must be a mapping")
            restricted = bool(fdata.get("restricted", False))
            files[str(fname)] = FilePolicy(
                scope=str(fdata.get("scope", "general")),
                enabled=bool(fdata.get("enabled", True)),
                fixed_core=bool(fdata.get("fixed_core", False)),
                restricted=restricted,
                open_triggers=[str(t) for t in (fdata.get("open_triggers") or [])],
                open_patterns=[str(t) for t in (fdata.get("open_patterns") or [])],
                gate_id=str(fdata["gate_id"]) if fdata.get("gate_id") else None,
                sensitivity=str(
                    fdata.get("sensitivity", "restricted" if restricted else "standard")
                ),
                triggers=[str(t) for t in (fdata.get("triggers") or [])],
                tags=[str(t) for t in (fdata.get("tags") or [])],
                fixed_core_latest_date=bool(fdata.get("fixed_core_latest_date", False)),
                protected_markers=[str(t) for t in (fdata.get("protected_markers") or [])],
            )

        sections: dict[str, SectionOverride] = {}
        for sid, sdata in (raw.get("sections") or {}).items():
            if not isinstance(sdata, dict):
                raise ValueError(f"Manifest section override for {sid!r} must be a mapping")
            sup_raw = sdata.get("supersedes") or []
            if isinstance(sup_raw, str):
                sup_raw = [sup_raw]
            sections[str(sid)] = SectionOverride(
                superseded_by=str(sdata["superseded_by"]) if sdata.get("superseded_by") else None,
                supersedes=[str(x) for x in sup_raw],
                current=sdata.get("current"),
                scope=str(sdata["scope"]) if sdata.get("scope") else None,
                fixed_core=sdata.get("fixed_core"),
                restricted=sdata.get("restricted"),
                open_triggers=[str(t) for t in (sdata.get("open_triggers") or [])],
                open_patterns=[str(t) for t in (sdata.get("open_patterns") or [])],
                gate_id=str(sdata["gate_id"]) if sdata.get("gate_id") else None,
                triggers=[str(t) for t in (sdata.get("triggers") or [])],
                tags=[str(t) for t in (sdata.get("tags") or [])],
                valid_from=_format_manifest_time(sdata.get("valid_from")),
                valid_to=_format_manifest_time(sdata.get("valid_to")),
                sensitivity=str(sdata["sensitivity"]) if sdata.get("sensitivity") else None,
            )

        return cls(
            version=int(raw.get("version", 1)),
            files=files,
            sections=sections,
        )

    def save(self, path: Path) -> None:
        doc: dict[str, Any] = {"version": self.version, "files": {}, "sections": {}}
        for fname, fp in self.files.items():
            entry: dict[str, Any] = {"scope": fp.scope}
            if not fp.enabled:
                entry["enabled"] = False
            if fp.fixed_core:
                entry["fixed_core"] = True
            if fp.restricted:
                entry["restricted"] = True
            if fp.open_triggers:
                entry["open_triggers"] = list(fp.open_triggers)
            if fp.open_patterns:
                entry["open_patterns"] = list(fp.open_patterns)
            if fp.gate_id:
                entry["gate_id"] = fp.gate_id
            if fp.triggers:
                entry["triggers"] = list(fp.triggers)
            if fp.tags:
                entry["tags"] = list(fp.tags)
            if fp.fixed_core_latest_date:
                entry["fixed_core_latest_date"] = True
            if fp.protected_markers:
                entry["protected_markers"] = list(fp.protected_markers)
            doc["files"][fname] = entry

        for sid, so in self.sections.items():
            entry = {}
            if so.superseded_by:
                entry["superseded_by"] = so.superseded_by
            if so.supersedes:
                entry["supersedes"] = list(so.supersedes)
            if so.current is not None:
                entry["current"] = so.current
            if so.scope:
                entry["scope"] = so.scope
            if so.fixed_core is not None:
                entry["fixed_core"] = so.fixed_core
            if so.restricted is not None:
                entry["restricted"] = so.restricted
            if so.open_triggers:
                entry["open_triggers"] = list(so.open_triggers)
            if so.open_patterns:
                entry["open_patterns"] = list(so.open_patterns)
            if so.gate_id:
                entry["gate_id"] = so.gate_id
            if so.triggers:
                entry["triggers"] = list(so.triggers)
            if so.tags:
                entry["tags"] = list(so.tags)
            if so.valid_from:
                entry["valid_from"] = so.valid_from
            if so.valid_to:
                entry["valid_to"] = so.valid_to
            if so.sensitivity:
                entry["sensitivity"] = so.sensitivity
            doc["sections"][sid] = entry

        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(yaml.safe_dump(doc, sort_keys=False))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, path)
        finally:
            if os.path.exists(name):
                os.unlink(name)
