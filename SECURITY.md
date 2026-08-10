# Security Policy

## Supported versions

| Version | Supported |
|---|---|
| `0.1.x` Public Beta | Yes |
| Earlier versions | No |

## Report privately

Use the repository's **Security → Report a vulnerability** flow to open a private GitHub Security Advisory. Private vulnerability reporting is enabled for this repository.

No public security email is used. Do not publish a vulnerability report containing sensitive evidence through a public Issue, Discussion, or pull request.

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
