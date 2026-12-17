# peer-mind 2.0: Sanitized Context Engine and OpenCode V2 Plugin

Reusable living-context engine extracted from the D-LLM architectural reference, paired with a canonical Markdown PeerMind store adapter, a deterministic write-back/reindexing pipeline, and an OpenCode V2 TypeScript `peer-context` plugin.

This build is strictly sanitized and uses only synthetic fixtures. Raw Markdown files remain the canonical source of truth; the SQLite database is a disposable derived index.

## Architecture

### 1. Generic Context Engine (`context_engine/`)

Contains zero narrative prose, world templates, storyteller instructions, or LLM provider presets.

- `models.py`: Dataclasses for `MemoryRecord`, `RecordRevision`, `SessionState`, `GateState`, `PolicyConfig`, `RetrievalHit`, `ContextSnapshot`, `MemoryCandidate`, `WriteBackResult`, and `BackgroundJob`.
- `interfaces.py`: Explicit `Protocol` contracts for `MemoryStoreAdapter`, `ContextSerializer`, `PolicyEngine`, `MemoryExtractorLLM`, and `GitSyncAdapter`.
- `tokenizer.py`: Deterministic conservative token estimation (`math.ceil(len(text) / 3.8)`) used uniformly for every emitted section, framing wrapper, and prefill block.
- `index.py`: Disposable SQLite index with:
  - `records` table and `records_fts` FTS5 virtual table (`porter unicode61` tokenizer) synchronized via triggers.
  - Actual `bm25(records_fts, 0.0, 0.0, 3.0, 2.5, 1.5, 1.0)` SQL queries (fixing the D-LLM reference gap where `bm25:` was a misleading label over substring overlap).
  - Append-only `record_revisions` table with real `restore_revision(record_id, target_revision_id)` that restores historical state, records an audit revision, and re-syncs FTS5.
  - Persistent `sessions`, `context_snapshots`, and `background_jobs` tables.
- `retrieval.py`: Hybrid retriever combining:
  - Exact trigger matching (`exact_trigger:<trigger>`, +10.0).
  - Real SQLite FTS5 BM25 retrieval (`fts5_bm25:<score>`).
  - Optional explicit lexical fallback (`lexical_fallback:<score>`, never labeled `bm25:`).
  - Session-open restricted-gate continuity boost (`open_gate_continuity:<gate_id>`) so pronoun-only follow-ups retain access after an explicit gate opening.
  - Optional 1-hop chaining (`one_hop_chain:<trigger>`) restricted strictly to already-allowed records.
- `session.py`: Living session working-state tracker (`active_topics`, `working_notes`, `open_gates`, bounded `recent_turns`).
- `compiler.py`: Active per-turn assembler enforcing per-section and total token budgets across 4 ordered sections:
  1. `Fixed Core Context` (`fixed_core`)
  2. `Session Working State` (`working_state`)
  3. `Retrieved Memory Records` (`retrieved_memories`)
  4. `Reference Cards (Read-Only)` (`reference_cards`)
  Deduplicates records by ID and content hash, accounts for every emitted section and framing token, supports optional assistant prefill (`enable_prefill` + `prefill_text`), and emits a reproducible `ContextSnapshot`.
- `writeback.py`: Structured `WriteBackPipeline` (validates target, operation, scope, and supersession references; writes canonical Markdown; immediately reindexes SQLite; invokes `GitSyncAdapter`) plus `BackgroundUpdatePipeline` for non-blocking post-turn extraction jobs.

### Write-back production boundary

Write-back stages Markdown and manifest data through temporary files, validates a fresh parse, then uses `os.replace`. If reindexing or Git sync fails, the affected canonical files are restored from in-process backups and the derived store is synchronized back to its prior records. This is rollback protection, not a claim of multi-file filesystem atomicity. SQLite readers are protected by the index lock and transactional store sync. `GitSyncAdapter` performs commits and optional ff-only pushes only when an instance is explicitly constructed with a repository, remote, and identity; the default remains `DryRunGitSync`. Protected marker regions must be recognized and unchanged. Human review is still required for conflicts with external processes or remote pushes that have already completed.

### 2. PeerMind Store Adapters (`peermind_adapter/`)

- `manifest.py`: Optional `manifest.yaml` loader and updater supporting per-file policies (`scope`, `fixed_core`, `restricted`, `open_triggers`, `sensitivity`) and per-section overrides (`superseded_by`, `supersedes`, `current`, `triggers`, `tags`, `valid_from`, `valid_to`).
- `markdown_store.py`: Parses canonical `# Title` / `## Section` Markdown files into derived `MemoryRecord` objects with stable IDs (`<filename>#<heading>`), merges inline supersession markers with manifest overrides, and applies `create`, `update`, and `supersede` write-backs cleanly.
- `reference_store.py`: Strictly read-only `ReferenceCardStore` for section 4 reference cards.

