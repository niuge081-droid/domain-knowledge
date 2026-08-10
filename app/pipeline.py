from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlparse

from app.db import source_id_for
from app.multimodal import (
    MultimodalError,
    classify_record,
    materialize_evidence_manifest,
    process_visual_evidence,
)
from app.ocr import OCRError
from app.frames import FrameExtractionError
from app.quality import evaluate_transcript


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RUNTIME_ROOT = PROJECT_ROOT / "runtime" / "items"
DEFAULT_MODEL = "mlx-community/whisper-small-mlx"
DEFAULT_PROMPT = "这是中文职场知识视频，主题可能涉及求职、面试和职业发展。"
URL_PATTERN = re.compile(r"https?://[^\s<>\"'，。！？；：、]+")
TRAILING_URL_PUNCTUATION = "，。！？；：、,.!?;:)]}）】》"
FINAL_STATUSES = {"full", "partial", "link_only", "failed"}
DOWNLOAD_ERROR_TYPES = {
    "short_link_resolve_failed",
    "page_fetch_failed",
    "media_url_missing",
    "media_download_failed",
    "artifact_invalid",
}
RETRYABLE_DOWNLOAD_ERROR_TYPES = {
    "short_link_resolve_failed",
    "page_fetch_failed",
    "media_download_failed",
}


class PipelineError(RuntimeError):
    """A stage-specific pipeline failure."""

    def __init__(
        self,
        stage: str,
        message: str,
        *,
        download_error_type: str | None = None,
    ):
        if (
            download_error_type is not None
            and download_error_type not in DOWNLOAD_ERROR_TYPES
        ):
            raise ValueError("未知 download_error_type")
        super().__init__(message)
        self.stage = stage
        self.download_error_type = download_error_type


def download_error_type_for(error: PipelineError) -> str | None:
    value = getattr(error, "download_error_type", None)
    return value if value in DOWNLOAD_ERROR_TYPES else None


def record_download_failure(
    record: dict[str, Any],
    error: PipelineError,
) -> None:
    error_type = download_error_type_for(error)
    if error_type is not None:
        record.setdefault("acquisition", {})["download_error_type"] = error_type


@dataclass(frozen=True)
class Tools:
    yt_dlp: Path
    mlx_whisper: Path
    ffmpeg: Path
    ffprobe: Path


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def extract_douyin_url(text: str) -> str:
    """Return the first Douyin URL found in copied share text."""
    for match in URL_PATTERN.finditer(text):
        candidate = match.group(0).rstrip(TRAILING_URL_PUNCTUATION)
        host = (urlparse(candidate).hostname or "").lower()
        if host == "douyin.com" or host.endswith(".douyin.com"):
            return candidate
    raise ValueError("分享文字中没有找到有效的抖音链接")


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp_path.replace(path)


def find_executable(name: str, preferred: Path | None = None) -> Path:
    if preferred and preferred.is_file() and os.access(preferred, os.X_OK):
        return preferred
    discovered = shutil.which(name)
    if not discovered:
        raise PipelineError("preflight", f"缺少必要程序：{name}")
    return Path(discovered)


def discover_tools() -> Tools:
    venv_bin = PROJECT_ROOT / ".venv" / "bin"
    ffmpeg = find_executable("ffmpeg")
    ffprobe_preferred = ffmpeg.with_name("ffprobe")
    return Tools(
        yt_dlp=find_executable("yt-dlp", venv_bin / "yt-dlp"),
        mlx_whisper=find_executable("mlx_whisper", venv_bin / "mlx_whisper"),
        ffmpeg=ffmpeg,
        ffprobe=find_executable("ffprobe", ffprobe_preferred),
    )


