from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from app.db import Database
from app.jobs import EnqueueResult, JobInputError, enqueue_message
from app.vaults import VaultConfig


WEIXIN_CHANNEL = "openclaw-weixin"
ALLOWED_CHAT_TYPES = {"direct", "group"}
ALLOWED_IDENTITY_QUALITIES = {"native", "fallback"}
ALLOWED_CONTRACT_FIELDS = {
    "channel",
    "account_id",
    "native_message_id",
    "conversation_id",
    "sender_id",
    "chat_type",
    "identity_quality",
    "links",
}
FORBIDDEN_SECRET_FIELDS = {
    "context_token",
    "token",
    "cookie",
    "authorization",
}
MAX_LINKS_PER_MESSAGE = 20


class InboundContractError(JobInputError):
    """A trusted adapter payload does not satisfy the minimal intake contract."""


@dataclass(frozen=True)
class WeixinInboundContract:
    channel: str
    account_id: str
    native_message_id: str
    conversation_id: str
    sender_id: str
    chat_type: str
    identity_quality: str
    links: tuple[str, ...]


def _required_text(payload: Mapping[str, Any], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        raise InboundContractError(f"微信入站契约缺少有效字段：{field}")
    return value.strip()


def parse_weixin_inbound_contract(
    payload: Mapping[str, Any],
) -> WeixinInboundContract:
    lower_keys = {str(key).lower() for key in payload}
    forbidden = sorted(lower_keys & FORBIDDEN_SECRET_FIELDS)
    if forbidden:
        raise InboundContractError(
            "微信入站契约不得包含秘密字段：" + "、".join(forbidden)
        )
    unknown = sorted(set(payload) - ALLOWED_CONTRACT_FIELDS)
    if unknown:
        raise InboundContractError(
            "微信入站契约包含未授权字段：" + "、".join(map(str, unknown))
        )

    channel = _required_text(payload, "channel")
    if channel != WEIXIN_CHANNEL:
        raise InboundContractError(f"不支持的入站通道：{channel}")

    account_id = _required_text(payload, "account_id")
    native_message_id = _required_text(payload, "native_message_id")
    conversation_id = _required_text(payload, "conversation_id")
    sender_id = _required_text(payload, "sender_id")
    chat_type = _required_text(payload, "chat_type")
    if chat_type not in ALLOWED_CHAT_TYPES:
        raise InboundContractError(
            "chat_type 必须是 direct 或 group；unknown 不允许自动入队"
        )

    identity_quality = str(payload.get("identity_quality") or "native").strip()
    if identity_quality not in ALLOWED_IDENTITY_QUALITIES:
        raise InboundContractError(
            "identity_quality 必须是 native 或 fallback"
        )

    identity_prefix = f"weixin:{account_id}:"
    if not native_message_id.startswith(identity_prefix):
        raise InboundContractError(
            "native_message_id 未包含匹配的微信账号作用域"
        )
    if not conversation_id.startswith(identity_prefix):
        raise InboundContractError(
            "conversation_id 未包含匹配的微信账号作用域"
        )
    expected_scope = ":group:" if chat_type == "group" else ":direct"
    if expected_scope not in conversation_id:
        raise InboundContractError(
            "conversation_id 与 chat_type 的会话作用域不一致"
        )

    raw_links = payload.get("links")
    if (
        not isinstance(raw_links, Sequence)
        or isinstance(raw_links, (str, bytes))
        or not raw_links
    ):
        raise InboundContractError("links 必须是非空字符串数组")
    if len(raw_links) > MAX_LINKS_PER_MESSAGE:
        raise InboundContractError(
            f"单条微信消息最多接受 {MAX_LINKS_PER_MESSAGE} 个链接"
        )
    links: list[str] = []
    for index, value in enumerate(raw_links):
        if not isinstance(value, str) or not value.strip():
            raise InboundContractError(f"links[{index}] 不是有效字符串")
        links.append(value.strip())

    return WeixinInboundContract(
        channel=channel,
        account_id=account_id,
        native_message_id=native_message_id,
        conversation_id=conversation_id,
        sender_id=sender_id,
        chat_type=chat_type,
        identity_quality=identity_quality,
        links=tuple(links),
    )


def enqueue_weixin_contract(
    *,
    database: Database,
    config: VaultConfig,
    payload: Mapping[str, Any],
    profile_id: str | None = None,
    max_attempts: int = 3,
    max_pending_jobs: int | None = None,
    max_pending_reviews: int | None = None,
    capacity_started_at: str | None = None,
) -> tuple[WeixinInboundContract, list[EnqueueResult]]:
    contract = parse_weixin_inbound_contract(payload)
    minimal_share_text = "\n".join(contract.links)
    results = enqueue_message(
        database=database,
        config=config,
        share_text=minimal_share_text,
        channel_id=contract.channel,
        conversation_id=contract.conversation_id,
        message_id=contract.native_message_id,
        account_id=contract.account_id,
        sender_id=contract.sender_id,
        chat_type=contract.chat_type,
        identity_quality=contract.identity_quality,
        profile_id=profile_id,
        max_attempts=max_attempts,
        max_pending_jobs=max_pending_jobs,
        max_pending_reviews=max_pending_reviews,
        capacity_started_at=capacity_started_at,
    )
    return contract, results
