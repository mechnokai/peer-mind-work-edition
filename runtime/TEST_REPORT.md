# Test Report: peer-mind 2.0 Sanitized Runtime Build

## Environment

- Python: 3.15.2 (SQLite 3.54.1 with FTS5 enabled, PyYAML installed)
- Node.js: v26.12.1 (native `--experimental-strip-types` and `node:test`)
- Isolation: Executed in an isolated runtime workspace using only supplied synthetic fixtures and additional fictional synthetic records.

## Commands Executed and Results

### 1. Python Acceptance and Semantic Suite

Command:

```bash
PYTHONPATH=. python3 -m unittest discover -s tests -v
```

Result: **16 passed, 0 failed (0.347s)**

Verified coverage:
- `test_01_cold_assembly_returns_fixed_core_and_relevant_memory_without_tool_calls`: PASS
- `test_02_and_03_topic_change_and_coherent_working_state`: PASS
- `test_04_superseded_decision_excluded_but_inspectable_as_history`: PASS
- `test_05_restricted_gate_closed_then_opened_and_persisted_for_pronouns`: PASS
- `test_06_writeback_and_reindex_retrievable_next_turn_plus_synthetic_git`: PASS (exercises both `DryRunGitSync` and `LocalSyntheticGitSync` in an isolated temporary synthetic git repo)
- `test_07_token_budgets_exact_accounting_and_deduplication`: PASS (verifies per-section budgets, total budget, exact section + framing + prefill accounting, and duplicate elimination across 25+ overlapping synthetic records)
- `test_08_inspectable_provenance_and_reproducible_snapshot`: PASS
- `test_09_deterministic_title_without_inference`: PASS
- `test_10_sanitization_hygiene_no_real_data_or_secrets`: PASS
- `test_real_fts5_bm25_porter_stemming_vs_lexical_fallback`: PASS (proves real SQLite FTS5 `bm25()` with Porter stemming vs. explicitly labeled `lexical_fallback:`, never `bm25:`)
- `test_fts5_handles_special_punctuation_safely`: PASS
- `test_revision_history_and_actual_revision_restoration`: PASS (proves append-only revisions, restoration to revision 1, FTS5 sync to restored text, and audit revision logging)
- `test_prefill_disabled_vs_enabled_with_token_accounting`: PASS
- `test_read_only_reference_cards_and_write_rejection`: PASS
- `test_background_update_pipeline_boundary`: PASS
- `test_cli_end_to_end_and_error_handling`: PASS

### 2. OpenCode V2 TypeScript Plugin Suite

Command:

```bash
node --experimental-strip-types --test plugin/tests/peer-context.test.ts
```

Result: **4 passed, 0 failed (256.4ms)**

Verified coverage:
- `title hook returns deterministic title without inference`: PASS
- `context hook caches tool continuations without redundant engine calls`: PASS
- `fail-closed behavior on private-store error logs visibly and injects zero private memory`: PASS
- `end-to-end subprocess integration with Python engine CLI`: PASS (exercises real Node-to-Python subprocess calls across Turn 1, Turn 3 restricted gate open, and Turn 4 pronoun-only gate persistence via SQLite session state)

## Known Test Limitations

- Plugin tests execute against an in-process OpenCode V2 hook harness rather than a live OpenCode server (live OpenCode modification is prohibited by isolation rules).
- `tsc --noEmit` was not executed because `tsc` is not installed in the isolated build environment; syntax and runtime execution were verified directly by Node v26.12.1.
