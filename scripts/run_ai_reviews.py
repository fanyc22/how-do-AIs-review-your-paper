#!/usr/bin/env python3
"""Configuration-driven, PDF-only multi-provider review batch runner.

The runner freezes one extracted manuscript input, schedules independent
provider calls, validates structured outputs, and records reproducible
provenance without persisting API credentials.
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import importlib.metadata
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

import jsonschema
import requests


os.umask(0o077)

SCHEMA_VERSION = 1
VALID_ADAPTERS = {
    "deepseek": ("deepseek_chat_completions",),
    "gemini": ("gemini_interactions", "poixe_gemini_content"),
    "openai": ("openai_responses", "poixe_openai_responses"),
    "claude": ("claude_messages", "poixe_claude_messages"),
    "glm": ("glm_chat_completions",),
}
OPENAI_RESPONSE_ADAPTERS = frozenset({"openai_responses", "poixe_openai_responses"})
CLAUDE_MESSAGE_ADAPTERS = frozenset({"claude_messages", "poixe_claude_messages"})
GEMINI_SCHEMA_ADAPTERS = frozenset({"gemini_interactions", "poixe_gemini_content"})
POIXE_ADAPTERS = frozenset(
    {"poixe_gemini_content", "poixe_openai_responses", "poixe_claude_messages"}
)
SENSITIVE_RESPONSE_KEYS = {
    "thought",
    "thoughts",
    "thought_summary",
    "thought_summaries",
    "thought_signature",
    "reasoning",
    "reasoning_content",
    "signature",
}
SCORE_FIELDS = (
    "readability",
    "novelty",
    "evaluation_methodology",
    "overall_merit",
    "reviewer_confidence",
)
SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
TEXT_REVIEWS_DIRNAME = "reviews-txt"
REVIEW_TEMPLATE_SECTIONS = (
    ("Is the paper violating the submission format?", "submission_format", "choice"),
    ("Have You Previously Reviewed This Paper?", "previously_reviewed", "choice"),
    ("Reviewer expertise", "reviewer_expertise", "choice"),
    ("Reviewer Confidence", "reviewer_confidence", "choice"),
    ("Paper summary", "paper_summary", "text"),
    ("Strengths", "strengths", "text"),
    ("Weaknesses", "weaknesses", "text"),
    ("How easy is the paper easy to read and understand?", "readability", "choice"),
    ("Novelty of Work", "novelty", "choice"),
    ("Evaluation methodology", "evaluation_methodology", "choice"),
    ("Pre-Rebuttal Overall merit", "overall_merit", "choice"),
    ("Comments for authors", "comments_for_authors", "text"),
    (
        "Questions/Issues for the authors to address in the rebuttal/revision",
        "questions_for_authors",
        "text",
    ),
    ("Suggest expert(s) to review this paper", "suggested_experts", "text"),
    ("LLM Usage Attestation", "llm_usage_attestation", "attestation"),
    ("Comments for PC", "comments_for_pc", "text"),
)


class ConfigError(ValueError):
    """Raised when a configuration violates the versioned contract."""


class DuplicateKeyError(ValueError):
    """Raised for duplicate keys in a model's JSON response."""


@dataclass(frozen=True)
class ProviderConfig:
    provider_id: str
    enabled: bool
    adapter: str
    api_url: str
    model: str
    api_key_file: Path
    replicates: int
    concurrency: int
    output_subdir: str
    max_output_tokens: int
    request: dict[str, Any]


@dataclass(frozen=True)
class ReviewConfig:
    config_path: Path
    config_bytes: bytes
    project_root: Path
    experiment_id: str
    variant_id: str
    pdf: Path
    expected_pdf_sha256: str | None
    pdftotext: Path
    pdftotext_args: tuple[str, ...]
    pdfinfo: Path
    expected_text_sha256: str | None
    system_prompt: Path
    user_template: Path
    manuscript_placeholder: str
    review_template: Path
    local_schema: Path
    gemini_provider_schema: Path
    output_root: Path
    existing_policy: str
    global_concurrency: int
    fail_fast: bool
    require_upload_acknowledgement: bool
    generation_attempts: int
    transport_attempts: int
    retriable_http_statuses: tuple[int, ...]
    initial_backoff_seconds: float
    max_backoff_seconds: float
    connect_timeout_seconds: float
    read_timeout_seconds: float
    providers: tuple[ProviderConfig, ...]


@dataclass(frozen=True)
class FrozenInputs:
    manuscript: Path
    system_prompt: Path
    user_template: Path
    review_template: Path
    local_schema: Path
    gemini_provider_schema: Path


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    temporary.write_bytes(data)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def atomic_write_text(path: Path, value: str) -> None:
    atomic_write_bytes(path, value.encode("utf-8"))


def atomic_replace_config(path: Path, original: bytes, replacement: bytes) -> None:
    try:
        current = path.read_bytes()
        mode = path.stat().st_mode & 0o7777
    except OSError as exc:
        raise ConfigError(f"cannot reread configuration before updating hashes: {exc}") from exc
    if current != original:
        raise ConfigError(
            "configuration changed during preflight; refusing to overwrite concurrent edits"
        )
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    try:
        temporary.write_bytes(replacement)
        os.chmod(temporary, mode)
        if path.read_bytes() != original:
            raise ConfigError(
                "configuration changed during preflight; refusing to overwrite concurrent edits"
            )
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def write_json(path: Path, value: Any) -> None:
    atomic_write_text(
        path,
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
    )


def review_template_sections(template: str) -> list[tuple[re.Match[str], int]]:
    matches = list(re.finditer(r"(?m)^==\*== (?P<title>[^\r\n]+)\r?$", template))
    expected = {title: kind for title, _field, kind in REVIEW_TEMPLATE_SECTIONS}
    counts: dict[str, int] = {}
    for match in matches:
        title = match.group("title")
        counts[title] = counts.get(title, 0) + 1

    missing = [title for title in expected if counts.get(title, 0) == 0]
    duplicated = [title for title in expected if counts.get(title, 0) > 1]
    if missing:
        raise ConfigError(
            "prompt.review_template is missing reviewer_v1 section(s): "
            + ", ".join(missing)
        )
    if duplicated:
        raise ConfigError(
            "prompt.review_template repeats reviewer_v1 section(s): "
            + ", ".join(duplicated)
        )

    indexed = [
        (match, matches[index + 1].start() if index + 1 < len(matches) else len(template))
        for index, match in enumerate(matches)
    ]
    for match, end in indexed:
        kind = expected.get(match.group("title"))
        if kind not in {"choice", "attestation"}:
            continue
        marker = "(Your choice here)" if kind == "choice" else "(No entry)"
        count = template[match.end():end].count(marker)
        if count != 1:
            raise ConfigError(
                f"prompt.review_template section {match.group('title')!r} must contain "
                f"{marker!r} exactly once (found {count})"
            )
    return indexed


def format_review_answer(value: Any, *, field: str, kind: str) -> str:
    if kind == "choice":
        if type(value) is not int:
            raise ConfigError(f"review field {field} must be an integer choice")
        return str(value)
    if isinstance(value, list):
        if not all(isinstance(item, str) for item in value):
            raise ConfigError(f"review field {field} must contain only strings")
        return "\n".join(f"- {item}" for item in value)
    if not isinstance(value, str):
        raise ConfigError(f"review field {field} must be text or a list of text")
    return value


def render_review_text(template: str, review: dict[str, Any]) -> str:
    """Fill a reviewer_v1 form while preserving its questions and instructions."""
    indexed = review_template_sections(template)
    specifications = {
        title: (field, kind) for title, field, kind in REVIEW_TEMPLATE_SECTIONS
    }
    chunks: list[str] = []
    cursor = 0
    for match, end in indexed:
        chunks.append(template[cursor:match.end()])
        body = template[match.end():end]
        specification = specifications.get(match.group("title"))
        if specification is None:
            chunks.append(body)
            cursor = end
            continue
        field, kind = specification
        if field not in review:
            raise ConfigError(f"review is missing field required by text template: {field}")
        answer = format_review_answer(review[field], field=field, kind=kind)
        if kind == "choice":
            body = body.replace("(Your choice here)", answer, 1)
        elif kind == "attestation":
            body = body.replace("(No entry)", answer, 1)
        else:
            body = body.rstrip(" \t\r\n") + "\n\n"
            if answer:
                body += answer + "\n\n"
        chunks.append(body)
        cursor = end
    chunks.append(template[cursor:])
    return "".join(chunks).rstrip() + "\n"


