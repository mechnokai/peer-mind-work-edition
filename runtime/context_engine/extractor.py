"""OpenAI-compatible, bounded memory extraction client.

This module deliberately has no provider SDK dependency.  It is an extraction
boundary only: callers still decide whether a returned proposal may be written.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from context_engine.models import MemoryCandidate, SessionState


class ExtractorError(RuntimeError):
    """Base class for errors which must not become memory records."""


class ExtractorHTTPError(ExtractorError):
    def __init__(self, status: int, message: str = "") -> None:
        self.status = status
        super().__init__(f"extractor HTTP {status}{(': ' + message) if message else ''}")


class ExtractorTimeoutError(ExtractorError):
    pass


class ExtractorResponseError(ExtractorError):
    pass


@dataclass(frozen=True)
class TurnExtractionResult:
    candidates: list[MemoryCandidate]
    session_note: dict[str, str] | None = None


@dataclass(frozen=True)
class ExtractorConfig:
    base_url: str = "http://127.0.0.1:8002/v1"
    model: str = "qwen3.8"
    api_key_env: str = "PEERMIND_EXTRACTOR_API_KEY"
    timeout: float = 90.0
    max_output_tokens: int = 700


_CANDIDATE_ITEM_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "operation": {"type": "string", "enum": ["create", "update", "supersede"]},
        "target_file": {"type": "string"},
        "section_heading": {"type": "string"},
        "text": {"type": "string"},
        "scope": {"type": "string"},
        "triggers": {"type": "array", "items": {"type": "string"}},
        "tags": {"type": "array", "items": {"type": "string"}},
        "supersedes_id": {"type": ["string", "null"]},
        "restricted": {"type": "boolean"},
        "fixed_core": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["operation", "target_file", "section_heading", "text", "scope"],
}

_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "candidates": {"type": "array", "items": _CANDIDATE_ITEM_SCHEMA},
        "session_note": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "heading": {"type": "string"},
                "summary": {"type": "string"},
            },
            "required": ["heading", "summary"],
        },
    },
    "required": ["candidates"],
}
_VALID_OPERATIONS = {"create", "update", "supersede"}
_VALID_SCOPES = {"general", "preferences", "decisions", "projects", "constraints", "identity"}
_KEYS = {
    "operation", "target_file", "section_heading", "text", "scope", "triggers",
    "tags", "supersedes_id", "restricted", "fixed_core", "reason",
}


class OpenAICompatibleMemoryExtractor:
    """Production HTTP implementation of ``MemoryExtractorLLM``.

    ``allowed_target_files`` and ``allowed_scopes`` are controller policy, not
    model suggestions.  Restricted extraction is denied unless both
    ``allow_restricted`` and ``restricted_gate`` are explicitly supplied.
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        api_key_env: str | None = None,
        timeout: float | None = None,
        max_output_tokens: int | None = None,
        allowed_target_files: set[str] | list[str] | None = None,
        allowed_scopes: set[str] | list[str] | None = None,
        restricted_gate: str | None = None,
        allow_restricted: bool = False,
        restricted_target_files: set[str] | list[str] | None = None,
        existing_records: list[Any] | None = None,
        max_candidates: int = 8,
        use_json_schema: bool = False,
        opener: Any = urlopen,
    ) -> None:
        self.config = ExtractorConfig(
            base_url=(base_url or os.getenv("PEERMIND_EXTRACTOR_BASE_URL", ExtractorConfig.base_url)).rstrip("/"),
            model=model or os.getenv("PEERMIND_EXTRACTOR_MODEL", ExtractorConfig.model),
            api_key_env=api_key_env or os.getenv("PEERMIND_EXTRACTOR_API_KEY_ENV", ExtractorConfig.api_key_env),
            timeout=float(timeout if timeout is not None else os.getenv("PEERMIND_EXTRACTOR_TIMEOUT", "90")),
            max_output_tokens=int(max_output_tokens if max_output_tokens is not None else os.getenv("PEERMIND_EXTRACTOR_MAX_OUTPUT_TOKENS", "700")),
        )
        self.allowed_target_files = set(allowed_target_files) if allowed_target_files is not None else None
        self.allowed_scopes = set(allowed_scopes or _VALID_SCOPES)
        self.restricted_gate = restricted_gate
        self.allow_restricted = allow_restricted and bool(restricted_gate)
        self.restricted_target_files = set(restricted_target_files or ())
        self.existing_records = [
            record.to_dict() if hasattr(record, "to_dict") else record
            for record in (existing_records or [])
        ]
        self.existing_record_ids = {
            str(record["id"])
            for record in self.existing_records
        }
        self.max_candidates = max(1, min(int(max_candidates), 32))
        self.use_json_schema = use_json_schema
        self._opener = opener

    def extract_candidates(self, session: SessionState, user_prompt: str, assistant_response: str) -> list[MemoryCandidate]:
        return self._run_extraction(session, user_prompt, assistant_response, include_session_note=False).candidates

    def extract_turn(self, session: SessionState, user_prompt: str, assistant_response: str) -> TurnExtractionResult:
        return self._run_extraction(session, user_prompt, assistant_response, include_session_note=True)

    def _run_extraction(
        self,
        session: SessionState,
        user_prompt: str,
        assistant_response: str,
        *,
        include_session_note: bool,
    ) -> TurnExtractionResult:
        source_turn = f"turn-{session.turn_count + 1}"
        system = self._system_prompt(include_session_note=include_session_note)
        task = (
            "Extract durable candidates and an optional concise session_note from this completed turn. "
            "If the user states a decision, emitting it in candidates is required. "
            "Set session_note to {\"heading\":\"...\",\"summary\":\"...\"} when the turn has substantive progress or discussion, or null for trivial greetings/acknowledgments."
            if include_session_note
            else "Extract durable candidates from this completed turn. If the user states a decision, emitting it is required and an empty candidates array is incorrect. If there is no durable fact, return an empty candidates array."
        )
        user = json.dumps({
            "task": task,
            "session_id": session.session_id,
            "source_turn": source_turn,
            "user_prompt": user_prompt,
            "assistant_response": assistant_response,
            "existing_records": [
                {
                    "id": record.get("id"),
                    "title": record.get("title"),
                    "text": record.get("text"),
                    "scope": record.get("scope"),
                    "revision_id": record.get("revision_id"),
                    "superseded_by": record.get("superseded_by"),
                }
                for record in self.existing_records
            ],
        }, ensure_ascii=False)
        payload = self._payload(system, user, schema=self.use_json_schema)
        raw = self._request(payload)
        try:
            data = self._decode(raw)
            candidates = self._validate(data, session.session_id, source_turn)
            note = self._validate_session_note(data.get("session_note")) if include_session_note else None
            return TurnExtractionResult(candidates=candidates, session_note=note)
        except ExtractorResponseError:
            # A single bounded repair attempt.  It does not retry transport errors.
            repair = self._payload(system, user + "\nReturn valid JSON only. Repair the prior output using the exact candidate fields in the example.", schema=False)
            data = self._decode(self._request(repair))
            candidates = self._validate(data, session.session_id, source_turn)
            note = self._validate_session_note(data.get("session_note")) if include_session_note else None
            return TurnExtractionResult(candidates=candidates, session_note=note)

    def _system_prompt(self, *, include_session_note: bool = False) -> str:
        targets = sorted(self.allowed_target_files) if self.allowed_target_files is not None else ["controller-approved .md files only"]
        scopes = sorted(self.allowed_scopes)
        restricted = "Restricted extraction is allowed only for this explicit gate: " + self.restricted_gate if self.allow_restricted else "Restricted extraction is forbidden."
        session_note_rule = (
            " Also return optional session_note: {\"heading\":\"Short topic\",\"summary\":\"One concise plain-English sentence of what happened or was decided, no em/en dashes\"} or null for trivial turns."
            if include_session_note
            else ""
        )
        return ("You propose bounded MemoryCandidate JSON only. Extract only explicit durable user decisions, facts, or current project state. "
                "An explicit user decision must be emitted. Empty candidates is correct only when the turn contains no durable fact. "
                "No assistant-only suggestions, transient chatter, new tasks, inferred emotions, duplicates, or supersession without explicit evidence. "
                "If the new decision replaces an existing record in existing_records, use operation=supersede with that exact record ID in supersedes_id and a reason; never leave contradictory current decisions. " + restricted +
                f" Allowed target files: {targets}. Allowed scopes: {scopes}. "
                "Each candidate must contain exactly: operation, target_file, section_heading, text, scope, triggers, tags, supersedes_id, restricted, fixed_core, reason. "
                "The text field must contain only the memory fact in at most 400 characters, with no repetition, timestamps, confidence, provenance, source labels, or metadata wrappers. "
                "For replacements, include supersedes_id and reason explicitly. Example shape: {\"operation\":\"supersede\",\"target_file\":\"decisions.md\",\"section_heading\":\"Use Purple Deployments for Falcon\",\"text\":\"Project Falcon will use purple deployments.\",\"scope\":\"decisions\",\"triggers\":[],\"tags\":[],\"supersedes_id\":\"decisions.md#Use Green Deployments for Falcon\",\"restricted\":false,\"fixed_core\":false,\"reason\":\"Explicit replacement stated by user\"}" + session_note_rule)

    def _payload(self, system: str, user: str, *, schema: bool) -> dict[str, Any]:
        p: dict[str, Any] = {
            "model": self.config.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0,
            "max_tokens": self.config.max_output_tokens,
        }
        if "openrouter.ai" in self.config.base_url:
            p["provider"] = {"data_collection": "deny"}
        elif "githubcopilot.com" not in self.config.base_url:
            p["repetition_penalty"] = 1.15
            p["enable_thinking"] = False
            p["chat_template_kwargs"] = {"enable_thinking": False}
        p["response_format"] = ({"type": "json_schema", "json_schema": {"name": "memory_candidates", "strict": True, "schema": _SCHEMA}} if schema else {"type": "json_object"})
        return p

    def _request(self, payload: dict[str, Any]) -> dict[str, Any]:
        key = os.getenv(self.config.api_key_env) or os.getenv("LOCAL_VLLM_API_KEY", "")
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        if "githubcopilot.com" in self.config.base_url:
            headers.update({
                "Editor-Version": "vscode/1.99.3",
                "Editor-Plugin-Version": "copilot-chat/0.26.7",
                "User-Agent": "GitHubCopilotChat/0.26.7",
                "Openai-Intent": "conversation-edits",
            })
        req = Request(self.config.base_url + "/chat/completions", data=json.dumps(payload).encode(), headers=headers, method="POST")
        try:
            with self._opener(req, timeout=self.config.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            # A 400 from response_format is commonly an unsupported schema feature.
            if exc.code == 400 and payload.get("response_format", {}).get("type") == "json_schema":
                fallback = dict(payload)
                fallback["response_format"] = {"type": "json_object"}
                return self._request(fallback)
            raise ExtractorHTTPError(exc.code) from exc
        except (TimeoutError, URLError) as exc:
            if isinstance(exc, URLError) and not isinstance(exc.reason, TimeoutError):
                raise ExtractorError(f"extractor connection error: {exc.reason}") from exc
            raise ExtractorTimeoutError("extractor request timed out") from exc
        except (json.JSONDecodeError, HTTPException) as exc:
            raise ExtractorResponseError("invalid HTTP response") from exc

    @staticmethod
    def _decode(response: dict[str, Any]) -> dict[str, Any]:
        try:
            content = response["choices"][0]["message"]["content"]
            if isinstance(content, list):
                content = "".join(x.get("text", "") for x in content if isinstance(x, dict))
            if not isinstance(content, str):
                raise ValueError("content is not text")
            data = json.loads(content)
            if isinstance(data, dict) and "operation" in data:
                data = {"candidates": [data]}
            if not isinstance(data, dict) or not isinstance(data.get("candidates"), list):
                raise ValueError("missing candidates array")
            return data
        except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ExtractorResponseError("assistant response was not candidate JSON") from exc

    def _validate(self, data: dict[str, Any], session_id: str, source_turn: str) -> list[MemoryCandidate]:
        result: list[MemoryCandidate] = []
        rejected = 0
        seen: set[tuple[str, str, str]] = set()
        for raw in data["candidates"][: self.max_candidates]:
            before = len(result)
            if not isinstance(raw, dict) or not set(raw).issubset(_KEYS):
                rejected += 1
                continue
            raw = dict(raw)
            normalizations: list[str] = []
            text_value = raw.get("text")
            if isinstance(text_value, str):
                stripped = re.sub(r"\s*\((?:Recorded|Source|Confidence|Tags|Restricted|Fixed Core|Supersedes):[^)]*\)\s*$", "", text_value, flags=re.IGNORECASE).strip()
                if stripped != text_value.strip():
                    raw["text"] = stripped
                    normalizations.append("metadata_wrapper_stripped")
                    text_value = stripped
            if isinstance(text_value, str) and len(text_value) > 400:
                first_sentence = re.split(r"(?<=[.!?])\s+", text_value.strip(), maxsplit=1)[0].strip()
                raw["text"] = first_sentence[:400].strip()
                normalizations.append("text_truncated_to_first_sentence")
            if raw.get("operation") == "supersede":
                if not raw.get("scope"):
                    scope_candidates = [
                        record for record in self.existing_records
                        if record.get("source_path") == raw.get("target_file")
                        and not record.get("superseded_by")
                    ]
                    if len(scope_candidates) == 1:
                        raw["scope"] = scope_candidates[0].get("scope") or "general"
                        normalizations.append("scope_inferred_from_single_eligible_record")
                    else:
                        raw["scope"] = "general"
                        normalizations.append("scope_defaulted_general")
                eligible = [
                    record for record in self.existing_records
                    if record.get("source_path") == raw.get("target_file")
                    and record.get("scope") == raw.get("scope")
                    and not record.get("superseded_by")
                ]
                if not raw.get("supersedes_id") and len(eligible) == 1:
                    raw["supersedes_id"] = eligible[0]["id"]
                    normalizations.append("supersedes_id_inferred_from_single_eligible_record")
                if not str(raw.get("reason", "")).strip():
                    raw["reason"] = "Explicit replacement stated by user"
                    normalizations.append("supersede_reason_defaulted_from_user_turn")
            try:
                op, target, heading, text = raw["operation"], raw["target_file"], raw["section_heading"], raw["text"]
                scope = raw.get("scope", "general")
                if op not in _VALID_OPERATIONS or not isinstance(target, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+\.md", target): continue
                if self.allowed_target_files is not None and target not in self.allowed_target_files: continue
                if not isinstance(heading, str) or not heading.strip() or len(heading) > 160 or "\n" in heading or heading.lstrip().startswith("#"): continue
                if not isinstance(text, str) or not text.strip() or len(text) > 600 or re.search(r"(^|\n)\s*#{1,6}\s", text): continue
                if re.search(r"\((?:Recorded|Source|Confidence|Tags|Restricted|Fixed Core|Supersedes):", text, re.IGNORECASE): continue
                if scope not in self.allowed_scopes or target in self.restricted_target_files or bool(raw.get("restricted", False)) and not self.allow_restricted: continue
                if op == "supersede" and (not isinstance(raw.get("supersedes_id"), str) or not str(raw.get("reason", "")).strip()): continue
                if op == "supersede" and self.existing_record_ids and raw["supersedes_id"] not in self.existing_record_ids: continue
                key = (target, heading.strip(), text.strip())
                if key in seen: continue
                seen.add(key)
                c = MemoryCandidate(operation=op, target_file=target, section_heading=heading.strip(), text=text.strip(), scope=scope,
                                    triggers=self._strings(raw.get("triggers", [])), tags=self._strings(raw.get("tags", [])),
                                    supersedes_id=raw.get("supersedes_id"), restricted=bool(raw.get("restricted", False)),
                                    fixed_core=bool(raw.get("fixed_core", False)), reason=str(raw.get("reason", ""))[:300])
                setattr(c, "provenance", {"source_session": session_id, "source_turn": source_turn, "extractor_model": self.config.model, "extractor_revision": "memory-extractor-v1", "normalizations": normalizations})
                result.append(c)
            except (KeyError, TypeError, ValueError):
                pass
            if len(result) == before:
                rejected += 1
        if data["candidates"] and not result:
            raise ExtractorResponseError(f"{len(data['candidates'])} candidate(s) failed validation")
        return result

    def _validate_session_note(self, raw_note: Any) -> dict[str, str] | None:
        if not isinstance(raw_note, dict):
            return None
        heading = raw_note.get("heading")
        summary = raw_note.get("summary")
        if not isinstance(heading, str) or not isinstance(summary, str):
            return None
        clean_heading = re.sub(r"\s+", " ", heading.replace("\u2014", ", ").replace("\u2013", "-").replace("--", "-")).strip().lstrip("# ")
        clean_summary = re.sub(r"\s+", " ", summary.replace("\u2014", ", ").replace("\u2013", "-").replace("--", "-")).strip()
        if not clean_heading or not clean_summary:
            return None
        if len(clean_heading) > 100 or re.search(r"(^|\n)\s*#{1,6}\s", clean_summary):
            return None
        if len(clean_summary) > 420:
            clean_summary = re.split(r"(?<=[.!?])\s+", clean_summary, maxsplit=1)[0].strip()[:420].strip()
        if not self.allow_restricted and self.restricted_target_files:
            combined = f"{clean_heading} {clean_summary}".lower()
            for fname in self.restricted_target_files:
                stem = fname.removesuffix(".md").lower()
                if stem and re.search(rf"\b{re.escape(stem)}\b", combined):
                    return None
        return {"heading": clean_heading, "summary": clean_summary}

    @staticmethod
    def _strings(value: Any) -> list[str]:
        return [x.strip()[:120] for x in value[:8] if isinstance(x, str) and x.strip()] if isinstance(value, list) else []


MemoryExtractorLLMClient = OpenAICompatibleMemoryExtractor
