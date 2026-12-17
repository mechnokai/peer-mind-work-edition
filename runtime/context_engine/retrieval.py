"""Hybrid deterministic retrieval: exact triggers + real SQLite FTS5 BM25 + optional lexical fallback."""

from __future__ import annotations

import re
from typing import Any

from context_engine.index import ContextIndex
from context_engine.interfaces import DefaultPolicyEngine, PolicyEngine
from context_engine.models import MemoryRecord, PolicyConfig, RetrievalHit, STOPWORDS, SessionState


def _damerau_levenshtein(a: str, b: str, max_dist: int = 2) -> int:
    """Bounded optimal string alignment distance (handles adjacent transpositions)."""
    if abs(len(a) - len(b)) > max_dist:
        return max_dist + 1
    la, lb = len(a), len(b)
    prev2 = list(range(lb + 1))
    prev1 = list(range(lb + 1))
    for i in range(1, la + 1):
        curr = [i] + [0] * lb
        row_min = curr[0]
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            val = min(
                prev1[j] + 1,
                curr[j - 1] + 1,
                prev1[j - 1] + cost,
            )
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                val = min(val, prev2[j - 2] + 1)
            curr[j] = val
            if val < row_min:
                row_min = val
        if row_min > max_dist:
            return max_dist + 1
        prev2, prev1 = prev1, curr
    return prev1[lb]


def build_fts5_query(text: str, max_terms: int = 16) -> str:
    """Build a safe OR-joined FTS5 MATCH expression from user/session text."""
    raw_tokens = re.findall(r"[A-Za-z0-9_]{3,}", text.lower())
    terms: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        if tok in STOPWORDS or tok in seen:
            continue
        seen.add(tok)
        terms.append(f'"{tok}"')
        if len(terms) >= max_terms:
            break
    return " OR ".join(terms)