def run_command(
    command: Sequence[str | Path],
    log_path: Path,
    *,
    stage: str,
    download_error_type: str | None = None,
) -> subprocess.CompletedProcess[str]:
    rendered = [str(part) for part in command]
    completed = subprocess.run(
        rendered,
        check=False,
        capture_output=True,
        text=True,
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        "COMMAND\n"
        + " ".join(rendered)
        + "\n\nSTDOUT\n"
        + completed.stdout
        + "\nSTDERR\n"
        + completed.stderr,
        encoding="utf-8",
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip().splitlines()
        final_line = detail[-1] if detail else f"退出码 {completed.returncode}"
        raise PipelineError(
            stage,
            final_line,
            download_error_type=download_error_type,
        )
    return completed


def parse_json_output(raw_output: str, *, stage: str) -> dict[str, Any]:
    stripped_output = raw_output.strip()
    if stripped_output:
        try:
            parsed_output = json.loads(stripped_output)
        except json.JSONDecodeError:
            pass
        else:
            if isinstance(parsed_output, dict):
                return parsed_output

    for line in reversed(raw_output.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    raise PipelineError(stage, "工具没有返回可解析的 JSON 元数据")


async def create_anonymous_cookie_file(url: str, cookie_path: Path) -> dict[str, Any]:
    """Create short-lived cookies in an isolated, logged-out browser context."""
    try:
        from playwright.async_api import (
            TimeoutError as PlaywrightTimeoutError,
            async_playwright,
        )
    except ImportError as exc:
        raise PipelineError(
            "cookies",
            "缺少 Playwright，无法建立隔离浏览会话",
            download_error_type="page_fetch_failed",
        ) from exc

    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(headless=True)
        except Exception as exc:
            raise PipelineError(
                "cookies",
                "Playwright 浏览器不可用，请先安装 Chromium 运行组件",
                download_error_type="page_fetch_failed",
            ) from exc

        try:
            context = await browser.new_context(
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/149.0.0.0 Safari/537.36"
                ),
            )
            page = await context.new_page()
            try:
                await page.goto(
                    url, wait_until="domcontentloaded", timeout=45_000
                )
            except Exception as exc:
                host = (urlparse(url).hostname or "").lower()
                raise PipelineError(
                    "cookies",
                    f"隔离浏览会话无法打开抖音页面：{type(exc).__name__}",
                    download_error_type=(
                        "short_link_resolve_failed"
                        if host == "v.douyin.com"
                        else "page_fetch_failed"
                    ),
                ) from exc
            try:
                await page.wait_for_load_state("networkidle", timeout=15_000)
            except PlaywrightTimeoutError:
                pass
            await page.wait_for_timeout(8_000)

            cookies = [
                cookie
                for cookie in await context.cookies()
                if cookie["domain"].lstrip(".").endswith("douyin.com")
            ]
            if not cookies:
                raise PipelineError(
                    "cookies",
                    "隔离浏览会话没有获得抖音站点 Cookie",
                    download_error_type="page_fetch_failed",
                )

            lines = ["# Netscape HTTP Cookie File", ""]
            for cookie in cookies:
                domain = cookie["domain"]
                if cookie.get("httpOnly"):
                    domain = f"#HttpOnly_{domain}"
                lines.append(
                    "\t".join(
                        [
                            domain,
                            "TRUE" if cookie["domain"].startswith(".") else "FALSE",
                            cookie.get("path", "/"),
                            "TRUE" if cookie.get("secure") else "FALSE",
                            str(max(0, int(cookie.get("expires", 0)))),
                            cookie["name"],
                            cookie["value"],
                        ]
                    )
                )
            cookie_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            cookie_path.chmod(0o600)
            return {
                "resolved_url": page.url,
                "cookie_count": len(cookies),
                "authenticated": False,
            }
        except PipelineError:
            raise
        except Exception as exc:
            raise PipelineError(
                "cookies",
                f"隔离浏览会话无法打开抖音页面：{type(exc).__name__}",
                download_error_type="page_fetch_failed",
            ) from exc
        finally:
            await browser.close()


def item_fallback_id(url: str) -> str:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]
    return f"link-{digest}"


def new_record(share_text: str, source_url: str) -> dict[str, Any]:
    now = utc_now()
    return {
        "schema_version": 1,
        "status": "processing",
        "stage": "accepted",
        "created_at": now,
        "updated_at": now,
        "source": {
            "platform": "douyin",
            "share_text": share_text,
            "input_url": source_url,
            "resolved_url": None,
        },
        "video": {
            "id": None,
            "title": None,
            "duration_seconds": None,
            "webpage_url": None,
        },
        "acquisition": {
            "adapter": "yt-dlp",
            "cookie_mode": "isolated_logged_out_session",
            "authenticated": False,
            "cookie_file_retained": False,
        },
        "artifacts": {},
        "quality": {},
        "errors": [],
    }


def preserve_previous_workflow_state(
    record: dict[str, Any],
    previous_record: dict[str, Any],
) -> None:
    """Keep human-review and publication state when a known video is ingested again."""
    for key in ("analysis", "publication"):
        previous_value = previous_record.get(key)
        if isinstance(previous_value, dict):
            record[key] = previous_value.copy()
    if previous_record.get("created_at"):
        record["created_at"] = previous_record["created_at"]


