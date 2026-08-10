# Dependency Inventory

## Runtime model

The verified offline public core has **zero third-party Python runtime dependencies**. Optional extras activate non-core providers/adapters and are never bundled into this source tree.

## Direct Python dependencies

| Package | Version / constraint | Purpose | Required? | Install source | License | Bundled or runtime | Risk / notes |
|---|---|---|---|---|---|---|---|
| Python | `>=3.12` | Core runtime | required | [python.org](https://www.python.org/) | PSF License v2 + incorporated notices | runtime | CI covers 3.12/3.13 |
| setuptools | `>=77` | PEP 517 build backend | build-only | [PyPI](https://pypi.org/project/setuptools/) | MIT | build-time | Not imported at runtime |
| openai | `>=2.0,<3.0` | Optional OpenAI Responses API provider | optional | [official SDK](https://github.com/openai/openai-python) | Apache-2.0 | runtime, not bundled | Online integration needs user credential; public CI does not call it |
| mlx-whisper | `==0.4.3` | Optional Apple Silicon ASR | optional | [MLX examples](https://github.com/ml-explore/mlx-examples/tree/main/whisper) | MIT | runtime, not bundled | Downloads/loads model weights; not used by verified demo |
| playwright | `==1.61.0` | Retained optional browser acquisition dependency | optional | [official repo](https://github.com/microsoft/playwright-python) | Apache-2.0 | runtime, not bundled | Browser binaries are separate downloads; URL public adapter remains disabled |
| yt-dlp | `==2026.7.4` | Retained optional media acquisition dependency | optional | [official repo](https://github.com/yt-dlp/yt-dlp) | Unlicense for source/wheel; some distributed executables bundle differently licensed code | runtime, not bundled | Do not redistribute a prebuilt executable without auditing that artifact |

## Direct transitive groups

These packages are resolved by pip only when the corresponding extra is installed. They are not copied or vendored here.

| Parent | Declared transitive dependencies observed from package metadata |
|---|---|
| `openai` | `httpx`, `pydantic`, `typing-extensions`, `anyio`, `distro`, `sniffio`, `tqdm`, `jiter` |
| `mlx-whisper` | `mlx>=0.11`, `numba`, `numpy`, `torch`, `tqdm`, `more-itertools`, `tiktoken`, `huggingface_hub`, `scipy` |
| `playwright` | `pyee>=13,<14`, `greenlet>=3.1.1,<4` |
| `yt-dlp` | Core wheel has no unconditional dependency in the inspected metadata; optional extras add networking, crypto, JavaScript-runtime, and browser/keyring packages |

A locked release SBOM is deferred until the public license and Git release target are approved. The final release gate must resolve exact transitive versions and capture their license files.

## System dependencies and external tools

| Component | Version / constraint | Purpose | Required? | License/source | Bundled? | Notes |
|---|---|---|---|---|---|---|
| FFmpeg + ffprobe | user-installed | Media probe/extraction | optional | [FFmpeg legal page](https://ffmpeg.org/legal.html); LGPL-2.1+ or GPL depending build | no | User must inspect their build configuration |
| Swift compiler + Apple Vision | OS/toolchain supplied | macOS OCR adapter | optional | Apple/Swift platform terms | no | No Apple framework code is copied into the project |
| Obsidian | user-installed application | View/edit output Vault | optional | external application | no | Markdown can be read without Obsidian |
| Gitleaks CLI | `8.30.1` | Secret scanning | development/CI | [official repo](https://github.com/gitleaks/gitleaks), Homebrew formula reports MIT | no | CLI used; `gitleaks-action` intentionally excluded |
| GitHub Actions checkout/setup-python | `v4` / `v5` | CI bootstrap after publication | development/CI | official GitHub Actions repositories | no | CI definition reviewed locally; no remote workflow run |

## Node and services

- Node dependencies: none.
- Required cloud services: none for the offline fixture demo.
- Optional service: OpenAI API when explicitly configured.
- Private Gateway/OpenClaw/WeChat/Codex session: not a public dependency.

## Install groups

```text
core      pip install --no-deps -e .
openai    pip install -e ".[openai]"
media     pip install -e ".[media]"
url       pip install -e ".[url]"  (dependency only; public URL entry remains disabled)
```
