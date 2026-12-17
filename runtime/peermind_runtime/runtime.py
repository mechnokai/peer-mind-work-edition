"""High-level PeerMind runtime wiring the generic context engine to Markdown stores."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from context_engine.compiler import ContextCompiler
from context_engine.index import ContextIndex
from context_engine.interfaces import GitSyncAdapter
from context_engine.models import (
    ContextSnapshot,
    MemoryCandidate,
    MemoryRecord,
    PolicyConfig,
    RecordRevision,
    WriteBackResult,
)
from context_engine.writeback import DryRunGitSync, WriteBackPipeline
from peermind_adapter.markdown_store import PeerMindMarkdownStore
from peermind_adapter.reference_store import ReferenceCardStore


def generate_deterministic_title(prompt: str, max_length: int = 56) -> str:
    """Generate a clean, deterministic session title with zero LLM inference."""
    cleaned = re.sub(r"\s+", " ", (prompt or "").strip())
    if not cleaned:
        return "Untitled Peer Session"

    # Strip common conversational lead-ins
    cleaned = re.sub(
        r"^(?:hey|hi|hello|can we|could we|please|tell me|what is|what are|which|how do i|let'?s)\s+",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    cleaned = cleaned.rstrip("?!.,;:")
    if not cleaned:
        return "Untitled Peer Session"

    if len(cleaned) > max_length:
        truncated = cleaned[: max_length - 3].rsplit(" ", 1)[0].strip()
        cleaned = (truncated or cleaned[: max_length - 3]).rstrip(".,;:-") + "..."

    return cleaned[0].upper() + cleaned[1:]


class PeerMindRuntime:
    """Facade combining ContextIndex, PeerMindMarkdownStore, optional ReferenceCardStore, Compiler, and WriteBack."""

    def __init__(
        self,
        memory_dir: str | Path,
        index_db: str | Path = ":memory:",
        reference_dir: str | Path | None = None,
        git_sync: GitSyncAdapter | None = None,
        auto_sync: bool = True,
        require_persistent_index: bool = False,
    ) -> None:
        if require_persistent_index and str(index_db) == ":memory:":
            raise ValueError("Production PeerMind integration requires a persistent --index-db path")
        self.memory_store = PeerMindMarkdownStore(root_dir=memory_dir, store_name="peermind")
        self.reference_store = (
            ReferenceCardStore(root_dir=reference_dir, store_name="reference")
            if reference_dir is not None and Path(reference_dir).exists()
            else None
        )
        self.index = ContextIndex(db_path=index_db)
        self.compiler = ContextCompiler(
            index=self.index,
            memory_store_name="peermind",
            reference_store_name="reference",
        )
        self.writeback = WriteBackPipeline(
            store=self.memory_store,
            index=self.index,
            git_sync=git_sync or DryRunGitSync(),
        )
        if auto_sync:
            self.reindex()

    def close(self) -> None:
        self.index.close()

    def reindex(self) -> dict[str, int]:
        mem_records = self.memory_store.load_records()
        mem_count = self.index.sync_store_records("peermind", mem_records, change_reason="reindex")
        ref_count = 0
        if self.reference_store is not None:
            ref_records = self.reference_store.load_records()
            ref_count = self.index.sync_store_records(
                "reference", ref_records, change_reason="reindex"
            )
        return {"peermind": mem_count, "reference": ref_count}

    def assemble_turn(
        self,
        session_id: str,
        turn_id: str,
        user_prompt: str,
        config: PolicyConfig | None = None,
        working_note: str | None = None,
    ) -> ContextSnapshot:
        return self.compiler.assemble(
            session_id=session_id,
            turn_id=turn_id,
            user_prompt=user_prompt,
            config=config,
            working_note=working_note,
            include_reference_store=self.reference_store is not None,
        )

    def apply_writeback(
        self,
        candidate: MemoryCandidate,
        session_id: str | None = None,
    ) -> WriteBackResult:
        return self.writeback.apply(candidate, session_id=session_id)

    def inspect_history(self, record_id: str | None = None) -> dict[str, Any]:
        if record_id:
            revs: list[RecordRevision] = self.index.list_revisions(record_id)
            rec = self.index.get_record(record_id)
            return {
                "record": rec.to_dict() if rec else None,
                "revisions": [r.to_dict() for r in revs],
            }
        superseded: list[MemoryRecord] = self.index.list_superseded_records(store="peermind")
        return {
            "superseded_records": [r.to_dict() for r in superseded],
        }

    def restore_revision(self, record_id: str, revision_id: str) -> MemoryRecord:
        return self.writeback.restore_revision(record_id=record_id, revision_id=revision_id)