def run_tool(command: list[str]) -> str:
    completed = subprocess.run(
        command,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return completed.stdout


def ensure_table(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"{label} must be a TOML table")
    return value


def check_keys(
    table: dict[str, Any],
    *,
    label: str,
    required: Iterable[str],
    optional: Iterable[str] = (),
) -> None:
    required_set = set(required)
    allowed = required_set | set(optional)
    unknown = sorted(set(table) - allowed)
    missing = sorted(required_set - set(table))
    if unknown:
        raise ConfigError(f"unexpected field(s) in {label}: {', '.join(unknown)}")
    if missing:
        raise ConfigError(f"missing field(s) in {label}: {', '.join(missing)}")


def require_string(value: Any, label: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str) or (nonempty and not value.strip()):
        raise ConfigError(f"{label} must be a non-empty string")
    return value


def require_bool(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise ConfigError(f"{label} must be true or false")
    return value


def require_positive_int(value: Any, label: str) -> int:
    if type(value) is not int or value < 1:
        raise ConfigError(f"{label} must be a positive integer")
    return value


def require_positive_number(value: Any, label: str, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{label} must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise ConfigError(f"{label} must be finite")
    invalid = result < 0 if allow_zero else result <= 0
    if invalid:
        qualifier = "non-negative" if allow_zero else "positive"
        raise ConfigError(f"{label} must be {qualifier}")
    return result


def resolve_path(project_root: Path, value: Any, label: str) -> Path:
    text = require_string(value, label)
    path = Path(text).expanduser()
    return path.resolve() if path.is_absolute() else (project_root / path).resolve()


def optional_sha256(value: Any, label: str) -> str | None:
    text = require_string(value, label, nonempty=False).strip().lower()
    if not text:
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", text):
        raise ConfigError(f"{label} must be empty or a lowercase SHA-256 digest")
    return text


def require_slug(value: Any, label: str) -> str:
    text = require_string(value, label)
    if not SLUG_RE.fullmatch(text):
        raise ConfigError(f"{label} must use only letters, digits, '.', '_' and '-'")
    return text


def validate_endpoint(value: Any, label: str) -> str:
    endpoint = require_string(value, label)
    try:
        parsed = urlsplit(endpoint)
        hostname = parsed.hostname
    except ValueError as exc:
        raise ConfigError(f"{label} is not a valid URL: {exc}") from exc
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ConfigError(f"{label} must not contain credentials, query parameters, or a fragment")
    localhost = hostname in {"127.0.0.1", "localhost", "::1"}
    if parsed.scheme != "https" and not (parsed.scheme == "http" and localhost):
        raise ConfigError(f"{label} must use HTTPS (HTTP is allowed only for localhost tests)")
    if not parsed.netloc or not parsed.path:
        raise ConfigError(f"{label} must be a full API endpoint URL")
    return endpoint


def endpoint_is_localhost(endpoint: str) -> bool:
    try:
        return urlsplit(endpoint).hostname in {"127.0.0.1", "localhost", "::1"}
    except ValueError:
        return False


def load_config(path: Path) -> ReviewConfig:
    config_path = path.expanduser().resolve()
    try:
        config_bytes = config_path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read configuration {config_path}: {exc}") from exc
    try:
        raw = tomllib.loads(config_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"invalid TOML configuration: {exc}") from exc

    check_keys(
        raw,
        label="configuration root",
        required={
            "schema_version",
            "project_root",
            "experiment",
            "document",
            "extractor",
            "prompt",
            "validation",
            "output",
            "execution",
            "retry",
            "timeouts",
            "providers",
        },
    )
    if type(raw["schema_version"]) is not int or raw["schema_version"] != SCHEMA_VERSION:
        raise ConfigError(f"schema_version must be {SCHEMA_VERSION}")
    project_root_raw = Path(require_string(raw["project_root"], "project_root")).expanduser()
    project_root = (
        project_root_raw.resolve()
        if project_root_raw.is_absolute()
        else (config_path.parent / project_root_raw).resolve()
    )

    experiment = ensure_table(raw["experiment"], "experiment")
    check_keys(experiment, label="experiment", required={"id", "variant_id"})
    experiment_id = require_slug(experiment["id"], "experiment.id")
    variant_id = require_slug(experiment["variant_id"], "experiment.variant_id")

    document = ensure_table(raw["document"], "document")
    check_keys(document, label="document", required={"pdf", "expected_pdf_sha256"})
    pdf = resolve_path(project_root, document["pdf"], "document.pdf")
    expected_pdf_sha256 = optional_sha256(document["expected_pdf_sha256"], "document.expected_pdf_sha256")

    extractor = ensure_table(raw["extractor"], "extractor")
    check_keys(
        extractor,
        label="extractor",
        required={"program", "args", "pdfinfo_program", "expected_text_sha256"},
    )
    pdftotext = resolve_path(project_root, extractor["program"], "extractor.program")
    pdfinfo = resolve_path(project_root, extractor["pdfinfo_program"], "extractor.pdfinfo_program")
    args_value = extractor["args"]
    if not isinstance(args_value, list) or not all(isinstance(item, str) and item for item in args_value):
        raise ConfigError("extractor.args must be an array of non-empty strings")
    if any(item == "--" for item in args_value):
        raise ConfigError("extractor.args must not contain '--'; the runner appends input/output paths")
    pdftotext_args = tuple(args_value)
    expected_text_sha256 = optional_sha256(extractor["expected_text_sha256"], "extractor.expected_text_sha256")

    prompt = ensure_table(raw["prompt"], "prompt")
    check_keys(
        prompt,
        label="prompt",
        required={"system", "user_template", "manuscript_placeholder", "review_template"},
    )
    system_prompt = resolve_path(project_root, prompt["system"], "prompt.system")
    user_template = resolve_path(project_root, prompt["user_template"], "prompt.user_template")
    placeholder = require_string(prompt["manuscript_placeholder"], "prompt.manuscript_placeholder")
    review_template = resolve_path(project_root, prompt["review_template"], "prompt.review_template")

    validation = ensure_table(raw["validation"], "validation")
    check_keys(
        validation,
        label="validation",
        required={"local_schema", "gemini_provider_schema"},
    )
    local_schema = resolve_path(project_root, validation["local_schema"], "validation.local_schema")
    gemini_provider_schema = resolve_path(
        project_root,
        validation["gemini_provider_schema"],
        "validation.gemini_provider_schema",
    )

    output = ensure_table(raw["output"], "output")
    check_keys(output, label="output", required={"root", "existing_policy"})
    output_root = resolve_path(project_root, output["root"], "output.root")
    existing_policy = require_string(output["existing_policy"], "output.existing_policy")
    if existing_policy not in {"error", "resume"}:
        raise ConfigError("output.existing_policy must be 'error' or 'resume'")

    execution = ensure_table(raw["execution"], "execution")
    check_keys(
        execution,
        label="execution",
        required={"global_concurrency", "fail_fast", "require_upload_acknowledgement"},
    )
    global_concurrency = require_positive_int(execution["global_concurrency"], "execution.global_concurrency")
    fail_fast = require_bool(execution["fail_fast"], "execution.fail_fast")
    require_ack = require_bool(
        execution["require_upload_acknowledgement"],
        "execution.require_upload_acknowledgement",
    )

    retry = ensure_table(raw["retry"], "retry")
    check_keys(
        retry,
        label="retry",
        required={
            "generation_attempts",
            "transport_attempts",
            "http_statuses",
            "initial_backoff_seconds",
            "max_backoff_seconds",
        },
    )
    generation_attempts = require_positive_int(retry["generation_attempts"], "retry.generation_attempts")
    transport_attempts = require_positive_int(retry["transport_attempts"], "retry.transport_attempts")
    statuses_value = retry["http_statuses"]
    if (
        not isinstance(statuses_value, list)
        or not statuses_value
        or any(type(item) is not int or not 100 <= item <= 599 for item in statuses_value)
    ):
        raise ConfigError("retry.http_statuses must be a non-empty array of HTTP status integers")
    retriable_statuses = tuple(dict.fromkeys(statuses_value))
    initial_backoff = require_positive_number(
        retry["initial_backoff_seconds"],
        "retry.initial_backoff_seconds",
        allow_zero=True,
    )
    max_backoff = require_positive_number(
        retry["max_backoff_seconds"],
        "retry.max_backoff_seconds",
        allow_zero=True,
    )
    if max_backoff < initial_backoff:
        raise ConfigError("retry.max_backoff_seconds must be >= retry.initial_backoff_seconds")

    timeouts = ensure_table(raw["timeouts"], "timeouts")
    check_keys(timeouts, label="timeouts", required={"connect_seconds", "read_seconds"})
    connect_timeout = require_positive_number(timeouts["connect_seconds"], "timeouts.connect_seconds")
    read_timeout = require_positive_number(timeouts["read_seconds"], "timeouts.read_seconds")

    providers_table = ensure_table(raw["providers"], "providers")
    check_keys(
        providers_table,
        label="providers",
        required={"deepseek", "gemini"},
        optional={"openai", "claude", "glm"},
    )
    providers: list[ProviderConfig] = []
    output_subdirs: set[str] = set()
    for provider_id in VALID_ADAPTERS:
        if provider_id not in providers_table:
            continue
        provider = ensure_table(providers_table[provider_id], f"providers.{provider_id}")
        check_keys(
            provider,
            label=f"providers.{provider_id}",
            required={
                "enabled",
                "adapter",
                "api_url",
                "model",
                "api_key_file",
                "replicates",
                "concurrency",
                "output_subdir",
                "max_output_tokens",
                "request",
            },
        )
        enabled = require_bool(provider["enabled"], f"providers.{provider_id}.enabled")
        adapter = require_string(provider["adapter"], f"providers.{provider_id}.adapter")
        allowed_adapters = VALID_ADAPTERS[provider_id]
        if adapter not in allowed_adapters:
            expected = " or ".join(repr(value) for value in allowed_adapters)
            raise ConfigError(
                f"providers.{provider_id}.adapter must be {expected}"
            )
        endpoint = validate_endpoint(provider["api_url"], f"providers.{provider_id}.api_url")
        model = require_string(provider["model"], f"providers.{provider_id}.model")
        key_file = resolve_path(
            project_root,
            provider["api_key_file"],
            f"providers.{provider_id}.api_key_file",
        )
        replicates = require_positive_int(provider["replicates"], f"providers.{provider_id}.replicates")
        concurrency = require_positive_int(provider["concurrency"], f"providers.{provider_id}.concurrency")
        output_subdir = require_slug(
            provider["output_subdir"],
            f"providers.{provider_id}.output_subdir",
        )
        if output_subdir in output_subdirs:
            raise ConfigError("provider output_subdir values must be unique")
        output_subdirs.add(output_subdir)
        max_tokens = require_positive_int(
            provider["max_output_tokens"],
            f"providers.{provider_id}.max_output_tokens",
        )
        request_options = ensure_table(provider["request"], f"providers.{provider_id}.request")
        if provider_id == "deepseek":
            check_keys(
                request_options,
                label="providers.deepseek.request",
                required={"thinking", "reasoning_effort"},
            )
            request_options = {
                "thinking": require_bool(request_options["thinking"], "providers.deepseek.request.thinking"),
                "reasoning_effort": require_string(
                    request_options["reasoning_effort"],
                    "providers.deepseek.request.reasoning_effort",
                ),
            }
        elif provider_id == "gemini":
            check_keys(
                request_options,
                label="providers.gemini.request",
                required={"thinking_level", "thinking_summaries", "store"},
            )
            request_options = {
                "thinking_level": require_string(
                    request_options["thinking_level"],
                    "providers.gemini.request.thinking_level",
                ),
                "thinking_summaries": require_string(
                    request_options["thinking_summaries"],
                    "providers.gemini.request.thinking_summaries",
                ),
                "store": require_bool(request_options["store"], "providers.gemini.request.store"),
            }
        elif provider_id == "openai":
            check_keys(
                request_options,
                label="providers.openai.request",
                required={"reasoning_effort", "reasoning_mode", "store"},
            )
            reasoning_effort = require_string(
                request_options["reasoning_effort"],
                "providers.openai.request.reasoning_effort",
            )
            if reasoning_effort not in {"none", "low", "medium", "high", "xhigh", "max"}:
                raise ConfigError(
                    "providers.openai.request.reasoning_effort must be one of "
                    "'none', 'low', 'medium', 'high', 'xhigh', or 'max'"
                )
            reasoning_mode = require_string(
                request_options["reasoning_mode"],
                "providers.openai.request.reasoning_mode",
            )
            if reasoning_mode not in {"standard", "pro"}:
                raise ConfigError(
                    "providers.openai.request.reasoning_mode must be 'standard' or 'pro'"
                )
            request_options = {
                "reasoning_effort": reasoning_effort,
                "reasoning_mode": reasoning_mode,
                "store": require_bool(
                    request_options["store"],
                    "providers.openai.request.store",
                ),
            }
        elif provider_id == "claude":
            check_keys(
                request_options,
                label="providers.claude.request",
                required={"thinking_type", "effort"},
            )
            thinking_type = require_string(
                request_options["thinking_type"],
                "providers.claude.request.thinking_type",
            )
            if thinking_type != "adaptive":
                raise ConfigError(
                    "providers.claude.request.thinking_type must be 'adaptive'"
                )
            effort = require_string(
                request_options["effort"],
                "providers.claude.request.effort",
            )
            if effort not in {"low", "medium", "high", "xhigh", "max"}:
                raise ConfigError(
                    "providers.claude.request.effort must be one of "
                    "'low', 'medium', 'high', 'xhigh', or 'max'"
                )
            request_options = {
                "thinking_type": thinking_type,
                "effort": effort,
            }
        else:
            check_keys(
                request_options,
                label="providers.glm.request",
                required={"thinking", "reasoning_effort"},
            )
            reasoning_effort = require_string(
                request_options["reasoning_effort"],
                "providers.glm.request.reasoning_effort",
            )
            if reasoning_effort not in {
                "none",
                "minimal",
                "low",
                "medium",
                "high",
                "xhigh",
                "max",
            }:
                raise ConfigError(
                    "providers.glm.request.reasoning_effort must be one of "
                    "'none', 'minimal', 'low', 'medium', 'high', 'xhigh', or 'max'"
                )
            request_options = {
                "thinking": require_bool(
                    request_options["thinking"],
                    "providers.glm.request.thinking",
                ),
                "reasoning_effort": reasoning_effort,
            }
        providers.append(
            ProviderConfig(
                provider_id=provider_id,
                enabled=enabled,
                adapter=adapter,
                api_url=endpoint,
                model=model,
                api_key_file=key_file,
                replicates=replicates,
                concurrency=concurrency,
                output_subdir=output_subdir,
                max_output_tokens=max_tokens,
                request=request_options,
            )
        )
    if not any(provider.enabled for provider in providers):
        raise ConfigError("at least one provider must be enabled")
    has_external_provider = any(
        provider.enabled and not endpoint_is_localhost(provider.api_url)
        for provider in providers
    )
    if has_external_provider and not require_ack:
        raise ConfigError(
            "execution.require_upload_acknowledgement must be true for non-local API endpoints"
        )
    protected_paths = [
        config_path,
        pdf,
        system_prompt,
        user_template,
        review_template,
        local_schema,
        gemini_provider_schema,
        *(provider.api_key_file for provider in providers),
    ]
    if output_root == project_root or any(
        output_root == path or output_root in path.parents for path in protected_paths
    ):
        raise ConfigError(
            "output.root must not be the project root or an ancestor of any input, schema, "
            "prompt, configuration, or API-key file"
        )

    return ReviewConfig(
        config_path=config_path,
        config_bytes=config_bytes,
        project_root=project_root,
        experiment_id=experiment_id,
        variant_id=variant_id,
        pdf=pdf,
        expected_pdf_sha256=expected_pdf_sha256,
        pdftotext=pdftotext,
        pdftotext_args=pdftotext_args,
        pdfinfo=pdfinfo,
        expected_text_sha256=expected_text_sha256,
        system_prompt=system_prompt,
        user_template=user_template,
        manuscript_placeholder=placeholder,
        review_template=review_template,
        local_schema=local_schema,
        gemini_provider_schema=gemini_provider_schema,
        output_root=output_root,
        existing_policy=existing_policy,
        global_concurrency=global_concurrency,
        fail_fast=fail_fast,
        require_upload_acknowledgement=require_ack,
        generation_attempts=generation_attempts,
        transport_attempts=transport_attempts,
        retriable_http_statuses=retriable_statuses,
        initial_backoff_seconds=initial_backoff,
        max_backoff_seconds=max_backoff,
        connect_timeout_seconds=connect_timeout,
        read_timeout_seconds=read_timeout,
        providers=tuple(providers),
    )


def load_json_file_strict(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=reject_duplicate_keys,
            parse_constant=reject_nonstandard_constant,
        )
    except (OSError, json.JSONDecodeError, DuplicateKeyError, ValueError) as exc:
        raise ConfigError(f"invalid {label}: {exc}") from exc
    if not isinstance(value, dict):
        raise ConfigError(f"{label} must contain a JSON object")
    return value


def validate_static_files(config: ReviewConfig) -> dict[str, Any]:
    required_files = {
        "document.pdf": config.pdf,
        "prompt.system": config.system_prompt,
        "prompt.user_template": config.user_template,
        "prompt.review_template": config.review_template,
        "validation.local_schema": config.local_schema,
        "validation.gemini_provider_schema": config.gemini_provider_schema,
    }
    for label, path in required_files.items():
        if not path.is_file():
            raise ConfigError(f"{label} does not exist or is not a file: {path}")
    for label, path in {
        "extractor.program": config.pdftotext,
        "extractor.pdfinfo_program": config.pdfinfo,
    }.items():
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ConfigError(f"{label} is not an executable file: {path}")

    pdf_hash = sha256_file(config.pdf)
    if config.expected_pdf_sha256 and pdf_hash != config.expected_pdf_sha256:
        raise ConfigError(
            "document PDF SHA-256 mismatch: "
            f"expected {config.expected_pdf_sha256}, got {pdf_hash}"
        )

    system_text = config.system_prompt.read_text(encoding="utf-8")
    user_text = config.user_template.read_text(encoding="utf-8")
    review_template_text = config.review_template.read_text(encoding="utf-8")
    review_template_sections(review_template_text)
    placeholder_count = user_text.count(config.manuscript_placeholder)
    if placeholder_count != 1:
        raise ConfigError(
            "prompt.user_template must contain prompt.manuscript_placeholder exactly once "
            f"(found {placeholder_count})"
        )
    if not system_text.strip():
        raise ConfigError("prompt.system is empty")

    try:
        local_schema = load_json_file_strict(config.local_schema, "local validation schema")
        gemini_schema = load_json_file_strict(
            config.gemini_provider_schema,
            "Gemini provider schema",
        )
        jsonschema.Draft202012Validator.check_schema(local_schema)
    except (ConfigError, jsonschema.SchemaError) as exc:
        raise ConfigError(f"invalid validation schema: {exc}") from exc
    required_properties = set(SCORE_FIELDS) | {
        "submission_format",
        "previously_reviewed",
        "reviewer_expertise",
        "paper_summary",
        "strengths",
        "weaknesses",
        "comments_for_authors",
        "questions_for_authors",
        "suggested_experts",
        "llm_usage_attestation",
        "comments_for_pc",
    }
    schema_required = local_schema.get("required")
    schema_properties = local_schema.get("properties")
    if (
        not isinstance(schema_required, list)
        or not isinstance(schema_properties, dict)
        or not required_properties.issubset(set(schema_required))
        or not required_properties.issubset(set(schema_properties))
    ):
        raise ConfigError(
            "validation.local_schema is not compatible with the reviewer_v1 result contract"
        )

    return {
        "pdf_sha256": pdf_hash,
        "pdf_bytes": config.pdf.stat().st_size,
        "system_prompt_sha256": sha256_file(config.system_prompt),
        "user_template_sha256": sha256_file(config.user_template),
        "review_template_sha256": sha256_file(config.review_template),
        "local_schema_sha256": sha256_file(config.local_schema),
        "gemini_provider_schema_sha256": sha256_file(config.gemini_provider_schema),
    }


def read_api_keys(config: ReviewConfig) -> dict[str, str]:
    keys: dict[str, str] = {}
    for provider in config.providers:
        if not provider.enabled:
            continue
        if not provider.api_key_file.is_file():
            raise ConfigError(
                f"providers.{provider.provider_id}.api_key_file does not exist: "
                f"{provider.api_key_file}"
            )
        key = provider.api_key_file.read_text(encoding="utf-8").strip()
        if not key:
            raise ConfigError(f"providers.{provider.provider_id}.api_key_file is empty")
        keys[provider.provider_id] = key
    return keys


def extract_pdf(
    config: ReviewConfig,
    destination: Path,
    *,
    pdf_source: Path | None = None,
) -> dict[str, Any]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    source = pdf_source or config.pdf
    command = [
        str(config.pdftotext),
        *config.pdftotext_args,
        str(source),
        str(destination),
    ]
    try:
        completed = subprocess.run(
            command,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        raise ConfigError(f"failed to execute pdftotext: {exc}") from exc
    if completed.returncode != 0:
        raise ConfigError(
            f"pdftotext failed with exit code {completed.returncode}: "
            f"{completed.stdout[-2000:]}"
        )
    if not destination.is_file() or not destination.read_text(encoding="utf-8").strip():
        raise ConfigError("PDF extraction produced empty text")
    text_hash = sha256_file(destination)
    if config.expected_text_sha256 and text_hash != config.expected_text_sha256:
        raise ConfigError(
            "extracted text SHA-256 mismatch: "
            f"expected {config.expected_text_sha256}, got {text_hash}"
        )
    manuscript = destination.read_text(encoding="utf-8")
    try:
        pdftotext_version = run_tool([str(config.pdftotext), "-v"]).strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ConfigError(f"cannot query pdftotext version: {exc}") from exc
    try:
        pdfinfo_text = run_tool([str(config.pdfinfo), str(source)])
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ConfigError(f"pdfinfo failed: {exc}") from exc
    return {
        "command": command,
        "tool_output": completed.stdout,
        "pdftotext_version": pdftotext_version,
        "pdfinfo": pdfinfo_text,
        "manuscript_sha256": text_hash,
        "manuscript_bytes": destination.stat().st_size,
        "manuscript_words_whitespace": len(manuscript.split()),
    }


def enabled_providers(config: ReviewConfig) -> tuple[ProviderConfig, ...]:
    return tuple(provider for provider in config.providers if provider.enabled)


def review_directory(config: ReviewConfig, provider: ProviderConfig, replicate: int) -> Path:
    return (
        config.output_root
        / provider.output_subdir
        / config.variant_id
        / f"review-{replicate:03d}"
    )


def review_text_path(
    config: ReviewConfig,
    provider: ProviderConfig,
    replicate: int,
) -> Path:
    filename = f"{provider.provider_id}-{config.variant_id}-review-{replicate:03d}.txt"
    return config.output_root / TEXT_REVIEWS_DIRNAME / filename


def planned_tasks(config: ReviewConfig) -> list[tuple[ProviderConfig, int, Path]]:
    providers = enabled_providers(config)
    tasks: list[tuple[ProviderConfig, int, Path]] = []
    max_replicates = max(provider.replicates for provider in providers)
    for replicate in range(1, max_replicates + 1):
        for provider in providers:
            if replicate <= provider.replicates:
                tasks.append((provider, replicate, review_directory(config, provider, replicate)))
    return tasks


def inspect_existing_task(path: Path) -> str:
    if not path.exists():
        return "missing"
    manifest_path = path / "manifest.json"
    if not manifest_path.is_file():
        return "existing_incomplete"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "existing_incomplete"
    if not isinstance(manifest, dict):
        return "existing_incomplete"
    return "valid" if manifest.get("status") == "valid" else "existing_incomplete"


def check_output_policy(config: ReviewConfig, *, for_run: bool) -> None:
    if config.existing_policy == "error" and config.output_root.exists():
        raise ConfigError(f"output root already exists and existing_policy='error': {config.output_root}")
    if config.existing_policy == "resume" and for_run:
        blocked = [
            str(path)
            for _provider, _replicate, path in planned_tasks(config)
            if inspect_existing_task(path) == "existing_incomplete"
        ]
        if blocked:
            joined = "\n  ".join(blocked)
            raise ConfigError(
                "resume refuses to overwrite incomplete review directories; move them aside "
                f"or choose a new output root:\n  {joined}"
            )


def sanitized_config(config: ReviewConfig) -> dict[str, Any]:
    provider_values: dict[str, Any] = {}
    for provider in config.providers:
        provider_values[provider.provider_id] = {
            "enabled": provider.enabled,
            "adapter": provider.adapter,
            "api_url": provider.api_url,
            "model": provider.model,
            "api_key_source": "file (path intentionally omitted)",
            "replicates": provider.replicates,
            "concurrency": provider.concurrency,
            "output_subdir": provider.output_subdir,
            "max_output_tokens": provider.max_output_tokens,
            "request": provider.request,
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "project_root": str(config.project_root),
        "experiment": {"id": config.experiment_id, "variant_id": config.variant_id},
        "document": {
            "pdf": str(config.pdf),
            "expected_pdf_sha256": config.expected_pdf_sha256,
        },
        "extractor": {
            "program": str(config.pdftotext),
            "args": list(config.pdftotext_args),
            "pdfinfo_program": str(config.pdfinfo),
            "expected_text_sha256": config.expected_text_sha256,
        },
        "prompt": {
            "system": str(config.system_prompt),
            "user_template": str(config.user_template),
            "manuscript_placeholder": config.manuscript_placeholder,
            "review_template": str(config.review_template),
        },
        "validation": {
            "local_schema": str(config.local_schema),
            "gemini_provider_schema": str(config.gemini_provider_schema),
        },
        "output": {"root": str(config.output_root), "existing_policy": config.existing_policy},
        "execution": {
            "global_concurrency": config.global_concurrency,
            "fail_fast": config.fail_fast,
            "require_upload_acknowledgement": config.require_upload_acknowledgement,
        },
        "retry": {
            "generation_attempts": config.generation_attempts,
            "transport_attempts": config.transport_attempts,
            "http_statuses": list(config.retriable_http_statuses),
            "initial_backoff_seconds": config.initial_backoff_seconds,
            "max_backoff_seconds": config.max_backoff_seconds,
        },
        "timeouts": {
            "connect_seconds": config.connect_timeout_seconds,
            "read_seconds": config.read_timeout_seconds,
        },
        "providers": provider_values,
    }


def plan_payload(config: ReviewConfig, static: dict[str, Any], extraction: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "experiment": config.experiment_id,
        "variant_id": config.variant_id,
        "pdf": str(config.pdf),
        "pdf_sha256": static["pdf_sha256"],
        "manuscript_sha256": extraction.get("manuscript_sha256") if extraction else None,
        "output_root": str(config.output_root),
        "global_concurrency": config.global_concurrency,
        "providers": [
            {
                "id": provider.provider_id,
                "endpoint": provider.api_url,
                "model": provider.model,
                "replicates": provider.replicates,
                "concurrency": provider.concurrency,
                "output_subdir": provider.output_subdir,
            }
            for provider in enabled_providers(config)
        ],
        "total_calls": len(planned_tasks(config)),
    }


def replace_toml_string(
    lines: list[str],
    *,
    table: str,
    key: str,
    value: str,
) -> None:
    table_pattern = re.compile(
        rf"^[ \t]*\[[ \t]*{re.escape(table)}[ \t]*\][ \t]*(?:#.*)?(?:\r\n|\n|\r)?$"
    )
    any_table_pattern = re.compile(r"^[ \t]*\[.*\][ \t]*(?:#.*)?(?:\r\n|\n|\r)?$")
    key_pattern = re.compile(
        rf'''^(?P<prefix>[ \t]*(?:{re.escape(key)}|"{re.escape(key)}"|'{re.escape(key)}')'''
        rf'''[ \t]*=[ \t]*)(?P<value>"(?:[^"\\]|\\.)*"|'[^']*')'''
        r'''(?P<suffix>[ \t]*(?:#.*)?(?:\r\n|\n|\r)?)$'''
    )
    in_target_table = False
    replacement_count = 0
    for index, line in enumerate(lines):
        if table_pattern.fullmatch(line):
            in_target_table = True
            continue
        if any_table_pattern.fullmatch(line):
            in_target_table = False
            continue
        if not in_target_table:
            continue
        match = key_pattern.fullmatch(line)
        if match:
            lines[index] = f'{match.group("prefix")}{json.dumps(value)}{match.group("suffix")}'
            replacement_count += 1

    if replacement_count != 1:
        raise ConfigError(
            f"cannot safely update {table}.{key} in the TOML source; "
            "use a single quoted string assignment inside its standard table"
        )


def record_preflight_hashes(
    config: ReviewConfig,
    *,
    pdf_sha256: str,
    manuscript_sha256: str,
) -> bool:
    try:
        text = config.config_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError(f"cannot update non-UTF-8 configuration: {exc}") from exc
    lines = text.splitlines(keepends=True)
    replace_toml_string(
        lines,
        table="document",
        key="expected_pdf_sha256",
        value=pdf_sha256,
    )
    replace_toml_string(
        lines,
        table="extractor",
        key="expected_text_sha256",
        value=manuscript_sha256,
    )
    replacement = "".join(lines).encode("utf-8")
    try:
        updated = tomllib.loads(replacement.decode("utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"updating preflight hashes produced invalid TOML: {exc}") from exc
    if (
        updated.get("document", {}).get("expected_pdf_sha256") != pdf_sha256
        or updated.get("extractor", {}).get("expected_text_sha256") != manuscript_sha256
    ):
        raise ConfigError("failed to verify the updated preflight hashes in the TOML configuration")
    if replacement == config.config_bytes:
        return False
    atomic_replace_config(config.config_path, config.config_bytes, replacement)
    return True


def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateKeyError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def reject_nonstandard_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant: {value}")


def parse_and_validate(
    content: str,
    schema: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[str]]:
    try:
        parsed = json.loads(
            content,
            object_pairs_hook=reject_duplicate_keys,
            parse_constant=reject_nonstandard_constant,
        )
    except (json.JSONDecodeError, DuplicateKeyError, ValueError) as exc:
        return None, [f"json_parse: {exc}"]
    if not isinstance(parsed, dict):
        return None, ["json_parse: root must be an object"]

    errors = sorted(
        jsonschema.Draft202012Validator(schema).iter_errors(parsed),
        key=lambda error: [str(part) for part in error.absolute_path],
    )
    messages = [
        f"schema:{'/'.join(str(part) for part in error.absolute_path) or '<root>'}: "
        f"{error.message}"
        for error in errors
    ]
    for field in ("paper_summary", "strengths", "weaknesses", "questions_for_authors"):
        value = parsed.get(field)
        if isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, str) and not item.strip():
                    messages.append(f"blank_string:{field}/{index}")
    comments = parsed.get("comments_for_authors")
    if isinstance(comments, str) and not comments.strip():
        messages.append("blank_string:comments_for_authors")
    return parsed, messages


def sanitize_provider_response(data: Any) -> tuple[Any, list[dict[str, Any]]]:
    redactions: list[dict[str, Any]] = []

    def walk(value: Any, path: str) -> Any:
        if isinstance(value, list):
            result: list[Any] = []
            for index, item in enumerate(value):
                item_path = f"{path}/{index}"
                if isinstance(item, dict) and str(item.get("type", "")).lower() in {
                    "thought",
                    "thinking",
                    "reasoning",
                }:
                    encoded = json.dumps(item, ensure_ascii=False, sort_keys=True).encode("utf-8")
                    redactions.append(
                        {
                            "path": item_path,
                            "kind": "reasoning_step",
                            "sha256": sha256_bytes(encoded),
                            "bytes": len(encoded),
                        }
                    )
                    continue
                result.append(walk(item, item_path))
            return result
        if isinstance(value, dict):
            result_dict: dict[str, Any] = {}
            for key, item in value.items():
                item_path = f"{path}/{key}"
                if key.lower() in SENSITIVE_RESPONSE_KEYS:
                    encoded = json.dumps(item, ensure_ascii=False, sort_keys=True).encode("utf-8")
                    redactions.append(
                        {
                            "path": item_path,
                            "kind": "reasoning_field",
                            "sha256": sha256_bytes(encoded),
                            "bytes": len(encoded),
                        }
                    )
                    continue
                result_dict[key] = walk(item, item_path)
            return result_dict
        return value

    return walk(copy.deepcopy(data), ""), redactions


def redact_exact_secret(value: Any, secret: str) -> Any:
    """Remove an API key even if a test server or provider reflects a header."""
    if isinstance(value, str):
        return value.replace(secret, "<REDACTED_API_KEY>")
    if isinstance(value, list):
        return [redact_exact_secret(item, secret) for item in value]
    if isinstance(value, dict):
        return {key: redact_exact_secret(item, secret) for key, item in value.items()}
    return value


def build_request(
    provider: ProviderConfig,
    *,
    system_prompt: str,
    user_prompt: str,
    gemini_schema: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    if provider.adapter == "deepseek_chat_completions":
        body: dict[str, Any] = {
            "model": provider.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "stream": False,
            "max_tokens": provider.max_output_tokens,
            "response_format": {"type": "json_object"},
        }
        if provider.request["thinking"]:
            body["thinking"] = {"type": "enabled"}
        body["reasoning_effort"] = provider.request["reasoning_effort"]
        return body, {"Content-Type": "application/json"}
    if provider.adapter == "gemini_interactions":
        body = {
            "model": provider.model,
            "system_instruction": system_prompt,
            "input": user_prompt,
            "response_format": {
                "type": "text",
                "mime_type": "application/json",
                "schema": gemini_schema,
            },
            "generation_config": {
                "max_output_tokens": provider.max_output_tokens,
                "thinking_level": provider.request["thinking_level"],
                "thinking_summaries": provider.request["thinking_summaries"],
            },
            "store": provider.request["store"],
            "stream": False,
        }
        return body, {"Content-Type": "application/json"}
    if provider.adapter == "poixe_gemini_content":
        body = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": user_prompt}],
                }
            ],
            "generationConfig": {
                "maxOutputTokens": provider.max_output_tokens,
                "responseMimeType": "application/json",
                "responseSchema": gemini_schema,
                "thinkingConfig": {
                    "thinkingLevel": provider.request["thinking_level"],
                    "includeThoughts": False,
                },
            },
        }
        return body, {"Content-Type": "application/json"}
    if provider.adapter in OPENAI_RESPONSE_ADAPTERS:
        body = {
            "model": provider.model,
            "instructions": system_prompt,
            "input": user_prompt,
            "reasoning": {
                "effort": provider.request["reasoning_effort"],
                "mode": provider.request["reasoning_mode"],
            },
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "reviewer_v1",
                    "strict": True,
                    "schema": gemini_schema,
                }
            },
            "max_output_tokens": provider.max_output_tokens,
            "store": provider.request["store"],
        }
        return body, {"Content-Type": "application/json"}
    if provider.adapter in CLAUDE_MESSAGE_ADAPTERS:
        body = {
            "model": provider.model,
            "max_tokens": provider.max_output_tokens,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
            "thinking": {"type": provider.request["thinking_type"]},
            "output_config": {
                "effort": provider.request["effort"],
                "format": {
                    "type": "json_schema",
                    "schema": gemini_schema,
                },
            },
        }
        return body, {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
        }
    if provider.adapter == "glm_chat_completions":
        body = {
            "model": provider.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "stream": False,
            "max_tokens": provider.max_output_tokens,
            "response_format": {"type": "json_object"},
            "thinking": {
                "type": "enabled" if provider.request["thinking"] else "disabled"
            },
            "reasoning_effort": provider.request["reasoning_effort"],
        }
        return body, {"Content-Type": "application/json"}
    raise RuntimeError(f"unsupported adapter: {provider.adapter}")


def extract_gemini_text(data: dict[str, Any]) -> str | None:
    texts: list[str] = []
    steps = data.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, dict) or step.get("type") != "model_output":
                continue
            content = step.get("content")
            if not isinstance(content, list):
                continue
            for item in content:
                if (
                    isinstance(item, dict)
                    and item.get("type") == "text"
                    and isinstance(item.get("text"), str)
                ):
                    texts.append(item["text"])
    if texts:
        return "".join(texts)
    output_text = data.get("output_text")
    return output_text if isinstance(output_text, str) else None


