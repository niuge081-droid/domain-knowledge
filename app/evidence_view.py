from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Iterable, Mapping

from app.evidence import EvidenceError, validate_evidence_manifest


POLICY_VERSION = "evidence-view-v1"
SINGLE_PASS_MAX_CHARS = 350_000
COMPRESSED_PASS_MAX_CHARS = 600_000
CHUNK_DURATION_MS = 180_000
CHUNK_OVERLAP_MS = 15_000

_DIGIT_TOKEN = re.compile(r"\d+(?:[.,]\d+)?%?")
_LATIN_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_.+/#-]{1,}")
_METHOD_MARKER = re.compile(
    r"(第[一二三四五六七八九十\d]+步|步骤|流程|方法|先.{0,8}再|然后|最后|"
    r"step\s*\d+|workflow|pipeline)",
    re.I,
)
_STATE_MARKER = re.compile(
    r"(成功|失败|完成|开始|停止|启用|禁用|变更|切换|增加|减少|上升|下降|"
    r"通过|拒绝|阻断|恢复|异常|状态)",
)
_TECH_MARKER = re.compile(
    r"(AI|Agent|RAG|LLM|API|OCR|ASR|Whisper|Token|JSON|SQL|SQLite|"
    r"Python|JavaScript|TypeScript|Git|Docker|Kubernetes|模型|算法|架构|"
    r"数据库|向量|检索|部署|并发|缓存|消息队列)",
    re.I,
)


class EvidenceViewError(RuntimeError):
    """Canonical Evidence cannot be converted into a bounded analyzer view."""


@dataclass(frozen=True)
class EvidenceViewPolicy:
    version: str = POLICY_VERSION
    near_duplicate_ratio: float = 0.92
    near_duplicate_window_ms: int = 15_000
    transcript_group_ms: int = 30_000
    transcript_group_chars: int = 900
    compressed_visual_items_per_minute: int = 12


@dataclass(frozen=True)
class InputPreflight:
    input_chars: int
    estimated_tokens: int
    evidence_count: int
    ocr_count: int
    transcript_count: int
    view_item_count: int
    view_hash: str
    policy_version: str
    route: str
    estimate_method: str = "ceil(characters/2)"

    def as_dict(self) -> dict[str, Any]:
        return {
            "input_chars": self.input_chars,
            "estimated_tokens": self.estimated_tokens,
            "evidence_count": self.evidence_count,
            "ocr_count": self.ocr_count,
            "transcript_count": self.transcript_count,
            "view_item_count": self.view_item_count,
            "view_hash": self.view_hash,
            "policy_version": self.policy_version,
            "route": self.route,
            "estimate_method": self.estimate_method,
        }


def canonical_json_bytes(value: Mapping[str, Any]) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def payload_sha256(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def _clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _normalized_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).lower()
    return re.sub(r"[\W_]+", "", normalized)


def _protected_tokens(value: str) -> tuple[str, ...]:
    normalized = unicodedata.normalize("NFKC", value)
    tokens = _DIGIT_TOKEN.findall(normalized)
    tokens.extend(token.lower() for token in _LATIN_TOKEN.findall(normalized))
    return tuple(sorted(set(tokens)))


def _importance(text: str, evidence_type: str) -> str:
    if (
        _DIGIT_TOKEN.search(text)
        or _METHOD_MARKER.search(text)
        or _STATE_MARKER.search(text)
        or _TECH_MARKER.search(text)
    ):
        return "high"
    if evidence_type in {"transcript", "metadata"} or len(text) >= 12:
        return "medium"
    return "low"


