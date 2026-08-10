from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Mapping


DECISION_SCHEMA_VERSION = "0.13.1-decision.1"
PERSONAL_SCHEMA_VERSION = "0.13.1-personal.1"
POLICY_VERSION = "v0.13.1-shadow.1"
METHOD_KINDS = {"none", "author_method"}
METHOD_TYPES = {None, "workflow", "framework", "checklist"}
CLAIM_CATEGORIES = {
    "medical",
    "financial",
    "legal",
    "data_claim",
    "product_performance",
}
PROMOTION_MARKERS = (
    "强到离谱",
    "最高节省",
    "兼容所有",
    "直播间",
    "断码",
    "下单",
    "限时",
    "促销",
    "无理由退货",
)
TECHNICAL_MARKERS = (
    "rag",
    "pdf",
    "obsidian",
    "agent",
    "知识库",
    "技术",
    "算法",
    "配置",
    "ocr",
    "向量",
)
FRAMEWORK_MARKERS = ("框架", "人、货、场", "人货场")
READER_FORBIDDEN_MARKERS = (
    "SRC-DY-",
    "FRM-",
    "Evidence Ref",
    "Evidence：",
    "Manifest Hash",
    "Review ID",
)
UNSAFE_ACTION_PATTERN = re.compile(r"(购买|买入|囤货|下单|进入直播间)")
FLOW_COUNT_PATTERN = re.compile(r"([一二三四五六七八九十\d]+)\s*步")
ORDINAL_PATTERN = re.compile(r"第([一二三四五六七八九十\d]+)步")
PERCENT_PATTERN = re.compile(r"\d+(?:\.\d+)?\s*%")
CHINESE_NUMBERS = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}


