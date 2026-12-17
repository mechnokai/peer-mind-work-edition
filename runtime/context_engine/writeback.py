"""Deterministic write-back, reindexing, git-sync interface, and non-blocking post-turn pipeline."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
import subprocess
import threading
from typing import Any
import uuid

from context_engine.index import ContextIndex
from context_engine.interfaces import (
    GitSyncAdapter,
    MemoryExtractorLLM,
    MemoryStoreAdapter,
)
from context_engine.models import (
    BackgroundJob,
    MemoryCandidate,
    SessionState,
    WriteBackResult,
    utc_now_iso,
)

VALID_OPERATIONS = {"create", "update", "supersede"}
VALID_SCOPES = {
    "core",
    "current",
    "decisions",
    "relationships",
    "restricted",
    "general",
    "history",
    "identity",
    "projects",
    "patterns",
    "lessons",
    "preferences",
    "constraints",
}


class DryRunGitSync:
    """Default safe GitSyncAdapter that records intended commits without touching git."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def sync_after_write(
        self, message: str, paths: list[str] | None = None
    ) -> dict[str, Any]:
        event = {
            "mode": "dry_run",
            "committed": False,
            "pushed": False,
            "message": message,
            "paths": list(paths or []),
            "timestamp": utc_now_iso(),
        }
        self.events.append(event)
        return event


class LocalSyntheticGitSync:
    """Local-only git sync adapter for synthetic fixture testing (never configures or pushes a real remote)."""

    def __init__(
        self,
        repo_dir: str | Path,
        author_name: str = "Synthetic Test User",
        author_email: str = "synthetic-test@example.invalid",
    ) -> None:
        self.repo_dir = Path(repo_dir).resolve()
        self.author_name = author_name
        self.author_email = author_email

    def sync_after_write(
        self, message: str, paths: list[str] | None = None
    ) -> dict[str, Any]:
        if not (self.repo_dir / ".git").exists():
            return {
                "mode": "local_synthetic",
                "committed": False,
                "pushed": False,
                "error": "not_a_git_repo",
            }
        add_targets = paths if paths else ["."]
        subprocess.run(
            ["git", "add", *add_targets],
            cwd=str(self.repo_dir),
            check=True,
            capture_output=True,
            text=True,
        )
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(self.repo_dir),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if not status:
            return {
                "mode": "local_synthetic",
                "committed": False,
                "pushed": False,
                "message": "no_changes",
            }
        subprocess.run(
            [
                "git",
                "-c",
                f"user.name={self.author_name}",
                "-c",
                f"user.email={self.author_email}",
                "commit",
                "-m",
                message,
            ],
            cwd=str(self.repo_dir),
            check=True,
            capture_output=True,
            text=True,
        )
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(self.repo_dir),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        return {
            "mode": "local_synthetic",
            "committed": True,
            "pushed": False,
            "commit_sha": sha,
            "message": message,
        }


