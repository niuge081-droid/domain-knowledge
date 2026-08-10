from __future__ import annotations

import math
import re
from difflib import SequenceMatcher
from typing import Any


TRANSCRIPT_STATUSES = {
    "usable",
    "short_but_usable",
    "low_confidence",
    "hallucination_suspected",
    "no_speech",
    "failed",
}
MEANINGFUL_MARKERS = (
    "是",
    "要",
    "可以",
    "因为",
    "所以",
    "如果",
    "方法",
    "步骤",
    "如何",
    "需要",
    "建议",
    "首先",
    "然后",
    "最后",
    "核心",
    "本质",
    "通过",
)
LYRIC_OR_NOISE_MARKERS = (
    "啦啦啦",
    "啊啊啊",
    "哦哦哦",
    "试试试",
    "字幕由",
    "感谢观看",
    "请不吝点赞",
)


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", "", value)


def _ngram_repetition_ratio(text: str, size: int = 4) -> float:
    normalized = _clean_text(text)
    if len(normalized) < size * 2:
        return 0.0
    grams = [
        normalized[index : index + size]
        for index in range(len(normalized) - size + 1)
    ]
    return max(0.0, 1.0 - len(set(grams)) / len(grams))


def _sentence_repetition_ratio(text: str) -> float:
    sentences = [
        part.strip()
        for part in re.split(r"[\n。！？!?；;]+", text)
        if part.strip()
    ]
    if len(sentences) < 2:
        return 0.0
    return max(0.0, 1.0 - len(set(sentences)) / len(sentences))


def _semantic_proposition(text: str) -> bool:
    normalized = _clean_text(text)
    if len(normalized) < 8:
        return False
    if any(marker in normalized for marker in MEANINGFUL_MARKERS):
        return True
    return len(normalized) >= 18 and bool(re.search(r"[，。！？；,:!?;]", text))


def _text_similarity(left: str | None, right: str | None) -> float | None:
    if not left or not right:
        return None
    first = _clean_text(left)
    second = _clean_text(right)
    if len(first) < 12 or len(second) < 12:
        return None
    return SequenceMatcher(None, first, second).ratio()


def _ocr_overlap(transcript: str, ocr_text: str | None) -> float | None:
    if not ocr_text:
        return None
    left = _clean_text(transcript)
    right = _clean_text(ocr_text)
    if len(left) < 12 or len(right) < 12:
        return None
    left_bigrams = {left[index : index + 2] for index in range(len(left) - 1)}
    right_bigrams = {right[index : index + 2] for index in range(len(right) - 1)}
    if not left_bigrams or not right_bigrams:
        return None
    return len(left_bigrams & right_bigrams) / min(
        len(left_bigrams),
        len(right_bigrams),
    )