def save_record(record_path: Path, record: dict[str, Any], stage: str) -> None:
    record["stage"] = stage
    record["updated_at"] = utc_now()
    atomic_write_json(record_path, record)


def append_error(record: dict[str, Any], error: PipelineError) -> None:
    record["errors"].append(
        {
            "stage": error.stage,
            "message": str(error),
            "at": utc_now(),
        }
    )


def resolve_metadata(
    tools: Tools,
    source_url: str,
    cookie_path: Path,
    log_path: Path,
) -> dict[str, Any]:
    completed = run_command(
        [
            tools.yt_dlp,
            "--cookies",
            cookie_path,
            "--no-playlist",
            "--skip-download",
            "--no-warnings",
            "--print-json",
            source_url,
        ],
        log_path,
        stage="metadata",
        download_error_type=(
            "short_link_resolve_failed"
            if (urlparse(source_url).hostname or "").lower() == "v.douyin.com"
            else "page_fetch_failed"
        ),
    )
    try:
        return parse_json_output(completed.stdout, stage="metadata")
    except PipelineError as exc:
        raise PipelineError(
            "metadata",
            str(exc),
            download_error_type="page_fetch_failed",
        ) from exc


def locate_media(media_dir: Path, video_id: str) -> Path | None:
    candidates = [
        path
        for path in media_dir.glob(f"{video_id}.*")
        if path.suffix.lower() not in {".json", ".part", ".ytdl"}
        and not path.name.endswith(".info.json")
    ]
    return max(candidates, key=lambda path: path.stat().st_size) if candidates else None


def download_media(
    tools: Tools,
    source_url: str,
    cookie_path: Path,
    media_dir: Path,
    video_id: str,
    log_path: Path,
) -> Path:
    media_dir.mkdir(parents=True, exist_ok=True)
    existing = locate_media(media_dir, video_id)
    if existing:
        return existing

    run_command(
        [
            tools.yt_dlp,
            "--cookies",
            cookie_path,
            "--no-playlist",
            "--no-warnings",
            "--write-info-json",
            "--merge-output-format",
            "mp4",
            "--output",
            media_dir / "%(id)s.%(ext)s",
            source_url,
        ],
        log_path,
        stage="download",
        download_error_type="media_download_failed",
    )
    media_path = locate_media(media_dir, video_id)
    if not media_path:
        raise PipelineError(
            "download",
            "下载命令完成，但没有找到媒体文件",
            download_error_type="artifact_invalid",
        )
    return media_path


def probe_media(tools: Tools, media_path: Path, log_path: Path) -> dict[str, Any]:
    completed = run_command(
        [
            tools.ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration,size:stream=index,codec_type,codec_name,width,height,sample_rate,channels",
            "-of",
            "json",
            media_path,
        ],
        log_path,
        stage="media_probe",
    )
    return parse_json_output(completed.stdout, stage="media_probe")


def extract_audio(
    tools: Tools,
    media_path: Path,
    audio_path: Path,
    log_path: Path,
) -> None:
    audio_path.parent.mkdir(parents=True, exist_ok=True)
    if audio_path.is_file() and audio_path.stat().st_size > 0:
        return
    run_command(
        [
            tools.ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            media_path,
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            audio_path,
        ],
        log_path,
        stage="audio",
    )
    if not audio_path.is_file() or audio_path.stat().st_size == 0:
        raise PipelineError("audio", "FFmpeg 没有生成有效音频文件")


def transcribe_audio(
    tools: Tools,
    audio_path: Path,
    transcript_dir: Path,
    model: str,
    initial_prompt: str,
    log_path: Path,
) -> None:
    transcript_dir.mkdir(parents=True, exist_ok=True)
    run_command(
        [
            tools.mlx_whisper,
            audio_path,
            "--model",
            model,
            "--output-name",
            "transcript",
            "--output-dir",
            transcript_dir,
            "--output-format",
            "all",
            "--language",
            "zh",
            "--condition-on-previous-text",
            "False",
            "--initial-prompt",
            initial_prompt,
            "--verbose",
            "False",
        ],
        log_path,
        stage="transcription",
    )


