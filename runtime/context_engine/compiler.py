"""Deterministic active per-turn context compiler with exact token accounting and snapshots."""

from __future__ import annotations

from typing import Any

from context_engine.index import ContextIndex
from context_engine.interfaces import (
    ContextSerializer,
    DefaultContextSerializer,
    DefaultPolicyEngine,
    PolicyEngine,
)
from context_engine.models import (
    ContextSnapshot,
    MemoryRecord,
    PolicyConfig,
    SessionState,
    content_hash,
    utc_now_iso,
)
from context_engine.retrieval import HybridRetriever
from context_engine.session import SessionManager
from context_engine.tokenizer import estimate_tokens


class ContextCompiler:
    """Assembles active per-turn context across 4 budgeted sections and emits a reproducible snapshot."""

    def __init__(
        self,
        index: ContextIndex,
        policy_engine: PolicyEngine | None = None,
        serializer: ContextSerializer | None = None,
        memory_store_name: str = "peermind",
        reference_store_name: str = "reference",
    ) -> None:
        self.index = index
        self.policy_engine = policy_engine or DefaultPolicyEngine()
        self.serializer = serializer or DefaultContextSerializer()
        self.retriever = HybridRetriever(index=index, policy_engine=self.policy_engine)
        self.sessions = SessionManager(index=index)
        self.memory_store_name = memory_store_name
        self.reference_store_name = reference_store_name

    def _fit_records(
        self,
        candidates: list[tuple[MemoryRecord, float, list[str], str]],
        section_budget: int,
        remaining_total_budget: int,
        seen_ids: set[str],
        seen_hashes: set[str],
        excluded: list[dict[str, Any]],
        section_name: str,
    ) -> tuple[list[str], list[dict[str, Any]], int]:
        """Deduplicate and enforce both section and total budgets with exact formatting cost."""
        blocks: list[str] = []
        selected_meta: list[dict[str, Any]] = []
        used_tokens = 0
        effective_budget = min(section_budget, max(0, remaining_total_budget))

        for rec, score, reasons, backend in candidates:
            body_hash = content_hash(rec.text.strip())
            if rec.id in seen_ids or body_hash in seen_hashes:
                excluded.append(
                    {
                        "id": rec.id,
                        "title": rec.title,
                        "store": rec.store,
                        "revision_id": rec.revision_id,
                        "reason": "duplicate",
                    }
                )
                continue

            entry = rec.formatted_body()
            candidate_joined = "\n\n".join(blocks + [entry])
            candidate_tokens = estimate_tokens(candidate_joined)
            if candidate_tokens > effective_budget:
                excluded.append(
                    {
                        "id": rec.id,
                        "title": rec.title,
                        "store": rec.store,
                        "revision_id": rec.revision_id,
                        "reason": f"budget_exceeded:{section_name}",
                    }
                )
                continue

            seen_ids.add(rec.id)
            seen_hashes.add(body_hash)
            blocks.append(entry)
            used_tokens = candidate_tokens
            selected_meta.append(
                {
                    "id": rec.id,
                    "title": rec.title,
                    "store": rec.store,
                    "scope": rec.scope,
                    "section": section_name,
                    "revision_id": rec.revision_id,
                    "source_path": rec.source_path,
                    "heading_path": rec.heading_path,
                    "score": round(score, 4),
                    "reasons": list(reasons),
                    "retrieval_backend": backend,
                    "tokens": estimate_tokens(entry),
                }
            )

        return blocks, selected_meta, used_tokens

    def assemble(
        self,
        session_id: str,
        turn_id: str,
        user_prompt: str,
        config: PolicyConfig | None = None,
        working_note: str | None = None,
        include_reference_store: bool = True,
        persist_session: bool = True,
    ) -> ContextSnapshot:
        """Assemble active context for a single turn with zero model file/git tool calls."""
        cfg = config or PolicyConfig()
        session = self.sessions.get_or_create(session_id)
        self.sessions.record_user_turn(
            session=session,
            turn_id=turn_id,
            user_prompt=user_prompt,
            config=cfg,
            working_note=working_note,
        )

        # Evaluate restricted-topic gates deterministically against current user prompt
        memory_records = self.index.list_records(store=self.memory_store_name)
        gate_decisions = self.policy_engine.evaluate_gates(
            session=session,
            turn_id=turn_id,
            user_prompt=user_prompt,
            records=memory_records,
        )
        # Persist the turn and any newly opened gates before retrieval. A later
        # assembly failure must not silently discard privacy state or turn state.
        if persist_session:
            self.index.save_session(session)

        seen_ids: set[str] = set()
        seen_hashes: set[str] = set()
        selected_records: list[dict[str, Any]] = []
        excluded_records: list[dict[str, Any]] = []
        backends_used: list[str] = []

        # Reserve prefill tokens up front if prefill is enabled
        prefill_used = bool(cfg.enable_prefill and cfg.prefill_text)
        prefill_text = cfg.prefill_text if prefill_used else ""
        prefill_tokens = estimate_tokens(prefill_text) if prefill_used else 0

        # Account for section headings/wrappers explicitly
        section_headers = {
            "fixed_core": "Fixed Core Context",
            "working_state": "Session Working State",
            "retrieved_memories": "Retrieved Memory Records",
            "reference_cards": "Reference Cards (Read-Only)",
        }
        section_budgets = cfg.section_budgets()
        section_tokens: dict[str, int] = {k: 0 for k in section_budgets}
        rendered_sections: list[tuple[str, str]] = []

        running_tokens = prefill_tokens

        def remaining_budget() -> int:
            return max(0, cfg.total_budget - running_tokens)

        # Section 1: Fixed identity/core context
        fixed_candidates: list[tuple[MemoryRecord, float, list[str], str]] = []
        for rec in memory_records:
            if not rec.fixed_core:
                continue
            allowed, reason = self.policy_engine.is_record_allowed(rec, session)
            if not allowed:
                excluded_records.append(
                    {
                        "id": rec.id,
                        "title": rec.title,
                        "store": rec.store,
                        "revision_id": rec.revision_id,
                        "reason": reason,
                    }
                )
                continue
            fixed_candidates.append((rec, 100.0, ["fixed_core"], "fixed_core"))

        fixed_header_cost = estimate_tokens(f"## {section_headers['fixed_core']}\n")
        fixed_blocks, fixed_meta, _ = self._fit_records(
            candidates=fixed_candidates,
            section_budget=max(0, section_budgets["fixed_core"] - fixed_header_cost),
            remaining_total_budget=max(0, remaining_budget() - fixed_header_cost),
            seen_ids=seen_ids,
            seen_hashes=seen_hashes,
            excluded=excluded_records,
            section_name="fixed_core",
        )
        if fixed_blocks:
            rendered = self.serializer.format_section(
                section_headers["fixed_core"], "\n\n".join(fixed_blocks)
            )
            cost = estimate_tokens(rendered)
            section_tokens["fixed_core"] = cost
            running_tokens += cost
            rendered_sections.append(("fixed_core", rendered))
            selected_records.extend(fixed_meta)

        # Section 2: Current session working state
        ws_body = self.sessions.format_working_state(session)
        ws_rendered = self.serializer.format_section(section_headers["working_state"], ws_body)
        ws_budget = min(section_budgets["working_state"], remaining_budget())
        if ws_rendered and estimate_tokens(ws_rendered) > ws_budget and ws_budget > 0:
            # Deterministic line-level truncation to strictly obey working_state budget
            kept_lines: list[str] = []
            for line in ws_body.splitlines():
                trial = self.serializer.format_section(
                    section_headers["working_state"], "\n".join(kept_lines + [line])
                )
                if estimate_tokens(trial) <= ws_budget:
                    kept_lines.append(line)
                else:
                    break
            ws_rendered = self.serializer.format_section(
                section_headers["working_state"], "\n".join(kept_lines)
            )
        if ws_rendered and estimate_tokens(ws_rendered) <= remaining_budget():
            ws_cost = estimate_tokens(ws_rendered)
            section_tokens["working_state"] = ws_cost
            running_tokens += ws_cost
            rendered_sections.append(("working_state", ws_rendered))

        # Section 3: Dynamically retrieved memory records
        query_text = self.sessions.build_retrieval_query(
            session=session,
            current_prompt=user_prompt,
            config=cfg,
        )
        mem_hits, mem_excluded, mem_backends = self.retriever.retrieve(
            query_text=query_text,
            session=session,
            config=cfg,
            store=self.memory_store_name,
            exclude_fixed_core=True,
            max_results=cfg.max_retrieved_records,
        )
        excluded_records.extend(mem_excluded)
        for b in mem_backends:
            if b not in backends_used:
                backends_used.append(b)

        mem_header_cost = estimate_tokens(f"## {section_headers['retrieved_memories']}\n")
        mem_blocks, mem_meta, _ = self._fit_records(
            candidates=[(h.record, h.score, h.reasons, h.retrieval_backend) for h in mem_hits],
            section_budget=max(0, section_budgets["retrieved_memories"] - mem_header_cost),
            remaining_total_budget=max(0, remaining_budget() - mem_header_cost),
            seen_ids=seen_ids,
            seen_hashes=seen_hashes,
            excluded=excluded_records,
            section_name="retrieved_memories",
        )
        if mem_blocks:
            rendered = self.serializer.format_section(
                section_headers["retrieved_memories"], "\n\n".join(mem_blocks)
            )
            cost = estimate_tokens(rendered)
            section_tokens["retrieved_memories"] = cost
            running_tokens += cost
            rendered_sections.append(("retrieved_memories", rendered))
            selected_records.extend(mem_meta)

        # Section 4: Optional read-only reference-card records
        if include_reference_store:
            ref_hits, ref_excluded, ref_backends = self.retriever.retrieve(
                query_text=user_prompt,
                session=session,
                config=cfg,
                store=self.reference_store_name,
                exclude_fixed_core=False,
                max_results=cfg.max_reference_records,
            )
            excluded_records.extend(ref_excluded)
            for b in ref_backends:
                if b not in backends_used:
                    backends_used.append(b)

            ref_header_cost = estimate_tokens(f"## {section_headers['reference_cards']}\n")
            ref_blocks, ref_meta, _ = self._fit_records(
                candidates=[(h.record, h.score, h.reasons, h.retrieval_backend) for h in ref_hits],
                section_budget=max(0, section_budgets["reference_cards"] - ref_header_cost),
                remaining_total_budget=max(0, remaining_budget() - ref_header_cost),
                seen_ids=seen_ids,
                seen_hashes=seen_hashes,
                excluded=excluded_records,
                section_name="reference_cards",
            )
            if ref_blocks:
                rendered = self.serializer.format_section(
                    section_headers["reference_cards"], "\n\n".join(ref_blocks)
                )
                cost = estimate_tokens(rendered)
                section_tokens["reference_cards"] = cost
                running_tokens += cost
                rendered_sections.append(("reference_cards", rendered))
                selected_records.extend(ref_meta)

        static_context_text = "\n\n".join(
            text for name, text in rendered_sections if name == "fixed_core"
        )
        dynamic_context_text = "\n\n".join(
            text for name, text in rendered_sections if name != "fixed_core"
        )
        compiled_context_text = "\n\n".join(text for _, text in rendered_sections)
        compiled_messages = self.serializer.format_messages(
            compiled_context=compiled_context_text,
            user_prompt=user_prompt,
            prefill_text=prefill_text if prefill_used else None,
        )

        # Exact accounting across the full emitted context + prefill
        context_tokens_exact = estimate_tokens(compiled_context_text)
        sum_section_tokens = sum(section_tokens.values())
        framing_tokens = max(0, context_tokens_exact - sum_section_tokens)
        total_tokens = context_tokens_exact + prefill_tokens

        ts = utc_now_iso()
        snap_hash = content_hash(
            f"{session_id}:{turn_id}:{compiled_context_text}:{prefill_text}"
        )
        snapshot = ContextSnapshot(
            snapshot_id=f"snap-{snap_hash}",
            session_id=session_id,
            turn_id=turn_id,
            timestamp=ts,
            query_text=query_text,
            total_budget=cfg.total_budget,
            total_tokens=total_tokens,
            section_budgets=section_budgets,
            section_tokens=section_tokens,
            framing_tokens=framing_tokens,
            prefill_tokens=prefill_tokens,
            selected_records=selected_records,
            excluded_records=excluded_records,
            gate_decisions=gate_decisions,
            retrieval_backends_used=backends_used,
            prefill_used=prefill_used,
            prefill_text=prefill_text,
            working_state_summary={
                "turn_count": session.turn_count,
                "active_topics": list(session.active_topics),
                "open_gates": sorted(session.open_gates.keys()),
                "working_notes": list(session.working_notes),
            },
            compiled_context_text=compiled_context_text,
            compiled_messages=compiled_messages,
            static_context_text=static_context_text,
            dynamic_context_text=dynamic_context_text,
        )

        if persist_session:
            self.index.save_session(session)
            self.index.save_snapshot(snapshot)

        return snapshot
