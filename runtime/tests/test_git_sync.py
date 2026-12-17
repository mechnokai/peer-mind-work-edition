from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest

from context_engine.index import ContextIndex
from context_engine.models import MemoryCandidate
from context_engine.writeback import GitSyncAdapter, WriteBackPipeline
from peermind_adapter.manifest import PeerMindManifest
from peermind_adapter.markdown_store import PeerMindMarkdownStore
from peermind_adapter.session_notes import SessionNoteWriter


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


class GitSyncSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="peermind-git-sync-")
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "main")
        git(self.repo, "config", "user.name", "Synthetic Test")
        git(self.repo, "config", "user.email", "synthetic@example.invalid")
        (self.repo / "memory.md").write_text("initial\n", encoding="utf-8")
        git(self.repo, "add", "memory.md")
        git(self.repo, "commit", "-m", "initial")
        self.initial_head = git(self.repo, "rev-parse", "HEAD")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_remote_requires_explicit_production(self) -> None:
        with self.assertRaisesRegex(ValueError, "production=True"):
            GitSyncAdapter(self.repo, remote="origin", production=False)

    def test_rejected_push_resets_local_commit_to_pre_write_head(self) -> None:
        remote = self.root / "remote.git"
        remote.mkdir()
        git(remote, "init", "--bare")
        git(self.repo, "remote", "add", "origin", str(remote))
        git(self.repo, "push", "-u", "origin", "main")

        other = self.root / "other"
        git(self.root, "clone", str(remote), str(other))
        git(other, "config", "user.name", "Other Synthetic")
        git(other, "config", "user.email", "other@example.invalid")
        (other / "remote-change.md").write_text("remote advanced\n", encoding="utf-8")
        git(other, "add", "remote-change.md")
        git(other, "commit", "-m", "remote advanced")
        git(other, "push", "origin", "main")

        (self.repo / "memory.md").write_text("local candidate\n", encoding="utf-8")
        adapter = GitSyncAdapter(
            self.repo,
            remote="origin",
            author_name="Synthetic Test",
            author_email="synthetic@example.invalid",
            production=True,
        )
        with self.assertRaises(subprocess.CalledProcessError):
            adapter.sync_after_write("candidate", paths=["memory.md"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.initial_head)

    def test_writeback_stages_manifest_and_leaves_clean_git_tree(self) -> None:
        (self.repo / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
        (self.repo / "manifest.yaml").write_text(
            "version: 1\nfiles:\n  decisions.md:\n    scope: decisions\nsections: {}\n",
            encoding="utf-8",
        )
        git(self.repo, "add", "decisions.md", "manifest.yaml")
        git(self.repo, "commit", "-m", "add decisions")

        store = PeerMindMarkdownStore(self.repo)
        idx = ContextIndex(self.root / "index.sqlite")
        try:
            idx.sync_store_records("peermind", store.load_records(), change_reason="init")
            wb = WriteBackPipeline(
                store=store,
                index=idx,
                git_sync=GitSyncAdapter(
                    self.repo,
                    author_name="Synthetic Test",
                    author_email="synthetic@example.invalid",
                ),
            )
            res = wb.apply(
                MemoryCandidate(
                    operation="create",
                    target_file="decisions.md",
                    section_heading="Clean Tree Choice",
                    text="Manifest updates must be committed with Markdown changes.",
                    scope="decisions",
                    triggers=["clean tree"],
                )
            )
            self.assertTrue(res.ok, res.errors)
            self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        finally:
            idx.close()

    def test_session_note_writer_appends_dedups_and_sanitizes_dashes(self) -> None:
        writer = SessionNoteWriter(self.repo)
        rel, wrote, _ = writer.append_note(
            heading="Runtime Cleanup",
            summary="Fixed manifest staging \u2014 no dirty tree remains.",
            date_str="2026-12-02",
        )
        self.assertEqual(rel, "sessions/2026-12-02.md")
        self.assertTrue(wrote)
        rel2, wrote2, _ = writer.append_note(
            heading="Runtime Cleanup",
            summary="Fixed manifest staging \u2014 no dirty tree remains.",
            date_str="2026-12-02",
        )
        self.assertEqual(rel2, "sessions/2026-12-02.md")
        self.assertFalse(wrote2)
        content = (self.repo / rel).read_text(encoding="utf-8")
        self.assertNotIn("\u2014", content)
        self.assertIn("## Runtime Cleanup", content)
        self.assertEqual(content.count("Fixed manifest staging"), 1)

    def test_manifest_preserves_iso_datetime_format(self) -> None:
        mpath = self.repo / "manifest.yaml"
        mpath.write_text(
            "version: 1\nfiles: {}\nsections:\n  decisions.md#Old:\n    valid_to: 2026-11-27T00:00:00Z\n",
            encoding="utf-8",
        )
        loaded = PeerMindManifest.load(mpath)
        self.assertEqual(loaded.sections["decisions.md#Old"].valid_to, "2026-11-27T00:00:00+00:00")


if __name__ == "__main__":
    unittest.main()