def validate_transcript(
    transcript_json_path: Path,
    transcript_txt_path: Path,
    media_duration: float | None,
    *,
    title: str | None = None,
    alternate_text: str | None = None,
    ocr_text: str | None = None,
    ocr_expected_alignment: bool = False,
) -> dict[str, Any]:
    if not transcript_json_path.is_file() or not transcript_txt_path.is_file():
        raise PipelineError("transcript_validation", "缺少转写 JSON 或 TXT 文件")

    try:
        payload = json.loads(transcript_json_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PipelineError(
            "transcript_validation",
            "转写 JSON 文件损坏或格式无效",
        ) from exc
    text = transcript_txt_path.read_text(encoding="utf-8").strip()
    nonempty_lines = [
        line.strip() for line in text.splitlines() if line.strip()
    ]
    raw_segments = payload.get("segments")
    if (
        isinstance(raw_segments, list)
        and raw_segments
        and nonempty_lines
        and not any(
            str(segment.get("text") or "").strip()
            for segment in raw_segments
            if isinstance(segment, dict)
        )
    ):
        payload = dict(payload)
        payload["segments"] = [
            {
                **segment,
                "text": nonempty_lines[
                    min(index, len(nonempty_lines) - 1)
                ],
            }
            if isinstance(segment, dict)
            else segment
            for index, segment in enumerate(raw_segments)
        ]
    result = evaluate_transcript(
        payload,
        text,
        media_duration,
        title=title,
        alternate_text=alternate_text,
        ocr_text=ocr_text,
        ocr_expected_alignment=ocr_expected_alignment,
    )
    if result["status"] == "failed":
        raise PipelineError(
            "transcript_validation",
            "；".join(result["reasons"]),
        )
    return result


def relative_to_project(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(PROJECT_ROOT))
    except ValueError:
        return str(path.resolve())


async def run_pipeline(args: argparse.Namespace) -> tuple[int, Path]:
    runtime_root = Path(args.runtime_root).expanduser().resolve()
    try:
        source_url = extract_douyin_url(args.share_text)
    except ValueError as error:
        digest = hashlib.sha256(args.share_text.encode("utf-8")).hexdigest()[:12]
        invalid_dir = runtime_root / f"invalid-{digest}"
        invalid_dir.mkdir(parents=True, exist_ok=True)
        invalid_record_path = invalid_dir / "source.json"
        invalid_record = new_record(args.share_text, "")
        invalid_record["source"]["input_url"] = None
        append_error(invalid_record, PipelineError("input", str(error)))
        invalid_record["status"] = "failed"
        save_record(invalid_record_path, invalid_record, "complete")
        return 4, invalid_record_path

    fallback_dir = runtime_root / item_fallback_id(source_url)
    fallback_dir.mkdir(parents=True, exist_ok=True)
    record_path = fallback_dir / "source.json"
    record = new_record(args.share_text, source_url)
    save_record(record_path, record, "preflight")

    cookie_fd, cookie_name = tempfile.mkstemp(
        prefix="douyin-anonymous-",
        suffix=".txt",
        dir=fallback_dir,
    )
    os.close(cookie_fd)
    cookie_path = Path(cookie_name)
    cookie_path.unlink(missing_ok=True)

    try:
        tools = discover_tools()
        record["tools"] = {
            "yt_dlp": str(tools.yt_dlp),
            "mlx_whisper": str(tools.mlx_whisper),
            "ffmpeg": str(tools.ffmpeg),
            "ffprobe": str(tools.ffprobe),
        }
        save_record(record_path, record, "cookies")
        cookie_result = await create_anonymous_cookie_file(source_url, cookie_path)
        record["source"]["resolved_url"] = cookie_result["resolved_url"]
        record["acquisition"]["authenticated"] = cookie_result["authenticated"]
        record["acquisition"]["anonymous_cookie_count"] = cookie_result["cookie_count"]

        save_record(record_path, record, "metadata")
        metadata_log_path = fallback_dir / "logs" / "metadata.log"
        metadata = resolve_metadata(
            tools,
            source_url,
            cookie_path,
            metadata_log_path,
        )
        video_id = str(metadata.get("id") or "").strip()
        if not video_id:
            raise PipelineError(
                "metadata",
                "抖音元数据缺少视频 ID",
                download_error_type="media_url_missing",
            )
        safe_video_id = re.sub(r"[^A-Za-z0-9._-]", "_", video_id)
        if not safe_video_id:
            raise PipelineError(
                "metadata",
                "抖音视频 ID 不能用于本地目录",
                download_error_type="media_url_missing",
            )

        item_dir = runtime_root / safe_video_id
        item_dir.mkdir(parents=True, exist_ok=True)
        item_log_dir = item_dir / "logs"
        item_log_dir.mkdir(parents=True, exist_ok=True)
        if metadata_log_path.exists():
            metadata_log_path.replace(item_log_dir / "metadata.log")
        item_record_path = item_dir / "source.json"
        if item_record_path.is_file():
            try:
                previous_record = json.loads(
                    item_record_path.read_text(encoding="utf-8")
                )
            except (OSError, json.JSONDecodeError):
                previous_record = {}
            preserve_previous_workflow_state(record, previous_record)
        if record_path != item_record_path:
            record_path.unlink(missing_ok=True)
            record_path = item_record_path

        record["video"] = {
            "id": video_id,
            "title": metadata.get("title"),
            "duration_seconds": metadata.get("duration"),
            "webpage_url": metadata.get("webpage_url"),
        }
        if args.duration_signal:
            signal_path = Path(args.duration_signal).expanduser().resolve()
            allowed_signal_root = runtime_root.parent.resolve()
            try:
                signal_path.relative_to(allowed_signal_root)
            except ValueError as exc:
                raise PipelineError(
                    "metadata",
                    "视频时长信号路径必须位于 runtime 内",
                ) from exc
            duration_value = metadata.get("duration")
            if isinstance(duration_value, (int, float)) and duration_value >= 0:
                signal_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_json(
                    signal_path,
                    {
                        "video_id": video_id,
                        "duration_seconds": float(duration_value),
                    },
                )
        save_record(record_path, record, "download")

        media_path = download_media(
            tools,
            source_url,
            cookie_path,
            item_dir / "media",
            video_id,
            item_log_dir / "download.log",
        )
        record["artifacts"]["media"] = relative_to_project(media_path)

        probe = probe_media(
            tools,
            media_path,
            item_log_dir / "media-probe.log",
        )
        format_data = probe.get("format") or {}
        duration = float(format_data.get("duration") or metadata.get("duration") or 0)
        record["quality"]["media"] = {
            "duration_seconds": duration,
            "size_bytes": int(format_data.get("size") or media_path.stat().st_size),
            "streams": probe.get("streams") or [],
        }

        save_record(record_path, record, "audio")
        audio_path = item_dir / "audio" / f"{video_id}.wav"
        extract_audio(
            tools,
            media_path,
            audio_path,
            item_log_dir / "audio.log",
        )
        record["artifacts"]["audio"] = relative_to_project(audio_path)

        save_record(record_path, record, "transcription")
        transcript_dir = item_dir / "transcript"
        transcript_paths = {
            suffix: transcript_dir / f"transcript.{suffix}"
            for suffix in ("txt", "json", "srt", "vtt", "tsv")
        }
        existing_quality: dict[str, Any] | None = None
        if transcript_paths["json"].is_file() and transcript_paths["txt"].is_file():
            try:
                candidate_quality = validate_transcript(
                    transcript_paths["json"],
                    transcript_paths["txt"],
                    duration,
                    title=str(metadata.get("title") or ""),
                )
            except PipelineError:
                candidate_quality = None
            if candidate_quality and candidate_quality["passed"]:
                existing_quality = candidate_quality

        if existing_quality is None:
            transcribe_audio(
                tools,
                audio_path,
                transcript_dir,
                args.model,
                args.initial_prompt,
                item_log_dir / "transcription.log",
            )

        record["artifacts"]["transcript"] = {
            suffix: relative_to_project(path)
            for suffix, path in transcript_paths.items()
            if path.is_file()
        }
        quality = existing_quality or validate_transcript(
            transcript_paths["json"],
            transcript_paths["txt"],
            duration,
            title=str(metadata.get("title") or ""),
        )
        quality["cache_reused"] = existing_quality is not None
        record["quality"]["transcript"] = quality
        transcript_sha256 = hashlib.sha256(
            transcript_paths["json"].read_bytes()
        ).hexdigest()
        if record.get("analysis"):
            recorded_sha256 = record["analysis"].get("source_transcript_sha256")
            if recorded_sha256 != transcript_sha256:
                record["analysis"]["status"] = "stale"
                record["analysis"]["stale_reason"] = (
                    "转写内容或分析版本发生变化，需要重新生成草稿"
                )

        transcript_text = transcript_paths["txt"].read_text(
            encoding="utf-8"
        ).strip()
        save_record(record_path, record, "visual")
        ocr_payload: dict[str, Any] | None = None
        try:
            visual_quality, visual_artifacts, _ = process_visual_evidence(
                project_root=PROJECT_ROOT,
                runtime_root=runtime_root,
                item_dir=item_dir,
                media_path=media_path,
                duration_seconds=duration,
                ffmpeg=tools.ffmpeg,
            )
            record["quality"]["visual"] = visual_quality
            record["artifacts"]["visual"] = visual_artifacts
            ocr_path = PROJECT_ROOT / visual_artifacts["ocr_json"]
            ocr_payload = json.loads(ocr_path.read_text(encoding="utf-8"))
        except (FrameExtractionError, OCRError, MultimodalError, OSError) as error:
            record["quality"]["visual"] = {
                "status": "failed",
                "reasons": [str(error)],
            }
            append_error(record, PipelineError("visual", str(error)))

        record["classification"] = classify_record(
            record,
            transcript_text=transcript_text,
            ocr_payload=ocr_payload,
        )
        save_record(record_path, record, "evidence")
        evidence_path, evidence_manifest = materialize_evidence_manifest(
            record=record,
            project_root=PROJECT_ROOT,
            runtime_root=runtime_root,
            item_dir=item_dir,
            source_id=source_id_for(
                str(
                    record["video"].get("webpage_url")
                    or record["source"].get("input_url")
                    or source_url
                ),
                platform_video_id=video_id,
            ),
        )
        record["artifacts"]["evidence_manifest"] = relative_to_project(
            evidence_path
        )
        record["evidence_manifest_hash"] = evidence_manifest["manifest_hash"]
        visual_usable = (
            (record.get("quality") or {})
            .get("visual", {})
            .get("status")
            == "usable"
        )
        record["status"] = (
            "full" if quality["passed"] or visual_usable else "partial"
        )
        save_record(record_path, record, "complete")
        return (0 if record["status"] == "full" else 2), record_path

    except PipelineError as error:
        append_error(record, error)
        record_download_failure(record, error)
        has_media = bool(record["artifacts"].get("media"))
        if error.stage in {"cookies", "metadata", "download"}:
            record["status"] = "link_only"
        elif has_media:
            record["status"] = "partial"
        else:
            record["status"] = "failed"
        save_record(record_path, record, "complete")
        return {
            "partial": 2,
            "link_only": 3,
            "failed": 4,
        }[record["status"]], record_path
    except Exception as error:
        wrapped = PipelineError("unexpected", f"{type(error).__name__}: {error}")
        append_error(record, wrapped)
        record["status"] = "partial" if record["artifacts"].get("media") else "failed"
        save_record(record_path, record, "complete")
        return (2 if record["status"] == "partial" else 4), record_path
    finally:
        cookie_path.unlink(missing_ok=True)
        record["acquisition"]["cookie_file_retained"] = False
        if record_path.exists():
            atomic_write_json(record_path, record)
        try:
            (fallback_dir / "logs").rmdir()
        except OSError:
            pass
        try:
            fallback_dir.rmdir()
        except OSError:
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="把抖音分享文字处理为本地视频、音频和转写稿。",
    )
    parser.add_argument("share_text", help="抖音分享文字或单独的抖音链接")
    parser.add_argument(
        "--runtime-root",
        default=str(DEFAULT_RUNTIME_ROOT),
        help=f"任务输出根目录（默认：{DEFAULT_RUNTIME_ROOT}）",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"MLX Whisper 模型（默认：{DEFAULT_MODEL}）",
    )
    parser.add_argument(
        "--initial-prompt",
        default=DEFAULT_PROMPT,
        help="中文转写的初始提示",
    )
    parser.add_argument(
        "--duration-signal",
        type=Path,
        help="在元数据解析后写入 runtime 内的时长信号文件",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        exit_code, record_path = asyncio.run(run_pipeline(args))
    except ValueError as error:
        print(f"输入错误：{error}", file=sys.stderr)
        return 4

    record = json.loads(record_path.read_text(encoding="utf-8"))
    print(f"状态：{record['status']}")
    print(f"阶段：{record['stage']}")
    print(f"记录：{record_path}")
    if record["errors"]:
        print(f"原因：{record['errors'][-1]['message']}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
