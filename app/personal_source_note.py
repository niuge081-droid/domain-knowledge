from __future__ import annotations

import argparse
import copy
import difflib
import hashlib
import json
import os
import re
import shutil
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from app.analyzer import load_analyzer_model_config
from app.knowledge_anchors import (
    KnowledgeAnchorRegistry,
    normalize_anchor_name,
    reader_anchor_text,
    render_related_anchors,
    resolve_personal_output_anchors,
)
from app.personal_note import (
    atomic_write_json,
    atomic_write_text,
    file_sha256,
    load_json_object,
    payload_sha256,
)
from app.subprocess_control import ProcessTimeoutError, run_with_wall_timeout


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RUNTIME_ROOT = PROJECT_ROOT / "runtime"
DEFAULT_OUTPUT_ROOT = DEFAULT_RUNTIME_ROOT / "personal-source-note-candidates"
DEFAULT_PROMPT = PROJECT_ROOT / "prompts" / "personal-source-note-v013-final.md"
VAULT_ROOT = Path(
    os.environ.get("DOUYIN_KNOWLEDGE_VAULT", str(PROJECT_ROOT / "vault"))
).expanduser()
CONTRACT_VERSION = "v0.13-personal-source-note.2"
RENDERER_VERSION = "v0.13-personal-source-renderer.2"
PROMPT_VERSION = "v0.13-personal-source-prompt.2"
DEFAULT_MINIMUM_WEIGHTED_COVERAGE = 0.80
MEDIUM_MINIMUM_WEIGHTED_COVERAGE = 0.80
EXTENDED_MINIMUM_WEIGHTED_COVERAGE = 0.50
MEDIUM_VIDEO_SECONDS = 15 * 60
EXTENDED_VIDEO_SECONDS = 60 * 60

FORBIDDEN_READER_MARKERS = (
    "Evidence Ref",
    "Evidence：",
    "evidence_ref",
    "Frame ID",
    "OCR ID",
    "Manifest Hash",
    "Review ID",
    "SRC-DY-",
    "FRM-",
    "EVD-",
    "证据充分性",
    "审核结论",
)
GENERIC_LINKS = {
    "视频",
    "作者",
    "内容",
    "方法",
    "平台",
    "工具",
    "数据",
    "岗位",
    "知识",
    "学习",
}
UNSAFE_RECOMMENDATION = re.compile(
    r"(建议|推荐|应该|值得).{0,8}(购买|买入|下单|部署|订阅|付费)"
)
NEGATED_RECOMMENDATION = re.compile(
    r"(?:不|并非|不是|不等于|不构成|不能视为|不代表)"
    r".{0,6}$"
)
AUTHOR_ATTRIBUTION_MARKER = re.compile(
    r"("
    r"(?:作者|发言者|受访者|讲述者|视频作者)"
    r"(?:"
    r"(?:还|也|进一步|明确|特别|据此)?"
    r"(?:认为|建议|声称|称|提出|解释|指出|强调|提醒|主张|判断|"
    r"反对|批评|要求|给出(?:了)?|把|将|用|以|区分|归纳|定义)"
    r"|的(?:核心|主要|首要|个人)?(?:观点|判断|建议|主张)(?:是|为)?"
    r"|给[^。；\n]{0,40}的(?:核心|主要|首要)?建议(?:是|为)?"
    r"|针对[^。；\n]{0,40}的(?:个人)?(?:观点|判断|建议|主张)"
    r")"
    r"|视频建议"
    r")"
)
RELAYED_AUTHOR_ATTRIBUTION_MARKER = re.compile(
    r"(?:作者|视频)"
    r"(?:还|也|进一步|明确|特别|据此)?"
    r"转述[^。；\n]{0,32}"
    r"(?:认为|观点|判断|建议|主张|反思|表态)"
)
UNVERIFIED_ATTRIBUTION_MARKER = re.compile(
    r"("
    r"(?:视频|原视频)"
    r"(?:还|也|进一步|明确|特别|据此|随后|同时)?"
    r"(?:称|提出|表示|认为|主张|声称|以|引用|转述|指出|强调|提醒|"
    r"通过|将|把|列为|给出|提到|展示|呈现)"
    r"|(?:故事|叙事|情节)(?:将|把|呈现|描述|描绘|塑造|设定)"
    r"|画面显示|画面展示"
    r"|画面中(?:的)?(?:个人)?(?:叙述|文字|信息|说明)(?:称|显示|表明|提到)"
    r"|(?:来自|源自)(?:原)?视频(?:画面|内容|说法|表述)"
    r"|(?:视频|原视频)(?:画面|内容)?(?:中|中的)?(?:展示|给出|呈现)"
    r"|(?:作者|发言者|受访者|讲述者|视频作者)"
    r"(?:还|也|进一步|明确|特别|据此)?"
    r"(?:称|提出|表示|认为|主张|声称|指出|强调|提醒)"
    r")"
)
VISUAL_ATTRIBUTION_MARKER = re.compile(
    r"(?:[^。；\n]{0,20})?"
    r"(?:画面|界面)"
    r"(?:中|上|里)?"
    r"(?:还|也|同时|则)?"
    r"(?:展示|显示|出现|可见|强调|要求|将|把|给出|列出|描述|呈现|标注|写明|以)"
)
NUMBER_TERM = re.compile(r"\d+(?:\.\d+)?%?")
LATIN_TERM = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9.+_-]{1,24}"
    r"(?<![.+_-])(?![A-Za-z0-9_])"
)
METHOD_MARKERS = re.compile(r"(第[一二三四五六七八九十\\d]+步|流程|步骤|教程|指南)")
IMPORTANT_OCR_MARKERS = (
    "HR",
    "AI",
)
OCR_ATTRIBUTION_PREFIX = re.compile(
    r"^(?:画面|界面)\s*OCR\s*(?:原文|文字|结果)?\s*"
    r"(?:为|是|显示|呈现)?[：:，,\s]*",
    re.IGNORECASE,
)
TRANSCRIPT_CORRECTIONS: dict[str, str] = {}


