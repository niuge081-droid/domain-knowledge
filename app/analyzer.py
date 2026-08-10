from __future__ import annotations

import hashlib
import json
import os
import shutil
import tomllib
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from app.evidence import EvidenceError, validate_evidence_manifest
from app.evidence_view import (
    COMPRESSED_PASS_MAX_CHARS,
    POLICY_VERSION as INPUT_POLICY_VERSION,
    EvidenceViewError,
    build_evidence_view,
    build_preflight,
    route_for_chars,
    segment_evidence_view,
    serialized_input_chars,
)
from app.pipeline import PROJECT_ROOT, PipelineError, utc_now
from app.subprocess_control import ProcessTimeoutError, run_with_wall_timeout


SCHEMA_VERSION = "0.12"
ANALYZER_VERSION = "v0.13.2-evidence-view"
PROMPT_VERSION = "v0.13.2-evidence-view"
DEFAULT_PROMPT_PATH = PROJECT_ROOT / "prompts" / "analyzer-evidence-view-v013.md"
DEFAULT_SCHEMA_PATH = PROJECT_ROOT / "prompts" / "analyzer-v012.schema.json"
DEFAULT_CHUNK_PROMPT_PATH = PROJECT_ROOT / "prompts" / "chunk-analyzer-v013.md"
DEFAULT_CHUNK_SCHEMA_PATH = PROJECT_ROOT / "prompts" / "chunk-analyzer-v013.schema.json"
DEFAULT_SYNTHESIS_PROMPT_PATH = (
    PROJECT_ROOT / "prompts" / "global-synthesizer-v013.md"
)
DEFAULT_REFERENCE_REPAIR_PROMPT_PATH = (
    PROJECT_ROOT / "prompts" / "analyzer-reference-repair-v101.md"
)
DEFAULT_ANALYZER_CONFIG_PATH = PROJECT_ROOT / "config" / "analyzer.toml"
MODEL_PROVIDER = "openai"
MODEL_NAME = "gpt-5.6-sol"
MODEL_REASONING_EFFORT = "medium"
ATTRIBUTION_VALUES = {
    "video_statement",
    "author_opinion",
    "ocr_text",
    "model_synthesis",
    "unverified_claim",
    "uncertain",
}
KNOWLEDGE_TYPES = {
    "definition",
    "method",
    "step",
    "case",
    "opinion",
    "principle",
}
RELATION_TYPES = {
    "about",
    "defines",
    "supports",
    "contradicts",
    "refines",
    "depends_on",
    "causes",
    "applies_to",
    "example_of",
    "part_of",
    "requires",
    "limited_by",
}
NON_KNOWLEDGE_CLASSES = {
    "advertisement",
    "entertainment",
    "personal_life",
}


class AnalyzerError(RuntimeError):
    """Analyzer input or output crossed a P0 evidence or review boundary."""


class InvalidEvidenceReferenceError(AnalyzerError):
    """Analyzer output cited Evidence identifiers absent from its input."""

    def __init__(self, message: str, *, missing_refs: list[str]) -> None:
        super().__init__(message)
        self.missing_refs = tuple(missing_refs)


@dataclass(frozen=True)
class AnalyzerModelConfig:
    provider: str
    model: str
    reasoning_effort: str
    prompt_version: str
    schema_version: str
    input_policy_version: str
    timeout_seconds: int

    def as_dict(self) -> dict[str, str]:
        return {
            "provider": self.provider,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
        }


@dataclass(frozen=True)
class AnalysisArtifacts:
    input_path: Path
    output_path: Path
    draft_path: Path
    metadata_path: Path
    evidence_view_path: Path
    preflight_path: Path
    draft_sha256: str
    evidence_manifest_hash: str


AnalyzerRunner = Callable[[dict[str, Any]], dict[str, Any]]
StructuredRunner = Callable[..., dict[str, Any]]


