# Security Model

## Protected boundaries

The public core is designed to prevent accidental coupling to private production state:

- The public repository begins from a new local root commit and imports no Private history.
- No private database, Vault, runtime directory, browser profile, or service is discovered automatically.
- URL ingestion is disabled, so a browser cookie is never an implicit dependency.
- Credentials are selected by environment-variable name and never written by `init`.
- Job records use relative output paths and content fingerprints.
- Generated WikiLinks must all resolve before ingest reports success.

## Credential handling

`doctor` reports `VARIABLE_NAME: configured` or `not configured`. It never reports the value, length, hash, prefix, or suffix.

Expected errors are intentionally concise. The online provider converts SDK/network errors into a generic message so response bodies and authorization details are not printed. `--verbose` is for private local debugging; review its output before sharing.

## Scanning

Two complementary scanners are prepared:

1. `tools/public_safety_scan.py` detects project-specific secrets, PII, private paths, platform identifiers, internal job IDs, and private-data patterns without recording matched values.
2. Gitleaks CLI performs mature general secret detection with redacted output.

CI pins the Gitleaks CLI archive and verifies its SHA-256. It does not use `gitleaks-action`, whose separate account/license terms are unnecessary for this project.

## Untrusted input

- Evidence JSON is parsed with a strict schema and size should be controlled by the caller.
- Canonical names are validated before becoming filenames.
- Local media contributes only its basename and SHA-256 fingerprint to stored records.
- Arbitrary provider base URLs and shell-provider commands are not accepted.
- Markdown output may contain user-supplied evidence text; review it before opening with plugins that execute embedded content.

## Dependency boundary

The core runtime uses the Python standard library. Media, URL, and OpenAI dependencies are optional and not bundled. FFmpeg license terms depend on the user's build. See [`public-release/license-audit.md`](public-release/license-audit.md).

## Reporting a vulnerability

Follow [`../SECURITY.md`](../SECURITY.md). Never paste a credential into a public issue. If a secret was exposed, revoke it with the provider first, preserve minimal evidence, then use the repository's private GitHub Security Advisory channel after the public repository exists.
