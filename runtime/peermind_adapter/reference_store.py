"""Read-only reference-card store adapter (Section 4 of active per-turn assembly)."""

from __future__ import annotations

from pathlib import Path

from context_engine.models import MemoryCandidate, MemoryRecord
from peermind_adapter.markdown_store import PeerMindMarkdownStore


class ReferenceCardStore(PeerMindMarkdownStore):
    """Strictly read-only Markdown store for optional reference-card records."""

    def __init__(
        self,
        root_dir: str | Path,
        store_name: str = "reference",
        namespace: str = "reference",
    ) -> None:
        super().__init__(
            root_dir=root_dir,
            store_name=store_name,
            namespace=namespace,
            read_only=True,
            recursive=True,
        )

    def load_records(self) -> list[MemoryRecord]:
        records = super().load_records()
        for rec in records:
            rec.fixed_core = False
            rec.restricted = False
            rec.sensitivity = "reference"
            rec.scope = "reference"
        return records

    def apply_candidate(self, candidate: MemoryCandidate) -> MemoryRecord:
        raise PermissionError("ReferenceCardStore is strictly read-only")