def evaluate_transcript(
    payload: dict[str, Any],
    text: str,
    media_duration: float | None,
    *,
    title: str | None = None,
    alternate_text: str | None = None,
    ocr_text: str | None = None,
    ocr_expected_alignment: bool = False,
) -> dict[str, Any]:
    stripped_text = text.strip()
    raw_segments = payload.get("segments")
    if not stripped_text or not isinstance(raw_segments, list) or not raw_segments:
        return {
            "status": "failed",
            "passed": False,
            "reasons": ["转写文本或时间片段为空"],
            "quality_warnings": ["transcript_empty"],
            "requires_human_review": True,
        }

    reasons: list[str] = []
    warnings: list[str] = []
    hallucination_signals: list[str] = []
    valid_segments: list[dict[str, Any]] = []
    timestamp_valid = True
    previous_end = 0.0
    for index, raw_segment in enumerate(raw_segments):
        if not isinstance(raw_segment, dict):
            timestamp_valid = False
            warnings.append(f"segment_{index}_not_object")
            continue
        segment_text = str(raw_segment.get("text") or "").strip()
        try:
            start = float(
                raw_segment.get("start")
                if raw_segment.get("start") is not None
                else previous_end
            )
            end = float(raw_segment.get("end") or start)
        except (TypeError, ValueError):
            timestamp_valid = False
            warnings.append(f"segment_{index}_timestamp_invalid")
            continue
        if (
            not math.isfinite(start)
            or not math.isfinite(end)
            or start < 0
            or end < start
            or start + 0.25 < previous_end
            or (
                media_duration
                and media_duration > 0
                and end > float(media_duration) + 2.0
            )
        ):
            timestamp_valid = False
            warnings.append(f"segment_{index}_timestamp_invalid")
        previous_end = max(previous_end, end)
        if segment_text:
            valid_segments.append(
                {
                    "text": segment_text,
                    "start": start,
                    "end": end,
                    "avg_logprob": float(
                        raw_segment.get("avg_logprob")
                        if raw_segment.get("avg_logprob") is not None
                        else -0.5
                    ),
                    "no_speech_prob": float(
                        raw_segment.get("no_speech_prob") or 0.0
                    ),
                    "compression_ratio": float(
                        raw_segment.get("compression_ratio") or 0.0
                    ),
                }
            )

    if not valid_segments:
        return {
            "status": "failed",
            "passed": False,
            "reasons": ["没有非空转写片段"],
            "quality_warnings": sorted(set(warnings + ["no_nonempty_segment"])),
            "requires_human_review": True,
        }

    duration = float(media_duration or max(segment["end"] for segment in valid_segments))
    duration = max(duration, 0.001)
    text_characters = len(_clean_text(stripped_text))
    characters_per_second = text_characters / duration
    voiced_segments = [
        segment for segment in valid_segments if segment["no_speech_prob"] < 0.6
    ]
    voiced_seconds = sum(
        max(0.0, segment["end"] - segment["start"])
        for segment in voiced_segments
    )
    voiced_coverage = min(1.0, voiced_seconds / duration)
    final_end = max(segment["end"] for segment in valid_segments)
    timeline_coverage = min(1.0, final_end / duration)
    avg_logprob = sum(
        segment["avg_logprob"] for segment in valid_segments
    ) / len(valid_segments)
    avg_no_speech = sum(
        segment["no_speech_prob"] for segment in valid_segments
    ) / len(valid_segments)
    max_no_speech = max(segment["no_speech_prob"] for segment in valid_segments)
    max_compression = max(
        segment["compression_ratio"] for segment in valid_segments
    )
    high_no_speech_text_segments = [
        segment
        for segment in valid_segments
        if segment["no_speech_prob"] >= 0.6
        and len(_clean_text(segment["text"])) >= 6
    ]
    high_no_speech_ratio = (
        len(high_no_speech_text_segments) / len(valid_segments)
    )
    ngram_repetition = _ngram_repetition_ratio(stripped_text)
    sentence_repetition = _sentence_repetition_ratio(stripped_text)
    semantic_proposition = _semantic_proposition(stripped_text)
    alternate_similarity = _text_similarity(stripped_text, alternate_text)
    ocr_overlap = _ocr_overlap(stripped_text, ocr_text)
    title_similarity = _text_similarity(stripped_text, title)

    if not timestamp_valid:
        hallucination_signals.append("时间戳顺序或范围异常")
        warnings.append("timestamp_invalid")
    if high_no_speech_ratio >= 0.25:
        hallucination_signals.append("高 no-speech 区间仍持续生成文本")
        warnings.append("high_no_speech_text")
    if voiced_coverage < 0.08 and text_characters >= 20:
        hallucination_signals.append("转写长度与有效语音覆盖明显不匹配")
        warnings.append("speech_text_mismatch")
    if ngram_repetition >= 0.5 or sentence_repetition >= 0.45:
        hallucination_signals.append("转写存在极端重复或相同句循环")
        warnings.append("extreme_repetition")
    if any(marker in stripped_text for marker in LYRIC_OR_NOISE_MARKERS):
        hallucination_signals.append("转写包含歌词式或无意义重复片段")
        warnings.append("lyric_or_noise_pattern")
    if alternate_similarity is not None and alternate_similarity < 0.35:
        hallucination_signals.append("二次转写结果明显不一致")
        warnings.append("alternate_transcript_conflict")
    if (
        avg_no_speech >= 0.4
        and text_characters < 80
        and title_similarity is not None
        and title_similarity < 0.15
    ):
        hallucination_signals.append(
            "短转写同时出现偏高 no-speech 与极低标题相关性"
        )
        warnings.append("short_low_speech_low_title_alignment")
    if (
        ocr_expected_alignment
        and ocr_overlap is not None
        and ocr_overlap < 0.03
        and text_characters >= 25
    ):
        hallucination_signals.append("转写与视觉 OCR 证据明显缺少一致内容")
        warnings.append("ocr_transcript_conflict")

    if not semantic_proposition:
        reasons.append("转写未形成可独立理解的完整命题")
        warnings.append("semantic_proposition_missing")
    if avg_logprob < -1.1:
        reasons.append("平均 log probability 偏低")
        warnings.append("low_avg_logprob")
    if avg_no_speech >= 0.5:
        reasons.append("整体 no-speech probability 偏高")
        warnings.append("high_avg_no_speech")
    if max_compression >= 2.4:
        reasons.append("compression ratio 过高")
        warnings.append("high_compression_ratio")
    if timeline_coverage < 0.5 and duration > 15:
        reasons.append("转写时间线未覆盖视频主要区间")
        warnings.append("low_timeline_coverage")
    if characters_per_second > 12:
        reasons.append("字符生成速度异常偏高")
        warnings.append("characters_per_second_high")

    if hallucination_signals:
        status = "hallucination_suspected"
        reasons.extend(hallucination_signals)
    elif voiced_coverage < 0.03 and text_characters < 12:
        status = "no_speech"
        reasons.append("未检测到足够的有效语音内容")
    elif (
        not semantic_proposition
        or avg_logprob < -1.1
        or avg_no_speech >= 0.5
        or max_compression >= 2.4
        or not timestamp_valid
    ):
        status = "low_confidence"
    elif duration <= 12 or text_characters < 100 or len(valid_segments) < 3:
        status = "short_but_usable"
        reasons.append("视频或转写较短，但已形成可核验的完整命题")
    else:
        status = "usable"
        reasons.append("转写覆盖、置信度和语义完整性满足使用条件")

    if title_similarity is not None:
        reasons.append(
            "标题相关性仅作辅助信号："
            f"{title_similarity:.2f}"
        )
    return {
        "status": status,
        "passed": status in {"usable", "short_but_usable"},
        "language": payload.get("language"),
        "text_characters": text_characters,
        "characters_per_second": round(characters_per_second, 4),
        "segment_count": len(raw_segments),
        "nonempty_segment_count": len(valid_segments),
        "final_segment_end": round(final_end, 4),
        "media_duration": media_duration,
        "timeline_coverage_ratio": round(timeline_coverage, 4),
        "coverage_ratio": round(timeline_coverage, 4),
        "speech_coverage_ratio": round(voiced_coverage, 4),
        "average_log_probability": round(avg_logprob, 4),
        "average_no_speech_probability": round(avg_no_speech, 4),
        "maximum_no_speech_probability": round(max_no_speech, 4),
        "high_no_speech_text_ratio": round(high_no_speech_ratio, 4),
        "maximum_compression_ratio": round(max_compression, 4),
        "repeated_ngram_ratio": round(ngram_repetition, 4),
        "repeated_sentence_ratio": round(sentence_repetition, 4),
        "timestamps_valid": timestamp_valid,
        "semantic_proposition": semantic_proposition,
        "alternate_transcript_similarity": (
            round(alternate_similarity, 4)
            if alternate_similarity is not None
            else None
        ),
        "ocr_transcript_overlap": (
            round(ocr_overlap, 4) if ocr_overlap is not None else None
        ),
        "reasons": reasons,
        "quality_warnings": sorted(set(warnings)),
        "requires_human_review": True,
    }
