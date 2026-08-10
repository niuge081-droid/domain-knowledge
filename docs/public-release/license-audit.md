# License Audit

## Result

`NO_KNOWN_DEPENDENCY_LICENSE_INCOMPATIBILITY`

This is an engineering license inventory, not legal advice. The maintainer approved Apache-2.0 and the canonical project `LICENSE` is present.

## Source and bundled-code review

| Area | Finding | Disposition |
|---|---|---|
| `app/**`, prompts, docs | No third-party copyright/license header was detected in the candidate | Treat as project code only after maintainer confirms ownership/right to publish |
| `vendor/**` | Not present | No vendored license payload |
| `tools/vision_ocr.swift` | Calls Apple system frameworks; no copied framework source detected | System dependency, not bundled code |
| OpenClaw/WeChat glue | Project adapter code invokes an external interface; no OpenClaw or Tencent source tree is copied | Disabled from public entrypoint; retain attribution if future code is imported |
| Synthetic demo | Newly authored synthetic RAG/BM25/Reranking content | Safe for project licensing; not derived from a private note |
| Community templates | Newly authored concise files | No Contributor Covenant text copied |
| Gitleaks | CLI downloaded at CI/runtime; source not copied | Use CLI under its upstream license; exclude `gitleaks-action` due separate terms |

Absence of a header is not proof of ownership. Before publication, the maintainer must confirm that the production-derived source and prompts are theirs to license and are not subject to employer/client restrictions.

## Direct dependency compatibility

| Dependency | Upstream license evidence | Compatibility note |
|---|---|---|
| setuptools | MIT | Permissive build dependency |
| openai-python | Apache-2.0 | Permissive with express patent terms |
| mlx-examples / mlx-whisper | MIT | Permissive; model weights have separate model licenses and are not bundled |
| Playwright Python | Apache-2.0 | Permissive; browser binaries remain external |
| yt-dlp source/wheel | Unlicense; upstream documents MIT/ISC components in some artifacts and GPL in some bundled executables | Install the Python package at runtime; do not redistribute a prebuilt executable without artifact-specific review |
| FFmpeg | LGPL-2.1+ by default; GPL applies when GPL components are enabled | External executable only; do not bundle until the exact build is audited |
| Python | PSF License v2 and incorporated notices | Runtime, not redistributed by this repository |

Primary evidence:

- [MLX examples — MIT](https://github.com/ml-explore/mlx-examples)
- [Playwright Python — Apache-2.0](https://github.com/microsoft/playwright-python)
- [yt-dlp licensing notes](https://github.com/yt-dlp/yt-dlp#licensing)
- [OpenAI Python SDK — Apache-2.0](https://github.com/openai/openai-python)
- [FFmpeg legal and build-dependent licensing](https://ffmpeg.org/legal.html)
- [Setuptools package metadata — MIT](https://pypi.org/project/setuptools/)

## Project-license decision

| Candidate | Advantage | Trade-off |
|---|---|---|
| Apache-2.0 | Explicit patent grant and contribution terms; aligns with OpenAI SDK/Playwright | Longer notice/compliance text than MIT |
| MIT | Short and familiar; compatible with observed permissive dependencies | No express patent grant |

## Recommendation

`recommended_project_license = Apache-2.0`

Reason: the project is an extensible AI/data pipeline and may accept model/provider integrations; Apache-2.0 provides clearer patent language without conflicting with the observed permissive direct dependencies. Optional FFmpeg/yt-dlp binaries remain external and must not be relicensed as project code.

## Maintainer decision

`needs_user_decision = false`

The maintainer selected Apache-2.0 for Domain Knowledge. The project metadata uses the SPDX expression `Apache-2.0`, and build verification must confirm that the canonical `LICENSE` is included in distribution artifacts. Publication rights remain the maintainer's responsibility; no concrete ownership conflict is known in the audited scope.

## Required release notices

1. Preserve the canonical project `LICENSE` in source and distribution artifacts.
2. Preserve upstream notices for any future bundled dependency or copied code.
3. Generate an exact dependency lock/SBOM and archive dependency license texts for the release artifact.
4. Audit any model weights separately; code license does not grant model-weight rights.
5. Re-audit any prebuilt yt-dlp/FFmpeg/browser artifact before redistribution.
