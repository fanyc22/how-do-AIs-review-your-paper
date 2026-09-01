from __future__ import annotations

import http.client
import importlib.util
import io
import json
import re
import sys
import tempfile
import threading
import tomllib
import unittest
import zipfile
from pathlib import Path
from unittest import mock


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
WEB_SERVER_PATH = REPOSITORY_ROOT / "scripts" / "run_review_web.py"
TEST_EMAIL = "reviewer@example.com"
TEST_PASSWORD = "correct horse battery staple"


def load_web_module():
    spec = importlib.util.spec_from_file_location("review_web_for_test", WEB_SERVER_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load web module")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


WEB = load_web_module()


class ReviewWebTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary_directory.name)
        self.pdftotext = self.base / "pdftotext"
        self.pdfinfo = self.base / "pdfinfo"
        for executable in (self.pdftotext, self.pdfinfo):
            executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            executable.chmod(0o700)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def make_app(self):
        return WEB.ReviewWebApp(
            data_dir=self.base / "web-data",
            max_upload_bytes=1024 * 1024,
            pdftotext=self.pdftotext,
            pdfinfo=self.pdfinfo,
        )

    def account(self, app, email: str = TEST_EMAIL):
        authenticated = app.accounts.authenticate(email, TEST_PASSWORD)
        if authenticated is not None:
            return authenticated
        return app.accounts.register(email, TEST_PASSWORD)

    def fields(
        self,
        *,
        api_url: str = "http://127.0.0.1:9/chat/completions",
        api_key: str = "DEEPSEEK_WEB_TEST_SECRET",
        acknowledged: bool = False,
        replicates: int = 3,
        save_defaults: bool = True,
        meta_reviewer_enabled: bool = False,
    ) -> dict[str, str]:
        return {
            "deepseek_enabled": "true",
            "deepseek_api_url": api_url,
            "deepseek_model": "deepseek-fixture",
            "deepseek_api_key": api_key,
            "deepseek_replicates": str(replicates),
            "deepseek_concurrency": "2",
            "gemini_enabled": "false",
            "global_concurrency": "2",
            "meta_reviewer_enabled": str(meta_reviewer_enabled).lower(),
            "acknowledge_upload": str(acknowledged).lower(),
            "save_defaults": str(save_defaults).lower(),
        }

    def create_without_worker(self, app, **kwargs):
        user, data_key = self.account(app)
        with mock.patch.object(app, "_run_job"):
            return app.create_job(user_id=user.user_id, data_key=data_key, **kwargs)

    @staticmethod
    def request_json(connection, method: str, path: str, payload=None, headers=None):
        request_headers = dict(headers or {})
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            request_headers["Content-Type"] = "application/json"
            request_headers["Content-Length"] = str(len(body))
        connection.request(method, path, body=body, headers=request_headers)
        response = connection.getresponse()
        raw = response.read()
        parsed = json.loads(raw) if raw else {}
        return response, parsed, raw

    def test_frontend_is_english_hotcrp_style_and_has_account_forms(self) -> None:
        html = (WEB.WEB_ROOT / "index.html").read_text(encoding="utf-8")
        css = (WEB.WEB_ROOT / "styles.css").read_text(encoding="utf-8")
        javascript = (WEB.WEB_ROOT / "app.js").read_text(encoding="utf-8")

        self.assertIn('<html lang="en">', html)
        self.assertIn('id="loginForm"', html)
        self.assertIn('id="registerForm"', html)
        self.assertIn('id="saveDefaultsInput"', html)
        self.assertIn('id="saveDefaultsButton"', html)
        self.assertIn('id="downloadReviewsButton"', html)
        self.assertIn('id="metaReviewerEnabled"', html)
        self.assertIn('id="metaReviewPanel"', html)
        self.assertIn('id="scoreMatrix"', html)
        self.assertIn('class="panel job-options" id="jobOptions">', html)
        self.assertIn('class="paper-header"', html)
        self.assertIn('class="review-document"', html)
        self.assertEqual(html.count('class="provider-card"'), 5)
        self.assertEqual(html.count("<strong>Use Poixe relay</strong>"), 3)
        for provider_id in ("gemini", "openai", "claude"):
            self.assertEqual(html.count(f'id="{provider_id}UsePoixe"'), 1)
        self.assertNotIn('id="deepseekUsePoixe"', html)
        self.assertNotIn('id="glmUsePoixe"', html)
        self.assertIn('className = "review-field-label"', javascript)
        self.assertIn('table.className = "score-matrix"', javascript)
        self.assertIn("function renderScoreDistribution(field)", javascript)
        self.assertIn('class: "scorechart-s1"', javascript)
        self.assertIn('score.className = "score-value sv sv"', javascript)
        self.assertIn("const SCORE_MEANINGS = Object.freeze", javascript)
        self.assertIn("return 9 - Math.round", javascript)
        self.assertIn("function attachScoreTooltip(target, text)", javascript)
        self.assertIn('scoreTooltipElement.className = "score-tooltip"', javascript)
        self.assertIn("--submission-bg:", css)
        self.assertIn("-apple-system, BlinkMacSystemFont", css)
        self.assertIn('"Helvetica Neue", Arial, sans-serif', css)
        self.assertIn(".sv1 { color: #9c3131; }", css)
        self.assertIn(".sv9 { color: #00cc00; }", css)
        self.assertIn(".scorechart-axis", css)
        self.assertIn(".has-score-tooltip", css)
        self.assertIn(".score-tooltip", css)
        self.assertIsNone(re.search(r"[\u4e00-\u9fff]", html + javascript))
        self.assertNotIn("radial-gradient", css)

    def test_score_matrix_calculates_reviewer_values_means_and_distributions(self) -> None:
        output_root = self.base / "output"
        fixtures = [
            ("deepseek", 1, [2, 3, 4, 5, 3]),
            ("gemini", 1, [3, 3, 2, 3, 2]),
            ("deepseek", 2, [1, 2, 4, 4, 3]),
        ]
        names = [field_name for field_name, _label in WEB.SCORE_FIELDS]
        for provider, replicate, values in fixtures:
            task_dir = output_root / provider / f"review-{replicate:03d}"
            result_dir = task_dir / "result"
            result_dir.mkdir(parents=True)
            review = dict(zip(names, values, strict=True))
            review["paper_summary"] = [f"Summary from {provider} {replicate}"]
            (result_dir / "review.json").write_text(
                json.dumps(review),
                encoding="utf-8",
            )
            (task_dir / "manifest.json").write_text(
                json.dumps({"provider": provider, "replicate": replicate}),
                encoding="utf-8",
            )

        statistics, reviews = WEB.collect_review_scores(output_root)
        self.assertEqual(statistics["reviewCount"], 3)
        self.assertEqual(
            [reviewer["label"] for reviewer in statistics["reviewers"]],
            ["DeepSeek R1", "DeepSeek R2", "Gemini R1"],
        )
        overall = next(
            field for field in statistics["fields"] if field["id"] == "overall_merit"
        )
        self.assertEqual(overall["average"], 4.0)
        self.assertEqual(
            overall["distribution"],
            [
                {"score": 1, "count": 0, "percentage": 0.0},
                {"score": 2, "count": 0, "percentage": 0.0},
                {"score": 3, "count": 1, "percentage": 33.3},
                {"score": 4, "count": 1, "percentage": 33.3},
                {"score": 5, "count": 1, "percentage": 33.3},
            ],
        )
        self.assertEqual(len(reviews), 3)

    def test_meta_reviewer_uses_deepseek_and_never_persists_the_api_key(self) -> None:
        app = self.make_app()
        secret = "META_REVIEW_SECRET_MUST_NOT_PERSIST"
        job = self.create_without_worker(
            app,
            filename="paper.pdf",
            content=b"%PDF-1.7\n%%EOF\n",
            fields=self.fields(api_key=secret, meta_reviewer_enabled=True),
        )
        task_dir = job.output_root / "deepseek" / "review-001"
        result_dir = task_dir / "result"
        result_dir.mkdir(parents=True)
        score_values = {
            "readability": 3,
            "novelty": 4,
            "evaluation_methodology": 3,
            "overall_merit": 4,
            "reviewer_confidence": 3,
            "paper_summary": ["A concise summary"],
            "strengths": ["Strong evaluation"],
            "weaknesses": ["Limited scope"],
        }
        (result_dir / "review.json").write_text(
            json.dumps(score_values),
            encoding="utf-8",
        )
        (task_dir / "manifest.json").write_text(
            json.dumps({"provider": "deepseek", "replicate": 1}),
            encoding="utf-8",
        )
        statistics, reviews = app._write_score_statistics(job)
        response = mock.Mock(status_code=200)
        response.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "summary": "The reviewers are broadly positive.",
                                "consensus": ["The evaluation is strong."],
                                "disagreements": ["The scope needs discussion."],
                                "recommendation": "Discuss.",
                                "confidence": "High",
                            }
                        )
                    }
                }
            ]
        }
        with mock.patch.object(WEB.requests, "post", return_value=response) as post:
            result = app._request_meta_review(job, statistics, reviews)
        self.assertEqual(result["confidence"], "High")
        request = post.call_args
        self.assertEqual(request.args[0], "http://127.0.0.1:9/chat/completions")
        self.assertEqual(request.kwargs["headers"]["Authorization"], f"Bearer {secret}")
        self.assertEqual(request.kwargs["json"]["reasoning_effort"], "high")
        self.assertEqual(request.kwargs["json"]["thinking"], {"type": "enabled"})
        prompt = request.kwargs["json"]["messages"][1]["content"]
        self.assertIn("score_statistics", prompt)
        self.assertIn("Strong evaluation", prompt)

        with mock.patch.object(app, "_request_meta_review", return_value=result):
            app._generate_meta_artifacts(job)
        self.assertEqual(job.meta_status, "complete")
        self.assertTrue((job.output_root / "meta-review" / "meta-review.json").is_file())
        meta_text = job.output_root / "meta-review" / "meta-review.txt"
        self.assertIn("Overall merit: mean 4.0", meta_text.read_text(encoding="utf-8"))
        payload = app.job_payload(job)
        self.assertEqual(payload["metaReview"]["status"], "complete")
        self.assertEqual(payload["metaReview"]["statistics"]["reviewCount"], 1)
        self.assertTrue(payload["metaReview"]["textUrl"].endswith("/meta-review.txt"))
        app._remove_secrets(job)
        for path in job.job_dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(secret.encode(), path.read_bytes())

    def test_accounts_encrypt_keys_and_restore_saved_defaults(self) -> None:
        app = self.make_app()
        with self.assertRaisesRegex(ValueError, "valid email"):
            app.accounts.register("not-an-email", TEST_PASSWORD)
        with self.assertRaisesRegex(ValueError, "at least 10"):
            app.accounts.register("short@example.com", "too-short")
        user, data_key = app.accounts.register("Reviewer@Example.COM", TEST_PASSWORD)
        self.assertEqual(user.email, TEST_EMAIL)
        self.assertIsNone(app.accounts.authenticate(TEST_EMAIL, "incorrect password"))
        with self.assertRaisesRegex(ValueError, "already exists"):
            app.accounts.register(TEST_EMAIL, TEST_PASSWORD)

        secret = "PERSISTED_API_KEY_MUST_BE_ENCRYPTED"
        content = b"%PDF-1.7\n% uploaded fixture\n%%EOF\n"
        with mock.patch.object(app, "_run_job"):
            job = app.create_job(
                user_id=user.user_id,
                data_key=data_key,
                filename="paper.pdf",
                content=content,
                fields=self.fields(api_key=secret, replicates=6),
            )
        self.assertEqual(job.owner_id, user.user_id)
        profile = app.accounts.load_profile(user.user_id, data_key)
        self.assertEqual(profile.api_keys["deepseek"], secret)
        self.assertEqual(profile.settings["providers"]["deepseek"]["replicates"], 6)
        self.assertEqual((self.base / "web-data").stat().st_mode & 0o777, 0o700)
        self.assertEqual(app.accounts.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(job.job_dir.parent.stat().st_mode & 0o777, 0o700)

        with mock.patch.object(app, "_run_job"):
            reused_job = app.create_job(
                user_id=user.user_id,
                data_key=data_key,
                filename="second-paper.pdf",
                content=content,
                fields=self.fields(api_key="", replicates=2, save_defaults=False),
            )
        reused_key_path = reused_job.job_dir / ".deepseek.key"
        self.assertEqual(reused_key_path.read_text(encoding="utf-8").strip(), secret)
        app._remove_secrets(reused_job)

        database_files = (self.base / "web-data").glob("accounts.sqlite3*")
        for path in database_files:
            self.assertNotIn(secret.encode(), path.read_bytes())

        restarted = self.make_app()
        authenticated = restarted.accounts.authenticate(TEST_EMAIL, TEST_PASSWORD)
        self.assertIsNotNone(authenticated)
        restored_user, restored_key = authenticated
        session = restarted.sessions.create(restored_user, restored_key)
        payload = restarted.config_payload(session)
        raw_payload = json.dumps(payload)
        self.assertTrue(payload["providers"]["deepseek"]["hasApiKey"])
        self.assertEqual(payload["providers"]["deepseek"]["replicates"], 6)
        self.assertNotIn(secret, raw_payload)

    def test_job_config_is_generated_from_account_form_without_base_toml(self) -> None:
        app = self.make_app()
        content = b"%PDF-1.7\n% uploaded fixture\n%%EOF\n"
        secret = "DEEPSEEK_WEB_TEST_SECRET"

        job = self.create_without_worker(
            app,
            filename="../../paper.pdf",
            content=content,
            fields=self.fields(api_key=secret, replicates=4),
        )

        generated = app.runner_module.load_config(job.job_dir / "job.toml")
        parsed = tomllib.loads((job.job_dir / "job.toml").read_text(encoding="utf-8"))
        deepseek = next(
            provider for provider in generated.providers if provider.provider_id == "deepseek"
        )
        self.assertEqual(job.filename, "paper.pdf")
        self.assertEqual(generated.pdf.read_bytes(), content)
        self.assertEqual(generated.output_root, job.output_root)
        self.assertEqual(generated.experiment_id, "web-review")
        self.assertEqual(deepseek.model, "deepseek-fixture")
        self.assertEqual(deepseek.replicates, 4)
        self.assertEqual(deepseek.concurrency, 2)
        self.assertEqual(deepseek.api_key_file.read_text(encoding="utf-8").strip(), secret)
        self.assertNotIn(secret, (job.job_dir / "job.toml").read_text(encoding="utf-8"))
        self.assertEqual(parsed["execution"]["global_concurrency"], 2)
        self.assertFalse(parsed["execution"]["require_upload_acknowledgement"])
        self.assertEqual(parsed["providers"]["openai"]["model"], "gpt-5.6-sol")
        self.assertEqual(
            parsed["providers"]["openai"]["request"],
            {"reasoning_effort": "max", "reasoning_mode": "pro", "store": False},
        )
        self.assertEqual(parsed["providers"]["claude"]["model"], "claude-fable-5")
        self.assertEqual(
            parsed["providers"]["claude"]["request"],
            {"thinking_type": "adaptive", "effort": "max"},
        )
        self.assertEqual(parsed["providers"]["glm"]["model"], "glm-5.2")
        self.assertEqual(
            parsed["providers"]["glm"]["request"],
            {"thinking": True, "reasoning_effort": "max"},
        )

        app._remove_secrets(job)
        self.assertFalse(deepseek.api_key_file.exists())

    def test_poixe_routes_and_keys_are_independent_per_provider(self) -> None:
        app = self.make_app()
        user, data_key = app.accounts.register(TEST_EMAIL, TEST_PASSWORD)
        content = b"%PDF-1.7\n% uploaded fixture\n%%EOF\n"
        secrets = {
            "gemini": "GEMINI_OFFICIAL_SECRET",
            "gemini_poixe": "GEMINI_POIXE_SECRET",
            "openai": "OPENAI_OFFICIAL_SECRET",
            "openai_poixe": "OPENAI_POIXE_SECRET",
            "claude": "CLAUDE_OFFICIAL_SECRET",
            "claude_poixe": "CLAUDE_POIXE_SECRET",
        }
        fields = {
            "deepseek_enabled": "false",
            "gemini_enabled": "true",
            "gemini_use_poixe": "true",
            "gemini_api_url": "https://gemini.example.test/v1beta/interactions",
            "gemini_model": "google/gemini-fixture",
            "gemini_api_key": secrets["gemini"],
            "gemini_poixe_api_key": secrets["gemini_poixe"],
            "gemini_replicates": "1",
            "gemini_concurrency": "1",
            "openai_enabled": "true",
            "openai_use_poixe": "true",
            "openai_api_url": "https://openai.example.test/v1/responses",
            "openai_model": "gpt-fixture",
            "openai_api_key": secrets["openai"],
            "openai_poixe_api_key": secrets["openai_poixe"],
            "openai_replicates": "1",
            "openai_concurrency": "1",
            "claude_enabled": "true",
            "claude_use_poixe": "false",
            "claude_api_url": "https://claude.example.test/v1/messages",
            "claude_model": "claude-fixture",
            "claude_api_key": secrets["claude"],
            "claude_poixe_api_key": secrets["claude_poixe"],
            "claude_replicates": "1",
            "claude_concurrency": "1",
            "glm_enabled": "false",
            "global_concurrency": "3",
            "meta_reviewer_enabled": "false",
            "acknowledge_upload": "true",
            "save_defaults": "true",
        }

        with mock.patch.object(app, "_run_job"):
            job = app.create_job(
                user_id=user.user_id,
                data_key=data_key,
                filename="paper.pdf",
                content=content,
                fields=fields,
            )

        parsed = tomllib.loads((job.job_dir / "job.toml").read_text(encoding="utf-8"))
        self.assertEqual(
            parsed["providers"]["gemini"]["adapter"],
            "poixe_gemini_content",
        )
        self.assertEqual(
            parsed["providers"]["gemini"]["api_url"],
            "https://api.poixe.com/v1beta/models/"
            "google%2Fgemini-fixture:generateContent",
        )
        self.assertEqual(
            parsed["providers"]["openai"]["adapter"],
            "poixe_openai_responses",
        )
        self.assertEqual(
            parsed["providers"]["openai"]["api_url"],
            "https://api.poixe.com/v1/responses",
        )
        self.assertEqual(
            parsed["providers"]["claude"]["adapter"],
            "claude_messages",
        )
        self.assertEqual(
            parsed["providers"]["claude"]["api_url"],
            fields["claude_api_url"],
        )
        self.assertEqual(
            (job.job_dir / ".gemini.key").read_text(encoding="utf-8").strip(),
            secrets["gemini_poixe"],
        )
        self.assertEqual(
            (job.job_dir / ".openai.key").read_text(encoding="utf-8").strip(),
            secrets["openai_poixe"],
        )
        self.assertEqual(
            (job.job_dir / ".claude.key").read_text(encoding="utf-8").strip(),
            secrets["claude"],
        )

        restored = self.make_app()
        authenticated = restored.accounts.authenticate(TEST_EMAIL, TEST_PASSWORD)
        self.assertIsNotNone(authenticated)
        restored_user, restored_data_key = authenticated
        profile = restored.accounts.load_profile(restored_user.user_id, restored_data_key)
        self.assertEqual(profile.api_keys, secrets)
        session = restored.sessions.create(restored_user, restored_data_key)
        payload = restored.config_payload(session)
        for provider_id, use_poixe in (
            ("gemini", True),
            ("openai", True),
            ("claude", False),
        ):
            provider = payload["providers"][provider_id]
            self.assertEqual(provider["usePoixe"], use_poixe)
            self.assertTrue(provider["hasApiKey"])
            self.assertTrue(provider["hasPoixeApiKey"])
        raw_payload = json.dumps(payload)
        for secret in secrets.values():
            self.assertNotIn(secret, raw_payload)
            for database_path in (self.base / "web-data").glob("accounts.sqlite3*"):
                self.assertNotIn(secret.encode(), database_path.read_bytes())

        app._remove_secrets(job)

    def test_form_validation_requires_key_count_bounds_and_external_consent(self) -> None:
        app = self.make_app()
        content = b"%PDF-1.4\n%%EOF\n"

        with self.assertRaisesRegex(ValueError, "PDF signature"):
            self.create_without_worker(
                app,
                filename="paper.pdf",
                content=b"not a pdf",
                fields=self.fields(),
            )
        with self.assertRaisesRegex(ValueError, "API key"):
            self.create_without_worker(
                app,
                filename="paper.pdf",
                content=content,
                fields=self.fields(api_key=""),
            )
        with self.assertRaisesRegex(ValueError, "between 1 and 20"):
            self.create_without_worker(
                app,
                filename="paper.pdf",
                content=content,
                fields=self.fields(replicates=21),
            )
        with self.assertRaisesRegex(ValueError, "Confirm"):
            self.create_without_worker(
                app,
                filename="paper.pdf",
                content=content,
                fields=self.fields(
                    api_url="https://example.invalid/chat/completions",
                    acknowledged=False,
                ),
            )

    def multipart_body(self, fields: dict[str, str], *, boundary: str) -> bytes:
        chunks: list[bytes] = []
        for name, value in fields.items():
            chunks.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{value}\r\n"
                ).encode()
            )
        chunks.append(
            (
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="pdf"; filename="paper.pdf"\r\n'
                "Content-Type: application/pdf\r\n\r\n"
            ).encode()
        )
        chunks.append(b"%PDF-1.4\n%%EOF\n")
        chunks.append(f"\r\n--{boundary}--\r\n".encode())
        return b"".join(chunks)

    def test_http_auth_csrf_persistence_and_user_isolation(self) -> None:
        app = self.make_app()
        server = WEB.ReviewHTTPServer(("127.0.0.1", 0), app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        other_connection = http.client.HTTPConnection(
            "127.0.0.1", server.server_port, timeout=5
        )
        boundary = "----review-web-test-boundary"
        secret = "HTTP_FORM_SECRET_MUST_NOT_BE_RETURNED"
        body = self.multipart_body(
            self.fields(api_key="", replicates=5, save_defaults=False),
            boundary=boundary,
        )
        try:
            connection.request("GET", "/")
            page_response = connection.getresponse()
            page = page_response.read().decode()
            self.assertEqual(page_response.status, 200)
            self.assertIn("Create account", page)
            self.assertIn('class="paper-header"', page)

            session_response, session_payload, _ = self.request_json(
                connection, "GET", "/api/session"
            )
            self.assertEqual(session_response.status, 200)
            self.assertFalse(session_payload["authenticated"])
            config_response, _, _ = self.request_json(connection, "GET", "/api/config")
            self.assertEqual(config_response.status, 401)

            register_response, register_payload, _ = self.request_json(
                connection,
                "POST",
                "/api/auth/register",
                {"email": TEST_EMAIL, "password": TEST_PASSWORD},
            )
            self.assertEqual(register_response.status, 201)
            cookie_header = register_response.getheader("Set-Cookie")
            self.assertIn("HttpOnly", cookie_header)
            self.assertIn("SameSite=Strict", cookie_header)
            cookie = cookie_header.split(";", 1)[0]
            csrf = register_payload["csrfToken"]

            authenticated_headers = {"Cookie": cookie}
            config_response, config_payload, _ = self.request_json(
                connection, "GET", "/api/config", headers=authenticated_headers
            )
            self.assertEqual(config_response.status, 200)
            self.assertFalse(config_payload["providers"]["deepseek"]["hasApiKey"])

            profile_payload = {
                "globalConcurrency": 3,
                "providers": {
                    provider_id: {
                        "enabled": settings["enabled"],
                        "apiUrl": settings["apiUrl"],
                        "model": settings["model"],
                        "apiKey": secret if provider_id == "deepseek" else "",
                        "replicates": 5 if provider_id == "deepseek" else settings["replicates"],
                        "concurrency": settings["concurrency"],
                    }
                    for provider_id, settings in config_payload["providers"].items()
                },
            }
            profile_response, saved_profile, raw_profile = self.request_json(
                connection,
                "POST",
                "/api/profile",
                profile_payload,
                headers={**authenticated_headers, "X-CSRF-Token": csrf},
            )
            self.assertEqual(profile_response.status, 200)
            self.assertTrue(saved_profile["providers"]["deepseek"]["hasApiKey"])
            self.assertEqual(saved_profile["providers"]["deepseek"]["replicates"], 5)
            self.assertEqual(saved_profile["globalConcurrency"], 3)
            self.assertNotIn(secret, raw_profile.decode())

            connection.request(
                "POST",
                "/api/jobs",
                body=body,
                headers={
                    **authenticated_headers,
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                    "Content-Length": str(len(body)),
                },
            )
            csrf_response = connection.getresponse()
            csrf_response.read()
            self.assertEqual(csrf_response.status, 403)

            with mock.patch.object(app, "_run_job"):
                connection.request(
                    "POST",
                    "/api/jobs",
                    body=body,
                    headers={
                        **authenticated_headers,
                        "X-CSRF-Token": csrf,
                        "Content-Type": f"multipart/form-data; boundary={boundary}",
                        "Content-Length": str(len(body)),
                    },
                )
                upload_response = connection.getresponse()
                upload_payload = json.loads(upload_response.read())
            self.assertEqual(upload_response.status, 202)

            job = app.jobs.get(upload_payload["id"])
            self.assertIsNotNone(job)
            reviews_dir = job.output_root / "reviews-txt"
            reviews_dir.mkdir(parents=True)
            review = reviews_dir / "deepseek-fixture-review-001.txt"
            review.write_text("==*== Paper summary\n\nA useful review.\n", encoding="utf-8")
            second_review = reviews_dir / "deepseek-fixture-review-002.txt"
            second_review.write_text(
                "==*== Paper summary\n\nA second complete review.\n",
                encoding="utf-8",
            )
            meta_dir = job.output_root / "meta-review"
            meta_dir.mkdir()
            (meta_dir / "statistics.json").write_text(
                json.dumps({"reviewCount": 2, "reviewers": [], "fields": []}),
                encoding="utf-8",
            )
            (meta_dir / "meta-review.txt").write_text(
                "Meta review\n\nA combined assessment.\n",
                encoding="utf-8",
            )
            job.meta_status = "complete"

            connection.request("GET", upload_payload["url"], headers=authenticated_headers)
            status_response = connection.getresponse()
            raw_status = status_response.read()
            status_payload = json.loads(raw_status)
            self.assertEqual(status_response.status, 200)
            self.assertEqual(status_payload["providers"][0]["replicates"], 5)
            self.assertEqual(len(status_payload["reviews"]), 2)
            self.assertEqual(status_payload["metaReview"]["status"], "complete")
            self.assertEqual(status_payload["metaReview"]["statistics"]["reviewCount"], 2)
            self.assertNotIn(secret, raw_status.decode())
            self.assertNotIn(str(job.job_dir), raw_status.decode())

            connection.request(
                "GET",
                status_payload["reviewsDownloadUrl"],
                headers=authenticated_headers,
            )
            archive_response = connection.getresponse()
            archive_bytes = archive_response.read()
            self.assertEqual(archive_response.status, 200)
            self.assertEqual(archive_response.getheader("Content-Type"), "application/zip")
            self.assertIn("attachment;", archive_response.getheader("Content-Disposition"))
            with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
                self.assertEqual(
                    archive.namelist(),
                    [
                        "deepseek-fixture-review-001.txt",
                        "deepseek-fixture-review-002.txt",
                    ],
                )
                self.assertIn("A useful review.", archive.read(archive.namelist()[0]).decode())
                self.assertIn(
                    "A second complete review.",
                    archive.read(archive.namelist()[1]).decode(),
                )

            connection.request(
                "GET",
                status_payload["metaReview"]["textUrl"],
                headers=authenticated_headers,
            )
            meta_response = connection.getresponse()
            meta_content = meta_response.read().decode()
            self.assertEqual(meta_response.status, 200)
            self.assertIn("attachment;", meta_response.getheader("Content-Disposition"))
            self.assertIn("A combined assessment.", meta_content)

            config_response, saved_config, raw_config = self.request_json(
                connection, "GET", "/api/config", headers=authenticated_headers
            )
            self.assertEqual(config_response.status, 200)
            self.assertEqual(saved_config["providers"]["deepseek"]["replicates"], 5)
            self.assertEqual(saved_config["globalConcurrency"], 3)
            self.assertTrue(saved_config["providers"]["deepseek"]["hasApiKey"])
            self.assertNotIn(secret, raw_config.decode())

            other_register, other_session, _ = self.request_json(
                other_connection,
                "POST",
                "/api/auth/register",
                {"email": "other@example.com", "password": TEST_PASSWORD},
            )
            self.assertEqual(other_register.status, 201)
            other_cookie = other_register.getheader("Set-Cookie").split(";", 1)[0]
            other_connection.request(
                "GET",
                upload_payload["url"],
                headers={"Cookie": other_cookie},
            )
            isolated_response = other_connection.getresponse()
            isolated_response.read()
            self.assertEqual(isolated_response.status, 404)
            self.assertNotEqual(other_session["email"], register_payload["email"])
            other_connection.request(
                "GET",
                status_payload["reviewsDownloadUrl"],
                headers={"Cookie": other_cookie},
            )
            isolated_archive_response = other_connection.getresponse()
            isolated_archive_response.read()
            self.assertEqual(isolated_archive_response.status, 404)
            other_connection.request(
                "GET",
                status_payload["metaReview"]["textUrl"],
                headers={"Cookie": other_cookie},
            )
            isolated_meta_response = other_connection.getresponse()
            isolated_meta_response.read()
            self.assertEqual(isolated_meta_response.status, 404)

            review_url = status_payload["reviews"][0]["url"]
            connection.request("GET", review_url, headers=authenticated_headers)
            review_response = connection.getresponse()
            self.assertEqual(review_response.status, 200)
            self.assertIn("A useful review.", review_response.read().decode())

            logout_response, _, _ = self.request_json(
                connection,
                "POST",
                "/api/auth/logout",
                headers={**authenticated_headers, "X-CSRF-Token": csrf},
            )
            self.assertEqual(logout_response.status, 200)
            login_response, login_payload, _ = self.request_json(
                connection,
                "POST",
                "/api/auth/login",
                {"email": TEST_EMAIL, "password": TEST_PASSWORD},
            )
            self.assertEqual(login_response.status, 200)
            login_cookie = login_response.getheader("Set-Cookie").split(";", 1)[0]
            restored_response, restored_config, restored_raw = self.request_json(
                connection,
                "GET",
                "/api/config",
                headers={"Cookie": login_cookie},
            )
            self.assertEqual(restored_response.status, 200)
            self.assertTrue(restored_config["providers"]["deepseek"]["hasApiKey"])
            self.assertEqual(restored_config["providers"]["deepseek"]["replicates"], 5)
            self.assertNotIn(secret, restored_raw.decode())
            self.assertTrue(login_payload["authenticated"])
        finally:
            connection.close()
            other_connection.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