def extract_openai_response_text(data: dict[str, Any]) -> str | None:
    texts: list[str] = []
    output = data.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict) or item.get("type") != "message":
                continue
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "output_text"
                    and isinstance(block.get("text"), str)
                ):
                    texts.append(block["text"])
    if texts:
        return "".join(texts)
    output_text = data.get("output_text")
    return output_text if isinstance(output_text, str) else None


def extract_claude_text(data: dict[str, Any]) -> str | None:
    texts: list[str] = []
    content = data.get("content")
    if isinstance(content, list):
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ):
                texts.append(block["text"])
    return "".join(texts) if texts else None


def append_model_mismatch(
    provider: ProviderConfig,
    returned_model: Any,
    errors: list[str],
) -> None:
    """Keep strict direct-provider checks while allowing Poixe to resolve model aliases."""
    if provider.adapter not in POIXE_ADAPTERS and returned_model != provider.model:
        errors.append(
            f"returned_model:{returned_model!r} does not match configured model "
            f"{provider.model!r}"
        )


def extract_provider_content(
    provider: ProviderConfig,
    data: dict[str, Any],
) -> tuple[str | None, dict[str, Any], list[str]]:
    errors: list[str] = []
    if provider.adapter in {"deepseek_chat_completions", "glm_chat_completions"}:
        provider_label = "DeepSeek" if provider.provider_id == "deepseek" else "GLM"
        choices = data.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            return None, {}, [f"expected exactly one {provider_label} choice"]
        choice = choices[0]
        finish_reason = choice.get("finish_reason")
        if finish_reason == "length":
            errors.append("finish_reason:length (output-token limit)")
        elif finish_reason != "stop":
            errors.append(f"finish_reason:{finish_reason}")
        content = choice.get("message", {}).get("content") if isinstance(choice.get("message"), dict) else None
        metadata = {
            "response_id": data.get("id"),
            "returned_model": data.get("model"),
            "system_fingerprint": data.get("system_fingerprint"),
            "finish_reason": finish_reason,
            "usage": data.get("usage"),
        }
        append_model_mismatch(provider, data.get("model"), errors)
        if not isinstance(content, str) or not content.strip():
            errors.append("empty assistant content")
            content = None
        return content, metadata, errors

    if provider.adapter == "poixe_gemini_content":
        candidates = data.get("candidates")
        if (
            not isinstance(candidates, list)
            or len(candidates) != 1
            or not isinstance(candidates[0], dict)
        ):
            return None, {}, ["expected exactly one Gemini candidate"]
        candidate = candidates[0]
        finish_reason = candidate.get("finishReason")
        if finish_reason == "MAX_TOKENS":
            errors.append("finish_reason:MAX_TOKENS (output-token limit)")
        elif finish_reason != "STOP":
            errors.append(f"finish_reason:{finish_reason}")
        content_object = candidate.get("content")
        parts = content_object.get("parts") if isinstance(content_object, dict) else None
        texts = [
            part["text"]
            for part in parts
            if (
                isinstance(part, dict)
                and not part.get("thought", False)
                and isinstance(part.get("text"), str)
            )
        ] if isinstance(parts, list) else []
        content = "".join(texts)
        if not content.strip():
            errors.append("empty Gemini candidate text")
            content = None
        metadata = {
            "response_id": data.get("responseId"),
            "returned_model": data.get("modelVersion"),
            "finish_reason": finish_reason,
            "usage": data.get("usageMetadata"),
            "prompt_feedback": data.get("promptFeedback"),
        }
        return content, metadata, errors

    if provider.adapter in OPENAI_RESPONSE_ADAPTERS:
        status = data.get("status")
        if status != "completed":
            incomplete_details = data.get("incomplete_details")
            reason = (
                incomplete_details.get("reason")
                if isinstance(incomplete_details, dict)
                else None
            )
            suffix = f":{reason}" if reason else ""
            errors.append(f"response_status:{status}{suffix}")
            if reason == "max_output_tokens":
                errors.append("output-token limit")
        content = extract_openai_response_text(data)
        if not isinstance(content, str) or not content.strip():
            errors.append("empty response output text")
            content = None
        metadata = {
            "response_id": data.get("id"),
            "returned_model": data.get("model"),
            "status": status,
            "incomplete_details": data.get("incomplete_details"),
            "usage": data.get("usage"),
        }
        append_model_mismatch(provider, data.get("model"), errors)
        return content, metadata, errors

    if provider.adapter in CLAUDE_MESSAGE_ADAPTERS:
        stop_reason = data.get("stop_reason")
        if stop_reason == "max_tokens":
            errors.append("stop_reason:max_tokens (output-token limit)")
        elif stop_reason != "end_turn":
            errors.append(f"stop_reason:{stop_reason}")
        content = extract_claude_text(data)
        if not isinstance(content, str) or not content.strip():
            errors.append("empty Claude text content")
            content = None
        metadata = {
            "message_id": data.get("id"),
            "returned_model": data.get("model"),
            "stop_reason": stop_reason,
            "stop_sequence": data.get("stop_sequence"),
            "usage": data.get("usage"),
        }
        append_model_mismatch(provider, data.get("model"), errors)
        return content, metadata, errors

    status = data.get("status")
    if status != "completed":
        errors.append(f"interaction_status:{status}")
    content = extract_gemini_text(data)
    if not isinstance(content, str) or not content.strip():
        errors.append("empty model output text")
        content = None
    metadata = {
        "interaction_id": data.get("id"),
        "returned_model": data.get("model"),
        "status": status,
        "usage": data.get("usage"),
    }
    append_model_mismatch(provider, data.get("model"), errors)
    return content, metadata, errors


