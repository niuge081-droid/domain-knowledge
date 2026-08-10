# GitHub Launch Final Audit

## Verdict

`Domain Knowledge v0.1.0 Public Beta` is live on GitHub as a public pre-release and passed the required launch gates.

This document is added after the release source was tagged. The commit that publishes this audit is intentionally recorded in the controller delivery instead of inside this file, which avoids a self-referential commit.

## Repository

| Item | Verified result |
|---|---|
| Owner / repository | `niuge081-droid/domain-knowledge` |
| Visibility | Public |
| Default branch | `main` |
| Release-source commit on `main` | `23db53dd597806a7ff3c4c67ec290dd03a807895` |
| Public history at the tag gate | Three intentional commits; one independent root and no imported Private history |
| License | Apache-2.0, detected by GitHub |
| Repository URL | <https://github.com/niuge081-droid/domain-knowledge> |

The third commit is a launch-only documentation remediation. It corrects user-facing statements that still described the repository as local and unpublished; it does not change product code or release capabilities.

## CI

| Ref | Result |
|---|---|
| `main` release-source commit | PASS — Python 3.12, Python 3.13, package build, CLI smoke test, project safety scan, and Gitleaks |
| `v0.1.0` | PASS — the same required jobs completed successfully |

GitHub emitted non-blocking maintenance annotations because `actions/checkout@v4` and `actions/setup-python@v5` are being forced from Node.js 20 to Node.js 24 by the hosted runner. All required jobs passed; updating those Action majors belongs to subsequent maintenance.

## Release

| Item | Verified result |
|---|---|
| Version / tag | `v0.1.0` |
| Tag type | Annotated |
| Tag target | `23db53dd597806a7ff3c4c67ec290dd03a807895` |
| Release title | `Domain Knowledge v0.1.0 Public Beta` |
| Release status | Published pre-release; not a draft |
| Uploaded binary assets | None; GitHub source archives only |
| Release URL | <https://github.com/niuge081-droid/domain-knowledge/releases/tag/v0.1.0> |

## Remote Verification

Three isolated validations were run from the real public GitHub URL:

1. Pre-tag `main` Fresh Clone.
2. Post-release `main` Fresh Clone.
3. Post-release `v0.1.0` Fresh Clone.

Each validation used a separate HOME, XDG directories, virtual environment, configuration, data directory, and Vault. The temporary clone's `origin` was removed before installation and runtime checks.

| Check | Result |
|---|---|
| Clone and source install | PASS |
| `pip check` | PASS |
| Public console entry point | PASS — only `domain-knowledge`; no legacy alias |
| `doctor` | PASS for required offline-core checks; optional ASR/OCR components reported warnings only |
| Synthetic demo | PASS on two consecutive runs |
| Generated graph | PASS — one Source Note, three Canonical Anchors, six of six WikiLinks resolved |
| Idempotency | PASS — job, command output, and generated Vault stayed stable |
| Example parity | PASS — generated Demo Vault was byte-identical to the committed synthetic example |
| Regression tests | PASS — 19 of 19 in each post-release clone |

## Security and Privacy

| Gate | Result |
|---|---|
| Pre-push project scan | PASS — zero unresolved findings |
| Pre-push Gitleaks directory/history scans | PASS — zero leaks |
| Remote reachable history and blobs | PASS |
| Pre-tag Fresh Clone scans | PASS |
| Post-release `main` and tag scans | PASS |
| Known real credentials | 0 |
| Known PII or linkable private identity in repository content | 0 |
| Known Private absolute paths or Private Vault/DB/log content | 0 |
| Secret scanning | Enabled |
| Secret scanning push protection | Enabled |
| Vulnerability alerts | Enabled |
| Dependabot security updates | Enabled |
| Private vulnerability reporting | Enabled |
| Separate Advanced Security toggle | Unavailable; not required for this Public Beta gate |

No authentication token, device code, private contact address, or internal authentication metadata is recorded in this audit.

## Branch Policy

`main` branch protection is intentionally not configured for this single-maintainer Public Beta. A rule requiring pull requests or status checks could lock out the maintainer during initial release operations. This optional control did not block the release and should be reconsidered when another maintainer or a pull-request workflow exists.

## Private Production Boundary

The final read-only comparison passed:

- Private backend and plugin Git states remained unchanged.
- The stable `v1.1.0` tag remained unchanged.
- SQLite file, table counts, and semantic hashes remained unchanged; integrity and quick checks returned `ok`.
- The established Vault baseline remained unchanged, including all 107 frozen paths and the previously classified workspace-state drift.
- Runtime loaded/running state and the single production-worker count remained unchanged.

Changed by the Public launch: **NO**.

## Known Residual Risks

- This is a Public Beta pre-release, not a stable production guarantee.
- Installation is from source; no PyPI package or binary installer is published.
- Automatic ASR/OCR remains optional and is not exercised by the verified synthetic demo.
- URL acquisition remains disabled in the public core.
- The dependency and license audit is technical evidence, not legal advice; the publisher remains responsible for publication rights.
- The GitHub Actions Node.js deprecation annotations require later workflow maintenance, although current required jobs pass.

## Publication Boundary

The launch did not publish to PyPI, upload private builds, create a cloud service, add a GUI, or modify Private Production.
