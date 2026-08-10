# Public Release Candidate Final Review

> Historical pre-launch gate: this document records the local candidate before GitHub publication. See [`github-launch-final.md`](github-launch-final.md) for the verified live-release result.

## Local Candidate Status

`Domain Knowledge 0.1.0 / v0.1.0 Public Beta` is prepared as a local release candidate. It has not been published, no release Tag exists, and no Remote exists.

## Required Questions

| # | Question | Answer | Basis |
|---:|---|---|---|
| 1 | Any known real credentials? | **NO** | Working tree, history, reconstructed blob tree, and Fresh Clone scans found zero. |
| 2 | Any known linkable private identity? | **NO** | Public-source PII rules found zero; Git uses only the approved public identity classification. |
| 3 | Any Private Vault content? | **NO** | Only the deterministic synthetic Demo Vault is present. |
| 4 | Any production database? | **NO** | Database and runtime-artifact audit found zero candidate artifacts. |
| 5 | Any private logs? | **NO** | Artifact and path scans found zero. |
| 6 | Any private absolute paths? | **NO** | Project scanner found zero unresolved paths. |
| 7 | Is Git history clean? | **YES** | One independent root at the audited parent; correct identity, no alternate, Remote, Tag, or imported history. Final HEAD is subject to the post-audit seal. |
| 8 | Are examples synthetic/public-safe? | **YES** | Fixture and generated Demo Vault passed scanner and byte-parity checks. |
| 9 | Is Apache-2.0 correctly present? | **YES** | Canonical root text, package metadata, Wheel License, and sdist License verified. |
| 10 | Does Fresh Clone install? | **YES** | Fresh Clone A installed from source in an isolated Python 3.12 environment and passed `pip check`. |
| 11 | Does Fresh Demo run? | **YES** | Doctor and two fixture ingests passed with stable outputs and 6/6 resolved links. |
| 12 | Is Private Production unchanged? | **YES** | Execution-start and interim read-only snapshots are exactly equal; frozen-manifest drift was pre-existing and disclosed. |

## GitHub Launch Metadata

| Field | Prepared value |
|---|---|
| Repository name | `domain-knowledge` |
| Product name | `Domain Knowledge` |
| Description | `Turn fragmented media into a connected, reviewable Obsidian knowledge graph.` |
| License | `Apache-2.0` |
| Default branch | `main` |
| Initial version | `0.1.0` / `v0.1.0 Public Beta` |
| Capability-bounded Topics | `knowledge-management`, `knowledge-graph`, `obsidian`, `python`, `local-first`, `structured-output` |

These values are preparation only. They do not authorize repository creation, Remote creation, Push, Tag, Release, or publication.

## Final Seal Rule

The audit material is the intended second commit. The controller must then verify exactly two commits, rescan the final history and blobs, run Fresh Clone B, repeat the Private read-only comparison, and record the final commit hash outside this tracked report. Only that external verification may emit `PUBLIC_RELEASE_CANDIDATE_READY`.
