from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping
from zoneinfo import ZoneInfo


LOCAL_TIMEZONE = ZoneInfo("Asia/Shanghai")
MAX_NOTIFICATION_TEXT = 2_000
_ABSOLUTE_PATH = re.compile(
    r"(?:(?:/Users|/private|/var/folders|/Volumes)/[^\s\"']+)"
)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(context_token|authorization|cookie|access_token|refresh_token)"
    r"\s*[:=]\s*[^\s,;]+"
)


class NotificationPayloadError(ValueError):
    """A notification contains data that is unsafe to persist or send."""


@dataclass(frozen=True)
class NotificationPayload:
    text: str

    def to_json(self) -> str:
        return json.dumps(
            {"text": self.text},
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )


def sanitize_notification_text(value: str, *, maximum: int = 500) -> str:
    normalized = " ".join(str(value).replace("\x00", "").split())
    normalized = _SECRET_ASSIGNMENT.sub(r"\1=[已隐藏]", normalized)
    normalized = _ABSOLUTE_PATH.sub("[本地路径已隐藏]", normalized)
    if len(normalized) > maximum:
        normalized = normalized[: maximum - 1].rstrip() + "…"
    return normalized


def error_fingerprint(*, stage: str, error_kind: str, message: str) -> str:
    normalized = json.dumps(
        [
            sanitize_notification_text(stage, maximum=120).lower(),
            sanitize_notification_text(error_kind, maximum=120).lower(),
            sanitize_notification_text(message, maximum=500).lower(),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _local_date_label(created_at: str) -> str:
    parsed = datetime.fromisoformat(created_at)
    if parsed.tzinfo is None:
        raise NotificationPayloadError("任务时间必须包含时区")
    local = parsed.astimezone(LOCAL_TIMEZONE)
    return f"{local.month}月{local.day}日"


def job_human_label(
    job: Mapping[str, Any],
    sequence: Mapping[str, Any] | None,
) -> str:
    job_id = sanitize_notification_text(str(job["job_id"]), maximum=32)
    if sequence is None:
        return f"任务 {job_id}"
    local_date = str(sequence["local_date"])
    try:
        date_label = _local_date_label(
            f"{local_date}T00:00:00+08:00"
        )
    except (ValueError, NotificationPayloadError):
        date_label = local_date
    daily_sequence = int(sequence["daily_sequence"])
    today = datetime.now(LOCAL_TIMEZONE).date().isoformat()
    if local_date == today:
        return f"{date_label}，今天第{daily_sequence}个视频（{job_id}）"
    return f"{date_label}第{daily_sequence}个视频（{job_id}）"


def first_failure_payload(
    *,
    job: Mapping[str, Any],
    sequence: Mapping[str, Any] | None,
    stage: str,
    retry_delay_seconds: int | None,
) -> NotificationPayload:
    label = job_human_label(job, sequence)
    safe_stage = sanitize_notification_text(stage, maximum=80) or "未知阶段"
    if retry_delay_seconds is None:
        retry_line = "系统正在保留现场并判断是否可以安全重试。"
    elif retry_delay_seconds <= 0:
        retry_line = "系统将立即自动重试。"
    elif retry_delay_seconds < 60:
        retry_line = f"系统将于{retry_delay_seconds}秒后自动重试。"
    else:
        minutes = max(1, round(retry_delay_seconds / 60))
        retry_line = f"系统将于{minutes}分钟后自动重试。"
    text = (
        f"{label}处理遇到问题。\n\n"
        f"当前阶段：{safe_stage}\n"
        f"{retry_line}"
    )
    return NotificationPayload(text=text[:MAX_NOTIFICATION_TEXT])


def final_failure_payload(
    *,
    job: Mapping[str, Any],
    sequence: Mapping[str, Any] | None,
    stage: str,
) -> NotificationPayload:
    label = job_human_label(job, sequence)
    safe_stage = sanitize_notification_text(stage, maximum=80) or "未知阶段"
    sequence_number = (
        int(sequence["daily_sequence"]) if sequence is not None else None
    )
    if sequence_number is None:
        commands = f"重试 {job['job_id']}\n状态 {job['job_id']}"
    else:
        commands = f"重试第{sequence_number}个\n状态第{sequence_number}个"
    text = (
        f"{label}暂时无法完成。\n\n"
        f"失败阶段：{safe_stage}\n"
        "已保留成功完成的下载、转写和证据文件，重试时会优先复用。\n\n"
        "你可以发送：\n"
        f"{commands}"
    )
    return NotificationPayload(text=text[:MAX_NOTIFICATION_TEXT])


def recovery_payload(
    *,
    job: Mapping[str, Any],
    sequence: Mapping[str, Any] | None,
    stage: str,
) -> NotificationPayload:
    label = job_human_label(job, sequence)
    safe_stage = sanitize_notification_text(stage, maximum=80) or "后续阶段"
    text = f"{label}已经恢复，当前进入：{safe_stage}。"
    return NotificationPayload(text=text[:MAX_NOTIFICATION_TEXT])
