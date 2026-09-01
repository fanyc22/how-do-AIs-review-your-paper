#!/usr/bin/env python3
"""Continuously running local web UI for PDF review jobs."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import importlib.util
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.parser import BytesParser
from email.policy import default as email_policy
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import requests


os.umask(0o077)

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = REPOSITORY_ROOT / "scripts" / "run_ai_reviews.py"
WEB_ROOT = REPOSITORY_ROOT / "web"
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,189}$")
SESSION_COOKIE = "paper_review_session"
SESSION_LIFETIME_SECONDS = 7 * 24 * 60 * 60
PASSWORD_MIN_LENGTH = 10
PASSWORD_MAX_LENGTH = 256
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
}
MAX_REPLICATES = 20
MAX_PROVIDER_CONCURRENCY = 10
MAX_GLOBAL_CONCURRENCY = 20
SCORE_FIELDS = (
    ("readability", "Readability"),
    ("novelty", "Novelty"),
    ("evaluation_methodology", "Evaluation methodology"),
    ("overall_merit", "Overall merit"),
    ("reviewer_confidence", "Reviewer confidence"),
)
SCORE_RANGES = {
    "readability": range(1, 4),
    "novelty": range(1, 5),
    "evaluation_methodology": range(1, 5),
    "overall_merit": range(1, 6),
    "reviewer_confidence": range(1, 4),
}
PROVIDER_LABELS = {
    "deepseek": "DeepSeek",
    "gemini": "Gemini",
    "openai": "GPT",
    "claude": "Claude",
    "glm": "GLM",
}
PROVIDER_DEFAULTS: dict[str, dict[str, Any]] = {
    "deepseek": {
        "label": "DeepSeek",
        "enabled": True,
        "adapter": "deepseek_chat_completions",
        "api_url": "https://api.deepseek.com/chat/completions",
        "model": "deepseek-v4-pro",
        "replicates": 1,
        "concurrency": 1,
        "output_subdir": "deepseek",
        "max_output_tokens": 32768,
        "request": {"thinking": True, "reasoning_effort": "high"},
    },
    "gemini": {
        "label": "Gemini",
        "enabled": False,
        "adapter": "gemini_interactions",
        "api_url": "https://generativelanguage.googleapis.com/v1beta/interactions",
        "model": "gemini-3.5-flash",
        "replicates": 1,
        "concurrency": 1,
        "output_subdir": "gemini",
        "max_output_tokens": 32768,
        "request": {
            "thinking_level": "high",
            "thinking_summaries": "none",
            "store": False,
        },
    },
    "openai": {
        "label": "GPT",
        "enabled": False,
        "adapter": "openai_responses",
        "api_url": "https://api.openai.com/v1/responses",
        "model": "gpt-5.6-sol",
        "replicates": 1,
        "concurrency": 1,
        "output_subdir": "openai",
        "max_output_tokens": 65536,
        "request": {
            "reasoning_effort": "max",
            "reasoning_mode": "pro",
            "store": False,
        },
    },
    "claude": {
        "label": "Claude",
        "enabled": False,
        "adapter": "claude_messages",
        "api_url": "https://api.anthropic.com/v1/messages",
        "model": "claude-fable-5",
        "replicates": 1,
        "concurrency": 1,
        "output_subdir": "claude",
        "max_output_tokens": 65536,
        "request": {
            "thinking_type": "adaptive",
            "effort": "max",
        },
    },
    "glm": {
        "label": "GLM",
        "enabled": False,
        "adapter": "glm_chat_completions",
        "api_url": "https://api.z.ai/api/paas/v4/chat/completions",
        "model": "glm-5.2",
        "replicates": 1,
        "concurrency": 1,
        "output_subdir": "glm",
        "max_output_tokens": 65536,
        "request": {
            "thinking": True,
            "reasoning_effort": "max",
        },
    },
}
POIXE_PROVIDER_SETTINGS: dict[str, dict[str, str]] = {
    "gemini": {
        "api_key_id": "gemini_poixe",
        "adapter": "poixe_gemini_content",
    },
    "openai": {
        "api_key_id": "openai_poixe",
        "adapter": "poixe_openai_responses",
        "api_url": "https://api.poixe.com/v1/responses",
    },
    "claude": {
        "api_key_id": "claude_poixe",
        "adapter": "poixe_claude_messages",
        "api_url": "https://api.poixe.com/v1/messages",
    },
}
SAVED_API_KEY_IDS = frozenset(PROVIDER_DEFAULTS) | frozenset(
    settings["api_key_id"] for settings in POIXE_PROVIDER_SETTINGS.values()
)


def poixe_api_url(provider_id: str, model: str) -> str | None:
    settings = POIXE_PROVIDER_SETTINGS.get(provider_id)
    if settings is None:
        return None
    if provider_id == "gemini":
        encoded_model = quote(model, safe="")
        return (
            "https://api.poixe.com/v1beta/models/"
            f"{encoded_model}:generateContent"
        )
    return settings["api_url"]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_runner_module() -> Any:
    spec = importlib.util.spec_from_file_location("ai_review_runner", RUNNER_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load review runner: {RUNNER_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, (tuple, list)):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    raise TypeError(f"unsupported TOML value: {type(value).__name__}")


@dataclass(frozen=True)
class ProviderOptions:
    provider_id: str
    enabled: bool
    api_url: str
    request_api_url: str
    adapter: str
    use_poixe: bool
    model: str
    api_key: str = field(repr=False)
    replicates: int = 1
    concurrency: int = 1


@dataclass(frozen=True)
class JobOptions:
    providers: tuple[ProviderOptions, ...]
    global_concurrency: int
    meta_reviewer_enabled: bool
    acknowledged: bool
    requires_acknowledgement: bool


def render_job_config(
    *,
    job_id: str,
    pdf: Path,
    output_root: Path,
    pdftotext: Path,
    pdfinfo: Path,
    options: JobOptions,
    key_paths: dict[str, Path],
) -> str:
    """Render the runner config generated from one web form submission."""
    lines = [
        "# Generated by scripts/run_review_web.py from one web submission.",
        "schema_version = 1",
        f"project_root = {toml_value(str(REPOSITORY_ROOT))}",
        "",
        "[experiment]",
        'id = "web-review"',
        f"variant_id = {toml_value('job-' + job_id[:12])}",
        "",
        "[document]",
        f"pdf = {toml_value(str(pdf))}",
        'expected_pdf_sha256 = ""',
        "",
        "[extractor]",
        f"program = {toml_value(str(pdftotext))}",
        'args = ["-raw", "-enc", "UTF-8"]',
        f"pdfinfo_program = {toml_value(str(pdfinfo))}",
        'expected_text_sha256 = ""',
        "",
        "[prompt]",
        f"system = {toml_value(str(REPOSITORY_ROOT / 'prompts/reviewer_v1/system.txt'))}",
        f"user_template = {toml_value(str(REPOSITORY_ROOT / 'prompts/reviewer_v1/user.txt'))}",
        'manuscript_placeholder = "{{MANUSCRIPT_TEXT}}"',
        f"review_template = {toml_value(str(REPOSITORY_ROOT / 'review-template.txt'))}",
        "",
        "[validation]",
        f"local_schema = {toml_value(str(REPOSITORY_ROOT / 'schemas/reviewer_v1.schema.json'))}",
        f"gemini_provider_schema = {toml_value(str(REPOSITORY_ROOT / 'schemas/reviewer_v1.gemini.schema.json'))}",
        "",
        "[output]",
        f"root = {toml_value(str(output_root))}",
        'existing_policy = "error"',
        "",
        "[execution]",
        f"global_concurrency = {options.global_concurrency}",
        "fail_fast = false",
        f"require_upload_acknowledgement = {toml_value(options.requires_acknowledgement)}",
        "",
        "[retry]",
        "generation_attempts = 3",
        "transport_attempts = 4",
        "http_statuses = [408, 429, 500, 502, 503, 504]",
        "initial_backoff_seconds = 1.0",
        "max_backoff_seconds = 30.0",
        "",
        "[timeouts]",
        "connect_seconds = 30.0",
        "read_seconds = 900.0",
    ]
    submitted = {provider.provider_id: provider for provider in options.providers}
    for provider_id, defaults in PROVIDER_DEFAULTS.items():
        provider = submitted[provider_id]
        lines.extend(
            [
                "",
                f"[providers.{provider_id}]",
                f"enabled = {toml_value(provider.enabled)}",
                f"adapter = {toml_value(provider.adapter)}",
                f"api_url = {toml_value(provider.request_api_url)}",
                f"model = {toml_value(provider.model)}",
                f"api_key_file = {toml_value(str(key_paths[provider_id]))}",
                f"replicates = {provider.replicates}",
                f"concurrency = {provider.concurrency}",
                f"output_subdir = {toml_value(defaults['output_subdir'])}",
                f"max_output_tokens = {defaults['max_output_tokens']}",
                "",
                f"[providers.{provider_id}.request]",
            ]
        )
        lines.extend(
            f"{key} = {toml_value(value)}"
            for key, value in defaults["request"].items()
        )
    return "\n".join(lines) + "\n"


@dataclass
class Job:
    job_id: str
    owner_id: int
    filename: str
    job_dir: Path
    output_root: Path
    acknowledged: bool
    providers: tuple[dict[str, Any], ...]
    secret_paths: tuple[Path, ...] = field(repr=False)
    meta_reviewer_enabled: bool = False
    meta_reviewer: dict[str, Any] | None = None
    meta_api_key_path: Path | None = field(default=None, repr=False)
    meta_status: str = "disabled"
    meta_error: str | None = None
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)
    status: str = "queued"
    message: str = "The review job is queued"
    error: str | None = None
    return_code: int | None = None


class JobStore:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.RLock()

    def add(self, job: Job) -> None:
        with self._lock:
            self._jobs[job.job_id] = job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def update(self, job: Job, **changes: Any) -> None:
        with self._lock:
            for name, value in changes.items():
                setattr(job, name, value)
            job.updated_at = utc_now()


def find_executable(name: str, supplied: Path | None) -> Path:
    if supplied is not None:
        resolved = supplied.expanduser().resolve()
    else:
        discovered = shutil.which(name)
        if discovered is None:
            raise RuntimeError(f"required executable is not installed: {name}")
        resolved = Path(discovered).resolve()
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise RuntimeError(f"required executable is not executable: {resolved}")
    return resolved


def required_text(
    fields: dict[str, str],
    name: str,
    label: str,
    *,
    default: str = "",
    max_length: int = 500,
) -> str:
    value = fields.get(name, default).strip()
    if not value:
        raise ValueError(f"Enter {label}")
    if len(value) > max_length:
        raise ValueError(f"{label} is too long")
    return value


def integer_field(
    fields: dict[str, str],
    name: str,
    label: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = fields.get(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{label} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{label} must be between {minimum} and {maximum}")
    return value


def checked(fields: dict[str, str], name: str, *, default: bool = False) -> bool:
    if name not in fields:
        return default
    return fields[name].strip().lower() in {"true", "1", "yes", "on"}


def default_profile_settings() -> dict[str, Any]:
    return {
        "providers": {
            provider_id: {
                "enabled": bool(defaults["enabled"]),
                "apiUrl": str(defaults["api_url"]),
                "usePoixe": False,
                "model": str(defaults["model"]),
                "replicates": int(defaults["replicates"]),
                "concurrency": int(defaults["concurrency"]),
            }
            for provider_id, defaults in PROVIDER_DEFAULTS.items()
        },
        "globalConcurrency": 2,
        "metaReviewerEnabled": False,
    }


def collect_review_scores(output_root: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Collect valid review JSON and build a HotCRP-style score matrix."""
    reviews: list[dict[str, Any]] = []
    reviewers: list[dict[str, Any]] = []
    for index, review_path in enumerate(sorted(output_root.rglob("result/review.json")), 1):
        try:
            review = json.loads(review_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            continue
        if not isinstance(review, dict):
            continue
        manifest_path = review_path.parent.parent / "manifest.json"
        manifest: dict[str, Any] = {}
        try:
            loaded_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded_manifest, dict):
                manifest = loaded_manifest
        except (OSError, json.JSONDecodeError, TypeError):
            pass
        provider = str(manifest.get("provider") or review_path.parents[2].name)
        replicate = manifest.get("replicate")
        if type(replicate) is not int:
            match = re.search(r"review-(\d+)$", review_path.parent.parent.name)
            replicate = int(match.group(1)) if match else index
        score_values = {
            field_name: review.get(field_name)
            for field_name, _label in SCORE_FIELDS
            if type(review.get(field_name)) is int
        }
        reviewer_id = f"{provider}-{replicate}"
        reviewers.append(
            {
                "id": reviewer_id,
                "label": f"{PROVIDER_LABELS.get(provider, provider)} R{replicate}",
                "provider": provider,
                "replicate": replicate,
                "scores": score_values,
            }
        )
        reviews.append(
            {
                "reviewer": reviewer_id,
                "provider": provider,
                "replicate": replicate,
                "review": review,
            }
        )

    fields: list[dict[str, Any]] = []
    for field_name, label in SCORE_FIELDS:
        values = [
            reviewer["scores"][field_name]
            for reviewer in reviewers
            if field_name in reviewer["scores"]
        ]
        distribution = [
            {
                "score": score,
                "count": values.count(score),
                "percentage": round(values.count(score) * 100 / len(values), 1),
            }
            for score in SCORE_RANGES[field_name]
        ] if values else []
        fields.append(
            {
                "id": field_name,
                "label": label,
                "count": len(values),
                "average": round(sum(values) / len(values), 2) if values else None,
                "distribution": distribution,
            }
        )
    return {
        "reviewCount": len(reviewers),
        "reviewers": reviewers,
        "fields": fields,
    }, reviews


