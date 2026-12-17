"""Disposable, rebuildable SQLite index with real FTS5 BM25 and append-only revision restoration."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from context_engine.models import (
    BackgroundJob,
    ContextSnapshot,
    MemoryRecord,
    RecordRevision,
    SessionState,
    content_hash,
    utc_now_iso,
)
from context_engine.tokenizer import estimate_tokens

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS records (
    id TEXT PRIMARY KEY,
    store TEXT NOT NULL,
    namespace TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    heading_path TEXT NOT NULL DEFAULT '',
    source_path TEXT NOT NULL DEFAULT '',
    triggers_json TEXT NOT NULL DEFAULT '[]',
    tags_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    valid_from TEXT,
    valid_to TEXT,
    superseded_by TEXT,
    supersedes_json TEXT NOT NULL DEFAULT '[]',
    sensitivity TEXT NOT NULL DEFAULT 'standard',
    scope TEXT NOT NULL DEFAULT 'general',
    fixed_core INTEGER NOT NULL DEFAULT 0,
    restricted INTEGER NOT NULL DEFAULT 0,
    open_triggers_json TEXT NOT NULL DEFAULT '[]',
    token_estimate INTEGER NOT NULL DEFAULT 0,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_records_store_scope ON records(store, scope);
CREATE INDEX IF NOT EXISTS idx_records_fixed_core ON records(fixed_core);

CREATE TABLE IF NOT EXISTS record_revisions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    revision_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    store TEXT NOT NULL,
    namespace TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    heading_path TEXT NOT NULL DEFAULT '',
    source_path TEXT NOT NULL DEFAULT '',
    triggers_json TEXT NOT NULL DEFAULT '[]',
    tags_json TEXT NOT NULL DEFAULT '[]',
    superseded_by TEXT,
    supersedes_json TEXT NOT NULL DEFAULT '[]',
    sensitivity TEXT NOT NULL DEFAULT 'standard',
    scope TEXT NOT NULL DEFAULT 'general',
    fixed_core INTEGER NOT NULL DEFAULT 0,
    restricted INTEGER NOT NULL DEFAULT 0,
    open_triggers_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    change_reason TEXT NOT NULL DEFAULT 'index_sync'
);

CREATE INDEX IF NOT EXISTS idx_record_revisions_rec ON record_revisions(record_id, seq);

CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(
    record_id UNINDEXED,
    store UNINDEXED,
    title,
    triggers,
    tags,
    text,
    tokenize = 'porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS trg_records_ai AFTER INSERT ON records BEGIN
    INSERT INTO records_fts(record_id, store, title, triggers, tags, text)
    VALUES (new.id, new.store, new.title, new.triggers_json, new.tags_json, new.text);
END;

CREATE TRIGGER IF NOT EXISTS trg_records_ad AFTER DELETE ON records BEGIN
    DELETE FROM records_fts WHERE record_id = old.id;
END;

CREATE TRIGGER IF NOT EXISTS trg_records_au AFTER UPDATE ON records BEGIN
    DELETE FROM records_fts WHERE record_id = old.id;
    INSERT INTO records_fts(record_id, store, title, triggers, tags, text)
    VALUES (new.id, new.store, new.title, new.triggers_json, new.tags_json, new.text);
END;

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    state_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS context_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_snapshots_session ON context_snapshots(session_id, created_at);

CREATE TABLE IF NOT EXISTS background_jobs (
    job_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class ContextIndex:
    """SQLite-backed derived index for memory records, FTS5 BM25, revisions, and sessions."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_SQL)
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self._lock = threading.RLock()
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def _row_to_record(self, row: sqlite3.Row) -> MemoryRecord:
        return MemoryRecord(
            id=row["id"],
            store=row["store"],
            namespace=row["namespace"],
            title=row["title"],
            text=row["text"],
            heading_path=row["heading_path"],
            source_path=row["source_path"],
            triggers=json.loads(row["triggers_json"]),
            tags=json.loads(row["tags_json"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            revision_id=row["revision_id"],
            valid_from=row["valid_from"],
            valid_to=row["valid_to"],
            superseded_by=row["superseded_by"],
            supersedes=json.loads(row["supersedes_json"]),
            sensitivity=row["sensitivity"],
            scope=row["scope"],
            fixed_core=bool(row["fixed_core"]),
            restricted=bool(row["restricted"]),
            open_triggers=json.loads(row["open_triggers_json"]),
            token_estimate=int(row["token_estimate"]),
            metadata=json.loads(row["metadata_json"]),
        )

    def _row_to_revision(self, row: sqlite3.Row) -> RecordRevision:
        return RecordRevision(
            revision_id=row["revision_id"],
            record_id=row["record_id"],
            store=row["store"],
            namespace=row["namespace"],
            title=row["title"],
            text=row["text"],
            heading_path=row["heading_path"],
            source_path=row["source_path"],
            triggers=json.loads(row["triggers_json"]),
            tags=json.loads(row["tags_json"]),
            superseded_by=row["superseded_by"],
            supersedes=json.loads(row["supersedes_json"]),
            sensitivity=row["sensitivity"],
            scope=row["scope"],
            fixed_core=bool(row["fixed_core"]),
            restricted=bool(row["restricted"]),
            open_triggers=json.loads(row["open_triggers_json"]),
            created_at=row["created_at"],
            change_reason=row["change_reason"],
        )

    def _record_revision(self, rec: MemoryRecord, change_reason: str) -> None:
        self.conn.execute(
            """
            INSERT INTO record_revisions (
                revision_id, record_id, store, namespace, title, text,
                heading_path, source_path, triggers_json, tags_json,
                superseded_by, supersedes_json, sensitivity, scope,
                fixed_core, restricted, open_triggers_json, created_at, change_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec.revision_id,
                rec.id,
                rec.store,
                rec.namespace,
                rec.title,
                rec.text,
                rec.heading_path,
                rec.source_path,
                json.dumps(rec.triggers),
                json.dumps(rec.tags),
                rec.superseded_by,
                json.dumps(rec.supersedes),
                rec.sensitivity,
                rec.scope,
                int(rec.fixed_core),
                int(rec.restricted),
                json.dumps(rec.open_triggers),
                utc_now_iso(),
                change_reason,
            ),
        )

    def upsert_record(self, rec: MemoryRecord, change_reason: str = "upsert") -> MemoryRecord:
        """Insert or update a record and append a revision whenever state changes."""
        with self._lock:
            return self._upsert_record(rec, change_reason, commit=True)

    def _upsert_record(self, rec: MemoryRecord, change_reason: str, commit: bool) -> MemoryRecord:
        existing_row = self.conn.execute(
            "SELECT * FROM records WHERE id = ?", (rec.id,)
        ).fetchone()

        if existing_row is None:
            self.conn.execute(
                """
                INSERT INTO records (
                    id, store, namespace, title, text, heading_path, source_path,
                    triggers_json, tags_json, created_at, updated_at, revision_id,
                    valid_from, valid_to, superseded_by, supersedes_json,
                    sensitivity, scope, fixed_core, restricted, open_triggers_json,
                    token_estimate, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec.id,
                    rec.store,
                    rec.namespace,
                    rec.title,
                    rec.text,
                    rec.heading_path,
                    rec.source_path,
                    json.dumps(rec.triggers),
                    json.dumps(rec.tags),
                    rec.created_at,
                    rec.updated_at,
                    rec.revision_id,
                    rec.valid_from,
                    rec.valid_to,
                    rec.superseded_by,
                    json.dumps(rec.supersedes),
                    rec.sensitivity,
                    rec.scope,
                    int(rec.fixed_core),
                    int(rec.restricted),
                    json.dumps(rec.open_triggers),
                    rec.token_estimate,
                    json.dumps(rec.metadata),
                ),
            )
            self._record_revision(rec, change_reason=change_reason)
            if commit:
                self.conn.commit()
            return rec

        existing = self._row_to_record(existing_row)
        changed = (
            existing.title != rec.title
            or existing.text != rec.text
            or existing.superseded_by != rec.superseded_by
            or existing.triggers != rec.triggers
            or existing.tags != rec.tags
            or existing.restricted != rec.restricted
            or existing.fixed_core != rec.fixed_core
            or existing.scope != rec.scope
            or existing.open_triggers != rec.open_triggers
        )
        if not changed:
            return existing

        # Ensure a distinct revision ID when content or metadata changes
        if rec.revision_id == existing.revision_id:
            rec.revision_id = f"rev-{content_hash(f'{rec.id}:{rec.title}:{rec.text}:{rec.superseded_by}:{utc_now_iso()}')}"
        rec.updated_at = utc_now_iso()
        rec.token_estimate = estimate_tokens(rec.formatted_body())

        self.conn.execute(
            """
            UPDATE records SET
                store = ?, namespace = ?, title = ?, text = ?, heading_path = ?,
                source_path = ?, triggers_json = ?, tags_json = ?, updated_at = ?,
                revision_id = ?, valid_from = ?, valid_to = ?, superseded_by = ?,
                supersedes_json = ?, sensitivity = ?, scope = ?, fixed_core = ?,
                restricted = ?, open_triggers_json = ?, token_estimate = ?, metadata_json = ?
            WHERE id = ?
            """,
            (
                rec.store,
                rec.namespace,
                rec.title,
                rec.text,
                rec.heading_path,
                rec.source_path,
                json.dumps(rec.triggers),
                json.dumps(rec.tags),
                rec.updated_at,
                rec.revision_id,
                rec.valid_from,
                rec.valid_to,
                rec.superseded_by,
                json.dumps(rec.supersedes),
                rec.sensitivity,
                rec.scope,
                int(rec.fixed_core),
                int(rec.restricted),
                json.dumps(rec.open_triggers),
                rec.token_estimate,
                json.dumps(rec.metadata),
                rec.id,
            ),
        )
        self._record_revision(rec, change_reason=change_reason)
        if commit:
            self.conn.commit()
        return rec

    def sync_store_records(
        self,
        store_name: str,
        records: list[MemoryRecord],
        change_reason: str = "store_sync",
    ) -> int:
        """Synchronize all records for a store, preserving revision history."""
        with self._lock:
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                incoming_ids = {r.id for r in records}
                existing_rows = self.conn.execute(
                    "SELECT id FROM records WHERE store = ?", (store_name,)
                ).fetchall()
                for row in existing_rows:
                    if row["id"] not in incoming_ids:
                        self.conn.execute("DELETE FROM records WHERE id = ?", (row["id"],))
                for rec in records:
                    self._upsert_record(rec, change_reason=change_reason, commit=False)
                self.conn.commit()
                return len(records)
            except Exception:
                self.conn.rollback()
                raise

    def get_record(self, record_id: str) -> MemoryRecord | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM records WHERE id = ?", (record_id,)
            ).fetchone()
        return self._row_to_record(row) if row else None

    def list_records(self, store: str | None = None) -> list[MemoryRecord]:
        with self._lock:
            if store:
                rows = self.conn.execute(
                    "SELECT * FROM records WHERE store = ? ORDER BY fixed_core DESC, id ASC",
                    (store,),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM records ORDER BY fixed_core DESC, id ASC"
                ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def list_superseded_records(self, store: str | None = None) -> list[MemoryRecord]:
        return [r for r in self.list_records(store=store) if r.is_superseded()]

    def list_revisions(self, record_id: str) -> list[RecordRevision]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM record_revisions WHERE record_id = ? ORDER BY seq ASC",
                (record_id,),
            ).fetchall()
        return [self._row_to_revision(r) for r in rows]

    def restore_revision(
        self,
        record_id: str,
        target_revision_id: str,
        reason: str = "restore_revision",
    ) -> MemoryRecord:
        """Restore a record to a specific historical revision and record an audit revision.

        Also keeps the FTS5 index synchronized via SQLite update triggers.
        """
        row = self.conn.execute(
            """
            SELECT * FROM record_revisions
            WHERE record_id = ? AND revision_id = ?
            ORDER BY seq DESC LIMIT 1
            """,
            (record_id, target_revision_id),
        ).fetchone()
        if row is None:
            raise KeyError(
                f"Revision {target_revision_id!r} not found for record {record_id!r}"
            )
        target = self._row_to_revision(row)
        existing = self.get_record(record_id)
        created_at = existing.created_at if existing else target.created_at
        new_rev_id = f"rev-restore-{content_hash(f'{record_id}:{target.revision_id}:{utc_now_iso()}')}"

        restored = MemoryRecord(
            id=target.record_id,
            store=target.store,
            namespace=target.namespace,
            title=target.title,
            text=target.text,
            heading_path=target.heading_path,
            source_path=target.source_path,
            triggers=list(target.triggers),
            tags=list(target.tags),
            created_at=created_at,
            updated_at=utc_now_iso(),
            revision_id=new_rev_id,
            superseded_by=target.superseded_by,
            supersedes=list(target.supersedes),
            sensitivity=target.sensitivity,
            scope=target.scope,
            fixed_core=target.fixed_core,
            restricted=target.restricted,
            open_triggers=list(target.open_triggers),
            metadata={"restored_from_revision": target.revision_id},
        )
        return self.upsert_record(
            restored, change_reason=f"{reason}:{target.revision_id}"
        )

    def search_fts5_bm25(
        self,
        fts_query: str,
        store: str | None = None,
        limit: int = 20,
    ) -> list[tuple[str, float]]:
        """Run an actual SQLite FTS5 BM25 query against records_fts.

        SQLite's bm25() returns negative values where smaller (more negative) means
        better relevance. We convert each score to a deterministic positive value
        using a monotonic transform: 1.0 + abs(bm25_score), capped for stability.
        """
        if not fts_query.strip():
            return []
        if store:
            sql = """
                SELECT record_id, bm25(records_fts, 0.0, 0.0, 3.0, 2.5, 1.5, 1.0) AS rank
                FROM records_fts
                WHERE records_fts MATCH ? AND store = ?
                ORDER BY rank ASC
                LIMIT ?
            """
            params: tuple[Any, ...] = (fts_query, store, limit)
        else:
            sql = """
                SELECT record_id, bm25(records_fts, 0.0, 0.0, 3.0, 2.5, 1.5, 1.0) AS rank
                FROM records_fts
                WHERE records_fts MATCH ?
                ORDER BY rank ASC
                LIMIT ?
            """
            params = (fts_query, limit)

        with self._lock:
            rows = self.conn.execute(sql, params).fetchall()
        results: list[tuple[str, float]] = []
        for r in rows:
            raw_rank = float(r["rank"])
            # FTS5 bm25() is <= 0 for matches; transform into positive relevance boost
            positive_score = round(min(15.0, 1.0 + abs(raw_rank)), 4)
            results.append((r["record_id"], positive_score))
        return results

    def save_session(self, session: SessionState) -> None:
        with self._lock:
            session.updated_at = utc_now_iso()
            self.conn.execute(
            """
            INSERT INTO sessions(session_id, state_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                state_json = excluded.state_json,
                updated_at = excluded.updated_at
            """,
            (session.session_id, json.dumps(session.to_dict()), session.updated_at),
            )
            self.conn.commit()

    def load_session(self, session_id: str) -> SessionState | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT state_json FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        if row is None:
            return None
        return SessionState.from_dict(json.loads(row["state_json"]))

    def save_snapshot(self, snapshot: ContextSnapshot) -> None:
        with self._lock:
            self.conn.execute(
            """
            INSERT OR REPLACE INTO context_snapshots(
                snapshot_id, session_id, turn_id, snapshot_json, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                snapshot.snapshot_id,
                snapshot.session_id,
                snapshot.turn_id,
                json.dumps(snapshot.to_dict()),
                snapshot.timestamp,
            ),
            )
            self.conn.commit()

    def get_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT snapshot_json FROM context_snapshots WHERE snapshot_id = ?",
            (snapshot_id,),
        ).fetchone()
        return json.loads(row["snapshot_json"]) if row else None

    def list_snapshots(self, session_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT snapshot_json FROM context_snapshots WHERE session_id = ? ORDER BY created_at ASC",
            (session_id,),
        ).fetchall()
        return [json.loads(r["snapshot_json"]) for r in rows]

    def save_job(self, job: BackgroundJob) -> None:
        with self._lock:
            job.updated_at = utc_now_iso()
            self.conn.execute(
            """
            INSERT INTO background_jobs(
                job_id, session_id, turn_id, kind, status, result_json, error, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                status = excluded.status,
                result_json = excluded.result_json,
                error = excluded.error,
                updated_at = excluded.updated_at
            """,
            (
                job.job_id,
                job.session_id,
                job.turn_id,
                job.kind,
                job.status,
                json.dumps(job.result),
                job.error,
                job.created_at,
                job.updated_at,
            ),
            )
            self.conn.commit()

    def get_job(self, job_id: str) -> BackgroundJob | None:
        row = self.conn.execute(
            "SELECT * FROM background_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        if row is None:
            return None
        return BackgroundJob(
            job_id=row["job_id"],
            session_id=row["session_id"],
            turn_id=row["turn_id"],
            kind=row["kind"],
            status=row["status"],
            result=json.loads(row["result_json"]),
            error=row["error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
