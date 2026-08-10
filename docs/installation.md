# Installation, Verification, and Removal

## Requirements

| Component | Requirement | Why |
|---|---|---|
| Python | 3.12 or 3.13 | `tomllib`, typing, and supported CI matrix |
| Core dependencies | none | Offline fixture demo uses the standard library |
| setuptools | `>=77`, build-time only | PEP 517 builds it in an isolated environment; it is not a runtime dependency |
| FFmpeg/ffprobe | optional | Future/advanced media adapter |
| mlx-whisper | optional, Apple Silicon-oriented | Automatic ASR adapter |
| Apple Vision + Swift | optional, macOS | OCR adapter |
| OpenAI Python SDK | optional | Online LLM provider |

## Install from a source checkout

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --no-deps .
```

Optional providers/adapters:

```bash
python -m pip install ".[openai]"
python -m pip install ".[media]"
python -m pip install ".[url]"
```

Installing an optional extra does not enable it. Configuration must select the provider, and URL acquisition remains disabled in the public CLI.

## Initialize isolated local state

```bash
domain-knowledge init \
  --config ./local/config.toml \
  --data-dir ./local/data \
  --vault ./local/vault
```

`init` creates only the requested config, data, and Vault directories. It does not search home-directory application state, import an existing Vault, read browser cookies, or write a secret.

If a config already exists, `init` stops instead of overwriting it. Use `--force` only after reviewing the target file.

## Verify readiness

```bash
domain-knowledge doctor --config ./local/config.toml
```

Interpretation:

- `PASS`: required for the selected path and available.
- `WARNING`: an optional adapter is absent; the fixture demo can still work.
- `FAIL`: the selected configuration cannot run safely.

Warnings for ASR, OCR, or the OpenAI SDK do not prevent the offline demo. Missing configuration, unwritable storage, unsupported Python, or a missing credential for the selected online provider are failures.

## Run and inspect the demo

```bash
domain-knowledge ingest demo --config ./local/config.toml
domain-knowledge status --config ./local/config.toml
```

Open `./local/vault` as an Obsidian Vault or inspect the Markdown directly.

## Uninstall and data removal

The program does not register a service or LaunchAgent. Remove each layer explicitly:

1. Uninstall the package from the active environment:

   ```bash
   python -m pip uninstall domain-knowledge
   ```

2. Delete the virtual environment you created for the project.
3. Delete the configured data directory to remove JSON job records.
4. Delete the configured Vault directory, or remove only the generated files you reviewed.
5. Delete the TOML config and unset `DOMAIN_KNOWLEDGE_CONFIG`, `DOMAIN_KNOWLEDGE_DATA_DIR`, `DOMAIN_KNOWLEDGE_VAULT_DIR`, and any provider credential variable.
6. Delete `examples/demo-vault/` only if you do not want the checked-in synthetic example.

Before deletion, run `status` and inspect the configured paths. These actions are destructive; back up user-authored notes if the chosen Vault also contains unrelated content.
