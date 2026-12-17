"""Core data models for the generic living-context engine."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
import hashlib
from typing import Any

from context_engine.tokenizer import estimate_tokens

STOPWORDS: frozenset[str] = frozenset({
    "about", "actually", "after", "again", "all", "also", "and", "any",
    "anyone", "anything", "are", "asking", "basically", "been", "before",
    "being", "between", "but", "can", "could", "curious", "did", "does",
    "doing", "everyone", "everything", "feel", "feeling", "for", "from",
    "getting", "going", "good", "great", "guess", "had", "has", "have",
    "having", "hello", "her", "here", "hey", "him", "his", "how", "info",
    "information", "into", "its", "just", "kind", "know", "knowing", "let",
    "like", "literally", "looking", "make", "matter", "may", "maybe",
    "mean", "more", "most", "much", "need", "not", "nothing", "now", "okay",
    "only", "other", "our", "out", "over", "please", "pretty", "probably",
    "really", "right", "said", "same", "saying", "see", "seeing", "she",
    "should", "some", "someone", "something", "sort", "still", "stuff",
    "such", "sure", "talk", "talking", "tell", "telling", "than", "thank",
    "thanks", "that", "the", "their", "them", "then", "there", "these",
    "they", "thing", "things", "think", "thinking", "this", "those", "today",
    "tomorrow", "too", "trying", "use", "very", "want", "was", "week",
    "well", "were", "what", "when", "where", "which", "while", "who", "why",
    "will", "with", "would", "yeah", "yesterday", "you", "your",
})


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


@dataclass
class MemoryRecord:
    """Canonical representation of a memory or reference record."""

    id: str
    store: str
    namespace: str
    title: str
    text: str
    heading_path: str = ""
    source_path: str = ""
    triggers: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    revision_id: str = ""
    valid_from: str | None = None
    valid_to: str | None = None
    superseded_by: str | None = None
    supersedes: list[str] = field(default_factory=list)
    sensitivity: str = "standard"  # "standard" | "restricted" | "reference"
    scope: str = "general"
    fixed_core: bool = False
    restricted: bool = False
    open_triggers: list[str] = field(default_factory=list)
    gate_id: str | None = None
    token_estimate: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.token_estimate <= 0:
            self.token_estimate = estimate_tokens(self.formatted_body())
        if not self.revision_id:
            self.revision_id = f"rev-{content_hash(f'{self.id}:{self.title}:{self.text}:{self.superseded_by}')}"
        if self.restricted and self.sensitivity == "standard":
            self.sensitivity = "restricted"

    def formatted_body(self) -> str:
        header = f"[{self.scope}: {self.title}]"
        if self.source_path:
            header = f"[{self.scope}: {self.title} | {self.source_path}]"
        return f"{header}\n{self.text.strip()}"

    def is_superseded(self, now_iso: str | None = None) -> bool:
        if self.superseded_by:
            return True
        if self.valid_to:
            ref = now_iso or utc_now_iso()
            return self.valid_to <= ref
        return False

    def is_current(self, now_iso: str | None = None) -> bool:
        ref = now_iso or utc_now_iso()
        if self.valid_from and self.valid_from > ref:
            return False
        return not self.is_superseded(ref)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RecordRevision:
    """Append-only historical revision snapshot of a MemoryRecord."""

    revision_id: str
    record_id: str
    store: str
    namespace: str
    title: str
    text: str
    heading_path: str
    source_path: str
    triggers: list[str]
    tags: list[str]
    superseded_by: str | None
    supersedes: list[str]
    sensitivity: str
    scope: str
    fixed_core: bool
    restricted: bool
    open_triggers: list[str]
    gate_id: str | None = None
    created_at: str = field(default_factory=utc_now_iso)
    change_reason: str = "index_sync"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GateState:
    """Tracks an opened restricted-topic gate within a session."""

    gate_id: str
    opened_at: str
    opened_by_turn: str
    matched_trigger: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TurnRecord:
    """A single conversational turn stored in bounded session history."""

    turn_id: str
    role: str
    text: str
    timestamp: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SessionState:
    """Living working state for an active session."""

    session_id: str
    active_topics: list[str] = field(default_factory=list)
    working_notes: list[str] = field(default_factory=list)
    open_gates: dict[str, GateState] = field(default_factory=dict)
    recent_turns: list[TurnRecord] = field(default_factory=list)
    turn_count: int = 0
    store_revision: int = 0
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "active_topics": list(self.active_topics),
            "working_notes": list(self.working_notes),
            "open_gates": {k: v.to_dict() for k, v in self.open_gates.items()},
            "recent_turns": [t.to_dict() for t in self.recent_turns],
            "turn_count": self.turn_count,
            "store_revision": self.store_revision,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SessionState":
        open_gates = {
            k: GateState(**v) for k, v in (data.get("open_gates") or {}).items()
        }
        recent_turns = [
            TurnRecord(**t) for t in (data.get("recent_turns") or [])
        ]
        return cls(
            session_id=data["session_id"],
            active_topics=list(data.get("active_topics") or []),
            working_notes=list(data.get("working_notes") or []),
            open_gates=open_gates,
            recent_turns=recent_turns,
            turn_count=int(data.get("turn_count", 0)),
            store_revision=int(data.get("store_revision", 0)),
            updated_at=data.get("updated_at") or utc_now_iso(),
        )


@dataclass
class PolicyConfig:
    """Deterministic retrieval, privacy, and token-budget configuration."""

    total_budget: int = 2400
    fixed_core_budget: int = 600
    working_state_budget: int = 350
    retrieved_memories_budget: int = 1000
    reference_cards_budget: int = 350
    max_retrieved_records: int = 8
    max_reference_records: int = 4
    max_recent_turns_in_query: int = 2
    max_recent_turns_retained: int = 8
    enable_one_hop_chain: bool = True
    use_fts5_bm25: bool = True
    enable_lexical_fallback: bool = True
    enable_prefill: bool = False
    prefill_text: str = ""
    fail_closed_on_private_error: bool = True

    def section_budgets(self) -> dict[str, int]:
        return {
            "fixed_core": self.fixed_core_budget,
            "working_state": self.working_state_budget,
            "retrieved_memories": self.retrieved_memories_budget,
            "reference_cards": self.reference_cards_budget,
        }


@dataclass
class RetrievalHit:
    """A candidate record scored during retrieval."""

    record: MemoryRecord
    score: float
    reasons: list[str]
    retrieval_backend: str  # "fts5_bm25" | "lexical_fallback" | "trigger_only" | "fixed_core"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.record.id,
            "title": self.record.title,
            "store": self.record.store,
            "scope": self.record.scope,
            "revision_id": self.record.revision_id,
            "source_path": self.record.source_path,
            "heading_path": self.record.heading_path,
            "score": round(self.score, 4),
            "reasons": list(self.reasons),
            "retrieval_backend": self.retrieval_backend,
        }


@dataclass
class ContextSnapshot:
    """Inspectable, reproducible compilation snapshot for a single turn."""

    snapshot_id: str
    session_id: str
    turn_id: str
    timestamp: str
    query_text: str
    total_budget: int
    total_tokens: int
    section_budgets: dict[str, int]
    section_tokens: dict[str, int]
    framing_tokens: int
    prefill_tokens: int
    selected_records: list[dict[str, Any]]
    excluded_records: list[dict[str, Any]]
    gate_decisions: list[dict[str, Any]]
    retrieval_backends_used: list[str]
    prefill_used: bool
    prefill_text: str
    working_state_summary: dict[str, Any]
    compiled_context_text: str
    compiled_messages: list[dict[str, str]]
    static_context_text: str = ""
    dynamic_context_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MemoryCandidate:
    """Structured memory write-back proposal separated from LLM prose."""

    operation: str  # "create" | "update" | "supersede"
    target_file: str
    section_heading: str
    text: str
    scope: str = "general"
    triggers: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    supersedes_id: str | None = None
    restricted: bool = False
    fixed_core: bool = False
    reason: str = ""
    expected_revision: str | None = None
    gate_id: str | None = None
    open_triggers: list[str] = field(default_factory=list)
    open_patterns: list[str] = field(default_factory=list)
    current: bool | None = None
    supersedes: list[str] = field(default_factory=list)
    sensitivity: str | None = None

    def record_id(self) -> str:
        return f"{self.target_file}#{self.section_heading}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class WriteBackResult:
    """Outcome of validating and applying a MemoryCandidate."""

    ok: bool
    operation: str
    record_id: str
    revision_id: str = ""
    superseded_record_id: str | None = None
    reindexed_count: int = 0
    git_sync: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BackgroundJob:
    """Status record for non-blocking post-turn update/reindex jobs."""

    job_id: str
    session_id: str
    turn_id: str
    kind: str
    status: str  # "queued" | "running" | "done" | "error"
    result: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
