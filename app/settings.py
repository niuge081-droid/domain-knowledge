from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.vaults import VaultConfig, load_vault_config, resolve_config_path


class AppConfigError(RuntimeError):
    """Application safety configuration is missing or internally inconsistent."""


@dataclass(frozen=True)
class GrayModeConfig:
    enabled: bool
    allow_projection: bool
    allow_vault_write: bool
    max_jobs: int
    max_runtime_minutes: int


@dataclass(frozen=True)
class WorkerConfig:
    enabled: bool
    gray_mode: GrayModeConfig


@dataclass(frozen=True)
class GrayScopeConfig:
    enabled: bool
    allowed_sender_ids: tuple[str, ...]


@dataclass(frozen=True)
class QueueConfig:
    max_pending_jobs: int
    max_pending_reviews: int = 10


@dataclass(frozen=True)
class ProductionCandidateConfig:
    enabled: bool
    started_at: str
    max_samples: int
    poll_seconds: int


@dataclass(frozen=True)
class NotificationConfig:
    enabled: bool = False
    poll_seconds: int = 5
    max_attempts: int = 6
    retry_delays_seconds: tuple[int, ...] = (
        60,
        300,
        900,
        3_600,
        21_600,
        43_200,
    )
    lease_seconds: int = 60
    send_timeout_seconds: int = 30
    allowed_sender_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewDeliveryConfig:
    enabled: bool = False
    started_at: str = ""
    poll_seconds: int = 15
    artifact_root: Path = (
        Path(__file__).resolve().parents[1]
        / "runtime"
        / "review-deliveries"
    )
    renderer_version: str = "v1.0-review-pdf.1"
    max_pdf_bytes: int = 8 * 1024 * 1024
    render_timeout_seconds: int = 120


@dataclass(frozen=True)
class WatchdogConfig:
    enabled: bool = False
    poll_seconds: int = 30
    heartbeat_grace_seconds: int = 180
    notify_only: bool = True


@dataclass(frozen=True)
class KnowledgeAnchorConfig:
    enabled: bool = False
    reviewed_registry: Path | None = None


@dataclass(frozen=True)
class AppConfig:
    path: Path
    worker: WorkerConfig
    gray: GrayScopeConfig
    queue: QueueConfig
    production_candidate: ProductionCandidateConfig
    vaults: VaultConfig
    notifications: NotificationConfig = field(
        default_factory=NotificationConfig
    )
    review_delivery: ReviewDeliveryConfig = field(
        default_factory=ReviewDeliveryConfig
    )
    watchdog: WatchdogConfig = field(default_factory=WatchdogConfig)
    knowledge_anchors: KnowledgeAnchorConfig = field(
        default_factory=KnowledgeAnchorConfig
    )


def _table(payload: dict[str, Any], name: str) -> dict[str, Any]:
    value = payload.get(name)
    if not isinstance(value, dict):
        raise AppConfigError(f"配置缺少 [{name}]")
    return value


def _require_exact_keys(
    value: dict[str, Any],
    *,
    name: str,
    expected: set[str],
) -> None:
    missing = sorted(expected - set(value))
    unknown = sorted(set(value) - expected)
    if missing:
        raise AppConfigError(f"[{name}] 缺少字段：" + "、".join(missing))
    if unknown:
        raise AppConfigError(f"[{name}] 包含未知字段：" + "、".join(unknown))


def _boolean(value: Any, *, field: str) -> bool:
    if type(value) is not bool:
        raise AppConfigError(f"{field} 必须是 true 或 false")
    return value


def _integer(
    value: Any,
    *,
    field: str,
    minimum: int,
    maximum: int,
) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise AppConfigError(
            f"{field} 必须是 {minimum} 到 {maximum} 之间的整数"
        )
    return value


def _sender_ids(
    value: Any,
    *,
    field_name: str = "gray.allowed_sender_ids",
) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise AppConfigError(f"{field_name} 必须是字符串数组")
    normalized: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise AppConfigError(
                f"{field_name}[{index}] 必须是非空字符串"
            )
        sender_id = item.strip()
        if sender_id in normalized:
            raise AppConfigError(f"{field_name} 不得包含重复值")
        normalized.append(sender_id)
    return tuple(normalized)


