"""Acceptance test suite covering all 10 SPEC.md requirements on synthetic fixtures."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from context_engine.models import MemoryCandidate, MemoryRecord, PolicyConfig
from context_engine.tokenizer import estimate_tokens
from context_engine.writeback import DryRunGitSync, LocalSyntheticGitSync
from peermind_runtime.runtime import PeerMindRuntime, generate_deterministic_title

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_MEMORY = PROJECT_ROOT / "fixtures" / "memory"
FIXTURES_REFERENCE = PROJECT_ROOT / "fixtures" / "reference"
FIXTURES_TURNS = PROJECT_ROOT / "fixtures" / "session" / "turns.json"


class TestPeerMindAcceptance(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="peermind-test-"))
        self.mem_dir = self.tmpdir / "memory"
        self.ref_dir = self.tmpdir / "reference"
        shutil.copytree(FIXTURES_MEMORY, self.mem_dir)
        shutil.copytree(FIXTURES_REFERENCE, self.ref_dir)
        self.db_path = self.tmpdir / "index.sqlite"
        self.turns = json.loads(FIXTURES_TURNS.read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_01_cold_assembly_returns_fixed_core_and_relevant_memory_without_tool_calls(self) -> None:
        rt = PeerMindRuntime(
            memory_dir=self.mem_dir,
            index_db=self.db_path,
            reference_dir=self.ref_dir,
        )
        try:
            snap = rt.assemble_turn(
                session_id="sess-cold",
                turn_id=self.turns[0]["id"],
                user_prompt=self.turns[0]["text"],
            )
            selected_ids = {r["id"] for r in snap.selected_records}
            self.assertIn("identity.md#Working Style", selected_ids)
            self.assertIn("current-context.md#Project Falcon", selected_ids)
            self.assertIn("decisions.md#Use Green Deployments for Falcon", selected_ids)
            self.assertNotIn("decisions.md#Use Blue Deployments for Falcon", selected_ids)
            self.assertIn("green deployments", snap.compiled_context_text.lower())
        finally:
            rt.close()

    def test_02_and_03_topic_change_and_coherent_working_state(self) -> None:
        rt = PeerMindRuntime(
            memory_dir=self.mem_dir,
            index_db=self.db_path,
            reference_dir=self.ref_dir,
        )
        try:
            snap1 = rt.assemble_turn(
                session_id="sess-topic",
                turn_id=self.turns[0]["id"],
                user_prompt=self.turns[0]["text"],
                working_note="Evaluating Project Falcon cutover readiness",
            )
            snap2 = rt.assemble_turn(
                session_id="sess-topic",
                turn_id=self.turns[1]["id"],
                user_prompt=self.turns[1]["text"],
            )
            retrieved1 = [
                r for r in snap1.selected_records if r["section"] == "retrieved_memories"
            ]
            retrieved2 = [
                r for r in snap2.selected_records if r["section"] == "retrieved_memories"
            ]
            self.assertIn(
                "decisions.md#Use Green Deployments for Falcon",
                {r["id"] for r in retrieved1},
            )
            self.assertEqual(retrieved2[0]["id"], "relationships.md#Morgan")
            self.assertIn("exact_trigger:Morgan", retrieved2[0]["reasons"])

            # Topic shift to a completely distinct person (Riley) retrieves Riley only on that turn
            self.assertNotIn("relationships.md#Riley", {r["id"] for r in snap1.selected_records})
            snap3 = rt.assemble_turn(
                session_id="sess-topic",
                turn_id="turn-riley",
                user_prompt="Who maintains the reference-card collection, Riley?",
            )
            retrieved3 = [
                r for r in snap3.selected_records if r["section"] == "retrieved_memories"
            ]
            self.assertEqual(retrieved3[0]["id"], "relationships.md#Riley")

            # Working state stays coherent across topic shifts
            self.assertEqual(snap3.working_state_summary["turn_count"], 3)
            self.assertIn(
                "Evaluating Project Falcon cutover readiness",
                snap3.working_state_summary["working_notes"],
            )
            self.assertIn("riley", snap3.working_state_summary["active_topics"])
            self.assertIn("## Session Working State", snap3.compiled_context_text)
        finally:
            rt.close()

    def test_04_superseded_decision_excluded_but_inspectable_as_history(self) -> None:
        rt = PeerMindRuntime(memory_dir=self.mem_dir, index_db=self.db_path)
        try:
            snap = rt.assemble_turn(
                session_id="sess-sup",
                turn_id="turn-blue",
                user_prompt="Tell me about blue deployments for Project Falcon",
            )
            selected_ids = {r["id"] for r in snap.selected_records}
            excluded_map = {r["id"]: r["reason"] for r in snap.excluded_records}

            self.assertNotIn("decisions.md#Use Blue Deployments for Falcon", selected_ids)
            self.assertIn("decisions.md#Use Green Deployments for Falcon", selected_ids)
            self.assertIn("decisions.md#Use Blue Deployments for Falcon", excluded_map)
            self.assertTrue(
                excluded_map["decisions.md#Use Blue Deployments for Falcon"].startswith(
                    "superseded_by:"
                )
            )

            # Still inspectable via history API
            history = rt.inspect_history()
            sup_ids = {r["id"] for r in history["superseded_records"]}
            self.assertIn("decisions.md#Use Blue Deployments for Falcon", sup_ids)

            rec_hist = rt.inspect_history(
                record_id="decisions.md#Use Blue Deployments for Falcon"
            )
            self.assertIsNotNone(rec_hist["record"])
            self.assertGreaterEqual(len(rec_hist["revisions"]), 1)
        finally:
            rt.close()

    def test_05_restricted_gate_closed_then_opened_and_persisted_for_pronouns(self) -> None:
        rt = PeerMindRuntime(memory_dir=self.mem_dir, index_db=self.db_path)
        try:
            # Before gate opens: even with keyword overlap ("paper", "journal"), must stay closed
            snap_before = rt.assemble_turn(
                session_id="sess-priv",
                turn_id="turn-0",
                user_prompt="Does Alex keep a paper journal?",
            )
            self.assertNotIn(
                "restricted-notebook.md#Private Journal Topic",
                {r["id"] for r in snap_before.selected_records},
            )
            self.assertNotIn("reflective writing", snap_before.compiled_context_text.lower())
            self.assertTrue(
                any(
                    g["gate_id"] == "restricted-notebook.md#Private Journal Topic" and g["status"] == "closed"
                    for g in snap_before.gate_decisions
                )
            )

            # Turn 3 explicitly opens the permitted topic
            snap_open = rt.assemble_turn(
                session_id="sess-priv",
                turn_id=self.turns[2]["id"],
                user_prompt=self.turns[2]["text"],
            )
            self.assertIn(
                "restricted-notebook.md#Private Journal Topic",
                {r["id"] for r in snap_open.selected_records},
            )
            self.assertTrue(
                any(
                    g["gate_id"] == "restricted-notebook.md#Private Journal Topic"
                    and g["status"] == "open"
                    and g["reason"] == "opened_by_explicit_trigger"
                    for g in snap_open.gate_decisions
                )
            )

            # Turn 4 pronoun-only follow-up retains gate and content
            snap_followup = rt.assemble_turn(
                session_id="sess-priv",
                turn_id=self.turns[3]["id"],
                user_prompt=self.turns[3]["text"],
            )
            self.assertIn(
                "restricted-notebook.md#Private Journal Topic",
                {r["id"] for r in snap_followup.selected_records},
            )
            self.assertTrue(
                any(
                    g["gate_id"] == "restricted-notebook.md#Private Journal Topic"
                    and g["status"] == "open"
                    and g["reason"] == "persisted_from_earlier_turn"
                    for g in snap_followup.gate_decisions
                )
            )

            # Separate session must still have the gate closed
            snap_other = rt.assemble_turn(
                session_id="sess-other",
                turn_id="turn-1",
                user_prompt=self.turns[3]["text"],
            )
            self.assertNotIn(
                "restricted-notebook.md#Private Journal Topic",
                {r["id"] for r in snap_other.selected_records},
            )
        finally:
            rt.close()

    def test_06_writeback_and_reindex_retrievable_next_turn_plus_synthetic_git(self) -> None:
        # Exercise DryRunGitSync first
        dry_git = DryRunGitSync()
        rt = PeerMindRuntime(
            memory_dir=self.mem_dir,
            index_db=self.db_path,
            git_sync=dry_git,
        )
        try:
            snap_before = rt.assemble_turn(
                session_id="sess-wb",
                turn_id="t1",
                user_prompt="What is our canary rollout window for Project Falcon?",
            )
            self.assertNotIn(
                "decisions.md#Canary Rollout Window for Falcon",
                {r["id"] for r in snap_before.selected_records},
            )
            self.assertNotIn("45 minutes", snap_before.compiled_context_text.lower())

            cand = MemoryCandidate(
                operation="create",
                target_file="decisions.md",
                section_heading="Canary Rollout Window for Falcon",
                text="Alex decided Project Falcon canary rollouts run for 45 minutes with automated rollback.",
                scope="decisions",
                triggers=["canary rollout", "canary"],
                tags=["falcon", "deployment"],
                reason="recorded synthetic canary policy",
            )
            res = rt.apply_writeback(cand, session_id="sess-wb")
            self.assertTrue(res.ok, res.errors)
            self.assertEqual(res.record_id, "decisions.md#Canary Rollout Window for Falcon")
            self.assertEqual(res.git_sync["mode"], "dry_run")
            self.assertEqual(len(dry_git.events), 1)

            # Next turn in the SAME session immediately retrieves the newly written memory
            snap_after = rt.assemble_turn(
                session_id="sess-wb",
                turn_id="t2",
                user_prompt="What is our canary rollout window for Project Falcon?",
            )
            self.assertIn(
                "decisions.md#Canary Rollout Window for Falcon",
                {r["id"] for r in snap_after.selected_records},
            )
            self.assertIn("45 minutes", snap_after.compiled_context_text)

            # Also test supersede write-back
            sup_cand = MemoryCandidate(
                operation="supersede",
                target_file="decisions.md",
                section_heading="Canary Rollout Window 90m for Falcon",
                text="Alex extended the Project Falcon canary rollout window to 90 minutes.",
                scope="decisions",
                supersedes_id="decisions.md#Canary Rollout Window for Falcon",
                triggers=["canary rollout"],
                reason="extended canary window",
            )
            sup_res = rt.apply_writeback(sup_cand, session_id="sess-wb")
            self.assertTrue(sup_res.ok, sup_res.errors)

            snap_sup = rt.assemble_turn(
                session_id="sess-wb",
                turn_id="t3",
                user_prompt="What is the current canary rollout window?",
            )
            selected_ids = {r["id"] for r in snap_sup.selected_records}
            self.assertIn("decisions.md#Canary Rollout Window 90m for Falcon", selected_ids)
            self.assertNotIn("decisions.md#Canary Rollout Window for Falcon", selected_ids)
        finally:
            rt.close()

        # Exercise LocalSyntheticGitSync in an isolated temporary synthetic git repo
        git_mem_dir = self.tmpdir / "synthetic-git-mem"
        shutil.copytree(FIXTURES_MEMORY, git_mem_dir)
        subprocess.run(["git", "init"], cwd=str(git_mem_dir), check=True, capture_output=True)
        subprocess.run(["git", "add", "."], cwd=str(git_mem_dir), check=True, capture_output=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Synthetic Test User",
                "-c",
                "user.email=synthetic-test@example.invalid",
                "commit",
                "-m",
                "initial synthetic fixture",
            ],
            cwd=str(git_mem_dir),
            check=True,
            capture_output=True,
        )
        local_git = LocalSyntheticGitSync(git_mem_dir)
        rt2 = PeerMindRuntime(
            memory_dir=git_mem_dir,
            index_db=self.tmpdir / "git-index.sqlite",
            git_sync=local_git,
        )
        try:
            res2 = rt2.apply_writeback(
                MemoryCandidate(
                    operation="create",
                    target_file="decisions.md",
                    section_heading="Synthetic Git Test Decision",
                    text="Confirmed local synthetic git commit path without remote.",
                    scope="decisions",
                )
            )
            self.assertTrue(res2.ok)
            self.assertTrue(res2.git_sync["committed"])
            self.assertFalse(res2.git_sync["pushed"])
            self.assertTrue(res2.git_sync.get("commit_sha"))
        finally:
            rt2.close()

    def test_07_token_budgets_exact_accounting_and_deduplication(self) -> None:
        rt = PeerMindRuntime(memory_dir=self.mem_dir, index_db=self.db_path)
        try:
            # Add 25 overlapping synthetic records plus a duplicate body record
            for i in range(25):
                rt.index.upsert_record(
                    MemoryRecord(
                        id=f"synthetic.md#Falcon Note {i:02d}",
                        store="peermind",
                        namespace="personal",
                        title=f"Falcon Note {i:02d}",
                        text=f"Project Falcon green deployment synthetic note number {i:02d}. " * 8,
                        source_path="synthetic.md",
                        heading_path=f"Synthetic > Falcon Note {i:02d}",
                        triggers=["falcon", "green deployment"],
                        scope="decisions",
                    )
                )
            # Duplicate content body under a different ID
            rt.index.upsert_record(
                MemoryRecord(
                    id="synthetic.md#Falcon Note Duplicate",
                    store="peermind",
                    namespace="personal",
                    title="Falcon Note Duplicate",
                    text="Project Falcon green deployment synthetic note number 00. " * 8,
                    source_path="synthetic.md",
                    heading_path="Synthetic > Falcon Note Duplicate",
                    triggers=["falcon", "green deployment"],
                    scope="decisions",
                )
            )

            cfg = PolicyConfig(
                total_budget=650,
                fixed_core_budget=250,
                working_state_budget=120,
                retrieved_memories_budget=220,
                reference_cards_budget=60,
                max_retrieved_records=20,
            )
            snap = rt.assemble_turn(
                session_id="sess-budget",
                turn_id="t1",
                user_prompt="Summarize Falcon green deployment notes",
                config=cfg,
            )

            self.assertLessEqual(snap.total_tokens, cfg.total_budget)
            for sec, used in snap.section_tokens.items():
                self.assertLessEqual(used, cfg.section_budgets()[sec])

            # Exact accounting verification against emitted text
            expected_context_tokens = estimate_tokens(snap.compiled_context_text)
            self.assertEqual(snap.total_tokens, expected_context_tokens + snap.prefill_tokens)
            self.assertEqual(
                sum(snap.section_tokens.values()) + snap.framing_tokens + snap.prefill_tokens,
                snap.total_tokens,
            )

            # Verify no duplicate IDs in selected records
            selected_ids = [r["id"] for r in snap.selected_records]
            self.assertEqual(len(selected_ids), len(set(selected_ids)))
            # Verify budget truncation was explicitly recorded
            self.assertTrue(
                any(
                    e["reason"].startswith("budget_exceeded:")
                    for e in snap.excluded_records
                )
            )
        finally:
            rt.close()

    def test_08_inspectable_provenance_and_reproducible_snapshot(self) -> None:
        rt = PeerMindRuntime(
            memory_dir=self.mem_dir,
            index_db=self.db_path,
            reference_dir=self.ref_dir,
        )
        try:
            snap = rt.assemble_turn(
                session_id="sess-prov",
                turn_id="t1",
                user_prompt="Which deployment strategy did I choose for Project Falcon?",
            )
            self.assertTrue(snap.snapshot_id.startswith("snap-"))
            for rec in snap.selected_records:
                for key in ("id", "title", "store", "scope", "revision_id", "source_path", "heading_path", "score", "reasons"):
                    self.assertIn(key, rec)

            stored = rt.index.get_snapshot(snap.snapshot_id)
            self.assertIsNotNone(stored)
            self.assertEqual(stored["compiled_context_text"], snap.compiled_context_text)
            self.assertEqual(stored["selected_records"], snap.selected_records)
        finally:
            rt.close()

    def test_09_deterministic_title_without_inference(self) -> None:
        t1 = generate_deterministic_title("Which deployment strategy did I choose for Project Falcon?")
        t2 = generate_deterministic_title("Which deployment strategy did I choose for Project Falcon?")
        self.assertEqual(t1, t2)
        self.assertEqual(t1, "Deployment strategy did I choose for Project Falcon")
        self.assertEqual(generate_deterministic_title("   "), "Untitled Peer Session")

    def test_10_sanitization_hygiene_no_real_data_or_secrets(self) -> None:
        forbidden_tokens = [
            "marmonfoodservice",
            "transcore",
            "mechnokai",
            "sk-ant-",
            "sk-proj-",
            "ghp_",
            "AKIA",
        ]
        scanned = 0
        for path in PROJECT_ROOT.rglob("*"):
            if not path.is_file():
                continue
            if any(part in {"__pycache__", ".pytest_cache", "node_modules"} for part in path.parts):
                continue
            if path.suffix in {".sqlite", ".db", ".gz", ".pyc"}:
                continue
            if path.name == "test_acceptance_spec.py":
                continue
            text = path.read_text(encoding="utf-8", errors="ignore").lower()
            scanned += 1
            for tok in forbidden_tokens:
                self.assertNotIn(
                    tok.lower(),
                    text,
                    f"Forbidden token {tok!r} found in {path.relative_to(PROJECT_ROOT)}",
                )
        self.assertGreater(scanned, 10)


if __name__ == "__main__":
    unittest.main()
