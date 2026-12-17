"""Living session working-state manager."""

from __future__ import annotations

import re

from context_engine.index import ContextIndex
from context_engine.models import PolicyConfig, STOPWORDS, SessionState, TurnRecord, utc_now_iso

TOPIC_STOPWORDS = STOPWORDS


def extract_topic_tokens(text: str, max_topics: int = 5) -> list[str]:
    """Deterministically extract salient topic keywords from a turn."""
    words = re.findall(r"[A-Za-z][A-Za-z0-9_-]{3,}", text)
    topics: list[str] = []
    seen: set[str] = set()
    for w in words:
        lw = w.lower()
        if lw in TOPIC_STOPWORDS or lw in seen:
            continue
        seen.add(lw)
        topics.append(lw)
        if len(topics) >= max_topics:
            break
    return topics


class SessionManager:
    """Loads, updates, and persists living session state across turns."""

    def __init__(self, index: ContextIndex) -> None:
        self.index = index

    def get_or_create(self, session_id: str) -> SessionState:
        existing = self.index.load_session(session_id)
        if existing is not None:
            return existing
        session = SessionState(session_id=session_id)
        self.index.save_session(session)
        return session

    def record_user_turn(
        self,
        session: SessionState,
        turn_id: str,
        user_prompt: str,
        config: PolicyConfig,
        working_note: str | None = None,
    ) -> SessionState:
        """Update bounded turn history, active topics, and working notes."""
        if any(turn.turn_id == turn_id for turn in session.recent_turns):
            return session
        session.turn_count += 1
        session.recent_turns.append(
            TurnRecord(turn_id=turn_id, role="user", text=user_prompt.strip())
        )
        if len(session.recent_turns) > config.max_recent_turns_retained:
            session.recent_turns = session.recent_turns[-config.max_recent_turns_retained :]

        new_topics = extract_topic_tokens(user_prompt)
        if new_topics:
            merged = list(new_topics)
            for t in session.active_topics:
                if t not in merged:
                    merged.append(t)
            session.active_topics = merged[:10]

        if working_note and working_note.strip():
            note = working_note.strip()
            if note not in session.working_notes:
                session.working_notes.append(note)
                session.working_notes = session.working_notes[-8:]

        session.updated_at = utc_now_iso()
        return session

    def add_working_note(self, session: SessionState, note: str) -> SessionState:
        clean = note.strip()
        if clean and clean not in session.working_notes:
            session.working_notes.append(clean)
            session.working_notes = session.working_notes[-8:]
            self.index.save_session(session)
        return session

    def build_retrieval_query(
        self,
        session: SessionState,
        current_prompt: str,
        config: PolicyConfig,
    ) -> str:
        """Combine current prompt with bounded recent turns for topic-aware retrieval.

        Current prompt is prioritized first so topic shifts immediately steer retrieval.
        """
        parts = [current_prompt.strip()]
        if config.max_recent_turns_in_query > 0 and session.recent_turns:
            # Exclude the current turn if it was already appended
            prior = [
                t.text for t in session.recent_turns[:-1][-config.max_recent_turns_in_query :]
                if t.text.strip()
            ]
            # Weight current prompt stronger than prior turns by keeping prior concise
            if prior:
                parts.append(" ".join(prior[-1:]))
        return "\n".join(p for p in parts if p)

    def format_working_state(self, session: SessionState) -> str:
        """Render coherent, deterministic working state for section 2 of compiled context."""
        lines = [
            f"- Session ID: {session.session_id} (turn {session.turn_count})",
        ]
        if session.active_topics:
            lines.append(f"- Active topics: {', '.join(session.active_topics[:6])}")
        if session.open_gates:
            gates_str = ", ".join(
                f"{gid} (opened on {gs.opened_by_turn} via '{gs.matched_trigger}')"
                for gid, gs in sorted(session.open_gates.items())
            )
            lines.append(f"- Open restricted gates: {gates_str}")
        else:
            lines.append("- Open restricted gates: none")
        if session.working_notes:
            lines.append("- Working notes:")
            for note in session.working_notes:
                lines.append(f"  - {note}")
        if session.recent_turns:
            lines.append("- Recent turn trail:")
            for t in session.recent_turns[-3:]:
                snippet = t.text.replace("\n", " ").strip()
                if len(snippet) > 120:
                    snippet = snippet[:117] + "..."
                lines.append(f"  - [{t.turn_id}] {t.role}: {snippet}")
        return "\n".join(lines)