def _notifications_config(payload: dict[str, Any]) -> NotificationConfig:
    value = payload.get("notifications")
    if value is None:
        return NotificationConfig()
    if not isinstance(value, dict):
        raise AppConfigError("[notifications] 必须是配置表")
    _require_exact_keys(
        value,
        name="notifications",
        expected={
            "enabled",
            "poll_seconds",
            "max_attempts",
            "retry_delays_seconds",
            "lease_seconds",
            "send_timeout_seconds",
            "allowed_sender_ids",
        },
    )
    delays = value["retry_delays_seconds"]
    if (
        not isinstance(delays, list)
        or len(delays) != 6
        or any(type(item) is not int or item < 1 for item in delays)
    ):
        raise AppConfigError(
            "notifications.retry_delays_seconds 必须包含 6 个正整数"
        )
    if list(delays) != sorted(delays):
        raise AppConfigError(
            "notifications.retry_delays_seconds 必须按升序排列"
        )
    enabled = _boolean(
        value["enabled"],
        field="notifications.enabled",
    )
    allowed_sender_ids = _sender_ids(
        value["allowed_sender_ids"],
        field_name="notifications.allowed_sender_ids",
    )
    if enabled and not allowed_sender_ids:
        raise AppConfigError(
            "notifications 启用时 allowed_sender_ids 不得为空"
        )
    return NotificationConfig(
        enabled=enabled,
        poll_seconds=_integer(
            value["poll_seconds"],
            field="notifications.poll_seconds",
            minimum=1,
            maximum=300,
        ),
        max_attempts=_integer(
            value["max_attempts"],
            field="notifications.max_attempts",
            minimum=1,
            maximum=20,
        ),
        retry_delays_seconds=tuple(delays),
        lease_seconds=_integer(
            value["lease_seconds"],
            field="notifications.lease_seconds",
            minimum=3,
            maximum=600,
        ),
        send_timeout_seconds=_integer(
            value["send_timeout_seconds"],
            field="notifications.send_timeout_seconds",
            minimum=1,
            maximum=120,
        ),
        allowed_sender_ids=allowed_sender_ids,
    )


def _watchdog_config(payload: dict[str, Any]) -> WatchdogConfig:
    value = payload.get("watchdog")
    if value is None:
        return WatchdogConfig()
    if not isinstance(value, dict):
        raise AppConfigError("[watchdog] 必须是配置表")
    _require_exact_keys(
        value,
        name="watchdog",
        expected={
            "enabled",
            "poll_seconds",
            "heartbeat_grace_seconds",
            "notify_only",
        },
    )
    enabled = _boolean(value["enabled"], field="watchdog.enabled")
    notify_only = _boolean(
        value["notify_only"],
        field="watchdog.notify_only",
    )
    if enabled and not notify_only:
        raise AppConfigError("P0 Watchdog 只允许 notify_only=true")
    return WatchdogConfig(
        enabled=enabled,
        poll_seconds=_integer(
            value["poll_seconds"],
            field="watchdog.poll_seconds",
            minimum=5,
            maximum=300,
        ),
        heartbeat_grace_seconds=_integer(
            value["heartbeat_grace_seconds"],
            field="watchdog.heartbeat_grace_seconds",
            minimum=30,
            maximum=3_600,
        ),
        notify_only=notify_only,
    )


def _review_delivery_config(
    payload: dict[str, Any],
    *,
    config_path: Path,
) -> ReviewDeliveryConfig:
    value = payload.get("review_delivery")
    if value is None:
        return ReviewDeliveryConfig()
    if not isinstance(value, dict):
        raise AppConfigError("[review_delivery] 必须是配置表")
    _require_exact_keys(
        value,
        name="review_delivery",
        expected={
            "enabled",
            "started_at",
            "poll_seconds",
            "artifact_root",
            "renderer_version",
            "max_pdf_bytes",
            "render_timeout_seconds",
        },
    )
    enabled = _boolean(
        value["enabled"],
        field="review_delivery.enabled",
    )
    started_at = value["started_at"]
    if not isinstance(started_at, str):
        raise AppConfigError("review_delivery.started_at 必须是 ISO 时间")
    normalized_started_at = started_at.strip()
    if enabled:
        try:
            parsed = datetime.fromisoformat(normalized_started_at)
        except ValueError as exc:
            raise AppConfigError(
                "review_delivery.started_at 必须是 ISO 时间"
            ) from exc
        if parsed.tzinfo is None:
            raise AppConfigError(
                "review_delivery.started_at 必须包含时区"
            )
        normalized_started_at = parsed.astimezone(timezone.utc).isoformat()
    artifact_root = value["artifact_root"]
    if not isinstance(artifact_root, str) or not artifact_root.strip():
        raise AppConfigError(
            "review_delivery.artifact_root 必须是非空路径"
        )
    raw_root = Path(artifact_root).expanduser()
    if not raw_root.is_absolute():
        raw_root = config_path.parent / raw_root
    resolved_root = raw_root.resolve()
    project_root = Path(__file__).resolve().parents[1]
    runtime_root = (project_root / "runtime").resolve()
    try:
        resolved_root.relative_to(runtime_root)
    except ValueError as exc:
        raise AppConfigError(
            "review_delivery.artifact_root 必须位于项目 runtime 内"
        ) from exc
    renderer_version = value["renderer_version"]
    if (
        not isinstance(renderer_version, str)
        or not renderer_version.strip()
        or len(renderer_version.strip()) > 120
    ):
        raise AppConfigError(
            "review_delivery.renderer_version 必须是非空短字符串"
        )
    return ReviewDeliveryConfig(
        enabled=enabled,
        started_at=normalized_started_at,
        poll_seconds=_integer(
            value["poll_seconds"],
            field="review_delivery.poll_seconds",
            minimum=5,
            maximum=300,
        ),
        artifact_root=resolved_root,
        renderer_version=renderer_version.strip(),
        max_pdf_bytes=_integer(
            value["max_pdf_bytes"],
            field="review_delivery.max_pdf_bytes",
            minimum=1024,
            maximum=32 * 1024 * 1024,
        ),
        render_timeout_seconds=_integer(
            value["render_timeout_seconds"],
            field="review_delivery.render_timeout_seconds",
            minimum=10,
            maximum=300,
        ),
    )


