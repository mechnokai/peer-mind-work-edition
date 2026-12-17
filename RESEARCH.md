# peer-mind 2.0 Prior Art

**Research session:** Isolated prior-art review  
**Model:** `github-copilot/gemini-4-hydrogen`  
**Date:** 2026-12-01  
**Independent verification:** CSM, Basic Memory, QMD, SillyTavern World Info, and Graphiti primary sources were re-read after the initial memo. The remaining findings are attributed to the research session and should be rechecked before making legal, patent, or absolute novelty claims.

## Bottom line

The individual components of `peer-mind` 2.0 are established prior art. The research did not find one public project that implements the full combination end-to-end.

The unusual part is the boundary placement:

- Human-readable Markdown and git remain authoritative.
- The retrieval index is disposable.
- The runtime retrieves memory actively on every turn rather than waiting for model-chosen memory searches.
- Exact triggers and BM25 operate together under explicit token budgets.
- A stable identity core and current session working state coexist with dynamic long-term retrieval.
- Superseded decisions remain inspectable without surfacing as current truth.
- Privacy and scope gates persist through follow-up turns and apply to retrieval, extraction, and model routing.
- Models propose memory changes; the runtime validates, writes, commits, and reindexes them.
- Model adapters live below the context plane, with separate interactive and bounded execution lanes.
- Every injected, trimmed, omitted, and rejected memory has inspectable provenance.

This is a technical architecture comparison, not a legal novelty or freedom-to-operate conclusion.

## Architecture fingerprint used for comparison

1. Private canonical Markdown/git memory with a rebuildable derived index.
2. Runtime-owned active retrieval every conversational turn.
3. Exact triggers plus SQLite FTS5 BM25, deduplication, token budgets, and a small stable identity core.
4. Current session working state alongside dynamic long-term memory.
5. Revision, supersession, and temporal validity.
6. Persistent deterministic privacy and scope gates.
7. Post-turn model-proposed updates with runtime validation, canonical writes, commits, and reindexing.
8. Model-independent local/cloud adapters and separate interactive versus bounded execution lanes.
9. Context and provenance inspection.
10. Lineage from D-LLM continuous manuscript, Story Cards, Auto-Cards, revisions, and Context Inspector applied to a personal Peer/second brain.

## Closest systems by layer

