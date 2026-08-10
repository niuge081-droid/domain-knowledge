# Public Test Matrix — Pre-Git Gate

> Historical evidence: these results describe the completed pre-Git gate. Git-history and Fresh Clone evidence is recorded separately in the final release-candidate audits.

## Environment

| Item | Value |
|---|---|
| Verification date | 2026-08-09 |
| Local runtime | Python 3.12.13 |
| Isolation | New virtual environment, empty temporary Home/XDG config/data, Wheel install, no inherited credential/PYTHONPATH |
| Public Git state | No `.git` directory; no remote or history |
| Fixture | Packaged `public-evidence-v1` synthetic RAG/BM25/Reranking bundle |

## Applicable pre-Git tests

| ID | Test | Status | Evidence / acceptance |
|---|---|---|---|
| P01 | Config bootstrap | PASS | `init` created only selected TOML, data/jobs, Source, and Anchor directories |
| P02 | No overwrite by default | PASS | Existing config causes a safe stop unless `--force` is explicit |
| P03 | `doctor` fixture readiness | PASS | Python/config/data/Vault/provider passed; absent optional media adapters were warnings only |
| P04 | Credential redaction | PASS | Test credential value was absent from stdout/stderr; only environment-variable presence was shown |
| P05 | Offline Demo input | PASS | Packaged fixture loaded from installed Wheel without a credential or network call |
| P06 | Source Note generation | PASS | One review-marked Source Note generated |
| P07 | Canonical Anchor generation | PASS | Three reusable Anchor notes generated |
| P08 | WikiLink resolution | PASS | 6 total, 6 resolved, 0 unresolved |
| P09 | Backlink-compatible structure | PASS | Source→Anchor and Anchor→Source links are present |
| P10 | Idempotent rerun | PASS | Same Job ID/path; first and second Vault manifests identical |
| P11 | Same-title collision safety | PASS | Different fingerprints create distinct Source Notes; shared Anchor retains both backlinks |
| P12 | Status and review state | PASS | `status` reports completed Job, relative Source Note path, and `demo_or_user_review_required` |
| P13 | Local-media envelope | PASS | Media basename/fingerprint plus explicit evidence; absolute source path absent from Note/status |
| P14 | URL fail-closed boundary | PASS | HTTP input rejected without browser/cookie access |
| P15 | Provider request boundary | PASS | Model/schema/`store=false` present; credential absent from request payload |
| P16 | Missing online credential error | PASS | Safe generic failure; no credential or provider response disclosed |
| P17 | Production-module isolation | PASS | Installed Public CLI loaded 0 of production CLI/analyzer/database/pipeline modules |
| P18 | Package build/install | PASS | Standard PEP 517 Wheel built; `pip check` found no broken requirement; packaged fixture and five Public modules present |
| P19 | Generated example parity | PASS | Isolated Wheel output was byte-identical to `examples/demo-vault/` |
| P20 | Unit/integration suite | PASS | 14/14 tests passed on Python 3.12 |
| P21 | Syntax and structured files | PASS | 54 Python files compiled; JSON, TOML, YAML, and four Plists parsed/linted |
| P22 | Documentation links | PASS | 34 relative Markdown links checked; 0 broken |
| P23 | Data removal instructions | PASS | Config, data, Vault, environment variables, package, and Demo removal documented |
| P24 | Round-2 project scan | PASS | 0 unresolved secret/PII/private-path findings |
| P25 | Gitleaks Round 2 | PASS | Gitleaks CLI 8.30.1 reported no leaks |
| P26 | Fixture/media audit | PASS | Synthetic fixture verified; 4 generated Markdown files; media/database/log/cookie artifact count 0 |
| P27 | Public Git remains absent | PASS | `.git` directory count 0; no Git/GitHub action executed |

## Warnings and deferred gates

| Test | Status | Reason / next condition |
|---|---|---|
| Automatic ASR | WARNING | Optional `mlx-whisper` is not installed or exercised by the core Demo |
| Automatic OCR | WARNING | Optional Apple Vision adapter is not part of the isolated Wheel Demo |
| FFmpeg in isolated PATH | WARNING | Deliberately absent; explicit-evidence Demo still passes |
| Live OpenAI request | DEFERRED | No real credential is allowed in Public CI; request/schema boundary is tested offline |
| Python 3.13 local execution | DEFERRED | Runtime is not installed on this machine; prepared CI matrix includes 3.13 |
| Dedicated lint/type-check tool | DEFERRED | No existing linter or type-checker configuration; syntax and behavior gates run without adding a new toolchain |
| GitHub Actions execution | DEFERRED | Workflow is prepared, but GitHub must remain untouched in this gate |
| Screenshot/GIF publication asset | DEFERRED | Safe recording script prepared; visual asset requires a later frame/metadata review |
| Fresh Clone | DEFERRED — requires new Public Git History | Public Git initialization is explicitly prohibited in this gate |
| Git History Scan | DEFERRED | No Public history exists; run immediately after initialization and before publication |

## Private read-only comparison

| Check | Status | Result |
|---|---|---|
| Private Git HEAD/tag/tree | PASS | Matches Round-1 baseline; working tree clean |
| Formal Vault | PASS | 107/107 files, 102 Markdown, 0 missing/extra/size/hash mismatch |
| Recovery set | PASS | Backup DB checks, both Git Bundles, and offline drill remain valid |
| Runtime | PASS | Gateway and one candidate process running; gateway loopback-only; periodic jobs last exited 0 |
| Production DB integrity/business state | PASS | Integrity/quick checks and Migration 013; all 26 table counts match frozen backup, 25 table contents identical |
| Production DB file SHA-256 | WARNING | Differs from Round-1 main-file hash; only two `vault_profiles.updated_at` fields differ, exactly matching autonomous candidate process startup time |
| Changed by Public productization | PASS | No Public command imported Private config/data; no Private write was performed by this task |

## Gate judgment

All applicable pre-Git product tests pass. Warnings are optional-adapter or explained live-runtime drift; deferred checks require the intentionally absent Public Git/GitHub state and do not authorize creating it.
