from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from app.pipeline import PROJECT_ROOT, PipelineError, atomic_write_json, utc_now


DEFAULT_PROMPT_PATH = PROJECT_ROOT / "prompts" / "knowledge_note.md"
DEFAULT_SCHEMA_PATH = PROJECT_ROOT / "prompts" / "knowledge_note.schema.json"
TIMESTAMP_PATTERN = re.compile(r"^(?:(\d{1,2}):)?(\d{2}):(\d{2})$")


def resolve_record_path(value: str | Path) -> Path:
    path = Path(value).expanduser().resolve()
    if path.is_dir():
        path = path / "source.json"
    if not path.is_file():
        raise PipelineError("analysis_input", f"找不到任务记录：{path}")
    return path


def format_timestamp(seconds: float) -> str:
    total_seconds = max(0, int(seconds))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def timestamp_to_seconds(value: str) -> int | None:
    match = TIMESTAMP_PATTERN.fullmatch(value.strip())
    if not match:
        return None
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2))
    seconds = int(match.group(3))
    if minutes >= 60:
        return None
    if seconds >= 60:
        return None
    return hours * 3600 + minutes * 60 + seconds


def artifact_path(record_path: Path, artifact: str) -> Path:
    candidate = Path(artifact)
    if candidate.is_absolute():
        return candidate
    return PROJECT_ROOT / candidate