class PersonalSourceNoteError(RuntimeError):
    """The personal Source Note candidate violated its isolated contract."""


class CandidateGenerationTimeout(PersonalSourceNoteError):
    """The isolated candidate generator timed out and may be retried."""

    error_kind = "candidate_generation_timeout"
    retryable = True

    def __init__(
        self,
        timeout_seconds: int,
        *,
        timeout_type: str = "no_output_timeout",
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.timeout_type = timeout_type
        super().__init__(
            "candidate_generation_timeout: "
            f"Personal Source Note 生成超时（{timeout_seconds} 秒，可重试）"
        )


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_text(value: Any) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    for source, target in TRANSCRIPT_CORRECTIONS.items():
        text = text.replace(source, target)
    return text


def _safe_component(value: str) -> str:
    result = "".join(
        character
        for character in value
        if character.isalnum() or character in {"-", "_"}
    )
    if not result:
        raise PersonalSourceNoteError("source_id 无法形成安全目录名")
    return result


def _ensure_child(path: Path, root: Path, label: str) -> Path:
    resolved = path.expanduser().resolve()
    try:
        resolved.relative_to(root.expanduser().resolve())
    except ValueError as exc:
        raise PersonalSourceNoteError(f"{label} 越出允许目录：{resolved}") from exc
    return resolved


def _anchor(
    anchor_id: str,
    *,
    text: str,
    kind: str,
    attribution: str,
    weight: int,
    required: bool,
    source_refs: Iterable[str] = (),
) -> dict[str, Any]:
    return {
        "anchor_id": anchor_id,
        "text": _clean_text(text),
        "kind": kind,
        "attribution": attribution,
        "weight": weight,
        "required": required,
        "source_refs": [str(value) for value in source_refs if str(value).strip()],
    }


def _group_transcript(segments: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    meaningful = [
        _clean_text(item.get("text"))
        for item in segments
        if _clean_text(item.get("text"))
    ]
    result: list[dict[str, Any]] = []
    for start in range(0, len(meaningful), 4):
        text = "，".join(
            value.rstrip("。！？；，") for value in meaningful[start : start + 4]
        )
        if len(text) < 8:
            continue
        result.append(
            _anchor(
                f"T{len(result) + 1:02d}",
                text=text + "。",
                kind="transcript",
                attribution="source_content",
                weight=2,
                required=False,
            )
        )
    return result


def select_transcript_anchors(
    anchors: list[dict[str, Any]],
    *,
    duration_seconds: Any,
) -> list[dict[str, Any]]:
    """Keep long-video Personal input bounded while sampling the full timeline."""

    band = coverage_policy(duration_seconds)["duration_band"]
    maximum = 32 if band == "long" else 40 if band == "extended" else None
    if maximum is None or len(anchors) <= maximum:
        return anchors
    last_index = len(anchors) - 1
    selected_indexes = [
        round(position * last_index / (maximum - 1))
        for position in range(maximum)
    ]
    return [
        {
            **anchors[source_index],
            "anchor_id": f"T{position + 1:02d}",
        }
        for position, source_index in enumerate(selected_indexes)
    ]


def _normalize_ocr_key(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.lower())


def select_visual_anchors(
    frames: list[Mapping[str, Any]],
    *,
    maximum: int = 20,
) -> list[dict[str, Any]]:
    observations: list[tuple[str, float]] = []
    for frame in frames:
        for item in frame.get("observations") or []:
            if not isinstance(item, Mapping):
                continue
            text = _clean_text(item.get("text"))
            if not 3 <= len(text) <= 100:
                continue
            if re.search(r"(https?://|www\.|\.com/|guid=|code=)", text, re.I):
                continue
            confidence = float(item.get("confidence") or 0)
            observations.append((text, confidence))
    counts = Counter(_normalize_ocr_key(text) for text, _ in observations)
    selected: list[tuple[int, float, str]] = []
    for text, confidence in observations:
        key = _normalize_ocr_key(text)
        important = any(marker.lower() in text.lower() for marker in IMPORTANT_OCR_MARKERS)
        repeated = bool(key) and counts[key] >= 2
        if confidence >= 0.8 or important or repeated:
            score = (3 if important else 0) + (2 if repeated else 0)
            selected.append((score, confidence, text))
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for _, confidence, text in sorted(selected, key=lambda x: (-x[0], -x[1], x[2])):
        key = _normalize_ocr_key(text)
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(
            _anchor(
                f"V{len(result) + 1:02d}",
                text=text,
                kind="visual",
                attribution="ocr_text",
                weight=1,
                required=False,
            )
        )
        if len(result) >= maximum:
            break
    return result


def _critical_terms(anchors: list[Mapping[str, Any]]) -> list[str]:
    required_texts: list[str] = []
    for item in anchors:
        if not item["required"]:
            continue
        text = str(item["text"])
        if item.get("attribution") == "ocr_text":
            text = OCR_ATTRIBUTION_PREFIX.sub("", text)
        required_texts.append(text)
    required_text = "\n".join(required_texts)
    terms = set(NUMBER_TERM.findall(required_text))
    terms.update(
        term
        for term in LATIN_TERM.findall(required_text)
        if term.lower() not in {"https", "www", "com", "video"}
    )
    for marker in IMPORTANT_OCR_MARKERS:
        if marker.lower() in required_text.lower():
            terms.add(marker)
    return sorted(terms, key=lambda value: (value.lower(), value))


def _method_structure(analyzer_output: Mapping[str, Any], title: str) -> dict[str, Any]:
    units = [
        item
        for item in analyzer_output.get("knowledge_units") or []
        if isinstance(item, Mapping)
        and item.get("knowledge_type") in {"step", "method"}
        and _clean_text(item.get("statement"))
    ]
    has_method = len(units) >= 3 and bool(
        METHOD_MARKERS.search(title + "\n" + "\n".join(_clean_text(item["statement"]) for item in units))
    )
    return {
        "has_method": has_method,
        "method_max_steps": min(8, len(units)) if has_method else 0,
        "method_source_statements": [
            _clean_text(item["statement"]) for item in units[:8]
        ]
        if has_method
        else [],
    }


def coverage_policy(duration_seconds: Any) -> dict[str, Any]:
    duration = (
        float(duration_seconds)
        if isinstance(duration_seconds, (int, float)) and duration_seconds >= 0
        else None
    )
    if duration is None or duration <= MEDIUM_VIDEO_SECONDS:
        band = "standard"
        minimum = DEFAULT_MINIMUM_WEIGHTED_COVERAGE
    elif duration <= EXTENDED_VIDEO_SECONDS:
        band = "long"
        minimum = MEDIUM_MINIMUM_WEIGHTED_COVERAGE
    else:
        band = "extended"
        minimum = EXTENDED_MINIMUM_WEIGHTED_COVERAGE
    return {
        "policy_version": "duration-adaptive-v1",
        "duration_band": band,
        "duration_seconds": duration,
        "minimum_weighted_coverage": minimum,
        "required_core_coverage": 1.0,
    }


def build_source_packet(item_dir: Path) -> dict[str, Any]:
    item = item_dir.expanduser().resolve()
    paths = {
        "source": item / "source.json",
        "analyzer_input": item / "analysis" / "analyzer-input.json",
        "analyzer_output": item / "analysis" / "analyzer-output.json",
        "transcript": item / "transcript" / "transcript.json",
        "ocr": item / "visual" / "ocr.json",
        "evidence": item / "evidence" / "manifest.json",
    }
    missing = [
        name
        for name, path in paths.items()
        if name != "ocr" and not path.is_file()
    ]
    if missing:
        raise PersonalSourceNoteError("缺少既有产物：" + "、".join(missing))
    source_state = load_json_object(paths["source"])
    classification_state = source_state.get("classification") or {}
    visual_quality = (source_state.get("quality") or {}).get("visual") or {}
    media_quality = (source_state.get("quality") or {}).get("media") or {}
    duration_seconds = media_quality.get("duration_seconds")
    ocr_optional = (
        str(classification_state.get("content_mode") or "") == "audio_primary"
        and str(visual_quality.get("status") or "") == "failed"
    )
    if not paths["ocr"].is_file() and not ocr_optional:
        raise PersonalSourceNoteError("缺少既有产物：ocr")
    analyzer_input = load_json_object(paths["analyzer_input"])
    analyzer_output = load_json_object(paths["analyzer_output"])
    transcript = load_json_object(paths["transcript"])
    ocr = load_json_object(paths["ocr"]) if paths["ocr"].is_file() else {"frames": []}
    evidence = load_json_object(paths["evidence"])
    source = analyzer_input.get("source") or {}
    classification = analyzer_input.get("classification") or {}
    source_note = analyzer_output.get("source_note") or {}
    core_anchors = [
        _anchor(
            f"C{index:02d}",
            text=item.get("text"),
            kind="core",
            attribution=str(item.get("attribution") or "source_content"),
            weight=5,
            required=True,
            source_refs=item.get("evidence_refs") or [],
        )
        for index, item in enumerate(source_note.get("core_points") or [], 1)
        if isinstance(item, Mapping) and _clean_text(item.get("text"))
    ]
    if not core_anchors:
        raise PersonalSourceNoteError("Analyzer 没有可用核心内容")
    transcript_anchors = select_transcript_anchors(
        _group_transcript(transcript.get("segments") or []),
        duration_seconds=duration_seconds,
    )
    visual_anchors = select_visual_anchors(ocr.get("frames") or [])
    anchors = core_anchors + transcript_anchors + visual_anchors
    created_at = str(source_state.get("created_at") or utc_now())
    packet = {
        "contract_version": CONTRACT_VERSION,
        "source": {
            "source_id": str(source.get("source_id") or ""),
            "platform": str(source.get("platform") or "douyin"),
            "video_id": str(source.get("video_id") or ""),
            "source_url": str(source.get("source_url") or ""),
            "source_title": str(source.get("title") or ""),
            "created": created_at[:10],
            "content_mode": str(classification.get("content_mode") or "unknown"),
            "duration_seconds": (
                float(duration_seconds)
                if isinstance(duration_seconds, (int, float))
                and duration_seconds >= 0
                else None
            ),
        },
        "analyzer": {
            "analyzer_version": str(analyzer_input.get("analyzer_version") or ""),
            "prompt_version": str(analyzer_input.get("prompt_version") or ""),
            "schema_version": str(analyzer_input.get("schema_version") or ""),
            "summary": _clean_text(source_note.get("summary")),
            "limitations": [
                _clean_text(value) for value in source_note.get("limitations") or []
                if _clean_text(value)
            ],
        },
        "structure": _method_structure(
            analyzer_output,
            str(source.get("title") or ""),
        ),
        "coverage_policy": coverage_policy(duration_seconds),
        "content_anchors": anchors,
        "critical_terms": _critical_terms(anchors),
        "backend": {
            "evidence_manifest_hash": str(evidence.get("manifest_hash") or ""),
            "source_artifact_hashes": {
                name: file_sha256(path)
                for name, path in paths.items()
                if path.is_file()
            },
        },
    }
    if not packet["source"]["source_id"] or not packet["source"]["video_id"]:
        raise PersonalSourceNoteError("来源缺少 source_id 或 video_id")
    return packet


def build_output_schema(packet: Mapping[str, Any]) -> dict[str, Any]:
    anchor_ids = [item["anchor_id"] for item in packet["content_anchors"]]
    anchor_array = {
        "type": "array",
        "items": {"type": "string", "enum": anchor_ids},
    }
    paragraph = {
        "type": "object",
        "additionalProperties": False,
        "required": ["text", "source_anchor_ids"],
        "properties": {
            "text": {"type": "string", "minLength": 1},
            "source_anchor_ids": anchor_array,
        },
    }
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["source_note", "backend"],
        "properties": {
            "source_note": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "title",
                    "one_sentence_summary",
                    "overview",
                    "core_sections",
                    "method",
                    "cases_and_data",
                    "applications",
                    "topics",
                    "entities",
                    "links",
                    "transcription_uncertainties",
                ],
                "properties": {
                    "title": {"type": "string", "minLength": 1},
                    "one_sentence_summary": {"type": "string", "minLength": 1},
                    "overview": {
                        "type": "array",
                        "items": paragraph,
                        "minItems": 1,
                        "maxItems": 3,
                    },
                    "core_sections": {
                        "type": "array",
                        "minItems": 3,
                        "maxItems": 12,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["title", "paragraphs"],
                            "properties": {
                                "title": {"type": "string", "minLength": 1},
                                "paragraphs": {
                                    "type": "array",
                                    "items": paragraph,
                                    "minItems": 1,
                                    "maxItems": 4,
                                },
                            },
                        },
                    },
                    "method": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": [
                            "present",
                            "synthesized_order",
                            "introduction",
                            "steps",
                        ],
                        "properties": {
                            "present": {"type": "boolean"},
                            "synthesized_order": {"type": "boolean"},
                            "introduction": {"type": "string"},
                            "steps": {
                                "type": "array",
                                "maxItems": 8,
                                "items": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["title", "text", "source_anchor_ids"],
                                    "properties": {
                                        "title": {"type": "string", "minLength": 1},
                                        "text": {"type": "string", "minLength": 1},
                                        "source_anchor_ids": anchor_array,
                                    },
                                },
                            },
                        },
                    },
                    "cases_and_data": {
                        "type": "array",
                        "maxItems": 8,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["title", "text", "source_anchor_ids"],
                            "properties": {
                                "title": {"type": "string", "minLength": 1},
                                "text": {"type": "string", "minLength": 1},
                                "source_anchor_ids": anchor_array,
                            },
                        },
                    },
                    "applications": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 5,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["scenario", "use"],
                            "properties": {
                                "scenario": {"type": "string", "minLength": 1},
                                "use": {"type": "string", "minLength": 1},
                            },
                        },
                    },
                    "topics": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "maxItems": 8,
                    },
                    "entities": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "maxItems": 8,
                    },
                    "links": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "maxItems": 8,
                    },
                    "transcription_uncertainties": {
                        "type": "array",
                        "maxItems": 5,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["term", "context"],
                            "properties": {
                                "term": {"type": "string", "minLength": 1},
                                "context": {"type": "string", "minLength": 1},
                            },
                        },
                    },
                },
            },
            "backend": {
                "type": "object",
                "additionalProperties": False,
                "required": ["coverage_anchor_ids", "claim_review_items"],
                "properties": {
                    "coverage_anchor_ids": anchor_array,
                    "claim_review_items": {
                        "type": "array",
                        "maxItems": 12,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["claim", "attribution", "source_anchor_ids"],
                            "properties": {
                                "claim": {"type": "string", "minLength": 1},
                                "attribution": {"type": "string", "minLength": 1},
                                "source_anchor_ids": anchor_array,
                            },
                        },
                    },
                },
            },
        },
    }
    return schema


