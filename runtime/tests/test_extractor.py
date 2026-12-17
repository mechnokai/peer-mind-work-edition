import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from context_engine.extractor import (
    ExtractorHTTPError, ExtractorResponseError, ExtractorTimeoutError,
    OpenAICompatibleMemoryExtractor,
)
from context_engine.models import SessionState


class _Handler(BaseHTTPRequestHandler):
    response = {"choices": [{"message": {"content": '{"candidates": []}'}}]}
    status = 200
    requests = []
    headers = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(length))
        self.__class__.requests.append(body)
        self.__class__.headers.append(dict(self.headers.items()))
        response_status = 400 if self.status == 400 and len(self.__class__.requests) == 1 else self.status
        if self.status == 400 and len(self.__class__.requests) > 1:
            response_status = 200
        self.send_response(response_status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(self.response).encode())

    def log_message(self, *_args):
        pass


class ExtractorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()

    def setUp(self):
        _Handler.status = 200
        _Handler.requests = []
        _Handler.headers = []
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.session = SessionState("s1")

    def client(self, **kw):
        return OpenAICompatibleMemoryExtractor(base_url=self.url, timeout=0.2, **kw)

    def test_valid_response_sanitizes_duplicates_and_has_provenance(self):
        _Handler.response = {"choices": [{"message": {"content": json.dumps({"candidates": [
            {"operation": "create", "target_file": "decisions.md", "section_heading": "Choice", "text": "Use Python.", "scope": "decisions"},
            {"operation": "create", "target_file": "decisions.md", "section_heading": "Choice", "text": "Use Python.", "scope": "decisions"},
            {"operation": "create", "target_file": "secrets.md", "section_heading": "Bad", "text": "No.", "restricted": True},
        ]})}}]}
        got = self.client(allowed_target_files={"decisions.md"}).extract_candidates(self.session, "p", "a")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].provenance["source_session"], "s1")

    def test_no_thinking_flags_and_schema_fallback(self):
        _Handler.status = 400
        _Handler.response = {"choices": [{"message": {"content": '{"candidates": []}'}}]}
        self.client(use_json_schema=True).extract_candidates(self.session, "p", "a")
        self.assertEqual(len(_Handler.requests), 2)
        self.assertFalse(_Handler.requests[0]["enable_thinking"])
        self.assertFalse(_Handler.requests[0]["chat_template_kwargs"]["enable_thinking"])
        self.assertEqual(_Handler.requests[1]["response_format"]["type"], "json_object")

    def test_malformed_json_retries_once_then_fails(self):
        _Handler.response = {"choices": [{"message": {"content": "not json"}}]}
        with self.assertRaises(ExtractorResponseError):
            self.client().extract_candidates(self.session, "p", "a")
        self.assertEqual(len(_Handler.requests), 2)

    def test_http_errors_are_explicit(self):
        for status in (401, 429, 500):
            with self.subTest(status=status):
                _Handler.status = status
                with self.assertRaises(ExtractorHTTPError) as ctx:
                    self.client().extract_candidates(self.session, "p", "a")
                self.assertEqual(ctx.exception.status, status)

    def test_trailing_metadata_wrapper_is_stripped(self):
        _Handler.response = {"choices": [{"message": {"content": json.dumps({"candidates": [
            {"operation": "create", "target_file": "decisions.md", "section_heading": "Choice", "text": "Use Python. (Supersedes: Use Java.)", "scope": "decisions"},
        ]})}}]}
        got = self.client(allowed_target_files={"decisions.md"}).extract_candidates(self.session, "p", "a")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].text, "Use Python.")
        self.assertIn("metadata_wrapper_stripped", got[0].provenance["normalizations"])

    def test_extract_turn_returns_candidates_and_safe_session_note(self):
        _Handler.response = {"choices": [{"message": {"content": json.dumps({
            "candidates": [
                {"operation": "create", "target_file": "decisions.md", "section_heading": "Choice", "text": "Use Python.", "scope": "decisions"},
            ],
            "session_note": {"heading": "Language Choice \u2014 Python", "summary": "Selected Python for the runtime."},
        })}}]}
        res = self.client(
            allowed_target_files={"decisions.md"},
            restricted_target_files={"cheri.md"},
        ).extract_turn(self.session, "p", "a")
        self.assertEqual(len(res.candidates), 1)
        self.assertIsNotNone(res.session_note)
        assert res.session_note is not None
        self.assertNotIn("\u2014", res.session_note["heading"])
        self.assertEqual(res.session_note["summary"], "Selected Python for the runtime.")

        _Handler.response = {"choices": [{"message": {"content": json.dumps({
            "candidates": [],
            "session_note": {"heading": "Cheri", "summary": "Mentioned Cheri topic."},
        })}}]}
        res2 = self.client(
            allowed_target_files={"decisions.md"},
            restricted_target_files={"cheri.md"},
        ).extract_turn(self.session, "p", "a")
        self.assertIsNone(res2.session_note)

    def test_openrouter_payload_sets_zdr_and_omits_local_flags(self):
        _Handler.response = {"choices": [{"message": {"content": '{"candidates": []}'}}]}
        ext = OpenAICompatibleMemoryExtractor(
            base_url=f"http://127.0.0.1:{self.server.server_port}/openrouter.ai/api/v1",
            model="z-ai/glm-5.3-flash",
            timeout=0.2,
        )
        ext.extract_candidates(self.session, "p", "a")
        sent = _Handler.requests[0]
        self.assertEqual(sent["provider"], {"data_collection": "deny"})
        self.assertNotIn("repetition_penalty", sent)
        self.assertNotIn("chat_template_kwargs", sent)

    def test_githubcopilot_payload_omits_vllm_openrouter_fields_and_sends_copilot_headers(self):
        _Handler.response = {"choices": [{"message": {"content": '{"candidates": []}'}}]}
        with mock.patch.dict(os.environ, {"GITHUB_COPILOT_TOKEN": "copilot-test-token"}):
            ext = OpenAICompatibleMemoryExtractor(
                base_url=f"http://127.0.0.1:{self.server.server_port}/githubcopilot.com",
                model="gpt-6-luna",
                api_key_env="GITHUB_COPILOT_TOKEN",
                timeout=0.2,
            )
            ext.extract_candidates(self.session, "p", "a")
        sent = _Handler.requests[0]
        self.assertEqual(sent["model"], "gpt-6-luna")
        self.assertIn("messages", sent)
        self.assertIn("temperature", sent)
        self.assertIn("max_tokens", sent)
        self.assertIn("response_format", sent)
        self.assertNotIn("provider", sent)
        self.assertNotIn("repetition_penalty", sent)
        self.assertNotIn("enable_thinking", sent)
        self.assertNotIn("chat_template_kwargs", sent)

        sent_headers = {k.lower(): v for k, v in _Handler.headers[0].items()}
        self.assertEqual(sent_headers["authorization"], "Bearer copilot-test-token")
        self.assertEqual(sent_headers["editor-version"], "vscode/1.99.3")
        self.assertEqual(sent_headers["editor-plugin-version"], "copilot-chat/0.26.7")
        self.assertEqual(sent_headers["user-agent"], "GitHubCopilotChat/0.26.7")
        self.assertEqual(sent_headers["openai-intent"], "conversation-edits")

    def test_restricted_and_heading_candidates_are_rejected(self):
        _Handler.response = {"choices": [{"message": {"content": json.dumps({"candidates": [
            {"operation": "create", "target_file": "x.md", "section_heading": "# Inject", "text": "x"},
            {"operation": "create", "target_file": "x.md", "section_heading": "Secret", "text": "x", "restricted": True},
        ]})}}]}
        with self.assertRaises(ExtractorResponseError):
            self.client().extract_candidates(self.session, "p", "a")

    def test_explicit_restricted_gate_allows_restricted_candidate(self):
        _Handler.response = {"choices": [{"message": {"content": '{"candidates": [{"operation":"create","target_file":"x.md","section_heading":"Secret","text":"x","restricted":true}]}'}}]}
        self.assertEqual(len(self.client(allow_restricted=True, restricted_gate="gate-1").extract_candidates(self.session, "p", "a")), 1)

    def test_timeout_is_explicit(self):
        def slow(_request, timeout):
            raise TimeoutError()
        with self.assertRaises(ExtractorTimeoutError):
            OpenAICompatibleMemoryExtractor(opener=slow, timeout=0.01).extract_candidates(self.session, "p", "a")


if __name__ == "__main__":
    unittest.main()