class PersonalNoteError(RuntimeError):
    """Personal Mode input, decision, output, or path violated its contract."""


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def canonical_json_bytes(value: Mapping[str, Any]) -> bytes:
    return (
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")


def payload_sha256(value: Mapping[str, Any]) -> str:
    return sha256_bytes(canonical_json_bytes(value))


def file_sha256(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def load_json_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PersonalNoteError(f"无法读取 JSON：{path}") from exc
    if not isinstance(value, dict):
        raise PersonalNoteError(f"JSON 根节点必须是对象：{path}")
    return value


def atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("wb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    atomic_write_bytes(
        path,
        (
            json.dumps(
                payload,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8"),
    )


def atomic_write_text(path: Path, content: str) -> None:
    atomic_write_bytes(path, content.encode("utf-8"))


def _recursive_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_recursive_text(item) for item in value)
    if isinstance(value, dict):
        return "\n".join(
            f"{key}\n{_recursive_text(item)}" for key, item in value.items()
        )
    return str(value) if value is not None else ""


def _all_evidence_refs(value: Any) -> set[str]:
    if isinstance(value, dict):
        result: set[str] = set()
        for key, item in value.items():
            if key == "evidence_refs" and isinstance(item, list):
                result.update(str(ref) for ref in item if str(ref).strip())
            else:
                result.update(_all_evidence_refs(item))
        return result
    if isinstance(value, list):
        result = set()
        for item in value:
            result.update(_all_evidence_refs(item))
        return result
    return set()


def build_source_input(
    analyzer_input: Mapping[str, Any],
    analyzer_output: Mapping[str, Any],
) -> dict[str, Any]:
    required_input = {
        "source",
        "classification",
        "quality",
        "evidence_manifest",
        "analyzer_version",
        "prompt_version",
        "schema_version",
    }
    if set(analyzer_input) != required_input:
        raise PersonalNoteError("v0.12 Analyzer 输入字段不完整")
    required_output = {
        "source_note",
        "knowledge_units",
        "concepts",
        "candidate_relations",
    }
    if set(analyzer_output) != required_output:
        raise PersonalNoteError("v0.12 Analyzer 输出字段不完整")
    source = analyzer_input.get("source")
    classification = analyzer_input.get("classification")
    quality = analyzer_input.get("quality")
    if not all(
        isinstance(value, Mapping)
        for value in (source, classification, quality)
    ):
        raise PersonalNoteError("v0.12 Analyzer 输入对象类型无效")
    transcript = quality.get("transcript") or {}
    visual = quality.get("visual") or {}
    source_id = str(source.get("source_id") or "").strip()
    video_id = str(source.get("video_id") or "").strip()
    if not source_id or not video_id:
        raise PersonalNoteError("来源缺少 source_id 或 video_id")
    return {
        "contract_version": "v0.13.1-shadow-input.1",
        "source": {
            "source_id": source_id,
            "platform": str(source.get("platform") or "douyin"),
            "source_url": str(source.get("source_url") or ""),
            "video_id": video_id,
            "title": str(source.get("title") or ""),
            "content_mode": str(
                classification.get("content_mode") or "unknown"
            ),
            "content_class": str(
                classification.get("content_class") or "uncertain"
            ),
            "transcript_quality_status": str(
                transcript.get("status") or "unknown"
            ),
            "visual_quality_status": str(
                visual.get("status") or "unknown"
            ),
            "analyzer_version": str(analyzer_input.get("analyzer_version") or ""),
            "prompt_version": str(analyzer_input.get("prompt_version") or ""),
            "schema_version": str(analyzer_input.get("schema_version") or ""),
        },
        "source_material": {
            "v012_analyzer_output": dict(analyzer_output),
        },
        "available_evidence_refs": sorted(_all_evidence_refs(analyzer_output)),
    }


def _number(value: str) -> int | None:
    if value.isdigit():
        return int(value)
    if value in CHINESE_NUMBERS:
        return CHINESE_NUMBERS[value]
    if value.startswith("十") and len(value) == 2:
        suffix = CHINESE_NUMBERS.get(value[1:])
        return 10 + suffix if suffix else None
    if value.endswith("十") and len(value) == 2:
        prefix = CHINESE_NUMBERS.get(value[:1])
        return prefix * 10 if prefix else None
    return None


def _anchor(
    *,
    anchor_id: str = "",
    source_paths: list[str],
    text: str,
    explanation: str = "",
) -> dict[str, Any]:
    return {
        "anchor_id": anchor_id,
        "source_paths": source_paths,
        "text": text.strip(),
        "explanation": explanation.strip(),
    }


def _renumber(
    anchors: list[dict[str, Any]],
    prefix: str,
) -> list[dict[str, Any]]:
    return [
        {**value, "anchor_id": f"{prefix}{index:02d}"}
        for index, value in enumerate(anchors, 1)
    ]


def _compress_contiguous(
    anchors: list[dict[str, Any]],
    target: int,
) -> list[dict[str, Any]]:
    if len(anchors) <= target:
        return anchors
    quotient, remainder = divmod(len(anchors), target)
    result: list[dict[str, Any]] = []
    cursor = 0
    for index in range(target):
        size = quotient + (1 if index < remainder else 0)
        group = anchors[cursor : cursor + size]
        cursor += size
        result.append(
            _anchor(
                source_paths=[
                    path
                    for item in group
                    for path in item["source_paths"]
                ],
                text="；".join(
                    item["text"].rstrip("。；") for item in group
                )
                + "。",
                explanation="；".join(
                    item["explanation"].rstrip("。；")
                    for item in group
                    if item["explanation"]
                ),
            )
        )
    return result


def _method_items(source_input: Mapping[str, Any]) -> list[dict[str, Any]]:
    analyzer = (
        (source_input.get("source_material") or {}).get(
            "v012_analyzer_output"
        )
        or {}
    )
    units = analyzer.get("knowledge_units") or []
    return [
        {
            "index": index,
            "statement": str(item.get("statement") or "").strip(),
            "knowledge_type": str(item.get("knowledge_type") or ""),
        }
        for index, item in enumerate(units)
        if isinstance(item, Mapping)
        and item.get("knowledge_type") in {"step", "method"}
        and str(item.get("statement") or "").strip()
    ]


def _explicit_flow_count(title: str) -> int | None:
    match = FLOW_COUNT_PATTERN.search(title)
    if not match:
        return None
    result = _number(match.group(1))
    return result if result and 3 <= result <= 8 else None


def _group_explicit_steps(
    items: list[dict[str, Any]],
    explicit_count: int,
) -> list[dict[str, Any]]:
    groups: dict[int, list[dict[str, Any]]] = {
        index: [] for index in range(1, explicit_count + 1)
    }
    pending: list[dict[str, Any]] = []
    last_key: int | None = None
    for item in items:
        text = item["statement"]
        ordinal = ORDINAL_PATTERN.search(text)
        if ordinal:
            key = _number(ordinal.group(1))
            if key and 1 <= key <= explicit_count:
                groups[key].append(item)
                last_key = key
                continue
        if "最后一步" in text:
            groups[explicit_count].append(item)
            last_key = explicit_count
            continue
        if last_key is not None:
            groups[last_key].append(item)
        else:
            pending.append(item)
    for item in pending:
        empty_key = next(
            (key for key, values in groups.items() if not values),
            explicit_count,
        )
        groups[empty_key].append(item)
    if any(not values for values in groups.values()):
        return []
    result: list[dict[str, Any]] = []
    for key in range(1, explicit_count + 1):
        values = groups[key]
        result.append(
            _anchor(
                source_paths=[
                    (
                        "source_material.v012_analyzer_output."
                        f"knowledge_units[{value['index']}]"
                    )
                    for value in values
                ],
                text="；".join(
                    value["statement"].rstrip("。；") for value in values
                )
                + "。",
            )
        )
    return result


def _method_anchors(
    source_input: Mapping[str, Any],
    *,
    explicit_count: int | None,
    maximum: int,
) -> list[dict[str, Any]]:
    items = _method_items(source_input)
    if explicit_count and 3 <= explicit_count <= maximum:
        grouped = _group_explicit_steps(items, explicit_count)
        if grouped:
            return grouped
    anchors = [
        _anchor(
            source_paths=[
                (
                    "source_material.v012_analyzer_output."
                    f"knowledge_units[{item['index']}]"
                )
            ],
            text=item["statement"],
        )
        for item in items
    ]
    return _compress_contiguous(anchors, maximum)


def build_decision(
    source_input: Mapping[str, Any],
    input_hash: str | None = None,
) -> dict[str, Any]:
    source = source_input.get("source") or {}
    title = str(source.get("title") or "")
    title_lower = title.lower()
    content_class = str(source.get("content_class") or "")
    transcript_status = str(source.get("transcript_quality_status") or "")
    material = source_input.get("source_material") or {}
    all_text = _recursive_text(material)
    all_text_lower = all_text.lower()
    advertisement = content_class == "advertisement"
    product_promotion = advertisement or any(
        marker.lower() in title_lower for marker in PROMOTION_MARKERS
    )
    hallucination = (
        transcript_status == "hallucination_suspected"
        or "hallucination_suspected" in all_text_lower
    )
    technical = any(marker in title_lower for marker in TECHNICAL_MARKERS)
    unverified_claims = (
        "unverified_claim" in all_text_lower
        or "未经外部核验" in all_text
        or "未经过外部核验" in all_text
        or bool(PERCENT_PATTERN.search(title))
    )
    maximum = 8 if technical else 6
    explicit_count = _explicit_flow_count(title)
    items = _method_items(source_input)
    explicit_flow = bool(explicit_count or len(items) >= 3)
    reasons: list[str] = []
    methods: list[dict[str, Any]] = []
    if product_promotion:
        reasons.append("产品介绍或营销表达不得自动生成方法区块。")
    elif hallucination and explicit_count is None:
        reasons.append("疑似幻觉输入且没有明确步骤计数，不生成方法区块。")
    elif len(items) >= 3:
        methods = _method_anchors(
            source_input,
            explicit_count=explicit_count,
            maximum=maximum,
        )
        reasons.append("Analyzer 输出包含至少 3 个明确 step/method 单元。")
    else:
        reasons.append("来源没有满足门禁的明确步骤、流程或教程结构。")
    if methods and len(methods) < 3:
        methods = []
        reasons.append("可用方法锚点不足 3 项，取消方法区块。")
    methods = _renumber(methods, "M")
    has_methods = bool(methods)
    method_type: str | None = None
    if has_methods:
        basis = title + "\n" + "\n".join(item["text"] for item in methods)
        method_type = (
            "framework"
            if any(marker in basis for marker in FRAMEWORK_MARKERS)
            else "workflow"
        )
        reasons.append(f"方法结构固定为 {len(methods)} 项。")
    actions = [
        _anchor(
            source_paths=list(item["source_paths"]),
            text=item["text"],
            explanation=item["explanation"],
        )
        for item in methods[:5]
        if not UNSAFE_ACTION_PATTERN.search(item["text"])
    ]
    actions = _renumber(actions, "A")
    has_actions = bool(actions)
    if has_actions:
        reasons.append(f"行动清单固定为 {len(actions)} 项。")
    else:
        reasons.append("没有通过非促销、直接可执行门禁的行动锚点。")
    risk_warning_required = bool(
        advertisement
        or product_promotion
        or hallucination
        or unverified_claims
    )
    if risk_warning_required:
        reasons.append("存在营销、质量或未核验主张，必须保留风险提醒。")
    decision = {
        "schema_version": DECISION_SCHEMA_VERSION,
        "policy_version": POLICY_VERSION,
        "source_id": str(source.get("source_id") or ""),
        "input_sha256": input_hash or payload_sha256(source_input),
        "has_summary": True,
        "has_methods": has_methods,
        "method_kind": "author_method" if has_methods else "none",
        "method_type": method_type,
        "method_target_steps": len(methods),
        "method_max_steps": maximum if has_methods else 0,
        "method_anchors": methods,
        "has_actions": has_actions,
        "action_target_items": len(actions),
        "action_max_items": 5 if has_actions else 0,
        "action_anchors": actions,
        "risk_warning_required": risk_warning_required,
        "decision_reasons": reasons,
        "content_flags": {
            "advertisement": advertisement,
            "product_promotion": product_promotion,
            "hallucination_suspected": hallucination,
            "explicit_flow": explicit_flow,
            "technical_content": technical,
            "unverified_claims": unverified_claims,
        },
    }
    return validate_decision(decision)


def _string(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise PersonalNoteError(f"{label} 必须是字符串")
    result = value.strip()
    if not allow_empty and not result:
        raise PersonalNoteError(f"{label} 不能为空")
    return result


def _string_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list):
        raise PersonalNoteError(f"{label} 必须是数组")
    return [_string(item, f"{label}[{index}]") for index, item in enumerate(value)]


def validate_decision(payload: Mapping[str, Any]) -> dict[str, Any]:
    required = {
        "schema_version",
        "policy_version",
        "source_id",
        "input_sha256",
        "has_summary",
        "has_methods",
        "method_kind",
        "method_type",
        "method_target_steps",
        "method_max_steps",
        "method_anchors",
        "has_actions",
        "action_target_items",
        "action_max_items",
        "action_anchors",
        "risk_warning_required",
        "decision_reasons",
        "content_flags",
    }
    if set(payload) != required:
        raise PersonalNoteError("Decision JSON 字段不完整")
    if payload["schema_version"] != DECISION_SCHEMA_VERSION:
        raise PersonalNoteError("Decision schema_version 无效")
    if payload["policy_version"] != POLICY_VERSION:
        raise PersonalNoteError("Decision policy_version 无效")
    _string(payload["source_id"], "source_id")
    input_hash = _string(payload["input_sha256"], "input_sha256")
    if len(input_hash) != 64:
        raise PersonalNoteError("input_sha256 无效")
    if payload["has_summary"] is not True:
        raise PersonalNoteError("has_summary 必须为 true")
    if not isinstance(payload["has_methods"], bool):
        raise PersonalNoteError("has_methods 必须是布尔值")
    if payload["method_kind"] not in METHOD_KINDS:
        raise PersonalNoteError("method_kind 无效")
    if payload["method_type"] not in METHOD_TYPES:
        raise PersonalNoteError("method_type 无效")
    for field in (
        "method_target_steps",
        "method_max_steps",
        "action_target_items",
        "action_max_items",
    ):
        if not isinstance(payload[field], int) or payload[field] < 0:
            raise PersonalNoteError(f"{field} 必须是非负整数")
    method_anchors = payload["method_anchors"]
    action_anchors = payload["action_anchors"]
    if not isinstance(method_anchors, list) or not isinstance(action_anchors, list):
        raise PersonalNoteError("anchors 必须是数组")
    if payload["has_methods"]:
        if (
            payload["method_kind"] != "author_method"
            or payload["method_type"] is None
            or not 3
            <= payload["method_target_steps"]
            <= payload["method_max_steps"]
            <= 8
            or len(method_anchors) != payload["method_target_steps"]
        ):
            raise PersonalNoteError("方法控制字段不一致")
    elif (
        payload["method_kind"] != "none"
        or payload["method_type"] is not None
        or payload["method_target_steps"] != 0
        or payload["method_max_steps"] != 0
        or method_anchors
    ):
        raise PersonalNoteError("无方法时方法控制字段必须归零")
    if payload["has_actions"]:
        if (
            not 1
            <= payload["action_target_items"]
            <= payload["action_max_items"]
            <= 8
            or len(action_anchors) != payload["action_target_items"]
        ):
            raise PersonalNoteError("行动控制字段不一致")
    elif (
        payload["action_target_items"] != 0
        or payload["action_max_items"] != 0
        or action_anchors
    ):
        raise PersonalNoteError("无行动时行动控制字段必须归零")
    for label, anchors, prefix in (
        ("method_anchors", method_anchors, "M"),
        ("action_anchors", action_anchors, "A"),
    ):
        for index, value in enumerate(anchors, 1):
            if not isinstance(value, Mapping) or set(value) != {
                "anchor_id",
                "source_paths",
                "text",
                "explanation",
            }:
                raise PersonalNoteError(f"{label}[{index - 1}] 字段无效")
            if value["anchor_id"] != f"{prefix}{index:02d}":
                raise PersonalNoteError(f"{label} 顺序或编号无效")
            _string_list(value["source_paths"], f"{label}.source_paths")
            _string(value["text"], f"{label}.text")
            _string(
                value["explanation"],
                f"{label}.explanation",
                allow_empty=True,
            )
    if not isinstance(payload["risk_warning_required"], bool):
        raise PersonalNoteError("risk_warning_required 必须是布尔值")
    if not _string_list(payload["decision_reasons"], "decision_reasons"):
        raise PersonalNoteError("decision_reasons 不得为空")
    expected_flags = {
        "advertisement",
        "product_promotion",
        "hallucination_suspected",
        "explicit_flow",
        "technical_content",
        "unverified_claims",
    }
    flags = payload["content_flags"]
    if not isinstance(flags, Mapping) or set(flags) != expected_flags:
        raise PersonalNoteError("content_flags 字段无效")
    if any(not isinstance(value, bool) for value in flags.values()):
        raise PersonalNoteError("content_flags 值必须是布尔值")
    return dict(payload)


def build_output_schema(decision: Mapping[str, Any]) -> dict[str, Any]:
    validate_decision(decision)
    method_count = int(decision["method_target_steps"])
    action_count = int(decision["action_target_items"])
    method_ids = [item["anchor_id"] for item in decision["method_anchors"]]
    action_ids = [item["anchor_id"] for item in decision["action_anchors"]]
    claim_minimum = 1 if decision["risk_warning_required"] else 0
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "source_note",
            "claim_review_items",
            "decision_trace",
        ],
        "properties": {
            "source_note": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "title",
                    "one_sentence_summary",
                    "core_points",
                    "method",
                    "applications",
                    "related_topics",
                    "future_uses",
                    "action_items",
                    "cautions",
                    "quality_notice",
                ],
                "properties": {
                    "title": {"type": "string", "minLength": 1},
                    "one_sentence_summary": {
                        "type": "string",
                        "minLength": 1,
                    },
                    "core_points": {
                        "type": "array",
                        "minItems": 3,
                        "maxItems": 8,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["title", "explanation"],
                            "properties": {
                                "title": {
                                    "type": "string",
                                    "minLength": 1,
                                },
                                "explanation": {
                                    "type": "string",
                                    "minLength": 1,
                                },
                            },
                        },
                    },
                    "method": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["kind", "steps"],
                        "properties": {
                            "kind": {
                                "type": "string",
                                "const": decision["method_kind"],
                            },
                            "steps": {
                                "type": "array",
                                "minItems": method_count,
                                "maxItems": method_count,
                                "items": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["action", "explanation"],
                                    "properties": {
                                        "action": {
                                            "type": "string",
                                            "minLength": 1,
                                        },
                                        "explanation": {"type": "string"},
                                    },
                                },
                            },
                        },
                    },
                    "applications": {
                        "type": "array",
                        "maxItems": 3,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["scenario", "use"],
                            "properties": {
                                "scenario": {
                                    "type": "string",
                                    "minLength": 1,
                                },
                                "use": {
                                    "type": "string",
                                    "minLength": 1,
                                },
                            },
                        },
                    },
                    "related_topics": {
                        "type": "array",
                        "maxItems": 8,
                        "items": {"type": "string", "minLength": 1},
                    },
                    "future_uses": {
                        "type": "array",
                        "maxItems": 5,
                        "items": {"type": "string", "minLength": 1},
                    },
                    "action_items": {
                        "type": "array",
                        "minItems": action_count,
                        "maxItems": action_count,
                        "items": {"type": "string", "minLength": 1},
                    },
                    "cautions": {
                        "type": "array",
                        "maxItems": 8,
                        "items": {"type": "string", "minLength": 1},
                    },
                    "quality_notice": {"type": "string"},
                },
            },
            "claim_review_items": {
                "type": "array",
                "minItems": claim_minimum,
                "maxItems": 12,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "category",
                        "claim",
                        "notice",
                        "evidence_refs",
                    ],
                    "properties": {
                        "category": {
                            "type": "string",
                            "enum": sorted(CLAIM_CATEGORIES),
                        },
                        "claim": {"type": "string", "minLength": 1},
                        "notice": {"type": "string", "minLength": 1},
                        "evidence_refs": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 8,
                            "items": {"type": "string", "minLength": 1},
                        },
                    },
                },
            },
            "decision_trace": {
                "type": "object",
                "additionalProperties": False,
                "required": ["method_anchor_ids", "action_anchor_ids"],
                "properties": {
                    "method_anchor_ids": {
                        "type": "array",
                        "minItems": len(method_ids),
                        "maxItems": len(method_ids),
                        "items": {
                            "type": "string",
                            "enum": method_ids or ["__none__"],
                        },
                    },
                    "action_anchor_ids": {
                        "type": "array",
                        "minItems": len(action_ids),
                        "maxItems": len(action_ids),
                        "items": {
                            "type": "string",
                            "enum": action_ids or ["__none__"],
                        },
                    },
                },
            },
        },
    }


