# Troubleshooting

## `configuration file does not exist`

Run `domain-knowledge init` with the same `--config` path you plan to use later. The CLI never falls back to a private application config.

## `configuration already exists`

This is a safety stop. Review the file. Use a new path or rerun `init --force` only if replacing that exact public config is intended.

## `doctor` reports an unwritable data directory or Vault

Check ownership and the configured path. Do not choose filesystem root or the entire home directory. Re-run `init` with a dedicated directory.

## OpenAI credential is `not configured`

The TOML stores the environment-variable name, not the value. Export the variable in the same shell that runs the CLI:

```bash
export OPENAI_API_KEY=YOUR_API_KEY_HERE
domain-knowledge doctor --config ./local/config.toml
```

Do not paste the value into TOML or an issue.

## OpenAI SDK warning

Install the optional extra:

```bash
python -m pip install -e ".[openai]"
```

The offline fixture demo does not require it.

## ASR or OCR warning

These adapters are optional in the `v0.1.0` Public Beta candidate. The verified demo begins with synthetic evidence. Local media currently requires an explicit evidence JSON sidecar.

## URL ingest is rejected

This is intentional. Public URL acquisition is disabled until a credential-free adapter is validated. Download content separately only when permitted, then use a local file and explicit evidence.

## Local media requires `--evidence`

Example:

```bash
domain-knowledge ingest lesson.mp4 \
  --evidence lesson.evidence.json \
  --config ./local/config.toml
```

The media file is fingerprinted; the sidecar supplies synthetic or authorized transcript/OCR evidence.

## Job not found

Confirm that `status` uses the same config/data directory as `ingest`. Public job IDs have the form `JOB-` followed by 16 hexadecimal characters.

## WikiLink generation fails

The pipeline refuses success if a generated link cannot resolve. Check for duplicate or unsafe canonical names in the evidence analysis. Do not manually suppress this gate.

## Before sharing logs

Default output is intentionally limited. If `--verbose` was used, remove credentials, response bodies, user paths, personal identifiers, and private evidence before sharing.
