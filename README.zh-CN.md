# Domain Knowledge

**Domain Knowledge 将碎片化媒体内容转化为可阅读、可审核、可连接、可持续积累的 Obsidian 知识网络。**

Domain Knowledge 将碎片化媒体内容整理为可阅读的 Source Note 和可复用的 Canonical Knowledge Anchors。公共核心采用本地优先设计，不依赖微信、OpenClaw、私人数据库、私人 Vault 或 Codex 登录会话。

> 当前状态：本地 `v0.1.0` Public Beta Release Candidate，尚未创建 Tag、Push 或公开发布。离线合成 Demo 已验证；自动 ASR/OCR 和 URL 获取仍属于可选适配器工作。

## 它解决的不是“再做一份摘要”

| 普通视频摘要 | Domain Knowledge |
|---|---|
| 单个孤立摘要 | Source Note + 可复用 Canonical Anchors |
| 难以核对来源 | 明确 Evidence 区域与审核警告 |
| 文件彼此断开 | 100% 可解析 WikiLinks 与 Backlinks 兼容结构 |
| 数据位置不透明 | 可配置的本地数据目录与 Obsidian Vault |

## 运行已验证的离线 Demo

要求 Python 3.12 或 3.13。核心 Demo 不需要第三方运行依赖，也不需要 API Key。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --no-deps .

domain-knowledge init \
  --config ./local/config.toml \
  --data-dir ./local/data \
  --vault ./local/vault

domain-knowledge doctor --config ./local/config.toml
domain-knowledge ingest demo --config ./local/config.toml
domain-knowledge status --config ./local/config.toml
```

输出结构：

```text
local/vault/
├── 10-Sources/
│   └── Synthetic RAG Retrieval Pipeline.md
└── 20-Canonical-Anchors/
    ├── BM25.md
    ├── Reranking.md
    └── Retrieval-Augmented Generation.md
```

生成结果包含 6 个 WikiLinks，6 个全部解析。由同一 Pipeline 实际生成的示例位于 [`examples/demo-vault/`](examples/demo-vault/)。

## Public CLI

```text
domain-knowledge init
domain-knowledge doctor
domain-knowledge ingest <source>
domain-knowledge status [job-id]
```

| 命令 | 作用 |
|---|---|
| `init` | 创建隔离 TOML 配置、Job 数据目录和 Obsidian 兼容 Vault 目录 |
| `doctor` | 对 Python、配置、存储、Provider、FFmpeg、ASR、OCR 和私人适配器输出 `PASS/WARNING/FAIL` |
| `ingest` | 执行公共 Pipeline，生成 Source Note 和 Canonical Anchors |
| `status` | 只读取公共数据目录中的 JSON Job 记录 |

`doctor` 只报告 Credential 环境变量是否已配置，不会打印值、前缀或后缀。

## 当前支持的输入

| 输入 | 当前状态 | 命令 |
|---|---|---|
| 内置合成 Evidence | 已验证 | `domain-knowledge ingest demo` |
| 合成或明确可公开的 Evidence JSON | 支持 | `domain-knowledge ingest example.json` |
| 本地媒体 + 明确 Evidence Sidecar | 支持输入边界 | `domain-knowledge ingest lesson.mp4 --evidence lesson.evidence.json` |
| 自动本地 ASR/OCR | 可选依赖；不属于已验证离线 Demo | 见[架构说明](docs/architecture.md) |
| URL 获取 | Public Core 暂时禁用 | Demo 不需要任何 Cookie |

本地媒体命令会验证并计算媒体指纹，转写/OCR 证据由显式 Sidecar 提供。它**不代表**已经自动执行 ASR 或 OCR。

## 数据流

```mermaid
flowchart TD
    A["合成 Evidence 或本地媒体 + 显式 Evidence"] --> B["Public Input Adapter"]
    B --> C["Fixture Provider 或显式 OpenAI Provider"]
    C --> D["经过 Schema 校验的 Source Note Analysis"]
    D --> E["Canonical Anchor Renderer"]
    E --> F["Obsidian 兼容 Markdown Vault"]
    F --> G["WikiLink Resolution Gate"]
```

原有高级模块仍保留媒体、Evidence、审核和投影实现，但默认公共命令不会调用它们。微信/OpenClaw 和 Codex CLI 是禁用的私人/Legacy Adapter，不是 Public Core 前置条件。

## 可选 OpenAI Provider

默认 `fixture` Provider 完全离线。如需主动选择 OpenAI Provider：

```bash
python -m pip install ".[openai]"
export OPENAI_API_KEY=YOUR_API_KEY_HERE
```

并修改本地配置：

```toml
[provider]
name = "openai"
model = "YOUR_MODEL_NAME"
credential_env = "OPENAI_API_KEY"
```

该 Provider 会把配置中的 Source Metadata 和 Evidence 文本发送至 OpenAI Responses API，并设置 `store=false`；输出必须通过 JSON Schema。公共 CI 不保存真实凭证，因此不执行在线集成测试。使用真实内容前请阅读 [OpenAI API 文档](https://platform.openai.com/docs/api-reference/responses)与[`docs/privacy.md`](docs/privacy.md)。

## 数据存放位置

`init` 会显示实际创建路径。默认值：

| 数据 | 默认位置 |
|---|---|
| 配置 | `$XDG_CONFIG_HOME/domain-knowledge/config.toml` 或 `~/.config/domain-knowledge/config.toml` |
| Job 记录 | `$XDG_DATA_HOME/domain-knowledge/jobs/` 或 `~/.local/share/domain-knowledge/jobs/` |
| Demo Vault | `<data-dir>/vault/` |
| API 凭证 | 环境变量或外部 Secret Manager；`init` 不写入 |

所有路径均可配置。卸载和数据删除见 [`docs/installation.md`](docs/installation.md)。

## 文档

- [架构](docs/architecture.md)
- [安装、验证与卸载](docs/installation.md)
- [配置与 Provider](docs/configuration.md)
- [隐私和外部数据流](docs/privacy.md)
- [安全模型](docs/security.md)
- [排障](docs/troubleshooting.md)
- [安全 Demo 录制脚本](docs/demo-script.md)
- [English README](README.md)

## 开发验证

```bash
python -m unittest discover -s tests -v
python tools/public_safety_scan.py --root . --output /tmp/public-safety.json
gitleaks dir --no-banner --redact .
```

CI 已准备 Python 3.12/3.13 测试、语法检查、包构建、CLI Smoke Test、项目定向隐私扫描和 Gitleaks。贡献说明见 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

## 当前限制

- 已验证 Demo 从合成 Evidence 开始，不是自动转写真实视频。
- URL 获取在具备无凭证公共适配器及独立隐私测试前保持禁用。
- 自动 ASR 目前通过可选 `mlx-whisper` 依赖，主要面向 Apple Silicon。
- OCR 使用 macOS 的可选 Apple Vision Adapter；不宣传跨平台 OCR。
- Source Note 带明确审核警告，但 Public CLI 暂未提供交互式审核命令。
- 在 GitHub Launch Review 明确批准 Remote、Tag、Push 或 Release 前，本项目保持本地 Release Candidate 状态。

## License

Domain Knowledge 采用 [Apache License 2.0](LICENSE)。依赖和再分发边界记录于 [`docs/public-release/license-audit.md`](docs/public-release/license-audit.md)。
