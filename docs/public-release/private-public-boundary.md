# Private / Public Boundary

## Rule

Public is an allowlisted source snapshot, not a clone of Private. Files enter Public only after an explicit inventory decision and a clean safety scan.

| Boundary | Private only | Public allowed |
|---|---|---|
| Runtime | databases, queues, logs, receipts, recovery sets | source code and disabled examples |
| Knowledge | formal Vault, notes, generated artifacts, reviews | prompt templates without generated content |
| Identity | names, account IDs, sender/message/conversation values | generic schema field names and synthetic placeholders |
| Configuration | live provider values, paths, tokens, user config | `.example` files with placeholders |
| Operations | installed agents and machine paths | disabled `.example.plist` templates |
| Repository | Private Git history and remotes | no Git metadata in Phase 0-5 |
| Media | original video/audio/images/screenshots | none in Round 1 |
| Dependencies | virtual environments, vendor trees, built output | declared package metadata only |

## Non-negotiable exclusions

- No Private database, Vault file, log, receipt, backup, browser state, cookie, credential, media artifact, or Git history.
- No direct link from a Public default to a Private path.
- No resolved finding may retain the matched original value in an audit report.
- No remote publication until a later phase repeats the full scan against the exact release tree.

## Recovery boundary

The Private production repository and verified recovery set remain outside this workspace. Deleting or rebuilding the Public candidate must never be used as a recovery mechanism for Private.