def _production_candidate_config(
    payload: dict[str, Any],
) -> ProductionCandidateConfig:
    value = payload.get("production_candidate")
    if value is None:
        return ProductionCandidateConfig(
            enabled=False,
            started_at="",
            max_samples=30,
            poll_seconds=15,
        )
    if not isinstance(value, dict):
        raise AppConfigError("[production_candidate] 必须是配置表")
    _require_exact_keys(
        value,
        name="production_candidate",
        expected={"enabled", "started_at", "max_samples", "poll_seconds"},
    )
    enabled = _boolean(
        value["enabled"],
        field="production_candidate.enabled",
    )
    started_at = value["started_at"]
    if not isinstance(started_at, str):
        raise AppConfigError("production_candidate.started_at 必须是 ISO 时间")
    normalized_started_at = started_at.strip()
    if enabled:
        try:
            parsed = datetime.fromisoformat(normalized_started_at)
        except ValueError as exc:
            raise AppConfigError(
                "production_candidate.started_at 必须是 ISO 时间"
            ) from exc
        if parsed.tzinfo is None:
            raise AppConfigError(
                "production_candidate.started_at 必须包含时区"
            )
        normalized_started_at = parsed.astimezone(timezone.utc).isoformat()
    return ProductionCandidateConfig(
        enabled=enabled,
        started_at=normalized_started_at,
        max_samples=_integer(
            value["max_samples"],
            field="production_candidate.max_samples",
            minimum=1,
            maximum=100,
        ),
        poll_seconds=_integer(
            value["poll_seconds"],
            field="production_candidate.poll_seconds",
            minimum=5,
            maximum=300,
        ),
    )


def _knowledge_anchor_config(
    payload: dict[str, Any],
    *,
    config_path: Path,
) -> KnowledgeAnchorConfig:
    value = payload.get("knowledge_anchors")
    if value is None:
        return KnowledgeAnchorConfig()
    if not isinstance(value, dict):
        raise AppConfigError("[knowledge_anchors] 必须是配置表")
    _require_exact_keys(
        value,
        name="knowledge_anchors",
        expected={"enabled", "reviewed_registry"},
    )
    enabled = _boolean(value["enabled"], field="knowledge_anchors.enabled")
    raw_path = value["reviewed_registry"]
    if not isinstance(raw_path, str):
        raise AppConfigError(
            "knowledge_anchors.reviewed_registry 必须是路径字符串"
        )
    normalized = raw_path.strip()
    if not normalized:
        if enabled:
            raise AppConfigError(
                "knowledge_anchors.reviewed_registry 启用时不能为空"
            )
        return KnowledgeAnchorConfig(enabled=False, reviewed_registry=None)
    reviewed_registry = Path(normalized).expanduser()
    if not reviewed_registry.is_absolute():
        reviewed_registry = config_path.parent / reviewed_registry
    reviewed_registry = reviewed_registry.resolve()
    if enabled and not reviewed_registry.is_file():
        raise AppConfigError(
            "knowledge_anchors.reviewed_registry 文件不存在"
        )
    return KnowledgeAnchorConfig(
        enabled=enabled,
        reviewed_registry=reviewed_registry,
    )


