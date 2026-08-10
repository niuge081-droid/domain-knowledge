from __future__ import annotations

import argparse
import hashlib
import json
import socket
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from app.db import DEFAULT_DB_PATH, Database, DatabaseError
from app.notification_outbox import sanitize_notification_text
from app.settings import AppConfig, AppConfigError, load_app_config
from app.subprocess_control import ProcessTimeoutError, run_with_wall_timeout


DEFAULT_OPENCLAW = Path.home() / ".openclaw" / "bin" / "openclaw"


class NotificationDispatcherError(RuntimeError):
    """The notification dispatcher cannot continue safely."""


@dataclass(frozen=True)
class DeliveryResult:
    accepted: bool
    ambiguous: bool = False
    provider_message_id: str | None = None
    error_code: str | None = None
    error_summary: str | None = None


class NotificationTransport(Protocol):
    def send_text(
        self,
        *,
        account_id: str,
        sender_id: str,
        text: str,
        timeout_seconds: int,
    ) -> DeliveryResult: ...

    def send_file(
        self,
        *,
        account_id: str,
        sender_id: str,
        file_path: Path,
        caption: str,
        timeout_seconds: int,
    ) -> DeliveryResult: ...


def _provider_message_id(value: Any) -> str | None:
    if isinstance(value, dict):
        for key in ("messageId", "message_id", "id"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        for nested in value.values():
            candidate = _provider_message_id(nested)
            if candidate:
                return candidate
    elif isinstance(value, list):
        for nested in value:
            candidate = _provider_message_id(nested)
            if candidate:
                return candidate
    return None


class OpenClawTransport:
    def __init__(self, executable: Path = DEFAULT_OPENCLAW):
        self.executable = executable.expanduser().resolve()

    def send_text(
        self,
        *,
        account_id: str,
        sender_id: str,
        text: str,
        timeout_seconds: int,
    ) -> DeliveryResult:
        if not self.executable.is_file():
            return DeliveryResult(
                accepted=False,
                error_code="openclaw_missing",
                error_summary="OpenClaw executable is unavailable",
            )
        command = [
            str(self.executable),
            "message",
            "send",
            "--channel",
            "openclaw-weixin",
            "--account",
            account_id,
            "--target",
            sender_id,
            "--message",
            text,
            "--json",
        ]
        try:
            result = run_with_wall_timeout(
                command,
                timeout_seconds=timeout_seconds,
            )
        except ProcessTimeoutError:
            return DeliveryResult(
                accepted=False,
                ambiguous=True,
                error_code="provider_timeout",
                error_summary="Provider result was not confirmed before timeout",
            )
        if result.returncode != 0:
            return DeliveryResult(
                accepted=False,
                error_code="provider_rejected",
                error_summary=sanitize_notification_text(
                    result.stderr or "OpenClaw send failed",
                    maximum=500,
                ),
            )
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            return DeliveryResult(
                accepted=False,
                ambiguous=True,
                error_code="provider_result_invalid",
                error_summary="Provider returned an unreadable success result",
            )
        return DeliveryResult(
            accepted=True,
            provider_message_id=_provider_message_id(payload),
        )

    def send_file(
        self,
        *,
        account_id: str,
        sender_id: str,
        file_path: Path,
        caption: str,
        timeout_seconds: int,
    ) -> DeliveryResult:
        if not self.executable.is_file():
            return DeliveryResult(
                accepted=False,
                error_code="openclaw_missing",
                error_summary="OpenClaw executable is unavailable",
            )
        command = [
            str(self.executable),
            "message",
            "send",
            "--channel",
            "openclaw-weixin",
            "--account",
            account_id,
            "--target",
            sender_id,
            "--media",
            str(file_path),
            "--message",
            caption,
            "--json",
        ]
        try:
            result = run_with_wall_timeout(
                command,
                timeout_seconds=timeout_seconds,
            )
        except ProcessTimeoutError:
            return DeliveryResult(
                accepted=False,
                ambiguous=True,
                error_code="provider_timeout",
                error_summary="Provider result was not confirmed before timeout",
            )
        if result.returncode != 0:
            return DeliveryResult(
                accepted=False,
                error_code="provider_rejected",
                error_summary=sanitize_notification_text(
                    result.stderr or "OpenClaw file send failed",
                    maximum=500,
                ),
            )
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            return DeliveryResult(
                accepted=False,
                ambiguous=True,
                error_code="provider_result_invalid",
                error_summary="Provider returned an unreadable success result",
            )
        return DeliveryResult(
            accepted=True,
            provider_message_id=_provider_message_id(payload),
        )


OpenClawTextTransport = OpenClawTransport


class SimulatedNotificationTransport:
    """A deterministic transport used only by tests and explicit dry-runs."""

    def __init__(self) -> None:
        self.deliveries: list[dict[str, str]] = []

    def send_text(
        self,
        *,
        account_id: str,
        sender_id: str,
        text: str,
        timeout_seconds: int,
    ) -> DeliveryResult:
        self.deliveries.append(
            {
                "account_id": account_id,
                "sender_id": sender_id,
                "text": text,
                "timeout_seconds": str(timeout_seconds),
            }
        )
        return DeliveryResult(
            accepted=True,
            provider_message_id=f"simulated-{len(self.deliveries)}",
        )

    def send_file(
        self,
        *,
        account_id: str,
        sender_id: str,
        file_path: Path,
        caption: str,
        timeout_seconds: int,
    ) -> DeliveryResult:
        self.deliveries.append(
            {
                "account_id": account_id,
                "sender_id": sender_id,
                "file_path": str(file_path),
                "caption": caption,
                "timeout_seconds": str(timeout_seconds),
            }
        )
        return DeliveryResult(
            accepted=True,
            provider_message_id=f"simulated-{len(self.deliveries)}",
        )


SimulatedTextTransport = SimulatedNotificationTransport


@dataclass
class NotificationDispatcher:
    database: Database
    config: AppConfig
    transport: NotificationTransport
    worker_id: str

    def validate_safety(self, *, allow_disabled: bool = False) -> None:
        settings = self.config.notifications
        if not settings.enabled and not allow_disabled:
            raise NotificationDispatcherError("notifications.enabled 未开启")
        if not settings.allowed_sender_ids:
            raise NotificationDispatcherError("通知 sender 白名单为空")

    @staticmethod
    def _payload(row: dict[str, Any]) -> dict[str, Any]:
        try:
            payload = json.loads(str(row["payload_json"]))
        except json.JSONDecodeError as exc:
            raise NotificationDispatcherError(
                "Outbox payload 不是有效 JSON"
            ) from exc
        kind = str(row["notification_kind"])
        if kind == "text":
            if (
                set(payload) != {"text"}
                or not isinstance(payload["text"], str)
            ):
                raise NotificationDispatcherError(
                    "Outbox text payload 契约不匹配"
                )
            text = payload["text"].strip()
            if not text:
                raise NotificationDispatcherError("Outbox text 不能为空")
            return {"text": text}
        if kind == "review_pdf":
            expected = {
                "artifact_relative_path",
                "caption",
                "candidate_sha256",
                "filename",
                "pdf_sha256",
            }
            if set(payload) != expected or any(
                not isinstance(payload[field], str)
                or not payload[field].strip()
                for field in expected
            ):
                raise NotificationDispatcherError(
                    "Outbox review_pdf payload 契约不匹配"
                )
            return {key: payload[key].strip() for key in expected}
        raise NotificationDispatcherError("Outbox notification_kind 不支持")

    def _review_pdf_path(self, payload: dict[str, Any]) -> Path:
        settings = self.config.review_delivery
        relative = Path(payload["artifact_relative_path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise NotificationDispatcherError("审核 PDF 相对路径无效")
        root = settings.artifact_root.resolve()
        resolved = (root / relative).resolve()
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise NotificationDispatcherError(
                "审核 PDF 路径越界"
            ) from exc
        if (
            not resolved.is_file()
            or resolved.name != payload["filename"]
        ):
            raise NotificationDispatcherError("审核 PDF 文件不存在")
        size = resolved.stat().st_size
        if size < 100 or size > settings.max_pdf_bytes:
            raise NotificationDispatcherError("审核 PDF 文件大小无效")
        digest = hashlib.sha256()
        with resolved.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != payload["pdf_sha256"].lower():
            raise NotificationDispatcherError("审核 PDF SHA-256 不匹配")
        return resolved

    def run_once(self, *, allow_disabled: bool = False) -> dict[str, Any]:
        self.validate_safety(allow_disabled=allow_disabled)
        settings = self.config.notifications
        row = self.database.claim_next_notification(
            worker_id=self.worker_id,
            allowed_sender_ids=settings.allowed_sender_ids,
            notification_kinds=(
                ("text", "review_pdf")
                if self.config.review_delivery.enabled
                else ("text",)
            ),
            lease_seconds=settings.lease_seconds,
        )
        if row is None:
            return {"status": "idle"}
        notification_id = str(row["notification_id"])
        try:
            payload = self._payload(row)
            if str(row["notification_kind"]) == "text":
                result = self.transport.send_text(
                    account_id=str(row["account_id"]),
                    sender_id=str(row["sender_id"]),
                    text=str(payload["text"]),
                    timeout_seconds=settings.send_timeout_seconds,
                )
            else:
                result = self.transport.send_file(
                    account_id=str(row["account_id"]),
                    sender_id=str(row["sender_id"]),
                    file_path=self._review_pdf_path(payload),
                    caption=str(payload["caption"]),
                    timeout_seconds=settings.send_timeout_seconds,
                )
        except Exception as exc:
            result = DeliveryResult(
                accepted=False,
                error_code="dispatcher_exception",
                error_summary=f"{type(exc).__name__}: {exc}",
            )
        if result.accepted:
            self.database.mark_notification_accepted(
                notification_id=notification_id,
                worker_id=self.worker_id,
                provider_message_id=result.provider_message_id,
            )
            return {
                "status": "accepted_by_provider",
                "notification_id": notification_id,
            }
        status = self.database.mark_notification_failed(
            notification_id=notification_id,
            worker_id=self.worker_id,
            error_code=result.error_code or "provider_error",
            error_summary=result.error_summary or "Provider delivery failed",
            ambiguous=result.ambiguous,
            retry_delays_seconds=settings.retry_delays_seconds,
            max_attempts=settings.max_attempts,
        )
        return {"status": status, "notification_id": notification_id}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dispatch one persisted WeChat text notification",
    )
    parser.add_argument("--config", type=Path)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--simulate",
        action="store_true",
        help="Use an in-memory sender; never contact WeChat",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.once:
        raise NotificationDispatcherError(
            "P0 只允许 --once；长期服务需后续门禁"
        )
    config = load_app_config(args.config)
    if not config.notifications.enabled and not args.simulate:
        raise NotificationDispatcherError("微信通知未启用")
    database = Database(args.db)
    database.migrate()
    transport: NotificationTransport = (
        SimulatedNotificationTransport()
        if args.simulate
        else OpenClawTransport()
    )
    worker_id = f"notification-{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
    result = NotificationDispatcher(
        database=database,
        config=config,
        transport=transport,
        worker_id=worker_id,
    ).run_once(allow_disabled=args.simulate)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (
        AppConfigError,
        DatabaseError,
        NotificationDispatcherError,
    ) as exc:
        print(str(exc))
        raise SystemExit(2) from exc
