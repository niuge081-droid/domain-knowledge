# Contributing

Contributions should strengthen the public product without reconnecting it to private state.

## Scope

The Public Beta scope is short-form/local video evidence → Source Note → Canonical Knowledge Anchors → Obsidian-compatible output. Do not add GUI, SaaS, billing, multi-user orchestration, mobile apps, Topic Maps, or unrelated graph algorithms without an accepted design.

## Setup

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --no-deps -e .
```

## Required checks

```bash
python -m unittest discover -s tests -v
python tools/public_safety_scan.py --root . --output /tmp/public-safety.json
gitleaks dir --no-banner --redact .
python -m pip wheel --no-deps . --wheel-dir /tmp/domain-knowledge-wheels
```

New behavior must be introduced with a failing test first. Tests must exercise real behavior with synthetic data; do not copy production fixtures and do not assert only that source text contains a line.

## Data rules

- Use 100% synthetic examples or content with explicit redistribution permission.
- Never commit credentials, `.env` values, cookies, databases, logs, private Vault notes, review PDFs, recordings, or browser state.
- Do not hash a private identifier and use the hash as an example.
- Keep provider credentials in environment variables or a secret manager.
- Document any new data sent to an external service.

## Pull requests

Keep changes targeted. State the user-visible behavior, storage/provider impact, tests run, and safety scan results. Documentation and examples must match the code path actually verified.

Security vulnerabilities belong in a private advisory, not a public pull request. See [`SECURITY.md`](SECURITY.md).
