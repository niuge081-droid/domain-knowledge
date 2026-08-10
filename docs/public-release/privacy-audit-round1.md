# Privacy Audit — Round 1

## Result

`PRIVACY_SCAN_ROUND_1_PASS`

- PII findings discovered: `2`
- Private-data findings discovered: `2`
- Local path/identity/configuration findings discovered: `3`
- Findings resolved by removal or templating: `7`
- Residual unresolved findings: `0`
- Media requiring visual privacy review: `0`

## Data-boundary review

| Data class | Public disposition | Verification |
|---|---|---|
| Production databases, WAL/SHM, logs | excluded | no matching file type or runtime directory |
| Formal Vault and Markdown notes | excluded | no Vault content copied |
| Review records, sender IDs, conversation IDs, message IDs | excluded | schemas may retain generic field names; no concrete values found |
| Cookies, browser profiles, OpenClaw user config | excluded | no such file present |
| Recovery sets and receipts | excluded | no backup content copied |
| Screenshots, recordings, audio, video, PDFs | excluded | media inventory count is zero |
| Personal names and personal folder names | templated | targeted denylist has no residual match |
| Absolute user-home paths | templated | path scan has no residual match |
| Dataset-specific OCR/transcript rules | removed | source block replaced by an empty generic correction map |
| Concrete source URLs and internal job IDs | excluded or templated | no concrete value remains |

Generic schema keys such as `sender_id`, `conversation_id`, and `message_id` are retained because they define interfaces rather than identify a real person. They are acceptable only while their values remain absent from the repository.

## Machine-readable evidence

See `sensitive-findings.json`. Every finding stores only metadata and `<REDACTED>`; no sensitive original value is retained.

## Residual risk

- Semantic review cannot prove that every domain phrase is non-personal. This round therefore combines automated scanning with targeted review of the files that contained Private-specific defaults.
- Future examples, fixtures, screenshots, and generated outputs are the most likely re-entry points for PII.
- Any later documentation or demo data must use synthetic identities and undergo the same gate before publication.

## Recommendation

Keep the Public workspace disconnected from the Private runtime and Vault. Re-run both automated and targeted privacy scans after every later content-import phase.
