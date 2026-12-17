from __future__ import annotations

from pathlib import Path
import shutil
import tempfile
import unittest

from context_engine.models import MemoryCandidate
from context_engine.writeback import WriteBackPipeline
from context_engine.index import ContextIndex
from peermind_adapter.markdown_store import PeerMindMarkdownStore


class FailingGit:
    def sync_after_write(self, message: str, paths: list[str] | None = None):
        raise RuntimeError("synthetic git failure")


class WritebackSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        shutil.copytree(Path(__file__).parents[1] / "fixtures/memory", self.tmp / "memory")
        self.store = PeerMindMarkdownStore(self.tmp / "memory")
        self.index = ContextIndex(self.tmp / "index.sqlite")
        self.index.sync_store_records("peermind", self.store.load_records())

    def tearDown(self):
        self.index.close(); shutil.rmtree(self.tmp, ignore_errors=True)

    def test_create_and_update_compare_and_swap(self):
        pipe = WriteBackPipeline(self.store, self.index)
        candidate = MemoryCandidate("create", "decisions.md", "Safety Fact", "A safe fact", scope="decisions")
        self.assertTrue(pipe.apply(candidate).ok)
        self.assertFalse(pipe.apply(candidate).ok)
        rec = self.index.get_record(candidate.record_id()); assert rec
        stale = MemoryCandidate("update", "decisions.md", "Safety Fact", "new", scope="decisions", expected_revision="rev-stale")
        self.assertFalse(pipe.apply(stale).ok)

    def test_git_failure_restores_canonical_and_index(self):
        before = (self.tmp / "memory/decisions.md").read_bytes()
        pipe = WriteBackPipeline(self.store, self.index, FailingGit())
        result = pipe.apply(MemoryCandidate("create", "decisions.md", "Never Persist", "rollback me", scope="decisions"))
        self.assertFalse(result.ok)
        self.assertEqual((self.tmp / "memory/decisions.md").read_bytes(), before)
        self.assertIsNone(self.index.get_record("decisions.md#Never Persist"))

    def test_heading_and_protected_region_rejected(self):
        path = self.tmp / "memory/decisions.md"
        path.write_text(path.read_text() + "\n<!-- PEERMIND-PROTECTED: human -->\nkeep\n<!-- /PEERMIND-PROTECTED -->\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.store.apply_candidate(MemoryCandidate("create", "decisions.md", "Bad\n## Inject", "x", scope="decisions"))
        with self.assertRaises(ValueError):
            self.store.apply_candidate(MemoryCandidate("create", "decisions.md", "Bad Body", "## Inject", scope="decisions"))


if __name__ == "__main__":
    unittest.main()
