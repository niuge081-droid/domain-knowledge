from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from app.db import Database, DatabaseError
from app.anchor_projection import (
    AnchorProjectionError,
    project_anchored_personal_source_note,
)
from app.knowledge_anchors import (
    AnchorError,
    KnowledgeAnchorRegistry,
    load_reviewed_registry,
)
from app.personal_projection import (
    PersonalProjectionError,
    bind_approved_candidate,
    project_personal_source_note,
)
from app.review_pdf import markdown_title
from app.review_delivery import ReviewDeliveryError, ReviewDeliveryService
from app.settings import AppConfig


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RUNTIME_ROOT = PROJECT_ROOT / "runtime"
_TRAILING_PUNCTUATION = re.compile(r"[。！!？?\s]+$")
_COMMANDS = {
    "通过": "approve",
    "确认": "approve",
    "确定": "approve",
    "不通过": "reject",
    "拒绝": "reject",
    "重发": "resend",
}
_CONTROL_ACTIVATION = {"抖音沉淀", "进入抖音沉淀"}
_CONTROL_COMMANDS = {
    "状态": "status",
    "待审核任务": "reviews",
    "下一个": "next",
    "失败任务": "failures",
    "退出": "exit",
    "帮助": "help",
}
_CONTROL_TTL_MINUTES = 30
_PERSONAL_RETRY = re.compile(
    r"^重试\s*(?:(DY-\d{6})|第([1-9]\d*)个)$",
    re.IGNORECASE,
)
_TARGETED_REVIEW_ACTION = re.compile(
    r"^(通过|确认|确定|不通过|拒绝|重发)\s*(DY-\d{6})$",
    re.IGNORECASE,
)


class ReviewCommandError(RuntimeError):
    """A WeChat review command cannot safely affect the active candidate."""


@dataclass(frozen=True)
class ReviewCommandContract:
    account_id: str
    native_message_id: str
    conversation_id: str
    sender_id: str
    chat_type: str
    text: str


def parse_review_action(text: str) -> str | None:
    normalized = _TRAILING_PUNCTUATION.sub("", text.strip())
    targeted = _targeted_review_action(normalized)
    return targeted[0] if targeted is not None else _COMMANDS.get(normalized)


def _normalized_text(text: str) -> str:
    return _TRAILING_PUNCTUATION.sub("", text.strip())


def _retry_target(text: str) -> tuple[str | None, int | None] | None:
    match = _PERSONAL_RETRY.fullmatch(text)
    if match is None:
        return None
    job_id = match.group(1)
    sequence = match.group(2)
    return (
        job_id.upper() if job_id is not None else None,
        int(sequence) if sequence is not None else None,
    )


def _targeted_review_action(text: str) -> tuple[str, str] | None:
    match = _TARGETED_REVIEW_ACTION.fullmatch(text)
    if match is None:
        return None
    return _COMMANDS[match.group(1)], match.group(2).upper()


def _personal_retry_reply(result: Mapping[str, Any]) -> dict[str, Any]:
    job_id = str(result.get("job_id") or "")
    sequence = result.get("daily_sequence")
    label = (
        f"今天第{sequence}个视频"
        if sequence is not None
        else job_id or "这条视频"
    )
    status = str(result["status"])
    if status == "scheduled":
        return {
            "status": "handled",
            "handled": True,
            "action": "personal_retry_scheduled",
            "job_id": job_id,
            "reply": (
                f"已重新安排{label}的笔记整理。"
                "\n会复用已经完成的下载、转写、证据和 Analyzer 结果，"
                "不会重新处理视频，也不会写入 Obsidian。"
            ),
        }
    if status == "candidate_ready":
        return {
            "status": "handled",
            "handled": True,
            "action": "personal_retry_not_needed",
            "job_id": job_id,
            "reply": f"{label}的审核笔记已经生成，无需重试。",
        }
    if status == "already_pending":
        return {
            "status": "handled",
            "handled": True,
            "action": "personal_retry_already_pending",
            "job_id": job_id,
            "reply": f"{label}已经在重新整理笔记，请勿重复发送。",
        }
    if status == "not_retryable":
        return {
            "status": "handled",
            "handled": True,
            "action": "personal_retry_not_allowed",
            "job_id": job_id,
            "reply": (
                f"{label}当前不能执行“仅重试笔记整理”。"
                "\n发送“状态”查看任务阶段。"
            ),
        }
    return {
        "status": "handled",
        "handled": True,
        "action": "personal_retry_not_found",
        "reply": "没有在当前私聊中找到对应任务，未执行任何重试。",
    }


