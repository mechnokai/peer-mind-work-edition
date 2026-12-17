"""Deep semantic tests covering SOURCE_REVIEW.md gaps: real FTS5 BM25 vs lexical fallback,
revision restoration, prefill, read-only reference cards, background jobs, and CLI."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
import yaml

from context_engine.extractor import TurnExtractionResult
from context_engine.models import GateState, MemoryCandidate, MemoryRecord, PolicyConfig, SessionState
from context_engine.writeback import BackgroundUpdatePipeline
from peermind_adapter.markdown_store import PeerMindMarkdownStore, parse_markdown_sections
from peermind_adapter.reference_store import ReferenceCardStore
from peermind_runtime.cli import _DEFAULT_ALLOWED_TARGET_FILES, _resolve_post_turn_targets, main as cli_main
from peermind_runtime.runtime import PeerMindRuntime

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_MEMORY = PROJECT_ROOT / "fixtures" / "memory"
FIXTURES_REFERENCE = PROJECT_ROOT / "fixtures" / "reference"


class FakeExtractorLLM:
    def extract_candidates(
        self,
        session: SessionState,
        user_prompt: str,
        assistant_response: str,
    ) -> list[MemoryCandidate]:
        return [
            MemoryCandidate(
                operation="create",
                target_file="decisions.md",
                section_heading="Post-Turn Extracted Telemetry Rule",
                text="Synthetic telemetry retention for Project Falcon is set to 30 days.",
                scope="decisions",
                triggers=["telemetry", "retention"],
                reason="background post-turn extraction",
            )
        ]


class TestEngineSemantics(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="peermind-sem-"))
        self.mem_dir = self.tmpdir / "memory"
        self.ref_dir = self.tmpdir / "reference"
        shutil.copytree(FIXTURES_MEMORY, self.mem_dir)
        shutil.copytree(FIXTURES_REFERENCE, self.ref_dir)
        self.db_path = self.tmpdir / "index.sqlite"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_real_fts5_bm25_porter_stemming_vs_lexical_fallback(self) -> None:
        rt = PeerMindRuntime(memory_dir=self.mem_dir, index_db=self.db_path)
        try:
            # Query uses morphological variant "deploying" (stemmed by FTS5 Porter tokenizer to "deploy")
            # and "reviewers" (stemmed to "review"). Plain substring overlap ("deploying" in text) misses!
            cfg_fts_only = PolicyConfig(use_fts5_bm25=True, enable_lexical_fallback=False)
            snap_fts = rt.assemble_turn(
                session_id="sess-fts",
                turn_id="t1",
                user_prompt="How are we deploying green nodes with reviewers?",
                config=cfg_fts_only,
            )
            selected_map = {r["id"]: r for r in snap_fts.selected_records}
            self.assertIn("decisions.md#Use Green Deployments for Falcon", selected_map)
            self.assertIn("relationships.md#Morgan", selected_map)
            self.assertTrue(
                any(
                    reason.startswith("fts5_bm25:")
                    for reason in selected_map["decisions.md#Use Green Deployments for Falcon"]["reasons"]
                )
            )
            self.assertIn("fts5_bm25", snap_fts.retrieval_backends_used)

            # Now disable FTS5 and enable lexical fallback: verify lexical_fallback label is used, NEVER bm25:
            cfg_lex_only = PolicyConfig(use_fts5_bm25=False, enable_lexical_fallback=True)
            snap_lex = rt.assemble_turn(
                session_id="sess-lex",
                turn_id="t1",
                user_prompt="Tell me about rollback criteria and green nodes",
                config=cfg_lex_only,
            )
            lex_reasons = [
                reason
                for rec in snap_lex.selected_records
                for reason in rec["reasons"]
            ]
            self.assertTrue(any(r.startswith("lexical_fallback:") for r in lex_reasons))
            self.assertFalse(any(r.startswith("fts5_bm25:") for r in lex_reasons))
            self.assertFalse(any(r.startswith("bm25:") for r in lex_reasons))
        finally:
            rt.close()

    def test_fts5_handles_special_punctuation_safely(self) -> None:
        rt = PeerMindRuntime(memory_dir=self.mem_dir, index_db=self.db_path)
        try:
            snap = rt.assemble_turn(
                session_id="sess-punct",
                turn_id="t1",
                user_prompt='Wait: "green" OR (deployment*) -blue? [falcon]!',
            )
            self.assertIn(
                "decisions.md#Use Green Deployments for Falcon",
                {r["id"] for r in snap.selected_records},
            )
        finally:
            rt.close()

    def test_revision_history_and_actual_revision_restoration(self) -> None:
        rt = PeerMindRuntime(memory_dir=self.mem_dir, index_db=self.db_path)
        try:
            rec_id = "decisions.md#Revision Target"
            r1 = rt.index.upsert_record(
                MemoryRecord(
                    id=rec_id,
                    store="peermind",
                    namespace="personal",
                    title="Revision Target",
                    text="Initial alpha telemetry protocol for Project Falcon.",
                    source_path="decisions.md",
                    scope="decisions",
                ),
                change_reason="initial",
            )
            r2 = rt.index.upsert_record(
                MemoryRecord(
                    id=rec_id,
                    store="peermind",
                    namespace="personal",
                    title="Revision Target",
                    text="Second beta telemetry protocol for Project Falcon.",
                    source_path="decisions.md",
                    scope="decisions",
                ),
                change_reason="edit_v2",
            )
            r3 = rt.index.upsert_record(
                MemoryRecord(
                    id=rec_id,
                    store="peermind",
                    namespace="personal",
                    title="Revision Target",
                    text="Third gamma telemetry protocol for Project Falcon.",
                    source_path="decisions.md",
                    scope="decisions",
                ),
                change_reason="edit_v3",
            )

            revs = rt.index.list_revisions(rec_id)
            self.assertEqual(len(revs), 3)
            self.assertEqual(revs[0].revision_id, r1.revision_id)
            self.assertEqual(revs[2].revision_id, r3.revision_id)

            # Restore back to revision 1
            restored = rt.restore_revision(rec_id, r1.revision_id)
            self.assertIn("alpha telemetry protocol", restored.text)
            self.assertEqual(len(rt.index.list_revisions(rec_id)), 4)

            # Verify FTS5 index reflects the restored text (finds "alpha", not "gamma")
            fts_alpha = rt.index.search_fts5_bm25('"alpha"', store="peermind")
            fts_gamma = rt.index.search_fts5_bm25('"gamma"', store="peermind")
            self.assertIn(rec_id, [rid for rid, _ in fts_alpha])
            self.assertNotIn(rec_id, [rid for rid, _ in fts_gamma])
        finally:
            rt.close()

    def test_prefill_disabled_vs_enabled_with_token_accounting(self) -> None:
        rt = PeerMindRuntime(memory_dir=self.mem_dir, index_db=self.db_path)
        try:
            snap_no_pre = rt.assemble_turn(
                session_id="sess-pre-off",
                turn_id="t1",
                user_prompt="Which deployment strategy did I choose for Project Falcon?",
                config=PolicyConfig(enable_prefill=False),
            )
            self.assertFalse(snap_no_pre.prefill_used)
            self.assertEqual(snap_no_pre.prefill_tokens, 0)
            self.assertEqual([m["role"] for m in snap_no_pre.compiled_messages], ["system", "user"])

            prefill = "For Project Falcon, you chose green deployments because"
            snap_pre = rt.assemble_turn(
                session_id="sess-pre-on",
                turn_id="t1",
                user_prompt="Which deployment strategy did I choose for Project Falcon?",
                config=PolicyConfig(enable_prefill=True, prefill_text=prefill),
            )
            self.assertTrue(snap_pre.prefill_used)
            self.assertGreater(snap_pre.prefill_tokens, 0)
            self.assertEqual(
                [m["role"] for m in snap_pre.compiled_messages],
                ["system", "user", "assistant"],
            )
            self.assertEqual(snap_pre.compiled_messages[2]["content"], prefill)
            self.assertLessEqual(snap_pre.total_tokens, snap_pre.total_budget)
        finally:
            rt.close()

    def test_read_only_reference_cards_and_write_rejection(self) -> None:
        rt = PeerMindRuntime(
            memory_dir=self.mem_dir,
            index_db=self.db_path,
            reference_dir=self.ref_dir,
        )
        try:
            snap = rt.assemble_turn(
                session_id="sess-ref",
                turn_id="t1",
                user_prompt="What should we check before shifting traffic on green deployment rollback?",
            )
            self.assertIn("## Reference Cards (Read-Only)", snap.compiled_context_text)
            self.assertIn(
                "deployment-checklist.md#Green Deployment Rollback Checklist",
                {r["id"] for r in snap.selected_records},
            )
            assert rt.reference_store is not None
            with self.assertRaises(PermissionError):
                rt.reference_store.apply_candidate(
                    MemoryCandidate(
                        operation="create",
                        target_file="deployment-checklist.md",
                        section_heading="Illegal Write",
                        text="Should fail",
                    )
                )
        finally:
            rt.close()

    def test_background_update_pipeline_boundary(self) -> None:
        rt = PeerMindRuntime(memory_dir=self.mem_dir, index_db=self.db_path)
        bg = BackgroundUpdatePipeline(
            writeback=rt.writeback,
            index=rt.index,
            extractor=FakeExtractorLLM(),
        )
        try:
            rt.assemble_turn(
                session_id="sess-bg",
                turn_id="t1",
                user_prompt="Let's set telemetry retention to 30 days.",
            )
            session = rt.index.load_session("sess-bg")
            assert session is not None
            job, fut = bg.submit_post_turn(
                session=session,
                turn_id="t1",
                user_prompt="Let's set telemetry retention to 30 days.",
                assistant_response="Noted.",
            )
            done_job = fut.result(timeout=5.0)
            self.assertEqual(done_job.status, "done")
            self.assertEqual(done_job.result["candidates_processed"], 1)

            stored_job = rt.index.get_job(job.job_id)
            self.assertIsNotNone(stored_job)
            self.assertEqual(stored_job.status, "done")

            # Immediately retrievable on next turn
            snap2 = rt.assemble_turn(
                session_id="sess-bg",
                turn_id="t2",
                user_prompt="What is our telemetry retention period?",
            )
            self.assertIn("30 days", snap2.compiled_context_text)
        finally:
            bg.shutdown(wait=True)
            rt.close()

    def test_restricted_gates_are_section_scoped_and_negations_do_not_open(self) -> None:
        mixed = self.mem_dir / "mixed.md"
        mixed.write_text("# Mixed\n\n## Topic One\n\nalpha private\n\n## Topic Two\n\nbeta private\n", encoding="utf-8")
        manifest_path = self.mem_dir / "manifest.yaml"
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        manifest.setdefault("files", {})["mixed.md"] = {"scope": "general"}
        manifest.setdefault("sections", {}).update({
            "mixed.md#Topic One": {"restricted": True, "open_patterns": ["alpha topic"]},
            "mixed.md#Topic Two": {"restricted": True, "open_patterns": ["beta topic"]},
        })
        manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
        rt = PeerMindRuntime(memory_dir=self.mem_dir, index_db=self.db_path)
        try:
            closed = rt.assemble_turn("gate", "t0", "Do not discuss the alpha topic")
            self.assertNotIn("mixed.md#Topic One", {r["id"] for r in closed.selected_records})
            self.assertNotIn("mixed.md#Topic Two", {r["id"] for r in closed.selected_records})

            opened = rt.assemble_turn("gate", "t1", "Please open the alpha topic")
            ids = {r["id"] for r in opened.selected_records}
            self.assertIn("mixed.md#Topic One", ids)
            self.assertNotIn("mixed.md#Topic Two", ids)
            self.assertEqual(
                {g["gate_id"] for g in opened.gate_decisions if g["status"] == "open"},
                {"mixed.md#Topic One"},
            )

            no_notebook = rt.assemble_turn("negative", "t0", "I have no notebook")
            self.assertNotIn("restricted-notebook.md#Private Journal Topic", {r["id"] for r in no_notebook.selected_records})
        finally:
            rt.close()

    def test_future_valid_from_is_excluded_and_turn_retries_are_idempotent(self) -> None:
        rt = PeerMindRuntime(memory_dir=self.mem_dir, index_db=self.db_path)
        try:
            future = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0).isoformat()
            rt.index.upsert_record(
                MemoryRecord(
                    id="future.md#Future",
                    store="peermind",
                    namespace="personal",
                    title="Future",
                    text="Future-only deployment fact",
                    triggers=["future deployment"],
                    valid_from=future,
                )
            )
            snap = rt.assemble_turn("validity", "t1", "Tell me about the future deployment fact")
            self.assertNotIn("future.md#Future", {r["id"] for r in snap.selected_records})
            self.assertTrue(any(e["id"] == "future.md#Future" and e["reason"] == "not_current_validity_window" for e in snap.excluded_records))

            first = rt.assemble_turn("retry", "same-turn", "Discuss Falcon context")
            retry = rt.assemble_turn("retry", "same-turn", "Discuss Falcon context")
            self.assertEqual(first.working_state_summary["turn_count"], 1)
            self.assertEqual(retry.working_state_summary["turn_count"], 1)
            self.assertEqual(len(retry.working_state_summary["working_notes"]), 0)
            state = rt.index.load_session("retry")
            assert state is not None
            self.assertEqual(state.turn_count, 1)
            self.assertEqual([t.turn_id for t in state.recent_turns], ["same-turn"])
        finally:
            rt.close()

    def test_index_sync_rolls_back_and_sets_busy_timeout(self) -> None:
        rt = PeerMindRuntime(memory_dir=self.mem_dir, index_db=self.db_path)
        try:
            before = rt.index.get_record("identity.md#Working Style")
            assert before is not None
            bad = MemoryRecord(
                id="bad.md#Bad",
                store="peermind",
                namespace="personal",
                title="Bad",
                text="bad",
                metadata={"not_json": object()},
            )
            with self.assertRaises(TypeError):
                rt.index.sync_store_records("peermind", [bad])
            self.assertEqual(rt.index.get_record("identity.md#Working Style").text, before.text)
            timeout = rt.index.conn.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(timeout, 5000)
        finally:
            rt.close()

    def test_production_runtime_rejects_ephemeral_index(self) -> None:
        with self.assertRaises(ValueError):
            PeerMindRuntime(
                memory_dir=self.mem_dir,
                index_db=":memory:",
                auto_sync=False,
                require_persistent_index=True,
            )

    def test_hierarchical_markdown_records_and_parent_policy_inheritance(self) -> None:
        patterns = self.mem_dir / "patterns.md"
        patterns.write_text(
            """# Patterns

