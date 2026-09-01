from __future__ import annotations

import hashlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import tomllib
import unittest
from pathlib import Path
from typing import Any


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
RUNNER = REPOSITORY_ROOT / "scripts" / "run_ai_reviews.py"


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def valid_review() -> dict[str, Any]:
    return {
        "submission_format": 1,
        "previously_reviewed": 1,
        "reviewer_expertise": 1,
        "reviewer_confidence": 2,
        "paper_summary": ["summary one", "summary two", "summary three"],
        "strengths": ["one strength"],
        "weaknesses": ["one weakness"],
        "readability": 2,
        "novelty": 2,
        "evaluation_methodology": 3,
        "overall_merit": 4,
        "comments_for_authors": "A schema-valid fixture review.",
        "questions_for_authors": ["One question?"],
        "suggested_experts": [],
        "llm_usage_attestation": "NOT_APPLICABLE_SIMULATED_REVIEW",
        "comments_for_pc": "",
    }


class _DeepSeekHandler(http.server.BaseHTTPRequestHandler):
    server_version = "LocalDeepSeekFixture/1"

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        with self.server.activity_lock:  # type: ignore[attr-defined]
            self.server.active_requests += 1  # type: ignore[attr-defined]
            self.server.max_active_requests = max(  # type: ignore[attr-defined]
                self.server.max_active_requests,  # type: ignore[attr-defined]
                self.server.active_requests,  # type: ignore[attr-defined]
            )
        length = int(self.headers.get("Content-Length", "0"))
        request_body = json.loads(self.rfile.read(length).decode("utf-8"))
        self.server.requests.append(  # type: ignore[attr-defined]
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": request_body,
            }
        )
        try:
            time.sleep(self.server.response_delay)  # type: ignore[attr-defined]
            response = {
                "id": "local-fixture-response",
                "model": "deepseek-fixture",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(valid_review())},
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
            }
            encoded = json.dumps(response).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        finally:
            with self.server.activity_lock:  # type: ignore[attr-defined]
                self.server.active_requests -= 1  # type: ignore[attr-defined]

    def log_message(self, _format: str, *_args: object) -> None:
        return


class LocalDeepSeekServer:
    def __init__(self, *, response_delay: float = 0.0) -> None:
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DeepSeekHandler)
        self.httpd.requests = []  # type: ignore[attr-defined]
        self.httpd.activity_lock = threading.Lock()  # type: ignore[attr-defined]
        self.httpd.active_requests = 0  # type: ignore[attr-defined]
        self.httpd.max_active_requests = 0  # type: ignore[attr-defined]
        self.httpd.response_delay = response_delay  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def endpoint(self) -> str:
        host, port = self.httpd.server_address
        return f"http://{host}:{port}/chat/completions"

    @property
    def requests(self) -> list[dict[str, Any]]:
        return self.httpd.requests  # type: ignore[attr-defined,no-any-return]

    @property
    def max_active_requests(self) -> int:
        return self.httpd.max_active_requests  # type: ignore[attr-defined,no-any-return]

    def __enter__(self) -> "LocalDeepSeekServer":
        self.thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class _GeminiHandler(http.server.BaseHTTPRequestHandler):
    server_version = "LocalGeminiFixture/1"

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        length = int(self.headers.get("Content-Length", "0"))
        request_body = json.loads(self.rfile.read(length).decode("utf-8"))
        self.server.requests.append(  # type: ignore[attr-defined]
            {
                "path": self.path,
                "api_key": self.headers.get("x-goog-api-key"),
                "body": request_body,
            }
        )
        response = {
            "id": "local-gemini-interaction",
            "model": "gemini-fixture",
            "status": "completed",
            "steps": [
                {
                    "type": "model_output",
                    "content": [{"type": "text", "text": json.dumps(valid_review())}],
                }
            ],
            "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
        }
        encoded = json.dumps(response).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, _format: str, *_args: object) -> None:
        return