def _control_help() -> str:
    return (
        "当前处于“抖音沉淀”控制模式。\n\n"
        "可发送：\n"
        "状态：查看任务和笔记数量\n"
        "待审核任务：查看可审核候选和生成失败项\n"
        "通过 / 确认 / 确定：批准当前笔记并写入 Obsidian\n"
        "不通过：拒绝当前笔记\n"
        "下一个：发送下一份待审核 PDF\n"
        "重发：重发当前审核 PDF\n"
        "重试第N个 / 重试 DY-xxxxxx：仅重试失败的笔记整理\n"
        "失败任务：查看失败或待重试任务\n"
        "退出：返回普通 AI 对话"
    )


def _dashboard_reply(
    *,
    database: Database,
    config: AppConfig,
    contract: ReviewCommandContract,
) -> str:
    dashboard = database.douyin_control_dashboard(
        account_id=contract.account_id,
        sender_id=contract.sender_id,
        conversation_id=contract.conversation_id,
    )
    local_date = str(dashboard["local_date"])
    month_day = f"{int(local_date[5:7])}月{int(local_date[8:10])}日"
    delivery = database.active_review_delivery(
        started_at=config.review_delivery.started_at,
        account_id=contract.account_id,
        sender_id=contract.sender_id,
        conversation_id=contract.conversation_id,
    )
    if delivery is None:
        current_review = "当前审核：无"
    else:
        sequence = database.daily_sequence_for_job(str(delivery["job_id"]))
        if sequence is None:
            current_review = "当前审核：有 1 份待确认笔记"
        else:
            current_review = (
                f"当前审核：{sequence['local_date']} "
                f"第{sequence['daily_sequence']}个视频"
            )
    return (
        f"{month_day} · 抖音沉淀状态\n\n"
        f"今天已分享：{dashboard['today_shared']} 条\n"
        f"排队中：{dashboard['queued']} 条\n"
        f"处理中：{dashboard['processing']} 条\n"
        f"待审核：{dashboard['waiting_review']} 条\n"
        f"失败或待重试：{dashboard['failed']} 条\n"
        f"今天已写入 Obsidian：{dashboard['today_notes']} 篇\n\n"
        f"累计样本：{dashboard['total_samples']} 条\n"
        f"累计任务：{dashboard['total_tasks']} 条\n"
        f"累计知识笔记：{dashboard['total_notes']} 篇\n\n"
        f"{current_review}\n\n"
        "发送“帮助”查看可用指令。"
    )


def _failed_jobs_reply(
    *,
    database: Database,
    contract: ReviewCommandContract,
) -> str:
    rows = database.list_route_failed_jobs(
        account_id=contract.account_id,
        sender_id=contract.sender_id,
        conversation_id=contract.conversation_id,
    )
    if not rows:
        return "当前没有失败或等待重试的抖音任务。"
    lines = ["失败或待重试任务："]
    for row in rows:
        sequence = row.get("daily_sequence")
        local_date = row.get("local_date")
        if sequence and local_date:
            label = f"{local_date} 第{sequence}个视频"
        else:
            label = str(row["job_id"])
        stage = str(row.get("last_error_stage") or row["current_stage"])
        status = (
            "等待自动重试"
            if str(row["processing_status"]) == "retry_wait"
            else "处理失败"
        )
        lines.append(f"- {label}：{status}（阶段：{stage}）")
    lines.append("\n发送“状态”返回总览。")
    return "\n".join(lines)


def _pending_reviews_reply(
    *,
    database: Database,
    contract: ReviewCommandContract,
) -> str:
    rows = database.list_route_pending_reviews(
        account_id=contract.account_id,
        sender_id=contract.sender_id,
        conversation_id=contract.conversation_id,
    )
    if not rows:
        return "当前没有待审核任务。"
    lines = ["待审核任务："]
    ready = 0
    failed = 0
    for row in rows:
        sequence = row.get("daily_sequence")
        local_date = row.get("local_date")
        if sequence and local_date:
            label = f"{local_date} 第{sequence}个视频"
        else:
            label = str(row["job_id"])
        if str(row["personal_note_status"]) == "candidate_ready":
            ready += 1
            lines.append(f"- {label}：候选已就绪")
        else:
            failed += 1
            lines.append(f"- {label}：候选生成失败，暂不可审核")
    lines.append(f"\n可审核：{ready} 条；需修复：{failed} 条。")
    if ready:
        lines.append("发送“下一个”获取下一份审核 PDF。")
    return "\n".join(lines)