class HybridRetriever:
    """Deterministic retriever with explicit separation of exact triggers, FTS5 BM25, and lexical fallback."""

    def __init__(
        self,
        index: ContextIndex,
        policy_engine: PolicyEngine | None = None,
    ) -> None:
        self.index = index
        self.policy_engine = policy_engine or DefaultPolicyEngine()

    def _expand_typo_terms(
        self,
        query_text: str,
        allowed_records: dict[str, MemoryRecord],
        store: str | None = None,
    ) -> str:
        """Recover misspelled 5+ char query tokens against allowed record vocabulary."""
        tokens = re.findall(r"[A-Za-z0-9_]{5,}", query_text.lower())
        candidates: list[str] = []
        seen: set[str] = set()
        for tok in tokens:
            if tok in STOPWORDS or tok in seen:
                continue
            seen.add(tok)
            if not self.index.search_fts5_bm25(f'"{tok}"', store=store, limit=1):
                candidates.append(tok)
        if not candidates:
            return query_text

        vocab: set[str] = set()
        header_vocab: set[str] = set()
        for rec in allowed_records.values():
            hblob = f"{rec.title} {' '.join(rec.triggers)} {' '.join(rec.tags)}"
            for w in re.findall(r"[a-z0-9]{5,}", hblob.lower()):
                if w not in STOPWORDS:
                    header_vocab.add(w)
                    vocab.add(w)
            for w in re.findall(r"[a-z0-9]{5,}", rec.text.lower()):
                if w not in STOPWORDS:
                    vocab.add(w)
        if not vocab:
            return query_text

        vocab_list = sorted(vocab)
        recovered: list[str] = []
        for tok in candidates[:6]:
            best_word: str | None = None
            best_key: tuple[int, int, str] | None = None
            # Pass 1: distance <= 1 (single typo/transposition)
            for cand in vocab_list:
                d = _damerau_levenshtein(tok, cand, max_dist=1)
                if d <= 1:
                    key = (d, 0 if cand in header_vocab else 1, cand)
                    if best_key is None or key < best_key:
                        best_key = key
                        best_word = cand
            # Pass 2: stem-aware distance <= 1 (e.g. retreiving -> retrieval)
            if best_word is None and len(tok) >= 6:
                stem_tok = re.sub(r"(?:ing|ed|es|s)$", "", tok)
                if len(stem_tok) >= 5:
                    for cand in vocab_list:
                        stem_cand = re.sub(r"(?:ing|ed|es|s|al|ion)$", "", cand)
                        if len(stem_cand) >= 5 and _damerau_levenshtein(stem_tok, stem_cand, max_dist=1) <= 1:
                            key = (1, 0 if cand in header_vocab else 1, cand)
                            if best_key is None or key < best_key:
                                best_key = key
                                best_word = cand
            # Pass 3: same-length double transposition (e.g. sturcutred -> structured)
            if best_word is None and len(tok) >= 8:
                for cand in vocab_list:
                    if len(cand) == len(tok):
                        d = _damerau_levenshtein(tok, cand, max_dist=2)
                        if d <= 2:
                            key = (d, 0 if cand in header_vocab else 1, cand)
                            if best_key is None or key < best_key:
                                best_key = key
                                best_word = cand
            if best_word:
                recovered.append(best_word)
        if not recovered:
            return query_text
        return f"{query_text} {' '.join(recovered)}"

    def retrieve(
        self,
        query_text: str,
        session: SessionState,
        config: PolicyConfig,
        store: str | None = None,
        exclude_fixed_core: bool = True,
        max_results: int | None = None,
    ) -> tuple[list[RetrievalHit], list[dict[str, Any]], list[str]]:
        """Retrieve allowed records with full scoring provenance and explicit exclusion reasons."""
        all_records = self.index.list_records(store=store)
        allowed_records: dict[str, MemoryRecord] = {}
        excluded: list[dict[str, Any]] = []

        for rec in all_records:
            if exclude_fixed_core and rec.fixed_core:
                continue
            allowed, reason = self.policy_engine.is_record_allowed(rec, session)
            if not allowed:
                excluded.append(
                    {
                        "id": rec.id,
                        "title": rec.title,
                        "store": rec.store,
                        "revision_id": rec.revision_id,
                        "reason": reason,
                    }
                )
                continue
            allowed_records[rec.id] = rec

        if not allowed_records:
            return [], excluded, []

        haystack = query_text.lower()
        scores: dict[str, float] = {rid: 0.0 for rid in allowed_records}
        reasons: dict[str, list[str]] = {rid: [] for rid in allowed_records}
        backends: dict[str, str] = {}
        backends_used: list[str] = []

        # 1. Exact trigger matching (+10.0 per trigger)
        for rid, rec in allowed_records.items():
            raw_triggers = list(rec.triggers)
            if not raw_triggers and rec.title:
                raw_triggers = [rec.title]
            for trig in raw_triggers:
                t_clean = trig.strip()
                t_lower = t_clean.lower()
                if not t_lower:
                    continue
                matched = False
                if len(t_lower) <= 4:
                    if re.search(rf"\b{re.escape(t_lower)}\b", haystack):
                        matched = True
                elif t_lower in haystack:
                    matched = True
                if matched:
                    scores[rid] += 10.0
                    reasons[rid].append(f"exact_trigger:{t_clean}")
                    backends[rid] = "trigger_only"
                    if "exact_trigger" not in backends_used:
                        backends_used.append("exact_trigger")

        # 2. Real SQLite FTS5 BM25 retrieval (with deterministic typo recovery for unmatched long tokens)
        fts_matched_ids: set[str] = set()
        if config.use_fts5_bm25:
            expanded_query = self._expand_typo_terms(query_text, allowed_records, store=store)
            fts_query = build_fts5_query(expanded_query)
            if fts_query:
                bm25_hits = self.index.search_fts5_bm25(
                    fts_query=fts_query,
                    store=store,
                    limit=max(20, (max_results or config.max_retrieved_records) * 3),
                )
                for rid, bm25_score in bm25_hits:
                    if rid not in allowed_records:
                        continue
                    fts_matched_ids.add(rid)
                    scores[rid] += bm25_score
                    reasons[rid].append(f"fts5_bm25:{bm25_score:.2f}")
                    backends[rid] = "fts5_bm25"
                    if "fts5_bm25" not in backends_used:
                        backends_used.append("fts5_bm25")

        # 3. Current records act as a tie-breaker over older history without
        # vaulting weak single-token noise above real relevance cutoffs.
        for rid, rec in allowed_records.items():
            if scores[rid] > 0.0 and rec.metadata.get("current") is True:
                scores[rid] += 0.5
                reasons[rid].append("current:true")

        # 4. Explicit lexical fallback (ONLY when FTS5 is disabled or did not match a record)
        if config.enable_lexical_fallback:
            tokens = [
                t for t in re.findall(r"[a-zA-Z0-9]{4,}", haystack) if t not in STOPWORDS
            ]
            unique_tokens = list(dict.fromkeys(tokens))[:20]
            if unique_tokens:
                for rid, rec in allowed_records.items():
                    if rid in fts_matched_ids or scores[rid] >= 10.0:
                        continue
                    blob = f"{rec.title} {' '.join(rec.triggers)} {' '.join(rec.tags)} {rec.text}".lower()
                    overlap = sum(1.5 for tok in unique_tokens if tok in blob)
                    if overlap >= 1.5:
                        lex_score = round(min(overlap, 7.5), 2)
                        scores[rid] += lex_score
                        reasons[rid].append(f"lexical_fallback:{lex_score:.2f}")
                        backends[rid] = "lexical_fallback"
                        if "lexical_fallback" not in backends_used:
                            backends_used.append("lexical_fallback")

        # 4. Session-open restricted gate continuity boost:
        # Once a restricted gate is explicitly open in the session, pronoun-only follow-ups
        # (e.g. "Why does that matter to me?") must still surface the opened restricted topic.
        for rid, rec in allowed_records.items():
            if rec.restricted:
                gate_id = rec.gate_id or rec.id
                if gate_id in session.open_gates:
                    scores[rid] += 6.0
                    reasons[rid].append(f"open_gate_continuity:{gate_id}")
                    if rid not in backends:
                        backends[rid] = "trigger_only"
                    if "open_gate_continuity" not in backends_used:
                        backends_used.append("open_gate_continuity")

        # 5. Optional 1-hop chaining (only among already-allowed records)
        if config.enable_one_hop_chain:
            primary_text = " ".join(
                allowed_records[rid].text.lower()
                for rid, sc in scores.items()
                if sc >= 10.0
            )
            if primary_text:
                for rid, rec in allowed_records.items():
                    if scores[rid] >= 10.0:
                        continue
                    chain_triggers = [t.strip().lower() for t in (rec.triggers or [rec.title]) if t.strip()]
                    for trig in chain_triggers:
                        if len(trig) >= 4 and trig not in STOPWORDS and trig in primary_text:
                            scores[rid] += 4.5
                            reasons[rid].append(f"one_hop_chain:{trig}")
                            if rid not in backends:
                                backends[rid] = "trigger_only"
                            if "one_hop_chain" not in backends_used:
                                backends_used.append("one_hop_chain")
                            break

        top_bm25 = max((scores[rid] for rid in fts_matched_ids), default=0.0)
        if len(allowed_records) >= 20:
            bm25_floor = max(4.0, top_bm25 * 0.42) if top_bm25 >= 6.0 else 4.0
        else:
            bm25_floor = max(2.0, top_bm25 * 0.36) if top_bm25 >= 6.0 else 2.0

        hits: list[RetrievalHit] = []
        for rid, sc in scores.items():
            if sc <= 0.0:
                continue
            rec_reasons = reasons[rid]
            is_weak_only = bool(rec_reasons) and all(
                r.startswith("fts5_bm25:") or r.startswith("lexical_fallback:") or r == "current:true"
                for r in rec_reasons
            )
            is_pure_lexical = bool(rec_reasons) and all(
                r.startswith("lexical_fallback:") or r == "current:true"
                for r in rec_reasons
            )
            if is_weak_only and not is_pure_lexical and sc < bm25_floor:
                continue
            if is_pure_lexical and top_bm25 >= 6.0 and sc < 3.0:
                continue
            hits.append(
                RetrievalHit(
                    record=allowed_records[rid],
                    score=sc,
                    reasons=rec_reasons,
                    retrieval_backend=backends.get(rid, "trigger_only"),
                )
            )

        # Deterministic tie-breaking: score desc, then id asc
        hits.sort(key=lambda h: (-h.score, h.record.id))
        limit = max_results if max_results is not None else config.max_retrieved_records
        return hits[:limit], excluded, backends_used