def retry_delay(config: ReviewConfig, transport_attempt: int, response: requests.Response | None) -> float:
    if response is not None:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                parsed_retry_after = float(retry_after)
                if math.isfinite(parsed_retry_after):
                    return min(max(parsed_retry_after, 0.0), config.max_backoff_seconds)
            except ValueError:
                pass
    delay = config.initial_backoff_seconds * (2 ** max(transport_attempt - 1, 0))
    return min(delay, config.max_backoff_seconds)


def validate_existing_review(
    config: ReviewConfig,
    provider: ProviderConfig,
    replicate: int,
    output_dir: Path,
    frozen: FrozenInputs,
    static: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        manifest = load_json_file_strict(output_dir / "manifest.json", "existing review manifest")
        expected_identity = {
            "status": "valid",
            "experiment": config.experiment_id,
            "variant_id": config.variant_id,
            "provider": provider.provider_id,
            "adapter": provider.adapter,
            "replicate": replicate,
        }
        for field, expected in expected_identity.items():
            if manifest.get(field) != expected:
                return None, f"manifest identity mismatch for {field}: expected {expected!r}"
        input_meta = manifest.get("input")
        prompt_meta = manifest.get("prompt")
        schema_meta = manifest.get("schema")
        request_meta = manifest.get("request")
        if not all(isinstance(value, dict) for value in (input_meta, prompt_meta, schema_meta, request_meta)):
            return None, "manifest provenance sections are missing or malformed"
        expected_values = {
            ("input", "pdf_sha256"): static["pdf_sha256"],
            ("input", "manuscript_sha256"): sha256_file(frozen.manuscript),
            ("prompt", "system_sha256"): static["system_prompt_sha256"],
            ("prompt", "user_template_sha256"): static["user_template_sha256"],
            ("prompt", "review_template_sha256"): static["review_template_sha256"],
            ("schema", "local_sha256"): static["local_schema_sha256"],
            ("request", "endpoint"): provider.api_url,
            ("request", "model"): provider.model,
        }
        sections = {
            "input": input_meta,
            "prompt": prompt_meta,
            "schema": schema_meta,
            "request": request_meta,
        }
        if provider.provider_id == "gemini":
            expected_values[("schema", "gemini_provider_sha256")] = static[
                "gemini_provider_schema_sha256"
            ]
        elif provider.adapter in OPENAI_RESPONSE_ADAPTERS | CLAUDE_MESSAGE_ADAPTERS:
            expected_values[("schema", "provider_sha256")] = static[
                "gemini_provider_schema_sha256"
            ]
        for (section, field), expected in expected_values.items():
            if sections[section].get(field) != expected:
                return None, f"manifest provenance mismatch for {section}.{field}"

        result_path = output_dir / "result" / "review.json"
        if not result_path.is_file():
            return None, "result/review.json is missing"
        local_schema = load_json_file_strict(frozen.local_schema, "frozen local schema")
        parsed, errors = parse_and_validate(result_path.read_text(encoding="utf-8"), local_schema)
        if errors or parsed is None:
            return None, f"existing result is not schema-valid: {'; '.join(errors)}"
        expected_scores = {field: parsed[field] for field in SCORE_FIELDS}
        if manifest.get("scores") != expected_scores:
            return None, "manifest scores do not match result/review.json"
        return manifest, None
    except (ConfigError, OSError, KeyError, TypeError) as exc:
        return None, f"cannot validate existing review: {exc}"


def run_review_task(
    config: ReviewConfig,
    provider: ProviderConfig,
    replicate: int,
    output_dir: Path,
    frozen: FrozenInputs,
    static: dict[str, Any],
    api_key: str,
    stop_event: threading.Event,
) -> dict[str, Any]:
    task_started = time.monotonic()
    if stop_event.is_set():
        return {
            "provider": provider.provider_id,
            "replicate": replicate,
            "status": "skipped_fail_fast",
            "output_dir": str(output_dir),
            "elapsed_seconds": 0.0,
            "error": "not started because an earlier task failed and fail_fast=true",
        }

    existing = inspect_existing_task(output_dir)
    if existing == "valid" and config.existing_policy == "resume":
        manifest, error = validate_existing_review(
            config,
            provider,
            replicate,
            output_dir,
            frozen,
            static,
        )
        if manifest is None:
            return {
                "provider": provider.provider_id,
                "replicate": replicate,
                "status": "blocked_existing",
                "output_dir": str(output_dir),
                "elapsed_seconds": 0.0,
                "error": error,
            }
        return {
            "provider": provider.provider_id,
            "replicate": replicate,
            "status": "valid",
            "disposition": "skipped_existing_valid",
            "output_dir": str(output_dir),
            "elapsed_seconds": 0.0,
            "scores": manifest.get("scores"),
        }
    if output_dir.exists():
        return {
            "provider": provider.provider_id,
            "replicate": replicate,
            "status": "blocked_existing",
            "output_dir": str(output_dir),
            "elapsed_seconds": 0.0,
            "error": "review directory already exists and will not be overwritten",
        }

    output_dir.mkdir(parents=True, exist_ok=False)
    inputs_dir = output_dir / "inputs"
    attempts_dir = output_dir / "attempts"
    schema_dir = output_dir / "schema"
    inputs_dir.mkdir()
    attempts_dir.mkdir()
    schema_dir.mkdir()

    manuscript = frozen.manuscript.read_text(encoding="utf-8")
    system_prompt = frozen.system_prompt.read_text(encoding="utf-8")
    user_template = frozen.user_template.read_text(encoding="utf-8")
    user_prompt = user_template.replace(config.manuscript_placeholder, manuscript)
    local_schema = load_json_file_strict(frozen.local_schema, "frozen local schema")
    gemini_schema = load_json_file_strict(
        frozen.gemini_provider_schema,
        "frozen Gemini provider schema",
    )
    request_body, headers = build_request(
        provider,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        gemini_schema=gemini_schema,
    )
    if provider.adapter in {
        "deepseek_chat_completions",
        "glm_chat_completions",
    } | OPENAI_RESPONSE_ADAPTERS:
        headers["Authorization"] = f"Bearer {api_key}"
    elif provider.adapter in GEMINI_SCHEMA_ADAPTERS:
        headers["x-goog-api-key"] = api_key
    else:
        headers["x-api-key"] = api_key

    shutil.copyfile(frozen.manuscript, inputs_dir / "manuscript.txt")
    atomic_write_text(inputs_dir / "system.txt", system_prompt)
    atomic_write_text(inputs_dir / "user_template.txt", user_template)
    atomic_write_text(inputs_dir / "user.txt", user_prompt)
    write_json(inputs_dir / "request.sanitized.json", request_body)
    shutil.copyfile(frozen.local_schema, schema_dir / config.local_schema.name)
    if provider.adapter in (
        GEMINI_SCHEMA_ADAPTERS | OPENAI_RESPONSE_ADAPTERS | CLAUDE_MESSAGE_ADAPTERS
    ):
        shutil.copyfile(
            frozen.gemini_provider_schema,
            schema_dir / config.gemini_provider_schema.name,
        )

    manifest: dict[str, Any] = {
        "status": "running",
        "experiment": config.experiment_id,
        "variant_id": config.variant_id,
        "provider": provider.provider_id,
        "adapter": provider.adapter,
        "replicate": replicate,
        "started_at_utc": utc_now(),
        "input": {
            "mode": "text extracted exclusively from compiled PDF; no TeX source sent",
            "pdf_path": str(config.pdf),
            "pdf_sha256": static["pdf_sha256"],
            "manuscript_sha256": sha256_file(frozen.manuscript),
            "manuscript_bytes": frozen.manuscript.stat().st_size,
            "shared_manuscript_path": str(frozen.manuscript),
        },
        "prompt": {
            "system_sha256": static["system_prompt_sha256"],
            "user_template_sha256": static["user_template_sha256"],
            "review_template_sha256": static["review_template_sha256"],
        },
        "schema": {
            "local_sha256": static["local_schema_sha256"],
            "provider_sha256": (
                static["gemini_provider_schema_sha256"]
                if provider.adapter in (
                    GEMINI_SCHEMA_ADAPTERS
                    | OPENAI_RESPONSE_ADAPTERS
                    | CLAUDE_MESSAGE_ADAPTERS
                )
                else None
            ),
            "gemini_provider_sha256": (
                static["gemini_provider_schema_sha256"]
                if provider.provider_id == "gemini"
                else None
            ),
            "validator": f"jsonschema {importlib.metadata.version('jsonschema')}",
        },
        "request": {
            "endpoint": provider.api_url,
            "model": provider.model,
            "max_output_tokens": provider.max_output_tokens,
            "request_options": provider.request,
            "request_body_sha256": sha256_file(inputs_dir / "request.sanitized.json"),
        },
        "runtime": {
            "python": sys.version,
            "platform": platform.platform(),
            "requests": requests.__version__,
            "harness_sha256": sha256_file(Path(__file__).resolve()),
        },
        "attempts": [],
    }
    write_json(output_dir / "manifest.json", manifest)

    session = requests.Session()
    try:
        for generation in range(1, config.generation_attempts + 1):
            generation_dir = attempts_dir / f"generation-{generation:03d}"
            generation_dir.mkdir()
            response: requests.Response | None = None
            terminal_nonretriable = False

            for transport_attempt in range(1, config.transport_attempts + 1):
                started = time.monotonic()
                attempt_record: dict[str, Any] = {
                    "generation": generation,
                    "transport_attempt": transport_attempt,
                    "started_at_utc": utc_now(),
                }
                try:
                    response = session.post(
                        provider.api_url,
                        headers=headers,
                        json=request_body,
                        timeout=(config.connect_timeout_seconds, config.read_timeout_seconds),
                        allow_redirects=False,
                    )
                    attempt_record.update(
                        {
                            "ended_at_utc": utc_now(),
                            "elapsed_seconds": round(time.monotonic() - started, 3),
                            "http_status": response.status_code,
                            "response_headers": {
                                key: value.replace(api_key, "<REDACTED_API_KEY>")
                                for key, value in response.headers.items()
                                if key.lower()
                                in {"date", "x-request-id", "request-id", "retry-after"}
                            },
                        }
                    )
                except requests.RequestException as exc:
                    response = None
                    attempt_record.update(
                        {
                            "ended_at_utc": utc_now(),
                            "elapsed_seconds": round(time.monotonic() - started, 3),
                            "transport_error": (
                                f"{type(exc).__name__}: {exc}"
                            ).replace(api_key, "<REDACTED_API_KEY>"),
                        }
                    )
                    manifest["attempts"].append(attempt_record)
                    write_json(output_dir / "manifest.json", manifest)
                    if transport_attempt < config.transport_attempts:
                        time.sleep(retry_delay(config, transport_attempt, None))
                    continue

                manifest["attempts"].append(attempt_record)
                write_json(output_dir / "manifest.json", manifest)
                if response.status_code == 200:
                    break
                atomic_write_text(
                    generation_dir / f"http-error-{transport_attempt:03d}.txt",
                    response.text.replace(api_key, "<REDACTED_API_KEY>"),
                )
                if response.status_code not in config.retriable_http_statuses:
                    terminal_nonretriable = True
                    break
                if transport_attempt < config.transport_attempts:
                    time.sleep(retry_delay(config, transport_attempt, response))

            if terminal_nonretriable:
                manifest["status"] = "failed_non_retriable_http"
                manifest["ended_at_utc"] = utc_now()
                write_json(output_dir / "manifest.json", manifest)
                break
            if response is None or response.status_code != 200:
                write_json(
                    generation_dir / "validation.json",
                    {"valid": False, "errors": ["transport or retriable HTTP attempts exhausted"]},
                )
                continue

            try:
                provider_data = response.json()
            except requests.JSONDecodeError as exc:
                atomic_write_text(
                    generation_dir / "provider-response.txt",
                    response.text.replace(api_key, "<REDACTED_API_KEY>"),
                )
                write_json(
                    generation_dir / "validation.json",
                    {"valid": False, "errors": [f"provider_json: {exc}"]},
                )
                continue
            if not isinstance(provider_data, dict):
                write_json(
                    generation_dir / "validation.json",
                    {"valid": False, "errors": ["provider response root is not an object"]},
                )
                continue

            provider_data = redact_exact_secret(provider_data, api_key)

            sanitized_response, redactions = sanitize_provider_response(provider_data)
            write_json(generation_dir / "provider-response.sanitized.json", sanitized_response)
            write_json(generation_dir / "response-redactions.json", redactions)
            content, response_metadata, provider_errors = extract_provider_content(
                provider,
                provider_data,
            )
            if provider_errors or content is None:
                write_json(
                    generation_dir / "validation.json",
                    {"valid": False, "errors": provider_errors},
                )
                manifest["status"] = (
                    "failed_protocol_token_limit"
                    if any("output-token limit" in error for error in provider_errors)
                    else "failed_provider_protocol"
                )
                manifest["ended_at_utc"] = utc_now()
                write_json(output_dir / "manifest.json", manifest)
                break

            atomic_write_text(generation_dir / "review.raw.json", content)
            parsed, validation_errors = parse_and_validate(content, local_schema)
            validation = {
                "valid": not validation_errors,
                "errors": validation_errors,
                "content_sha256": sha256_bytes(content.encode("utf-8")),
                "content_characters": len(content),
                "content_words_whitespace": len(content.split()),
            }
            write_json(generation_dir / "validation.json", validation)
            if validation_errors or parsed is None:
                continue

            result_dir = output_dir / "result"
            result_dir.mkdir()
            atomic_write_text(result_dir / "review.raw.json", content)
            write_json(result_dir / "review.json", parsed)
            response_metadata["selected_generation"] = generation
            response_metadata["response_redactions"] = redactions
            write_json(result_dir / "response-metadata.json", response_metadata)
            scores = {field: parsed[field] for field in SCORE_FIELDS}
            manifest["status"] = "valid"
            manifest["ended_at_utc"] = utc_now()
            manifest["selected_generation"] = generation
            manifest["scores"] = scores
            write_json(output_dir / "manifest.json", manifest)
            return {
                "provider": provider.provider_id,
                "replicate": replicate,
                "status": "valid",
                "disposition": "generated",
                "output_dir": str(output_dir),
                "elapsed_seconds": round(time.monotonic() - task_started, 3),
                "scores": scores,
            }

        if manifest.get("status") == "running":
            manifest["status"] = "invalid_no_score"
            manifest["ended_at_utc"] = utc_now()
            write_json(output_dir / "manifest.json", manifest)
        result = {
            "provider": provider.provider_id,
            "replicate": replicate,
            "status": manifest["status"],
            "output_dir": str(output_dir),
            "elapsed_seconds": round(time.monotonic() - task_started, 3),
            "error": "no schema-valid review was produced",
        }
        if config.fail_fast:
            stop_event.set()
        return result
    except Exception as exc:  # Preserve a per-review failure artifact before returning to scheduler.
        manifest["status"] = "failed_exception"
        manifest["ended_at_utc"] = utc_now()
        manifest["error"] = f"{type(exc).__name__}: {exc}".replace(
            api_key,
            "<REDACTED_API_KEY>",
        )
        write_json(output_dir / "manifest.json", manifest)
        if config.fail_fast:
            stop_event.set()
        return {
            "provider": provider.provider_id,
            "replicate": replicate,
            "status": "failed_exception",
            "output_dir": str(output_dir),
            "elapsed_seconds": round(time.monotonic() - task_started, 3),
            "error": manifest["error"],
        }
    finally:
        session.close()


def summarize_results(config: ReviewConfig, results: list[dict[str, Any]]) -> dict[str, Any]:
    by_provider: dict[str, Any] = {}
    for provider in enabled_providers(config):
        provider_results = sorted(
            (item for item in results if item["provider"] == provider.provider_id),
            key=lambda item: item["replicate"],
        )
        status_counts: dict[str, int] = {}
        scores: dict[str, list[int]] = {field: [] for field in SCORE_FIELDS}
        for item in provider_results:
            status = str(item["status"])
            status_counts[status] = status_counts.get(status, 0) + 1
            values = item.get("scores")
            if isinstance(values, dict):
                for field in SCORE_FIELDS:
                    value = values.get(field)
                    if type(value) is int:
                        scores[field].append(value)
        by_provider[provider.provider_id] = {
            "planned": provider.replicates,
            "status_counts": status_counts,
            "scores": scores,
        }
    valid = sum(1 for item in results if item["status"] == "valid")
    return {
        "experiment": config.experiment_id,
        "variant_id": config.variant_id,
        "generated_at_utc": utc_now(),
        "planned": len(planned_tasks(config)),
        "valid": valid,
        "not_valid": len(results) - valid,
        "providers": by_provider,
        "tasks": sorted(results, key=lambda item: (item["provider"], item["replicate"])),
    }


def write_summary_files(config: ReviewConfig, results: list[dict[str, Any]]) -> dict[str, Any]:
    summary = summarize_results(config, results)
    write_json(config.output_root / "summary.json", summary)
    csv_path = config.output_root / "summary.csv"
    temporary = csv_path.with_name(f".{csv_path.name}.tmp-{os.getpid()}")
    with temporary.open("w", newline="", encoding="utf-8") as handle:
        fieldnames = [
            "provider",
            "replicate",
            "status",
            "disposition",
            *SCORE_FIELDS,
            "elapsed_seconds",
            "output_dir",
            "error",
        ]
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for item in sorted(results, key=lambda value: (value["provider"], value["replicate"])):
            row = {
                "provider": item["provider"],
                "replicate": item["replicate"],
                "status": item["status"],
                "disposition": item.get("disposition", ""),
                "elapsed_seconds": item.get("elapsed_seconds", ""),
                "output_dir": item.get("output_dir", ""),
                "error": item.get("error", ""),
            }
            score_values = item.get("scores")
            for field in SCORE_FIELDS:
                row[field] = score_values.get(field, "") if isinstance(score_values, dict) else ""
            writer.writerow(row)
    os.chmod(temporary, 0o600)
    os.replace(temporary, csv_path)
    return summary


def status_results(config: ReviewConfig) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for provider, replicate, path in planned_tasks(config):
        state = inspect_existing_task(path)
        item: dict[str, Any] = {
            "provider": provider.provider_id,
            "replicate": replicate,
            "status": "missing" if state == "missing" else state,
            "output_dir": str(path),
        }
        manifest_path = path / "manifest.json"
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(manifest, dict):
                    item["status"] = "existing_incomplete"
                    item["error"] = "manifest root is not a JSON object"
                else:
                    item["status"] = manifest.get("status", "existing_incomplete")
                    if isinstance(manifest.get("scores"), dict):
                        item["scores"] = manifest["scores"]
            except (OSError, json.JSONDecodeError) as exc:
                item["error"] = f"cannot read manifest: {exc}"
        results.append(item)
    return results


def export_review_texts(
    config: ReviewConfig,
    *,
    template_path: Path,
    schema_path: Path,
) -> list[Path]:
    if not config.output_root.is_dir():
        raise ConfigError(f"output root does not exist: {config.output_root}")
    try:
        template = template_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read review text template {template_path}: {exc}") from exc
    review_template_sections(template)
    local_schema = load_json_file_strict(schema_path, "review text export schema")

    exported: list[Path] = []
    for provider, replicate, task_dir in planned_tasks(config):
        if inspect_existing_task(task_dir) != "valid":
            continue
        result_path = task_dir / "result" / "review.json"
        if not result_path.is_file():
            raise ConfigError(f"valid review is missing result/review.json: {task_dir}")
        parsed, errors = parse_and_validate(
            result_path.read_text(encoding="utf-8"),
            local_schema,
        )
        if errors or parsed is None:
            raise ConfigError(
                f"cannot export schema-invalid review {result_path}: {'; '.join(errors)}"
            )
        destination = review_text_path(config, provider, replicate)
        atomic_write_text(destination, render_review_text(template, parsed))
        exported.append(destination)
    return exported


def make_run_manifest(
    config: ReviewConfig,
    static: dict[str, Any],
    extraction: dict[str, Any],
    *,
    status: str,
) -> dict[str, Any]:
    return {
        "status": status,
        "experiment": config.experiment_id,
        "variant_id": config.variant_id,
        "started_at_utc": utc_now(),
        "config": {
            "source_path": str(config.config_path),
            "source_sha256": sha256_bytes(config.config_bytes),
            "resolved_sanitized_sha256": sha256_file(
                config.output_root / "resolved-config.sanitized.json"
            ),
        },
        "input": {
            "pdf_path": str(config.pdf),
            "pdf_sha256": static["pdf_sha256"],
            "pdf_bytes": static["pdf_bytes"],
            **extraction,
        },
        "artifacts": {
            key: value
            for key, value in static.items()
            if key not in {"pdf_sha256", "pdf_bytes"}
        },
        "execution": {
            "global_concurrency": config.global_concurrency,
            "fail_fast": config.fail_fast,
            "existing_policy": config.existing_policy,
            "generation_attempts": config.generation_attempts,
            "transport_attempts": config.transport_attempts,
            "timeouts_seconds": {
                "connect": config.connect_timeout_seconds,
                "read": config.read_timeout_seconds,
            },
        },
        "providers": [
            {
                "id": provider.provider_id,
                "adapter": provider.adapter,
                "endpoint": provider.api_url,
                "model": provider.model,
                "replicates": provider.replicates,
                "concurrency": provider.concurrency,
                "output_subdir": provider.output_subdir,
                "max_output_tokens": provider.max_output_tokens,
            }
            for provider in enabled_providers(config)
        ],
        "tasks": [],
        "runtime": {
            "python": sys.version,
            "platform": platform.platform(),
            "harness_sha256": sha256_file(Path(__file__).resolve()),
        },
    }


def command_validate(config: ReviewConfig) -> int:
    static = validate_static_files(config)
    print(json.dumps(plan_payload(config, static, None), ensure_ascii=False, indent=2))
    print("configuration valid; no PDF extraction or API call was made", file=sys.stderr)
    return 0


def snapshot_pdf(config: ReviewConfig, destination: Path, expected_sha256: str) -> None:
    shutil.copyfile(config.pdf, destination)
    os.chmod(destination, 0o600)
    actual = sha256_file(destination)
    if actual != expected_sha256:
        raise ConfigError(
            "document PDF changed while the run was being prepared; "
            f"validated {expected_sha256}, snapshotted {actual}"
        )


def command_preflight(config: ReviewConfig) -> int:
    static = validate_static_files(config)
    check_output_policy(config, for_run=True)
    with tempfile.TemporaryDirectory(prefix="ai-review-preflight-") as temporary:
        temporary_root = Path(temporary)
        pdf_snapshot = temporary_root / "input.pdf"
        manuscript_path = temporary_root / "manuscript.txt"
        snapshot_pdf(config, pdf_snapshot, static["pdf_sha256"])
        extraction = extract_pdf(config, manuscript_path, pdf_source=pdf_snapshot)
        hashes_updated = record_preflight_hashes(
            config,
            pdf_sha256=static["pdf_sha256"],
            manuscript_sha256=extraction["manuscript_sha256"],
        )
        print(json.dumps(plan_payload(config, static, extraction), ensure_ascii=False, indent=2))
    hash_status = "written to" if hashes_updated else "already matched"
    print(
        f"preflight passed; hashes {hash_status} {config.config_path}; no API call was made",
        file=sys.stderr,
    )
    return 0


def freeze_file(source: Path, destination: Path, expected_sha256: str, label: str) -> None:
    if destination.exists():
        actual = sha256_file(destination)
        if actual != expected_sha256:
            raise ConfigError(
                f"resume {label} differs from the frozen run input: "
                f"expected {expected_sha256}, got {actual}"
            )
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    os.chmod(destination, 0o600)
    actual = sha256_file(destination)
    if actual != expected_sha256:
        raise ConfigError(f"failed to freeze {label}: source changed during snapshot")


def prepare_output_root(
    config: ReviewConfig,
    static: dict[str, Any],
    source_manuscript: Path,
    extraction: dict[str, Any],
) -> tuple[FrozenInputs, dict[str, Any]]:
    if config.existing_policy == "error":
        config.output_root.mkdir(parents=True, exist_ok=False)
    else:
        config.output_root.mkdir(parents=True, exist_ok=True)

    resolved_config_path = config.output_root / "resolved-config.sanitized.json"
    resolved_bytes = (
        json.dumps(sanitized_config(config), ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    ).encode("utf-8")
    if resolved_config_path.exists() and resolved_config_path.read_bytes() != resolved_bytes:
        try:
            existing_resolved = json.loads(resolved_config_path.read_text(encoding="utf-8"))
            current_resolved = json.loads(resolved_bytes)
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"cannot compare existing resolved configuration: {exc}") from exc
        if not isinstance(existing_resolved, dict) or not isinstance(current_resolved, dict):
            raise ConfigError("resolved configuration root must be a JSON object")
        # `existing_policy` is an execution/recovery switch, not an experimental
        # input.  It is therefore the one field allowed to change from `error`
        # on a fresh run to `resume` after an interruption.
        existing_resolved.get("output", {}).pop("existing_policy", None)
        current_resolved.get("output", {}).pop("existing_policy", None)
        if existing_resolved != current_resolved:
            raise ConfigError(
                "resume configuration differs from existing resolved-config.sanitized.json; "
                "choose a new output root"
            )
    if not resolved_config_path.exists():
        atomic_write_bytes(resolved_config_path, resolved_bytes)

    frozen = FrozenInputs(
        manuscript=config.output_root / "inputs" / "manuscript.txt",
        system_prompt=config.output_root / "inputs" / "system.txt",
        user_template=config.output_root / "inputs" / "user_template.txt",
        review_template=config.output_root / "inputs" / "review_template.txt",
        local_schema=config.output_root / "schema" / "local.schema.json",
        gemini_provider_schema=config.output_root / "schema" / "gemini-provider.schema.json",
    )
    freeze_file(
        source_manuscript,
        frozen.manuscript,
        extraction["manuscript_sha256"],
        "manuscript text",
    )
    freeze_file(
        config.system_prompt,
        frozen.system_prompt,
        static["system_prompt_sha256"],
        "system prompt",
    )
    freeze_file(
        config.user_template,
        frozen.user_template,
        static["user_template_sha256"],
        "user template",
    )
    freeze_file(
        config.review_template,
        frozen.review_template,
        static["review_template_sha256"],
        "review template",
    )
    freeze_file(
        config.local_schema,
        frozen.local_schema,
        static["local_schema_sha256"],
        "local schema",
    )
    freeze_file(
        config.gemini_provider_schema,
        frozen.gemini_provider_schema,
        static["gemini_provider_schema_sha256"],
        "Gemini provider schema",
    )

    manifest_path = config.output_root / "run-manifest.json"
    if manifest_path.exists() and config.existing_policy == "resume":
        try:
            run_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"cannot resume malformed run manifest: {exc}") from exc
        if not isinstance(run_manifest, dict):
            raise ConfigError("cannot resume: run manifest root is not a JSON object")
        run_manifest["status"] = "running"
        run_manifest["resumed_at_utc"] = utc_now()
        run_manifest["tasks"] = []
    else:
        run_manifest = make_run_manifest(config, static, extraction, status="running")
    write_json(manifest_path, run_manifest)
    return frozen, run_manifest