def _reader_entries(note: Mapping[str, Any]) -> list[tuple[str, list[str]]]:
    result = [
        (str(note["one_sentence_summary"]), []),
    ]
    result.extend(
        (str(item["text"]), list(item["source_anchor_ids"]))
        for item in note["overview"]
    )
    for section in note["core_sections"]:
        result.extend(
            (str(item["text"]), list(item["source_anchor_ids"]))
            for item in section["paragraphs"]
        )
    result.extend(
        (
            f"{item['title']} {item['text']}",
            list(item["source_anchor_ids"]),
        )
        for item in note["method"]["steps"]
    )
    result.extend(
        (
            f"{item['title']} {item['text']}",
            list(item["source_anchor_ids"]),
        )
        for item in note["cases_and_data"]
    )
    result.extend(
        (f"{item['scenario']} {item['use']}", [])
        for item in note["applications"]
    )
    return result


def _coverage_ids(note: Mapping[str, Any]) -> set[str]:
    return {
        anchor_id
        for _, anchor_ids in _reader_entries(note)
        for anchor_id in anchor_ids
    }


def normalize_output(output: Mapping[str, Any]) -> dict[str, Any]:
    normalized = copy.deepcopy(dict(output))
    note = normalized.get("source_note")
    if not isinstance(note, dict):
        return normalized

    def clean(value: Any) -> str:
        text = str(value or "").strip()
        if text.startswith("[[") and text.endswith("]]"):
            text = text[2:-2].strip()
        return text

    def unique(values: Iterable[Any]) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for value in values:
            text = clean(value)
            if text and text not in seen:
                result.append(text)
                seen.add(text)
        return result

    topics = unique(note.get("topics") or [])
    entities = unique(note.get("entities") or [])
    links = [
        value
        for value in unique(note.get("links") or [])
        if value not in GENERIC_LINKS
    ]
    pool = set(topics) | set(entities)
    links = [link for link in links if link in pool][:8]
    note["topics"] = topics[:8]
    note["entities"] = entities[:8]
    note["links"] = links
    backend = normalized.get("backend")
    if isinstance(backend, dict):
        # Reader coverage is derived data. Keeping the model-provided list here
        # makes otherwise valid notes fail when the list drifts from the actual
        # source_anchor_ids used by reader-facing sections.
        backend["coverage_anchor_ids"] = sorted(_coverage_ids(note))
    return normalized


