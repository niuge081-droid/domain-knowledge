from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence


_SPACE = re.compile(r"\s+")
_TITLE_STOP = re.compile(r"[。；;：:，,！!？?#]")
_UNSAFE_ACTION = re.compile(r"(建议|推荐|应该|值得)(购买|买入|下单|部署|订阅|付费)")


def _clean(value: Any) -> str:
    text = _SPACE.sub(" ", str(value or "")).strip()
    return _UNSAFE_ACTION.sub(r"视频提到\2", text)


def _chunks(
    values: Sequence[Mapping[str, Any]],
    size: int,
) -> Iterable[list[Mapping[str, Any]]]:
    for index in range(0, len(values), size):
        yield list(values[index : index + size])


def _attributed_text(anchor: Mapping[str, Any]) -> str:
    text = _clean(anchor.get("text"))
    attribution = str(anchor.get("attribution") or "source_content")
    if attribution == "author_opinion":
        return text if re.search(r"(?:作者|视频作者)(?:认为|建议|指出|强调)", text) else f"作者认为，{text}"
    if attribution == "unverified_claim":
        return text if re.search(r"(?:视频|原视频)(?:称|声称|展示|提出)", text) else f"视频声称，{text}；该说法未经外部核验。"
    if attribution == "ocr_text":
        return text if re.search(r"(?:画面|界面)(?:中|上)?(?:展示|显示|出现|可见|写明)", text) else f"画面显示：{text}"
    if attribution == "model_synthesis":
        return f"根据视频内容整理：{text}"
    return text


def _section_title(text: str, index: int) -> str:
    candidate = _TITLE_STOP.split(_clean(text), maxsplit=1)[0].strip("：:，, ")
    if len(candidate) > 22:
        candidate = candidate[:22].rstrip()
    return candidate or f"核心内容 {index}"


def _specific_terms(packet: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    critical = [
        _clean(value)
        for value in packet.get("critical_terms") or ()
        if _clean(value)
    ]
    entities = [value for value in critical if re.search(r"[A-Za-z]", value)]
    source = packet.get("source") or {}
    source_title = _clean(source.get("source_title"))
    title_topic = _section_title(source_title, 1)
    topics: list[str] = []
    for value in [*entities, title_topic]:
        if value and value not in topics:
            topics.append(value)
        if len(topics) >= 8:
            break
    return topics[:8], entities[:8]


@dataclass(frozen=True)
class DeterministicSourceNoteGenerator:
    """Build a review-only Personal note when the external generator is unavailable."""

    generator_id: str = "deterministic-analyzer-fallback:v2"

    def __call__(
        self,
        packet: dict[str, Any],
        schema_path: Path,
        log_path: Path,
        feedback: str = "",
    ) -> dict[str, Any]:
        del schema_path, log_path, feedback
        anchors = list(packet.get("content_anchors") or ())
        if not anchors:
            raise ValueError("确定性兜底缺少内容锚点")

        required = [item for item in anchors if bool(item.get("required"))]
        if not required:
            raise ValueError("确定性兜底缺少必需核心锚点")

        # A fallback is a minimum readable note, not a transcript/OCR dump.
        # Compress only required Analyzer anchors into at most 18 paragraphs;
        # optional anchors remain available in the Audit layer.
        paragraph_size = max(1, (len(required) + 17) // 18)
        paragraphs = []
        for group in _chunks(required, paragraph_size):
            paragraphs.append(
                {
                    "text": "；".join(_attributed_text(item) for item in group),
                    "source_anchor_ids": [str(item["anchor_id"]) for item in group],
                }
            )

        section_count = min(6, max(3, (len(paragraphs) + 2) // 3))
        if len(paragraphs) < section_count:
            paragraphs.extend(paragraphs[-1:] * (section_count - len(paragraphs)))
        core_sections = []
        for section_index in range(section_count):
            start = round(section_index * len(paragraphs) / section_count)
            end = round((section_index + 1) * len(paragraphs) / section_count)
            group = paragraphs[start:end] or paragraphs[-1:]
            core_sections.append(
                {
                    "title": _section_title(group[0]["text"], section_index + 1),
                    "paragraphs": group[:4],
                }
            )

        source = packet.get("source") or {}
        analyzer = packet.get("analyzer") or {}
        summary = _clean(analyzer.get("summary")) or _clean(source.get("source_title"))
        critical_terms = [_clean(value) for value in packet.get("critical_terms") or ()]
        overview = [
            {
                "text": summary,
                "source_anchor_ids": [str(item["anchor_id"]) for item in required],
            }
        ]
        if critical_terms:
            overview.append(
                {
                    "text": "本条内容涉及的关键术语或来源数据包括："
                    + "、".join(critical_terms)
                    + "。具体适用性仍需结合来源限制人工判断。",
                    "source_anchor_ids": [],
                }
            )
        limitations = [_clean(value) for value in analyzer.get("limitations") or ()]
        if limitations:
            overview.append(
                {
                    "text": "使用边界：" + "；".join(limitations[:3]),
                    "source_anchor_ids": [],
                }
            )

        structure = packet.get("structure") or {}
        has_method = bool(structure.get("has_method"))
        max_steps = int(structure.get("method_max_steps") or 0)
        method_steps = []
        if has_method:
            for index, anchor in enumerate(required[:max_steps], 1):
                method_steps.append(
                    {
                        "title": _section_title(_attributed_text(anchor), index),
                        "text": _attributed_text(anchor),
                        "source_anchor_ids": [str(anchor["anchor_id"])],
                    }
                )

        cases = []
        for index, anchor in enumerate(
            [
                item
                for item in required
                if str(item.get("attribution")) in {"unverified_claim", "ocr_text"}
            ][:4],
            1,
        ):
            cases.append(
                {
                    "title": _section_title(_attributed_text(anchor), index),
                    "text": _attributed_text(anchor),
                    "source_anchor_ids": [str(anchor["anchor_id"])],
                }
            )

        topics, entities = _specific_terms(packet)
        links: list[str] = []
        title = _section_title(_clean(source.get("source_title")), 1)
        claim_items = [
            {
                "claim": _attributed_text(item),
                "attribution": str(item.get("attribution") or "source_content"),
                "source_anchor_ids": [str(item["anchor_id"])],
            }
            for item in required[:12]
        ]

        return {
            "source_note": {
                "title": title,
                "one_sentence_summary": summary,
                "overview": overview[:3],
                "core_sections": core_sections,
                "method": {
                    "present": has_method,
                    "synthesized_order": False,
                    "introduction": (
                        "以下步骤仅按来源已有结构整理。" if has_method else ""
                    ),
                    "steps": method_steps,
                },
                "cases_and_data": cases,
                "applications": [
                    {
                        "scenario": "学习与方案评估",
                        "use": "先阅读核心内容和使用边界，再决定哪些来源做法适合自己的设备、权限和实际目标。",
                    }
                ],
                "topics": topics,
                "entities": entities,
                "links": links,
                "transcription_uncertainties": [],
            },
            "backend": {
                "coverage_anchor_ids": [str(item["anchor_id"]) for item in required],
                "claim_review_items": claim_items,
            },
        }