def _format_time(milliseconds: int | None) -> str:
    if milliseconds is None:
        return ""
    seconds = max(0, int(milliseconds) // 1000)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _time_range(start_ms: int | None, end_ms: int | None) -> str:
    if start_ms is None and end_ms is None:
        return ""
    start = _format_time(start_ms)
    end = _format_time(end_ms if end_ms is not None else start_ms)
    return f"{start}-{end}"


def _range_values(item: Mapping[str, Any]) -> tuple[int | None, int | None]:
    start = item.get("start_ms")
    end = item.get("end_ms")
    start_ms = int(start) if isinstance(start, (int, float)) else None
    end_ms = int(end) if isinstance(end, (int, float)) else start_ms
    return start_ms, end_ms


def _compact_item(item: Mapping[str, Any]) -> dict[str, Any] | None:
    text = _clean_text(item.get("excerpt"))
    if not text:
        return None
    start_ms, end_ms = _range_values(item)
    evidence_type = str(item.get("evidence_type") or "unknown")
    evidence_ref = _clean_text(item.get("evidence_ref"))
    if not evidence_ref:
        return None
    return {
        "start_ms": start_ms,
        "end_ms": end_ms,
        "time_range": _time_range(start_ms, end_ms),
        "type": evidence_type,
        "text": text,
        "importance": _importance(text, evidence_type),
        "confidence": round(float(item.get("confidence") or 0.0), 4),
        "canonical_refs": [evidence_ref],
    }


def _merge_item(target: dict[str, Any], source: Mapping[str, Any]) -> None:
    starts = [
        value
        for value in (target.get("start_ms"), source.get("start_ms"))
        if isinstance(value, int)
    ]
    ends = [
        value
        for value in (target.get("end_ms"), source.get("end_ms"))
        if isinstance(value, int)
    ]
    target["start_ms"] = min(starts) if starts else None
    target["end_ms"] = max(ends) if ends else target["start_ms"]
    target["time_range"] = _time_range(target["start_ms"], target["end_ms"])
    target["confidence"] = round(
        max(float(target.get("confidence") or 0), float(source.get("confidence") or 0)),
        4,
    )
    if source.get("importance") == "high":
        target["importance"] = "high"
    refs = list(target.get("canonical_refs") or [])
    for value in source.get("canonical_refs") or []:
        if value not in refs:
            refs.append(value)
    target["canonical_refs"] = refs


def _ocr_items(
    items: Iterable[Mapping[str, Any]],
    policy: EvidenceViewPolicy,
) -> list[dict[str, Any]]:
    compact = [
        value
        for item in items
        if (value := _compact_item(item)) is not None
    ]
    compact.sort(
        key=lambda item: (
            item["start_ms"] if item["start_ms"] is not None else -1,
            item["text"],
        )
    )
    result: list[dict[str, Any]] = []
    exact: dict[str, int] = {}
    for item in compact:
        key = _normalized_text(item["text"])
        if not key:
            continue
        if key in exact:
            _merge_item(result[exact[key]], item)
            continue
        matched_index: int | None = None
        start_ms = item["start_ms"]
        for index in range(len(result) - 1, max(-1, len(result) - 80), -1):
            previous = result[index]
            previous_start = previous["start_ms"]
            if (
                isinstance(start_ms, int)
                and isinstance(previous_start, int)
                and start_ms - previous_start > policy.near_duplicate_window_ms
            ):
                break
            if _protected_tokens(item["text"]) != _protected_tokens(previous["text"]):
                continue
            previous_key = _normalized_text(previous["text"])
            ratio = SequenceMatcher(None, key, previous_key, autojunk=False).ratio()
            if ratio >= policy.near_duplicate_ratio:
                matched_index = index
                break
        if matched_index is not None:
            _merge_item(result[matched_index], item)
            exact[key] = matched_index
            continue
        exact[key] = len(result)
        result.append(item)
    return result


def _transcript_items(
    items: Iterable[Mapping[str, Any]],
    policy: EvidenceViewPolicy,
) -> list[dict[str, Any]]:
    source = [
        value
        for item in items
        if (value := _compact_item(item)) is not None
    ]
    source.sort(key=lambda item: item["start_ms"] or 0)
    result: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for item in source:
        if current is None:
            current = dict(item)
            continue
        current_start = current["start_ms"] or 0
        item_end = item["end_ms"] or item["start_ms"] or current_start
        combined = f"{current['text']} {item['text']}".strip()
        if (
            item_end - current_start <= policy.transcript_group_ms
            and len(combined) <= policy.transcript_group_chars
        ):
            current["text"] = combined
            _merge_item(current, item)
            current["importance"] = _importance(current["text"], "transcript")
        else:
            result.append(current)
            current = dict(item)
    if current is not None:
        result.append(current)
    return result


def _compressed_visual_items(
    items: list[dict[str, Any]],
    policy: EvidenceViewPolicy,
) -> list[dict[str, Any]]:
    buckets: dict[int, list[dict[str, Any]]] = {}
    for item in items:
        bucket = int(item.get("start_ms") or 0) // 60_000
        buckets.setdefault(bucket, []).append(item)
    rank = {"high": 0, "medium": 1, "low": 2}
    result: list[dict[str, Any]] = []
    for bucket in sorted(buckets):
        values = sorted(
            buckets[bucket],
            key=lambda item: (
                rank.get(str(item.get("importance")), 3),
                -float(item.get("confidence") or 0),
                item.get("start_ms") or 0,
            ),
        )
        protected = [item for item in values if item["importance"] == "high"]
        remaining = [
            item for item in values if item["importance"] != "high"
        ][: policy.compressed_visual_items_per_minute]
        result.extend(sorted(protected + remaining, key=lambda item: item["start_ms"] or 0))
    return result


def build_evidence_view(
    manifest: Mapping[str, Any],
    *,
    policy: EvidenceViewPolicy | None = None,
    mode: str = "standard",
) -> dict[str, Any]:
    selected_policy = policy or EvidenceViewPolicy()
    if mode not in {"standard", "compressed"}:
        raise EvidenceViewError(f"未知 Evidence View mode：{mode}")
    try:
        validate_evidence_manifest(dict(manifest))
    except EvidenceError as exc:
        raise EvidenceViewError(str(exc)) from exc
    canonical_items = list(manifest.get("items") or [])
    by_type: dict[str, list[Mapping[str, Any]]] = {}
    for item in canonical_items:
        if isinstance(item, Mapping):
            by_type.setdefault(str(item.get("evidence_type") or "unknown"), []).append(item)
    transcript = _transcript_items(by_type.get("transcript", []), selected_policy)
    visual = _ocr_items(by_type.get("visual_ocr", []), selected_policy)
    if mode == "compressed":
        visual = _compressed_visual_items(visual, selected_policy)
    other = [
        value
        for evidence_type in sorted(by_type)
        if evidence_type not in {"transcript", "visual_ocr"}
        for item in by_type[evidence_type]
        if (value := _compact_item(item)) is not None
    ]
    items = sorted(
        transcript + visual + other,
        key=lambda item: (
            item["start_ms"] if item["start_ms"] is not None else -1,
            item["type"],
            item["text"],
        ),
    )
    for item in items:
        if (
            item["type"] == "visual_ocr"
            and len(item.get("canonical_refs") or []) >= 3
        ):
            start_ms, end_ms = _parse_time_range(str(item.get("time_range") or ""))
            if end_ms - start_ms >= selected_policy.near_duplicate_window_ms:
                item["text"] = f"画面持续展示：{item['text']}"
        item.pop("start_ms", None)
        item.pop("end_ms", None)
    counts = {
        "canonical_total": len(canonical_items),
        "canonical_ocr": len(by_type.get("visual_ocr", [])),
        "canonical_transcript": len(by_type.get("transcript", [])),
        "view_total": len(items),
        "view_ocr": sum(item["type"] == "visual_ocr" for item in items),
        "view_transcript": sum(item["type"] == "transcript" for item in items),
    }
    view = {
        "schema_version": "1.0",
        "policy_version": selected_policy.version,
        "mode": mode,
        "source_id": str(manifest.get("source_id") or ""),
        "canonical_manifest_hash": str(manifest.get("manifest_hash") or ""),
        "counts": counts,
        "items": items,
    }
    view["view_hash"] = payload_sha256(view)
    return view


def serialized_input_chars(payload: Mapping[str, Any], prompt_prefix: str = "") -> int:
    rendered = (
        prompt_prefix.rstrip()
        + "\n\n标准 Analyzer 输入：\n"
        + json.dumps(payload, ensure_ascii=False, sort_keys=True)
        + "\n"
    )
    return len(rendered)


def route_for_chars(input_chars: int) -> str:
    if input_chars <= SINGLE_PASS_MAX_CHARS:
        return "single_pass"
    if input_chars <= COMPRESSED_PASS_MAX_CHARS:
        return "compressed_single_pass"
    return "segmented"


def route_for_input(input_chars: int, *, duration_seconds: float) -> str:
    """Choose the safest Analyzer route from size and media duration.

    Character size remains authoritative when it already requires a more
    conservative route. Duration can only escalate the route; it can never
    downgrade it.
    """
    size_route = route_for_chars(input_chars)
    if duration_seconds >= 30 * 60:
        return "segmented"
    if duration_seconds >= 10 * 60 and size_route == "single_pass":
        return "compressed_single_pass"
    return size_route


def build_preflight(
    payload: Mapping[str, Any],
    *,
    manifest: Mapping[str, Any],
    prompt_prefix: str = "",
    route: str | None = None,
) -> InputPreflight:
    view = payload.get("evidence_view")
    if not isinstance(view, Mapping):
        raise EvidenceViewError("Analyzer 输入缺少 evidence_view")
    chars = serialized_input_chars(payload, prompt_prefix)
    canonical_items = list(manifest.get("items") or [])
    duration_value = (payload.get("source") or {}).get("duration_seconds", 0)
    try:
        duration_seconds = max(0.0, float(duration_value or 0))
    except (TypeError, ValueError):
        duration_seconds = 0.0
    chosen_route = route or route_for_input(
        chars,
        duration_seconds=duration_seconds,
    )
    return InputPreflight(
        input_chars=chars,
        estimated_tokens=math.ceil(chars / 2),
        evidence_count=len(canonical_items),
        ocr_count=sum(
            item.get("evidence_type") == "visual_ocr"
            for item in canonical_items
            if isinstance(item, Mapping)
        ),
        transcript_count=sum(
            item.get("evidence_type") == "transcript"
            for item in canonical_items
            if isinstance(item, Mapping)
        ),
        view_item_count=len(view.get("items") or []),
        view_hash=str(view.get("view_hash") or ""),
        policy_version=str(view.get("policy_version") or ""),
        route=chosen_route,
    )


def _parse_time_range(value: str) -> tuple[int, int]:
    try:
        start_text, end_text = value.split("-", 1)
        start_minute, start_second = start_text.split(":", 1)
        end_minute, end_second = end_text.split(":", 1)
        start = (int(start_minute) * 60 + int(start_second)) * 1000
        end = (int(end_minute) * 60 + int(end_second)) * 1000
        return start, max(start, end)
    except (ValueError, AttributeError):
        return 0, 0


def segment_evidence_view(
    view: Mapping[str, Any],
    *,
    duration_seconds: float,
    chunk_duration_ms: int = CHUNK_DURATION_MS,
    overlap_ms: int = CHUNK_OVERLAP_MS,
) -> list[dict[str, Any]]:
    if chunk_duration_ms <= overlap_ms or overlap_ms < 0:
        raise EvidenceViewError("分段长度必须大于重叠长度")
    items = [dict(item) for item in view.get("items") or [] if isinstance(item, Mapping)]
    maximum_end = max(
        [_parse_time_range(str(item.get("time_range") or ""))[1] for item in items]
        + [int(max(0.0, duration_seconds) * 1000)]
    )
    if maximum_end <= 0:
        maximum_end = chunk_duration_ms
    chunks: list[dict[str, Any]] = []
    persistent_visual_items_seen: set[tuple[str, ...]] = set()
    start = 0
    index = 1
    while start < maximum_end:
        nominal_end = min(maximum_end, start + chunk_duration_ms)
        transcript_boundaries = [
            (
                0
                if (
                    _METHOD_MARKER.search(str(item.get("text") or ""))
                    or re.search(r"(下面|接下来|最后|总结|首先|其次)[，,:：]?$", str(item.get("text") or ""))
                )
                else 1,
                abs(end - nominal_end),
                end,
            )
            for item in items
            if item.get("type") == "transcript"
            for item_start, end in [_parse_time_range(str(item.get("time_range") or ""))]
            if start + chunk_duration_ms - 20_000 <= end <= start + chunk_duration_ms + 20_000
            and item_start >= start
        ]
        end = (
            min(maximum_end, min(transcript_boundaries)[2])
            if transcript_boundaries
            else nominal_end
        )
        chunk_items: list[dict[str, Any]] = []
        for item in items:
            time_range = str(item.get("time_range") or "")
            item_start, item_end = _parse_time_range(time_range)
            if time_range and not (item_end >= start and item_start <= end):
                continue
            if (
                item.get("type") == "visual_ocr"
                and time_range
                and item_end - item_start > chunk_duration_ms
            ):
                persistent_key = tuple(
                    sorted(
                        str(ref)
                        for ref in item.get("canonical_refs") or []
                        if isinstance(ref, str)
                    )
                ) or (
                    time_range,
                    str(item.get("text") or ""),
                )
                if persistent_key in persistent_visual_items_seen:
                    continue
                persistent_visual_items_seen.add(persistent_key)
            chunk_items.append(item)
        refs = sorted(
            {
                ref
                for item in chunk_items
                for ref in item.get("canonical_refs") or []
                if isinstance(ref, str)
            }
        )
        chunks.append(
            {
                "chunk_id": f"chunk-{index:03d}",
                "time_range": _time_range(start, end),
                "items": chunk_items,
                "canonical_refs": refs,
            }
        )
        if end >= maximum_end:
            break
        start = max(start + 1, end - overlap_ms)
        index += 1
    return chunks