class LocalGeminiServer:
    def __init__(self) -> None:
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _GeminiHandler)
        self.httpd.requests = []  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def endpoint(self) -> str:
        host, port = self.httpd.server_address
        return f"http://{host}:{port}/interactions"

    @property
    def requests(self) -> list[dict[str, Any]]:
        return self.httpd.requests  # type: ignore[attr-defined,no-any-return]

    def __enter__(self) -> "LocalGeminiServer":
        self.thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class _NativeProviderHandler(http.server.BaseHTTPRequestHandler):
    server_version = "LocalNativeProviderFixture/1"

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        length = int(self.headers.get("Content-Length", "0"))
        request_body = json.loads(self.rfile.read(length).decode("utf-8"))
        self.server.requests.append(  # type: ignore[attr-defined]
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "api_key": self.headers.get("x-api-key"),
                "google_api_key": self.headers.get("x-goog-api-key"),
                "anthropic_version": self.headers.get("anthropic-version"),
                "body": request_body,
            }
        )
        provider_kind = self.server.provider_kind  # type: ignore[attr-defined]
        model = self.server.model  # type: ignore[attr-defined]
        review_text = json.dumps(valid_review())
        if provider_kind == "poixe_gemini":
            response = {
                "responseId": "gemini-poixe-fixture",
                "modelVersion": model + "-resolved",
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "role": "model",
                            "parts": [{"text": review_text}],
                        },
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 10,
                    "candidatesTokenCount": 20,
                    "totalTokenCount": 30,
                },
            }
        elif provider_kind == "openai":
            response = {
                "id": "resp_local_fixture",
                "model": model,
                "status": "completed",
                "output": [
                    {
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": "private reasoning"}],
                    },
                    {
                        "type": "message",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": review_text}],
                    },
                ],
                "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
            }
        elif provider_kind == "claude":
            response = {
                "id": "msg_local_fixture",
                "type": "message",
                "model": model,
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "content": [
                    {"type": "thinking", "thinking": "private thinking", "signature": "sig"},
                    {"type": "text", "text": review_text},
                ],
                "usage": {"input_tokens": 10, "output_tokens": 20},
            }
        else:
            response = {
                "id": "glm_local_fixture",
                "model": model,
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": review_text,
                            "reasoning_content": "private reasoning",
                        },
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
            }
        encoded = json.dumps(response).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, _format: str, *_args: object) -> None:
        return