def render_meta_review_text(statistics: dict[str, Any], review: dict[str, Any]) -> str:
    lines = ["Meta review", "", "Score summary", "-------------"]
    for field in statistics.get("fields", []):
        distribution = ", ".join(
            f"{item['score']}: {item['count']}"
            for item in field.get("distribution", [])
        )
        lines.append(
            f"{field.get('label')}: mean {field.get('average')}"
            + (f"; distribution {distribution}" if distribution else "")
        )
    sections = (
        ("Overall summary", "summary"),
        ("Consensus", "consensus"),
        ("Reviewer disagreements", "disagreements"),
        ("Recommendation", "recommendation"),
        ("Confidence", "confidence"),
    )
    for heading, key in sections:
        value = review.get(key)
        if value in (None, "", []):
            continue
        lines.extend(["", heading, "-" * len(heading)])
        if isinstance(value, list):
            lines.extend(f"- {item}" for item in value)
        else:
            lines.append(str(value))
    return "\n".join(lines).rstrip() + "\n"


def normalized_email(value: str) -> str:
    email = value.strip().lower()
    if len(email) > 254 or not EMAIL_RE.fullmatch(email):
        raise ValueError("Enter a valid email address")
    return email


def validate_password(password: str) -> None:
    if len(password) < PASSWORD_MIN_LENGTH:
        raise ValueError(
            f"Password must contain at least {PASSWORD_MIN_LENGTH} characters"
        )
    if len(password) > PASSWORD_MAX_LENGTH:
        raise ValueError("Password is too long")


