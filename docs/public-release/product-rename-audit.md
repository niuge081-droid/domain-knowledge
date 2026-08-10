# Product Rename Audit

## Decision

The public product, repository, Python distribution, CLI, configuration namespace, and default XDG directories use `Domain Knowledge` / `domain-knowledge` exclusively. The removed public CLI alias, removed public environment variables, and removed public default paths are retained only as negative regression-test inputs.

The case-insensitive legacy token is written below as `d[o]uyin` so this audit record does not create new literal matches. In paths, replace `[o]` with `o` to obtain the exact checked-in location.

## Classification Summary

| Classification | Remaining locations | Result |
|---|---:|---|
| `RENAME` | 0 | PASS |
| `REMOVE` | 0 | PASS |
| `KEEP_AS_PLATFORM_REFERENCE` | 44 | Reviewed and justified |
| `KEEP_AS_HISTORY` | 27 | Reviewed and justified |
| Unclassified | 0 | PASS |

Total remaining case-insensitive matches: 71 lines across 26 files.

## Remaining Location Register

| Location | Classification | Reason |
|---|---|---|
| `ops/launchagents/com.example.d[o]uyin-knowledge.notification-dispatcher.example.plist:7` | `KEEP_AS_HISTORY` | Retained Private Production LaunchAgent example; not installed or selected by the public CLI. |
| `ops/launchagents/com.example.d[o]uyin-knowledge.watchdog.example.plist:7` | `KEEP_AS_HISTORY` | Retained Private Production LaunchAgent example; not installed or selected by the public CLI. |
| `ops/launchagents/com.example.d[o]uyin-knowledge.production-candidate.example.plist:7` | `KEEP_AS_HISTORY` | Retained Private Production LaunchAgent example; not installed or selected by the public CLI. |
| `ops/launchagents/com.example.d[o]uyin-knowledge.review-delivery.example.plist:7` | `KEEP_AS_HISTORY` | Retained Private Production LaunchAgent example; not installed or selected by the public CLI. |
| `tools/public_safety_scan.py:128,130` | `KEEP_AS_PLATFORM_REFERENCE` | Detects platform URLs during public-safety review. |
| `config/vaults.example.toml:1,46,47` | `KEEP_AS_HISTORY` | Explicitly retained advanced/legacy Vault profile example; public configuration does not load it. |
| `tests/test_public_package.py:77` | `KEEP_AS_HISTORY` | Negative assertion that the removed console entry point is absent. |
| `tests/test_public_cli.py:43` | `KEEP_AS_HISTORY` | Negative assertion that public help does not expose the removed CLI name. |
| `tests/test_public_config.py:24,25,63` | `KEEP_AS_HISTORY` | Negative assertions that removed public environment variables are ignored. |
| `app/bootstrap.py:18,61` | `KEEP_AS_HISTORY` | Legacy Private bootstrap command retained outside the public entry point. |
| `app/personal_projection.py:259` | `KEEP_AS_PLATFORM_REFERENCE` | Source platform field has platform-specific semantics. |
| `app/vaults.py:14,38,384` | `KEEP_AS_HISTORY` | Legacy Private Vault contract and compatibility identifiers. |
| `app/analyze.py:273` | `KEEP_AS_PLATFORM_REFERENCE` | Source platform metadata has platform-specific semantics. |
| `app/production_candidate.py:464,581` | `KEEP_AS_HISTORY` | Historical Private Production Candidate descriptions. |
| `app/analyzer.py:282,672` | `KEEP_AS_PLATFORM_REFERENCE` | Source platform metadata has platform-specific semantics. |
| `app/migrations/010_d[o]uyin_control_sessions.sql:1,19,20` | `KEEP_AS_HISTORY` | Immutable historical migration and compatibility schema identifiers. |
| `app/anchor_preview.py:25` | `KEEP_AS_HISTORY` | Historical Private Preview marker retained for compatibility. |
| `app/db.py:32,36` | `KEEP_AS_HISTORY` | Historical Private database path and Production Candidate description. |
| `app/db.py:41,520,548,577,588,608,621,632,641,659,673,682,695,709` | `KEEP_AS_PLATFORM_REFERENCE` | Platform-specific internal control-session identifiers and operations. |
| `app/graph/repository.py:50,125` | `KEEP_AS_PLATFORM_REFERENCE` | Stable platform discriminator used in graph identifiers and stored source metadata. |
| `app/personal_source_note.py:41` | `KEEP_AS_HISTORY` | Legacy Private Vault environment compatibility. |
| `app/personal_source_note.py:455` | `KEEP_AS_PLATFORM_REFERENCE` | Source platform fallback has platform-specific semantics. |
| `app/pipeline.py:98,99,103,244,257,317,390,616,636` | `KEEP_AS_PLATFORM_REFERENCE` | Platform URL extraction, redirect handling, cookie-domain filtering, metadata, and temporary naming. The public CLI does not enable URL acquisition. |
| `app/projection.py:194` | `KEEP_AS_PLATFORM_REFERENCE` | Source platform field has platform-specific semantics. |
| `app/review_commands.py:182,388,402,405,412` | `KEEP_AS_PLATFORM_REFERENCE` | Operations on the platform-specific internal control-session contract. |
| `app/jobs.py:30,36,51,56,101` | `KEEP_AS_PLATFORM_REFERENCE` | Platform URL canonicalization and extraction rules. |
| `app/cli.py:671` | `KEEP_AS_HISTORY` | Legacy Private CLI parser; no public console entry point targets this module. |
| `app/personal_note.py:210` | `KEEP_AS_PLATFORM_REFERENCE` | Source platform fallback has platform-specific semantics. |

## Public Interface Proof

- The only installed console script is `domain-knowledge = app.public_cli:main`.
- The public CLI accepts only the `DOMAIN_KNOWLEDGE_*` configuration variables.
- Public XDG defaults use `domain-knowledge`.
- Public Structured Output uses `domain_knowledge_analysis`.
- Fresh Clone A confirmed that the removed executable is not installed.
- The final literal-token scan must remain at exactly the classified 71 source lines unless a later intentional remediation changes the register.
