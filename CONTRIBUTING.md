# Contributing

Contributions are welcome through issues and pull requests.

## Development setup

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
python3 -m unittest discover -s tests -v
```

## Pull requests

- Keep provider-specific behavior isolated and preserve the PDF-only input
  contract.
- Add local fixture tests for protocol or scheduler changes.
- Never retry or select outputs based on review scores.
- Preserve strict schema validation, provenance hashes, and secret redaction.
- Update the example configuration and README when adding settings.

## Sensitive material

Do not submit API keys, unpublished manuscripts, extracted paper text,
confidential reviews, or generated run directories. If a security issue could
expose credentials or manuscripts, report it privately as described in
[SECURITY.md](SECURITY.md).