def load_timed_transcript(
    transcript_json_path: Path,
) -> tuple[str, str, float]:
    try:
        payload = json.loads(transcript_json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PipelineError(
            "analysis_input",
            "转写 JSON 无法读取或格式无效",
        ) from exc

    segments = payload.get("segments") or []
    if not segments:
        raise PipelineError("analysis_input", "转写 JSON 没有时间片段")

    lines: list[str] = []
    raw_text_parts: list[str] = []
    final_end = 0.0
    for segment in segments:
        text = str(segment.get("text") or "").strip()
        if not text:
            continue
        start = float(segment.get("start") or 0)
        final_end = max(final_end, float(segment.get("end") or start))
        lines.append(f"[{format_timestamp(start)}] {text}")
        raw_text_parts.append(text)

    if not lines:
        raise PipelineError("analysis_input", "转写内容为空")
    return "\n".join(lines), "\n".join(raw_text_parts), final_end


def build_prompt(
    template_path: Path,
    record: dict[str, Any],
    timed_transcript: str,
) -> str:
    if not template_path.is_file():
        raise PipelineError("analysis_input", f"找不到分析模板：{template_path}")
    template = template_path.read_text(encoding="utf-8")
    video = record.get("video") or {}
    source = record.get("source") or {}
    replacements = {
        "{{TITLE}}": str(video.get("title") or ""),
        "{{SOURCE_URL}}": str(
            video.get("webpage_url") or source.get("input_url") or ""
        ),
        "{{VIDEO_ID}}": str(video.get("id") or ""),
        "{{DURATION}}": str(video.get("duration_seconds") or ""),
        "{{TIMED_TRANSCRIPT}}": timed_transcript,
    }
    prompt = template
    for placeholder, value in replacements.items():
        prompt = prompt.replace(placeholder, value)
    return prompt


def run_codex_analysis(
    prompt: str,
    schema_path: Path,
    log_path: Path,
) -> dict[str, Any]:
    codex_path = shutil.which("codex")
    if not codex_path:
        raise PipelineError("analysis", "找不到 Codex CLI")
    if not schema_path.is_file():
        raise PipelineError("analysis", f"找不到输出结构定义：{schema_path}")

    command = [
        codex_path,
        "exec",
        "--ephemeral",
        "--sandbox",
        "read-only",
        "--color",
        "never",
        "--output-schema",
        str(schema_path),
        "-C",
        str(PROJECT_ROOT),
        "-",
    ]
    completed = subprocess.run(
        command,
        input=prompt,
        check=False,
        capture_output=True,
        text=True,
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        "COMMAND\n"
        + " ".join(command)
        + "\n\nSTDERR\n"
        + completed.stderr,
        encoding="utf-8",
    )
    if completed.returncode != 0:
        details = completed.stderr.strip().splitlines()
        message = details[-1] if details else f"退出码 {completed.returncode}"
        raise PipelineError("analysis", f"Codex 分析失败：{message}")

    raw_output = completed.stdout.strip()
    try:
        payload = json.loads(raw_output)
    except json.JSONDecodeError as exc:
        raise PipelineError("analysis", "Codex 没有返回有效的结构化结果") from exc
    if not isinstance(payload, dict):
        raise PipelineError("analysis", "Codex 返回结果不是 JSON 对象")
    return payload


def clean_timestamps(values: Any, duration: float) -> list[str]:
    if not isinstance(values, list):
        return []
    cleaned: list[str] = []
    for value in values:
        if not isinstance(value, str):
            continue
        seconds = timestamp_to_seconds(value)
        if seconds is None or seconds > duration + 1:
            continue
        normalized = format_timestamp(seconds)
        if normalized not in cleaned:
            cleaned.append(normalized)
    return cleaned


def normalize_analysis(
    payload: dict[str, Any],
    raw_transcript: str,
    duration: float,
) -> dict[str, Any]:
    normalized = dict(payload)
    for point in normalized.get("core_points") or []:
        point["evidence_timestamps"] = clean_timestamps(
            point.get("evidence_timestamps"),
            duration,
        )
    for step in normalized.get("procedure") or []:
        step["evidence_timestamps"] = clean_timestamps(
            step.get("evidence_timestamps"),
            duration,
        )

    verified_corrections: list[dict[str, Any]] = []
    uncertain_terms = list(normalized.get("uncertain_terms") or [])
    for correction in normalized.get("transcript_corrections") or []:
        raw_value = str(correction.get("raw") or "").strip()
        timestamp = str(correction.get("evidence_timestamp") or "").strip()
        seconds = timestamp_to_seconds(timestamp)
        if raw_value and raw_value in raw_transcript and seconds is not None:
            if seconds <= duration + 1:
                correction["evidence_timestamp"] = format_timestamp(seconds)
                verified_corrections.append(correction)
                continue
        uncertain_terms.append(
            {
                "text": raw_value or str(correction.get("corrected") or ""),
                "reason": "自动分析提出了修正，但无法在原始转写中直接核对",
                "evidence_timestamp": (
                    format_timestamp(seconds)
                    if seconds is not None and seconds <= duration + 1
                    else ""
                ),
            }
        )
    normalized["transcript_corrections"] = verified_corrections

    normalized_uncertain: list[dict[str, Any]] = []
    for item in uncertain_terms:
        timestamp = str(item.get("evidence_timestamp") or "").strip()
        seconds = timestamp_to_seconds(timestamp)
        normalized_uncertain.append(
            {
                "text": str(item.get("text") or "").strip(),
                "reason": str(item.get("reason") or "").strip(),
                "evidence_timestamp": (
                    format_timestamp(seconds)
                    if seconds is not None and seconds <= duration + 1
                    else ""
                ),
            }
        )
    normalized["uncertain_terms"] = normalized_uncertain
    return normalized


def yaml_string(value: Any) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def timestamp_label(values: list[str]) -> str:
    return "、".join(values) if values else "未定位"


def render_note(record: dict[str, Any], analysis: dict[str, Any]) -> str:
    video = record.get("video") or {}
    source = record.get("source") or {}
    quality = (record.get("quality") or {}).get("transcript") or {}
    title = analysis.get("corrected_title") or video.get("title") or "抖音视频笔记"
    source_url = video.get("webpage_url") or source.get("input_url") or ""
    tags = [
        str(tag).strip().lstrip("#")
        for tag in analysis.get("tags") or []
        if str(tag).strip()
    ]

    lines = [
        "---",
        "type: source",
        "status: draft",
        "review_status: pending",
        "source_platform: douyin",
        f"source_url: {yaml_string(source_url)}",
        f"video_id: {yaml_string(video.get('id') or '')}",
        f"duration_seconds: {video.get('duration_seconds') or 0}",
        f"transcript_status: {yaml_string(record.get('status') or '')}",
        "ai_use: review_required",
        "tags:",
    ]
    lines.extend(f"  - {yaml_string(tag)}" for tag in tags)
    if not tags:
        lines.append("  - 抖音素材")
    lines.extend(
        [
            "---",
            "",
            f"# {title}",
            "",
            "> [!warning] 待人工审核",
            "> 本文由 AI 根据自动转写整理。时间戳可回到原视频核对；同音词修正和总结不能替代人工确认。",
            "",
            "## 一句话结论",
            "",
            str(analysis.get("one_sentence_summary") or "尚未生成。"),
            "",
            "## 核心观点",
            "",
        ]
    )
    for index, point in enumerate(analysis.get("core_points") or [], start=1):
        lines.extend(
            [
                f"### {index}. {point.get('point', '')}",
                "",
                f"- 说明：{point.get('explanation', '')}",
                f"- 原视频位置：{timestamp_label(point.get('evidence_timestamps') or [])}",
                "",
            ]
        )

    lines.extend(["## 方法与步骤", ""])
    for step in analysis.get("procedure") or []:
        lines.extend(
            [
                f"### {step.get('step', '')}. {step.get('action', '')}",
                "",
                f"- 作用：{step.get('why', '')}",
                f"- 原视频位置：{timestamp_label(step.get('evidence_timestamps') or [])}",
                "",
            ]
        )

    lines.extend(["## 可执行清单", ""])
    lines.extend(f"- [ ] {item}" for item in analysis.get("checklist") or [])
    if not analysis.get("checklist"):
        lines.append("- [ ] 待人工补充")

    lines.extend(["", "## 适用边界", ""])
    lines.extend(f"- {item}" for item in analysis.get("caveats") or [])
    if not analysis.get("caveats"):
        lines.append("- 待人工确认。")

    lines.extend(["", "## 已核对的转写修正", ""])
    corrections = analysis.get("transcript_corrections") or []
    if corrections:
        lines.extend(
            [
                "| 原始转写 | 建议修正 | 置信度 | 位置 |",
                "|---|---|---|---|",
            ]
        )
        for item in corrections:
            lines.append(
                "| "
                + " | ".join(
                    [
                        str(item.get("raw") or "").replace("|", "\\|"),
                        str(item.get("corrected") or "").replace("|", "\\|"),
                        str(item.get("confidence") or ""),
                        str(item.get("evidence_timestamp") or ""),
                    ]
                )
                + " |"
            )
    else:
        lines.append("- 暂无可自动核对的修正。")

    lines.extend(["", "## 听写存疑", ""])
    uncertain_terms = analysis.get("uncertain_terms") or []
    if uncertain_terms:
        for item in uncertain_terms:
            location = item.get("evidence_timestamp") or "未定位"
            lines.append(
                f"- `{item.get('text', '')}`（{location}）：{item.get('reason', '')}"
            )
    else:
        lines.append("- 暂无额外标记；仍需通读全文。")

    transcript_artifacts = (record.get("artifacts") or {}).get("transcript") or {}
    lines.extend(
        [
            "",
            "## 来源与处理记录",
            "",
            f"- 原视频：{source_url}",
            f"- 视频标题：{video.get('title') or ''}",
            f"- 视频时长：{video.get('duration_seconds') or 0} 秒",
            f"- 转写覆盖率：{quality.get('coverage_ratio', 0):.2%}",
            f"- 原始转写：{transcript_artifacts.get('txt', '')}",
            f"- 任务记录：runtime/items/{video.get('id')}/source.json",
            "",
        ]
    )
    return "\n".join(lines)


def update_record_analysis(
    record_path: Path,
    record: dict[str, Any],
    *,
    status: str,
    analysis_json_path: Path | None = None,
    note_path: Path | None = None,
    source_transcript_sha256: str | None = None,
    input_sha256: str | None = None,
    error: str | None = None,
) -> None:
    entry: dict[str, Any] = {
        "status": status,
        "generator": "codex-cli",
        "updated_at": utc_now(),
        "human_review_required": True,
    }
    if analysis_json_path:
        entry["structured_output"] = str(
            analysis_json_path.resolve().relative_to(PROJECT_ROOT)
        )
    if note_path:
        entry["note_draft"] = str(note_path.resolve().relative_to(PROJECT_ROOT))
    if source_transcript_sha256:
        entry["source_transcript_sha256"] = source_transcript_sha256
    if input_sha256:
        entry["input_sha256"] = input_sha256
    if error:
        entry["error"] = error
    record["analysis"] = entry
    atomic_write_json(record_path, record)


def analyze_record(
    record_path: Path,
    prompt_path: Path,
    schema_path: Path,
    *,
    force: bool = False,
) -> tuple[Path, Path]:
    record = json.loads(record_path.read_text(encoding="utf-8"))
    transcript_artifacts = (record.get("artifacts") or {}).get("transcript") or {}
    transcript_json_value = transcript_artifacts.get("json")
    if not transcript_json_value:
        raise PipelineError("analysis_input", "任务记录没有转写 JSON")

    transcript_json_path = artifact_path(record_path, transcript_json_value)
    timed_transcript, raw_transcript, transcript_duration = load_timed_transcript(
        transcript_json_path
    )
    duration = float(
        ((record.get("quality") or {}).get("media") or {}).get("duration_seconds")
        or transcript_duration
    )
    prompt = build_prompt(prompt_path, record, timed_transcript)
    source_transcript_sha256 = hashlib.sha256(
        transcript_json_path.read_bytes()
    ).hexdigest()
    input_sha256 = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    item_dir = record_path.parent
    analysis_dir = item_dir / "analysis"
    analysis_dir.mkdir(parents=True, exist_ok=True)
    analysis_json_path = analysis_dir / "analysis.json"
    note_path = analysis_dir / "note-draft.md"
    existing_analysis = record.get("analysis") or {}
    if (
        not force
        and existing_analysis.get("status") in {"draft", "approved", "published"}
        and existing_analysis.get("input_sha256") == input_sha256
        and analysis_json_path.is_file()
        and note_path.is_file()
    ):
        return analysis_json_path, note_path

    try:
        payload = run_codex_analysis(
            prompt,
            schema_path,
            item_dir / "logs" / "analysis.log",
        )
        normalized = normalize_analysis(payload, raw_transcript, duration)
        atomic_write_json(analysis_json_path, normalized)
        note_path.write_text(
            render_note(record, normalized),
            encoding="utf-8",
        )
        update_record_analysis(
            record_path,
            record,
            status="draft",
            analysis_json_path=analysis_json_path,
            note_path=note_path,
            source_transcript_sha256=source_transcript_sha256,
            input_sha256=input_sha256,
        )
        return analysis_json_path, note_path
    except PipelineError as error:
        update_record_analysis(
            record_path,
            record,
            status="failed",
            error=str(error),
        )
        raise


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="把已完成的抖音转写整理为待人工审核的 Markdown 草稿。",
    )
    parser.add_argument("record", help="source.json 路径或包含它的任务目录")
    parser.add_argument(
        "--prompt",
        default=str(DEFAULT_PROMPT_PATH),
        help=f"分析模板（默认：{DEFAULT_PROMPT_PATH}）",
    )
    parser.add_argument(
        "--schema",
        default=str(DEFAULT_SCHEMA_PATH),
        help=f"结构化输出定义（默认：{DEFAULT_SCHEMA_PATH}）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略已有同版本草稿，强制重新分析",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        record_path = resolve_record_path(args.record)
        analysis_path, note_path = analyze_record(
            record_path,
            Path(args.prompt).expanduser().resolve(),
            Path(args.schema).expanduser().resolve(),
            force=args.force,
        )
    except (PipelineError, OSError, json.JSONDecodeError) as error:
        print(f"分析失败：{error}", file=sys.stderr)
        return 2

    current_record = json.loads(record_path.read_text(encoding="utf-8"))
    current_status = (current_record.get("analysis") or {}).get("status") or "draft"
    print(f"状态：{current_status}")
    print(f"结构化分析：{analysis_path}")
    print(f"笔记草稿：{note_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