def load_app_config(value: str | Path | None = None) -> AppConfig:
    config_path = resolve_config_path(value)
    if not config_path.is_file():
        raise AppConfigError(f"找不到应用配置：{config_path}")
    try:
        payload = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise AppConfigError(f"应用配置格式无效：{config_path}") from exc

    worker_table = _table(payload, "worker")
    _require_exact_keys(
        worker_table,
        name="worker",
        expected={"enabled", "gray_mode"},
    )
    gray_mode_table = worker_table["gray_mode"]
    if not isinstance(gray_mode_table, dict):
        raise AppConfigError("配置缺少 [worker.gray_mode]")
    _require_exact_keys(
        gray_mode_table,
        name="worker.gray_mode",
        expected={
            "enabled",
            "allow_projection",
            "allow_vault_write",
            "max_jobs",
            "max_runtime_minutes",
        },
    )
    gray_table = _table(payload, "gray")
    _require_exact_keys(
        gray_table,
        name="gray",
        expected={"enabled", "allowed_sender_ids"},
    )
    queue_table = _table(payload, "queue")
    _require_exact_keys(
        queue_table,
        name="queue",
        expected={"max_pending_jobs", "max_pending_reviews"},
    )

    gray_mode = GrayModeConfig(
        enabled=_boolean(
            gray_mode_table["enabled"],
            field="worker.gray_mode.enabled",
        ),
        allow_projection=_boolean(
            gray_mode_table["allow_projection"],
            field="worker.gray_mode.allow_projection",
        ),
        allow_vault_write=_boolean(
            gray_mode_table["allow_vault_write"],
            field="worker.gray_mode.allow_vault_write",
        ),
        max_jobs=_integer(
            gray_mode_table["max_jobs"],
            field="worker.gray_mode.max_jobs",
            minimum=1,
            maximum=3,
        ),
        max_runtime_minutes=_integer(
            gray_mode_table["max_runtime_minutes"],
            field="worker.gray_mode.max_runtime_minutes",
            minimum=1,
            maximum=30,
        ),
    )
    worker = WorkerConfig(
        enabled=_boolean(worker_table["enabled"], field="worker.enabled"),
        gray_mode=gray_mode,
    )
    gray = GrayScopeConfig(
        enabled=_boolean(gray_table["enabled"], field="gray.enabled"),
        allowed_sender_ids=_sender_ids(gray_table["allowed_sender_ids"]),
    )
    queue = QueueConfig(
        max_pending_jobs=_integer(
            queue_table["max_pending_jobs"],
            field="queue.max_pending_jobs",
            minimum=1,
            maximum=30,
        ),
        max_pending_reviews=_integer(
            queue_table["max_pending_reviews"],
            field="queue.max_pending_reviews",
            minimum=1,
            maximum=50,
        ),
    )
    production_candidate = _production_candidate_config(payload)
    notifications = _notifications_config(payload)
    review_delivery = _review_delivery_config(
        payload,
        config_path=config_path,
    )
    watchdog = _watchdog_config(payload)
    knowledge_anchors = _knowledge_anchor_config(
        payload,
        config_path=config_path,
    )

    enabled_flags = (worker.enabled, gray_mode.enabled, gray.enabled)
    if any(enabled_flags) and not all(enabled_flags):
        raise AppConfigError(
            "worker、worker.gray_mode 与 gray 必须同时启用或同时关闭"
        )
    if gray.enabled and not gray.allowed_sender_ids:
        raise AppConfigError("gray 启用时 allowed_sender_ids 不得为空")
    if gray_mode.allow_projection:
        raise AppConfigError("P0-E 灰度禁止 allow_projection=true")
    if gray_mode.allow_vault_write:
        raise AppConfigError("P0-E 灰度禁止 allow_vault_write=true")
    if production_candidate.enabled and not all(enabled_flags):
        raise AppConfigError(
            "production_candidate 启用时必须同时启用安全 Worker 与 gray"
        )
    if watchdog.enabled and not notifications.enabled:
        raise AppConfigError(
            "watchdog 启用时必须同时启用 notifications"
        )
    if review_delivery.enabled and not notifications.enabled:
        raise AppConfigError(
            "review_delivery 启用时必须同时启用 notifications"
        )

    return AppConfig(
        path=config_path,
        worker=worker,
        gray=gray,
        queue=queue,
        production_candidate=production_candidate,
        vaults=load_vault_config(config_path),
        notifications=notifications,
        review_delivery=review_delivery,
        watchdog=watchdog,
        knowledge_anchors=knowledge_anchors,
    )