def acquire_run_lock(output_root: Path) -> tuple[int, Path]:
    lock_path = output_root.parent / f".{output_root.name}.ai-review.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise ConfigError(
            f"another runner may be using this output root (lock exists: {lock_path}); "
            "remove a stale lock only after confirming no run is active"
        ) from exc
    payload = {
        "pid": os.getpid(),
        "hostname": platform.node(),
        "started_at_utc": utc_now(),
        "output_root": str(output_root),
    }
    os.write(descriptor, (json.dumps(payload) + "\n").encode("utf-8"))
    os.fsync(descriptor)
    return descriptor, lock_path


def release_run_lock(descriptor: int, lock_path: Path) -> None:
    try:
        os.close(descriptor)
    finally:
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass


def execute_run(
    config: ReviewConfig,
    static: dict[str, Any],
    api_keys: dict[str, str],
    *,
    acknowledged: bool,
) -> int:
    """Execute a prevalidated batch while the caller holds the run lock."""
    with tempfile.TemporaryDirectory(prefix="ai-review-run-") as temporary:
        temporary_root = Path(temporary)
        pdf_snapshot = temporary_root / "input.pdf"
        temporary_manuscript = temporary_root / "manuscript.txt"
        snapshot_pdf(config, pdf_snapshot, static["pdf_sha256"])
        extraction = extract_pdf(
            config,
            temporary_manuscript,
            pdf_source=pdf_snapshot,
        )
        frozen_inputs, run_manifest = prepare_output_root(
            config,
            static,
            temporary_manuscript,
            extraction,
        )
        run_manifest.setdefault("execution_events", []).append(
            {
                "started_at_utc": utc_now(),
                "config_source_sha256": sha256_bytes(config.config_bytes),
                "existing_policy": config.existing_policy,
                "third_party_upload_acknowledged": acknowledged,
            }
        )
        write_json(config.output_root / "run-manifest.json", run_manifest)

    tasks = planned_tasks(config)
    provider_semaphores = {
        provider.provider_id: threading.BoundedSemaphore(provider.concurrency)
        for provider in enabled_providers(config)
    }
    global_semaphore = threading.BoundedSemaphore(config.global_concurrency)
    stop_event = threading.Event()
    results: list[dict[str, Any]] = []

    def guarded_task(provider: ProviderConfig, replicate: int, output_dir: Path) -> dict[str, Any]:
        semaphore = provider_semaphores[provider.provider_id]
        with semaphore:
            with global_semaphore:
                return run_review_task(
                    config,
                    provider,
                    replicate,
                    output_dir,
                    frozen_inputs,
                    static,
                    api_keys[provider.provider_id],
                    stop_event,
                )

    futures: dict[Future[dict[str, Any]], tuple[str, int]] = {}
    worker_count = min(
        len(tasks),
        sum(provider.concurrency for provider in enabled_providers(config)),
    )
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        for provider, replicate, output_dir in tasks:
            future = executor.submit(guarded_task, provider, replicate, output_dir)
            futures[future] = (provider.provider_id, replicate)
        for future in as_completed(futures):
            provider_id, replicate = futures[future]
            try:
                result = future.result()
            except Exception as exc:  # Defensive scheduler boundary.
                error_text = f"{type(exc).__name__}: {exc}"
                for secret in api_keys.values():
                    error_text = error_text.replace(secret, "<REDACTED_API_KEY>")
                result = {
                    "provider": provider_id,
                    "replicate": replicate,
                    "status": "failed_scheduler_exception",
                    "error": error_text,
                }
                if config.fail_fast:
                    stop_event.set()
            results.append(result)
            run_manifest["tasks"] = sorted(
                results,
                key=lambda item: (item["provider"], item["replicate"]),
            )
            write_json(config.output_root / "run-manifest.json", run_manifest)
            print(
                json.dumps(
                    {
                        "provider": result["provider"],
                        "replicate": result["replicate"],
                        "status": result["status"],
                    }
                ),
                flush=True,
            )

    summary = write_summary_files(config, results)
    try:
        text_review_paths = export_review_texts(
            config,
            template_path=frozen_inputs.review_template,
            schema_path=frozen_inputs.local_schema,
        )
    except (ConfigError, OSError) as exc:
        run_manifest["status"] = "complete_with_export_failure"
        run_manifest["ended_at_utc"] = utc_now()
        run_manifest["text_review_export_error"] = str(exc)
        write_json(config.output_root / "run-manifest.json", run_manifest)
        raise ConfigError(f"reviews completed but text export failed: {exc}") from exc

    text_review_summary = {
        "directory": str(config.output_root / TEXT_REVIEWS_DIRNAME),
        "exported": len(text_review_paths),
    }
    summary["text_reviews"] = text_review_summary
    write_json(config.output_root / "summary.json", summary)
    run_manifest["status"] = "complete" if summary["not_valid"] == 0 else "complete_with_failures"
    run_manifest["ended_at_utc"] = utc_now()
    run_manifest["summary"] = {
        "planned": summary["planned"],
        "valid": summary["valid"],
        "not_valid": summary["not_valid"],
    }
    run_manifest["text_reviews"] = text_review_summary
    write_json(config.output_root / "run-manifest.json", run_manifest)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["not_valid"] == 0 else 1