def password_key(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=32,
        maxmem=64 * 1024 * 1024,
    )


@dataclass(frozen=True)
class UserIdentity:
    user_id: int
    email: str


@dataclass(frozen=True)
class UserProfile:
    settings: dict[str, Any]
    api_keys: dict[str, str] = field(repr=False)


@dataclass(frozen=True)
class UserSession:
    token: str = field(repr=False)
    user_id: int
    email: str
    csrf_token: str = field(repr=False)
    data_key: bytes = field(repr=False)
    expires_at: float


class AccountStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        existed = path.exists()
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    password_salt BLOB NOT NULL,
                    password_hash BLOB NOT NULL,
                    wrap_salt BLOB NOT NULL,
                    wrapped_data_key BLOB NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS profiles (
                    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                    settings_json TEXT NOT NULL,
                    encrypted_api_keys BLOB NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
        if not existed or path.stat().st_mode & 0o777 != 0o600:
            os.chmod(path, 0o600)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    @staticmethod
    def _wrap_data_key(email: str, password: str, salt: bytes, data_key: bytes) -> bytes:
        wrapping_key = password_key(password, salt)
        nonce = os.urandom(12)
        encrypted = AESGCM(wrapping_key).encrypt(
            nonce,
            data_key,
            b"paper-review-user:" + email.encode("utf-8"),
        )
        return nonce + encrypted

    @staticmethod
    def _unwrap_data_key(email: str, password: str, salt: bytes, wrapped: bytes) -> bytes:
        if len(wrapped) < 29:
            raise InvalidTag
        wrapping_key = password_key(password, salt)
        return AESGCM(wrapping_key).decrypt(
            wrapped[:12],
            wrapped[12:],
            b"paper-review-user:" + email.encode("utf-8"),
        )

    @staticmethod
    def _encrypt_api_keys(user_id: int, data_key: bytes, keys: dict[str, str]) -> bytes:
        nonce = os.urandom(12)
        plaintext = json.dumps(
            keys,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        encrypted = AESGCM(data_key).encrypt(
            nonce,
            plaintext,
            f"paper-review-profile:{user_id}".encode("ascii"),
        )
        return nonce + encrypted

    @staticmethod
    def _decrypt_api_keys(user_id: int, data_key: bytes, encrypted: bytes) -> dict[str, str]:
        if len(encrypted) < 29:
            raise RuntimeError("Saved API keys are corrupted")
        try:
            plaintext = AESGCM(data_key).decrypt(
                encrypted[:12],
                encrypted[12:],
                f"paper-review-profile:{user_id}".encode("ascii"),
            )
        except InvalidTag as exc:
            raise RuntimeError("Saved API keys could not be decrypted") from exc
        try:
            raw = json.loads(plaintext)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Saved API keys are corrupted") from exc
        if not isinstance(raw, dict):
            raise RuntimeError("Saved API keys are corrupted")
        return {
            api_key_id: value
            for api_key_id, value in raw.items()
            if api_key_id in SAVED_API_KEY_IDS and isinstance(value, str)
        }

    @staticmethod
    def _normalized_settings(raw: Any) -> dict[str, Any]:
        settings = default_profile_settings()
        if not isinstance(raw, dict):
            return settings
        if isinstance(raw.get("metaReviewerEnabled"), bool):
            settings["metaReviewerEnabled"] = raw["metaReviewerEnabled"]
        global_concurrency = raw.get("globalConcurrency")
        if (
            isinstance(global_concurrency, int)
            and 1 <= global_concurrency <= MAX_GLOBAL_CONCURRENCY
        ):
            settings["globalConcurrency"] = global_concurrency
        raw_providers = raw.get("providers")
        if not isinstance(raw_providers, dict):
            return settings
        for provider_id, defaults in settings["providers"].items():
            saved = raw_providers.get(provider_id)
            if not isinstance(saved, dict):
                continue
            if isinstance(saved.get("enabled"), bool):
                defaults["enabled"] = saved["enabled"]
            if (
                provider_id in POIXE_PROVIDER_SETTINGS
                and isinstance(saved.get("usePoixe"), bool)
            ):
                defaults["usePoixe"] = saved["usePoixe"]
            for name in ("apiUrl", "model"):
                value = saved.get(name)
                if isinstance(value, str) and value.strip() and len(value) <= 500:
                    defaults[name] = value.strip()
            replicates = saved.get("replicates")
            if isinstance(replicates, int) and 1 <= replicates <= MAX_REPLICATES:
                defaults["replicates"] = replicates
            concurrency = saved.get("concurrency")
            if (
                isinstance(concurrency, int)
                and 1 <= concurrency <= MAX_PROVIDER_CONCURRENCY
            ):
                defaults["concurrency"] = concurrency
        return settings

    def register(self, email: str, password: str) -> tuple[UserIdentity, bytes]:
        email = normalized_email(email)
        validate_password(password)
        password_salt = os.urandom(16)
        verifier = password_key(password, password_salt)
        wrap_salt = os.urandom(16)
        data_key = AESGCM.generate_key(bit_length=256)
        wrapped_data_key = self._wrap_data_key(
            email,
            password,
            wrap_salt,
            data_key,
        )
        now = utc_now()
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO users (
                        email, password_salt, password_hash, wrap_salt,
                        wrapped_data_key, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        email,
                        password_salt,
                        verifier,
                        wrap_salt,
                        wrapped_data_key,
                        now,
                        now,
                    ),
                )
                user_id = int(cursor.lastrowid)
                connection.execute(
                    """
                    INSERT INTO profiles (
                        user_id, settings_json, encrypted_api_keys, updated_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        user_id,
                        json.dumps(default_profile_settings(), separators=(",", ":")),
                        self._encrypt_api_keys(user_id, data_key, {}),
                        now,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise ValueError("An account with this email already exists") from exc
        return UserIdentity(user_id=user_id, email=email), data_key

    def authenticate(self, email: str, password: str) -> tuple[UserIdentity, bytes] | None:
        if not 0 < len(password) <= PASSWORD_MAX_LENGTH:
            return None
        try:
            email = normalized_email(email)
        except ValueError:
            return None
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT id, password_salt, password_hash, wrap_salt, wrapped_data_key
                FROM users WHERE email = ?
                """,
                (email,),
            ).fetchone()
        if row is None:
            password_key(password, b"paper-review-dummy-salt")
            return None
        user_id, password_salt, verifier, wrap_salt, wrapped_data_key = row
        candidate = password_key(password, password_salt)
        if not hmac.compare_digest(candidate, verifier):
            return None
        try:
            data_key = self._unwrap_data_key(
                email,
                password,
                wrap_salt,
                wrapped_data_key,
            )
        except InvalidTag:
            return None
        return UserIdentity(user_id=int(user_id), email=email), data_key

    def load_profile(self, user_id: int, data_key: bytes) -> UserProfile:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT settings_json, encrypted_api_keys
                FROM profiles WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
        if row is None:
            raise RuntimeError("User profile does not exist")
        try:
            raw_settings = json.loads(row[0])
        except (TypeError, json.JSONDecodeError):
            raw_settings = {}
        return UserProfile(
            settings=self._normalized_settings(raw_settings),
            api_keys=self._decrypt_api_keys(user_id, data_key, row[1]),
        )

    def save_job_defaults(
        self,
        *,
        user_id: int,
        data_key: bytes,
        options: JobOptions,
        fields: dict[str, str],
    ) -> None:
        with self._lock:
            self._save_job_defaults(
                user_id=user_id,
                data_key=data_key,
                options=options,
                fields=fields,
            )

    def _save_job_defaults(
        self,
        *,
        user_id: int,
        data_key: bytes,
        options: JobOptions,
        fields: dict[str, str],
    ) -> None:
        profile = self.load_profile(user_id, data_key)
        api_keys = dict(profile.api_keys)
        for provider_id in PROVIDER_DEFAULTS:
            submitted_key = fields.get(f"{provider_id}_api_key", "").strip()
            if submitted_key:
                api_keys[provider_id] = submitted_key
            poixe_settings = POIXE_PROVIDER_SETTINGS.get(provider_id)
            if poixe_settings is not None:
                submitted_poixe_key = fields.get(
                    f"{provider_id}_poixe_api_key",
                    "",
                ).strip()
                if submitted_poixe_key:
                    api_keys[poixe_settings["api_key_id"]] = submitted_poixe_key
        settings = {
            "providers": {
                provider.provider_id: {
                    "enabled": provider.enabled,
                    "apiUrl": provider.api_url,
                    "usePoixe": provider.use_poixe,
                    "model": provider.model,
                    "replicates": provider.replicates,
                    "concurrency": provider.concurrency,
                }
                for provider in options.providers
            },
            "globalConcurrency": options.global_concurrency,
            "metaReviewerEnabled": options.meta_reviewer_enabled,
        }
        now = utc_now()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE profiles
                SET settings_json = ?, encrypted_api_keys = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (
                    json.dumps(settings, separators=(",", ":"), sort_keys=True),
                    self._encrypt_api_keys(user_id, data_key, api_keys),
                    now,
                    user_id,
                ),
            )


