# Security policy

## Reporting a vulnerability

Please use GitHub's private vulnerability reporting feature for issues that
could expose API credentials, manuscript contents, provider responses, or
local filesystem data. Do not include real secrets or unpublished papers in a
report; use synthetic fixtures and redacted logs.

## Operational guidance

- Store credentials only in ignored key files with restrictive permissions.
- Treat extracted manuscript text and review outputs as confidential.
- Run `preflight` and verify SHA-256 values before authorizing an upload.
- Review provider retention and data-use terms independently.
- Use a new output root for each experimental condition.