def validate_output(
    output: Mapping[str, Any],
    packet: Mapping[str, Any],
) -> dict[str, Any]:
    if set(output) != {"source_note", "backend"}:
        raise PersonalSourceNoteError("输出根字段不完整")
    note = output["source_note"]
    backend = output["backend"]
    if not isinstance(note, Mapping) or not isinstance(backend, Mapping):
        raise PersonalSourceNoteError("输出对象类型无效")
    anchors = {item["anchor_id"]: item for item in packet["content_anchors"]}
    covered = _coverage_ids(note)
    declared = set(backend.get("coverage_anchor_ids") or [])
    if declared != covered:
        raise PersonalSourceNoteError("后台覆盖列表必须等于正文实际引用锚点")
    if not covered.issubset(anchors):
        raise PersonalSourceNoteError("输出引用了未知内容锚点")
    required = {key for key, item in anchors.items() if item["required"]}
    if not required.issubset(covered):
        raise PersonalSourceNoteError("核心内容未达到 100% 覆盖")
    total_weight = sum(int(item["weight"]) for item in anchors.values())
    covered_weight = sum(int(anchors[key]["weight"]) for key in covered)
    coverage = covered_weight / total_weight if total_weight else 1.0
    policy = packet.get("coverage_policy") or {}
    minimum_coverage = float(
        policy.get(
            "minimum_weighted_coverage",
            DEFAULT_MINIMUM_WEIGHTED_COVERAGE,
        )
    )
    if not 0.0 <= minimum_coverage <= 1.0:
        raise PersonalSourceNoteError("覆盖率策略门槛无效")
    if coverage < minimum_coverage:
        raise PersonalSourceNoteError(
            "有意义内容覆盖率不足："
            f"{coverage:.1%}（当前时长门槛 {minimum_coverage:.1%}）"
        )
    entries = _reader_entries(note)
    reader_text = "\n".join(text for text, _ in entries)
    if any(marker in reader_text for marker in FORBIDDEN_READER_MARKERS):
        raise PersonalSourceNoteError("读者正文泄露工程证据或审核标识")
    for recommendation in UNSAFE_RECOMMENDATION.finditer(reader_text):
        prefix = reader_text[max(0, recommendation.start() - 12) : recommendation.start()]
        if not NEGATED_RECOMMENDATION.search(prefix):
            raise PersonalSourceNoteError(
                "产品展示被改写为购买、部署或付费推荐"
            )
    missing_terms = [
        term for term in packet["critical_terms"] if term.lower() not in reader_text.lower()
    ]
    if missing_terms:
        raise PersonalSourceNoteError("关键数据或专名缺失：" + "、".join(missing_terms))
    attribution_errors: list[str] = []
    for anchor_id in sorted(required):
        anchor = anchors[anchor_id]
        supporting_text = " ".join(
            text for text, ids in entries if anchor_id in ids
        )
        attribution = anchor["attribution"]
        if (
            attribution == "author_opinion"
            and not AUTHOR_ATTRIBUTION_MARKER.search(supporting_text)
            and not RELAYED_AUTHOR_ATTRIBUTION_MARKER.search(supporting_text)
        ):
            attribution_errors.append(f"{anchor_id} 缺少作者观点归属")
        if (
            attribution == "unverified_claim"
            and not UNVERIFIED_ATTRIBUTION_MARKER.search(supporting_text)
        ):
            attribution_errors.append(f"{anchor_id} 缺少视频主张归属")
        if attribution == "ocr_text" and not VISUAL_ATTRIBUTION_MARKER.search(
            supporting_text
        ):
            attribution_errors.append(f"{anchor_id} 缺少视觉信息归属")
    if attribution_errors:
        raise PersonalSourceNoteError("；".join(attribution_errors))
    method = note.get("method") or {}
    expected_method = bool(packet["structure"]["has_method"])
    if bool(method.get("present")) != expected_method:
        raise PersonalSourceNoteError("方法区块未遵守确定性结构门禁")
    steps = method.get("steps") or []
    if not expected_method and steps:
        raise PersonalSourceNoteError("非方法内容不得生成步骤")
    if expected_method and not 1 <= len(steps) <= packet["structure"]["method_max_steps"]:
        raise PersonalSourceNoteError("方法步骤数量超出来源结构")
    topics = list(note.get("topics") or [])
    entities = list(note.get("entities") or [])
    links = list(note.get("links") or [])
    if len(topics) > 8 or len(entities) > 8 or len(links) > 8:
        raise PersonalSourceNoteError("主题、实体或链接数量不符合约束")
    if (
        len(topics) != len(set(topics))
        or len(entities) != len(set(entities))
        or len(links) != len(set(links))
    ):
        raise PersonalSourceNoteError("主题、实体和链接不得重复")
    if not set(links).issubset(set(topics) | set(entities)):
        raise PersonalSourceNoteError("链接必须来自主题或实体")
    if set(links) & GENERIC_LINKS:
        raise PersonalSourceNoteError("出现无复用价值的泛化链接")
    uncertainties = note.get("transcription_uncertainties") or []
    if len(uncertainties) > 5:
        raise PersonalSourceNoteError("听写存疑超过 5 项")
    return {
        "core_coverage": 1.0,
        "weighted_coverage": round(coverage, 6),
        "minimum_weighted_coverage": minimum_coverage,
        "coverage_policy": str(
            policy.get("policy_version") or "legacy-fixed-v1"
        ),
        "duration_band": str(policy.get("duration_band") or "standard"),
        "covered_anchor_count": len(covered),
        "total_anchor_count": len(anchors),
        "critical_terms": list(packet["critical_terms"]),
        "links": links,
    }