class LocalNativeProviderServer:
    def __init__(self, provider_kind: str, model: str) -> None:
        self.provider_kind = provider_kind
        self.model = model
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _NativeProviderHandler)
        self.httpd.requests = []  # type: ignore[attr-defined]
        self.httpd.provider_kind = provider_kind  # type: ignore[attr-defined]
        self.httpd.model = model  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def endpoint(self) -> str:
        host, port = self.httpd.server_address
        paths = {
            "poixe_gemini": f"/v1beta/models/{self.model}:generateContent",
            "openai": "/v1/responses",
            "claude": "/v1/messages",
            "glm": "/chat/completions",
        }
        return f"http://{host}:{port}{paths[self.provider_kind]}"

    @property
    def requests(self) -> list[dict[str, Any]]:
        return self.httpd.requests  # type: ignore[attr-defined,no-any-return]

    def __enter__(self) -> "LocalNativeProviderServer":
        self.thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class AiReviewRunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary_directory.name)
        self.project = self.base / "project"
        self.config_directory = self.project / "configs"
        self.other_cwd = self.base / "invocation-from-elsewhere"
        self.config_directory.mkdir(parents=True)
        self.other_cwd.mkdir()

        (self.project / "paper").mkdir()
        self.pdf_bytes = b"%PDF-1.4\n% isolated test fixture\n%%EOF\n"
        (self.project / "paper" / "main.pdf").write_bytes(self.pdf_bytes)

        (self.project / "prompts").mkdir()
        (self.project / "prompts" / "system.txt").write_text(
            "Return a strict JSON review.", encoding="utf-8"
        )
        (self.project / "prompts" / "user.txt").write_text(
            "<BEGIN>\n{{MANUSCRIPT_TEXT}}\n<END>", encoding="utf-8"
        )
        shutil.copyfile(
            REPOSITORY_ROOT / "review-template.txt",
            self.project / "review.txt",
        )

        (self.project / "schemas").mkdir()
        shutil.copyfile(
            REPOSITORY_ROOT / "schemas" / "reviewer_v1.schema.json",
            self.project / "schemas" / "reviewer.json",
        )
        shutil.copyfile(
            REPOSITORY_ROOT / "schemas" / "reviewer_v1.gemini.schema.json",
            self.project / "schemas" / "gemini.json",
        )

        (self.project / "keys").mkdir()
        self.deepseek_secret = "DEEPSEEK_TEST_SECRET_DO_NOT_PERSIST"
        self.gemini_secret = "GEMINI_TEST_SECRET_DO_NOT_PERSIST"
        self.openai_secret = "OPENAI_TEST_SECRET_DO_NOT_PERSIST"
        self.claude_secret = "CLAUDE_TEST_SECRET_DO_NOT_PERSIST"
        self.glm_secret = "GLM_TEST_SECRET_DO_NOT_PERSIST"
        (self.project / "keys" / "deepseek.txt").write_text(
            self.deepseek_secret + "\n", encoding="utf-8"
        )
        (self.project / "keys" / "gemini.txt").write_text(
            self.gemini_secret + "\n", encoding="utf-8"
        )
        for provider_id, secret in {
            "openai": self.openai_secret,
            "claude": self.claude_secret,
            "glm": self.glm_secret,
        }.items():
            (self.project / "keys" / f"{provider_id}.txt").write_text(
                secret + "\n", encoding="utf-8"
            )

        self.extracted_text = b"fixture manuscript extracted from the PDF\n"
        tools = self.project / "tools"
        tools.mkdir()
        self.extractor_log = tools / "pdftotext-calls.jsonl"
        extractor = tools / "fake-pdftotext"
        extractor.write_text(
            textwrap.dedent(
                f"""\
                #!{sys.executable}
                import json
                import pathlib
                import sys

                args = sys.argv[1:]
                if args == ["-v"]:
                    print("fake pdftotext 1.0")
                    raise SystemExit(0)
                log = pathlib.Path({str(self.extractor_log)!r})
                with log.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(args) + "\\n")
                pathlib.Path(args[-1]).write_bytes({self.extracted_text!r})
                """
            ),
            encoding="utf-8",
        )
        extractor.chmod(0o700)

        pdfinfo = tools / "fake-pdfinfo"
        pdfinfo.write_text(
            f"#!{sys.executable}\nprint('Pages: 1')\n",
            encoding="utf-8",
        )
        pdfinfo.chmod(0o700)
        self.config_path = self.config_directory / "test.toml"

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def write_config(
        self,
        *,
        api_url: str = "http://127.0.0.1:9/chat/completions",
        gemini_api_url: str = "http://127.0.0.1:9/interactions",
        gemini_adapter: str = "gemini_interactions",
        deepseek_enabled: bool = True,
        gemini_enabled: bool = False,
        deepseek_replicates: int = 1,
        global_concurrency: int = 2,
        deepseek_concurrency: int = 1,
        expected_pdf_sha256: str | None = None,
        expected_text_sha256: str | None = None,
        require_upload_acknowledgement: bool = False,
        top_level_extra: str = "",
        additional_providers: str = "",
    ) -> Path:
        pdf_sha256 = (
            sha256_bytes(self.pdf_bytes)
            if expected_pdf_sha256 is None
            else expected_pdf_sha256
        )
        text_sha256 = (
            sha256_bytes(self.extracted_text)
            if expected_text_sha256 is None
            else expected_text_sha256
        )
        config = f"""\
schema_version = 1
project_root = ".."
{top_level_extra}

[experiment]
id = "isolated-runner-test"
variant_id = "fixture-arm"

[document]
pdf = "paper/main.pdf"
expected_pdf_sha256 = "{pdf_sha256}"

[extractor]
program = "tools/fake-pdftotext"
args = ["-raw", "-enc", "UTF-8"]
pdfinfo_program = "tools/fake-pdfinfo"
expected_text_sha256 = "{text_sha256}"

[prompt]
system = "prompts/system.txt"
user_template = "prompts/user.txt"
manuscript_placeholder = "{{{{MANUSCRIPT_TEXT}}}}"
review_template = "review.txt"

[validation]
local_schema = "schemas/reviewer.json"
gemini_provider_schema = "schemas/gemini.json"

[output]
root = "artifacts/reviews"
existing_policy = "error"

[execution]
global_concurrency = {global_concurrency}
fail_fast = false
require_upload_acknowledgement = {str(require_upload_acknowledgement).lower()}

[retry]
generation_attempts = 1
transport_attempts = 1
http_statuses = [408, 429, 500, 502, 503, 504]
initial_backoff_seconds = 0.001
max_backoff_seconds = 0.001

[timeouts]
connect_seconds = 1.0
read_seconds = 5.0

[providers.deepseek]
enabled = {str(deepseek_enabled).lower()}
adapter = "deepseek_chat_completions"
api_url = "{api_url}"
model = "deepseek-fixture"
api_key_file = "keys/deepseek.txt"
replicates = {deepseek_replicates}
concurrency = {deepseek_concurrency}
output_subdir = "deepseek-fixture"
max_output_tokens = 4096

[providers.deepseek.request]
thinking = false
reasoning_effort = "high"

[providers.gemini]
enabled = {str(gemini_enabled).lower()}
adapter = "{gemini_adapter}"
api_url = "{gemini_api_url}"
model = "gemini-fixture"
api_key_file = "keys/gemini.txt"
replicates = 1
concurrency = 1
output_subdir = "gemini-fixture"
max_output_tokens = 4096

[providers.gemini.request]
thinking_level = "high"
thinking_summaries = "none"
store = false
{additional_providers}
"""
        self.config_path.write_text(config, encoding="utf-8")
        return self.config_path

    def run_cli(self, command: str, *extra: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        environment.update(
            {
                "HTTP_PROXY": "",
                "HTTPS_PROXY": "",
                "ALL_PROXY": "",
                "NO_PROXY": "127.0.0.1,localhost",
            }
        )
        return subprocess.run(
            [sys.executable, str(RUNNER), "--config", str(self.config_path), command, *extra],
            cwd=self.other_cwd,
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )

    def assert_failed_with(self, completed: subprocess.CompletedProcess[str], fragment: str) -> None:
        self.assertNotEqual(completed.returncode, 0, completed.stdout)
        combined = (completed.stdout + "\n" + completed.stderr).lower()
        self.assertIn(fragment.lower(), combined)

    def test_validate_resolves_paths_from_config_location_without_extracting(self) -> None:
        self.write_config()

        completed = self.run_cli("validate")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertFalse(self.extractor_log.exists(), "validate must not execute pdftotext")

    def test_validate_rejects_unknown_fields_and_invalid_concurrency(self) -> None:
        cases = [
            ({"top_level_extra": 'unexpected_field = "reject me"'}, "unexpected"),
            ({"global_concurrency": 0}, "concurrency"),
            ({"deepseek_concurrency": 0}, "concurrency"),
        ]
        for parameters, expected_message in cases:
            with self.subTest(parameters=parameters):
                self.write_config(**parameters)
                completed = self.run_cli("validate")
                self.assert_failed_with(completed, expected_message)

    def test_validate_rejects_review_template_without_required_sections(self) -> None:
        self.write_config()
        (self.project / "review.txt").write_text(
            "not a reviewer_v1 form\n",
            encoding="utf-8",
        )

        completed = self.run_cli("validate")

        self.assert_failed_with(completed, "missing reviewer_v1 section")

    def test_preflight_uses_custom_pdftotext_and_never_calls_provider(self) -> None:
        self.write_config(api_url="http://127.0.0.1:9/must-not-be-called")

        completed = self.run_cli("preflight")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        calls = [json.loads(line) for line in self.extractor_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(calls[0][:3], ["-raw", "-enc", "UTF-8"])
        pdf_snapshot = Path(calls[0][-2])
        self.assertEqual(pdf_snapshot.name, "input.pdf")
        self.assertFalse(
            pdf_snapshot.exists(),
            "preflight must clean its temporary PDF snapshot",
        )
        extraction_target = Path(calls[0][-1])
        self.assertEqual(extraction_target.name, "manuscript.txt")
        self.assertFalse(
            extraction_target.exists(),
            "preflight must clean its temporary copy of the sensitive manuscript text",
        )

    def test_external_preflight_reports_and_records_hashes(self) -> None:
        self.write_config(
            api_url="https://example.invalid/chat/completions",
            expected_pdf_sha256="",
            expected_text_sha256="",
            require_upload_acknowledgement=True,
        )

        preflight = self.run_cli("preflight")

        self.assertEqual(preflight.returncode, 0, preflight.stderr)
        preflight_payload = json.loads(preflight.stdout)
        self.assertEqual(preflight_payload["pdf_sha256"], sha256_bytes(self.pdf_bytes))
        self.assertEqual(
            preflight_payload["manuscript_sha256"],
            sha256_bytes(self.extracted_text),
        )
        updated = tomllib.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(
            updated["document"]["expected_pdf_sha256"],
            sha256_bytes(self.pdf_bytes),
        )
        self.assertEqual(
            updated["extractor"]["expected_text_sha256"],
            sha256_bytes(self.extracted_text),
        )
        self.assertFalse((self.project / "artifacts" / "reviews").exists())

    def test_preflight_preserves_config_comments_and_permissions_when_recording_hashes(self) -> None:
        self.write_config(expected_pdf_sha256="", expected_text_sha256="")
        original = self.config_path.read_text(encoding="utf-8")
        original = original.replace(
            'expected_pdf_sha256 = ""',
            'expected_pdf_sha256 = "" # PDF pin',
        ).replace(
            'expected_text_sha256 = ""',
            'expected_text_sha256 = "" # text pin',
        )
        self.config_path.write_text(original, encoding="utf-8")
        self.config_path.chmod(0o640)

        completed = self.run_cli("preflight")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        updated = self.config_path.read_text(encoding="utf-8")
        self.assertIn(f'expected_pdf_sha256 = "{sha256_bytes(self.pdf_bytes)}" # PDF pin', updated)
        self.assertIn(
            f'expected_text_sha256 = "{sha256_bytes(self.extracted_text)}" # text pin',
            updated,
        )
        self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o640)

    def test_preflight_does_not_rewrite_mismatched_pinned_hashes(self) -> None:
        self.write_config(expected_pdf_sha256="", expected_text_sha256="0" * 64)
        original = self.config_path.read_bytes()

        completed = self.run_cli("preflight")

        self.assert_failed_with(completed, "extracted text SHA-256 mismatch")
        self.assertEqual(self.config_path.read_bytes(), original)

    def test_run_uses_stable_task_names_and_never_persists_api_key(self) -> None:
        with LocalDeepSeekServer() as provider:
            self.write_config(api_url=provider.endpoint, deepseek_replicates=2, deepseek_concurrency=2)

            completed = self.run_cli("run")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(len(provider.requests), 2)
        self.assertTrue(
            all(item["authorization"] == f"Bearer {self.deepseek_secret}" for item in provider.requests)
        )

        arm_root = (
            self.project
            / "artifacts"
            / "reviews"
            / "deepseek-fixture"
            / "fixture-arm"
        )
        self.assertEqual(
            sorted(path.name for path in arm_root.glob("review-*")),
            ["review-001", "review-002"],
        )
        for review_id in ("review-001", "review-002"):
            manifest = json.loads((arm_root / review_id / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "valid")
            self.assertTrue((arm_root / review_id / "result" / "review.json").is_file())

        text_root = self.project / "artifacts" / "reviews" / "reviews-txt"
        self.assertEqual(
            sorted(path.name for path in text_root.glob("*.txt")),
            [
                "deepseek-fixture-arm-review-001.txt",
                "deepseek-fixture-arm-review-002.txt",
            ],
        )
        rendered = (text_root / "deepseek-fixture-arm-review-001.txt").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("(Your choice here)", rendered)
        self.assertNotIn("(No entry)", rendered)
        self.assertIn("- summary one", rendered)
        self.assertIn("A schema-valid fixture review.", rendered)
        self.assertIn("NOT_APPLICABLE_SIMULATED_REVIEW", rendered)
        summary = json.loads(
            (self.project / "artifacts" / "reviews" / "summary.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(summary["text_reviews"]["exported"], 2)

        for artifact in (self.project / "artifacts" / "reviews").rglob("*"):
            if artifact.is_file():
                self.assertNotIn(
                    self.deepseek_secret,
                    artifact.read_text(encoding="utf-8", errors="replace"),
                    f"API key leaked into {artifact}",
                )

    def test_export_text_regenerates_reviews_without_provider_calls(self) -> None:
        with LocalDeepSeekServer() as provider:
            self.write_config(api_url=provider.endpoint)
            run = self.run_cli("run")
            requests_after_run = len(provider.requests)
            text_root = self.project / "artifacts" / "reviews" / "reviews-txt"
            shutil.rmtree(text_root)

            exported = self.run_cli("export-text")

        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(exported.returncode, 0, exported.stderr)
        self.assertEqual(len(provider.requests), requests_after_run)
        payload = json.loads(exported.stdout)
        self.assertEqual(payload["exported"], 1)
        self.assertTrue(
            (text_root / "deepseek-fixture-arm-review-001.txt").is_file()
        )
    def test_run_enforces_provider_concurrency(self) -> None:

        with LocalDeepSeekServer(response_delay=0.15) as provider:
            self.write_config(
                api_url=provider.endpoint,
                deepseek_replicates=4,
                deepseek_concurrency=2,
                global_concurrency=4,
            )

            completed = self.run_cli("run")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(len(provider.requests), 4)
        self.assertEqual(provider.max_active_requests, 2)

    def test_gemini_interactions_uses_schema_and_never_persists_api_key(self) -> None:
        with LocalGeminiServer() as provider:
            self.write_config(
                deepseek_enabled=False,
                gemini_enabled=True,
                gemini_api_url=provider.endpoint,
            )

            completed = self.run_cli("run")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(len(provider.requests), 1)
        request = provider.requests[0]
        self.assertEqual(request["api_key"], self.gemini_secret)
        self.assertEqual(request["body"]["model"], "gemini-fixture")
        self.assertEqual(request["body"]["response_format"]["mime_type"], "application/json")
        self.assertEqual(
            request["body"]["response_format"]["schema"],
            json.loads((self.project / "schemas" / "gemini.json").read_text(encoding="utf-8")),
        )

        review_root = (
            self.project
            / "artifacts"
            / "reviews"
            / "gemini-fixture"
            / "fixture-arm"
            / "review-001"
        )
        review = json.loads((review_root / "result" / "review.json").read_text(encoding="utf-8"))
        self.assertEqual(review, valid_review())
        manifest = json.loads((review_root / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "valid")

        for artifact in (self.project / "artifacts" / "reviews").rglob("*"):
            if artifact.is_file():
                self.assertNotIn(
                    self.gemini_secret,
                    artifact.read_text(encoding="utf-8", errors="replace"),
                    f"Gemini API key leaked into {artifact}",
                )

    def test_poixe_gemini_content_uses_native_protocol_and_high_thinking(self) -> None:
        model = "gemini-fixture"
        with LocalNativeProviderServer("poixe_gemini", model) as provider:
            self.write_config(
                deepseek_enabled=False,
                gemini_enabled=True,
                gemini_adapter="poixe_gemini_content",
                gemini_api_url=provider.endpoint,
            )
            completed = self.run_cli("run")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(len(provider.requests), 1)
        request = provider.requests[0]
        self.assertEqual(request["google_api_key"], self.gemini_secret)
        self.assertEqual(
            request["path"],
            "/v1beta/models/gemini-fixture:generateContent",
        )
        self.assertEqual(
            request["body"]["generationConfig"]["thinkingConfig"],
            {"thinkingLevel": "high", "includeThoughts": False},
        )
        self.assertEqual(
            request["body"]["generationConfig"]["responseMimeType"],
            "application/json",
        )
        review_root = (
            self.project / "artifacts" / "reviews" / "gemini-fixture"
            / "fixture-arm" / "review-001"
        )
        self.assertEqual(
            json.loads((review_root / "result" / "review.json").read_text(encoding="utf-8")),
            valid_review(),
        )

    def test_openai_responses_uses_frontier_reasoning_and_structured_output(self) -> None:
        model = "gpt-fixture"
        with LocalNativeProviderServer("openai", model) as provider:
            self.write_config(
                deepseek_enabled=False,
                additional_providers=textwrap.dedent(
                    f"""

                    [providers.openai]
                    enabled = true
                    adapter = "openai_responses"
                    api_url = "{provider.endpoint}"
                    model = "{model}"
                    api_key_file = "keys/openai.txt"
                    replicates = 1
                    concurrency = 1
                    output_subdir = "openai-fixture"
                    max_output_tokens = 4096

                    [providers.openai.request]
                    reasoning_effort = "max"
                    reasoning_mode = "pro"
                    store = false
                    """
                ),
            )
            completed = self.run_cli("run")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(len(provider.requests), 1)
        request = provider.requests[0]
        self.assertEqual(request["authorization"], f"Bearer {self.openai_secret}")
        self.assertIsNone(request["api_key"])
        self.assertEqual(request["body"]["reasoning"], {"effort": "max", "mode": "pro"})
        self.assertFalse(request["body"]["store"])
        self.assertEqual(request["body"]["text"]["format"]["type"], "json_schema")
        self.assertTrue(request["body"]["text"]["format"]["strict"])
        self.assertEqual(
            request["body"]["text"]["format"]["schema"],
            json.loads((self.project / "schemas" / "gemini.json").read_text(encoding="utf-8")),
        )
        review_root = (
            self.project / "artifacts" / "reviews" / "openai-fixture"
            / "fixture-arm" / "review-001"
        )
        self.assertEqual(
            json.loads((review_root / "result" / "review.json").read_text(encoding="utf-8")),
            valid_review(),
        )
        sanitized = (
            review_root / "attempts" / "generation-001" / "provider-response.sanitized.json"
        ).read_text(encoding="utf-8")
        self.assertNotIn("private reasoning", sanitized)
        self.assertNotIn(self.openai_secret, sanitized)

    def test_claude_messages_uses_adaptive_max_and_structured_output(self) -> None:
        model = "claude-fixture"
        with LocalNativeProviderServer("claude", model) as provider:
            self.write_config(
                deepseek_enabled=False,
                additional_providers=textwrap.dedent(
                    f"""

                    [providers.claude]
                    enabled = true
                    adapter = "claude_messages"
                    api_url = "{provider.endpoint}"
                    model = "{model}"
                    api_key_file = "keys/claude.txt"
                    replicates = 1
                    concurrency = 1
                    output_subdir = "claude-fixture"
                    max_output_tokens = 4096

                    [providers.claude.request]
                    thinking_type = "adaptive"
                    effort = "max"
                    """
                ),
            )
            completed = self.run_cli("run")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(len(provider.requests), 1)
        request = provider.requests[0]
        self.assertIsNone(request["authorization"])
        self.assertEqual(request["api_key"], self.claude_secret)
        self.assertEqual(request["anthropic_version"], "2023-06-01")
        self.assertEqual(request["body"]["thinking"], {"type": "adaptive"})
        self.assertEqual(request["body"]["output_config"]["effort"], "max")
        self.assertEqual(
            request["body"]["output_config"]["format"]["type"],
            "json_schema",
        )
        review_root = (
            self.project / "artifacts" / "reviews" / "claude-fixture"
            / "fixture-arm" / "review-001"
        )
        self.assertEqual(
            json.loads((review_root / "result" / "review.json").read_text(encoding="utf-8")),
            valid_review(),
        )
        sanitized = (
            review_root / "attempts" / "generation-001" / "provider-response.sanitized.json"
        ).read_text(encoding="utf-8")
        self.assertNotIn("private thinking", sanitized)
        self.assertNotIn(self.claude_secret, sanitized)

    def test_glm_chat_completions_uses_enabled_max_reasoning(self) -> None:
        model = "glm-fixture"
        with LocalNativeProviderServer("glm", model) as provider:
            self.write_config(
                deepseek_enabled=False,
                additional_providers=textwrap.dedent(
                    f"""

                    [providers.glm]
                    enabled = true
                    adapter = "glm_chat_completions"
                    api_url = "{provider.endpoint}"
                    model = "{model}"
                    api_key_file = "keys/glm.txt"
                    replicates = 1
                    concurrency = 1
                    output_subdir = "glm-fixture"
                    max_output_tokens = 4096

                    [providers.glm.request]
                    thinking = true
                    reasoning_effort = "max"
                    """
                ),
            )
            completed = self.run_cli("run")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(len(provider.requests), 1)
        request = provider.requests[0]
        self.assertEqual(request["authorization"], f"Bearer {self.glm_secret}")
        self.assertEqual(request["body"]["thinking"], {"type": "enabled"})
        self.assertEqual(request["body"]["reasoning_effort"], "max")
        self.assertEqual(request["body"]["response_format"], {"type": "json_object"})
        review_root = (
            self.project / "artifacts" / "reviews" / "glm-fixture"
            / "fixture-arm" / "review-001"
        )
        self.assertEqual(
            json.loads((review_root / "result" / "review.json").read_text(encoding="utf-8")),
            valid_review(),
        )
        sanitized = (
            review_root / "attempts" / "generation-001" / "provider-response.sanitized.json"
        ).read_text(encoding="utf-8")
        self.assertNotIn("private reasoning", sanitized)
        self.assertNotIn(self.glm_secret, sanitized)


if __name__ == "__main__":
    unittest.main()
