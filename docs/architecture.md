# Public Architecture

## Product boundary

The verified public path is deliberately smaller than the retained production-derived module set. It provides one understandable flow without requiring a private service:

```mermaid
flowchart LR
    subgraph Inputs["Input adapters"]
        D["Built-in synthetic demo"]
        J["Public-safe evidence JSON"]
        M["Local media + explicit evidence"]
    end
    subgraph Core["Public core"]
        C["Configuration"]
        P["Provider boundary"]
        V["Analysis validation"]
        R["Source/Anchor rendering"]
        W["WikiLink gate"]
    end
    subgraph Outputs["Output adapters"]
        O["Obsidian Markdown Vault"]
        S["Local JSON job status"]
    end
    D --> C
    J --> C
    M --> C
    C --> P --> V --> R --> W
    W --> O
    W --> S
```

## Code map

| Boundary | Code | Responsibility |
|---|---|---|
| CLI | `app/public_cli.py` | Thin argument parsing, safe errors, human-readable output |
| Configuration | `app/public_config.py` | XDG/user-local paths, TOML validation, credential environment names |
| Health | `app/public_doctor.py` | `PASS/WARNING/FAIL` readiness checks without credential disclosure |
| Provider | `app/public_provider.py` | Offline fixture provider and explicit optional OpenAI Responses API provider |
| Core pipeline | `app/public_pipeline.py` | Input validation, deterministic identity, rendering, local status, WikiLink gate |
| Packaged demo | `app/demo/rag-demo.json` | Fully synthetic evidence and expected deterministic analysis |
| Filename safety | `app/knowledge_anchors.py` | Reused canonical-name normalization and safe Markdown filenames |
| Output | `10-Sources/`, `20-Canonical-Anchors/` | Obsidian-compatible Source Notes and Anchor notes |

The console entrypoint in `pyproject.toml` points only to `app.public_cli:main`.

## Input adapters

1. `demo` loads the packaged synthetic RAG fixture.
2. A `.json` path loads a public-evidence-v1 bundle.
3. A local media path requires `--evidence`. The adapter fingerprints the media and stores only its basename; it does not claim automatic ASR/OCR.
4. HTTP/HTTPS input is rejected by the public core. This prevents cookies or private browser state from silently becoming a prerequisite.

## Provider and LLM boundary

| Provider | Credential | Network | Verification status |
|---|---|---:|---|
| `fixture` | none | no | End-to-end verified |
| `openai` | named environment variable | yes | Request/schema boundary tested; live call excluded from credential-free CI |

The OpenAI request contains source metadata and evidence text, uses a configured model, sets `store=false`, and requires JSON-schema output. The API key is passed only to the SDK constructor and never enters a request log or job record.

Codex CLI is not a public default provider. Retained advanced modules may still contain an explicit Codex runner for historical/legacy operation, but the public console script does not import or invoke it.

## Storage boundary

```text
<data-dir>/
└── jobs/JOB-*/status.json

<vault-dir>/
├── 10-Sources/*.md
└── 20-Canonical-Anchors/*.md
```

Job JSON stores only relative output paths, input basenames, hashes, provider/model names, and WikiLink counts. It does not store the source's absolute path or any credential.

## Obsidian boundary

The output is plain UTF-8 Markdown. Obsidian is not automated or controlled by the program. Users choose a Vault directory, review generated notes, and open that directory in Obsidian themselves.

Every generated Source Note links to its Canonical Anchors. Every Anchor links back to every Source Note that references it. Same-title sources with different fingerprints receive deterministic suffixes instead of overwriting each other; the same source rerun reuses its path. Ingest fails if any generated WikiLink is unresolved.

## Review boundary

The public renderer marks generated Source Notes as `demo_or_user_review_required` and includes a visible review callout. The production-derived approval/PDF workflow is not exposed through the public CLI. Public Beta therefore relies on explicit manual file review, not a claimed interactive review system.

## Optional and disabled integrations

| Integration | Public-core state |
|---|---|
| WeChat intake | disabled; not imported by public CLI |
| OpenClaw transport/Gateway | disabled; not checked or invoked |
| Private LaunchAgents | examples only; not installed by `init` |
| Private SQLite/Vault | never discovered or opened |
| Codex session | not used by fixture/OpenAI public providers |
| URL acquisition | disabled pending a credential-free adapter |
| Automatic ASR/OCR | retained as optional capability, not wired into the verified demo |

## Error handling

Expected configuration and pipeline errors return exit code `2` and a concise `FAIL` message. The default path does not print a traceback, credential, authorization header, or response body. `--verbose` enables an internal traceback for local debugging and should not be pasted into public issues without review.

## Current limitations

- The offline demo proves note/anchor generation and graph structure, not automatic transcription.
- The OpenAI boundary is not exercised in CI because CI has no real secret.
- Cross-platform OCR is not implemented.
- URL support and interactive review remain outside the `v0.1.0` Public Beta core.
- Retained legacy modules have not yet been removed; they are isolated from the public entrypoint rather than refactored wholesale.
