# Git History Audit

## Scope and Result

This report audits the independent local Public Git history immediately after the root commit. The audit-document commit is intentionally verified afterward so the report does not create a self-referential third commit.

| Item | Result |
|---|---|
| Git initialization date | 2026-08-10 |
| Branch | `main` |
| Audited commit count | 1 |
| Root commit count | 1 |
| Initial commit | `8446251b547a64b863fb50ee7e47f2a28767e196` |
| Initial commit subject | `chore: initialize Domain Knowledge public release candidate` |
| Parent graph | One parentless root; no imported history |
| Author and committer | Approved GitHub login with approved ID-based noreply address |
| Reachable objects | 145 total: 1 commit, 20 trees, 124 blobs |
| Object alternates | Absent |
| Remote | None |
| Tag | None |
| Working tree | Clean after root commit |

## Scanner Versions

- Git: `2.50.1 (Apple Git-155)`
- Gitleaks: `8.30.1`
- Project scanner: `tools/public_safety_scan.py` at the audited commit

## Scan Coverage

- Commit metadata and author/committer identity
- Root and parent graph
- All reachable commits, trees, and blobs
- A Git archive reconstructed from the committed tree
- Gitleaks Git-history scan
- Gitleaks directory scan of the reconstructed tree
- Project PII, private-path, private-data, and secret rules against the reconstructed tree
- `git fsck --full --strict`

## Findings

| Finding class | Known | Resolved | Unresolved |
|---|---:|---:|---:|
| Secret | 0 | 0 | 0 |
| PII or linkable private identity | 0 | 0 | 0 |
| Private absolute path | 0 | 0 | 0 |
| Private production data | 0 | 0 | 0 |
| Incorrect commit identity | 0 | 0 | 0 |
| Imported Private commit or object alternate | 0 | 0 | 0 |

Six unreachable pre-commit blobs were found during the first strict object check. They were verified as newline-only variants of public prompt/schema files, produced zero project-scanner and Gitleaks findings, and were pruned from this new local object store. The repeated strict check reported zero dangling objects.

## Post-Audit Seal

After this report is committed, the final gate must repeat the full metadata, reachable-object, blob, history, Gitleaks, project-scanner, and Fresh Clone checks against the two-commit final HEAD. The final commit hash belongs in the controller delivery record rather than in a self-referential tracked report.