def command_run(config: ReviewConfig, *, acknowledged: bool) -> int:
    if config.require_upload_acknowledgement and not acknowledged:
        raise ConfigError(
            "run requires --acknowledge-third-party-upload because the extracted manuscript "
            "will be sent to external providers"
        )
    static = validate_static_files(config)
    has_external_provider = any(
        provider.enabled and not endpoint_is_localhost(provider.api_url)
        for provider in config.providers
    )
    if has_external_provider and (
        config.expected_pdf_sha256 is None or config.expected_text_sha256 is None
    ):
        raise ConfigError(
            "external API execution requires document.expected_pdf_sha256 and "
            "extractor.expected_text_sha256; run preflight to record both hashes, then retry"
        )
    api_keys = read_api_keys(config)
    check_output_policy(config, for_run=True)
    descriptor, lock_path = acquire_run_lock(config.output_root)
    try:
        return execute_run(config, static, api_keys, acknowledged=acknowledged)
    finally:
        release_run_lock(descriptor, lock_path)


def command_status(config: ReviewConfig) -> int:
    results = status_results(config)
    summary = summarize_results(config, results)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def command_export_text(config: ReviewConfig, *, template_override: Path | None) -> int:
    if not config.output_root.is_dir():
        raise ConfigError(f"output root does not exist: {config.output_root}")

    frozen_template = config.output_root / "inputs" / "review_template.txt"
    frozen_schema = config.output_root / "schema" / "local.schema.json"
    if template_override is not None:
        template_path = template_override.expanduser()
        if not template_path.is_absolute():
            template_path = (Path.cwd() / template_path).resolve()
    else:
        template_path = frozen_template if frozen_template.is_file() else config.review_template
    schema_path = frozen_schema if frozen_schema.is_file() else config.local_schema

    descriptor, lock_path = acquire_run_lock(config.output_root)
    try:
        exported = export_review_texts(
            config,
            template_path=template_path,
            schema_path=schema_path,
        )
    finally:
        release_run_lock(descriptor, lock_path)

    payload = {
        "output_directory": str(config.output_root / TEXT_REVIEWS_DIRNAME),
        "exported": len(exported),
        "template": str(template_path),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print("text reviews exported locally; no API call was made", file=sys.stderr)
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run reproducible PDF-only AI-review batches from a TOML configuration."
    )
    parser.add_argument("--config", type=Path, required=True, help="path to versioned TOML config")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("validate", help="validate config and static inputs; no extraction/network")
    subparsers.add_parser(
        "preflight",
        help="extract, verify, and record input hashes; no provider API calls",
    )
    run_parser = subparsers.add_parser("run", help="execute configured provider calls")
    run_parser.add_argument(
        "--acknowledge-third-party-upload",
        action="store_true",
        help="confirm authorization to upload the extracted manuscript",
    )
    subparsers.add_parser("status", help="summarize existing review manifests; no network")
    export_parser = subparsers.add_parser(
        "export-text",
        help="render valid review JSON files as text forms; no network",
    )
    export_parser.add_argument(
        "--template",
        type=Path,
        help="optional review-template.txt override (relative to the current directory)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        config = load_config(args.config)
        if args.command == "validate":
            return command_validate(config)
        if args.command == "preflight":
            return command_preflight(config)
        if args.command == "run":
            return command_run(
                config,
                acknowledged=args.acknowledge_third_party_upload,
            )
        if args.command == "status":
            return command_status(config)
        if args.command == "export-text":
            return command_export_text(config, template_override=args.template)
        raise RuntimeError(f"unhandled command: {args.command}")
    except (ConfigError, OSError, subprocess.SubprocessError) as exc:
        print(f"ai-review runner error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