def parse_review_contract(payload: Mapping[str, Any]) -> ReviewCommandContract:
    required = {
        "account_id",
        "native_message_id",
        "conversation_id",
        "sender_id",
        "chat_type",
        "text",
    }
    if set(payload) != required:
        raise ReviewCommandError("微信审核命令契约字段不匹配")
    normalized = {
        key: str(payload[key]).strip()
        for key in required
    }
    if any(not value for value in normalized.values()):
        raise ReviewCommandError("微信审核命令契约包含空字段")
    if normalized["chat_type"] not in {"direct", "group"}:
        raise ReviewCommandError("微信审核命令 chat_type 无效")
    return ReviewCommandContract(**normalized)


def _candidate_path(
    *,
    runtime_root: Path,
    delivery: Mapping[str, Any],
) -> Path:
    runtime = runtime_root.expanduser().resolve()
    relative = Path(str(delivery["markdown_relative_path"]))
    if relative.is_absolute() or ".." in relative.parts:
        raise ReviewCommandError("审核候选路径无效")
    candidate = (runtime / relative).resolve()
    try:
        candidate.relative_to(runtime)
    except ValueError as exc:
        raise ReviewCommandError("审核候选路径越出 runtime") from exc
    if not candidate.is_file():
        raise ReviewCommandError("审核候选文件不存在")
    actual = hashlib.sha256(candidate.read_bytes()).hexdigest()
    if actual != str(delivery["candidate_sha256"]):
        raise ReviewCommandError("审核候选 SHA-256 已变化")
    return candidate


def _stored_response(command: Mapping[str, Any]) -> dict[str, Any]:
    raw = command.get("response_json")
    if isinstance(raw, str) and raw.strip():
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            return payload
    return {
        "status": "handled",
        "handled": True,
        "reply": "这条确认正在处理，请不要重复发送。",
    }


