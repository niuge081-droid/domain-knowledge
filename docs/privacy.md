# Privacy

## Summary

The offline fixture demo is local. The optional OpenAI provider is not local: source metadata and evidence text are sent to the configured provider.

Do not interpret “local-first” as “100% local” when an online provider is selected.

## Data flow by mode

| Data | Fixture provider | OpenAI provider |
|---|---|---|
| Source metadata | local | sent to provider |
| Transcript/OCR evidence text | local | sent to provider |
| API credential | not used | read from environment and passed to SDK; not stored in project files |
| Generated analysis | local | returned by provider, then stored locally |
| Source Notes and Anchors | local Vault | local Vault |
| Job status | local JSON | local JSON |

The OpenAI request sets `store=false`. This application-level setting does not replace the provider's current contractual, abuse-monitoring, or data-retention terms; users must review those terms for their account and region.

## What is stored locally

### Config

- Data directory
- Vault directory
- Provider name
- Model name
- Credential environment-variable **name**, not its value

### Job record

- Deterministic job ID
- Status
- Input basename and content fingerprint
- Provider and model names
- Relative output paths
- WikiLink resolution counts

The public job record does not store an input absolute path, cookie, session, authorization header, or credential.

### Vault

- Source Note Markdown
- Canonical Anchor Markdown
- Evidence text included in the generated Source Note

Because evidence text is rendered into the Source Note, users should not ingest content they are not authorized to store or publish.

## What is not accessed by the public core

- Existing Obsidian Vaults unless the user explicitly selects their path
- Existing SQLite databases
- WeChat or OpenClaw state
- Browser cookies or profiles
- Codex configuration or login sessions
- LaunchAgents or background services

## Data removal

Run `domain-knowledge status` first, then remove the configured job data, generated Vault files, TOML config, and credential environment variable. Detailed steps are in [`installation.md`](installation.md#uninstall-and-data-removal).

## Safe examples and issues

Repository examples must be synthetic or explicitly licensed for publication. Do not attach real transcripts, screenshots, review PDFs, account IDs, or private paths to issues. Reduce a bug to a synthetic evidence bundle.