def _yaml(value: Any) -> str:
    text = str(value or "").replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def _yaml_list(values: Iterable[str]) -> str:
    return "[" + ", ".join(_yaml(value) for value in values) + "]"


def render_markdown(output: Mapping[str, Any], packet: Mapping[str, Any]) -> str:
    validate_output(output, packet)
    note = output["source_note"]
    source = packet["source"]
    lines = [
        "---",
        "type: source",
        "domain: knowledge",
        f"source_id: {_yaml(source['source_id'])}",
        f"platform: {_yaml(source['platform'])}",
        f"video_id: {_yaml(source['video_id'])}",
        f"source_url: {_yaml(source['source_url'])}",
        f"source_title: {_yaml(source['source_title'])}",
        f"created: {_yaml(source['created'])}",
        f"content_mode: {_yaml(source['content_mode'])}",
        f"topics: {_yaml_list(note['topics'])}",
        f"entities: {_yaml_list(note['entities'])}",
        "status: organized",
        "---",
        "",
        f"# {note['title']}",
        "",
        "## 一句话总结",
        "",
        note["one_sentence_summary"],
        "",
        "## 内容概览",
        "",
    ]
    lines.extend(item["text"] + "\n" for item in note["overview"])
    lines.extend(["## 核心内容", ""])
    for section in note["core_sections"]:
        lines.extend([f"### {section['title']}", ""])
        lines.extend(item["text"] + "\n" for item in section["paragraphs"])
    if note["method"]["present"]:
        lines.extend(["## 方法与步骤", ""])
        if note["method"]["introduction"]:
            lines.extend([note["method"]["introduction"], ""])
        for index, step in enumerate(note["method"]["steps"], 1):
            lines.extend([f"{index}. **{step['title']}**：{step['text']}", ""])
    if note["cases_and_data"]:
        lines.extend(["## 案例与数据", ""])
        for item in note["cases_and_data"]:
            lines.append(f"- **{item['title']}**：{item['text']}")
        lines.append("")
    lines.extend(["## 实际应用", ""])
    for item in note["applications"]:
        lines.append(f"- **{item['scenario']}**：{item['use']}")
    if note["transcription_uncertainties"]:
        lines.extend(["## 听写存疑", ""])
        for item in note["transcription_uncertainties"]:
            lines.append(f"- **{item['term']}**：{item['context']}")
        lines.append("")
    lines.extend(
        [
            "## 来源信息",
            "",
            "- 来源：抖音",
            f"- 视频：{source['source_title']}",
            f"- 链接：{source['source_url']}",
            f"- 整理日期：{source['created']}",
            "",
        ]
    )
    markdown = "\n".join(lines)
    reader_body = markdown.split("---", 2)[-1]
    if any(marker in reader_body for marker in FORBIDDEN_READER_MARKERS):
        raise PersonalSourceNoteError("渲染后的 Markdown 泄露后台标识")
    return markdown


