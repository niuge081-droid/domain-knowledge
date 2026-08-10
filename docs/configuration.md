# Configuration and Providers

## Separation of configuration and secrets

Non-sensitive settings live in TOML. Secrets live in environment variables or an external secret manager.

```mermaid
flowchart LR
    T["config.toml: paths, provider, model, credential env name"] --> C["Public Config"]
    E["Environment: credential value"] --> P["Selected Provider"]
    C --> P
```

`init` never writes a credential value.

## TOML schema

```toml
schema_version = 1

[paths]
data_dir = "/path/to/your/data"
vault_dir = "/path/to/your/vault"

[provider]
name = "fixture"
model = "synthetic-v1"
credential_env = ""
```

The parser rejects unknown top-level fields and unknown table fields. Relative paths are resolved against the config file's directory. Filesystem root and the entire home directory are rejected as storage targets.

## Config path resolution

Priority:

1. `--config`
2. `DOMAIN_KNOWLEDGE_CONFIG`
3. `$XDG_CONFIG_HOME/domain-knowledge/config.toml`
4. `~/.config/domain-knowledge/config.toml`

The data directory similarly respects `DOMAIN_KNOWLEDGE_DATA_DIR` and `XDG_DATA_HOME` during initialization. The default Vault is `<data-dir>/vault` unless `--vault` or `DOMAIN_KNOWLEDGE_VAULT_DIR` is supplied.

## Fixture provider

```toml
[provider]
name = "fixture"
model = "synthetic-v1"
credential_env = ""
```

This provider is deterministic, offline, and intended for the built-in demo or explicit synthetic/public-safe evidence bundles. The bundle contains a pre-authored synthetic analysis which still passes the same output validation and rendering pipeline.

## OpenAI provider

```toml
[provider]
name = "openai"
model = "YOUR_MODEL_NAME"
credential_env = "OPENAI_API_KEY"
```

```bash
export OPENAI_API_KEY=YOUR_API_KEY_HERE
domain-knowledge doctor --config ./local/config.toml
```

The application reads the environment variable named by `credential_env`. The environment-variable name must be uppercase letters, numbers, and underscores. `doctor` prints only `configured` or `not configured`.

The OpenAI implementation uses the Responses API, `store=false`, and Structured Outputs. Only source metadata and evidence text are sent. Consult [OpenAI's Responses API reference](https://platform.openai.com/docs/api-reference/responses) and the provider's current data controls before processing sensitive content.

## Codex CLI and other providers

The public config schema does not accept Codex CLI, arbitrary shell commands, or arbitrary base URLs. This prevents a private login session or an unreviewed endpoint from silently becoming the core provider. Retained legacy modules are not selected through this config.

## Example files

- `config.example.toml`: copyable non-sensitive schema example.
- `.env.example`: environment variable names and obvious placeholders only.
- `config/analyzer.example.toml` and `config/vaults.example.toml`: retained advanced/legacy examples; not used by the public CLI.
