# Security Policy

## Supported versions

This project is a local `v0.1.0` Public Beta release candidate and has no supported public release yet. Security fixes currently target the working candidate only. A supported-version table will be added when the first public release is authorized.

## Report privately

After repository creation, use the repository's **Security → Report a vulnerability** flow to open a private GitHub Security Advisory.

No public security email has been selected. Until the private advisory channel exists, do not publish a vulnerability report containing sensitive evidence. The controller must choose a non-private public contact before release.

Never paste into a public Issue, Discussion, pull request, log, or screenshot:

- API keys, tokens, cookies, or authorization headers
- Private video/transcript content
- Account, sender, conversation, or message identifiers
- Private absolute paths
- Database rows, Vault notes, or recovery receipts

## If a credential leaked

1. Revoke or rotate it with the provider immediately.
2. Stop publication and preserve only minimal redacted evidence: scanner rule, relative file path, and line number.
3. Remove the value from the working tree and, after Git exists, from all affected history.
4. Run both Gitleaks and the project-specific public safety scanner.
5. Verify the replacement credential is stored outside the repository.

Do not post the old value, a hash of a private account identifier, or a partially redacted prefix as proof.

## Expected response information

Provide a concise impact description, affected version/commit when available, safe reproduction steps, and whether a credential has already been revoked. Use synthetic fixtures whenever possible.