def load_analyzer_model_config(
    path: Path = DEFAULT_ANALYZER_CONFIG_PATH,
) -> AnalyzerModelConfig:
    try:
        payload = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise AnalyzerError(f"Analyzer 配置无法读取：{path}") from exc
    table = payload.get("analyzer")
    required = {
        "provider",
        "model",
        "reasoning_effort",
        "prompt_version",
        "schema_version",
        "input_policy_version",
        "timeout_seconds",
    }
    if not isinstance(table, dict) or set(table) != required:
        raise AnalyzerError("Analyzer 配置字段不完整或包含未知字段")
    text_fields = required - {"timeout_seconds"}
    values = {key: str(table.get(key) or "").strip() for key in text_fields}
    if any(not value for value in values.values()):
        raise AnalyzerError("Analyzer 配置字段不得为空")
    timeout_seconds = table.get("timeout_seconds")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or not 60 <= timeout_seconds <= 3600
    ):
        raise AnalyzerError(
            "Analyzer timeout_seconds 必须是 60 到 3600 的整数"
        )
    if values["prompt_version"] != PROMPT_VERSION:
        raise AnalyzerError("Analyzer 配置 prompt_version 与代码不一致")
    if values["schema_version"] != SCHEMA_VERSION:
        raise AnalyzerError("Analyzer 配置 schema_version 与代码不一致")
    if values["input_policy_version"] != INPUT_POLICY_VERSION:
        raise AnalyzerError("Analyzer 配置 input_policy_version 与代码不一致")
    return AnalyzerModelConfig(
        **values,
        timeout_seconds=timeout_seconds,
    )


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def file_sha256(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("wb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    content = (
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")
    _atomic_write_bytes(path, content)


def atomic_write_text(path: Path, content: str) -> None:
    _atomic_write_bytes(path, content.encode("utf-8"))


def _project_runtime_path(
    value: str | Path,
    *,
    project_root: Path,
    runtime_root: Path,
) -> Path:
    raw = Path(value)
    candidate = raw.resolve() if raw.is_absolute() else (project_root / raw).resolve()
    try:
        candidate.relative_to(runtime_root.resolve())
    except ValueError as exc:
        raise AnalyzerError("Analyzer 只允许读取项目 runtime 内的标准产物") from exc
    return candidate


def load_evidence_manifest_for_record(
    record: Mapping[str, Any],
    *,
    project_root: Path = PROJECT_ROOT,
    runtime_root: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    resolved_runtime = (runtime_root or project_root / "runtime").resolve()
    value = (record.get("artifacts") or {}).get("evidence_manifest")
    if not value:
        raise AnalyzerError("任务记录缺少标准 Evidence Manifest")
    manifest_path = _project_runtime_path(
        str(value),
        project_root=project_root,
        runtime_root=resolved_runtime,
    )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AnalyzerError("Evidence Manifest 无法读取或不是有效 JSON") from exc
    if not isinstance(manifest, dict):
        raise AnalyzerError("Evidence Manifest 根节点必须是对象")
    try:
        validate_evidence_manifest(manifest)
    except EvidenceError as exc:
        raise AnalyzerError(str(exc)) from exc
    recorded_hash = str(record.get("evidence_manifest_hash") or "")
    manifest_hash = str(manifest.get("manifest_hash") or "")
    if recorded_hash and recorded_hash != manifest_hash:
        raise AnalyzerError("任务记录与 Evidence Manifest 哈希不一致")
    return manifest_path, manifest


def build_analyzer_input(
    record: Mapping[str, Any],
    evidence_manifest: Mapping[str, Any],
    *,
    analyzer_version: str = ANALYZER_VERSION,
    prompt_version: str = PROMPT_VERSION,
    evidence_view_mode: str = "standard",
    prompt_path: Path = DEFAULT_PROMPT_PATH,
) -> dict[str, Any]:
    try:
        validate_evidence_manifest(dict(evidence_manifest))
    except EvidenceError as exc:
        raise AnalyzerError(str(exc)) from exc
    video = record.get("video") or {}
    source = record.get("source") or {}
    classification = record.get("classification") or {}
    quality = record.get("quality") or {}
    model_config = load_analyzer_model_config()
    try:
        evidence_view = build_evidence_view(
            evidence_manifest,
            mode=evidence_view_mode,
        )
    except EvidenceViewError as exc:
        raise AnalyzerError(str(exc)) from exc
    payload = {
        "source": {
            "source_id": str(evidence_manifest.get("source_id") or ""),
            "platform": "douyin",
            "source_url": str(
                video.get("webpage_url") or source.get("input_url") or ""
            ),
            "video_id": str(video.get("id") or ""),
            "title": str(video.get("title") or ""),
            "duration_seconds": float(video.get("duration_seconds") or 0.0),
        },
        "classification": {
            "content_class": str(
                classification.get("content_class") or "uncertain"
            ),
            "content_mode": str(
                classification.get("content_mode") or "unknown"
            ),
            "reasons": list(classification.get("reasons") or []),
            "confidence": float(classification.get("confidence") or 0.0),
        },
        "quality": {
            "transcript": dict(quality.get("transcript") or {}),
            "visual": dict(quality.get("visual") or {}),
        },
        "evidence_manifest": {
            "schema_version": str(evidence_manifest.get("schema_version") or ""),
            "source_id": str(evidence_manifest.get("source_id") or ""),
            "manifest_hash": str(evidence_manifest.get("manifest_hash") or ""),
        },
        "evidence_view": evidence_view,
        "analyzer_version": analyzer_version,
        "prompt_version": prompt_version,
        "schema_version": SCHEMA_VERSION,
        "input_policy_version": INPUT_POLICY_VERSION,
        "model_config": model_config.as_dict(),
    }
    prompt_prefix = (
        prompt_path.read_text(encoding="utf-8")
        if prompt_path.is_file()
        else ""
    )
    preliminary = build_preflight(
        payload,
        manifest=evidence_manifest,
        prompt_prefix=prompt_prefix,
    )
    route = preliminary.route
    if route == "compressed_single_pass" and evidence_view_mode == "standard":
        evidence_view = build_evidence_view(evidence_manifest, mode="compressed")
        payload["evidence_view"] = evidence_view
    payload["preflight"] = preliminary.as_dict()
    for _ in range(4):
        refreshed = build_preflight(
            payload,
            manifest=evidence_manifest,
            prompt_prefix=prompt_prefix,
            route=route,
        ).as_dict()
        if refreshed["input_chars"] == payload["preflight"]["input_chars"]:
            payload["preflight"] = refreshed
            break
        payload["preflight"] = refreshed
    validate_analyzer_input(payload)
    return payload


def validate_analyzer_input(payload: Mapping[str, Any]) -> None:
    required = {
        "source",
        "classification",
        "quality",
        "evidence_manifest",
        "evidence_view",
        "analyzer_version",
        "prompt_version",
        "schema_version",
        "input_policy_version",
        "model_config",
        "preflight",
    }
    if set(payload) != required:
        raise AnalyzerError("Analyzer 输入字段与 v0.12 Schema 不一致")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise AnalyzerError("Analyzer 输入 schema_version 必须为 0.12")
    manifest = payload.get("evidence_manifest")
    if not isinstance(manifest, dict):
        raise AnalyzerError("Analyzer 输入缺少 Evidence Manifest")
    if set(manifest) != {"schema_version", "source_id", "manifest_hash"}:
        raise AnalyzerError("Analyzer 只允许携带 Evidence Manifest 描述符")
    source = payload.get("source")
    if not isinstance(source, dict):
        raise AnalyzerError("Analyzer source 必须为对象")
    if str(source.get("source_id") or "") != str(manifest.get("source_id") or ""):
        raise AnalyzerError("Analyzer source_id 与 Evidence Manifest 不一致")
    evidence_view = payload.get("evidence_view")
    if not isinstance(evidence_view, dict):
        raise AnalyzerError("Analyzer 输入缺少 Evidence View")
    if evidence_view.get("canonical_manifest_hash") != manifest.get("manifest_hash"):
        raise AnalyzerError("Evidence View 与 Canonical Manifest 哈希不一致")
    if evidence_view.get("policy_version") != payload.get("input_policy_version"):
        raise AnalyzerError("Evidence View policy_version 不一致")
    if not isinstance(evidence_view.get("items"), list):
        raise AnalyzerError("Evidence View items 必须是数组")
    for index, item in enumerate(evidence_view["items"]):
        if not isinstance(item, dict):
            raise AnalyzerError(f"Evidence View items[{index}] 必须是对象")
        if set(item) != {
            "time_range",
            "type",
            "text",
            "importance",
            "confidence",
            "canonical_refs",
        }:
            raise AnalyzerError(f"Evidence View items[{index}] 字段不合法")
        if not item["canonical_refs"]:
            raise AnalyzerError(f"Evidence View items[{index}] 缺少 canonical_refs")
    preflight = payload.get("preflight")
    if not isinstance(preflight, dict):
        raise AnalyzerError("Analyzer 输入缺少 Preflight")
    if preflight.get("view_hash") != evidence_view.get("view_hash"):
        raise AnalyzerError("Preflight 与 Evidence View 哈希不一致")


def _require_exact_keys(
    value: Mapping[str, Any],
    required: set[str],
    *,
    label: str,
) -> None:
    if set(value) != required:
        missing = sorted(required - set(value))
        extra = sorted(set(value) - required)
        raise AnalyzerError(
            f"{label} 字段不符合 Schema；missing={missing} extra={extra}"
        )


def _validate_nonempty_string(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AnalyzerError(f"{label} 必须是非空字符串")
    return value.strip()


def _validate_string_list(value: Any, *, label: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise AnalyzerError(f"{label} 必须是字符串数组")
    return [item for item in value]


def _validate_evidence_refs(
    value: Any,
    *,
    known_refs: set[str],
    label: str,
) -> list[str]:
    refs = _validate_string_list(value, label=label)
    if not refs:
        raise AnalyzerError(f"{label} 至少需要一条 Evidence")
    missing = sorted(set(refs) - known_refs)
    if missing:
        raise InvalidEvidenceReferenceError(
            f"{label} 引用了不存在的 Evidence：{missing[0]}",
            missing_refs=missing,
        )
    if len(refs) != len(set(refs)):
        raise AnalyzerError(f"{label} 包含重复 Evidence")
    return refs


def _validate_confidence(value: Any, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AnalyzerError(f"{label} confidence 必须是数字")
    confidence = float(value)
    if not 0.0 <= confidence <= 1.0:
        raise AnalyzerError(f"{label} confidence 必须位于 0 到 1")
    return confidence


def _validate_proposal_status(value: Mapping[str, Any], *, label: str) -> None:
    if value.get("proposal_status") != "proposed":
        raise AnalyzerError(f"{label} proposal_status 只能是 proposed")
    if value.get("human_review_status") != "pending":
        raise AnalyzerError(f"{label} human_review_status 只能是 pending")


def _validate_attribution(value: Any, *, label: str) -> None:
    if value not in ATTRIBUTION_VALUES:
        raise AnalyzerError(f"{label} attribution 无效：{value}")


def validate_analyzer_output(
    payload: Mapping[str, Any],
    evidence_manifest: Mapping[str, Any],
    *,
    content_class: str | None = None,
) -> dict[str, Any]:
    required_top = {
        "source_note",
        "knowledge_units",
        "concepts",
        "candidate_relations",
    }
    _require_exact_keys(payload, required_top, label="Analyzer 输出")
    known_refs = {
        str(item.get("evidence_ref") or "")
        for item in evidence_manifest.get("items") or []
        if str(item.get("evidence_ref") or "")
    }
    if not known_refs:
        raise AnalyzerError("Evidence Manifest 没有可引用的 evidence_ref")

    source_note = payload.get("source_note")
    if not isinstance(source_note, dict):
        raise AnalyzerError("source_note 必须是对象")
    _require_exact_keys(
        source_note,
        {
            "title",
            "summary",
            "core_points",
            "limitations",
            "uncertainties",
            "quality_warnings",
        },
        label="source_note",
    )
    _validate_nonempty_string(source_note.get("title"), label="source_note.title")
    _validate_nonempty_string(
        source_note.get("summary"),
        label="source_note.summary",
    )
    for field in ("limitations", "uncertainties", "quality_warnings"):
        _validate_string_list(source_note.get(field), label=f"source_note.{field}")
    core_points = source_note.get("core_points")
    if not isinstance(core_points, list):
        raise AnalyzerError("source_note.core_points 必须是数组")
    for index, point in enumerate(core_points):
        label = f"source_note.core_points[{index}]"
        if not isinstance(point, dict):
            raise AnalyzerError(f"{label} 必须是对象")
        _require_exact_keys(
            point,
            {"text", "attribution", "evidence_refs"},
            label=label,
        )
        _validate_nonempty_string(point.get("text"), label=f"{label}.text")
        _validate_attribution(point.get("attribution"), label=label)
        _validate_evidence_refs(
            point.get("evidence_refs"),
            known_refs=known_refs,
            label=f"{label}.evidence_refs",
        )

    proposal_lists: dict[str, set[str]] = {
        "knowledge_units": {
            "candidate_id",
            "statement",
            "knowledge_type",
            "attribution",
            "evidence_refs",
            "confidence",
            "proposal_status",
            "human_review_status",
        },
        "concepts": {
            "candidate_id",
            "name",
            "aliases",
            "definition",
            "attribution",
            "evidence_refs",
            "confidence",
            "proposal_status",
            "human_review_status",
        },
        "candidate_relations": {
            "candidate_id",
            "subject_ref",
            "predicate",
            "object_ref",
            "attribution",
            "evidence_refs",
            "confidence",
            "proposal_status",
            "human_review_status",
        },
    }
    for list_name, exact_keys in proposal_lists.items():
        values = payload.get(list_name)
        if not isinstance(values, list):
            raise AnalyzerError(f"{list_name} 必须是数组")
        for index, proposal in enumerate(values):
            label = f"{list_name}[{index}]"
            if not isinstance(proposal, dict):
                raise AnalyzerError(f"{label} 必须是对象")
            _require_exact_keys(proposal, exact_keys, label=label)
            _validate_nonempty_string(
                proposal.get("candidate_id"),
                label=f"{label}.candidate_id",
            )
            _validate_proposal_status(proposal, label=label)
            _validate_attribution(proposal.get("attribution"), label=label)
            _validate_evidence_refs(
                proposal.get("evidence_refs"),
                known_refs=known_refs,
                label=f"{label}.evidence_refs",
            )
            _validate_confidence(proposal.get("confidence"), label=label)
            if list_name == "knowledge_units":
                _validate_nonempty_string(
                    proposal.get("statement"),
                    label=f"{label}.statement",
                )
                if proposal.get("knowledge_type") not in KNOWLEDGE_TYPES:
                    raise AnalyzerError(f"{label} knowledge_type 无效")
            elif list_name == "concepts":
                _validate_nonempty_string(
                    proposal.get("name"),
                    label=f"{label}.name",
                )
                _validate_nonempty_string(
                    proposal.get("definition"),
                    label=f"{label}.definition",
                )
                _validate_string_list(
                    proposal.get("aliases"),
                    label=f"{label}.aliases",
                )
            else:
                _validate_nonempty_string(
                    proposal.get("subject_ref"),
                    label=f"{label}.subject_ref",
                )
                _validate_nonempty_string(
                    proposal.get("object_ref"),
                    label=f"{label}.object_ref",
                )
                if proposal.get("predicate") not in RELATION_TYPES:
                    raise AnalyzerError(f"{label} predicate 无效")

    if content_class in NON_KNOWLEDGE_CLASSES and any(
        payload.get(name)
        for name in ("knowledge_units", "concepts", "candidate_relations")
    ):
        raise AnalyzerError(
            f"{content_class} 默认不得生成知识、概念或关系提案"
        )
    return dict(payload)


def _yaml_string(value: Any) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _attribution_label(value: str) -> str:
    return {
        "video_statement": "视频明确表达",
        "author_opinion": "作者观点",
        "ocr_text": "OCR 原文",
        "model_synthesis": "模型归纳",
        "unverified_claim": "未核验陈述",
        "uncertain": "不确定内容",
    }.get(value, "不确定内容")


def render_source_note(
    analyzer_input: Mapping[str, Any],
    analysis: Mapping[str, Any],
    *,
    review_status: str,
    review_id: str | None = None,
) -> str:
    if review_status not in {"pending", "approved"}:
        raise AnalyzerError(f"Source Note review_status 无效：{review_status}")
    if review_status == "approved" and not review_id:
        raise AnalyzerError("approved Source Note 必须绑定 review_id")
    source = analyzer_input["source"]
    classification = analyzer_input["classification"]
    manifest = analyzer_input["evidence_manifest"]
    source_note = analysis["source_note"]
    rendered_review_id = (
        _yaml_string(review_id)
        if review_id
        else "null"
    )
    lines = [
        "---",
        f"graph_id: {_yaml_string(source['source_id'])}",
        f"source_id: {_yaml_string(source['source_id'])}",
        f"review_id: {rendered_review_id}",
        "type: source",
        "platform: douyin",
        f"video_id: {_yaml_string(source['video_id'])}",
        f"content_mode: {_yaml_string(classification['content_mode'])}",
        f"content_class: {_yaml_string(classification['content_class'])}",
        f"evidence_manifest_hash: {_yaml_string(manifest['manifest_hash'])}",
        f"analyzer_version: {_yaml_string(analyzer_input['analyzer_version'])}",
        f"prompt_version: {_yaml_string(analyzer_input['prompt_version'])}",
        f"schema_version: {_yaml_string(analyzer_input['schema_version'])}",
        f"review_status: {review_status}",
        "external_verification_status: unverified",
        "---",
        "",
        f"# {source_note['title']}",
        "",
    ]
    if review_status == "pending":
        lines.extend(
            [
                "> [!warning] 待人工审核",
                "> 本草稿只依据 Evidence Manifest 生成，尚未写入 Obsidian。",
                "",
            ]
        )
    lines.extend(
        [
            "## 摘要",
            "",
            str(source_note["summary"]),
            "",
            "## 核心内容",
            "",
        ]
    )
    for point in source_note["core_points"]:
        refs = "、".join(f"`{ref}`" for ref in point["evidence_refs"])
        lines.extend(
            [
                f"- {point['text']}",
                f"  - 性质：{_attribution_label(point['attribution'])}",
                f"  - Evidence：{refs}",
            ]
        )
    if not source_note["core_points"]:
        lines.append("- 未提取到有充分证据的核心内容。")

    sections = (
        ("适用边界", "limitations"),
        ("不确定内容", "uncertainties"),
        ("质量警告", "quality_warnings"),
    )
    for heading, field in sections:
        lines.extend(["", f"## {heading}", ""])
        values = source_note[field]
        lines.extend(f"- {value}" for value in values)
        if not values:
            lines.append("- 无。")

    lines.extend(
        [
            "",
            "## 证据与审核状态",
            "",
            f"- Evidence Manifest：`{manifest['manifest_hash']}`",
            f"- Analyzer：`{analyzer_input['analyzer_version']}`",
            f"- Prompt：`{analyzer_input['prompt_version']}`",
            f"- Schema：`{analyzer_input['schema_version']}`",
            "- 外部事实核验：未进行",
            "",
        ]
    )
    return "\n".join(lines)


def materialize_analysis(
    *,
    record_path: Path,
    record: dict[str, Any],
    evidence_manifest: dict[str, Any],
    output: Mapping[str, Any],
    project_root: Path = PROJECT_ROOT,
    runtime_root: Path | None = None,
    analyzer_version: str = ANALYZER_VERSION,
    prompt_version: str = PROMPT_VERSION,
) -> AnalysisArtifacts:
    resolved_runtime = (runtime_root or project_root / "runtime").resolve()
    resolved_record = record_path.resolve()
    try:
        resolved_record.relative_to(resolved_runtime)
    except ValueError as exc:
        raise AnalyzerError("分析记录必须位于项目 runtime 内") from exc
    analyzer_input = build_analyzer_input(
        record,
        evidence_manifest,
        analyzer_version=analyzer_version,
        prompt_version=prompt_version,
    )
    validated = validate_analyzer_output(
        output,
        evidence_manifest,
        content_class=analyzer_input["classification"]["content_class"],
    )
    analysis_dir = resolved_record.parent / "analysis"
    input_path = analysis_dir / "analyzer-input.json"
    output_path = analysis_dir / "analyzer-output.json"
    draft_path = analysis_dir / "source-note-draft.md"
    metadata_path = analysis_dir / "metadata.json"
    evidence_view_path = analysis_dir / "evidence-view.json"
    preflight_path = analysis_dir / "analyzer-preflight.json"
    draft_content = render_source_note(
        analyzer_input,
        validated,
        review_status="pending",
    )
    draft_sha256 = sha256_bytes(draft_content.encode("utf-8"))
    metadata = {
        "schema_version": SCHEMA_VERSION,
        "analyzer_version": analyzer_version,
        "prompt_version": prompt_version,
        "input_policy_version": analyzer_input["input_policy_version"],
        "model": analyzer_input["model_config"]["model"],
        "provider": analyzer_input["model_config"]["provider"],
        "reasoning_effort": analyzer_input["model_config"]["reasoning_effort"],
        "route": analyzer_input["preflight"]["route"],
        "input_chars": analyzer_input["preflight"]["input_chars"],
        "estimated_tokens": analyzer_input["preflight"]["estimated_tokens"],
        "view_hash": analyzer_input["preflight"]["view_hash"],
        "draft_sha256": draft_sha256,
        "evidence_manifest_hash": evidence_manifest["manifest_hash"],
        "created_at": utc_now(),
    }
    atomic_write_json(input_path, analyzer_input)
    atomic_write_json(output_path, validated)
    atomic_write_text(draft_path, draft_content)
    atomic_write_json(metadata_path, metadata)
    atomic_write_json(evidence_view_path, analyzer_input["evidence_view"])
    atomic_write_json(preflight_path, analyzer_input["preflight"])

    def runtime_relative(path: Path) -> str:
        return str(path.resolve().relative_to(resolved_runtime))

    record["analysis"] = {
        "status": "draft",
        "structured_output": runtime_relative(output_path),
        "analyzer_input": runtime_relative(input_path),
        "note_draft": runtime_relative(draft_path),
        "metadata": runtime_relative(metadata_path),
        "evidence_view": runtime_relative(evidence_view_path),
        "preflight": runtime_relative(preflight_path),
        "draft_sha256": draft_sha256,
        "evidence_manifest_hash": evidence_manifest["manifest_hash"],
        "analyzer_version": analyzer_version,
        "prompt_version": prompt_version,
        "schema_version": SCHEMA_VERSION,
        "input_policy_version": analyzer_input["input_policy_version"],
        "model_config": dict(analyzer_input["model_config"]),
        "route": analyzer_input["preflight"]["route"],
        "human_review_required": True,
        "updated_at": utc_now(),
    }
    atomic_write_json(resolved_record, record)
    return AnalysisArtifacts(
        input_path=input_path,
        output_path=output_path,
        draft_path=draft_path,
        metadata_path=metadata_path,
        evidence_view_path=evidence_view_path,
        preflight_path=preflight_path,
        draft_sha256=draft_sha256,
        evidence_manifest_hash=str(evidence_manifest["manifest_hash"]),
    )


def _run_codex_structured(
    *,
    payload: Mapping[str, Any],
    prompt_path: Path,
    schema_path: Path,
    log_path: Path,
    label: str,
) -> dict[str, Any]:
    codex_path = shutil.which("codex")
    if not codex_path:
        raise AnalyzerError("找不到 Codex CLI")
    if not prompt_path.is_file() or not schema_path.is_file():
        raise AnalyzerError(f"找不到 {label} Prompt 或 Schema")
    prompt = (
        prompt_path.read_text(encoding="utf-8").rstrip()
        + "\n\n标准 Analyzer 输入：\n"
        + json.dumps(payload, ensure_ascii=False, sort_keys=True)
        + "\n"
    )
    model_config = payload.get("model_config")
    if not isinstance(model_config, Mapping):
        raise AnalyzerError(f"{label} 缺少 model_config")
    provider = str(model_config.get("provider") or "")
    model = str(model_config.get("model") or "")
    reasoning_effort = str(model_config.get("reasoning_effort") or "")
    if not provider or not model or not reasoning_effort:
        raise AnalyzerError(f"{label} model_config 不完整")
    command = [
        codex_path,
        "exec",
        "--ephemeral",
        "--ignore-user-config",
        "--sandbox",
        "read-only",
        "--color",
        "never",
        "--model",
        model,
        "--config",
        f'model_provider="{provider}"',
        "--config",
        f'model_reasoning_effort="{reasoning_effort}"',
        "--output-schema",
        str(schema_path),
        "-C",
        str(PROJECT_ROOT),
        "-",
    ]
    timeout_seconds = load_analyzer_model_config().timeout_seconds
    try:
        completed = run_with_wall_timeout(
            command,
            cwd=PROJECT_ROOT,
            input_text=prompt,
            timeout_seconds=timeout_seconds,
        )
    except ProcessTimeoutError as exc:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            log_path,
            "\n".join(
                [
                    f"label={label}",
                    f"model={model}",
                    f"provider={provider}",
                    f"reasoning_effort={reasoning_effort}",
                    f"input_chars={len(prompt)}",
                    f"timeout_seconds={timeout_seconds}",
                    "exit_code=timeout",
                    exc.stderr,
                ]
            ),
        )
        raise AnalyzerError(
            f"{label} 超过 {timeout_seconds} 秒，已终止模型进程"
        ) from exc
    log_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        log_path,
        "\n".join(
            [
                f"label={label}",
                f"model={model}",
                f"provider={provider}",
                f"reasoning_effort={reasoning_effort}",
                f"input_chars={len(prompt)}",
                f"exit_code={completed.returncode}",
                completed.stderr,
            ]
        ),
    )
    if completed.returncode != 0:
        raise AnalyzerError(f"{label} 执行失败")
    try:
        output = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise AnalyzerError(f"{label} 未返回有效 JSON") from exc
    if not isinstance(output, dict):
        raise AnalyzerError(f"{label} 输出不是对象")
    return output


def _chunk_payload(
    analyzer_input: Mapping[str, Any],
    chunk: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "source": dict(analyzer_input["source"]),
        "classification": dict(analyzer_input["classification"]),
        "quality": dict(analyzer_input["quality"]),
        "chunk": dict(chunk),
        "input_policy_version": analyzer_input["input_policy_version"],
        "model_config": dict(analyzer_input["model_config"]),
    }


def _synthesis_payload(
    analyzer_input: Mapping[str, Any],
    chunks: list[Mapping[str, Any]],
) -> dict[str, Any]:
    return {
        "source": dict(analyzer_input["source"]),
        "classification": dict(analyzer_input["classification"]),
        "quality": dict(analyzer_input["quality"]),
        "chunk_results": [
            {
                key: value
                for key, value in chunk.items()
                if not str(key).startswith("_")
            }
            for chunk in chunks
        ],
        "input_policy_version": analyzer_input["input_policy_version"],
        "model_config": dict(analyzer_input["model_config"]),
        "output_contract": {
            "schema_version": SCHEMA_VERSION,
            "proposal_status": "proposed",
            "human_review_status": "pending",
        },
    }


def _representative_chunk_refs(
    chunk: Mapping[str, Any],
    *,
    max_refs: int = 64,
) -> list[str]:
    by_importance: dict[str, list[str]] = {
        "high": [],
        "medium": [],
        "low": [],
    }
    seen: set[str] = set()
    for item in chunk.get("items") or []:
        if not isinstance(item, Mapping):
            continue
        importance = str(item.get("importance") or "low")
        target = by_importance.get(importance, by_importance["low"])
        for ref in item.get("canonical_refs") or []:
            if isinstance(ref, str) and ref not in seen:
                seen.add(ref)
                target.append(ref)
                break
    ordered = (
        by_importance["high"]
        + by_importance["medium"]
        + by_importance["low"]
    )
    if len(ordered) <= max_refs:
        return ordered
    if max_refs == 1:
        return [ordered[0]]
    return [
        ordered[round(index * (len(ordered) - 1) / (max_refs - 1))]
        for index in range(max_refs)
    ]


def _chunk_input_sha256(
    payload: Mapping[str, Any],
    *,
    prompt_path: Path,
    schema_path: Path,
) -> str:
    identity = {
        "payload": dict(payload),
        "prompt_sha256": file_sha256(prompt_path),
        "schema_sha256": file_sha256(schema_path),
        "analyzer_version": ANALYZER_VERSION,
    }
    return sha256_bytes(
        json.dumps(
            identity,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )


def _load_cached_chunk_result(
    path: Path,
    *,
    expected_input_sha256: str,
) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("_chunk_input_sha256") != expected_input_sha256:
        return None
    required_strings = {"summary"}
    required_arrays = {
        "key_points",
        "methods",
        "examples",
        "numbers",
        "entities",
        "risks",
    }
    if any(not isinstance(payload.get(key), str) for key in required_strings):
        return None
    if any(
        not isinstance(payload.get(key), list)
        or any(not isinstance(value, str) for value in payload[key])
        for key in required_arrays
    ):
        return None
    return payload


def _chunk_with_items(
    chunk: Mapping[str, Any],
    items: list[Mapping[str, Any]],
) -> dict[str, Any]:
    copied_items = [dict(item) for item in items]
    refs = sorted(
        {
            ref
            for item in copied_items
            for ref in item.get("canonical_refs") or []
            if isinstance(ref, str)
        }
    )
    return {
        "chunk_id": str(chunk.get("chunk_id") or ""),
        "time_range": str(chunk.get("time_range") or ""),
        "items": copied_items,
        "canonical_refs": refs,
    }


def _fit_segmented_chunks_to_budget(
    analyzer_input: Mapping[str, Any],
    chunks: list[Mapping[str, Any]],
    *,
    prompt_prefix: str,
    max_chars: int = COMPRESSED_PASS_MAX_CHARS,
) -> list[dict[str, Any]]:
    fitted: list[dict[str, Any]] = []

    def append_fitted(chunk: Mapping[str, Any]) -> None:
        if (
            serialized_input_chars(
                _chunk_payload(analyzer_input, chunk),
                prompt_prefix,
            )
            <= max_chars
        ):
            fitted.append(dict(chunk))
            return
        items = [
            dict(item)
            for item in chunk.get("items") or []
            if isinstance(item, Mapping)
        ]
        if len(items) <= 1:
            raise AnalyzerError(
                f"{chunk.get('chunk_id') or 'chunk'} 单条证据超过分段输入预算"
            )
        midpoint = len(items) // 2
        append_fitted(_chunk_with_items(chunk, items[:midpoint]))
        append_fitted(_chunk_with_items(chunk, items[midpoint:]))

    for chunk in chunks:
        append_fitted(chunk)
    for index, chunk in enumerate(fitted, 1):
        chunk["chunk_id"] = f"chunk-{index:03d}"
    return fitted


def _without_evidence_refs(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _without_evidence_refs(item)
            for key, item in value.items()
            if key != "evidence_refs"
        }
    if isinstance(value, list):
        return [_without_evidence_refs(item) for item in value]
    return value


def _known_input_refs(analyzer_input: Mapping[str, Any]) -> set[str]:
    refs: set[str] = set()
    for item in (analyzer_input.get("evidence_view") or {}).get("items") or []:
        if not isinstance(item, Mapping):
            continue
        refs.update(
            str(ref)
            for ref in item.get("canonical_refs") or []
            if isinstance(ref, str) and ref
        )
    return refs


def _reference_repair_evidence(
    analyzer_input: Mapping[str, Any],
    missing_refs: tuple[str, ...],
) -> list[dict[str, Any]]:
    prefixes = {
        ref.rsplit("/", 1)[0]
        for ref in missing_refs
        if "/" in ref
    }
    all_items: list[dict[str, Any]] = []
    matched: list[dict[str, Any]] = []
    for item in (analyzer_input.get("evidence_view") or {}).get("items") or []:
        if not isinstance(item, Mapping):
            continue
        refs = [
            str(ref)
            for ref in item.get("canonical_refs") or []
            if isinstance(ref, str) and ref
        ]
        compact = {
            "text": str(item.get("text") or "")[:600],
            "canonical_refs": refs,
        }
        all_items.append(compact)
        if any(ref.rsplit("/", 1)[0] in prefixes for ref in refs):
            matched.append(compact)
    return (matched or all_items)[:200]


def _validate_or_repair_evidence_refs(
    output: dict[str, Any],
    *,
    analyzer_input: dict[str, Any],
    call: StructuredRunner,
    schema_path: Path,
    log_path: Path,
) -> dict[str, Any]:
    known_refs = _known_input_refs(analyzer_input)
    manifest = {
        "items": [
            {"evidence_ref": ref}
            for ref in sorted(known_refs)
        ]
    }
    try:
        return validate_analyzer_output(
            output,
            manifest,
            content_class=str(
                analyzer_input["classification"]["content_class"]
            ),
        )
    except InvalidEvidenceReferenceError as exc:
        repaired = call(
            payload={
                "original_output": deepcopy(output),
                "invalid_evidence_refs": list(exc.missing_refs),
                "allowed_evidence": _reference_repair_evidence(
                    analyzer_input,
                    exc.missing_refs,
                ),
                "model_config": dict(analyzer_input["model_config"]),
            },
            prompt_path=DEFAULT_REFERENCE_REPAIR_PROMPT_PATH,
            schema_path=schema_path,
            log_path=log_path.with_name(
                log_path.stem + "-reference-repair.log"
            ),
            label="Analyzer Reference Repair",
        )
        if _without_evidence_refs(repaired) != _without_evidence_refs(output):
            raise AnalyzerError(
                "Evidence 引用修复越界：除 evidence_refs 外的内容发生变化"
            )
        return validate_analyzer_output(
            repaired,
            manifest,
            content_class=str(
                analyzer_input["classification"]["content_class"]
            ),
        )


def run_codex_analyzer(
    analyzer_input: dict[str, Any],
    *,
    prompt_path: Path = DEFAULT_PROMPT_PATH,
    schema_path: Path = DEFAULT_SCHEMA_PATH,
    chunk_prompt_path: Path = DEFAULT_CHUNK_PROMPT_PATH,
    chunk_schema_path: Path = DEFAULT_CHUNK_SCHEMA_PATH,
    synthesis_prompt_path: Path = DEFAULT_SYNTHESIS_PROMPT_PATH,
    log_path: Path,
    structured_runner: StructuredRunner | None = None,
) -> dict[str, Any]:
    validate_analyzer_input(analyzer_input)
    call = structured_runner or _run_codex_structured
    route = str(analyzer_input["preflight"]["route"])
    if route in {"single_pass", "compressed_single_pass"}:
        output = call(
            payload=analyzer_input,
            prompt_path=prompt_path,
            schema_path=schema_path,
            log_path=log_path,
            label=f"Analyzer/{route}",
        )
        return _validate_or_repair_evidence_refs(
            output,
            analyzer_input=analyzer_input,
            call=call,
            schema_path=schema_path,
            log_path=log_path,
        )
    if route != "segmented":
        raise AnalyzerError(f"未知 Analyzer route：{route}")
    chunks = segment_evidence_view(
        analyzer_input["evidence_view"],
        duration_seconds=float(analyzer_input["source"]["duration_seconds"]),
    )
    if not chunks:
        raise AnalyzerError("Segment Analyzer 未生成任何时间分段")
    prompt_prefix = chunk_prompt_path.read_text(encoding="utf-8")
    chunks = _fit_segmented_chunks_to_budget(
        analyzer_input,
        chunks,
        prompt_prefix=prompt_prefix,
    )
    chunk_results: list[dict[str, Any]] = []
    chunk_dir = log_path.parent.parent / "chunks"
    for chunk in chunks:
        chunk_id = str(chunk["chunk_id"])
        payload = _chunk_payload(analyzer_input, chunk)
        if serialized_input_chars(payload, prompt_prefix) > COMPRESSED_PASS_MAX_CHARS:
            raise AnalyzerError(f"{chunk_id} 压缩后仍超过分段输入预算")
        chunk_path = chunk_dir / f"{chunk_id}.json"
        input_sha256 = _chunk_input_sha256(
            payload,
            prompt_path=chunk_prompt_path,
            schema_path=chunk_schema_path,
        )
        result = _load_cached_chunk_result(
            chunk_path,
            expected_input_sha256=input_sha256,
        )
        if result is None:
            result = call(
                payload=payload,
                prompt_path=chunk_prompt_path,
                schema_path=chunk_schema_path,
                log_path=chunk_dir / f"{chunk_id}.log",
                label=f"Chunk Analyzer/{chunk_id}",
            )
        result["chunk_id"] = chunk_id
        result["time_range"] = chunk["time_range"]
        result["canonical_refs"] = _representative_chunk_refs(chunk)
        result["_chunk_input_sha256"] = input_sha256
        atomic_write_json(chunk_path, result)
        chunk_results.append(result)
    synthesis_payload = _synthesis_payload(analyzer_input, chunk_results)
    synthesis_chars = serialized_input_chars(
        synthesis_payload,
        synthesis_prompt_path.read_text(encoding="utf-8"),
    )
    if synthesis_chars > COMPRESSED_PASS_MAX_CHARS:
        raise AnalyzerError("Global Synthesizer 输入超过安全预算")
    output = call(
        payload=synthesis_payload,
        prompt_path=synthesis_prompt_path,
        schema_path=schema_path,
        log_path=log_path,
        label="Global Synthesizer/segmented",
    )
    return _validate_or_repair_evidence_refs(
        output,
        analyzer_input=analyzer_input,
        call=call,
        schema_path=schema_path,
        log_path=log_path,
    )


def analyze_record_with_runner(
    *,
    record_path: Path,
    runner: AnalyzerRunner,
    project_root: Path = PROJECT_ROOT,
    runtime_root: Path | None = None,
) -> AnalysisArtifacts:
    resolved_runtime = (runtime_root or project_root / "runtime").resolve()
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AnalyzerError("任务记录无法读取或不是有效 JSON") from exc
    if not isinstance(record, dict):
        raise AnalyzerError("任务记录根节点必须是对象")
    _, evidence_manifest = load_evidence_manifest_for_record(
        record,
        project_root=project_root,
        runtime_root=resolved_runtime,
    )
    analyzer_input = build_analyzer_input(record, evidence_manifest)
    analysis_dir = record_path.resolve().parent / "analysis"
    atomic_write_json(analysis_dir / "analyzer-input.json", analyzer_input)
    atomic_write_json(
        analysis_dir / "evidence-view.json",
        analyzer_input["evidence_view"],
    )
    atomic_write_json(
        analysis_dir / "analyzer-preflight.json",
        analyzer_input["preflight"],
    )
    output = runner(analyzer_input)
    return materialize_analysis(
        record_path=record_path,
        record=record,
        evidence_manifest=evidence_manifest,
        output=output,
        project_root=project_root,
        runtime_root=resolved_runtime,
    )


def pipeline_error(error: AnalyzerError) -> PipelineError:
    return PipelineError("analysis", str(error))