| System | Closest matching behavior | Main missing pieces |
| --- | --- | --- |
| [CSM / AgentBook](https://github.com/NovasPlace/CSM) | Runtime-owned OpenCode re-entry/context injection, working state, budgets, source attribution, current-state projections, governance, extensive tests | PostgreSQL/SQLite is canonical rather than private Markdown/git; no full bi-temporal/privacy-gate/write-back combination; SQLite mode is deliberately narrower |
| [Basic Memory](https://github.com/basicmachines-co/basic-memory) | Canonical human/LLM-editable Markdown, local SQLite/Postgres projections, hybrid retrieval, project scopes, temporal assertions | Retrieval/writes are primarily MCP tool-driven rather than deterministic per-turn assembly; no full privacy-gate/provenance-inspector/runtime-commit pipeline |
| [QMD](https://github.com/tobi/qmd) | Markdown collections, rebuildable SQLite FTS5 BM25 and vector indexes, RRF/reranking, scope filters, score explanation, local/remote adapters | Retrieval engine, not a living conversational memory runtime; no session working state, post-turn memory writes, temporal supersession, or persistent privacy gates |
| [SillyTavern World Info](https://docs.sillytavern.app/usage/core-concepts/worldinfo/) | Runtime-owned per-generation scanning, exact/regex triggers, secondary filters, token budgets, sticky/cooldown/delay, recursion, scoped lorebooks, prompt inspection | JSON lorebooks rather than Markdown/git; no SQLite FTS5, temporal supersession, or validated personal-memory write-back |
| [AI Dungeon Story Cards](https://help.aidungeon.com/faq/story-cards) and [Auto-Cards](https://github.com/LewdLeah/Auto-Cards) | Per-turn cards, Context Viewer, post-turn automatic card creation and updates | Substring triggers rather than FTS5 BM25; no canonical Markdown/git, temporal supersession, or persistent privacy/scope model |
| [NovelAI Lorebook](https://docs.novelai.net/en/text/lorebook/) | Activation keys, regex and multi-key rules, token reservations, cascades, Context Viewer | No Markdown/git, FTS5, supersession, or governed post-turn memory writes |
| [Graphiti / Zep](https://github.com/getzep/graphiti) | Temporal context graphs, valid-time windows, automatic fact invalidation, episode provenance, hybrid BM25/semantic/graph retrieval, model routing | Graph database architecture rather than Markdown/git plus disposable SQLite; no full turn-persistent privacy and per-turn budget inspector |
| [Letta / MemGPT](https://github.com/letta-ai/letta) | Stable core memory blocks, searchable archival tiers, session/archival separation, multi-provider operation | Model chooses archival searches and edits core memory in-loop; no deterministic per-turn retrieval or runtime-validated post-turn commit pipeline |
| [Mem0](https://github.com/mem0ai/mem0) | Post-turn extraction, multi-signal retrieval, user/session/agent scopes, pluggable providers | Vector/graph canonical stores; limited supersession and no persistent privacy/provenance-inspector combination |
| [LangMem](https://github.com/langchain-ai/langmem) | Hot-path memory tools and background reflection/extraction | Library primitives; the application must supply the complete storage, policy, temporal, retrieval, and inspection architecture |
| [MemSearch](https://github.com/zilliztech/memsearch) | Markdown source of truth, rebuildable Milvus projection, stop-hook summaries that append Markdown and reindex | Agent-invoked recall rather than runtime-owned per-turn injection; no temporal/privacy/provenance combination |
| [OpenClaw](https://github.com/openclaw/openclaw) | Markdown memory/wiki, per-agent SQLite FTS/vector, automatic recall hooks, scoped predicates, protected human notes | No bi-temporal model or full validated model-proposal/canonical-commit/reindex flow |
| [Engram](https://github.com/Gentleman-Programming/engram) | SQLite FTS5 trigram BM25, topic-key versions, conflict candidates, scopes, idempotent writes | Tool-mediated agent search/save rather than runtime-owned assembly; SQLite canonical rather than Markdown/git |
| [Claude-Mem](https://github.com/thedotmack/claude-mem) | SQLite FTS5, pending-message queue, post-turn observer compression, private-tag stripping | Recency/session-start focus rather than active per-turn hybrid memory assembly; no temporal supersession or full provenance inspector |
| [Second Me](https://github.com/mindverse/Second-Me) | Local-first hierarchical personal memory modeling | Encodes memory into LoRA weights rather than user-owned canonical files and a disposable index |

Additional useful references reviewed by Hydrogen included `llm-wiki-memory`, `RainBox`, `Core Memory`, `MemOS`, `A-MEM`, `HippoRAG`, `MemoryBank`, `Generative Agents`, `Khoj`, and Obsidian AI plugins. The [Agent Memory Atlas](https://neoneye.github.io/agent-memory-atlas/) supplied secondary code-reading references for several smaller systems; those are secondary evidence rather than pure primary-source verification.

## What is established versus unusual

### Established building blocks

- Canonical Markdown and rebuildable search projections.
- SQLite FTS5 BM25 and token-budgeted context assembly.
- Stable core memory plus archival memory.
- Runtime-owned narrative triggers and timed effects.
- Temporal validity and supersession chains.
- Scope-aware filtering.
- Post-turn extraction and reflection.
- Local/cloud model adapters.
- Context viewers and source attribution.

### Unusual combination

The closest conceptual split is:

- **SillyTavern, AI Dungeon, and NovelAI:** active Lorebook/Story Card assembly, triggers, budgets, timed state, and prompt inspection.
- **Basic Memory, QMD, MemSearch, and OpenClaw:** human-readable canonical documents and rebuildable indexes.
- **CSM:** coding-agent runtime injection, working continuity, governance, and per-item provenance.
- **Graphiti and Basic Memory:** temporal validity.
- **RainBox and Core Memory:** privacy, rejection, and supersession semantics.
- **Mem0 and LangMem:** extraction and reflection workflows.

Applying Lorebook-style runtime semantics to a git-backed personal second brain, then adding temporal truth, persistent privacy gates, governed write-back, model-lane isolation, and full per-item inspection, was not found as one inspected public implementation.

## Implementation and test ideas worth borrowing

1. **CSM injection telemetry:** record every candidate as injected, trimmed, omitted, or rejected, with score, reason, source ID, canonical revision, and index revision. This makes "why did Peer not know X?" a deterministic query.
2. **Fail-closed scope compilation:** empty scope means `1 = 0`, never unrestricted retrieval. Apply the same scope before ranking, caching, prefetch, extraction, and model routing.
3. **SillyTavern timed effects:** sticky, cooldown, delay, negative filters, inclusion groups, and per-entry/global budgets are useful deterministic working-state primitives.
4. **Protected human-authored Markdown regions:** explicit markers, write refusal on damaged markers, and no silent overwrite of unrecognized human sections.
5. **Stricter currency-ending writes:** reversing a decision or ending a belief requires stronger evidence/validation than an additive memory update.
6. **Negative leak tests:** every retrieval fixture should include equally keyword-matching valid, out-of-scope, secret, superseded, expired, and rejected records, then assert only the permitted current record is returned.
7. **Gate persistence tests:** a gate opened on turn T remains effective on T+1 pronoun follow-ups, and caches/prefetch/model switches cannot widen it.
8. **Rejected-memory recreation tests:** post-turn extraction cannot silently recreate a rejected or superseded claim as current truth.

## Terminology overlap

| peer-mind 2.0 | Related public terminology |
| --- | --- |
| Canonical Markdown plus disposable index | source-of-truth projection, shadow index, materialized retrieval view |
| Active per-turn retrieval | system transform, re-entry compiler, auto-recall, Lorebook/World Info scanning |
| Stable identity core | core memory blocks, never-trim memory, identity layer |
| Session working state | working representation, AgentBook current state, sticky/cooldown/delay |
| Revision and supersession | bi-temporal tracking, valid_at/invalid_at, topic-key upsert, observation versions |
| Persistent privacy/scope gates | scope as a first-class key, locality/read gate, sensitivity gate, hard filtering |
| Model proposal plus runtime validation | background reflection, Auto-Cards, propose-and-dispose, confirm-tier intent |
| Context/provenance inspector | Context Viewer, Prompt Inspector, context injection telemetry |

## Confidence and limits

Confidence is high that the major public systems above implement substantial parts of the pattern and that none of the inspected systems implements the entire fingerprint. Absence of a complete match remains uncertain for private repositories, small unindexed projects, closed-source products, and implementation details not exposed in documentation. This memo does not make a patentability or legal ownership claim.
