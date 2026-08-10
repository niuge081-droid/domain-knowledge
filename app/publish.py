from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from app.analyze import resolve_record_path, yaml_string
from app.pipeline import PROJECT_ROOT, PipelineError, atomic_write_json, utc_now
INBOX_RELATIVE = Path("90-素材收件箱")
SOURCE_LIST_RELATIVE = INBOX_RELATIVE / "来源清单.md"
INBOX_INDEX_RELATIVE = INBOX_RELATIVE / "90-素材收件箱.md"
SOURCE_TEMPLATE_RELATIVE = Path("00-系统与首页/模板/素材模板.md")


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(content, encoding="utf-8")
    temp_path.replace(path)


def project_artifact_path(value: str | Path) -> Path:
    candidate = Path(value)
    if candidate.is_absolute():
        return candidate
    return PROJECT_ROOT / candidate


def strip_frontmatter(note: str) -> str:
    if not note.startswith("---\n"):
        raise PipelineError("publish_input", "笔记草稿缺少 YAML 头部")
    boundary = note.find("\n---\n", 4)
    if boundary < 0:
        raise PipelineError("publish_input", "笔记草稿的 YAML 头部未闭合")
    return note[boundary + 5 :].lstrip()


def remove_review_warning(body: str) -> str:
    lines = body.splitlines()
    try:
        start = next(
            index
            for index, line in enumerate(lines)
            if line.startswith("> [!warning] 待人工审核")
        )
    except StopIteration:
        return body

    end = start
    while end < len(lines) and lines[end].startswith(">"):
        end += 1
    if end < len(lines) and not lines[end].strip():
        end += 1
    del lines[start:end]
    return "\n".join(lines).lstrip()


def filename_slug(title: str) -> str:
    slug = title.replace("“", "").replace("”", "")
    slug = re.sub(r'[<>:"/\\|?*：。！？；，、]+', "-", slug)
    slug = re.sub(r"\s+", "-", slug)
    slug = re.sub(r"-+", "-", slug).strip("-. ")
    if not slug:
        slug = "抖音知识笔记"
    return slug[:90].rstrip("-")


def local_date() -> str:
    return datetime.now().astimezone().date().isoformat()


def validate_vault(vault: Path) -> Path:
    resolved = vault.expanduser().resolve()
    required = [
        resolved / SOURCE_TEMPLATE_RELATIVE,
        resolved / SOURCE_LIST_RELATIVE,
        resolved / INBOX_INDEX_RELATIVE,
    ]
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise PipelineError(
            "publish_target",
            "目标不是当前规则完整的知识库，缺少：" + "、".join(missing),
        )
    return resolved


def render_published_note(
    record_path: Path,
    record: dict[str, Any],
    analysis: dict[str, Any],
    draft: str,
    *,
    approved_date: str,
) -> tuple[str, str]:
    video = record.get("video") or {}
    source = record.get("source") or {}
    title = str(
        analysis.get("corrected_title")
        or video.get("title")
        or "抖音知识笔记"
    ).strip()
    source_url = str(
        video.get("webpage_url") or source.get("input_url") or ""
    ).strip()
    topics = [
        str(value).strip().lstrip("#")
        for value in analysis.get("tags") or []
        if str(value).strip()
    ]

    frontmatter = [
        "---",
        "type: source",
        "domain: inbox",
        f"created: {yaml_string(approved_date)}",
        'source_kind: "抖音视频"',
        f"source_location: {yaml_string(source_url)}",
        "topics:",
    ]
    frontmatter.extend(f"  - {yaml_string(topic)}" for topic in topics)
    if not topics:
        frontmatter.append('  - "抖音知识视频"')
    frontmatter.extend(["---", ""])

    body = remove_review_warning(strip_frontmatter(draft))
    approved_callout = (
        "> [!note] 第一版已确认\n"
        f"> 用户于 {approved_date} 确认此版可作为第一版知识笔记。"
        "正文是对来源视频的结构化整理，不等同于逐字稿；"
        "保留的听写存疑可在正式拆分为个人观点或方法笔记前继续核对。\n\n"
    )
    heading_end = body.find("\n")
    if heading_end < 0:
        raise PipelineError("publish_input", "笔记草稿缺少标题正文")
    body = body[: heading_end + 1] + "\n" + approved_callout + body[
        heading_end + 1 :
    ].lstrip()

    transcript_value = (
        ((record.get("artifacts") or {}).get("transcript") or {}).get("txt")
    )
    if transcript_value:
        transcript_path = project_artifact_path(str(transcript_value))
        body = body.replace(
            f"- 原始转写：{transcript_value}",
            f"- 原始转写：`{transcript_path}`",
        )
    video_id = str(video.get("id") or record_path.parent.name)
    body = body.replace(
        f"- 任务记录：runtime/items/{video_id}/source.json",
        f"- 任务记录：`{record_path}`",
    )
    body = body.rstrip() + (
        "\n\n## 知识库处理状态\n\n"
        "- 当前阶段：第一版素材知识笔记已确认，暂存素材收件箱。\n"
        "- 后续去向：需要时再拆分或合并为正式的观点、能力或方法笔记。\n"
        "- 导航：[[90-素材收件箱/90-素材收件箱|返回素材收件箱]]\n"
    )
    return title, "\n".join(frontmatter) + "\n" + body