def _reader_texts(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        result: list[str] = []
        for item in value:
            result.extend(_reader_texts(item))
        return result
    if isinstance(value, Mapping):
        result = []
        for item in value.values():
            result.extend(_reader_texts(item))
        return result
    return []


def validate_personal_output(
    payload: Mapping[str, Any],
    decision: Mapping[str, Any],
    *,
    available_evidence_refs: set[str],
) -> dict[str, Any]:
    validate_decision(decision)
    if set(payload) != {"source_note", "claim_review_items", "decision_trace"}:
        raise PersonalNoteError("Personal 输出根字段无效")
    note = payload.get("source_note")
    required_note = {
        "title",
        "one_sentence_summary",
        "core_points",
        "method",
        "applications",
        "related_topics",
        "future_uses",
        "action_items",
        "cautions",
        "quality_notice",
    }
    if not isinstance(note, Mapping) or set(note) != required_note:
        raise PersonalNoteError("source_note 字段无效")
    _string(note["title"], "source_note.title")
    _string(note["one_sentence_summary"], "source_note.one_sentence_summary")
    core_points = note["core_points"]
    if not isinstance(core_points, list) or not 3 <= len(core_points) <= 8:
        raise PersonalNoteError("core_points 必须为 3–8 项")
    for index, point in enumerate(core_points):
        if not isinstance(point, Mapping) or set(point) != {
            "title",
            "explanation",
        }:
            raise PersonalNoteError(f"core_points[{index}] 字段无效")
        _string(point["title"], f"core_points[{index}].title")
        _string(point["explanation"], f"core_points[{index}].explanation")
    method = note["method"]
    if not isinstance(method, Mapping) or set(method) != {"kind", "steps"}:
        raise PersonalNoteError("method 字段无效")
    if method["kind"] != decision["method_kind"]:
        raise PersonalNoteError("method.kind 未遵守 Decision Layer")
    steps = method["steps"]
    if (
        not isinstance(steps, list)
        or len(steps) != decision["method_target_steps"]
    ):
        raise PersonalNoteError("method.steps 数量未遵守 Decision Layer")
    for index, step in enumerate(steps):
        if not isinstance(step, Mapping) or set(step) != {
            "action",
            "explanation",
        }:
            raise PersonalNoteError(f"method.steps[{index}] 字段无效")
        _string(step["action"], f"method.steps[{index}].action")
        _string(
            step["explanation"],
            f"method.steps[{index}].explanation",
            allow_empty=True,
        )
    action_items = _string_list(note["action_items"], "action_items")
    if len(action_items) != decision["action_target_items"]:
        raise PersonalNoteError("action_items 数量未遵守 Decision Layer")
    if any(UNSAFE_ACTION_PATTERN.search(item) for item in action_items):
        raise PersonalNoteError("行动清单包含被禁止的购买或促销动作")
    for field in ("related_topics", "future_uses", "cautions"):
        _string_list(note[field], field)
    applications = note["applications"]
    if not isinstance(applications, list) or len(applications) > 3:
        raise PersonalNoteError("applications 必须为最多 3 项")
    for index, value in enumerate(applications):
        if not isinstance(value, Mapping) or set(value) != {"scenario", "use"}:
            raise PersonalNoteError(f"applications[{index}] 字段无效")
        _string(value["scenario"], f"applications[{index}].scenario")
        _string(value["use"], f"applications[{index}].use")
    _string(note["quality_notice"], "quality_notice", allow_empty=True)
    claims = payload["claim_review_items"]
    if not isinstance(claims, list) or len(claims) > 12:
        raise PersonalNoteError("claim_review_items 字段无效")
    if decision["risk_warning_required"] and not claims:
        raise PersonalNoteError("风险门禁要求至少一个 claim_review_item")
    if decision["risk_warning_required"] and not (
        note["cautions"] or str(note["quality_notice"]).strip()
    ):
        raise PersonalNoteError("风险门禁要求正文保留简洁提醒")
    for index, claim in enumerate(claims):
        if not isinstance(claim, Mapping) or set(claim) != {
            "category",
            "claim",
            "notice",
            "evidence_refs",
        }:
            raise PersonalNoteError(f"claim_review_items[{index}] 字段无效")
        if claim["category"] not in CLAIM_CATEGORIES:
            raise PersonalNoteError(f"claim_review_items[{index}] 分类无效")
        _string(claim["claim"], f"claim_review_items[{index}].claim")
        _string(claim["notice"], f"claim_review_items[{index}].notice")
        refs = set(
            _string_list(
                claim["evidence_refs"],
                f"claim_review_items[{index}].evidence_refs",
            )
        )
        if not refs or not refs.issubset(available_evidence_refs):
            raise PersonalNoteError("风险条目引用了输入之外的 Evidence")
    trace = payload["decision_trace"]
    if not isinstance(trace, Mapping) or set(trace) != {
        "method_anchor_ids",
        "action_anchor_ids",
    }:
        raise PersonalNoteError("decision_trace 字段无效")
    if trace["method_anchor_ids"] != [
        item["anchor_id"] for item in decision["method_anchors"]
    ]:
        raise PersonalNoteError("method_anchor_ids 与 Decision 不一致")
    if trace["action_anchor_ids"] != [
        item["anchor_id"] for item in decision["action_anchors"]
    ]:
        raise PersonalNoteError("action_anchor_ids 与 Decision 不一致")
    reader_text = "\n".join(_reader_texts(note))
    if any(marker in reader_text for marker in READER_FORBIDDEN_MARKERS):
        raise PersonalNoteError("阅读正文泄露了后台 Evidence 标识")
    return dict(payload)


def _yaml_scalar(value: Any) -> str:
    text = str(value or "").replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def render_markdown(
    source_input: Mapping[str, Any],
    decision: Mapping[str, Any],
    output: Mapping[str, Any],
) -> str:
    source = source_input["source"]
    note = output["source_note"]
    lines = [
        "---",
        f"source: {_yaml_scalar(source.get('source_id'))}",
        f"source_url: {_yaml_scalar(source.get('source_url'))}",
        f"video_id: {_yaml_scalar(source.get('video_id'))}",
        f"content_mode: {_yaml_scalar(source.get('content_mode'))}",
        "note_mode: personal_shadow",
        f"decision_policy: {_yaml_scalar(POLICY_VERSION)}",
        f"analyzer_version: {_yaml_scalar(source.get('analyzer_version'))}",
        f"schema_version: {_yaml_scalar(PERSONAL_SCHEMA_VERSION)}",
        "verification_status: unverified",
        "---",
        "",
        f"# {note['title']}",
        "",
        "## 一句话总结",
        "",
        note["one_sentence_summary"],
        "",
        "## 核心观点",
        "",
    ]
    for index, point in enumerate(note["core_points"], 1):
        lines.extend(
            [
                f"### {index}. {point['title']}",
                "",
                point["explanation"],
                "",
            ]
        )
    if decision["has_methods"]:
        lines.extend(["## 方法与步骤", ""])
        for index, step in enumerate(note["method"]["steps"], 1):
            lines.append(f"{index}. **{step['action']}**")
            if step["explanation"]:
                lines.extend(["", f"   {step['explanation']}"])
            lines.append("")
    if note["applications"]:
        lines.extend(["## 实际应用", ""])
        for item in note["applications"]:
            lines.append(f"- **{item['scenario']}**：{item['use']}")
        lines.append("")
    if note["related_topics"] or note["future_uses"]:
        lines.extend(["## 我的知识沉淀", ""])
        if note["related_topics"]:
            lines.append("- 可能关联主题：" + "、".join(note["related_topics"]))
        for item in note["future_uses"]:
            lines.append(f"- {item}")
        lines.append("")
    if decision["has_actions"]:
        lines.extend(["## 行动清单", ""])
        for item in note["action_items"]:
            lines.append(f"- [ ] {item}")
        lines.append("")
    if note["cautions"] or note["quality_notice"]:
        lines.extend(["## 注意事项", ""])
        for item in note["cautions"]:
            lines.append(f"- {item}")
        if note["quality_notice"]:
            lines.append(f"- {note['quality_notice']}")
        lines.append("")
    lines.extend(
        [
            "## 来源信息",
            "",
            f"- 来源：抖音视频 {source.get('video_id')}",
            f"- 视频：{source.get('title')}",
            f"- 链接：{source.get('source_url')}",
            "- 处理方式：AI 整理",
            "- 可信状态：未经外部事实核验",
            "",
        ]
    )
    return "\n".join(lines)
