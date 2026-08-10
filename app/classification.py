from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable


CONTENT_CLASSES = {
    "knowledge",
    "opinion",
    "news",
    "advertisement",
    "entertainment",
    "personal_life",
    "uncertain",
}
CONTENT_MODES = {
    "audio_primary",
    "visual_primary",
    "mixed",
    "low_information",
    "unknown",
}
KEYWORDS = {
    "advertisement": (
        "直播间",
        "下单",
        "购买",
        "优惠",
        "折扣",
        "清仓",
        "上新",
        "同款",
        "涨价",
        "囤",
        "寿喜烧",
        "安德玛",
        "到手",
        "仅需",
        "便宜",
    ),
    "knowledge": (
        "如何",
        "方法",
        "步骤",
        "原理",
        "技巧",
        "教程",
        "面试",
        "求职",
        "知识库",
        "obsidian",
        "rag",
        "pdf",
        "训练",
        "算法",
        "人工智能",
        "学英语",
        "英语口语",
        "实用英语",
    ),
    "opinion": (
        "我认为",
        "本质",
        "观点",
        "在我看来",
        "建议",
        "不要",
        "应该",
    ),
    "news": (
        "最新",
        "发布",
        "宣布",
        "消息",
        "今日",
        "刚刚",
        "新闻",
    ),
    "entertainment": (
        "搞笑",
        "段子",
        "整活",
        "剧情",
        "挑战",
        "舞蹈",
        "明星",
    ),
    "personal_life": (
        "日常",
        "vlog",
        "我的一天",
        "生活记录",
        "旅行",
        "探店",
    ),
}


def _combined_text(values: Iterable[str | None]) -> str:
    return "\n".join(str(value or "").lower() for value in values)


def classify_content_rules(
    *,
    title: str | None,
    transcript_text: str | None,
    ocr_text: str | None = None,
) -> dict[str, Any]:
    text = _combined_text((title, transcript_text, ocr_text))
    scores: dict[str, float] = defaultdict(float)
    matched: dict[str, list[str]] = defaultdict(list)
    title_text = str(title or "").lower()
    for content_class, keywords in KEYWORDS.items():
        for keyword in keywords:
            lowered = keyword.lower()
            if lowered in text:
                scores[content_class] += 1.0
                if lowered in title_text:
                    scores[content_class] += 0.5
                matched[content_class].append(keyword)

    if not scores:
        return {
            "content_class": "uncertain",
            "confidence": 0.2,
            "reasons": ["没有足够的规则特征支持稳定分类"],
            "matched_keywords": {},
            "method": "rules",
        }
    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    winner, winner_score = ranked[0]
    runner_score = ranked[1][1] if len(ranked) > 1 else 0.0
    if winner_score == runner_score:
        selected = "uncertain"
        confidence = 0.35
        reasons = ["最高规则分并列，保守标记为 uncertain"]
    else:
        selected = winner
        margin = winner_score - runner_score
        confidence = min(0.95, 0.5 + winner_score * 0.08 + margin * 0.08)
        reasons = [
            f"{winner} 规则特征最高：{winner_score:.1f}",
            "命中关键词：" + "、".join(matched[winner]),
        ]
    return {
        "content_class": selected,
        "confidence": round(confidence, 4),
        "reasons": reasons,
        "matched_keywords": dict(matched),
        "scores": dict(scores),
        "method": "rules",
    }


def reconcile_content_classification(
    rule_result: dict[str, Any],
    model_result: dict[str, Any] | None,
) -> dict[str, Any]:
    if model_result is None:
        result = dict(rule_result)
        result["model_result"] = None
    else:
        model_class = str(model_result.get("content_class") or "uncertain")
        model_confidence = float(model_result.get("confidence") or 0.0)
        if model_class not in CONTENT_CLASSES:
            model_class = "uncertain"
            model_confidence = 0.0
        rule_class = str(rule_result.get("content_class") or "uncertain")
        if model_class == rule_class and model_class != "uncertain":
            result = dict(rule_result)
            result["confidence"] = round(
                min(
                    0.99,
                    (
                        float(rule_result.get("confidence") or 0.0)
                        + model_confidence
                    )
                    / 2
                    + 0.1,
                ),
                4,
            )
            result["reasons"] = list(result.get("reasons") or []) + [
                "规则分类与结构化模型分类一致"
            ]
        elif rule_class == "uncertain" and model_confidence >= 0.8:
            result = {
                "content_class": model_class,
                "confidence": round(model_confidence * 0.8, 4),
                "reasons": ["规则证据不足，采用高置信结构化模型分类"],
                "matched_keywords": rule_result.get("matched_keywords") or {},
                "scores": rule_result.get("scores") or {},
                "method": "rules_and_model",
            }
        else:
            result = {
                "content_class": "uncertain",
                "confidence": round(
                    min(
                        float(rule_result.get("confidence") or 0.0),
                        model_confidence,
                    ),
                    4,
                ),
                "reasons": [
                    f"规则分类 {rule_class} 与模型分类 {model_class} 冲突"
                ],
                "matched_keywords": rule_result.get("matched_keywords") or {},
                "scores": rule_result.get("scores") or {},
                "method": "rules_and_model",
            }
        result["model_result"] = {
            "content_class": model_class,
            "confidence": model_confidence,
            "reasons": list(model_result.get("reasons") or []),
        }

    content_class = str(result["content_class"])
    non_promotable = content_class in {
        "advertisement",
        "entertainment",
        "personal_life",
    }
    result["knowledge_proposals_allowed"] = not non_promotable
    result["automatic_source_publication_allowed"] = False
    result["save_decision_required"] = non_promotable
    return result


def classify_content_mode(
    *,
    transcript_status: str,
    transcript_characters: int,
    ocr_characters: int,
    visual_status: str,
) -> dict[str, Any]:
    audio_usable = transcript_status in {"usable", "short_but_usable"}
    visual_usable = visual_status == "usable" and ocr_characters >= 8
    if audio_usable and visual_usable:
        mode = "mixed"
        confidence = 0.9
        reasons = ["可用语音转写与可用视觉文字同时存在"]
    elif audio_usable:
        mode = "audio_primary"
        confidence = 0.9
        reasons = ["语音转写可用，视觉文字不足以构成主要证据"]
    elif visual_usable:
        mode = "visual_primary"
        confidence = 0.9
        reasons = ["语音转写不可用，但视觉 OCR 提供了主要信息"]
    elif transcript_characters < 8 and ocr_characters < 8:
        mode = "low_information"
        confidence = 0.85
        reasons = ["语音与视觉文本信息量均不足"]
    else:
        mode = "unknown"
        confidence = 0.4
        reasons = ["现有模态证据不足或质量状态冲突"]
    return {
        "content_mode": mode,
        "confidence": confidence,
        "reasons": reasons,
    }