class SessionStore:
    def __init__(self) -> None:
        self._sessions: dict[str, UserSession] = {}
        self._lock = threading.RLock()

    def create(self, user: UserIdentity, data_key: bytes) -> UserSession:
        session = UserSession(
            token=secrets.token_urlsafe(32),
            user_id=user.user_id,
            email=user.email,
            csrf_token=secrets.token_urlsafe(24),
            data_key=data_key,
            expires_at=time.time() + SESSION_LIFETIME_SECONDS,
        )
        with self._lock:
            self._sessions[session.token] = session
        return session

    def get(self, token: str) -> UserSession | None:
        with self._lock:
            session = self._sessions.get(token)
            if session is not None and session.expires_at <= time.time():
                self._sessions.pop(token, None)
                return None
            return session

    def delete(self, token: str) -> None:
        with self._lock:
            self._sessions.pop(token, None)


class ReviewWebApp:
    def __init__(
        self,
        *,
        data_dir: Path,
        max_upload_bytes: int,
        pdftotext: Path | None = None,
        pdfinfo: Path | None = None,
    ) -> None:
        self.runner_module = load_runner_module()
        self.pdftotext = find_executable("pdftotext", pdftotext)
        self.pdfinfo = find_executable("pdfinfo", pdfinfo)
        self.data_dir = data_dir.expanduser().resolve()
        self.jobs_dir = self.data_dir / "jobs"
        data_dir_existed = self.data_dir.exists()
        jobs_dir_existed = self.jobs_dir.exists()
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        if not data_dir_existed or self.data_dir.stat().st_mode & 0o777 != 0o700:
            os.chmod(self.data_dir, 0o700)
        if not jobs_dir_existed or self.jobs_dir.stat().st_mode & 0o777 != 0o700:
            os.chmod(self.jobs_dir, 0o700)
        self.max_upload_bytes = max_upload_bytes
        self.accounts = AccountStore(self.data_dir / "accounts.sqlite3")
        self.sessions = SessionStore()
        self.jobs = JobStore()
        # Serializing batches keeps aggregate provider concurrency bounded
        # while the web service continues accepting and queueing new jobs.
        self._job_slot = threading.BoundedSemaphore(1)

    def config_payload(self, session: UserSession) -> dict[str, Any]:
        profile = self.accounts.load_profile(session.user_id, session.data_key)
        providers: dict[str, dict[str, Any]] = {}
        for provider_id in PROVIDER_DEFAULTS:
            settings = profile.settings["providers"][provider_id]
            poixe_settings = POIXE_PROVIDER_SETTINGS.get(provider_id)
            providers[provider_id] = {
                **settings,
                "hasApiKey": bool(profile.api_keys.get(provider_id)),
                "hasPoixeApiKey": bool(
                    poixe_settings
                    and profile.api_keys.get(poixe_settings["api_key_id"])
                ),
                "poixeApiUrl": poixe_api_url(provider_id, settings["model"]),
            }
        return {
            "service": "ready",
            "providers": providers,
            "globalConcurrency": profile.settings["globalConcurrency"],
            "metaReviewerEnabled": profile.settings["metaReviewerEnabled"],
            "maxUploadBytes": self.max_upload_bytes,
            "limits": {
                "replicates": MAX_REPLICATES,
                "providerConcurrency": MAX_PROVIDER_CONCURRENCY,
                "globalConcurrency": MAX_GLOBAL_CONCURRENCY,
            },
        }

    def save_profile_payload(
        self,
        session: UserSession,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        raw_providers = payload.get("providers")
        if not isinstance(raw_providers, dict):
            raise ValueError("Provider settings are required")
        fields: dict[str, str] = {
            "global_concurrency": str(payload.get("globalConcurrency", "")),
            "meta_reviewer_enabled": str(payload.get("metaReviewerEnabled", False)).lower(),
            "acknowledge_upload": "false",
        }
        if not isinstance(payload.get("metaReviewerEnabled", False), bool):
            raise ValueError("Meta reviewer setting is invalid")
        for provider_id in PROVIDER_DEFAULTS:
            raw = raw_providers.get(provider_id)
            if not isinstance(raw, dict):
                raise ValueError(f"Settings for {provider_id} are required")
            enabled = raw.get("enabled")
            if not isinstance(enabled, bool):
                raise ValueError(f"Enabled state for {provider_id} is invalid")
            fields[f"{provider_id}_enabled"] = str(enabled).lower()
            use_poixe = raw.get("usePoixe", False)
            if not isinstance(use_poixe, bool):
                raise ValueError(f"Poixe setting for {provider_id} is invalid")
            if use_poixe and provider_id not in POIXE_PROVIDER_SETTINGS:
                raise ValueError(f"Poixe is not available for {provider_id}")
            fields[f"{provider_id}_use_poixe"] = str(use_poixe).lower()
            for json_name, field_name in (
                ("apiUrl", "api_url"),
                ("model", "model"),
                ("apiKey", "api_key"),
                ("poixeApiKey", "poixe_api_key"),
                ("replicates", "replicates"),
                ("concurrency", "concurrency"),
            ):
                value = raw.get(json_name, "")
                if not isinstance(value, (str, int)) or isinstance(value, bool):
                    raise ValueError(f"{json_name} for {provider_id} is invalid")
                fields[f"{provider_id}_{field_name}"] = str(value)

        profile = self.accounts.load_profile(session.user_id, session.data_key)
        options = self.parse_job_options(
            fields,
            saved_api_keys=profile.api_keys,
            enforce_acknowledgement=False,
            require_enabled_provider=False,
        )
        self.accounts.save_job_defaults(
            user_id=session.user_id,
            data_key=session.data_key,
            options=options,
            fields=fields,
        )
        return self.config_payload(session)

    def parse_job_options(
        self,
        fields: dict[str, str],
        *,
        saved_api_keys: dict[str, str] | None = None,
        enforce_acknowledgement: bool = True,
        require_enabled_provider: bool = True,
    ) -> JobOptions:
        saved_api_keys = saved_api_keys or {}
        providers: list[ProviderOptions] = []
        for provider_id, defaults in PROVIDER_DEFAULTS.items():
            label = str(defaults["label"])
            poixe_settings = POIXE_PROVIDER_SETTINGS.get(provider_id)
            enabled = checked(
                fields,
                f"{provider_id}_enabled",
                default=bool(defaults["enabled"]),
            )
            use_poixe = checked(fields, f"{provider_id}_use_poixe")
            if use_poixe and poixe_settings is None:
                raise ValueError(f"Poixe is not available for {provider_id}")
            submitted_api_key = fields.get(f"{provider_id}_api_key", "").strip()
            if len(submitted_api_key) > 8192:
                raise ValueError(f"{label} API key is too long")
            direct_api_key = submitted_api_key or saved_api_keys.get(provider_id, "")
            submitted_poixe_key = fields.get(
                f"{provider_id}_poixe_api_key",
                "",
            ).strip()
            if len(submitted_poixe_key) > 8192:
                raise ValueError(f"Poixe API key for {label} is too long")
            poixe_api_key = (
                submitted_poixe_key
                or (
                    saved_api_keys.get(poixe_settings["api_key_id"], "")
                    if poixe_settings is not None
                    else ""
                )
            )
            api_url = required_text(
                fields,
                f"{provider_id}_api_url",
                f"{label} API endpoint",
                default=str(defaults["api_url"]),
            )
            model = required_text(
                fields,
                f"{provider_id}_model",
                f"{label} model",
                default=str(defaults["model"]),
                max_length=200,
            )
            replicates = integer_field(
                fields,
                f"{provider_id}_replicates",
                f"{label} review count",
                default=int(defaults["replicates"]),
                minimum=1,
                maximum=MAX_REPLICATES,
            )
            concurrency = integer_field(
                fields,
                f"{provider_id}_concurrency",
                f"{label} concurrency",
                default=int(defaults["concurrency"]),
                minimum=1,
                maximum=MAX_PROVIDER_CONCURRENCY,
            )
            request_api_url = api_url
            adapter = str(defaults["adapter"])
            api_key = direct_api_key
            if use_poixe:
                request_api_url = poixe_api_url(provider_id, model) or ""
                adapter = str(poixe_settings["adapter"])
                api_key = poixe_api_key
            if enabled and not api_key:
                if use_poixe:
                    raise ValueError(f"Enter a Poixe API key for {label}")
                raise ValueError(f"Enter a {label} API key")
            try:
                api_url = self.runner_module.validate_endpoint(
                    api_url,
                    f"providers.{provider_id}.api_url",
                )
                request_api_url = self.runner_module.validate_endpoint(
                    request_api_url,
                    f"providers.{provider_id}.request_api_url",
                )
            except ValueError as exc:
                raise ValueError(f"Invalid {label} API endpoint: {exc}") from exc
            providers.append(
                ProviderOptions(
                    provider_id=provider_id,
                    enabled=enabled,
                    api_url=api_url,
                    request_api_url=request_api_url,
                    adapter=adapter,
                    use_poixe=use_poixe,
                    model=model,
                    api_key=api_key,
                    replicates=replicates,
                    concurrency=concurrency,
                )
            )
        if require_enabled_provider and not any(provider.enabled for provider in providers):
            raise ValueError("Enable at least one review provider")

        meta_reviewer_enabled = checked(fields, "meta_reviewer_enabled")
        deepseek = next(
            provider for provider in providers if provider.provider_id == "deepseek"
        )
        if meta_reviewer_enabled and not deepseek.api_key:
            raise ValueError("Enter a DeepSeek API key for the Meta reviewer")

        global_concurrency = integer_field(
            fields,
            "global_concurrency",
            "Global concurrency",
            default=2,
            minimum=1,
            maximum=MAX_GLOBAL_CONCURRENCY,
        )
        requires_acknowledgement = any(
            provider.enabled
            and not self.runner_module.endpoint_is_localhost(provider.request_api_url)
            for provider in providers
        )
        requires_acknowledgement = requires_acknowledgement or (
            meta_reviewer_enabled
            and not self.runner_module.endpoint_is_localhost(deepseek.api_url)
        )
        acknowledged = checked(fields, "acknowledge_upload")
        if enforce_acknowledgement and requires_acknowledgement and not acknowledged:
            raise ValueError(
                "Confirm that you may send the paper to the selected third-party providers"
            )
        return JobOptions(
            providers=tuple(providers),
            global_concurrency=global_concurrency,
            meta_reviewer_enabled=meta_reviewer_enabled,
            acknowledged=acknowledged,
            requires_acknowledgement=requires_acknowledgement,
        )

    def create_job(
        self,
        *,
        user_id: int,
        data_key: bytes,
        filename: str,
        content: bytes,
        fields: dict[str, str],
    ) -> Job:
        safe_name = Path(filename.replace("\\", "/")).name
        if not safe_name or Path(safe_name).suffix.lower() != ".pdf":
            raise ValueError("Choose a file with a .pdf extension")
        if not content:
            raise ValueError("The PDF file is empty")
        if len(content) > self.max_upload_bytes:
            raise ValueError(
                f"The PDF exceeds the {self.max_upload_bytes // (1024 * 1024)} MB limit"
            )
        if b"%PDF-" not in content[:1024]:
            raise ValueError("The file does not contain a valid PDF signature")
        profile = self.accounts.load_profile(user_id, data_key)
        options = self.parse_job_options(fields, saved_api_keys=profile.api_keys)
        if checked(fields, "save_defaults", default=True):
            self.accounts.save_job_defaults(
                user_id=user_id,
                data_key=data_key,
                options=options,
                fields=fields,
            )

        job_id = uuid.uuid4().hex
        user_jobs_dir = self.jobs_dir / str(user_id)
        user_jobs_dir.mkdir(mode=0o700, exist_ok=True)
        job_dir = user_jobs_dir / job_id
        job_dir.mkdir(mode=0o700)
        pdf_path = job_dir / "paper.pdf"
        pdf_path.write_bytes(content)
        os.chmod(pdf_path, 0o600)
        output_root = job_dir / "output"
        key_paths = {
            provider_id: job_dir / f".{provider_id}.key"
            for provider_id in PROVIDER_DEFAULTS
        }
        for provider in options.providers:
            needed_for_meta = (
                options.meta_reviewer_enabled and provider.provider_id == "deepseek"
            )
            if not provider.enabled and not needed_for_meta:
                continue
            key_paths[provider.provider_id].write_text(
                provider.api_key + "\n",
                encoding="utf-8",
            )
            os.chmod(key_paths[provider.provider_id], 0o600)

        config_path = job_dir / "job.toml"
        config_path.write_text(
            render_job_config(
                job_id=job_id,
                pdf=pdf_path,
                output_root=output_root,
                pdftotext=self.pdftotext,
                pdfinfo=self.pdfinfo,
                options=options,
                key_paths=key_paths,
            ),
            encoding="utf-8",
        )
        os.chmod(config_path, 0o600)

        plan = tuple(
            {
                "id": provider.provider_id,
                "model": provider.model,
                "replicates": provider.replicates,
                "viaPoixe": provider.use_poixe,
            }
            for provider in options.providers
            if provider.enabled
        )
        deepseek = next(
            provider for provider in options.providers if provider.provider_id == "deepseek"
        )
        secret_paths = tuple(path for path in key_paths.values() if path.is_file())
        job = Job(
            job_id=job_id,
            owner_id=user_id,
            filename=safe_name,
            job_dir=job_dir,
            output_root=output_root,
            acknowledged=options.acknowledged,
            providers=plan,
            secret_paths=secret_paths,
            meta_reviewer_enabled=options.meta_reviewer_enabled,
            meta_reviewer={
                "provider": "deepseek",
                "model": deepseek.model,
                "apiUrl": deepseek.api_url,
            },
            meta_api_key_path=(
                key_paths["deepseek"] if options.meta_reviewer_enabled else None
            ),
            meta_status=("pending" if options.meta_reviewer_enabled else "statistics_only"),
        )
        self.jobs.add(job)
        threading.Thread(target=self._run_job, args=(job,), daemon=True).start()
        return job

    def _run_command(self, job: Job, *arguments: str) -> int:
        stdout_path = job.job_dir / f"{arguments[0]}.stdout.log"
        stderr_path = job.job_dir / f"{arguments[0]}.stderr.log"
        command = [
            sys.executable,
            str(RUNNER_PATH),
            "--config",
            str(job.job_dir / "job.toml"),
            *arguments,
        ]
        with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
            completed = subprocess.run(
                command,
                cwd=REPOSITORY_ROOT,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                check=False,
            )
        return completed.returncode

    def _last_error(self, job: Job, stage: str) -> str:
        path = job.job_dir / f"{stage}.stderr.log"
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return "The job failed and its error log could not be read"
        return text[-4000:] if text else "The job did not complete successfully"

    def _remove_secrets(self, job: Job) -> None:
        for path in job.secret_paths:
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    def _write_score_statistics(
        self,
        job: Job,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        statistics, reviews = collect_review_scores(job.output_root)
        meta_dir = job.output_root / "meta-review"
        meta_dir.mkdir(parents=True, exist_ok=True)
        (meta_dir / "statistics.json").write_text(
            json.dumps(statistics, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return statistics, reviews

    def _request_meta_review(
        self,
        job: Job,
        statistics: dict[str, Any],
        reviews: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if not job.meta_reviewer or not job.meta_api_key_path:
            raise RuntimeError("DeepSeek Meta reviewer configuration is unavailable")
        api_key = job.meta_api_key_path.read_text(encoding="utf-8").strip()
        if not api_key:
            raise RuntimeError("DeepSeek Meta reviewer API key is unavailable")
        system_prompt = (
            "You are a senior program-committee Meta reviewer. Synthesize the supplied "
            "independent reviews without inventing evidence. Explicitly identify consensus "
            "and material disagreements, use the supplied score statistics, and produce a "
            "balanced recommendation. Return only one JSON object with keys summary "
            "(string), consensus (array of strings), disagreements (array of strings), "
            "recommendation (string), and confidence (string)."
        )
        user_prompt = json.dumps(
            {
                "score_statistics": statistics,
                "reviews": reviews,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        request_body = {
            "model": job.meta_reviewer["model"],
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "stream": False,
            "max_tokens": PROVIDER_DEFAULTS["deepseek"]["max_output_tokens"],
            "response_format": {"type": "json_object"},
            "thinking": {"type": "enabled"},
            "reasoning_effort": "high",
        }
        response = requests.post(
            job.meta_reviewer["apiUrl"],
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=request_body,
            timeout=(30.0, 900.0),
            allow_redirects=False,
        )
        if response.status_code < 200 or response.status_code >= 300:
            raise RuntimeError(f"DeepSeek Meta reviewer returned HTTP {response.status_code}")
        try:
            response_data = response.json()
            choices = response_data["choices"]
            content = choices[0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise RuntimeError("DeepSeek Meta reviewer returned an invalid response") from exc
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("DeepSeek Meta reviewer returned empty content")
        cleaned = content.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r"\s*```$", "", cleaned)
        try:
            meta_review = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise RuntimeError("DeepSeek Meta reviewer did not return valid JSON") from exc
        if not isinstance(meta_review, dict) or not isinstance(meta_review.get("summary"), str):
            raise RuntimeError("DeepSeek Meta reviewer JSON is missing a summary")
        for key in ("consensus", "disagreements"):
            value = meta_review.get(key, [])
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise RuntimeError(f"DeepSeek Meta reviewer JSON field {key} is invalid")
        for key in ("recommendation", "confidence"):
            if not isinstance(meta_review.get(key, ""), str):
                raise RuntimeError(f"DeepSeek Meta reviewer JSON field {key} is invalid")
        return meta_review

    def _generate_meta_artifacts(self, job: Job) -> None:
        statistics, reviews = self._write_score_statistics(job)
        if not reviews:
            self.jobs.update(
                job,
                meta_status="no_reviews",
                meta_error="No schema-valid reviews were available for aggregation",
            )
            return
        if not job.meta_reviewer_enabled:
            self.jobs.update(job, meta_status="statistics_only")
            return
        self.jobs.update(
            job,
            status="meta_review",
            message="DeepSeek is synthesizing the reviewer scores and comments",
            meta_status="running",
        )
        meta_dir = job.output_root / "meta-review"
        try:
            meta_review = self._request_meta_review(job, statistics, reviews)
            (meta_dir / "meta-review.json").write_text(
                json.dumps(meta_review, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            (meta_dir / "meta-review.txt").write_text(
                render_meta_review_text(statistics, meta_review),
                encoding="utf-8",
            )
            self.jobs.update(job, meta_status="complete", meta_error=None)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            if job.meta_api_key_path and job.meta_api_key_path.is_file():
                secret = job.meta_api_key_path.read_text(encoding="utf-8").strip()
                if secret:
                    error = error.replace(secret, "<REDACTED_API_KEY>")
            (meta_dir / "error.txt").write_text(error + "\n", encoding="utf-8")
            self.jobs.update(job, meta_status="failed", meta_error=error)

    def _run_job(self, job: Job) -> None:
        with self._job_slot:
            self._execute_job(job)

    def _execute_job(self, job: Job) -> None:
        try:
            self.jobs.update(
                job,
                status="preflight",
                message="Parsing the PDF locally and recording input hashes",
            )
            preflight_code = self._run_command(job, "preflight")
            if preflight_code != 0:
                self.jobs.update(
                    job,
                    status="failed",
                    message="Local preflight failed",
                    error=self._last_error(job, "preflight"),
                    return_code=preflight_code,
                )
                return

            self.jobs.update(
                job,
                status="running",
                message="The selected models are reviewing the paper",
            )
            run_args = ["run"]
            if job.acknowledged:
                run_args.append("--acknowledge-third-party-upload")
            run_code = self._run_command(job, *run_args)
            if run_code in {0, 1}:
                self._generate_meta_artifacts(job)
            if run_code == 0:
                self.jobs.update(
                    job,
                    status="complete",
                    message=(
                        "Reviews and Meta review complete"
                        if job.meta_status == "complete"
                        else "Reviews and score summary complete"
                    ),
                    return_code=run_code,
                )
            elif run_code == 1:
                self.jobs.update(
                    job,
                    status="complete_with_failures",
                    message="Review finished, but some provider calls failed",
                    error=self._last_error(job, "run"),
                    return_code=run_code,
                )
            else:
                self.jobs.update(
                    job,
                    status="failed",
                    message="The review job failed",
                    error=self._last_error(job, "run"),
                    return_code=run_code,
                )
        except Exception as exc:  # Defensive worker boundary.
            self.jobs.update(
                job,
                status="failed",
                message="The review job stopped unexpectedly",
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            self._remove_secrets(job)

    def job_payload(self, job: Job) -> dict[str, Any]:
        reviews_dir = job.output_root / "reviews-txt"
        reviews = []
        if reviews_dir.is_dir():
            for path in sorted(reviews_dir.glob("*.txt")):
                reviews.append(
                    {
                        "name": path.name,
                        "url": f"/api/jobs/{job.job_id}/reviews/{quote(path.name)}",
                    }
                )

        summary: dict[str, Any] | None = None
        summary_path = job.output_root / "summary.json"
        if summary_path.is_file():
            try:
                raw_summary = json.loads(summary_path.read_text(encoding="utf-8"))
                summary = {
                    key: raw_summary[key]
                    for key in ("planned", "valid", "not_valid")
                    if key in raw_summary
                }
            except (OSError, json.JSONDecodeError, TypeError):
                summary = None

        tasks: list[dict[str, Any]] = []
        manifest_path = job.output_root / "run-manifest.json"
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                for task in manifest.get("tasks", []):
                    tasks.append(
                        {
                            key: task[key]
                            for key in ("provider", "replicate", "status")
                            if key in task
                        }
                    )
            except (OSError, json.JSONDecodeError, TypeError):
                tasks = []

        statistics: dict[str, Any] | None = None
        statistics_path = job.output_root / "meta-review" / "statistics.json"
        if statistics_path.is_file():
            try:
                loaded_statistics = json.loads(statistics_path.read_text(encoding="utf-8"))
                if isinstance(loaded_statistics, dict):
                    statistics = loaded_statistics
            except (OSError, json.JSONDecodeError, TypeError):
                pass
        meta_summary: dict[str, Any] | None = None
        meta_path = job.output_root / "meta-review" / "meta-review.json"
        if meta_path.is_file():
            try:
                loaded_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded_meta, dict):
                    meta_summary = loaded_meta
            except (OSError, json.JSONDecodeError, TypeError):
                pass
        meta_text_path = job.output_root / "meta-review" / "meta-review.txt"

        return {
            "id": job.job_id,
            "filename": job.filename,
            "createdAt": job.created_at,
            "updatedAt": job.updated_at,
            "status": job.status,
            "message": job.message,
            "error": job.error,
            "providers": job.providers,
            "reviews": reviews,
            "reviewsDownloadUrl": (
                f"/api/jobs/{job.job_id}/reviews.zip" if reviews else None
            ),
            "summary": summary,
            "tasks": tasks,
            "metaReview": {
                "enabled": job.meta_reviewer_enabled,
                "status": job.meta_status,
                "model": (
                    job.meta_reviewer.get("model") if job.meta_reviewer else None
                ),
                "error": job.meta_error,
                "statistics": statistics,
                "summary": meta_summary,
                "textUrl": (
                    f"/api/jobs/{job.job_id}/meta-review.txt"
                    if meta_text_path.is_file()
                    else None
                ),
            },
        }

    def review_path(self, job: Job, filename: str) -> Path | None:
        if not filename or Path(filename).name != filename or not filename.endswith(".txt"):
            return None
        candidate = job.output_root / "reviews-txt" / filename
        return candidate if candidate.is_file() else None

    def meta_review_path(self, job: Job) -> Path | None:
        candidate = job.output_root / "meta-review" / "meta-review.txt"
        return candidate if candidate.is_file() else None

    def review_archive(self, job: Job) -> bytes | None:
        reviews_dir = job.output_root / "reviews-txt"
        if not reviews_dir.is_dir():
            return None
        paths = sorted(reviews_dir.glob("*.txt"))
        if not paths:
            return None
        output = io.BytesIO()
        try:
            with zipfile.ZipFile(
                output,
                mode="w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=9,
            ) as archive:
                for path in paths:
                    info = zipfile.ZipInfo(path.name, date_time=(1980, 1, 1, 0, 0, 0))
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = 0o600 << 16
                    archive.writestr(info, path.read_bytes())
        except OSError:
            return None
        return output.getvalue()


class ReviewRequestHandler(BaseHTTPRequestHandler):
    server_version = "AIReviewWeb/3"

    @property
    def app(self) -> ReviewWebApp:
        return self.server.app  # type: ignore[attr-defined,no-any-return]

    def send_bytes(
        self,
        status: int,
        content: bytes,
        content_type: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
        )
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(content)

    def send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        content = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self.send_bytes(
            status,
            content,
            "application/json; charset=utf-8",
            headers=headers,
        )

    def _session_token(self) -> str:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return ""
        cookie = SimpleCookie()
        try:
            cookie.load(raw_cookie)
        except Exception:
            return ""
        morsel = cookie.get(SESSION_COOKIE)
        return morsel.value if morsel is not None else ""

    def _current_session(self) -> UserSession | None:
        token = self._session_token()
        return self.app.sessions.get(token) if token else None

    def _require_session(self) -> UserSession | None:
        session = self._current_session()
        if session is None:
            self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "Sign in is required"})
        return session

    def _require_csrf(self, session: UserSession) -> bool:
        supplied = self.headers.get("X-CSRF-Token", "")
        if not supplied or not hmac.compare_digest(supplied, session.csrf_token):
            self.send_json(
                HTTPStatus.FORBIDDEN,
                {"error": "The request security token is invalid"},
            )
            return False
        return True

    @staticmethod
    def _session_payload(session: UserSession) -> dict[str, Any]:
        return {
            "authenticated": True,
            "email": session.email,
            "csrfToken": session.csrf_token,
        }

    @staticmethod
    def _session_cookie(session: UserSession) -> str:
        return (
            f"{SESSION_COOKIE}={session.token}; Path=/; HttpOnly; "
            f"SameSite=Strict; Max-Age={SESSION_LIFETIME_SECONDS}"
        )

    @staticmethod
    def _expired_session_cookie() -> str:
        return f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"

    def _read_json(self, *, maximum: int = 64 * 1024) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError as exc:
            raise ValueError("Invalid request length") from exc
        if length < 1 or length > maximum:
            raise ValueError("Invalid request length")
        if self.headers.get("Content-Type", "").split(";", 1)[0].lower() != "application/json":
            raise ValueError("Use application/json for this request")
        try:
            payload = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Request body is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("Request body must be a JSON object")
        return payload

    def _handle_register(self) -> None:
        try:
            payload = self._read_json()
            email = payload.get("email")
            password = payload.get("password")
            if not isinstance(email, str) or not isinstance(password, str):
                raise ValueError("Email and password are required")
            user, data_key = self.app.accounts.register(email, password)
        except ValueError as exc:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        session = self.app.sessions.create(user, data_key)
        self.send_json(
            HTTPStatus.CREATED,
            self._session_payload(session),
            headers={"Set-Cookie": self._session_cookie(session)},
        )

    def _handle_login(self) -> None:
        try:
            payload = self._read_json()
            email = payload.get("email")
            password = payload.get("password")
            if not isinstance(email, str) or not isinstance(password, str):
                raise ValueError("Email and password are required")
        except ValueError as exc:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        authenticated = self.app.accounts.authenticate(email, password)
        if authenticated is None:
            self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid email or password"})
            return
        user, data_key = authenticated
        session = self.app.sessions.create(user, data_key)
        self.send_json(
            HTTPStatus.OK,
            self._session_payload(session),
            headers={"Set-Cookie": self._session_cookie(session)},
        )

    def _handle_logout(self) -> None:
        session = self._require_session()
        if session is None or not self._require_csrf(session):
            return
        self.app.sessions.delete(session.token)
        self.send_json(
            HTTPStatus.OK,
            {"authenticated": False},
            headers={"Set-Cookie": self._expired_session_cookie()},
        )

    def _handle_save_profile(self) -> None:
        session = self._require_session()
        if session is None or not self._require_csrf(session):
            return
        try:
            payload = self._read_json(maximum=128 * 1024)
            saved = self.app.save_profile_payload(session, payload)
        except (RuntimeError, ValueError) as exc:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        self.send_json(HTTPStatus.OK, saved)

    def _handle_create_job(self) -> None:
        session = self._require_session()
        if session is None or not self._require_csrf(session):
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        overhead_allowance = 1024 * 1024
        if length < 1:
            self.send_json(HTTPStatus.LENGTH_REQUIRED, {"error": "Request length is required"})
            return
        if length > self.app.max_upload_bytes + overhead_allowance:
            self.send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Upload is too large"})
            return
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("multipart/form-data;"):
            self.send_json(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                {"error": "Use multipart/form-data for PDF uploads"},
            )
            return

        raw = self.rfile.read(length)
        message = BytesParser(policy=email_policy).parsebytes(
            b"Content-Type: "
            + content_type.encode("latin-1", errors="replace")
            + b"\r\nMIME-Version: 1.0\r\n\r\n"
            + raw
        )
        pdf_part = None
        fields: dict[str, str] = {}
        if message.is_multipart():
            for part in message.iter_parts():
                name = part.get_param("name", header="content-disposition")
                if not isinstance(name, str):
                    continue
                if name == "pdf" and part.get_filename():
                    pdf_part = part
                    continue
                if part.get_filename() is None:
                    fields[name] = (part.get_payload(decode=True) or b"").decode(
                        "utf-8",
                        errors="replace",
                    )
        if pdf_part is None:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "The request has no PDF file"})
            return
        content = pdf_part.get_payload(decode=True) or b""
        filename = pdf_part.get_filename() or "paper.pdf"
        try:
            job = self.app.create_job(
                user_id=session.user_id,
                data_key=session.data_key,
                filename=filename,
                content=content,
                fields=fields,
            )
        except (RuntimeError, ValueError) as exc:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        self.send_json(
            HTTPStatus.ACCEPTED,
            {
                "id": job.job_id,
                "status": job.status,
                "url": f"/api/jobs/{job.job_id}",
            },
        )

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = urlsplit(self.path).path
        if path in STATIC_FILES:
            filename, content_type = STATIC_FILES[path]
            try:
                content = (WEB_ROOT / filename).read_bytes()
            except OSError:
                self.send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": "Frontend resource is unavailable"},
                )
                return
            self.send_bytes(HTTPStatus.OK, content, content_type)
            return
        if path == "/api/session":
            session = self._current_session()
            self.send_json(
                HTTPStatus.OK,
                self._session_payload(session)
                if session is not None
                else {"authenticated": False},
            )
            return

        session = self._require_session()
        if session is None:
            return
        if path == "/api/config":
            try:
                payload = self.app.config_payload(session)
            except RuntimeError as exc:
                self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return
            self.send_json(HTTPStatus.OK, payload)
            return

        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[:2] == ["api", "jobs"] and JOB_ID_RE.fullmatch(parts[2]):
            job = self.app.jobs.get(parts[2])
            if job is None or job.owner_id != session.user_id:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Review job not found"})
                return
            self.send_json(HTTPStatus.OK, self.app.job_payload(job))
            return
        if (
            len(parts) == 4
            and parts[:2] == ["api", "jobs"]
            and parts[3] == "reviews.zip"
            and JOB_ID_RE.fullmatch(parts[2])
        ):
            job = self.app.jobs.get(parts[2])
            if job is None or job.owner_id != session.user_id:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Review archive not found"})
                return
            archive = self.app.review_archive(job)
            if archive is None:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Review archive not found"})
                return
            self.send_bytes(
                HTTPStatus.OK,
                archive,
                "application/zip",
                headers={
                    "Content-Disposition": (
                        f'attachment; filename="paper-review-{job.job_id[:12]}.zip"'
                    )
                },
            )
            return
        if (
            len(parts) == 4
            and parts[:2] == ["api", "jobs"]
            and parts[3] == "meta-review.txt"
            and JOB_ID_RE.fullmatch(parts[2])
        ):
            job = self.app.jobs.get(parts[2])
            if job is None or job.owner_id != session.user_id:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Meta review not found"})
                return
            meta_path = self.app.meta_review_path(job)
            if meta_path is None:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Meta review not found"})
                return
            try:
                content = meta_path.read_bytes()
            except OSError:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Meta review not found"})
                return
            self.send_bytes(
                HTTPStatus.OK,
                content,
                "text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": (
                        f'attachment; filename="meta-review-{job.job_id[:12]}.txt"'
                    )
                },
            )
            return
        if (
            len(parts) == 5
            and parts[:2] == ["api", "jobs"]
            and parts[3] == "reviews"
            and JOB_ID_RE.fullmatch(parts[2])
        ):
            job = self.app.jobs.get(parts[2])
            if job is None or job.owner_id != session.user_id:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Review text not found"})
                return
            review_path = self.app.review_path(job, unquote(parts[4]))
            if review_path is None:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Review text not found"})
                return
            try:
                content = review_path.read_bytes()
            except OSError:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Review text not found"})
                return
            self.send_bytes(HTTPStatus.OK, content, "text/plain; charset=utf-8")
            return
        self.send_json(HTTPStatus.NOT_FOUND, {"error": "Page not found"})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = urlsplit(self.path).path
        if path == "/api/auth/register":
            self._handle_register()
            return
        if path == "/api/auth/login":
            self._handle_login()
            return
        if path == "/api/auth/logout":
            self._handle_logout()
            return
        if path == "/api/profile":
            self._handle_save_profile()
            return
        if path == "/api/jobs":
            self._handle_create_job()
            return
        self.send_json(HTTPStatus.NOT_FOUND, {"error": "API endpoint not found"})

    def log_message(self, format: str, *args: object) -> None:
        sys.stderr.write(
            "%s - - [%s] %s\n"
            % (self.address_string(), self.log_date_time_string(), format % args)
        )


class ReviewHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], app: ReviewWebApp) -> None:
        super().__init__(address, ReviewRequestHandler)
        self.app = app


def port_number(value: str) -> int:
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def positive_megabytes(value: str) -> int:
    result = int(value)
    if result < 1:
        raise argparse.ArgumentTypeError("max upload size must be positive")
    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Serve the continuous drag-and-drop UI for the AI review runner."
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="listen address (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=port_number,
        default=8000,
        help="listen port (default: 8000)",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=REPOSITORY_ROOT / ".web",
        help="private upload and job directory (default: .web)",
    )
    parser.add_argument(
        "--max-upload-mb",
        type=positive_megabytes,
        default=50,
        help="maximum PDF upload size in MiB (default: 50)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        app = ReviewWebApp(
            data_dir=args.data_dir,
            max_upload_bytes=args.max_upload_mb * 1024 * 1024,
        )
        server = ReviewHTTPServer((args.host, args.port), app)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"review web error: {exc}", file=sys.stderr)
        return 2
    print(f"AI review web UI: http://{args.host}:{server.server_port}", flush=True)
    print("Job settings are collected in the web form; no review.toml is loaded.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping web UI.", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
