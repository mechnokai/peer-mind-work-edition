"""Explicit interfaces for store adapters, serializers, policy, LLM extractors, and git sync."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable
import re

from context_engine.models import (
    MemoryCandidate,
    MemoryRecord,
    PolicyConfig,
    SessionState,
)


@runtime_checkable
class MemoryStoreAdapter(Protocol):
    """Canonical backing store adapter (source of truth for records)."""

    store_name: str
    read_only: bool

    def load_records(self) -> list[MemoryRecord]:
        """Parse canonical source into derived MemoryRecord objects."""
        ...

    def apply_candidate(self, candidate: MemoryCandidate) -> MemoryRecord:
        """Persist a validated MemoryCandidate to canonical storage."""
        ...


@runtime_checkable
class ContextSerializer(Protocol):
    """Formats assembled sections into a deterministic text block and message array."""

    def format_section(self, title: str, body: str) -> str:
        ...

    def format_messages(
        self,
        compiled_context: str,
        user_prompt: str,
        prefill_text: str | None = None,
    ) -> list[dict[str, str]]:
        ...


@runtime_checkable
class PolicyEngine(Protocol):
    """Evaluates privacy gates, sensitivity, and supersession rules."""

    def evaluate_gates(
        self,
        session: SessionState,
        turn_id: str,
        user_prompt: str,
        records: list[MemoryRecord],
    ) -> list[dict[str, Any]]:
        ...

    def is_record_allowed(
        self,
        record: MemoryRecord,
        session: SessionState,
    ) -> tuple[bool, str]:
        ...


@runtime_checkable
class MemoryExtractorLLM(Protocol):
    """Optional post-turn extractor that turns conversation into structured MemoryCandidates.

    Kept strictly behind an interface so the generic engine has no provider coupling.
    """

    def extract_candidates(
        self,
        session: SessionState,
        user_prompt: str,
        assistant_response: str,
    ) -> list[MemoryCandidate]:
        ...


@runtime_checkable
class GitSyncAdapter(Protocol):
    """Abstracts git status/commit/push mechanics behind a testable interface."""

    def sync_after_write(self, message: str, paths: list[str] | None = None) -> dict[str, Any]:
        ...


class DefaultContextSerializer:
    """Deterministic plain-Markdown serializer for active context assembly."""

    def format_section(self, title: str, body: str) -> str:
        clean_body = body.strip()
        if not clean_body:
            return ""
        return f"## {title}\n{clean_body}"

    def format_messages(
        self,
        compiled_context: str,
        user_prompt: str,
        prefill_text: str | None = None,
    ) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = [
            {"role": "system", "content": compiled_context},
            {"role": "user", "content": user_prompt},
        ]
        if prefill_text is not None and prefill_text != "":
            messages.append({"role": "assistant", "content": prefill_text})
        return messages


class DefaultPolicyEngine:
    """Deterministic policy engine enforcing supersession and session-persistent restricted gates."""

    def evaluate_gates(
        self,
        session: SessionState,
        turn_id: str,
        user_prompt: str,
        records: list[MemoryRecord],
    ) -> list[dict[str, Any]]:
        from context_engine.models import GateState, utc_now_iso

        prompt_lower = user_prompt.lower()
        decisions: list[dict[str, Any]] = []
        seen_gates: set[str] = set()

        for rec in records:
            if not rec.restricted:
                continue
            gate_id = rec.gate_id or rec.id
            if gate_id in seen_gates:
                continue
            seen_gates.add(gate_id)

            if gate_id in session.open_gates:
                existing = session.open_gates[gate_id]
                decisions.append(
                    {
                        "gate_id": gate_id,
                        "status": "open",
                        "reason": "persisted_from_earlier_turn",
                        "opened_by_turn": existing.opened_by_turn,
                        "matched_trigger": existing.matched_trigger,
                    }
                )
                continue

            matched_trigger = None
            patterns = list(rec.open_triggers)
            patterns.extend(rec.metadata.get("open_patterns", []))
            for trig in patterns:
                t_clean = trig.strip().lower()
                if t_clean and self._positive_phrase_match(prompt_lower, t_clean):
                    matched_trigger = trig.strip()
                    break

            if matched_trigger is not None:
                session.open_gates[gate_id] = GateState(
                    gate_id=gate_id,
                    opened_at=utc_now_iso(),
                    opened_by_turn=turn_id,
                    matched_trigger=matched_trigger,
                )
                decisions.append(
                    {
                        "gate_id": gate_id,
                        "status": "open",
                        "reason": "opened_by_explicit_trigger",
                        "opened_by_turn": turn_id,
                        "matched_trigger": matched_trigger,
                    }
                )
            else:
                decisions.append(
                    {
                        "gate_id": gate_id,
                        "status": "closed",
                        "reason": "no_explicit_open_trigger",
                        "opened_by_turn": None,
                        "matched_trigger": None,
                    }
                )

        return decisions

    @staticmethod
    def _positive_phrase_match(prompt: str, phrase: str) -> bool:
        """Match a bounded positive phrase while rejecting common negations."""
        expression = re.compile(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", re.IGNORECASE)
        negation = re.compile(
            r"(?:\b(?:do not|don't|dont|not|never|no)\b)(?:\s+\w+){0,4}\s*$",
            re.IGNORECASE,
        )
        for match in expression.finditer(prompt):
            prefix = prompt[max(0, match.start() - 60):match.start()]
            if not negation.search(prefix):
                return True
        return False

    def is_record_allowed(
        self,
        record: MemoryRecord,
        session: SessionState,
    ) -> tuple[bool, str]:
        if not record.is_current():
            if record.is_superseded():
                return False, f"superseded_by:{record.superseded_by or record.valid_to}"
            return False, "not_current_validity_window"
        if record.restricted:
            gate_id = record.gate_id or record.id
            if gate_id not in session.open_gates:
                return False, f"restricted_gate_closed:{gate_id}"
        return True, "allowed"
