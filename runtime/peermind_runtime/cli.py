"""Bounded JSON CLI for PeerMind context assembly, write-back, history, restoration, and titles."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any
from urllib.request import Request, urlopen

from context_engine.extractor import OpenAICompatibleMemoryExtractor, TurnExtractionResult
from context_engine.models import MemoryCandidate, PolicyConfig, SessionState
from context_engine.writeback import GitSyncAdapter as ProductionGitSync
from peermind_adapter.session_notes import SessionNoteWriter
from peermind_runtime.runtime import PeerMindRuntime, generate_deterministic_title


def _print_json(payload: dict[str, Any], exit_code: int = 0) -> int:
    sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    sys.stdout.flush()
    return exit_code


def _ensure_openrouter_key_from_opencode_db(api_key_env: str | None) -> None:
    if api_key_env != "OPENROUTER_API_KEY" or os.getenv("OPENROUTER_API_KEY"):
        return
    xdg_data = Path(os.getenv("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
    db_path = xdg_data / "opencode" / "opencode.db"
    if not db_path.exists():
        return
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = con.execute(
                "SELECT json_extract(value, '$.key') FROM credential WHERE integration_id = 'openrouter' AND active = 1 LIMIT 1"
            ).fetchone()
            if row and row[0]:
                os.environ["OPENROUTER_API_KEY"] = str(row[0])
        finally:
            con.close()
    except sqlite3.Error:
        return


def _ensure_copilot_token_from_opencode_db(api_key_env: str | None, base_url: str | None) -> None:
    if not base_url or "githubcopilot.com" not in base_url:
        return
    env_name = api_key_env or "GITHUB_COPILOT_TOKEN"
    if os.getenv(env_name):
        return

    xdg_env = os.getenv("XDG_DATA_HOME")
    if xdg_env:
        opencode_dirs = [Path(xdg_env) / "opencode"]
    else:
        opencode_dirs = []
        if os.name == "nt" and os.getenv("LOCALAPPDATA"):
            opencode_dirs.append(Path(os.environ["LOCALAPPDATA"]) / "opencode")
        opencode_dirs.append(Path.home() / ".local" / "share" / "opencode")

    cred: dict[str, Any] | None = None
    for opencode_dir in opencode_dirs:
        db_path = opencode_dir / "opencode.db"
        if db_path.exists():
            try:
                con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                try:
                    row = con.execute(
                        "SELECT value FROM credential WHERE integration_id = 'github-copilot' AND active = 1 LIMIT 1"
                    ).fetchone()
                    if row and row[0]:
                        parsed = json.loads(row[0]) if isinstance(row[0], str) else row[0]
                        if isinstance(parsed, dict):
                            cred = parsed
                            break
                finally:
                    con.close()
            except (sqlite3.Error, json.JSONDecodeError, TypeError, ValueError):
                pass

        auth_path = opencode_dir / "auth.json"
        if auth_path.exists():
            try:
                data = json.loads(auth_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("github-copilot"), dict):
                    cred = data["github-copilot"]
                    break
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                pass

    if not isinstance(cred, dict):
        return

    access = cred.get("access")
    refresh = cred.get("refresh")
    expires = cred.get("expires")
    if isinstance(expires, (int, float)):
        expires_sec = expires / 1000.0 if expires > 1e12 else float(expires)
    else:
        expires_sec = 0.0

    if isinstance(access, str) and access and expires_sec > time.time() + 60:
        os.environ[env_name] = access
        return

    if isinstance(refresh, str) and refresh:
        req = Request(
            "https://api.github.com/copilot_internal/v2/token",
            headers={
                "Authorization": f"token {refresh}",
                "Accept": "application/json",
                "User-Agent": "GitHubCopilotChat/0.26.7",
            },
            method="GET",
        )
        try:
            with urlopen(req, timeout=10) as resp:
                token_data = json.loads(resp.read().decode("utf-8"))
            token = token_data.get("token") if isinstance(token_data, dict) else None
            if isinstance(token, str) and token:
                os.environ[env_name] = token
        except Exception:
            return


_DEFAULT_ALLOWED_TARGET_FILES = {
    "current-context.md", "decisions.md", "projects.md",
    "patterns.md", "lessons.md", "relationships.md", "identity.md",
}
_DEFAULT_ALLOWED_SCOPES = {
    "general", "preferences", "decisions", "projects", "constraints",
    "identity", "current", "patterns", "lessons", "relationships", "history",
}


def _resolve_post_turn_targets(runtime: PeerMindRuntime) -> tuple[set[str], set[str], set[str]]:
    """Derive allowed/restricted target files and scopes from the store manifest."""
    manifest_files = runtime.memory_store._load_manifest().files
    if manifest_files:
        restricted_target_files = {
            name for name, fp in manifest_files.items() if fp.restricted or not fp.enabled
        } | {"cheri.md"}
        allowed_target_files = {
            name for name, fp in manifest_files.items() if fp.enabled and not fp.restricted
        }
        allowed_scopes = {
            fp.scope for fp in manifest_files.values() if fp.enabled and not fp.restricted and fp.scope
        } | _DEFAULT_ALLOWED_SCOPES
        return allowed_target_files, allowed_scopes, restricted_target_files
    return set(_DEFAULT_ALLOWED_TARGET_FILES), set(_DEFAULT_ALLOWED_SCOPES), {"cheri.md"}


def _prepare_post_turn_candidate(candidate: MemoryCandidate, records: dict[str, Any], turn_id: str) -> MemoryCandidate | None:
    existing = records.get(candidate.record_id())
    if existing is not None:
        normalize = lambda text: re.sub(r"\s+", " ", text.strip())
        if normalize(existing.text) == normalize(candidate.text):
            return None
        if candidate.operation == "create":
            candidate.operation = "update"
        if candidate.operation == "update" and not candidate.expected_revision:
            candidate.expected_revision = existing.revision_id
    if candidate.operation == "supersede" and not candidate.expected_revision:
        target = records.get(candidate.supersedes_id)
        if target is not None:
            candidate.expected_revision = target.revision_id
    if not candidate.reason:
        candidate.reason = f"turn:{turn_id}"
    return candidate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="peermind-runtime")
    sub = parser.add_subparsers(dest="command", required=True)

    parser.add_argument(
        "--require-persistent-index",
        action="store_true",
        help="Reject :memory: for production adapters that require durable sessions/revisions",
    )

    # assemble
    p_asm = sub.add_parser("assemble", help="Assemble active per-turn context")
    p_asm.add_argument("--memory-dir", required=True)
    p_asm.add_argument("--index-db", default=":memory:")
    p_asm.add_argument("--reference-dir", default=None)
    p_asm.add_argument("--session-id", required=True)
    p_asm.add_argument("--turn-id", required=True)
    p_asm.add_argument("--prompt", required=True)
    p_asm.add_argument("--working-note", default=None)
    p_asm.add_argument("--total-budget", type=int, default=2400)
    p_asm.add_argument("--fixed-core-budget", type=int, default=600)
    p_asm.add_argument("--retrieved-memories-budget", type=int, default=1000)
    p_asm.add_argument("--reference-cards-budget", type=int, default=350)
    p_asm.add_argument("--max-retrieved-records", type=int, default=8)
    p_asm.add_argument("--enable-prefill", action="store_true")
    p_asm.add_argument("--prefill-text", default="")
    p_asm.add_argument("--no-fts5", action="store_true")

    # writeback
    p_wb = sub.add_parser("writeback", help="Apply structured memory candidate JSON from stdin or --candidate-json")
    p_wb.add_argument("--memory-dir", required=True)
    p_wb.add_argument("--index-db", required=True)
    p_wb.add_argument("--session-id", default=None)
    p_wb.add_argument("--candidate-json", required=True)

    # history
    p_hist = sub.add_parser("history", help="Inspect superseded records or revision history")
    p_hist.add_argument("--memory-dir", required=True)
    p_hist.add_argument("--index-db", default=":memory:")
    p_hist.add_argument("--record-id", default=None)

    # restore
    p_res = sub.add_parser("restore", help="Restore a record to a prior revision")
    p_res.add_argument("--memory-dir", required=True)
    p_res.add_argument("--index-db", required=True)
    p_res.add_argument("--record-id", required=True)
    p_res.add_argument("--revision-id", required=True)

    # title
    p_title = sub.add_parser("title", help="Generate deterministic session title")
    p_title.add_argument("--prompt", required=True)
    p_title.add_argument("--max-length", type=int, default=56)

    # reindex
    p_re = sub.add_parser("reindex", help="Rebuild derived SQLite index from canonical Markdown")
    p_re.add_argument("--memory-dir", required=True)
    p_re.add_argument("--index-db", required=True)
    p_re.add_argument("--reference-dir", default=None)

    # post-turn extraction + atomic write-back
    p_post = sub.add_parser("post-turn", help="Extract durable memories for one completed turn and write them back")
    p_post.add_argument("--memory-dir", required=True)
    p_post.add_argument("--index-db", required=True)
    p_post.add_argument("--session-id", required=True)
    p_post.add_argument("--turn-id", required=True)
    p_post.add_argument("--prompt", required=True)
    p_post.add_argument("--response", required=True)
    p_post.add_argument("--extractor-base-url", default=None)
    p_post.add_argument("--extractor-model", default=None)
    p_post.add_argument("--extractor-api-key-env", default=None)
    p_post.add_argument("--git-remote", default=None)
    p_post.add_argument("--git-local", action="store_true")
    p_post.add_argument("--git-author-name", default=None)
    p_post.add_argument("--git-author-email", default=None)

    args = parser.parse_args(argv)

    try:
        if args.command == "title":
            return _print_json(
                {
                    "ok": True,
                    "title": generate_deterministic_title(args.prompt, max_length=args.max_length),
                    "inference_used": False,
                }
            )

        git_sync = None
        if args.command == "post-turn":
            if args.git_remote:
                if not args.git_author_name or not args.git_author_email:
                    raise ValueError("git post-turn push requires explicit author name and email")
                git_sync = ProductionGitSync(
                    args.memory_dir,
                    remote=args.git_remote,
                    author_name=args.git_author_name,
                    author_email=args.git_author_email,
                    production=True,
                )
            elif args.git_local:
                git_sync = ProductionGitSync(
                    args.memory_dir,
                    remote=None,
                    author_name=args.git_author_name or "PeerMind",
                    author_email=args.git_author_email or "peermind@local",
                    production=False,
                )

        runtime = PeerMindRuntime(
            memory_dir=args.memory_dir,
            index_db=args.index_db,
            reference_dir=getattr(args, "reference_dir", None),
            auto_sync=(args.command != "restore"),
            require_persistent_index=args.require_persistent_index,
            git_sync=git_sync,
        )
        try:
            if args.command == "assemble":
                cfg = PolicyConfig(
                    total_budget=args.total_budget,
                    fixed_core_budget=args.fixed_core_budget,
                    retrieved_memories_budget=args.retrieved_memories_budget,
                    reference_cards_budget=args.reference_cards_budget,
                    max_retrieved_records=args.max_retrieved_records,
                    enable_prefill=args.enable_prefill,
                    prefill_text=args.prefill_text,
                    use_fts5_bm25=not args.no_fts5,
                )
                snap = runtime.assemble_turn(
                    session_id=args.session_id,
                    turn_id=args.turn_id,
                    user_prompt=args.prompt,
                    config=cfg,
                    working_note=args.working_note,
                )
                return _print_json({"ok": True, "snapshot": snap.to_dict()})

            if args.command == "writeback":
                raw = json.loads(args.candidate_json)
                candidate = MemoryCandidate(**raw)
                res = runtime.apply_writeback(candidate, session_id=args.session_id)
                return _print_json({"ok": res.ok, "result": res.to_dict()}, exit_code=0 if res.ok else 2)

            if args.command == "post-turn":
                _ensure_openrouter_key_from_opencode_db(args.extractor_api_key_env)
                _ensure_copilot_token_from_opencode_db(args.extractor_api_key_env, args.extractor_base_url)
                session = runtime.index.load_session(args.session_id) or SessionState(session_id=args.session_id)
                retrieval_hits, _, _ = runtime.compiler.retriever.retrieve(
                    f"{args.prompt}\n{args.response}",
                    session,
                    PolicyConfig(enable_lexical_fallback=True),
                    store="peermind",
                    max_results=8,
                )
                allowed_target_files, allowed_scopes, restricted_target_files = _resolve_post_turn_targets(runtime)
                extractor = OpenAICompatibleMemoryExtractor(
                    base_url=args.extractor_base_url,
                    model=args.extractor_model,
                    api_key_env=args.extractor_api_key_env,
                    existing_records=[hit.record for hit in retrieval_hits],
                    allowed_target_files=allowed_target_files,
                    allowed_scopes=allowed_scopes,
                    restricted_target_files=restricted_target_files,
                )
                extraction = extractor.extract_turn(
                    session=session,
                    user_prompt=args.prompt,
                    assistant_response=args.response,
                )
                candidates = extraction.candidates
                records = {record.id: record for record in runtime.memory_store.load_records()}
                prepared = [
                    candidate
                    for candidate in (_prepare_post_turn_candidate(c, records, args.turn_id) for c in candidates)
                    if candidate is not None
                ]
                results = [runtime.apply_writeback(c, session_id=args.session_id) for c in prepared]
                write_count = sum(1 for result in results if result.ok)
                errors = [error for result in results if not result.ok for error in result.errors]

                session_note_path = None
                session_note_written = False
                if extraction.session_note and not errors:
                    writer = SessionNoteWriter(args.memory_dir)
                    rel_path, wrote, note_snapshot = writer.append_note(
                        heading=extraction.session_note["heading"],
                        summary=extraction.session_note["summary"],
                    )
                    session_note_path = rel_path
                    if wrote:
                        try:
                            runtime.writeback.git_sync.sync_after_write(
                                message=f"memory(session-note): {rel_path}",
                                paths=[rel_path],
                            )
                            session_note_written = True
                        except Exception as exc:
                            writer.restore_snapshot(note_snapshot)
                            errors.append(f"session note git sync failed, rolled back: {exc}")

                return _print_json({
                    "ok": not errors,
                    "candidate_count": len(prepared),
                    "write_count": write_count,
                    "session_note_written": session_note_written,
                    "session_note_path": session_note_path,
                    "writeback_results": [result.to_dict() for result in results],
                    "error": "; ".join(errors) if errors else None,
                    "error_type": "WriteBackError" if errors else None,
                }, exit_code=0 if not errors else 2)

            if args.command == "history":
                data = runtime.inspect_history(record_id=args.record_id)
                return _print_json({"ok": True, "history": data})

            if args.command == "restore":
                restored = runtime.restore_revision(
                    record_id=args.record_id, revision_id=args.revision_id
                )
                return _print_json({"ok": True, "record": restored.to_dict()})

            if args.command == "reindex":
                counts = runtime.reindex()
                return _print_json({"ok": True, "reindexed": counts})

        finally:
            runtime.close()
    except Exception as exc:
        return _print_json({"ok": False, "error": str(exc), "error_type": type(exc).__name__}, exit_code=1)

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