class GitSyncAdapter:
    """Explicitly constructed git adapter. It never infers production credentials."""
    def __init__(self, repo_dir: str | Path, remote: str | None = None,
                 author_name: str = "PeerMind", author_email: str = "peermind@example.invalid",
                 committer_name: str | None = None, committer_email: str | None = None,
                 production: bool = False) -> None:
        if production and (not remote or not author_email or not author_name):
            raise ValueError("production git sync requires explicit remote and identity")
        if remote and not production:
            raise ValueError("remote git push requires explicit production=True")
        self.repo_dir, self.remote = Path(repo_dir).resolve(), remote
        self.author_name, self.author_email = author_name, author_email
        self.committer_name, self.committer_email = committer_name or author_name, committer_email or author_email
        self.production = production

    def _run(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(args, cwd=self.repo_dir, check=True, capture_output=True, text=True)

    def sync_after_write(self, message: str, paths: list[str] | None = None) -> dict[str, Any]:
        if not (self.repo_dir / ".git").exists(): raise RuntimeError("not a git repository")
        self._run(["git", "add", *(paths or ["."])])
        status = self._run(["git", "status", "--porcelain"]).stdout.strip()
        if not status: return {"mode": "git", "committed": False, "pushed": False, "message": "no_changes"}
        head_before = self._run(["git", "rev-parse", "HEAD"]).stdout.strip() if self.remote else None
        self._run(["git", "-c", f"user.name={self.author_name}", "-c", f"user.email={self.author_email}", "-c", f"committer.name={self.committer_name}", "-c", f"committer.email={self.committer_email}", "commit", "-m", message])
        pushed = False
        if self.remote:
            try:
                self._run(["git", "push", self.remote, "HEAD"])
                pushed = True
            except Exception:
                # A rejected push must not leave a local commit whose contents no
                # longer match the canonical files restored by WriteBackPipeline.
                self._run(["git", "reset", "--mixed", head_before])
                raise
        sha = self._run(["git", "rev-parse", "HEAD"]).stdout.strip()
        return {"mode": "git", "committed": True, "pushed": pushed, "commit_sha": sha, "message": message}


class WriteBackPipeline:
    """Validates structured MemoryCandidates, writes canonical Markdown, reindexes SQLite, and invokes GitSync."""

    def __init__(
        self,
        store: MemoryStoreAdapter,
        index: ContextIndex,
        git_sync: GitSyncAdapter | None = None,
    ) -> None:
        self.store = store
        self.index = index
        self.git_sync = git_sync or DryRunGitSync()
        self._lock = threading.RLock()

    def validate(self, candidate: MemoryCandidate) -> list[str]:
        errors: list[str] = []
        if getattr(self.store, "read_only", False):
            errors.append(f"Store '{self.store.store_name}' is read-only")
        if candidate.operation not in VALID_OPERATIONS:
            errors.append(f"Unsupported operation: {candidate.operation!r}")
        if not candidate.target_file or not candidate.target_file.endswith(".md"):
            errors.append("target_file must be a relative .md filename")
        if "/" in candidate.target_file or "\\" in candidate.target_file or ".." in candidate.target_file:
            errors.append("target_file must not contain path separators or traversal")
        if not candidate.section_heading or not candidate.section_heading.strip():
            errors.append("section_heading is required")
        if not candidate.text or not candidate.text.strip():
            errors.append("text is required")
        if candidate.restricted and candidate.scope == "general":
            errors.append("restricted candidates cannot use the general scope")
        if candidate.scope not in VALID_SCOPES:
            errors.append(f"Invalid scope: {candidate.scope!r}")
        if candidate.operation == "supersede":
            if not candidate.supersedes_id:
                errors.append("supersedes_id is required for supersede operation")
            elif self.index.get_record(candidate.supersedes_id) is None:
                errors.append(
                    f"supersedes_id {candidate.supersedes_id!r} does not exist in index"
                )
        if candidate.operation == "update":
            current = next((r for r in self.store.load_records() if r.id == candidate.record_id()), None)
            if current is None:
                errors.append("update requires an existing current target")
            elif candidate.expected_revision and current.revision_id != candidate.expected_revision:
                errors.append("stale expected_revision")
        return errors

    def apply(
        self,
        candidate: MemoryCandidate,
        session_id: str | None = None,
    ) -> WriteBackResult:
        errors = self.validate(candidate)
        if errors:
            return WriteBackResult(
                ok=False,
                operation=candidate.operation,
                record_id=candidate.record_id(),
                errors=errors,
            )

        with self._lock:
            snapshot = self.store.snapshot() if hasattr(self.store, "snapshot") else None
            old_records = self.store.load_records()
            try:
                written = self.store.apply_candidate(candidate)
                fresh_records = self.store.load_records()
                reindexed_count = self.index.sync_store_records(self.store.store_name, fresh_records, change_reason=f"writeback:{candidate.operation}")
            except Exception as exc:
                if snapshot is not None:
                    self.store.restore_snapshot(snapshot)
                    try: self.index.sync_store_records(self.store.store_name, old_records, change_reason="writeback:rollback")
                    except Exception: pass
                return WriteBackResult(False, candidate.operation, candidate.record_id(), errors=[f"writeback rolled back: {exc}"])

        # Bump store_revision on active session so plugin caches know memory changed
        if session_id:
            session = self.index.load_session(session_id)
            if session is not None:
                session.store_revision += 1
                self.index.save_session(session)

        commit_msg = (
            f"memory({candidate.operation}): {candidate.record_id()}"
            if not candidate.reason
            else f"memory({candidate.operation}): {candidate.record_id()} - {candidate.reason}"
        )
        try:
            if snapshot is not None and hasattr(self.store, "snapshot"):
                after_snapshot = self.store.snapshot()
                changed_paths = sorted(
                    path.name
                    for path, data in after_snapshot.items()
                    if data is not None and snapshot.get(path) != data
                )
            else:
                changed_paths = [candidate.target_file]
            if not changed_paths:
                changed_paths = [candidate.target_file]
            sync_info = self.git_sync.sync_after_write(message=commit_msg, paths=changed_paths)
        except Exception as exc:
            if snapshot is not None:
                self.store.restore_snapshot(snapshot)
                try: self.index.sync_store_records(self.store.store_name, old_records, change_reason="writeback:git_rollback")
                except Exception: pass
            return WriteBackResult(False, candidate.operation, candidate.record_id(), errors=[f"git sync failed, writeback rolled back: {exc}"])

        return WriteBackResult(
            ok=True,
            operation=candidate.operation,
            record_id=written.id,
            revision_id=written.revision_id,
            superseded_record_id=candidate.supersedes_id if candidate.operation == "supersede" else None,
            reindexed_count=reindexed_count,
            git_sync=sync_info,
            errors=[],
        )

    def restore_revision(self, record_id: str, revision_id: str, expected_revision: str | None = None) -> MemoryRecord:
        """Restore SQLite history through canonical Markdown, then reindex it."""
        revisions = self.index.list_revisions(record_id)
        target = next((r for r in revisions if r.revision_id == revision_id), None)
        current = self.index.get_record(record_id)
        if target is None: raise KeyError(f"Revision {revision_id!r} not found for {record_id!r}")
        canonical_records = self.store.load_records()
        # Index-only records are supported for callers that use ContextIndex as a
        # disposable fixture. Canonical records always take the path below.
        if not any(r.id == record_id for r in canonical_records):
            return self.index.restore_revision(record_id, revision_id)

        successor = None
        if current and current.superseded_by:
            successor = self.index.get_record(current.superseded_by)
            if successor is None:
                successor = next((r for r in canonical_records if r.id == current.superseded_by), None)
        if successor is not None:
            operation = "supersede"
            supersedes_id = successor.id
            expected = expected_revision or successor.revision_id
        elif current and not current.is_superseded():
            operation = "update"
            supersedes_id = None
            expected = expected_revision or current.revision_id
        else:
            operation = "create"
            supersedes_id = None
            expected = expected_revision

        candidate = MemoryCandidate(operation=operation, target_file=target.source_path,
            section_heading=record_id.split("#", 1)[1], text=target.text, scope=target.scope,
            triggers=list(target.triggers), tags=list(target.tags), restricted=target.restricted,
            fixed_core=target.fixed_core, expected_revision=expected, supersedes_id=supersedes_id,
            current=True, reason=f"restore:{revision_id}")
        result = self.apply(candidate)
        if not result.ok: raise RuntimeError("; ".join(result.errors))
        return self.index.get_record(record_id) or target


class BackgroundUpdatePipeline:
    """Non-blocking post-turn update boundary separating extraction from synchronous turn assembly."""

    def __init__(
        self,
        writeback: WriteBackPipeline,
        index: ContextIndex,
        extractor: MemoryExtractorLLM | None = None,
        max_workers: int = 2,
    ) -> None:
        self.writeback = writeback
        self.index = index
        self.extractor = extractor
        self._executor = ThreadPoolExecutor(max_workers=max_workers)

    def submit_post_turn(
        self,
        session: SessionState,
        turn_id: str,
        user_prompt: str,
        assistant_response: str,
        explicit_candidates: list[MemoryCandidate] | None = None,
    ) -> tuple[BackgroundJob, Future[BackgroundJob]]:
        """Submit non-blocking post-turn extraction + write-back job."""
        job = BackgroundJob(
            job_id=f"job-{uuid.uuid4().hex[:12]}",
            session_id=session.session_id,
            turn_id=turn_id,
            kind="post_turn_memory_update",
            status="queued",
        )
        self.index.save_job(job)

        def _run() -> BackgroundJob:
            job.status = "running"
            self.index.save_job(job)
            try:
                candidates = list(explicit_candidates or [])
                if not candidates and self.extractor is not None:
                    candidates = self.extractor.extract_candidates(
                        session=session,
                        user_prompt=user_prompt,
                        assistant_response=assistant_response,
                    )
                results = [
                    self.writeback.apply(c, session_id=session.session_id).to_dict()
                    for c in candidates
                ]
                job.status = "done"
                job.result = {
                    "candidates_processed": len(candidates),
                    "writeback_results": results,
                }
            except Exception as exc:  # pragma: no cover - defensive boundary
                job.status = "error"
                job.error = str(exc)
            self.index.save_job(job)
            return job

        future = self._executor.submit(_run)
        return job, future

    def shutdown(self, wait: bool = True) -> None:
        self._executor.shutdown(wait=wait)