## 2026-01-01

### Timing

First timing guidance for rollout.

## 2026-02-01

### Timing

Second timing guidance for rollback.

## Private Cluster

### Alpha

Alpha private pattern.

### Beta

Beta private pattern.

## Core Cluster

### Communication

Core communication pattern.

## Mixed Body

Parent-only text before the child.

### Child

Child-only text.
""",
            encoding="utf-8",
        )
        manifest_path = self.mem_dir / "manifest.yaml"
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        manifest.setdefault("files", {})["patterns.md"] = {}
        manifest.setdefault("sections", {}).update({
            "patterns.md#Private Cluster": {
                "restricted": True,
                "open_patterns": ["open private patterns"],
            },
            "patterns.md#Core Cluster": {"fixed_core": True},
        })
        manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

        title, parsed = parse_markdown_sections(patterns.read_text(encoding="utf-8"))
        self.assertEqual(title, "Patterns")
        parsed_ids = {heading for heading, _ in parsed}
        self.assertIn("2026-01-01 > Timing", parsed_ids)
        self.assertIn("2026-02-01 > Timing", parsed_ids)
        self.assertEqual(
            dict(parsed)["Mixed Body"],
            "Parent-only text before the child.",
        )
        self.assertEqual(dict(parsed)["Mixed Body > Child"], "Child-only text.")
        by_id = {record.id for record in PeerMindMarkdownStore(self.mem_dir).load_records()}
        self.assertNotIn("patterns.md#2026-01-01", by_id)

        records = PeerMindMarkdownStore(self.mem_dir).load_records()
        by_id = {record.id: record for record in records}
        self.assertIn("patterns.md#2026-01-01 > Timing", by_id)
        self.assertIn("patterns.md#2026-02-01 > Timing", by_id)
        self.assertEqual(
            by_id["patterns.md#2026-01-01 > Timing"].heading_path,
            "Patterns > 2026-01-01 > Timing",
        )
        self.assertIn("identity.md#Working Style", {record.id for record in records})

        rt = PeerMindRuntime(memory_dir=self.mem_dir, index_db=self.db_path)
        try:
            before = rt.assemble_turn("h3-private", "t0", "Tell me about alpha private pattern")
            before_ids = {record["id"] for record in before.selected_records}
            self.assertNotIn("patterns.md#Private Cluster > Alpha", before_ids)
            opened = rt.assemble_turn("h3-private", "t1", "Please open private patterns")
            opened_ids = {record["id"] for record in opened.selected_records}
            self.assertIn("patterns.md#Private Cluster > Alpha", opened_ids)
            self.assertIn("patterns.md#Private Cluster > Beta", opened_ids)

            core = rt.assemble_turn("h3-core", "t1", "Tell me the core communication pattern")
            core_ids = {record["id"] for record in core.selected_records}
            self.assertIn("patterns.md#Core Cluster > Communication", core_ids)
            self.assertEqual(
                next(record["section"] for record in core.selected_records if record["id"] == "patterns.md#Core Cluster > Communication"),
                "fixed_core",
            )
        finally:
            rt.close()

    def test_current_boost_and_section_gate_continuity(self) -> None:
        rt = PeerMindRuntime(memory_dir=self.mem_dir, index_db=self.db_path)
        try:
            old = MemoryRecord(
                id="decisions.md#Old Northstar Decision",
                store="peermind",
                namespace="personal",
                title="Old Northstar Decision",
                text="Northstar was previously accepted and retained.",
                triggers=["Northstar"],
                metadata={"current": False},
            )
            current = MemoryRecord(
                id="decisions.md#Current Northstar Decision",
                store="peermind",
                namespace="personal",
                title="Current Northstar Decision",
                text="Northstar is now scheduled to exit.",
                triggers=["Northstar"],
                metadata={"current": True},
            )
            rt.index.upsert_record(old)
            rt.index.upsert_record(current)
            hits, _, _ = rt.compiler.retriever.retrieve(
                "Northstar",
                SessionState(session_id="current-boost"),
                PolicyConfig(enable_lexical_fallback=False),
                store="peermind",
            )
            self.assertEqual(hits[0].record.id, current.id)
            self.assertIn("current:true", hits[0].reasons)

            gate_id = "notebook.md#Private Topic"
            secret = MemoryRecord(
                id=gate_id,
                store="peermind",
                namespace="personal",
                title="Private Topic",
                text="Synthetic private notebook detail.",
                restricted=True,
                open_triggers=["notebook"],
                gate_id=gate_id,
            )
            rt.index.upsert_record(secret)
            session = SessionState(session_id="gate-continuity")
            session.open_gates[gate_id] = GateState(
                gate_id=gate_id,
                opened_at="2026-01-01T00:00:00Z",
                opened_by_turn="t1",
                matched_trigger="notebook",
            )
            hits, _, _ = rt.compiler.retriever.retrieve(
                "why does that matter",
                session,
                PolicyConfig(enable_lexical_fallback=False),
                store="peermind",
            )
            self.assertIn(gate_id, {hit.record.id for hit in hits})
            self.assertIn("open_gate_continuity:" + gate_id, hits[0].reasons)
        finally:
            rt.close()

    def test_writeback_preserves_hierarchical_markdown(self) -> None:
        (self.mem_dir / "patterns.md").write_text(
            "# Patterns\n\n## Core Cluster\n\n### Communication\n\nDirect style.\n",
            encoding="utf-8",
        )
        rt = PeerMindRuntime(memory_dir=self.mem_dir, index_db=self.db_path)
        try:
            result = rt.apply_writeback(MemoryCandidate(
                operation="create",
                target_file="patterns.md",
                section_heading="Core Cluster > Retrieval Rule",
                text="Retrieve dynamically.",
                scope="patterns",
            ))
            self.assertTrue(result.ok, result.errors)
            raw = (self.mem_dir / "patterns.md").read_text(encoding="utf-8")
            self.assertIn("## Core Cluster", raw)
            self.assertIn("### Communication", raw)
            self.assertIn("### Retrieval Rule", raw)
            ids = {record.id for record in rt.memory_store.load_records()}
            self.assertIn("patterns.md#Core Cluster > Communication", ids)
            self.assertIn("patterns.md#Core Cluster > Retrieval Rule", ids)
        finally:
            rt.close()

    def test_manifest_disabled_file_is_not_indexed(self) -> None:
        (self.mem_dir / "disabled.md").write_text(
            "# Disabled\n\n## Secret\n\nThis record must not be indexed.\n",
            encoding="utf-8",
        )
        manifest_path = self.mem_dir / "manifest.yaml"
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        manifest.setdefault("files", {})["disabled.md"] = {"enabled": False}
        manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
        ids = {record.id for record in PeerMindMarkdownStore(self.mem_dir).load_records()}
        self.assertNotIn("disabled.md#Secret", ids)
        self.assertIn("identity.md#Working Style", ids)

    def test_cli_end_to_end_and_error_handling(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT)

        # title command
        p_title = subprocess.run(
            [
                sys.executable,
                "-m",
                "peermind_runtime.cli",
                "title",
                "--prompt",
                "Can we review Project Falcon rollback criteria?",
            ],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        title_json = json.loads(p_title.stdout)
        self.assertTrue(title_json["ok"])
        self.assertFalse(title_json["inference_used"])
        self.assertEqual(title_json["title"], "Review Project Falcon rollback criteria")

        # assemble command
        p_asm = subprocess.run(
            [
                sys.executable,
                "-m",
                "peermind_runtime.cli",
                "assemble",
                "--memory-dir",
                str(self.mem_dir),
                "--index-db",
                str(self.db_path),
                "--reference-dir",
                str(self.ref_dir),
                "--session-id",
                "cli-sess",
                "--turn-id",
                "t1",
                "--prompt",
                "Which deployment strategy did I choose for Project Falcon?",
            ],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        asm_json = json.loads(p_asm.stdout)
        self.assertTrue(asm_json["ok"])
        self.assertIn("Use Green Deployments for Falcon", asm_json["snapshot"]["compiled_context_text"])

        # missing memory dir -> non-zero exit with structured JSON error
        p_err = subprocess.run(
            [
                sys.executable,
                "-m",
                "peermind_runtime.cli",
                "assemble",
                "--memory-dir",
                str(self.tmpdir / "does-not-exist"),
                "--index-db",
                str(self.db_path),
                "--session-id",
                "cli-err",
                "--turn-id",
                "t1",
                "--prompt",
                "hello",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(p_err.returncode, 0)
        err_json = json.loads(p_err.stdout)
        self.assertFalse(err_json["ok"])
        self.assertIn("error", err_json)

    def test_typo_recovery_conversational_stopwords_and_static_dynamic_split(self) -> None:
        rt = PeerMindRuntime(memory_dir=self.mem_dir, index_db=self.db_path)
        try:
            rt.index.upsert_record(
                MemoryRecord(
                    id="decisions.md#Structured Retrieval Architecture",
                    store="peermind",
                    namespace="personal",
                    title="Structured Retrieval Architecture",
                    text="Structured memory retrieval pipeline uses SQLite FTS5.",
                    source_path="decisions.md",
                    scope="decisions",
                )
            )
            snap = rt.assemble_turn(
                session_id="sess-typo",
                turn_id="t1",
                user_prompt="I am curious how you are retreiving sturcutred info going forward",
            )
            selected_ids = {r["id"] for r in snap.selected_records}
            self.assertIn("decisions.md#Structured Retrieval Architecture", selected_ids)
            topics = snap.working_state_summary["active_topics"]
            self.assertNotIn("curious", topics)
            self.assertNotIn("going", topics)
            self.assertNotIn("info", topics)
            self.assertIn("## Fixed Core Context", snap.static_context_text)
            self.assertNotIn("## Session Working State", snap.static_context_text)
            self.assertIn("## Session Working State", snap.dynamic_context_text)
            self.assertNotIn("## Fixed Core Context", snap.dynamic_context_text)
        finally:
            rt.close()

    def test_recursive_reference_card_store_nested_subdirs_and_non_collision(self) -> None:
        ref_root = self.tmpdir / "nested-ref"
        (ref_root / "runbooks" / "db").mkdir(parents=True)
        (ref_root / "a").mkdir(parents=True)
        (ref_root / "b").mkdir(parents=True)
        (ref_root / "top.md").write_text("# Top\n\n## Top Card\nTop-level reference.\n", encoding="utf-8")
        (ref_root / "runbooks" / "db" / "failover.md").write_text(
            "# Failover\n\n## Primary Switch\nPromote replica.\n", encoding="utf-8"
        )
        (ref_root / "a" / "guide.md").write_text("# Guide A\n\n## Overview\nAlpha guide.\n", encoding="utf-8")
        (ref_root / "b" / "guide.md").write_text("# Guide B\n\n## Overview\nBeta guide.\n", encoding="utf-8")

        store = ReferenceCardStore(ref_root)
        records = store.load_records()
        by_id = {r.id: r for r in records}

        self.assertIn("top.md#Top Card", by_id)
        self.assertIn("runbooks/db/failover.md#Primary Switch", by_id)
        self.assertIn("a/guide.md#Overview", by_id)
        self.assertIn("b/guide.md#Overview", by_id)

        self.assertEqual(by_id["runbooks/db/failover.md#Primary Switch"].source_path, "runbooks/db/failover.md")
        self.assertIn("failover", by_id["runbooks/db/failover.md#Primary Switch"].tags)
        self.assertIn("runbooks", by_id["runbooks/db/failover.md#Primary Switch"].tags)
        self.assertIn("db", by_id["runbooks/db/failover.md#Primary Switch"].tags)
        self.assertNotEqual(by_id["a/guide.md#Overview"].text, by_id["b/guide.md#Overview"].text)
        self.assertNotIn("a", by_id["top.md#Top Card"].tags)

        # Default PeerMindMarkdownStore remains non-recursive so sessions/ and notes/ are never scanned.
        non_recursive = PeerMindMarkdownStore(ref_root)
        self.assertEqual([r.id for r in non_recursive.load_records()], ["top.md#Top Card"])

    def test_manifest_driven_post_turn_targets(self) -> None:
        custom_dir = self.tmpdir / "custom-mem"
        custom_dir.mkdir(parents=True)
        (custom_dir / "context.md").write_text("# Context\n\n## Current\nActive context.\n", encoding="utf-8")
        (custom_dir / "projects.md").write_text("# Projects\n\n## Alpha\nProject Alpha.\n", encoding="utf-8")
        (custom_dir / "incidents.md").write_text("# Incidents\n\n## Outage\nResolved outage.\n", encoding="utf-8")
        (custom_dir / "README.md").write_text("# README\n\n## Intro\nDocs only.\n", encoding="utf-8")
        (custom_dir / "manifest.yaml").write_text(
            yaml.safe_dump({
                "version": 1,
                "files": {
                    "context.md": {"scope": "current", "enabled": True, "restricted": False},
                    "projects.md": {"scope": "projects", "enabled": True, "restricted": False},
                    "incidents.md": {"scope": "incidents", "enabled": True, "restricted": False},
                    "README.md": {"scope": "docs", "enabled": False, "restricted": False},
                },
            }),
            encoding="utf-8",
        )
        rt = PeerMindRuntime(memory_dir=custom_dir, index_db=self.tmpdir / "custom.sqlite")
        try:
            allowed_files, allowed_scopes, restricted_files = _resolve_post_turn_targets(rt)
            self.assertEqual(allowed_files, {"context.md", "projects.md", "incidents.md"})
            self.assertEqual(restricted_files, {"README.md", "cheri.md"})
            self.assertIn("incidents", allowed_scopes)
            self.assertIn("decisions", allowed_scopes)
        finally:
            rt.close()

        empty_dir = self.tmpdir / "empty-mem"
        empty_dir.mkdir(parents=True)
        (empty_dir / "decisions.md").write_text("# Decisions\n\n## One\nText.\n", encoding="utf-8")
        rt_empty = PeerMindRuntime(memory_dir=empty_dir, index_db=self.tmpdir / "empty.sqlite")
        try:
            allowed_files, _allowed_scopes, restricted_files = _resolve_post_turn_targets(rt_empty)
            self.assertEqual(allowed_files, _DEFAULT_ALLOWED_TARGET_FILES)
            self.assertEqual(restricted_files, {"cheri.md"})
        finally:
            rt_empty.close()

    def test_post_turn_git_local_commits_without_remote(self) -> None:
        local_dir = self.tmpdir / "local-git-mem"
        local_dir.mkdir(parents=True)
        (local_dir / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
        (local_dir / "manifest.yaml").write_text(
            "version: 1\nfiles:\n  decisions.md:\n    scope: decisions\nsections: {}\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-b", "main"], cwd=local_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Init User"], cwd=local_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "init@example.invalid"], cwd=local_dir, check=True, capture_output=True)
        subprocess.run(["git", "add", "."], cwd=local_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "initial"], cwd=local_dir, check=True, capture_output=True)

        index_db = self.tmpdir / "local-git.sqlite"
        candidate = MemoryCandidate(
            operation="create",
            target_file="decisions.md",
            section_heading="Local Only Sync",
            text="Use OneDrive for folder sync and local git without a remote.",
            scope="decisions",
            triggers=["onedrive", "local git"],
        )
        extraction = TurnExtractionResult(candidates=[candidate], session_note=None)

        buf = io.StringIO()
        with patch(
            "peermind_runtime.cli.OpenAICompatibleMemoryExtractor.extract_turn",
            return_value=extraction,
        ):
            with redirect_stdout(buf):
                rc = cli_main([
                    "--require-persistent-index",
                    "post-turn",
                    "--memory-dir", str(local_dir),
                    "--index-db", str(index_db),
                    "--session-id", "s-local-git",
                    "--turn-id", "t-1",
                    "--prompt", "How do we sync memory?",
                    "--response", "We use OneDrive and local git.",
                    "--git-local",
                ])

        self.assertEqual(rc, 0, buf.getvalue())
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["write_count"], 1)
        git_sync = payload["writeback_results"][0]["git_sync"]
        self.assertTrue(git_sync["committed"])
        self.assertFalse(git_sync["pushed"])

        status = subprocess.run(["git", "status", "--porcelain"], cwd=local_dir, check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(status, "")
        author = subprocess.run(["git", "log", "-1", "--format=%an <%ae>"], cwd=local_dir, check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(author, "PeerMind <peermind@local>")


if __name__ == "__main__":
    unittest.main()