Generator = Callable[[dict[str, Any], Path, Path, str], dict[str, Any]]


@dataclass
class CodexSourceNoteGenerator:
    prompt_path: Path = DEFAULT_PROMPT
    timeout_seconds: int = 600

    @property
    def generator_id(self) -> str:
        executable = shutil.which("codex")
        if not executable:
            return "codex:not-found"
        try:
            completed = run_with_wall_timeout(
                [executable, "--version"],
                timeout_seconds=30,
            )
        except ProcessTimeoutError:
            return "codex:timeout"
        return (completed.stdout or completed.stderr).strip() or "codex:unknown"

    def __call__(
        self,
        packet: dict[str, Any],
        schema_path: Path,
        log_path: Path,
        feedback: str = "",
    ) -> dict[str, Any]:
        executable = shutil.which("codex")
        if not executable:
            raise PersonalSourceNoteError("找不到 Codex CLI")
        model_config = load_analyzer_model_config()
        prompt_started = time.time()
        prompt = self.prompt_path.read_text(encoding="utf-8").rstrip()
        if feedback:
            prompt += "\n\n上一轮未通过确定性校验，请修正：\n" + feedback
        packet_json = json.dumps(
            {
                "source_packet": packet,
                "structure": packet["structure"],
                "output_contract": {
                    "minimum_weighted_coverage": (
                        packet.get("coverage_policy") or {}
                    ).get(
                        "minimum_weighted_coverage",
                        DEFAULT_MINIMUM_WEIGHTED_COVERAGE,
                    ),
                    "required_core_coverage": 1.0,
                    "reader_evidence_identifiers": "forbidden",
                    "vault_write": "forbidden",
                },
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        prompt += (
            "\n\n输入如下：\n"
            + packet_json
            + "\n"
        )
        prompt_construction_seconds = time.time() - prompt_started
        started = time.time()
        try:
            completed = run_with_wall_timeout(
                [
                    executable,
                    "exec",
                    "--ephemeral",
                    "--ignore-user-config",
                    "--sandbox",
                    "read-only",
                    "--color",
                    "never",
                    "--model",
                    model_config.model,
                    "--config",
                    f'model_provider="{model_config.provider}"',
                    "--config",
                    f'model_reasoning_effort="{model_config.reasoning_effort}"',
                    "--output-schema",
                    str(schema_path),
                    "-C",
                    str(PROJECT_ROOT),
                    "-",
                ],
                cwd=PROJECT_ROOT,
                input_text=prompt,
                timeout_seconds=self.timeout_seconds,
            )
        except ProcessTimeoutError as exc:
            stderr = exc.stderr or ""
            partial_stdout = exc.stdout or ""
            timeout_type = (
                "partial_output_timeout"
                if partial_stdout.strip()
                else "no_output_timeout"
            )
            existing = (
                log_path.read_text(encoding="utf-8")
                if log_path.exists()
                else ""
            )
            atomic_write_text(
                log_path,
                existing
                + "\n".join(
                    [
                        "error_kind=candidate_generation_timeout",
                        f"timeout_type={timeout_type}",
                        "retryable=true",
                        f"timeout_seconds={self.timeout_seconds}",
                        f"duration_seconds={time.time() - started:.3f}",
                        f"prompt_construction_seconds={prompt_construction_seconds:.6f}",
                        f"personal_prompt_chars={len(prompt)}",
                        f"personal_input_size={len(packet_json)}",
                        f"partial_stdout_bytes={len(partial_stdout.encode('utf-8'))}",
                        f"stderr_bytes={len(stderr.encode('utf-8'))}",
                        f"cli_session_started={'session id:' in stderr}",
                        "stderr:",
                        str(stderr),
                    ]
                ).rstrip()
                + "\n",
            )
            raise CandidateGenerationTimeout(
                self.timeout_seconds,
                timeout_type=timeout_type,
            ) from exc
        existing = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        atomic_write_text(
            log_path,
            existing
            + "\n".join(
                [
                    f"exit_code={completed.returncode}",
                    f"duration_seconds={time.time() - started:.3f}",
                    f"prompt_construction_seconds={prompt_construction_seconds:.6f}",
                    f"personal_prompt_chars={len(prompt)}",
                    f"personal_input_size={len(packet_json)}",
                    f"stdout_bytes={len(completed.stdout.encode('utf-8'))}",
                    f"stderr_bytes={len(completed.stderr.encode('utf-8'))}",
                    "stderr:",
                    completed.stderr,
                ]
            ).rstrip()
            + "\n",
        )
        if completed.returncode != 0:
            raise PersonalSourceNoteError(
                f"Personal Source Note 生成失败，exit={completed.returncode}"
            )
        try:
            value = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise PersonalSourceNoteError("生成结果不是有效 JSON") from exc
        if not isinstance(value, dict):
            raise PersonalSourceNoteError("生成结果根节点必须是对象")
        return value


@dataclass
class CandidatePipeline:
    output_root: Path = DEFAULT_OUTPUT_ROOT
    anchor_registry: KnowledgeAnchorRegistry | None = None

    def __post_init__(self) -> None:
        self.output_root = _ensure_child(
            self.output_root,
            DEFAULT_RUNTIME_ROOT,
            "候选输出目录",
        )
        try:
            self.output_root.relative_to(VAULT_ROOT.resolve())
        except ValueError:
            pass
        else:
            raise PersonalSourceNoteError("候选输出不得位于 Vault")

    def run(
        self,
        item_dir: Path,
        *,
        generator: Generator,
        generator_id: str,
        personal_generation_mode: str = "normal",
        compare_to: Path | None = None,
    ) -> dict[str, Any]:
        if personal_generation_mode not in {
            "normal",
            "retry",
            "deterministic_fallback",
        }:
            raise PersonalSourceNoteError("未知 Personal 生成模式")
        packet = build_source_packet(item_dir)
        packet = copy.deepcopy(packet)
        packet["personal_generation_mode"] = personal_generation_mode
        if personal_generation_mode == "deterministic_fallback":
            anchors = list(packet.get("content_anchors") or ())
            total_weight = sum(int(item.get("weight") or 0) for item in anchors)
            required_weight = sum(
                int(item.get("weight") or 0)
                for item in anchors
                if bool(item.get("required"))
            )
            required_ratio = required_weight / total_weight if total_weight else 1.0
            policy = dict(packet.get("coverage_policy") or {})
            configured_minimum = float(
                policy.get(
                    "minimum_weighted_coverage",
                    DEFAULT_MINIMUM_WEIGHTED_COVERAGE,
                )
            )
            policy["minimum_weighted_coverage"] = min(
                configured_minimum,
                required_ratio,
            )
            policy["policy_version"] = (
                str(policy.get("policy_version") or "legacy-fixed-v1")
                + "+fallback-required-core-v1"
            )
            packet["coverage_policy"] = policy
        input_hash = payload_sha256(packet)
        source_id = packet["source"]["source_id"]
        artifact_dir = _ensure_child(
            self.output_root / _safe_component(source_id) / input_hash[:16],
            self.output_root,
            "候选产物目录",
        )
        record_path = artifact_dir / "record.json"
        note_path = artifact_dir / "personal-source-note.md"
        if record_path.is_file() and note_path.is_file():
            record = load_json_object(record_path)
            if record.get("input_hash") != input_hash:
                raise PersonalSourceNoteError("候选幂等记录与输入哈希冲突")
            if record.get("note_sha256") != file_sha256(note_path):
                raise PersonalSourceNoteError("候选笔记被修改，拒绝覆盖")
            return {**record, "status": "reused"}
        artifact_dir.mkdir(parents=True, exist_ok=True)
        packet_path = artifact_dir / "source-packet.json"
        schema_path = artifact_dir / "output-schema.json"
        output_path = artifact_dir / "personal-source-output.json"
        coverage_path = artifact_dir / "coverage-report.json"
        log_path = artifact_dir / "generation.log"
        atomic_write_json(packet_path, packet)
        atomic_write_json(schema_path, build_output_schema(packet))
        output: dict[str, Any] | None = None
        coverage: dict[str, Any] | None = None
        generation_duration_seconds = 0.0
        feedback = ""
        saved_attempts = sorted(
            artifact_dir.glob("generated-attempt-*.json"),
            key=lambda path: int(path.stem.rsplit("-", 1)[-1]),
            reverse=True,
        )
        for attempt_path in saved_attempts:
            saved_output = normalize_output(load_json_object(attempt_path))
            try:
                coverage = validate_output(saved_output, packet)
                output = saved_output
                break
            except PersonalSourceNoteError as exc:
                feedback = str(exc)
        if output is None:
            for _ in range(2):
                generation_started = time.time()
                generated = generator(packet, schema_path, log_path, feedback)
                generation_duration_seconds += time.time() - generation_started
                attempt_number = len(
                    list(artifact_dir.glob("generated-attempt-*.json"))
                ) + 1
                atomic_write_json(
                    artifact_dir / f"generated-attempt-{attempt_number}.json",
                    generated,
                )
                candidate = normalize_output(generated)
                try:
                    coverage = validate_output(candidate, packet)
                    output = candidate
                    break
                except PersonalSourceNoteError as exc:
                    feedback = str(exc)
            else:
                raise PersonalSourceNoteError("两次生成均未通过：" + feedback)
        assert output is not None and coverage is not None
        markdown = render_markdown(output, packet)
        anchor_names: list[str] = []
        anchor_resolutions = ()
        if self.anchor_registry is not None:
            anchor_resolutions = resolve_personal_output_anchors(
                self.anchor_registry,
                source_id=source_id,
                output=output,
            )
            known_by_id = {
                str(item.anchor_id): item
                for item in anchor_resolutions
                if item.anchor_id
            }
            anchor_names = list(
                dict.fromkeys(
                    str(item.canonical_name)
                    for item in anchor_resolutions
                    if item.anchor_id and item.canonical_name
                )
            )
            for anchor in self.anchor_registry.find_promoted_mentions(
                reader_anchor_text(markdown)
            ):
                if anchor.anchor_id in known_by_id:
                    canonical_name = known_by_id[anchor.anchor_id].canonical_name
                    if canonical_name and canonical_name not in anchor_names:
                        anchor_names.append(canonical_name)
                    continue
                resolution = self.anchor_registry.resolve(
                    source_id=source_id,
                    raw_name=anchor.canonical_name,
                    candidate_kind="topic",
                )
                anchor_resolutions = (*anchor_resolutions, resolution)
                if (
                    resolution.canonical_name
                    and resolution.canonical_name not in anchor_names
                ):
                    anchor_names.append(resolution.canonical_name)
            markdown = render_related_anchors(markdown, anchor_names)
        atomic_write_json(output_path, output)
        atomic_write_json(coverage_path, coverage)
        atomic_write_text(note_path, markdown)
        anchor_snapshot_sha256: str | None = None
        anchor_snapshot_id: str | None = None
        if self.anchor_registry is not None:
            snapshot = self.anchor_registry.create_snapshot(
                source_id=source_id,
                candidate_sha256=file_sha256(note_path),
                resolutions=tuple(
                    item
                    for item in anchor_resolutions
                    if item.canonical_name in anchor_names
                ),
            )
            anchor_snapshot_sha256 = snapshot.snapshot_sha256
            anchor_snapshot_id = snapshot.snapshot_id
        diff_path: Path | None = None
        if compare_to is not None:
            comparison = compare_to.expanduser().resolve()
            if not comparison.is_file():
                raise PersonalSourceNoteError(f"旧版对比文件不存在：{comparison}")
            diff = "\n".join(
                difflib.unified_diff(
                    comparison.read_text(encoding="utf-8").splitlines(),
                    markdown.splitlines(),
                    fromfile=str(comparison),
                    tofile=str(note_path),
                    lineterm="",
                )
            )
            report = "\n".join(
                [
                    "# Personal Source Note 版本差异报告",
                    "",
                    "## 对比对象",
                    "",
                    f"- 旧版：`{comparison}`",
                    f"- 新候选：`{note_path}`",
                    "",
                    "## 关键变化",
                    "",
                    "- 正文从审计型结构改为可直接阅读的个人知识笔记。",
                    "- 保留来源数据、案例、作者建议和产品展示，并使用自然归属。",
                    "- 工程 Evidence、Frame、OCR 标识仅留在后台候选数据。",
                    "- 新增规范主题、实体和 Obsidian 双链建议，不生成图谱节点。",
                    "",
                    "## 完整文本差异",
                    "",
                    "```diff",
                    diff,
                    "```",
                    "",
                ]
            )
            diff_path = artifact_dir / "diff-report.md"
            atomic_write_text(diff_path, report)
        model_config = (
            {
                "model": None,
                "provider": "deterministic",
                "reasoning_effort": None,
            }
            if personal_generation_mode == "deterministic_fallback"
            else load_analyzer_model_config().as_dict()
        )
        record = {
            "schema_version": CONTRACT_VERSION,
            "status": "candidate_ready",
            "source_id": source_id,
            "video_id": packet["source"]["video_id"],
            "input_hash": input_hash,
            "packet_sha256": file_sha256(packet_path),
            "output_sha256": file_sha256(output_path),
            "note_sha256": file_sha256(note_path),
            "coverage_sha256": file_sha256(coverage_path),
            "generator_id": generator_id,
            "personal_generation_mode": personal_generation_mode,
            "personal_input_size": len(
                json.dumps(packet, ensure_ascii=False, sort_keys=True)
            ),
            "personal_attempt_count": len(
                list(artifact_dir.glob("generated-attempt-*.json"))
            ),
            "generation_duration_seconds": round(
                generation_duration_seconds,
                6,
            ),
            "final_candidate_size": note_path.stat().st_size,
            "model_config": model_config,
            "renderer_version": RENDERER_VERSION,
            "prompt_version": PROMPT_VERSION,
            "artifact_dir": str(artifact_dir),
            "note_path": str(note_path),
            "diff_report_path": str(diff_path) if diff_path else None,
            "anchor_names": anchor_names,
            "anchor_snapshot_id": anchor_snapshot_id,
            "anchor_snapshot_sha256": anchor_snapshot_sha256,
            "vault_written": False,
            "created_at": utc_now(),
        }
        atomic_write_json(record_path, record)
        return record


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate an isolated Personal Source Note candidate."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    generate = subparsers.add_parser("generate")
    generate.add_argument("--item-dir", type=Path, required=True)
    generate.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    generate.add_argument("--prompt", type=Path, default=DEFAULT_PROMPT)
    generate.add_argument("--compare-to", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "generate":
        generator = CodexSourceNoteGenerator(prompt_path=args.prompt)
        record = CandidatePipeline(output_root=args.output_root).run(
            args.item_dir,
            generator=generator,
            generator_id=generator.generator_id,
            compare_to=args.compare_to,
        )
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return 0
    raise PersonalSourceNoteError("未知命令")


if __name__ == "__main__":
    raise SystemExit(main())