def insert_before(text: str, marker: str, addition: str) -> str:
    if addition.strip() in text:
        return text
    position = text.find(marker)
    if position < 0:
        raise PipelineError("publish_target", f"索引缺少插入位置：{marker}")
    return text[:position] + addition.rstrip() + "\n\n" + text[position:]


def source_list_row(
    note_relative: Path,
    title: str,
    record_path: Path,
    duration_seconds: int,
) -> str:
    link_target = note_relative.with_suffix("").as_posix()
    duration = f"{duration_seconds // 60:02d}:{duration_seconds % 60:02d}"
    return (
        f"| [[{link_target}|抖音视频：{title}]] | "
        f"`{record_path.parent}` | MP4、音频、转写与 Markdown | "
        f"视频时长 {duration} | 整理中 | "
        "知识笔记第一版已确认；原始文件保存在主知识库外 |"
    )


def inbox_entry(note_relative: Path, title: str) -> str:
    link_target = note_relative.with_suffix("").as_posix()
    return (
        f"- [[{link_target}|{title}]]：第一版已确认；"
        "等待按需拆分为正式观点、能力或方法笔记。"
    )


def update_indexes(
    vault: Path,
    note_relative: Path,
    title: str,
    record_path: Path,
    duration_seconds: int,
) -> None:
    source_list_path = vault / SOURCE_LIST_RELATIVE
    source_list = source_list_path.read_text(encoding="utf-8")
    row = source_list_row(
        note_relative,
        title,
        record_path,
        duration_seconds,
    )
    source_list = insert_before(
        source_list,
        "处理阶段建议使用：",
        row,
    )
    atomic_write_text(source_list_path, source_list)

    inbox_index_path = vault / INBOX_INDEX_RELATIVE
    inbox_index = inbox_index_path.read_text(encoding="utf-8")
    entry = inbox_entry(note_relative, title)
    if entry not in inbox_index:
        section = "## 抖音知识视频\n\n" + entry
        inbox_index = insert_before(
            inbox_index,
            "[[00-首页|返回首页]]",
            section,
        )
        atomic_write_text(inbox_index_path, inbox_index)


def publish_record(
    record_path: Path,
    vault: Path,
    *,
    overwrite: bool = False,
) -> Path:
    vault = validate_vault(vault)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    analysis_entry = record.get("analysis") or {}
    if analysis_entry.get("status") not in {
        "draft",
        "approved",
        "published",
    }:
        raise PipelineError(
            "publish_input",
            "任务记录没有可发布的分析草稿",
        )

    analysis_value = analysis_entry.get("structured_output")
    draft_value = analysis_entry.get("note_draft")
    if not analysis_value or not draft_value:
        raise PipelineError(
            "publish_input",
            "任务记录缺少结构化分析或笔记草稿路径",
        )
    analysis_path = project_artifact_path(str(analysis_value))
    draft_path = project_artifact_path(str(draft_value))
    if not analysis_path.is_file() or not draft_path.is_file():
        raise PipelineError("publish_input", "分析结果或笔记草稿不存在")

    analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
    approved_date = local_date()
    title, content = render_published_note(
        record_path,
        record,
        analysis,
        draft_path.read_text(encoding="utf-8"),
        approved_date=approved_date,
    )
    filename = f"{approved_date}-{filename_slug(title)}.md"
    note_relative = INBOX_RELATIVE / filename
    note_path = vault / note_relative
    if note_path.exists():
        existing = note_path.read_text(encoding="utf-8")
        if existing != content and not overwrite:
            raise PipelineError(
                "publish_target",
                f"目标笔记已存在且内容不同：{note_path}",
            )
    atomic_write_text(note_path, content)

    duration_seconds = int((record.get("video") or {}).get("duration_seconds") or 0)
    update_indexes(
        vault,
        note_relative,
        title,
        record_path,
        duration_seconds,
    )

    approved_at = utc_now()
    analysis_entry["status"] = "approved"
    analysis_entry["human_review_required"] = False
    analysis_entry["approved_at"] = approved_at
    analysis_entry["review_basis"] = "user_confirmed_first_version"
    record["analysis"] = analysis_entry
    record["publication"] = {
        "status": "published_to_obsidian_inbox",
        "published_at": approved_at,
        "vault": str(vault),
        "note": str(note_path),
        "source_list": str(vault / SOURCE_LIST_RELATIVE),
        "inbox_index": str(vault / INBOX_INDEX_RELATIVE),
    }
    atomic_write_json(record_path, record)
    return note_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="把已确认的抖音知识笔记写入 Obsidian 素材收件箱。",
    )
    parser.add_argument("record", help="source.json 路径或包含它的任务目录")
    parser.add_argument(
        "--vault",
        required=True,
        help="旧版测试专用 Vault 路径；v0.12 CLI 不开放此发布入口",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="允许覆盖同名但内容不同的现有笔记",
    )
    return parser


def main() -> int:
    build_parser().parse_args()
    print(
        "发布失败：旧版直接发布入口已禁用；"
        "必须使用 v0.12 精确审核与可恢复投影流程",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