def handle_review_command(
    *,
    database: Database,
    config: AppConfig,
    payload: Mapping[str, Any],
    runtime_root: Path = DEFAULT_RUNTIME_ROOT,
) -> dict[str, Any]:
    contract = parse_review_contract(payload)
    normalized = _normalized_text(contract.text)
    targeted_action = _targeted_review_action(normalized)
    action = (
        targeted_action[0]
        if targeted_action is not None
        else _COMMANDS.get(normalized)
    )
    target_job_id = targeted_action[1] if targeted_action is not None else None
    if contract.chat_type != "direct":
        return {"status": "ignored", "handled": False}
    if (
        not config.review_delivery.enabled
        or not config.notifications.enabled
        or contract.sender_id
        not in config.notifications.allowed_sender_ids
    ):
        return {"status": "ignored", "handled": False}
    route = {
        "account_id": contract.account_id,
        "sender_id": contract.sender_id,
        "conversation_id": contract.conversation_id,
    }
    retry_target = _retry_target(normalized)
    if retry_target is not None:
        retry_job_id, retry_sequence = retry_target
        result = database.request_personal_candidate_retry(
            **route,
            message_id=contract.native_message_id,
            job_id=retry_job_id,
            daily_sequence=retry_sequence,
        )
        return _personal_retry_reply(result)
    if normalized in _CONTROL_ACTIVATION:
        database.activate_douyin_control_session(
            **route,
            ttl_minutes=_CONTROL_TTL_MINUTES,
        )
        return {
            "status": "handled",
            "handled": True,
            "action": "control_activated",
            "reply": _dashboard_reply(
                database=database,
                config=config,
                contract=contract,
            ),
        }
    control_session = database.active_douyin_control_session(**route)
    if control_session is not None:
        if normalized == "退出":
            database.deactivate_douyin_control_session(**route)
            return {
                "status": "handled",
                "handled": True,
                "action": "control_deactivated",
                "reply": "已退出抖音沉淀控制模式，恢复普通 AI 对话。",
            }
        database.touch_douyin_control_session(
            **route,
            ttl_minutes=_CONTROL_TTL_MINUTES,
        )
        control_action = _CONTROL_COMMANDS.get(normalized)
        if control_action == "status":
            return {
                "status": "handled",
                "handled": True,
                "action": "control_status",
                "reply": _dashboard_reply(
                    database=database,
                    config=config,
                    contract=contract,
                ),
            }
        if control_action == "failures":
            return {
                "status": "handled",
                "handled": True,
                "action": "control_failures",
                "reply": _failed_jobs_reply(
                    database=database,
                    contract=contract,
                ),
            }
        if control_action == "reviews":
            return {
                "status": "handled",
                "handled": True,
                "action": "control_reviews",
                "reply": _pending_reviews_reply(
                    database=database,
                    contract=contract,
                ),
            }
        if control_action == "help":
            return {
                "status": "handled",
                "handled": True,
                "action": "control_help",
                "reply": _control_help(),
            }
        if control_action == "next":
            active = database.active_review_delivery(
                started_at=config.review_delivery.started_at,
                account_id=contract.account_id,
                sender_id=contract.sender_id,
                conversation_id=contract.conversation_id,
            )
            if active is not None:
                sequence = database.daily_sequence_for_job(
                    str(active["job_id"])
                )
                label = (
                    f"第{sequence['daily_sequence']}个视频"
                    if sequence is not None
                    else "当前视频"
                )
                reply = (
                    f"{label}仍在等待确认。"
                    "\n请先发送“通过”或“不通过”。"
                )
            else:
                try:
                    candidate = database.next_route_review_candidate(
                        account_id=contract.account_id,
                        sender_id=contract.sender_id,
                        conversation_id=contract.conversation_id,
                    )
                    if candidate is None:
                        reply = "当前没有可发送的下一份待审核 PDF。"
                    else:
                        result = ReviewDeliveryService(
                            database=database,
                            config=config,
                            runtime_root=runtime_root,
                        ).run_once(job_id=str(candidate["job_id"]))
                        reply = (
                            "已安排发送下一份待审核 PDF。"
                            "\n文件到达后直接回复“通过”或“不通过”。"
                        )
                except (DatabaseError, OSError, ReviewDeliveryError):
                    reply = (
                        "下一份审核 PDF 暂时无法发送，候选内容仍然保留。"
                        "\n请稍后发送“下一个”重试。"
                    )
            return {
                "status": "handled",
                "handled": True,
                "action": "control_next",
                "reply": reply,
            }
        if action is None:
            return {
                "status": "handled",
                "handled": True,
                "action": "control_help",
                "reply": _control_help(),
            }
    if action is None:
        return {"status": "ignored", "handled": False}
    existing_command = database.get_review_command_by_message(
        contract.native_message_id
    )
    if existing_command is not None:
        return _stored_response(existing_command)
    delivery = database.active_review_delivery(
        started_at=config.review_delivery.started_at,
        account_id=contract.account_id,
        sender_id=contract.sender_id,
        conversation_id=contract.conversation_id,
        job_id=target_job_id,
    )
    if delivery is None:
        if target_job_id is not None:
            return {
                "status": "handled",
                "handled": True,
                "action": "target_review_not_found",
                "job_id": target_job_id,
                "reply": (
                    f"{target_job_id} 当前没有可确认的审核 PDF。"
                    "\n任务未被修改，也没有写入 Obsidian。"
                ),
            }
        if control_session is not None:
            return {
                "status": "handled",
                "handled": True,
                "action": "no_active_review",
                "reply": (
                    "当前没有等待确认的审核 PDF。"
                    "\n发送“下一个”可检查并安排下一份。"
                ),
            }
        return {"status": "ignored", "handled": False}
    command, created = database.begin_review_command(
        message_id=contract.native_message_id,
        action=action,
        account_id=contract.account_id,
        sender_id=contract.sender_id,
        conversation_id=contract.conversation_id,
        delivery=delivery,
    )
    if not created:
        return _stored_response(command)

    command_id = str(command["command_id"])
    job_id = str(delivery["job_id"])
    review_id = str(delivery["review_id"])
    try:
        if action == "resend":
            database.queue_review_pdf_resend(
                delivery_id=str(delivery["delivery_id"]),
                message_id=contract.native_message_id,
                caption=(
                    "审核 PDF 已重新发送。"
                    "\n\n确认写入 Obsidian，请回复：通过 或 确认。"
                    "\n不保存，请回复：不通过。"
                ),
            )
            response = {
                "status": "handled",
                "handled": True,
                "action": "resend",
                "job_id": job_id,
                "reply": "已安排重发当前审核 PDF。",
            }
        elif action == "reject":
            review = database.get_review(review_id)
            if review is None or str(review["status"]) != "pending":
                raise ReviewCommandError("当前候选已不再处于待审核状态")
            database.resolve_review(
                review_id=review_id,
                decision="rejected",
                reviewer_id=f"weixin:{contract.sender_id}",
                bindings=database.review_bindings(review_id),
                decision_note="微信单次确认流程：用户不通过",
            )
            response = {
                "status": "handled",
                "handled": True,
                "action": "rejected",
                "job_id": job_id,
                "reply": (
                    "已标记为不通过，不会写入 Obsidian。"
                    "\n下一份审核 PDF 会按顺序发送。"
                ),
            }
        else:
            candidate = _candidate_path(
                runtime_root=runtime_root,
                delivery=delivery,
            )
            review = database.get_review(review_id)
            if review is None:
                raise ReviewCommandError("审核记录不存在")
            database.rebind_pending_job_target_hashes(
                job_ids=[job_id],
                config=config.vaults,
                dry_run=False,
            )
            if str(review["status"]) == "pending":
                database.approve_review(
                    review_id=review_id,
                    reviewer_id=f"weixin:{contract.sender_id}",
                    bindings=database.review_bindings(review_id),
                    decision_note="微信单次确认流程：用户通过",
                )
            elif str(review["status"]) != "approved":
                raise ReviewCommandError("当前候选已不允许通过")
            bind_approved_candidate(
                database=database,
                config=config.vaults,
                runtime_root=runtime_root,
                job_id=job_id,
                review_id=review_id,
                candidate=candidate,
                candidate_sha256=str(delivery["candidate_sha256"]),
            )
            projection_kwargs = {
                "database": database,
                "config": config.vaults,
                "runtime_root": runtime_root,
                "job_id": job_id,
                "review_id": review_id,
                "candidate": candidate,
                "candidate_sha256": str(delivery["candidate_sha256"]),
            }
            anchor_gray_release = (
                database.get_knowledge_anchor_gray_authorization(
                    job_id=job_id,
                    require_vault_projection=True,
                )
            )
            if config.knowledge_anchors.enabled or anchor_gray_release is not None:
                reviewed_registry = config.knowledge_anchors.reviewed_registry
                if reviewed_registry is None or not reviewed_registry.is_file():
                    raise ReviewCommandError(
                        "Knowledge Anchor Registry 未配置"
                    )
                registry = KnowledgeAnchorRegistry(database)
                load_reviewed_registry(registry, reviewed_registry)
                target = project_anchored_personal_source_note(
                    registry=registry,
                    **projection_kwargs,
                )
                if anchor_gray_release is not None:
                    database.complete_knowledge_anchor_gray_authorization(
                        release_id=str(anchor_gray_release["release_id"]),
                        job_id=job_id,
                    )
            else:
                target = project_personal_source_note(**projection_kwargs)
            response = {
                "status": "handled",
                "handled": True,
                "action": "approved_and_projected",
                "job_id": job_id,
                "reply": (
                    "已确认并写入 Obsidian。"
                    f"\n笔记：《{markdown_title(candidate.read_text(encoding='utf-8'))}》"
                    "\n下一份审核 PDF 会按顺序发送。"
                ),
                "target_filename": target.name,
            }
        database.finish_review_command(
            command_id=command_id,
            status="completed",
            response=response,
        )
        return response
    except (
        DatabaseError,
        OSError,
        PersonalProjectionError,
        AnchorProjectionError,
        AnchorError,
        ReviewDeliveryError,
        ReviewCommandError,
    ) as exc:
        response = {
            "status": "handled",
            "handled": True,
            "action": "failed",
            "job_id": job_id,
            "reply": (
                "这次确认没有完成，笔记仍然保留。"
                "\n请稍后再次回复“确认”，系统会从审核步骤继续，"
                "不会重新下载或分析视频。"
            ),
        }
        database.finish_review_command(
            command_id=command_id,
            status="failed",
            response=response,
            error_summary=f"{type(exc).__name__}: {exc}",
        )
        return response