### 3. Runtime Facade and Bounded CLI (`peermind_runtime/`)

- `runtime.py`: `PeerMindRuntime` facade and `generate_deterministic_title()` (zero LLM inference).
- `cli.py`: JSON-in / JSON-out CLI (`python3 -m peermind_runtime.cli`) with subcommands:
  - `assemble`: Active per-turn assembly returning `{ok, snapshot}`.
  - `writeback`: Applies a JSON `MemoryCandidate` and reindexes.
  - `history`: Lists superseded records or revision history for a record ID.
  - `restore`: Restores a record to a specific `revision_id`.
  - `title`: Returns a deterministic title with `inference_used: false`.
  - `reindex`: Rebuilds the disposable SQLite index from canonical Markdown.

### 4. OpenCode V2 `peer-context` Plugin (`plugin/`)

TypeScript source targeting the official OpenCode V2 plugin hook contract:

- `ctx.session.hook("context", ...)`: Calls the Python engine CLI via bounded `SubprocessEngineClient`, injects compiled context, caches per-session results across tool continuations (preventing redundant engine calls, repo syncs, or memory writes), and fails closed on private-store errors while logging visibly and attaching structured error metadata.
- `ctx.session.hook("title", ...)`: Supplies deterministic titles without an auxiliary inference call.

## Setup and Local Verification

Requirements: Python 3.11+ with SQLite FTS5 and PyYAML, plus Node 22+ (tested on Python 3.15.2, SQLite 3.54.1, Node 26.12.1 with native `--experimental-strip-types`).

```bash
# Run Python acceptance and semantic tests
PYTHONPATH=. python3 -m unittest discover -s tests -v

# Run OpenCode V2 TypeScript plugin tests (includes real Node -> Python CLI E2E)
node --experimental-strip-types --test plugin/tests/peer-context.test.ts

# Example CLI invocation against synthetic fixtures
PYTHONPATH=. python3 -m peermind_runtime.cli assemble \
  --memory-dir fixtures/memory \
  --reference-dir fixtures/reference \
  --index-db /tmp/example-peermind.sqlite \
  --session-id demo-1 \
  --turn-id turn-1 \
  --prompt "Which deployment strategy did I choose for Project Falcon?"
```

## Known Gaps and Remaining Integration Decisions for Mine

1. **Live OpenCode V2 host verification**: This sanitized build cannot install or execute against a live OpenCode server. The TypeScript plugin is verified against a faithful V2 hook harness (`ctx.session.hook("context", ...)` and `ctx.session.hook("title", ...)`) plus real subprocess calls to the Python CLI; final signature alignment against the installed OpenCode V2 TypeScript SDK package should be verified during Mine integration.
2. **TypeScript compiler (`tsc`) type-check**: `tsc` is not installed in the isolated build environment, so plugin tests execute via Node 26 native TypeScript stripping (`node --experimental-strip-types --test`). Running `tsc --noEmit` with `@opencode/plugin` types installed is recommended before publishing.
3. **Production `MemoryExtractorLLM` provider**: The engine defines the `MemoryExtractorLLM` protocol and tests `BackgroundUpdatePipeline` with a deterministic fake extractor. Wiring a real model client for post-turn candidate extraction is intentionally left to Mine.
   The production HTTP client is now available as `context_engine.extractor.OpenAICompatibleMemoryExtractor`. It uses `PEERMIND_EXTRACTOR_BASE_URL` (default `http://127.0.0.1:8002/v1`), `PEERMIND_EXTRACTOR_MODEL` (default `qwen3.8`), `PEERMIND_EXTRACTOR_API_KEY` with `LOCAL_VLLM_API_KEY` fallback, `PEERMIND_EXTRACTOR_TIMEOUT`, and `PEERMIND_EXTRACTOR_MAX_OUTPUT_TOKENS`. Controllers should pass `allowed_target_files`, `allowed_scopes`, and an explicit restricted gate when appropriate. Transport, authentication, timeout, and malformed-response errors must mark the background job failed; they must never be treated as empty or writable memories. Returned candidates are proposals and still require the normal write-back validator.
4. **Production `GitSyncAdapter` remote push**: `DryRunGitSync` and `LocalSyntheticGitSync` (local commit only, no remote) are implemented and tested. Authenticated remote push with profile-scoped SSH config belongs on the Mine side.
5. **Revision restoration write-back to Markdown**: `ContextIndex.restore_revision()` restores the indexed record, updates FTS5, and appends an audit revision in SQLite. Writing a restored revision back out to canonical Markdown is an explicit follow-up decision depending on whether restoration should mutate canonical files or remain an index/session rewind.
