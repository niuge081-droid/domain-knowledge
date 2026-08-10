from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from app.db import Database
from app.vaults import VaultConfig, VaultConfigError


URL_PATTERN = re.compile(r"https?://[^\s<>\"'，。！？；：、]+")
TRAILING_URL_PUNCTUATION = "，。！？；：、,.!?;:)]}）】》"


class JobInputError(ValueError):
    """The inbound message cannot be converted into safe local jobs."""


@dataclass(frozen=True)
class EnqueueResult:
    job_id: str
    canonical_url: str
    created: bool
    local_date: str
    daily_sequence: int


def canonicalize_douyin_url(raw_url: str) -> str:
    candidate = raw_url.rstrip(TRAILING_URL_PUNCTUATION)
    parsed = urlsplit(candidate)
    if parsed.scheme.lower() != "https":
        raise JobInputError("只接受 HTTPS 抖音链接")
    host = (parsed.hostname or "").lower()
    if host != "douyin.com" and not host.endswith(".douyin.com"):
        raise JobInputError(f"不是抖音域名：{host or '(empty)'}")
    if parsed.username or parsed.password:
        raise JobInputError("链接不得包含用户名或密码")
    if not parsed.path:
        raise JobInputError("抖音链接缺少路径")
    port = parsed.port
    if port not in {None, 443}:
        raise JobInputError("抖音链接不得使用非 HTTPS 标准端口")
    normalized_path = re.sub(r"/{2,}", "/", parsed.path)
    if normalized_path != "/" and not normalized_path.endswith("/"):
        normalized_path += "/"
    return urlunsplit(("https", host, normalized_path, "", ""))


def extract_douyin_urls(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in URL_PATTERN.finditer(text):
        try:
            canonical = canonicalize_douyin_url(match.group(0))
        except JobInputError:
            continue
        if canonical not in seen:
            seen.add(canonical)
            found.append(canonical)
    if not found:
        raise JobInputError("消息中没有可入队的 HTTPS 抖音链接")
    return found


def stable_local_message_id(share_text: str) -> str:
    digest = hashlib.sha256(share_text.encode("utf-8")).hexdigest()
    return f"local-{digest[:24]}"


def enqueue_message(
    *,
    database: Database,
    config: VaultConfig,
    share_text: str,
    channel_id: str = "local",
    conversation_id: str = "local",
    message_id: str | None = None,
    account_id: str = "",
    sender_id: str = "",
    chat_type: str = "unknown",
    identity_quality: str = "local",
    profile_id: str | None = None,
    max_attempts: int = 3,
    max_pending_jobs: int | None = None,
    max_pending_reviews: int | None = None,
    capacity_started_at: str | None = None,
) -> list[EnqueueResult]:
    if not share_text.strip():
        raise JobInputError("分享文字不能为空")
    resolved_message_id = message_id or stable_local_message_id(share_text)
    if not channel_id.strip() or not conversation_id.strip():
        raise JobInputError("channel_id 和 conversation_id 不能为空")
    try:
        profile = config.get_profile(profile_id, purpose="normal")
    except VaultConfigError as exc:
        raise JobInputError(str(exc)) from exc

    results: list[EnqueueResult] = []
    for canonical_url in extract_douyin_urls(share_text):
        job_id, created = database.enqueue(
            share_text=share_text,
            source_url=canonical_url,
            canonical_url=canonical_url,
            channel_id=channel_id,
            conversation_id=conversation_id,
            message_id=resolved_message_id,
            account_id=account_id,
            sender_id=sender_id,
            chat_type=chat_type,
            identity_quality=identity_quality,
            profile=profile,
            config_hash=config.config_hash,
            max_attempts=max_attempts,
            max_pending_jobs=max_pending_jobs,
            max_pending_reviews=max_pending_reviews,
            capacity_started_at=capacity_started_at,
        )
        sequence = database.daily_sequence_for_job(job_id)
        if sequence is None:
            raise JobInputError(f"任务缺少当天序号：{job_id}")
        results.append(
            EnqueueResult(
                job_id=job_id,
                canonical_url=canonical_url,
                created=created,
                local_date=str(sequence["local_date"]),
                daily_sequence=int(sequence["daily_sequence"]),
            )
        )
    return results


def database_path(value: str | Path) -> Path:
    return Path(value).expanduser().resolve()
