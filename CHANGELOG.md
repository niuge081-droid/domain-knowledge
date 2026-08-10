# Changelog

All notable public-product changes will be recorded here. No public release or tag exists yet.

## 0.1.0 — Public Beta Release Candidate (unreleased)

### Added

- Public `init`, `doctor`, `ingest`, and `status` CLI.
- XDG/user-local configuration and storage boundary.
- Offline synthetic fixture provider and optional explicit OpenAI provider.
- Deterministic Source Note and Canonical Anchor generation.
- WikiLink resolution, idempotency, and collision-safe Source Note naming.
- Shared Canonical Anchor backlink merging without overwriting an existing definition.
- Synthetic generated Demo Vault.
- English and Chinese READMEs, operational documentation, community files, and security policy.
- Python 3.12/3.13 CI definition with package build, tests, project-specific safety scan, and pinned Gitleaks CLI.

### Changed

- Default console entrypoint now targets the isolated public CLI rather than production/legacy operations.
- Media, URL, and online-provider packages are optional extras instead of core dependencies.
- Public imports reuse anchor-name helpers without loading the production database runtime.

### Security

- Public configuration stores credential environment-variable names only.
- Private adapters are disabled from the public entrypoint.
- Round-2 and Git-history secret, PII, private-path, fixture, media, and Fresh Clone audits gate the local release candidate.
