# Public Architecture Boundary

## Decision

The public product uses a thin, isolated entrypoint over a deterministic Source Note/Anchor renderer. It does not refactor the complete production-derived backend and does not import private adapters into the public CLI process.

```mermaid
flowchart LR
    I["Input Adapter"] --> K["Public Knowledge Pipeline"] --> O["Output Adapter"]
    I1["demo"] --> I
    I2["evidence JSON"] --> I
    I3["local media + evidence"] --> I
    K --> P1["fixture provider"]
    K --> P2["optional OpenAI provider"]
    O --> V["Obsidian Markdown"]
    O --> J["JSON job status"]
```

## Boundary map

| Required boundary | Public implementation | Code path |
|---|---|---|
| Input Adapter | Synthetic demo, evidence JSON, local-media envelope | `app/public_pipeline.py::_load_source` |
| CLI | `init`, `doctor`, `ingest`, `status` | `app/public_cli.py` |
| Configuration | XDG/user-local paths, strict TOML | `app/public_config.py` |
| Health | PASS/WARNING/FAIL, credential presence only | `app/public_doctor.py` |
| LLM boundary | Fixture or explicit OpenAI; no implicit Codex session | `app/public_provider.py` |
| Knowledge Pipeline | Schema validation, deterministic rendering, WikiLink gate | `app/public_pipeline.py::ingest_source` |
| Source Note | Evidence-bearing, review-marked Markdown | `app/public_pipeline.py::_source_note` |
| Canonical Anchors | Reusable notes with backlinks | `app/public_pipeline.py::_anchor_note` |
| Storage | Public JSON jobs under configured data directory | `app/public_pipeline.py` |
| Obsidian | Plain Markdown in two configured Vault directories | `10-Sources`, `20-Canonical-Anchors` |

## Retained stable capability versus Public Core

| Capability in source candidate | Public Beta state | Reason |
|---|---|---|
| Media acquisition pipeline | retained advanced module; not default | URL/cookie boundary not yet public-safe |
| ASR and OCR modules | optional/not wired to verified demo | system/model dependencies are platform-specific |
| Evidence and analyzer validators | retained | valuable stable implementation, but production analyzer defaults to Codex CLI |
| Production review/PDF flow | retained legacy module; not exposed | tied to production operational model |
| SQLite queue/migrations | retained legacy module; not required | public demo uses isolated JSON status only |
| Knowledge Anchor naming safety | reused | directly applicable and independent |
| WeChat/OpenClaw notifications | disabled from public entrypoint | private integration |
| LaunchAgents | example templates only | never installed by `init` |

## Data flow

1. The Input Adapter loads a synthetic/public-safe evidence bundle. A local media file contributes only a basename and SHA-256 fingerprint.
2. The selected Provider returns a strict `summary/core_points/anchors` object.
3. The Pipeline validates canonical names and produces deterministic Markdown.
4. The Source Note links to every Anchor; every Anchor retains deduplicated backlinks to all referencing Source Notes. Different same-title sources receive deterministic fingerprint suffixes instead of overwriting one another.
5. The WikiLink Gate validates the complete configured Vault before success.
6. A relative-path JSON status record is written under the configured data directory.

## Independence properties

- No hard-coded macOS user-home path is compiled into the public modules.
- No Private SQLite/Vault discovery or production database-module load exists in the public path.
- No WeChat/OpenClaw module is imported by `app.public_cli`.
- No Codex CLI/profile is read by the fixture or OpenAI provider.
- No secret value is written into TOML or status JSON.
- No Git metadata is required or created.

## Current limitations

- The verified demo begins with synthetic evidence; automatic ASR/OCR is not claimed.
- The local-media adapter requires an explicit evidence sidecar.
- URL input is fail-closed.
- Interactive public review is not implemented; generated notes visibly require user review.
- Retained legacy modules remain in the source package but are not console entrypoints. Removing them is a later size/maintenance decision, not required to prove core independence.
