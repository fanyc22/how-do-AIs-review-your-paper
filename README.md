# How Do AIs Review Your Paper?

[![Tests](https://github.com/fanyc22/how-do-AIs-review-your-paper/actions/workflows/test.yml/badge.svg)](https://github.com/fanyc22/how-do-AIs-review-your-paper/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A reproducible, configuration-driven harness for studying how AI reviewers
evaluate a compiled research paper. It extracts text from a PDF once, freezes
the exact input, sends identical review prompts to DeepSeek, Gemini, OpenAI,
Claude, and/or GLM,
validates structured responses, and preserves an auditable manifest for every
replicate.

This project is intended for reviewer-behavior experiments and manuscript
self-critique. AI reviews are noisy model outputs, not peer-review decisions,
paper validation, or estimates of acceptance probability.

## What it provides

- PDF-only review input: LaTeX comments, TODOs, and source metadata are not sent.
- TOML configuration for PDF/tool paths, prompts, schemas, API endpoints,
  models, key files, replicate counts, concurrency, retries, timeouts, and
  output paths.
- Independent DeepSeek/GLM chat-completions, Gemini interactions, OpenAI
  Responses, and Claude Messages adapters, plus native-protocol Poixe relay
  adapters for Gemini, OpenAI, and Claude.
- One ephemeral frozen PDF snapshot and one `pdftotext` extraction shared by
  all calls; the snapshot is deleted after preparation.
- Global and per-provider concurrency limits.
- Strict JSON parsing and Draft 2020-12 schema validation.
- Transport/schema retries without score-based regeneration.
- Recursive removal of provider reasoning/thought fields and API-key redaction.
- Run locks, conservative resume behavior, SHA-256 provenance, per-attempt
  artifacts, and JSON/CSV summaries.
- Automatic conversion of valid review JSON into filled review forms, with
  every `.txt` review collected in one directory.
- Local fixture tests that never contact a real AI provider.

```text
compiled PDF
    -> snapshot + SHA-256
    -> pdftotext -raw
    -> frozen manuscript text
    -> bounded multi-provider scheduler
    -> strict schema validation
    -> manifests + review JSON + summary.json/.csv
    -> filled review forms in reviews-txt/
```

## Requirements

- Python 3.11 or newer
- Poppler utilities: `pdftotext` and `pdfinfo`
- API credentials for any provider you enable

On Ubuntu/Debian:

```bash
sudo apt-get install poppler-utils python3-venv
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
```

## Quick start

1. Copy the example configuration:

   ```bash
   cp configs/review.example.toml configs/review.toml
   ```

2. Edit `configs/review.toml`:

   - set `document.pdf` to your compiled PDF;
   - set the `pdftotext` and `pdfinfo` executable paths;
   - enable the providers you want;
   - set each API endpoint, model, key-file path, replicate count, and
     concurrency;
   - choose a new `output.root` for the experiment.

3. Put API keys in local files, never in TOML:

   ```bash
   mkdir -p secrets
   chmod 700 secrets
   install -m 600 /dev/null secrets/deepseek.key
   install -m 600 /dev/null secrets/gemini.key
   install -m 600 /dev/null secrets/openai.key
   install -m 600 /dev/null secrets/claude.key
   install -m 600 /dev/null secrets/glm.key
   ${EDITOR:-vi} secrets/deepseek.key
   ${EDITOR:-vi} secrets/gemini.key
   ${EDITOR:-vi} secrets/openai.key
   ${EDITOR:-vi} secrets/claude.key
   ${EDITOR:-vi} secrets/glm.key
   ```

4. Validate the configuration without extracting or uploading the paper:

   ```bash
   python3 scripts/run_ai_reviews.py --config configs/review.toml validate
   ```

5. Run the local-only preflight. It snapshots the PDF, extracts it once, prints
   the actual PDF and text SHA-256 values, and atomically records both values in
   the TOML configuration:

   ```bash
   python3 scripts/run_ai_reviews.py --config configs/review.toml preflight
   ```

6. Review the recorded `document.expected_pdf_sha256` and
   `extractor.expected_text_sha256` values, then explicitly start the upload:

   ```bash
   python3 scripts/run_ai_reviews.py \
     --config configs/review.toml \
     run --acknowledge-third-party-upload
   ```

7. Inspect progress or completed scores locally:

   ```bash
   python3 scripts/run_ai_reviews.py --config configs/review.toml status
   ```

8. A successful run creates the filled forms automatically. To regenerate
   them from existing review JSON without calling a provider:

   ```bash
   python3 scripts/run_ai_reviews.py --config configs/review.toml export-text
   ```

   For an older run that froze a different reference template, pass the form
   explicitly with `export-text --template review-template.txt`.

Only `run` can contact a provider. `validate`, `preflight`, `status`, and
`export-text` are local-only.

## Web interface

The continuously running local web service supports drag-and-drop PDF upload,
per-job provider settings, live status, and structured rendering of every
generated `review.txt`. It uses the same preflight and review runner as the
CLI, but it does not load a `review.toml` file. Registration is open and uses
an email address plus password. Each account keeps its own enabled providers,
model names, API keys, replicate counts, and concurrency limits, which are
loaded automatically after sign-in. The **Account defaults** panel is always
available: users can edit provider APIs and keys and select **Save account
defaults** without choosing or uploading a PDF.

Gemini, GPT, and Claude each have their own **Use Poixe relay** checkbox. The
choice is stored independently for each provider; DeepSeek, GLM, and the
DeepSeek Meta reviewer are never rerouted by these controls. Each eligible
provider also keeps separate encrypted official and Poixe API keys, so changing
routes does not overwrite the other credential or the configured official API
endpoint. Poixe requests use its documented native protocols: [Google Gemini
Content](https://docs.poixe.com/cn/api-reference/text-api/google-gemini-content/overview),
[OpenAI Responses](https://docs.poixe.com/cn/api-reference/text-api/openai-responses/overview),
and [Anthropic Messages](https://docs.poixe.com/cn/api-reference/text-api/anthropic-messages/overview).
The default relay is Poixe's recommended `https://api.poixe.com` interface;
Poixe documents a 120-second CDN timeout for that interface in its [base URL
guide](https://docs.poixe.com/cn/api-reference/introduction/base-url).

After the individual reviews finish, the web results page displays a compact
HotCRP-style score matrix: each reviewer has a column, each scoring field has a
row, and the final columns show the mean and the complete score distribution.
These statistics are always computed locally from schema-valid `review.json`
files. Users can optionally enable the **DeepSeek Meta reviewer** in account
defaults. When enabled, the service uses that account's DeepSeek model,
endpoint, and encrypted API key to synthesize the reviews into an overall
summary, consensus, disagreements, recommendation, and confidence statement.
The external Meta call occurs only after the user enables it and confirms the
third-party upload consent for the job.

The numeric score colors and compact stacked distribution chart are adapted
from HotCRP's default [`sv1`–`sv9` score palette](https://github.com/kohler/hotcrp/blob/ce8eea0b8c51d74bf395fe6f644b62d12067cd2d/stylesheets/style.css#L5385-L5416)
and [`scorechart1_s1` renderer](https://github.com/kohler/hotcrp/blob/ce8eea0b8c51d74bf395fe6f644b62d12067cd2d/scripts/script.js#L15314-L15408).
Exact numeric values remain visible, and each chart has an accessible label
with exact bucket counts, so color is not the only encoding. See
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) for attribution.

When a job has produced review text, the results page exposes **Download all
reviews (.zip)**. The authenticated endpoint is
`GET /api/jobs/<job-id>/reviews.zip`; it includes every complete `.txt` file in
that job's `reviews-txt/` directory and no logs, configuration, or server paths.
A completed Meta review can be downloaded separately from the authenticated
`GET /api/jobs/<job-id>/meta-review.txt` endpoint.

Start it on the default local port (`8000`):

```bash
python3 scripts/run_review_web.py
```

Or choose a port explicitly:

```bash
python3 scripts/run_review_web.py \
  --port 4173
```

Then open `http://127.0.0.1:4173`. Uploaded PDFs, generated per-job
configurations, logs, and review artifacts are stored under the ignored
`.web/jobs/<user-id>/` directory with private filesystem permissions. Account
records and defaults are stored in `.web/accounts.sqlite3`. Passwords use
salted scrypt hashes. Saved API keys use AES-GCM encryption with a per-user key
that is itself encrypted by a password-derived key; API responses expose only
whether each official or Poixe key exists. During a review, only the key for
the route selected on that provider is copied to a private per-job temporary
file, is never written into generated TOML, and is deleted
when the job ends. If DeepSeek is used only as the Meta reviewer, its key has
the same temporary-file lifecycle.

Browser sessions use an HttpOnly, SameSite cookie and expire after seven days;
sessions are intentionally cleared when the service restarts, so users sign in
again while their account defaults remain available. The service remains
available for subsequent uploads until it is stopped. It binds to `127.0.0.1`
by default. If you expose it on another interface, place it behind an HTTPS
reverse proxy; the built-in server does not terminate TLS or send a `Secure`
cookie over its default plain-HTTP connection.

### Frontier reasoning defaults

The web form and example configuration use the following quality-first
defaults (verified on 2026-07-22). Model names remain editable in the browser
so a deployment can pin a different model when needed.

| Provider | Default model | Reasoning configuration |
|---|---|---|
| OpenAI GPT | `gpt-5.6-sol` | Responses API, `effort=max`, `mode=pro`, storage disabled |
| Claude | `claude-fable-5` | Messages API, adaptive thinking, `effort=max` |
| GLM | `glm-5.2` | Chat Completions, thinking enabled, `reasoning_effort=max` |

These defaults follow the official [OpenAI model guidance](https://developers.openai.com/api/docs/guides/latest-model),
[Claude release notes](https://platform.claude.com/docs/en/release-notes/overview)
and [adaptive-thinking guide](https://platform.claude.com/docs/en/build-with-claude/adaptive-thinking),
and the [GLM-5.2 migration guide](https://docs.z.ai/guides/overview/migrate-to-glm-new).
The three provider tables are optional in existing TOML files, so older
DeepSeek/Gemini-only configurations continue to validate unchanged.

## Configuration

The complete example is in
[`configs/review.example.toml`](configs/review.example.toml). Relative paths are
resolved from `project_root`; `project_root` itself is resolved relative to the
configuration file.

Important controls:

| Setting | Meaning |
|---|---|
| `document.pdf` | Compiled PDF to review |
| `extractor.program` | Exact `pdftotext` executable |
| `prompt.system` / `prompt.user_template` | Frozen reviewer prompt files |
| `prompt.review_template` | Form used to render every valid review JSON as text |
| `providers.*.api_url` | Full provider endpoint |
| `providers.*.api_key_file` | Local key file; contents are never persisted |
| `providers.*.replicates` | Number of independent reviews requested |
| `providers.*.concurrency` | Maximum in-flight calls for that provider |
| `execution.global_concurrency` | Maximum in-flight calls across providers |
| `output.root` | Isolated directory for the experiment |
| `output.existing_policy` | `error` for a new run; `resume` for missing tasks |

Replicate count and concurrency are intentionally separate. For example, five
replicates with concurrency two creates five reviews but never has more than
two calls to that provider in flight.

The bundled prompt is an HPCA-style architecture-paper reviewer used as a
concrete example. Replace the prompt and schemas together if your venue,
discipline, review form, or scoring scale differs. A prompt change defines a
new experimental condition and should receive a new baseline.

`prompt.review_template` is frozen and hashed, then used locally to render each
schema-valid JSON result as a filled review form. It is not appended to the API
request; reviewer behavior is controlled by `prompt.system`,
`prompt.user_template`, and the validation schemas. The bundled renderer
expects the reviewer_v1 section headings and answer markers used by
`review-template.txt`.

## Output layout

```text
<output.root>/
  run-manifest.json
  resolved-config.sanitized.json
  summary.json
  summary.csv
  reviews-txt/
    <provider>-<variant_id>-review-001.txt
    <provider>-<variant_id>-review-002.txt
  inputs/
    manuscript.txt
    system.txt
    user_template.txt
    review_template.txt
  schema/
  <provider output_subdir>/
    <variant_id>/
      review-001/
        manifest.json
        inputs/
        schema/
        attempts/
        result/
          review.json
          review.raw.json
          response-metadata.json
      review-002/
      ...
```

All generated `.txt` reviews are collected directly under `reviews-txt/`;
array-valued JSON fields are rendered as Markdown bullet lists. The output
also contains the full extracted manuscript and complete reviews. Treat the
entire directory as confidential even though credentials are excluded.

## Retry, concurrency, and resume semantics

- Retries are allowed for transport errors, configured transient HTTP status
  codes, malformed provider JSON, and schema-invalid review JSON.
- A result is never retried, discarded, or regenerated because its score is
  unfavorable.
- HTTP redirects are disabled so an endpoint cannot forward the manuscript to
  another host.
- Provider-returned model identifiers must exactly match the configured model.
- `existing_policy = "error"` refuses an existing output root.
- `existing_policy = "resume"` skips only identity-checked, schema-valid prior
  results and runs tasks whose directories do not yet exist. It refuses to
  overwrite an incomplete or failed review directory.
- A sibling `.NAME.ai-review.lock` prevents concurrent processes from using
  the same output root. Remove a stale lock only after confirming no run is
  active.

## Confidentiality and research ethics

`run` uploads the full extracted manuscript text to third-party services. Their
terms govern processing, logging, retention, deletion, and possible use of the
content. Uploading an unpublished submission may affect confidentiality,
intellectual property, double-blind review, or venue policy.

For non-local endpoints, the harness requires:

- `execution.require_upload_acknowledgement = true`;
- pinned PDF and extracted-text SHA-256 values; and
- the explicit `--acknowledge-third-party-upload` flag.

Use only papers you are authorized to upload. Do not present hypothetical,
fabricated, or counterfactual results as real scientific evidence. Do not use
this tool to impersonate an official program-committee review.

## Testing

The test suite uses temporary files, a fake `pdftotext`, and loopback HTTP
fixtures for both providers. It does not access external APIs.

```bash
python3 -m unittest discover -s tests -v
```

## Contributing

Issues and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md).
Please never attach unpublished manuscripts, API keys, or confidential review
artifacts to an issue.

## License

MIT. See [LICENSE](LICENSE).
