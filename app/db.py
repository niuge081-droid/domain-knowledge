from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence
from zoneinfo import ZoneInfo

from app.notification_outbox import (
    error_fingerprint,
    final_failure_payload,
    first_failure_payload,
    recovery_payload,
    sanitize_notification_text,
)
from app.vaults import (
    VaultConfig,
    VaultProfile,
    VaultTarget,
    stored_projection_policy,
    validate_frozen_target_semantics,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = PROJECT_ROOT / "runtime" / "douyin-knowledge-v012.sqlite3"
MIGRATIONS_ROOT = PROJECT_ROOT / "app" / "migrations"
KNOWLEDGE_ANCHOR_LIVE_GRAY_PURPOSE = "v1.1 Knowledge Anchor Live Gray"
PRODUCTION_CANDIDATE_GRAY_PURPOSE = (
    "Douyin Knowledge v1.0 Production Candidate auto processing"
)
EXPECTED_P0_TABLES = {
    "anchor_projection_operations",
    "candidate_anchor_snapshots",
    "douyin_control_sessions",
    "daily_job_sequences",
    "job_runtime_heartbeats",
    "notification_incidents",
    "notification_outbox",
    "review_deliveries",
    "review_commands",
    "production_candidate_metrics",
    "gray_release_authorizations",
    "gray_releases",
    "schema_migrations",
    "vault_profiles",
    "jobs",
    "job_events",
    "review_requests",
    "evidence_items",
    "publications",
    "projection_operations",
    "personal_candidate_approvals",
    "legacy_sources",
    "knowledge_anchor_aliases",
    "knowledge_anchor_candidates",
    "knowledge_anchor_sources",
    "knowledge_anchors",
}
PRODUCTION_METRIC_FIELDS = {
    "source_id",
    "video_duration",
    "content_mode",
    "input_chars",
    "evidence_view_chars",
    "analyzer_status",
    "personal_note_status",
    "personal_generation_mode",
    "human_review_result",
    "vault_projection_result",
    "last_error_stage",
    "last_error_message",
}
REVIEW_BINDING_FIELDS = (
    "draft_sha256",
    "evidence_manifest_hash",
    "analyzer_version",
    "prompt_version",
    "schema_version",
    "target_profile_id",
    "target_root_snapshot",
)
JOB_STATE_FIELDS = {
    "current_stage",
    "acquisition_status",
    "media_status",
    "transcript_status",
    "visual_status",
    "content_mode",
    "content_class",
    "analysis_status",
    "review_status",
    "projection_status",
    "runtime_item_relative_path",
    "source_id",
    "current_artifact_hash",
    "draft_sha256",
    "evidence_manifest_hash",
    "analyzer_version",
    "prompt_version",
    "schema_version",
    "download_error_type",
}
RETRY_DELAYS_SECONDS = (30, 60, 120)
GRAY_RELEASE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{7,95}$")
MANUAL_RESEND_REQUEST_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$"
)
LOCAL_TIMEZONE = ZoneInfo("Asia/Shanghai")


def utc_now_datetime() -> datetime:
    return datetime.now(timezone.utc)


def utc_now() -> str:
    return utc_now_datetime().isoformat()


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def source_fingerprint(source_url: str) -> str:
    return sha256_text(source_url)


def source_id_for(
    source_url: str,
    *,
    platform_video_id: str | None = None,
) -> str:
    if platform_video_id:
        safe_video_id = "".join(
            character
            for character in str(platform_video_id)
            if character.isalnum() or character in {"-", "_"}
        )
        if safe_video_id:
            return f"SRC-DY-{safe_video_id}"
    return f"SRC-{source_fingerprint(source_url)[:20].upper()}"


def ingest_key_for(
    *,
    channel_id: str,
    conversation_id: str,
    message_id: str,
    canonical_url: str,
) -> str:
    payload = json.dumps(
        [channel_id, conversation_id, message_id, canonical_url],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return sha256_text(payload)


class DatabaseError(RuntimeError):
    """Database operation failed without a safe automatic fallback."""


class ReviewBindingError(DatabaseError):
    """A review no longer matches the exact artifact and target it approved."""


class ProjectionStateError(DatabaseError):
    """A projection cannot safely advance or reconcile."""


class QueueCapacityError(DatabaseError):
    """The configured gray queue capacity has been reached."""


class ReviewCapacityError(DatabaseError):
    """The configured pending-review capacity has been reached."""


class GrayJobClaimError(DatabaseError):
    """A specific Job cannot be claimed under the fail-closed gray policy."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


class GrayReleaseError(DatabaseError):
    """A Gray Release cannot be created, inspected, or closed safely."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


class Database:
    def __init__(self, path: str | Path = DEFAULT_DB_PATH):
        self.path = Path(path).expanduser().resolve()

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _user_tables(connection: sqlite3.Connection) -> set[str]:
        rows = connection.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name NOT LIKE 'sqlite_%'
            """
        ).fetchall()
        return {str(row["name"]) for row in rows}

    @staticmethod
    def _migration_columns(connection: sqlite3.Connection) -> set[str]:
        rows = connection.execute("PRAGMA table_info(schema_migrations)").fetchall()
        return {str(row["name"]) for row in rows}

    def migrate(self) -> list[str]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        had_managed_data = False
        with self.connect() as connection:
            existing_tables = self._user_tables(connection)
            had_managed_data = bool(
                existing_tables - {"schema_migrations"}
            )
            if existing_tables and "schema_migrations" not in existing_tables:
                raise DatabaseError(
                    "数据库包含未受迁移管理的表，拒绝自动接管："
                    + "、".join(sorted(existing_tables))
                )
            if "schema_migrations" in existing_tables:
                required = {"version", "checksum", "applied_at"}
                if not required.issubset(self._migration_columns(connection)):
                    raise DatabaseError(
                        "schema_migrations 缺少校验和字段，拒绝破坏性升级"
                    )
            else:
                connection.execute(
                    """
                    CREATE TABLE schema_migrations (
                        version TEXT PRIMARY KEY,
                        checksum TEXT NOT NULL,
                        applied_at TEXT NOT NULL
                    )
                    """
                )

        applied: list[str] = []
        migration_paths = sorted(MIGRATIONS_ROOT.glob("*.sql"))
        if not migration_paths:
            raise DatabaseError(f"找不到迁移文件：{MIGRATIONS_ROOT}")

        with self.connect() as connection:
            applied_versions = {
                str(row["version"]): str(row["checksum"])
                for row in connection.execute(
                    "SELECT version, checksum FROM schema_migrations"
                ).fetchall()
            }
        pending_paths: list[Path] = []
        for migration_path in migration_paths:
            checksum = sha256_text(
                migration_path.read_text(encoding="utf-8")
            )
            stored_checksum = applied_versions.get(migration_path.stem)
            if stored_checksum is not None and stored_checksum != checksum:
                raise DatabaseError(
                    f"迁移 {migration_path.stem} 的内容已变化，拒绝继续"
                )
            if stored_checksum is None:
                pending_paths.append(migration_path)
        if had_managed_data and pending_paths:
            self._backup_before_migration(pending_paths[0].stem)

        for migration_path in migration_paths:
            version = migration_path.stem
            migration_sql = migration_path.read_text(encoding="utf-8")
            checksum = sha256_text(migration_sql)
            with self.connect() as connection:
                row = connection.execute(
                    """
                    SELECT checksum
                    FROM schema_migrations
                    WHERE version = ?
                    """,
                    (version,),
                ).fetchone()
                if row is not None:
                    if str(row["checksum"]) != checksum:
                        raise DatabaseError(
                            f"迁移 {version} 的内容已变化，拒绝继续"
                        )
                    continue
                try:
                    connection.executescript(
                        "BEGIN IMMEDIATE;\n"
                        + migration_sql
                        + "\n"
                        + """
                        INSERT INTO schema_migrations(version, checksum, applied_at)
                        VALUES (
                            """
                        + repr(version)
                        + ", "
                        + repr(checksum)
                        + ", "
                        + repr(utc_now())
                        + """
                        );
                        COMMIT;
                        """
                    )
                except sqlite3.Error as exc:
                    try:
                        connection.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise DatabaseError(
                        f"迁移 {version} 执行失败：{exc}"
                    ) from exc
                applied.append(version)

        with self.connect() as connection:
            actual = self._user_tables(connection)
        if actual != EXPECTED_P0_TABLES:
            extra = sorted(actual - EXPECTED_P0_TABLES)
            missing = sorted(EXPECTED_P0_TABLES - actual)
            raise DatabaseError(
                "P0 数据表范围不一致；"
                f"extra={extra or '[]'} missing={missing or '[]'}"
            )
        return applied

    def _backup_before_migration(self, next_version: str) -> Path:
        timestamp = utc_now_datetime().strftime("%Y%m%dT%H%M%SZ")
        backup_root = self.path.parent / "backups"
        backup_root.mkdir(parents=True, exist_ok=True)
        backup_path = (
            backup_root
            / f"{self.path.stem}.pre-{next_version}-{timestamp}.sqlite3"
        )
        if backup_path.exists():
            raise DatabaseError(f"迁移备份目标已存在：{backup_path.name}")
        try:
            with self.connect() as source:
                with sqlite3.connect(backup_path) as destination:
                    source.backup(destination)
                    destination.execute("PRAGMA integrity_check")
        except sqlite3.Error as exc:
            try:
                backup_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise DatabaseError(f"迁移前 SQLite 备份失败：{exc}") from exc
        return backup_path

    @staticmethod
    def _sync_profile(
        connection: sqlite3.Connection,
        *,
        profile: VaultProfile,
        config_hash: str,
        now: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO vault_profiles(
                profile_id,
                mode,
                root_path,
                projection_policy,
                config_hash,
                enabled,
                created_at,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(profile_id) DO UPDATE SET
                mode = excluded.mode,
                root_path = excluded.root_path,
                projection_policy = excluded.projection_policy,
                config_hash = excluded.config_hash,
                enabled = 1,
                updated_at = excluded.updated_at
            """,
            (
                profile.profile_id,
                profile.mode,
                str(profile.root),
                stored_projection_policy(profile.projection_policy),
                config_hash,
                now,
                now,
            ),
        )

    def sync_vault_config(self, config: VaultConfig) -> None:
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            configured_ids: list[str] = []
            for profile in config.profiles.values():
                self._sync_profile(
                    connection,
                    profile=profile,
                    config_hash=config.config_hash,
                    now=now,
                )
                configured_ids.append(profile.profile_id)
            placeholders = ",".join("?" for _ in configured_ids)
            connection.execute(
                f"""
                UPDATE vault_profiles
                SET enabled = 0, updated_at = ?
                WHERE profile_id NOT IN ({placeholders})
                """,
                (now, *configured_ids),
            )

    @staticmethod
    def _next_job_id(connection: sqlite3.Connection) -> str:
        row = connection.execute(
            """
            SELECT COALESCE(MAX(CAST(substr(job_id, 4) AS INTEGER)), 0) + 1 AS next_id
            FROM jobs
            WHERE job_id GLOB 'DY-[0-9]*'
            """
        ).fetchone()
        return f"DY-{int(row['next_id']):06d}"

    @staticmethod
    def _assign_daily_sequence(
        connection: sqlite3.Connection,
        *,
        job_id: str,
        account_id: str,
        sender_id: str,
        conversation_id: str,
        created_at: str,
    ) -> int:
        parsed = datetime.fromisoformat(created_at)
        if parsed.tzinfo is None:
            raise DatabaseError("任务 created_at 必须包含时区")
        local_date = parsed.astimezone(LOCAL_TIMEZONE).date().isoformat()
        row = connection.execute(
            """
            SELECT COALESCE(MAX(daily_sequence), 0) + 1 AS next_sequence
            FROM daily_job_sequences
            WHERE account_id = ?
              AND sender_id = ?
              AND conversation_id = ?
              AND local_date = ?
            """,
            (account_id, sender_id, conversation_id, local_date),
        ).fetchone()
        sequence = int(row["next_sequence"])
        connection.execute(
            """
            INSERT INTO daily_job_sequences(
                job_id,
                account_id,
                sender_id,
                conversation_id,
                local_date,
                daily_sequence,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                account_id,
                sender_id,
                conversation_id,
                local_date,
                sequence,
                created_at,
            ),
        )
        return sequence

    def daily_sequence_for_job(
        self,
        job_id: str,
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM daily_job_sequences
                WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def activate_douyin_control_session(
        self,
        *,
        account_id: str,
        sender_id: str,
        conversation_id: str,
        ttl_minutes: int = 30,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        if ttl_minutes < 1:
            raise DatabaseError("抖音沉淀控制会话有效期必须至少 1 分钟")
        route = tuple(
            str(value).strip()
            for value in (account_id, sender_id, conversation_id)
        )
        if any(not value for value in route):
            raise DatabaseError("抖音沉淀控制会话路由不能为空")
        current = now or utc_now_datetime()
        if current.tzinfo is None:
            raise DatabaseError("抖音沉淀控制会话时间必须包含时区")
        activated_at = current.astimezone(timezone.utc).isoformat()
        expires_at = (
            current.astimezone(timezone.utc)
            + timedelta(minutes=ttl_minutes)
        ).isoformat()
        with self.transaction(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO douyin_control_sessions(
                    account_id,
                    sender_id,
                    conversation_id,
                    status,
                    activated_at,
                    last_active_at,
                    expires_at,
                    updated_at
                ) VALUES (?, ?, ?, 'active', ?, ?, ?, ?)
                ON CONFLICT(account_id, sender_id, conversation_id)
                DO UPDATE SET
                    status = 'active',
                    activated_at = excluded.activated_at,
                    last_active_at = excluded.last_active_at,
                    expires_at = excluded.expires_at,
                    updated_at = excluded.updated_at
                """,
                (
                    *route,
                    activated_at,
                    activated_at,
                    expires_at,
                    activated_at,
                ),
            )
            row = connection.execute(
                """
                SELECT *
                FROM douyin_control_sessions
                WHERE account_id = ?
                  AND sender_id = ?
                  AND conversation_id = ?
                """,
                route,
            ).fetchone()
        if row is None:
            raise DatabaseError("抖音沉淀控制会话创建失败")
        return dict(row)

    def active_douyin_control_session(
        self,
        *,
        account_id: str,
        sender_id: str,
        conversation_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        route = tuple(
            str(value).strip()
            for value in (account_id, sender_id, conversation_id)
        )
        current = now or utc_now_datetime()
        if current.tzinfo is None:
            raise DatabaseError("抖音沉淀控制会话时间必须包含时区")
        current_at = current.astimezone(timezone.utc).isoformat()
        with self.transaction(immediate=True) as connection:
            row = connection.execute(
                """
                SELECT *
                FROM douyin_control_sessions
                WHERE account_id = ?
                  AND sender_id = ?
                  AND conversation_id = ?
                  AND status = 'active'
                """,
                route,
            ).fetchone()
            if row is None:
                return None
            if str(row["expires_at"]) <= current_at:
                connection.execute(
                    """
                    UPDATE douyin_control_sessions
                    SET status = 'inactive', updated_at = ?
                    WHERE account_id = ?
                      AND sender_id = ?
                      AND conversation_id = ?
                    """,
                    (current_at, *route),
                )
                return None
        return dict(row)

    def touch_douyin_control_session(
        self,
        *,
        account_id: str,
        sender_id: str,
        conversation_id: str,
        ttl_minutes: int = 30,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        session = self.active_douyin_control_session(
            account_id=account_id,
            sender_id=sender_id,
            conversation_id=conversation_id,
            now=now,
        )
        if session is None:
            return None
        current = now or utc_now_datetime()
        current_utc = current.astimezone(timezone.utc)
        current_at = current_utc.isoformat()
        expires_at = (
            current_utc + timedelta(minutes=ttl_minutes)
        ).isoformat()
        route = (account_id.strip(), sender_id.strip(), conversation_id.strip())
        with self.transaction(immediate=True) as connection:
            connection.execute(
                """
                UPDATE douyin_control_sessions
                SET last_active_at = ?,
                    expires_at = ?,
                    updated_at = ?
                WHERE account_id = ?
                  AND sender_id = ?
                  AND conversation_id = ?
                  AND status = 'active'
                """,
                (current_at, expires_at, current_at, *route),
            )
            row = connection.execute(
                """
                SELECT *
                FROM douyin_control_sessions
                WHERE account_id = ?
                  AND sender_id = ?
                  AND conversation_id = ?
                """,
                route,
            ).fetchone()
        return dict(row) if row is not None else None

    def deactivate_douyin_control_session(
        self,
        *,
        account_id: str,
        sender_id: str,
        conversation_id: str,
        now: datetime | None = None,
    ) -> None:
        current = now or utc_now_datetime()
        current_at = current.astimezone(timezone.utc).isoformat()
        with self.transaction(immediate=True) as connection:
            connection.execute(
                """
                UPDATE douyin_control_sessions
                SET status = 'inactive', updated_at = ?
                WHERE account_id = ?
                  AND sender_id = ?
                  AND conversation_id = ?
                """,
                (
                    current_at,
                    account_id.strip(),
                    sender_id.strip(),
                    conversation_id.strip(),
                ),
            )

    def douyin_control_dashboard(
        self,
        *,
        account_id: str,
        sender_id: str,
        conversation_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        current = now or utc_now_datetime()
        local_date = current.astimezone(LOCAL_TIMEZONE).date().isoformat()
        route = (
            account_id.strip(),
            sender_id.strip(),
            conversation_id.strip(),
        )
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT
                    COUNT(*) AS total_tasks,
                    COUNT(DISTINCT jobs.source_id) AS total_samples,
                    SUM(CASE
                        WHEN jobs.processing_status = 'queued'
                        THEN 1 ELSE 0 END
                    ) AS queued,
                    SUM(CASE
                        WHEN jobs.processing_status = 'processing'
                         AND jobs.current_stage != 'waiting_review'
                        THEN 1 ELSE 0 END
                    ) AS processing,
                    SUM(CASE
                        WHEN jobs.review_status = 'pending'
                         AND jobs.current_stage = 'waiting_review'
                         AND metric.personal_note_status = 'candidate_ready'
                        THEN 1 ELSE 0 END
                    ) AS waiting_review,
                    SUM(CASE
                        WHEN jobs.processing_status IN ('retry_wait', 'failed')
                          OR metric.personal_note_status = 'failed'
                        THEN 1 ELSE 0 END
                    ) AS failed,
                    SUM(CASE
                        WHEN jobs.projection_status = 'committed'
                        THEN 1 ELSE 0 END
                    ) AS total_notes
                FROM jobs
                LEFT JOIN production_candidate_metrics AS metric
                  ON metric.job_id = jobs.job_id
                WHERE jobs.account_id = ?
                  AND jobs.sender_id = ?
                  AND jobs.conversation_id = ?
                """,
                route,
            ).fetchone()
            today = connection.execute(
                """
                SELECT
                    COUNT(*) AS shared,
                    SUM(CASE
                        WHEN jobs.projection_status = 'committed'
                        THEN 1 ELSE 0 END
                    ) AS notes
                FROM daily_job_sequences AS sequence
                JOIN jobs ON jobs.job_id = sequence.job_id
                WHERE sequence.account_id = ?
                  AND sequence.sender_id = ?
                  AND sequence.conversation_id = ?
                  AND sequence.local_date = ?
                """,
                (*route, local_date),
            ).fetchone()
        return {
            "local_date": local_date,
            "today_shared": int(today["shared"] or 0),
            "queued": int(row["queued"] or 0),
            "processing": int(row["processing"] or 0),
            "waiting_review": int(row["waiting_review"] or 0),
            "failed": int(row["failed"] or 0),
            "today_notes": int(today["notes"] or 0),
            "total_tasks": int(row["total_tasks"] or 0),
            "total_samples": int(row["total_samples"] or 0),
            "total_notes": int(row["total_notes"] or 0),
        }

    def list_route_failed_jobs(
        self,
        *,
        account_id: str,
        sender_id: str,
        conversation_id: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT
                    jobs.job_id,
                    jobs.processing_status,
                    jobs.current_stage,
                    COALESCE(
                        metric.last_error_stage,
                        jobs.last_error_stage,
                        jobs.current_stage
                    ) AS last_error_stage,
                    jobs.last_error_message,
                    sequence.local_date,
                    sequence.daily_sequence
                FROM jobs
                LEFT JOIN production_candidate_metrics AS metric
                  ON metric.job_id = jobs.job_id
                LEFT JOIN daily_job_sequences AS sequence
                  ON sequence.job_id = jobs.job_id
                WHERE jobs.account_id = ?
                  AND jobs.sender_id = ?
                  AND jobs.conversation_id = ?
                  AND (
                      jobs.processing_status IN ('retry_wait', 'failed')
                      OR metric.personal_note_status = 'failed'
                  )
                ORDER BY jobs.updated_at DESC, jobs.job_id DESC
                LIMIT ?
                """,
                (
                    account_id.strip(),
                    sender_id.strip(),
                    conversation_id.strip(),
                    max(1, min(limit, 50)),
                ),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_route_pending_reviews(
        self,
        *,
        account_id: str,
        sender_id: str,
        conversation_id: str,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT
                    jobs.job_id,
                    jobs.source_id,
                    jobs.created_at,
                    jobs.projection_status,
                    metric.personal_note_status,
                    sequence.local_date,
                    sequence.daily_sequence,
                    (
                        SELECT delivery.status
                        FROM review_deliveries AS delivery
                        WHERE delivery.job_id = jobs.job_id
                        ORDER BY delivery.created_at DESC
                        LIMIT 1
                    ) AS delivery_status
                FROM jobs
                JOIN production_candidate_metrics AS metric
                  ON metric.job_id = jobs.job_id
                JOIN review_requests
                  ON review_requests.job_id = jobs.job_id
                 AND review_requests.object_kind = 'source_note'
                 AND review_requests.status = 'pending'
                LEFT JOIN daily_job_sequences AS sequence
                  ON sequence.job_id = jobs.job_id
                WHERE jobs.account_id = ?
                  AND jobs.sender_id = ?
                  AND jobs.conversation_id = ?
                  AND jobs.chat_type = 'direct'
                  AND jobs.current_stage = 'waiting_review'
                  AND jobs.review_status = 'pending'
                  AND jobs.projection_status != 'committed'
                ORDER BY jobs.created_at, jobs.job_id
                LIMIT ?
                """,
                (
                    account_id.strip(),
                    sender_id.strip(),
                    conversation_id.strip(),
                    max(1, min(limit, 100)),
                ),
            ).fetchall()
        return [dict(row) for row in rows]

    def next_route_review_candidate(
        self,
        *,
        account_id: str,
        sender_id: str,
        conversation_id: str,
    ) -> dict[str, Any] | None:
        rows = self.list_route_pending_reviews(
            account_id=account_id,
            sender_id=sender_id,
            conversation_id=conversation_id,
        )
        for row in rows:
            if str(row["personal_note_status"]) == "candidate_ready":
                return row
        return None

    def enqueue(
        self,
        *,
        share_text: str,
        source_url: str,
        canonical_url: str,
        channel_id: str,
        conversation_id: str,
        message_id: str,
        account_id: str = "",
        sender_id: str = "",
        chat_type: str = "unknown",
        identity_quality: str = "local",
        profile: VaultProfile,
        config_hash: str,
        max_attempts: int = 3,
        job_id: str | None = None,
        max_pending_jobs: int | None = None,
        max_pending_reviews: int | None = None,
        capacity_started_at: str | None = None,
    ) -> tuple[str, bool]:
        if max_attempts < 1:
            raise DatabaseError("max_attempts 必须至少为 1")
        if max_pending_jobs is not None and max_pending_jobs < 1:
            raise DatabaseError("max_pending_jobs 必须至少为 1")
        if max_pending_reviews is not None and max_pending_reviews < 1:
            raise DatabaseError("max_pending_reviews 必须至少为 1")
        if capacity_started_at is not None:
            try:
                capacity_start = datetime.fromisoformat(capacity_started_at)
            except ValueError as exc:
                raise DatabaseError(
                    "capacity_started_at 不是有效 ISO 时间"
                ) from exc
            if capacity_start.tzinfo is None:
                raise DatabaseError("capacity_started_at 必须包含时区")
        if chat_type not in {"direct", "group", "unknown"}:
            raise DatabaseError("chat_type 必须是 direct、group 或 unknown")
        if identity_quality not in {"native", "fallback", "local"}:
            raise DatabaseError(
                "identity_quality 必须是 native、fallback 或 local"
            )
        now = utc_now()
        ingest_key = ingest_key_for(
            channel_id=channel_id,
            conversation_id=conversation_id,
            message_id=message_id,
            canonical_url=canonical_url,
        )
        with self.transaction(immediate=True) as connection:
            existing = connection.execute(
                """
                SELECT job_id, current_stage, processing_status
                FROM jobs
                WHERE ingest_key = ?
                """,
                (ingest_key,),
            ).fetchone()
            if existing is not None:
                self._event(
                    connection,
                    job_id=str(existing["job_id"]),
                    event_type="idempotency_hit",
                    stage=str(existing["current_stage"]),
                    status=str(existing["processing_status"]),
                    detail={"ingest_key": ingest_key},
                    created_at=now,
                )
                return str(existing["job_id"]), False

            if max_pending_jobs is not None:
                capacity_clause = (
                    "AND created_at >= ?" if capacity_started_at else ""
                )
                capacity_parameters = (
                    (capacity_started_at,) if capacity_started_at else ()
                )
                runnable_count = int(
                    connection.execute(
                        f"""
                        SELECT COUNT(*)
                        FROM jobs
                        WHERE (
                                processing_status IN ('queued', 'retry_wait')
                                OR (
                                processing_status = 'processing'
                                AND current_stage != 'waiting_review'
                                )
                           )
                          {capacity_clause}
                        """,
                        capacity_parameters,
                    ).fetchone()[0]
                )
                if runnable_count >= max_pending_jobs:
                    raise QueueCapacityError(
                        "当前可运行任务队列已满，请稍后再试。"
                    )
            if max_pending_reviews is not None:
                pending_review_count = int(
                    connection.execute(
                        """
                        SELECT COUNT(*)
                        FROM jobs
                        WHERE processing_status = 'processing'
                          AND current_stage = 'waiting_review'
                          AND review_status = 'pending'
                        """
                    ).fetchone()[0]
                )
                if pending_review_count >= max_pending_reviews:
                    raise ReviewCapacityError(
                        "当前待审核任务已达上限，请先完成或拒绝已有审核。"
                    )

            self._sync_profile(
                connection,
                profile=profile,
                config_hash=config_hash,
                now=now,
            )
            resolved_job_id = job_id or self._next_job_id(connection)
            connection.execute(
                """
                INSERT INTO jobs(
                    job_id,
                    ingest_key,
                    source_fingerprint,
                    share_text,
                    source_url,
                    canonical_url,
                    source_id,
                    channel_id,
                    conversation_id,
                    message_id,
                    account_id,
                    sender_id,
                    chat_type,
                    identity_quality,
                    available_at,
                    max_attempts,
                    target_profile_id,
                    target_root_snapshot,
                    target_config_hash,
                    target_mode,
                    target_projection_policy,
                    target_frozen_at,
                    created_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    resolved_job_id,
                    ingest_key,
                    source_fingerprint(canonical_url),
                    share_text,
                    source_url,
                    canonical_url,
                    source_id_for(canonical_url),
                    channel_id,
                    conversation_id,
                    message_id,
                    account_id,
                    sender_id,
                    chat_type,
                    identity_quality,
                    now,
                    max_attempts,
                    profile.profile_id,
                    str(profile.root),
                    config_hash,
                    profile.mode,
                    stored_projection_policy(profile.projection_policy),
                    now,
                    now,
                    now,
                ),
            )
            daily_sequence = self._assign_daily_sequence(
                connection,
                job_id=resolved_job_id,
                account_id=account_id,
                sender_id=sender_id,
                conversation_id=conversation_id,
                created_at=now,
            )
            self._event(
                connection,
                job_id=resolved_job_id,
                event_type="enqueued",
                stage="accepted",
                status="queued",
                detail={
                    "ingest_key": ingest_key,
                    "daily_sequence": daily_sequence,
                },
                created_at=now,
            )
        return resolved_job_id, True

    @staticmethod
    def _event(
        connection: sqlite3.Connection,
        *,
        job_id: str,
        event_type: str,
        stage: str,
        status: str,
        detail: Mapping[str, Any] | None = None,
        created_at: str | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO job_events(
                job_id, event_type, stage, status, detail_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                event_type,
                stage,
                status,
                json.dumps(detail or {}, ensure_ascii=False, sort_keys=True),
                created_at or utc_now(),
            ),
        )

    @staticmethod
    def _notification_route_available(job: Mapping[str, Any]) -> bool:
        return (
            str(job["channel_id"] or "") == "openclaw-weixin"
            and str(job["chat_type"] or "") == "direct"
            and bool(str(job["account_id"] or "").strip())
            and bool(str(job["sender_id"] or "").strip())
        )

    @staticmethod
    def _sequence_in_transaction(
        connection: sqlite3.Connection,
        job_id: str,
    ) -> sqlite3.Row | None:
        return connection.execute(
            """
            SELECT *
            FROM daily_job_sequences
            WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()

    @staticmethod
    def _enqueue_notification_in_transaction(
        connection: sqlite3.Connection,
        *,
        job: Mapping[str, Any],
        incident_id: str,
        event_kind: str,
        payload_json: str,
        dedupe_key: str,
        now: str,
    ) -> bool:
        if not Database._notification_route_available(job):
            return False
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO notification_outbox(
                notification_id,
                job_id,
                incident_id,
                notification_kind,
                event_kind,
                account_id,
                sender_id,
                conversation_id,
                payload_json,
                dedupe_key,
                status,
                attempt_count,
                next_attempt_at,
                created_at,
                updated_at
            ) VALUES (?, ?, ?, 'text', ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
            """,
            (
                f"NOT-{uuid.uuid4().hex.upper()}",
                str(job["job_id"]),
                incident_id,
                event_kind,
                str(job["account_id"]),
                str(job["sender_id"]),
                str(job["conversation_id"]),
                payload_json,
                dedupe_key,
                now,
                now,
                now,
            ),
        )
        return cursor.rowcount == 1

    def _record_failure_incident_in_transaction(
        self,
        connection: sqlite3.Connection,
        *,
        job: Mapping[str, Any],
        error_kind: str,
        error_stage: str,
        error_message: str,
        retry_delay_seconds: int | None,
        final: bool,
        now: str,
    ) -> str:
        fingerprint = error_fingerprint(
            stage=error_stage,
            error_kind=error_kind,
            message=error_message,
        )
        status_clause = (
            "status IN ('open', 'final')" if final else "status = 'open'"
        )
        existing = connection.execute(
            f"""
            SELECT *
            FROM notification_incidents
            WHERE job_id = ?
              AND stage = ?
              AND error_fingerprint = ?
              AND {status_clause}
            ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END
            LIMIT 1
            """,
            (str(job["job_id"]), error_stage, fingerprint),
        ).fetchone()
        if existing is None:
            incident_id = f"INC-{uuid.uuid4().hex.upper()}"
            connection.execute(
                """
                INSERT INTO notification_incidents(
                    incident_id,
                    job_id,
                    stage,
                    error_fingerprint,
                    severity,
                    status,
                    first_seen_at,
                    last_seen_at,
                    recovered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    incident_id,
                    str(job["job_id"]),
                    sanitize_notification_text(error_stage, maximum=120),
                    fingerprint,
                    "error" if final else "warning",
                    "final" if final else "open",
                    now,
                    now,
                ),
            )
            first_seen = True
        else:
            incident_id = str(existing["incident_id"])
            first_seen = False
            connection.execute(
                """
                UPDATE notification_incidents
                SET severity = ?,
                    status = ?,
                    last_seen_at = ?
                WHERE incident_id = ?
                """,
                (
                    "error" if final else str(existing["severity"]),
                    "final" if final else "open",
                    now,
                    incident_id,
                ),
            )

        sequence = self._sequence_in_transaction(
            connection,
            str(job["job_id"]),
        )
        sequence_mapping = dict(sequence) if sequence is not None else None
        if final:
            payload = final_failure_payload(
                job=job,
                sequence=sequence_mapping,
                stage=error_stage,
            )
            self._enqueue_notification_in_transaction(
                connection,
                job=job,
                incident_id=incident_id,
                event_kind="failure_final",
                payload_json=payload.to_json(),
                dedupe_key=f"{incident_id}:final",
                now=now,
            )
        elif first_seen:
            payload = first_failure_payload(
                job=job,
                sequence=sequence_mapping,
                stage=error_stage,
                retry_delay_seconds=retry_delay_seconds,
            )
            self._enqueue_notification_in_transaction(
                connection,
                job=job,
                incident_id=incident_id,
                event_kind="failure_first",
                payload_json=payload.to_json(),
                dedupe_key=f"{incident_id}:first",
                now=now,
            )
        return incident_id

    def _recover_incidents_in_transaction(
        self,
        connection: sqlite3.Connection,
        *,
        job: Mapping[str, Any],
        recovery_stage: str,
        now: str,
        include_final: bool = False,
    ) -> int:
        status_clause = (
            "status IN ('open', 'final')"
            if include_final
            else "status = 'open'"
        )
        incidents = connection.execute(
            f"""
            SELECT *
            FROM notification_incidents
            WHERE job_id = ?
              AND {status_clause}
            ORDER BY first_seen_at, incident_id
            """,
            (str(job["job_id"]),),
        ).fetchall()
        if not incidents:
            return 0
        sequence = self._sequence_in_transaction(
            connection,
            str(job["job_id"]),
        )
        sequence_mapping = dict(sequence) if sequence is not None else None
        payload = recovery_payload(
            job=job,
            sequence=sequence_mapping,
            stage=recovery_stage,
        )
        recovered = 0
        notification_incident_id: str | None = None
        for incident in incidents:
            incident_status_clause = (
                "status IN ('open', 'final')"
                if include_final
                else "status = 'open'"
            )
            cursor = connection.execute(
                f"""
                UPDATE notification_incidents
                SET status = 'recovered',
                    last_seen_at = ?,
                    recovered_at = ?
                WHERE incident_id = ?
                  AND {incident_status_clause}
                """,
                (now, now, str(incident["incident_id"])),
            )
            if cursor.rowcount != 1:
                continue
            notification_incident_id = str(incident["incident_id"])
            recovered += 1
        if notification_incident_id is not None:
            self._enqueue_notification_in_transaction(
                connection,
                job=job,
                incident_id=notification_incident_id,
                event_kind="failure_recovered",
                payload_json=payload.to_json(),
                dedupe_key=f"{notification_incident_id}:recovered",
                now=now,
            )
        return recovered

    @staticmethod
    def _finalize_open_incidents_in_transaction(
        connection: sqlite3.Connection,
        *,
        job_id: str,
        now: str,
    ) -> int:
        """Close older warning incidents when the job becomes terminal.

        This is deliberately not a recovery: the job did not succeed, so no
        recovered notification is emitted. The terminal failure incident is
        recorded separately after this transition.
        """
        cursor = connection.execute(
            """
            UPDATE notification_incidents
            SET status = 'final',
                severity = 'error',
                last_seen_at = ?
            WHERE job_id = ?
              AND status = 'open'
            """,
            (now, job_id),
        )
        return int(cursor.rowcount)

    def list_notification_outbox(
        self,
        *,
        limit: int = 100,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1_000:
            raise DatabaseError("notification outbox limit 必须是 1 到 1000")
        query = "SELECT * FROM notification_outbox"
        parameters: tuple[Any, ...] = ()
        if status is not None:
            query += " WHERE status = ?"
            parameters = (status,)
        query += " ORDER BY created_at, notification_id LIMIT ?"
        parameters += (limit,)
        with self.connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [dict(row) for row in rows]

    def list_uncertain_notifications(
        self,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List ambiguous deliveries without exposing message payloads."""
        if not 1 <= limit <= 1_000:
            raise DatabaseError("notification uncertain limit 必须是 1 到 1000")
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT
                    notification_id,
                    job_id,
                    incident_id,
                    review_delivery_id,
                    notification_kind,
                    event_kind,
                    account_id,
                    sender_id,
                    conversation_id,
                    status,
                    attempt_count,
                    last_error_code,
                    last_error_summary,
                    manual_retry_of_notification_id,
                    created_at,
                    updated_at
                FROM notification_outbox
                WHERE status = 'delivery_uncertain'
                ORDER BY updated_at, notification_id
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["last_error_code"] = sanitize_notification_text(
                str(item.get("last_error_code") or ""), maximum=120
            )
            item["last_error_summary"] = sanitize_notification_text(
                str(item.get("last_error_summary") or ""), maximum=500
            )
            result.append(item)
        return result

    @staticmethod
    def _notification_semantic_invalid_reason_in_transaction(
        connection: sqlite3.Connection,
        notification: Mapping[str, Any],
    ) -> str | None:
        """Return why an outbox item is no longer true, if applicable.

        Delivery history is retained, but a failure or review prompt must not
        be sent after later job state has superseded its meaning.  Manual
        resends inherit the semantics of their original notification.
        """
        job_id = str(notification["job_id"] or "").strip()
        if not job_id:
            return None
        job = connection.execute(
            """
            SELECT processing_status, review_status, projection_status
            FROM jobs
            WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
        if job is None:
            return "job_missing"

        semantic_notification = notification
        seen: set[str] = set()
        while str(semantic_notification["event_kind"]) == "manual_resend":
            current_id = str(
                semantic_notification["notification_id"] or ""
            )
            original_id = str(
                semantic_notification["manual_retry_of_notification_id"]
                or ""
            ).strip()
            if not original_id or current_id in seen:
                return "manual_resend_origin_invalid"
            seen.add(current_id)
            original = connection.execute(
                """
                SELECT *
                FROM notification_outbox
                WHERE notification_id = ?
                """,
                (original_id,),
            ).fetchone()
            if original is None or str(original["job_id"] or "") != job_id:
                return "manual_resend_origin_invalid"
            semantic_notification = original

        event_kind = str(semantic_notification["event_kind"])
        incident = None
        incident_id = str(
            semantic_notification["incident_id"] or ""
        ).strip()
        if incident_id:
            incident = connection.execute(
                """
                SELECT status
                FROM notification_incidents
                WHERE incident_id = ?
                """,
                (incident_id,),
            ).fetchone()

        processing_status = str(job["processing_status"])
        if event_kind == "failure_first":
            if incident is None or str(incident["status"]) != "open":
                return "failure_incident_not_open"
            if processing_status not in {"processing", "retry_wait"}:
                return "failure_state_superseded"
        elif event_kind == "failure_final":
            if incident is None or str(incident["status"]) != "final":
                return "failure_incident_not_final"
            if processing_status != "failed":
                return "failure_state_superseded"
        elif event_kind == "failure_recovered":
            if incident is None or str(incident["status"]) != "recovered":
                return "recovery_incident_not_recovered"

        notification_kind = str(semantic_notification["notification_kind"])
        if notification_kind == "review_pdf" or event_kind in {
            "review_candidate_ready",
            "review_candidate_resend",
        }:
            if (
                str(job["review_status"]) != "pending"
                or str(job["projection_status"]) == "committed"
            ):
                return "review_state_superseded"
            delivery_id = str(
                notification["review_delivery_id"]
                or semantic_notification["review_delivery_id"]
                or ""
            ).strip()
            if delivery_id:
                delivery = connection.execute(
                    """
                    SELECT status
                    FROM review_deliveries
                    WHERE delivery_id = ?
                    """,
                    (delivery_id,),
                ).fetchone()
                if delivery is None or str(delivery["status"]) in {
                    "failed",
                    "superseded",
                }:
                    return "review_delivery_superseded"
        return None

    def queue_uncertain_notification_resend(
        self,
        *,
        notification_id: str,
        request_id: str,
    ) -> dict[str, Any]:
        """Explicitly queue one ambiguous delivery for idempotent resend."""
        normalized_notification_id = str(notification_id).strip()
        normalized_request_id = str(request_id).strip()
        if not normalized_notification_id:
            raise DatabaseError("notification_id 不能为空")
        if not MANUAL_RESEND_REQUEST_PATTERN.fullmatch(normalized_request_id):
            raise DatabaseError("人工重发 request_id 格式无效")
        dedupe_key = (
            f"manual-resend:{normalized_notification_id}:"
            f"{sha256_text(normalized_request_id)[:24]}"
        )
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            existing = connection.execute(
                "SELECT * FROM notification_outbox WHERE dedupe_key = ?",
                (dedupe_key,),
            ).fetchone()
            if existing is not None:
                return dict(existing)
            original = connection.execute(
                "SELECT * FROM notification_outbox WHERE notification_id = ?",
                (normalized_notification_id,),
            ).fetchone()
            if original is None:
                raise DatabaseError("Notification 不存在")
            if str(original["status"]) != "delivery_uncertain":
                raise DatabaseError(
                    "只有 delivery_uncertain Notification 可以人工重发"
                )
            invalid_reason = (
                self._notification_semantic_invalid_reason_in_transaction(
                    connection,
                    original,
                )
            )
            if invalid_reason is not None:
                raise DatabaseError(
                    "Notification 已被后续任务状态取代，拒绝人工重发"
                )
            new_notification_id = f"NTF-{uuid.uuid4().hex[:20].upper()}"
            connection.execute(
                """
                INSERT INTO notification_outbox(
                    notification_id,
                    job_id,
                    incident_id,
                    review_delivery_id,
                    notification_kind,
                    event_kind,
                    account_id,
                    sender_id,
                    conversation_id,
                    payload_json,
                    dedupe_key,
                    status,
                    attempt_count,
                    next_attempt_at,
                    manual_retry_of_notification_id,
                    created_at,
                    updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, 'manual_resend', ?, ?, ?, ?, ?,
                    'pending', 0, ?, ?, ?, ?
                )
                """,
                (
                    new_notification_id,
                    original["job_id"],
                    original["incident_id"],
                    original["review_delivery_id"],
                    str(original["notification_kind"]),
                    str(original["account_id"]),
                    str(original["sender_id"]),
                    str(original["conversation_id"]),
                    str(original["payload_json"]),
                    dedupe_key,
                    now,
                    normalized_notification_id,
                    now,
                    now,
                ),
            )
            created = connection.execute(
                "SELECT * FROM notification_outbox WHERE notification_id = ?",
                (new_notification_id,),
            ).fetchone()
        return dict(created)

    def next_review_delivery_job(
        self,
        *,
        started_at: str,
        allowed_sender_ids: Sequence[str],
        job_id: str | None = None,
        excluded_job_ids: Sequence[str] = (),
    ) -> dict[str, Any] | None:
        allowed = tuple(
            dict.fromkeys(
                str(sender_id).strip()
                for sender_id in allowed_sender_ids
                if str(sender_id).strip()
            )
        )
        if not allowed:
            raise DatabaseError("审核文件 sender 白名单不能为空")
        try:
            parsed = datetime.fromisoformat(started_at)
        except ValueError as exc:
            raise DatabaseError(
                "review_delivery.started_at 不是有效 ISO 时间"
            ) from exc
        if parsed.tzinfo is None:
            raise DatabaseError(
                "review_delivery.started_at 必须包含时区"
            )
        placeholders = ",".join("?" for _ in allowed)
        clauses = [
            "jobs.chat_type = 'direct'",
            (
                "jobs.current_stage IN "
                "('personal_candidate_ready', 'waiting_review')"
                if job_id is not None
                else "jobs.current_stage = 'personal_candidate_ready'"
            ),
            "jobs.review_status = 'pending'",
            "jobs.sender_id IN (" + placeholders + ")",
            "metric.personal_note_status = 'candidate_ready'",
            "review_requests.status = 'pending'",
        ]
        parameters: list[Any] = [*allowed]
        excluded = tuple(
            dict.fromkeys(
                str(excluded_job_id).strip()
                for excluded_job_id in excluded_job_ids
                if str(excluded_job_id).strip()
            )
        )
        if excluded:
            excluded_placeholders = ",".join("?" for _ in excluded)
            clauses.append(
                f"jobs.job_id NOT IN ({excluded_placeholders})"
            )
            parameters.extend(excluded)
        if job_id is None:
            clauses.insert(0, "jobs.created_at >= ?")
            parameters.insert(0, started_at)
            clauses.append(
                """
                NOT EXISTS (
                    SELECT 1
                    FROM review_deliveries AS active_delivery
                    JOIN jobs AS active_job
                      ON active_job.job_id = active_delivery.job_id
                    JOIN review_requests AS active_review
                      ON active_review.review_id = active_delivery.review_id
                    WHERE active_job.account_id = jobs.account_id
                      AND active_job.sender_id = jobs.sender_id
                      AND active_job.conversation_id = jobs.conversation_id
                      AND active_job.created_at >= ?
                      AND active_delivery.status IN (
                          'planned',
                          'rendered',
                          'queued',
                          'accepted_by_provider',
                          'delivery_uncertain'
                      )
                      AND active_review.status IN ('pending', 'approved')
                      AND active_job.projection_status != 'committed'
                )
                """
            )
            parameters.append(started_at)
        else:
            clauses.append("jobs.job_id = ?")
            parameters.append(job_id)
        with self.connect() as connection:
            row = connection.execute(
                f"""
                SELECT
                    jobs.*,
                    review_requests.review_id AS pending_review_id,
                    sequence.local_date AS local_date,
                    sequence.daily_sequence AS daily_sequence
                FROM jobs
                JOIN production_candidate_metrics AS metric
                  ON metric.job_id = jobs.job_id
                JOIN review_requests
                  ON review_requests.job_id = jobs.job_id
                 AND review_requests.object_kind = 'source_note'
                JOIN daily_job_sequences AS sequence
                  ON sequence.job_id = jobs.job_id
                WHERE {' AND '.join(clauses)}
                ORDER BY
                    jobs.created_at,
                    jobs.job_id,
                    review_requests.created_at DESC
                LIMIT 1
                """,
                tuple(parameters),
            ).fetchone()
        return dict(row) if row is not None else None

    def active_review_delivery(
        self,
        *,
        started_at: str,
        account_id: str,
        sender_id: str,
        conversation_id: str,
        job_id: str | None = None,
    ) -> dict[str, Any] | None:
        try:
            parsed = datetime.fromisoformat(started_at)
        except ValueError as exc:
            raise DatabaseError(
                "review_delivery.started_at 不是有效 ISO 时间"
            ) from exc
        if parsed.tzinfo is None:
            raise DatabaseError(
                "review_delivery.started_at 必须包含时区"
            )
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT
                    delivery.*,
                    jobs.account_id AS route_account_id,
                    jobs.sender_id AS route_sender_id,
                    jobs.conversation_id AS route_conversation_id,
                    jobs.projection_status AS job_projection_status,
                    jobs.review_status AS job_review_status,
                    review_requests.status AS request_status
                FROM review_deliveries AS delivery
                JOIN jobs ON jobs.job_id = delivery.job_id
                JOIN review_requests
                  ON review_requests.review_id = delivery.review_id
                WHERE jobs.account_id = ?
                  AND jobs.sender_id = ?
                  AND jobs.conversation_id = ?
                  AND delivery.created_at >= ?
                  AND delivery.status IN (
                      'accepted_by_provider',
                      'delivery_uncertain'
                  )
                  AND review_requests.status IN ('pending', 'approved')
                  AND jobs.projection_status != 'committed'
                  AND (? IS NULL OR jobs.job_id = ?)
                ORDER BY delivery.created_at, delivery.delivery_id
                LIMIT 2
                """,
                (
                    account_id,
                    sender_id,
                    conversation_id,
                    started_at,
                    job_id,
                    job_id,
                ),
            ).fetchall()
        if len(rows) > 1:
            raise DatabaseError(
                "当前会话存在多个活动审核 PDF，拒绝模糊确认"
            )
        return dict(rows[0]) if rows else None

    def begin_review_command(
        self,
        *,
        message_id: str,
        action: str,
        account_id: str,
        sender_id: str,
        conversation_id: str,
        delivery: Mapping[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        if action not in {"approve", "reject", "resend"}:
            raise DatabaseError(f"微信审核动作无效：{action}")
        normalized_message_id = message_id.strip()
        if not normalized_message_id:
            raise DatabaseError("微信审核消息 ID 不能为空")
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            existing = connection.execute(
                "SELECT * FROM review_commands WHERE message_id = ?",
                (normalized_message_id,),
            ).fetchone()
            if existing is not None:
                return dict(existing), False
            command_id = f"RCM-{uuid.uuid4().hex[:20].upper()}"
            connection.execute(
                """
                INSERT INTO review_commands(
                    command_id,
                    message_id,
                    action,
                    account_id,
                    sender_id,
                    conversation_id,
                    delivery_id,
                    job_id,
                    review_id,
                    candidate_sha256,
                    status,
                    created_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'processing', ?, ?)
                """,
                (
                    command_id,
                    normalized_message_id,
                    action,
                    account_id,
                    sender_id,
                    conversation_id,
                    str(delivery["delivery_id"]),
                    str(delivery["job_id"]),
                    str(delivery["review_id"]),
                    str(delivery["candidate_sha256"]),
                    now,
                    now,
                ),
            )
            created = connection.execute(
                "SELECT * FROM review_commands WHERE command_id = ?",
                (command_id,),
            ).fetchone()
        return dict(created), True

    def get_review_command_by_message(
        self,
        message_id: str,
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM review_commands WHERE message_id = ?",
                (message_id.strip(),),
            ).fetchone()
        return dict(row) if row is not None else None

    def finish_review_command(
        self,
        *,
        command_id: str,
        status: str,
        response: Mapping[str, Any],
        error_summary: str | None = None,
    ) -> dict[str, Any]:
        if status not in {"completed", "failed"}:
            raise DatabaseError(f"微信审核命令完成状态无效：{status}")
        response_json = json.dumps(
            dict(response),
            ensure_ascii=False,
            sort_keys=True,
        )
        clean_error = (
            sanitize_notification_text(error_summary, maximum=500)
            if error_summary
            else None
        )
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            cursor = connection.execute(
                """
                UPDATE review_commands
                SET status = ?,
                    response_json = ?,
                    error_summary = ?,
                    updated_at = ?,
                    completed_at = ?
                WHERE command_id = ?
                """,
                (
                    status,
                    response_json,
                    clean_error,
                    now,
                    now,
                    command_id,
                ),
            )
            if cursor.rowcount != 1:
                raise DatabaseError("微信审核命令记录不存在")
            updated = connection.execute(
                "SELECT * FROM review_commands WHERE command_id = ?",
                (command_id,),
            ).fetchone()
        return dict(updated)

    def queue_review_pdf_resend(
        self,
        *,
        delivery_id: str,
        message_id: str,
        caption: str,
    ) -> dict[str, Any]:
        clean_caption = sanitize_notification_text(caption, maximum=500)
        if not clean_caption:
            raise DatabaseError("PDF 重发说明不能为空")
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            delivery = connection.execute(
                "SELECT * FROM review_deliveries WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            if delivery is None:
                raise DatabaseError("审核 PDF 交付记录不存在")
            if str(delivery["status"]) not in {
                "accepted_by_provider",
                "delivery_uncertain",
            }:
                raise DatabaseError("当前审核 PDF 不允许重发")
            original = connection.execute(
                """
                SELECT *
                FROM notification_outbox
                WHERE review_delivery_id = ?
                  AND notification_kind = 'review_pdf'
                ORDER BY created_at
                LIMIT 1
                """,
                (delivery_id,),
            ).fetchone()
            if original is None:
                raise DatabaseError("审核 PDF 缺少原始 Outbox 记录")
            payload = json.loads(str(original["payload_json"]))
            payload["caption"] = clean_caption
            notification_id = f"NTF-{uuid.uuid4().hex[:20].upper()}"
            connection.execute(
                """
                INSERT INTO notification_outbox(
                    notification_id,
                    job_id,
                    incident_id,
                    review_delivery_id,
                    notification_kind,
                    event_kind,
                    account_id,
                    sender_id,
                    conversation_id,
                    payload_json,
                    dedupe_key,
                    status,
                    attempt_count,
                    next_attempt_at,
                    created_at,
                    updated_at
                ) VALUES (
                    ?, ?, NULL, ?, 'review_pdf', 'review_candidate_resend',
                    ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?
                )
                """,
                (
                    notification_id,
                    str(delivery["job_id"]),
                    delivery_id,
                    str(original["account_id"]),
                    str(original["sender_id"]),
                    str(original["conversation_id"]),
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    f"review-pdf-resend:{delivery_id}:{message_id}",
                    now,
                    now,
                    now,
                ),
            )
            result = connection.execute(
                """
                SELECT *
                FROM notification_outbox
                WHERE notification_id = ?
                """,
                (notification_id,),
            ).fetchone()
        return dict(result)

    def get_review_delivery(
        self,
        delivery_id: str,
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM review_deliveries WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_review_deliveries(
        self,
        *,
        job_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1_000:
            raise DatabaseError("review delivery limit 必须是 1 到 1000")
        query = "SELECT * FROM review_deliveries"
        parameters: list[Any] = []
        if job_id is not None:
            query += " WHERE job_id = ?"
            parameters.append(job_id)
        query += " ORDER BY created_at, delivery_id LIMIT ?"
        parameters.append(limit)
        with self.connect() as connection:
            rows = connection.execute(query, tuple(parameters)).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _review_relative_path(value: str, *, field: str) -> str:
        normalized = str(value).strip().replace("\\", "/")
        path = Path(normalized)
        if (
            not normalized
            or path.is_absolute()
            or ".." in path.parts
            or normalized.startswith("/")
        ):
            raise DatabaseError(f"{field} 必须是安全相对路径")
        return normalized

    def plan_review_delivery(
        self,
        *,
        job_id: str,
        review_id: str,
        source_id: str,
        candidate_sha256: str,
        renderer_version: str,
        markdown_relative_path: str,
        pdf_relative_path: str,
        filename: str,
    ) -> dict[str, Any]:
        candidate_hash = candidate_sha256.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", candidate_hash):
            raise DatabaseError("Personal 候选 SHA-256 无效")
        renderer = renderer_version.strip()
        if not renderer or len(renderer) > 120:
            raise DatabaseError("PDF renderer_version 无效")
        markdown_relative = self._review_relative_path(
            markdown_relative_path,
            field="markdown_relative_path",
        )
        pdf_relative = self._review_relative_path(
            pdf_relative_path,
            field="pdf_relative_path",
        )
        safe_filename = filename.strip()
        if (
            not safe_filename
            or Path(safe_filename).name != safe_filename
            or not safe_filename.lower().endswith(".pdf")
        ):
            raise DatabaseError("PDF filename 无效")
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            existing = connection.execute(
                """
                SELECT *
                FROM review_deliveries
                WHERE candidate_sha256 = ?
                  AND renderer_version = ?
                """,
                (candidate_hash, renderer),
            ).fetchone()
            if existing is not None:
                expected = {
                    "job_id": job_id,
                    "review_id": review_id,
                    "source_id": source_id,
                    "markdown_relative_path": markdown_relative,
                    "pdf_relative_path": pdf_relative,
                    "filename": safe_filename,
                }
                for field, value in expected.items():
                    if str(existing[field]) != str(value):
                        raise DatabaseError(
                            f"审核文件幂等记录冲突：{field}"
                        )
                return dict(existing)
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            review = connection.execute(
                """
                SELECT *
                FROM review_requests
                WHERE review_id = ?
                  AND job_id = ?
                """,
                (review_id, job_id),
            ).fetchone()
            if job is None or review is None:
                raise DatabaseError("审核文件对应任务或审核请求不存在")
            if (
                str(job["chat_type"]) != "direct"
                or str(job["current_stage"]) != "personal_candidate_ready"
                or str(job["review_status"]) != "pending"
                or str(review["status"]) != "pending"
                or str(job["source_id"]) != source_id
            ):
                raise DatabaseError("任务不满足审核文件交付门禁")
            superseded = connection.execute(
                """
                SELECT delivery_id
                FROM review_deliveries
                WHERE job_id = ?
                  AND status NOT IN ('superseded', 'accepted_by_provider')
                """,
                (job_id,),
            ).fetchall()
            for row in superseded:
                old_delivery_id = str(row["delivery_id"])
                connection.execute(
                    """
                    UPDATE review_deliveries
                    SET status = 'superseded', updated_at = ?
                    WHERE delivery_id = ?
                    """,
                    (now, old_delivery_id),
                )
                connection.execute(
                    """
                    UPDATE notification_outbox
                    SET status = 'cancelled',
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        updated_at = ?
                    WHERE review_delivery_id = ?
                      AND status IN ('pending', 'retry_wait')
                    """,
                    (now, old_delivery_id),
                )
            delivery_id = f"RDL-{uuid.uuid4().hex[:20].upper()}"
            connection.execute(
                """
                INSERT INTO review_deliveries(
                    delivery_id,
                    job_id,
                    review_id,
                    source_id,
                    candidate_sha256,
                    renderer_version,
                    markdown_relative_path,
                    pdf_relative_path,
                    filename,
                    status,
                    created_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'planned', ?, ?)
                """,
                (
                    delivery_id,
                    job_id,
                    review_id,
                    source_id,
                    candidate_hash,
                    renderer,
                    markdown_relative,
                    pdf_relative,
                    safe_filename,
                    now,
                    now,
                ),
            )
            result = connection.execute(
                "SELECT * FROM review_deliveries WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
        return dict(result)

    def find_published_candidate(
        self,
        *,
        job_id: str,
        source_id: str,
        candidate_sha256: str,
    ) -> dict[str, Any] | None:
        candidate_hash = candidate_sha256.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", candidate_hash):
            raise DatabaseError("Personal 候选 SHA-256 无效")
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT
                    publications.*,
                    jobs.source_id AS published_source_id,
                    jobs.job_id AS published_job_id
                FROM publications
                JOIN jobs ON jobs.job_id = publications.job_id
                WHERE publications.content_sha256 = ?
                  AND jobs.source_id = ?
                  AND publications.job_id != ?
                ORDER BY publications.committed_at, publications.publication_id
                LIMIT 1
                """,
                (candidate_hash, source_id, job_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def reuse_published_candidate(
        self,
        *,
        job_id: str,
        source_id: str,
        candidate_sha256: str,
    ) -> dict[str, Any]:
        candidate_hash = candidate_sha256.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", candidate_hash):
            raise DatabaseError("Personal 候选 SHA-256 无效")
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            publication = connection.execute(
                """
                SELECT
                    publications.*,
                    jobs.source_id AS published_source_id,
                    jobs.job_id AS published_job_id
                FROM publications
                JOIN jobs ON jobs.job_id = publications.job_id
                WHERE publications.content_sha256 = ?
                  AND jobs.source_id = ?
                  AND publications.job_id != ?
                ORDER BY publications.committed_at, publications.publication_id
                LIMIT 1
                """,
                (candidate_hash, source_id, job_id),
            ).fetchone()
            if publication is None:
                raise DatabaseError("没有可复用的已发布 Personal 候选")
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            if (
                str(job["source_id"]) != source_id
                or str(job["current_stage"]) != "waiting_review"
                or str(job["review_status"]) != "pending"
                or str(job["projection_status"]) == "committed"
            ):
                raise DatabaseError("任务不满足已发布候选复用门禁")

            connection.execute(
                """
                UPDATE review_requests
                SET status = 'expired',
                    reviewer_id = 'system:duplicate-publication',
                    decision_note = ?,
                    resolved_at = ?,
                    updated_at = ?
                WHERE job_id = ?
                  AND status = 'pending'
                """,
                (
                    "同一来源与候选 SHA 已由历史任务审核并写入知识库，"
                    "当前任务复用既有发布结果。",
                    now,
                    now,
                    job_id,
                ),
            )
            connection.execute(
                """
                UPDATE review_deliveries
                SET status = 'superseded',
                    updated_at = ?
                WHERE job_id = ?
                  AND status IN ('planned', 'rendered', 'queued')
                """,
                (now, job_id),
            )
            connection.execute(
                """
                UPDATE notification_outbox
                SET status = 'cancelled',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE review_delivery_id IN (
                    SELECT delivery_id
                    FROM review_deliveries
                    WHERE job_id = ?
                      AND status = 'superseded'
                )
                  AND status IN ('pending', 'retry_wait')
                """,
                (now, job_id),
            )
            connection.execute(
                """
                UPDATE jobs
                SET processing_status = 'completed',
                    current_stage = 'duplicate_publication_reused',
                    review_status = 'expired',
                    projection_status = 'committed',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_error_kind = NULL,
                    last_error_stage = NULL,
                    last_error_message = NULL,
                    updated_at = ?
                WHERE job_id = ?
                """,
                (now, job_id),
            )
            metric = connection.execute(
                """
                SELECT *
                FROM production_candidate_metrics
                WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
            if metric is not None:
                connection.execute(
                    """
                    UPDATE production_candidate_metrics
                    SET personal_note_status = 'candidate_ready',
                        human_review_result = 'duplicate_reused',
                        vault_projection_result = 'committed',
                        last_error_stage = NULL,
                        last_error_message = NULL,
                        updated_at = ?
                    WHERE job_id = ?
                    """,
                    (now, job_id),
                )
            self._event(
                connection,
                job_id=job_id,
                event_type="duplicate_publication_reused",
                stage="duplicate_publication_reused",
                status="completed",
                detail={
                    "candidate_sha256": candidate_hash,
                    "published_job_id": str(publication["published_job_id"]),
                    "publication_id": str(publication["publication_id"]),
                    "target_relative_path": str(
                        publication["target_relative_path"]
                    ),
                },
                created_at=now,
            )
            self._close_runtime_heartbeat_in_transaction(
                connection,
                job_id=job_id,
                now=now,
            )
            updated_job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            self._recover_incidents_in_transaction(
                connection,
                job=updated_job,
                recovery_stage="已复用同一候选的既有知识笔记",
                now=now,
                include_final=True,
            )
        return dict(publication)

    def queue_rendered_review_delivery(
        self,
        *,
        delivery_id: str,
        pdf_sha256: str,
        caption: str,
    ) -> dict[str, Any]:
        pdf_hash = pdf_sha256.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", pdf_hash):
            raise DatabaseError("PDF SHA-256 无效")
        clean_caption = sanitize_notification_text(caption, maximum=500)
        if not clean_caption:
            raise DatabaseError("PDF 微信说明不能为空")
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            delivery = connection.execute(
                """
                SELECT *
                FROM review_deliveries
                WHERE delivery_id = ?
                """,
                (delivery_id,),
            ).fetchone()
            if delivery is None:
                raise DatabaseError("审核文件交付记录不存在")
            if str(delivery["status"]) in {
                "queued",
                "accepted_by_provider",
                "delivery_uncertain",
            }:
                existing = connection.execute(
                    """
                    SELECT *
                    FROM notification_outbox
                    WHERE review_delivery_id = ?
                    """,
                    (delivery_id,),
                ).fetchone()
                if existing is None:
                    raise DatabaseError("审核文件已排队但 Outbox 缺失")
                return dict(existing)
            if str(delivery["status"]) not in {"planned", "rendered"}:
                raise DatabaseError(
                    f"审核文件状态不可排队：{delivery['status']}"
                )
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (str(delivery["job_id"]),),
            ).fetchone()
            review = connection.execute(
                "SELECT * FROM review_requests WHERE review_id = ?",
                (str(delivery["review_id"]),),
            ).fetchone()
            metric = connection.execute(
                """
                SELECT personal_note_status
                FROM production_candidate_metrics
                WHERE job_id = ?
                """,
                (str(delivery["job_id"]),),
            ).fetchone()
            if (
                job is None
                or review is None
                or str(job["review_status"]) != "pending"
                or str(review["status"]) != "pending"
            ):
                raise DatabaseError("审核状态已变化，拒绝发送旧 PDF")
            if (
                str(job["current_stage"]) != "personal_candidate_ready"
                or metric is None
                or str(metric["personal_note_status"]) != "candidate_ready"
            ):
                raise DatabaseError(
                    "Personal 候选状态已变化，拒绝进入 waiting_review"
                )
            notification_id = f"NTF-{uuid.uuid4().hex[:20].upper()}"
            payload = json.dumps(
                {
                    "artifact_relative_path": str(
                        delivery["pdf_relative_path"]
                    ),
                    "caption": clean_caption,
                    "candidate_sha256": str(
                        delivery["candidate_sha256"]
                    ),
                    "filename": str(delivery["filename"]),
                    "pdf_sha256": pdf_hash,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            connection.execute(
                """
                UPDATE review_deliveries
                SET pdf_sha256 = ?,
                    status = 'rendered',
                    updated_at = ?
                WHERE delivery_id = ?
                """,
                (pdf_hash, now, delivery_id),
            )
            connection.execute(
                """
                INSERT INTO notification_outbox(
                    notification_id,
                    job_id,
                    incident_id,
                    review_delivery_id,
                    notification_kind,
                    event_kind,
                    account_id,
                    sender_id,
                    conversation_id,
                    payload_json,
                    dedupe_key,
                    status,
                    attempt_count,
                    next_attempt_at,
                    created_at,
                    updated_at
                ) VALUES (
                    ?, ?, NULL, ?, 'review_pdf', 'review_candidate_ready',
                    ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?
                )
                """,
                (
                    notification_id,
                    str(job["job_id"]),
                    delivery_id,
                    str(job["account_id"]),
                    str(job["sender_id"]),
                    str(job["conversation_id"]),
                    payload,
                    (
                        "review-pdf:"
                        + str(delivery["candidate_sha256"])
                        + ":"
                        + str(delivery["renderer_version"])
                    ),
                    now,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE review_deliveries
                SET status = 'queued', updated_at = ?
                WHERE delivery_id = ?
                """,
                (now, delivery_id),
            )
            connection.execute(
                """
                UPDATE jobs
                SET current_stage = 'waiting_review',
                    review_status = 'pending',
                    updated_at = ?
                WHERE job_id = ?
                """,
                (now, str(job["job_id"])),
            )
            self._event(
                connection,
                job_id=str(job["job_id"]),
                event_type="waiting_review",
                stage="waiting_review",
                status="pending",
                detail={
                    "delivery_id": delivery_id,
                    "candidate_sha256": str(delivery["candidate_sha256"]),
                    "pdf_sha256": pdf_hash,
                },
                created_at=now,
            )
            outbox = connection.execute(
                """
                SELECT *
                FROM notification_outbox
                WHERE notification_id = ?
                """,
                (notification_id,),
            ).fetchone()
        return dict(outbox)

    def claim_next_notification(
        self,
        *,
        worker_id: str,
        allowed_sender_ids: Sequence[str],
        notification_kinds: Sequence[str] = ("text",),
        lease_seconds: int = 60,
    ) -> dict[str, Any] | None:
        normalized_worker = worker_id.strip()
        allowed = tuple(
            sender.strip() for sender in allowed_sender_ids if sender.strip()
        )
        if not normalized_worker:
            raise DatabaseError("notification worker_id 不能为空")
        if not allowed:
            raise DatabaseError("notification sender 白名单为空")
        if lease_seconds < 3:
            raise DatabaseError("notification lease_seconds 必须至少为 3")
        kinds = tuple(
            dict.fromkeys(str(kind).strip() for kind in notification_kinds)
        )
        if not kinds or any(
            kind not in {"text", "review_pdf"} for kind in kinds
        ):
            raise DatabaseError("notification kind 白名单无效")
        now = utc_now_datetime()
        now_text = now.isoformat()
        expires = (now + timedelta(seconds=lease_seconds)).isoformat()
        with self.transaction(immediate=True) as connection:
            connection.execute(
                """
                UPDATE notification_outbox
                SET status = 'delivery_uncertain',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    next_attempt_at = ?,
                    last_error_code = 'delivery_lease_expired',
                    last_error_summary = 'Delivery result is unknown after lease expiry',
                    updated_at = ?
                WHERE status = 'leased'
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= ?
                """,
                (now_text, now_text, now_text),
            )
            connection.execute(
                """
                UPDATE review_deliveries
                SET status = 'delivery_uncertain',
                    updated_at = ?
                WHERE delivery_id IN (
                    SELECT review_delivery_id
                    FROM notification_outbox
                    WHERE status = 'delivery_uncertain'
                      AND review_delivery_id IS NOT NULL
                )
                  AND status = 'queued'
                """,
                (now_text,),
            )
            placeholders = ",".join("?" for _ in allowed)
            kind_placeholders = ",".join("?" for _ in kinds)
            candidates = connection.execute(
                f"""
                SELECT *
                FROM notification_outbox
                WHERE notification_kind IN ({kind_placeholders})
                  AND status IN ('pending', 'retry_wait')
                  AND sender_id IN ({placeholders})
                ORDER BY next_attempt_at, created_at, notification_id
                """,
                (*kinds, *allowed),
            ).fetchall()
            for candidate in candidates:
                invalid_reason = (
                    self._notification_semantic_invalid_reason_in_transaction(
                        connection,
                        candidate,
                    )
                )
                if invalid_reason is None:
                    continue
                connection.execute(
                    """
                    UPDATE notification_outbox
                    SET status = 'cancelled',
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        last_error_code = 'superseded_job_state',
                        last_error_summary = ?,
                        updated_at = ?
                    WHERE notification_id = ?
                      AND status IN ('pending', 'retry_wait')
                    """,
                    (
                        "Notification superseded by current job state: "
                        + invalid_reason,
                        now_text,
                        str(candidate["notification_id"]),
                    ),
                )
            row = connection.execute(
                f"""
                SELECT *
                FROM notification_outbox
                WHERE notification_kind IN ({kind_placeholders})
                  AND status IN ('pending', 'retry_wait')
                  AND next_attempt_at <= ?
                  AND sender_id IN ({placeholders})
                ORDER BY next_attempt_at, created_at, notification_id
                LIMIT 1
                """,
                (*kinds, now_text, *allowed),
            ).fetchone()
            if row is None:
                return None
            cursor = connection.execute(
                """
                UPDATE notification_outbox
                SET status = 'leased',
                    attempt_count = attempt_count + 1,
                    lease_owner = ?,
                    lease_expires_at = ?,
                    updated_at = ?
                WHERE notification_id = ?
                  AND status IN ('pending', 'retry_wait')
                """,
                (
                    normalized_worker,
                    expires,
                    now_text,
                    str(row["notification_id"]),
                ),
            )
            if cursor.rowcount != 1:
                return None
            claimed = connection.execute(
                """
                SELECT *
                FROM notification_outbox
                WHERE notification_id = ?
                """,
                (str(row["notification_id"]),),
            ).fetchone()
        return dict(claimed) if claimed is not None else None

    def mark_notification_accepted(
        self,
        *,
        notification_id: str,
        worker_id: str,
        provider_message_id: str | None,
    ) -> None:
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            cursor = connection.execute(
                """
                UPDATE notification_outbox
                SET status = 'accepted_by_provider',
                    provider_message_id = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_error_code = NULL,
                    last_error_summary = NULL,
                    accepted_at = ?,
                    updated_at = ?
                WHERE notification_id = ?
                  AND status = 'leased'
                  AND lease_owner = ?
                """,
                (
                    provider_message_id,
                    now,
                    now,
                    notification_id,
                    worker_id,
                ),
            )
            if cursor.rowcount != 1:
                raise DatabaseError("Notification 投递租约不匹配")
            connection.execute(
                """
                UPDATE review_deliveries
                SET status = 'accepted_by_provider',
                    updated_at = ?
                WHERE delivery_id = (
                    SELECT review_delivery_id
                    FROM notification_outbox
                    WHERE notification_id = ?
                )
                """,
                (now, notification_id),
            )

    def mark_notification_failed(
        self,
        *,
        notification_id: str,
        worker_id: str,
        error_code: str,
        error_summary: str,
        ambiguous: bool,
        retry_delays_seconds: Sequence[int],
        max_attempts: int,
    ) -> str:
        if max_attempts < 1:
            raise DatabaseError("notification max_attempts 必须至少为 1")
        delays = tuple(int(value) for value in retry_delays_seconds)
        if not delays or any(value < 1 for value in delays):
            raise DatabaseError("notification retry delays 必须是正整数")
        now = utc_now_datetime()
        with self.transaction(immediate=True) as connection:
            row = connection.execute(
                """
                SELECT *
                FROM notification_outbox
                WHERE notification_id = ?
                  AND status = 'leased'
                  AND lease_owner = ?
                """,
                (notification_id, worker_id),
            ).fetchone()
            if row is None:
                raise DatabaseError("Notification 投递租约不匹配")
            attempt_count = int(row["attempt_count"])
            if ambiguous:
                status = "delivery_uncertain"
                next_attempt_at = now.isoformat()
            elif attempt_count >= max_attempts:
                status = "final_failed"
                next_attempt_at = now.isoformat()
            else:
                status = "retry_wait"
                delay = delays[min(attempt_count - 1, len(delays) - 1)]
                next_attempt_at = (
                    now + timedelta(seconds=delay)
                ).isoformat()
            connection.execute(
                """
                UPDATE notification_outbox
                SET status = ?,
                    next_attempt_at = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_error_code = ?,
                    last_error_summary = ?,
                    updated_at = ?
                WHERE notification_id = ?
                """,
                (
                    status,
                    next_attempt_at,
                    sanitize_notification_text(error_code, maximum=120),
                    sanitize_notification_text(error_summary, maximum=500),
                    now.isoformat(),
                    notification_id,
                ),
            )
            delivery_status = {
                "delivery_uncertain": "delivery_uncertain",
                "final_failed": "failed",
            }.get(status)
            if delivery_status is not None:
                connection.execute(
                    """
                    UPDATE review_deliveries
                    SET status = ?, updated_at = ?
                    WHERE delivery_id = ?
                    """,
                    (
                        delivery_status,
                        now.isoformat(),
                        row["review_delivery_id"],
                    ),
                )
        return status

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_jobs(
        self,
        *,
        limit: int = 50,
        processing_status: str | None = None,
    ) -> list[dict[str, Any]]:
        with self.connect() as connection:
            if processing_status:
                rows = connection.execute(
                    """
                    SELECT *
                    FROM jobs
                    WHERE processing_status = ?
                    ORDER BY created_at DESC, job_id DESC
                    LIMIT ?
                    """,
                    (processing_status, max(1, min(limit, 500))),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT *
                    FROM jobs
                    ORDER BY created_at DESC, job_id DESC
                    LIMIT ?
                    """,
                    (max(1, min(limit, 500)),),
                ).fetchall()
        return [dict(row) for row in rows]

    def next_production_candidate_job(
        self,
        *,
        started_at: str,
        allowed_sender_ids: Sequence[str],
    ) -> dict[str, Any] | None:
        allowed = tuple(
            dict.fromkeys(
                str(sender_id).strip()
                for sender_id in allowed_sender_ids
                if str(sender_id).strip()
            )
        )
        if not allowed:
            raise DatabaseError("生产候选 Worker 的 sender 白名单不能为空")
        try:
            parsed = datetime.fromisoformat(started_at)
        except ValueError as exc:
            raise DatabaseError("生产候选 started_at 不是有效 ISO 时间") from exc
        if parsed.tzinfo is None:
            raise DatabaseError("生产候选 started_at 必须包含时区")
        now = utc_now()
        placeholders = ",".join("?" for _ in allowed)
        with self.connect() as connection:
            row = connection.execute(
                f"""
                SELECT jobs.*
                FROM jobs
                WHERE jobs.created_at >= ?
                  AND jobs.processing_status IN ('queued', 'retry_wait')
                  AND jobs.current_stage != 'waiting_review'
                  AND jobs.chat_type = 'direct'
                  AND jobs.sender_id IN ({placeholders})
                  AND jobs.available_at <= ?
                  AND jobs.attempt_count < jobs.max_attempts
                  AND NOT EXISTS (
                      SELECT 1
                      FROM gray_release_authorizations AS authorization
                      JOIN gray_releases AS release
                        ON release.release_id = authorization.release_id
                      WHERE authorization.job_id = jobs.job_id
                        AND authorization.status IN ('authorized', 'claimed')
                        AND release.status = 'active'
                        AND release.expires_at > ?
                        AND release.purpose != ?
                  )
                ORDER BY
                    CASE
                        WHEN EXISTS (
                            SELECT 1
                            FROM production_candidate_metrics AS metric
                            WHERE metric.job_id = jobs.job_id
                        ) THEN 0
                        ELSE 1
                    END,
                    CASE jobs.processing_status
                        WHEN 'retry_wait' THEN 0
                        ELSE 1
                    END,
                    jobs.created_at,
                    jobs.job_id
                LIMIT 1
                """,
                (
                    started_at,
                    *allowed,
                    now,
                    now,
                    KNOWLEDGE_ANCHOR_LIVE_GRAY_PURPOSE,
                ),
            ).fetchone()
        return dict(row) if row else None

    def count_production_candidate_metrics(self) -> int:
        with self.connect() as connection:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM production_candidate_metrics"
                ).fetchone()[0]
            )

    def get_production_candidate_metric(
        self,
        job_id: str,
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM production_candidate_metrics
                WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
        return dict(row) if row else None

    def request_personal_candidate_retry(
        self,
        *,
        account_id: str,
        sender_id: str,
        conversation_id: str,
        message_id: str,
        job_id: str | None = None,
        daily_sequence: int | None = None,
    ) -> dict[str, Any]:
        route = tuple(
            str(value).strip()
            for value in (account_id, sender_id, conversation_id)
        )
        if any(not value for value in route):
            raise DatabaseError("Personal 候选重试路由不能为空")
        normalized_message_id = message_id.strip()
        if not normalized_message_id:
            raise DatabaseError("Personal 候选重试消息标识不能为空")
        normalized_job_id = str(job_id or "").strip().upper()
        if bool(normalized_job_id) == (daily_sequence is not None):
            raise DatabaseError("Personal 候选重试必须指定一种任务定位方式")
        if daily_sequence is not None and daily_sequence < 1:
            raise DatabaseError("当天任务序号必须大于 0")

        now = utc_now()
        local_date = (
            datetime.fromisoformat(now)
            .astimezone(LOCAL_TIMEZONE)
            .date()
            .isoformat()
        )
        with self.transaction(immediate=True) as connection:
            prior_events = connection.execute(
                """
                SELECT event.job_id, event.detail_json
                FROM job_events AS event
                JOIN jobs ON jobs.job_id = event.job_id
                WHERE event.event_type = 'personal_candidate_retry_requested'
                  AND jobs.account_id = ?
                  AND jobs.sender_id = ?
                  AND jobs.conversation_id = ?
                ORDER BY event.event_id DESC
                """,
                route,
            ).fetchall()
            for event in prior_events:
                try:
                    detail = json.loads(str(event["detail_json"]))
                except json.JSONDecodeError:
                    continue
                if detail.get("message_id") == normalized_message_id:
                    sequence = self._sequence_in_transaction(
                        connection,
                        str(event["job_id"]),
                    )
                    return {
                        "status": "scheduled",
                        "job_id": str(event["job_id"]),
                        "local_date": (
                            str(sequence["local_date"])
                            if sequence is not None
                            else None
                        ),
                        "daily_sequence": (
                            int(sequence["daily_sequence"])
                            if sequence is not None
                            else None
                        ),
                    }

            clauses = [
                "jobs.account_id = ?",
                "jobs.sender_id = ?",
                "jobs.conversation_id = ?",
                "jobs.chat_type = 'direct'",
            ]
            parameters: list[Any] = [*route]
            if normalized_job_id:
                clauses.append("jobs.job_id = ?")
                parameters.append(normalized_job_id)
            else:
                clauses.extend(
                    [
                        "sequence.local_date = ?",
                        "sequence.daily_sequence = ?",
                    ]
                )
                parameters.extend([local_date, daily_sequence])
            row = connection.execute(
                f"""
                SELECT
                    jobs.job_id,
                    jobs.processing_status,
                    jobs.current_stage,
                    jobs.analysis_status,
                    jobs.review_status,
                    jobs.projection_status,
                    metric.personal_note_status,
                    sequence.local_date,
                    sequence.daily_sequence
                FROM jobs
                JOIN production_candidate_metrics AS metric
                  ON metric.job_id = jobs.job_id
                LEFT JOIN daily_job_sequences AS sequence
                  ON sequence.job_id = jobs.job_id
                WHERE {' AND '.join(clauses)}
                LIMIT 1
                """,
                tuple(parameters),
            ).fetchone()
            if row is None:
                return {"status": "not_found"}

            result = {
                "job_id": str(row["job_id"]),
                "local_date": (
                    str(row["local_date"])
                    if row["local_date"] is not None
                    else None
                ),
                "daily_sequence": (
                    int(row["daily_sequence"])
                    if row["daily_sequence"] is not None
                    else None
                ),
            }
            personal_status = str(row["personal_note_status"])
            if personal_status == "candidate_ready":
                return {**result, "status": "candidate_ready"}
            if personal_status == "pending":
                return {**result, "status": "already_pending"}
            if (
                personal_status != "failed"
                or str(row["current_stage"]) != "personal_failed"
                or str(row["analysis_status"]) != "draft"
                or str(row["review_status"]) != "needs_revision"
                or str(row["projection_status"]) == "committed"
            ):
                return {**result, "status": "not_retryable"}

            updated = connection.execute(
                """
                UPDATE production_candidate_metrics
                SET personal_note_status = 'pending',
                    last_error_stage = NULL,
                    last_error_message = NULL,
                    updated_at = ?
                WHERE job_id = ?
                  AND personal_note_status = 'failed'
                """,
                (now, row["job_id"]),
            )
            if updated.rowcount != 1:
                raise DatabaseError("Personal 候选重试状态竞争，请重新查询")
            connection.execute(
                """
                UPDATE jobs
                SET current_stage = 'personal_retry_wait',
                    updated_at = ?
                WHERE job_id = ?
                """,
                (now, row["job_id"]),
            )
            self._event(
                connection,
                job_id=str(row["job_id"]),
                event_type="personal_candidate_retry_requested",
                stage="personal_note",
                status="pending",
                detail={
                    "message_id": normalized_message_id,
                    "reuse_analyzer_artifacts": True,
                    "vault_projection_requested": False,
                },
                created_at=now,
            )
            return {**result, "status": "scheduled"}

    def list_production_candidate_metrics(
        self,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM production_candidate_metrics
                ORDER BY created_at, job_id
                LIMIT ?
                """,
                (max(1, min(limit, 500)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def upsert_production_candidate_metric(
        self,
        *,
        job_id: str,
        **changes: Any,
    ) -> dict[str, Any]:
        unsupported = sorted(set(changes) - PRODUCTION_METRIC_FIELDS)
        if unsupported:
            raise DatabaseError(
                "不允许更新的生产候选指标字段：" + "、".join(unsupported)
            )
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            row = self._upsert_production_candidate_metric_in_transaction(
                connection,
                job=job,
                changes=changes,
                now=now,
            )
        return dict(row)

    @staticmethod
    def _upsert_production_candidate_metric_in_transaction(
        connection: sqlite3.Connection,
        *,
        job: Mapping[str, Any],
        changes: Mapping[str, Any],
        now: str,
    ) -> sqlite3.Row:
        initial = {
            "source_id": str(job["source_id"]),
            "content_mode": str(job["content_mode"]),
            "analyzer_status": str(job["analysis_status"]),
            "personal_note_status": "pending",
            "human_review_result": str(job["review_status"]),
            "vault_projection_result": str(job["projection_status"]),
        }
        initial.update(changes)
        job_id = str(job["job_id"])
        connection.execute(
            """
            INSERT INTO production_candidate_metrics(
                job_id,
                source_id,
                video_duration,
                content_mode,
                input_chars,
                evidence_view_chars,
                analyzer_status,
                personal_note_status,
                personal_generation_mode,
                human_review_result,
                vault_projection_result,
                last_error_stage,
                last_error_message,
                created_at,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                source_id = excluded.source_id,
                video_duration = COALESCE(
                    excluded.video_duration,
                    production_candidate_metrics.video_duration
                ),
                content_mode = excluded.content_mode,
                input_chars = COALESCE(
                    excluded.input_chars,
                    production_candidate_metrics.input_chars
                ),
                evidence_view_chars = COALESCE(
                    excluded.evidence_view_chars,
                    production_candidate_metrics.evidence_view_chars
                ),
                analyzer_status = excluded.analyzer_status,
                personal_note_status = excluded.personal_note_status,
                personal_generation_mode = COALESCE(
                    excluded.personal_generation_mode,
                    production_candidate_metrics.personal_generation_mode
                ),
                human_review_result = excluded.human_review_result,
                vault_projection_result = excluded.vault_projection_result,
                last_error_stage = excluded.last_error_stage,
                last_error_message = excluded.last_error_message,
                updated_at = excluded.updated_at
            """,
            (
                job_id,
                initial["source_id"],
                initial.get("video_duration"),
                initial["content_mode"],
                initial.get("input_chars"),
                initial.get("evidence_view_chars"),
                initial["analyzer_status"],
                initial["personal_note_status"],
                initial.get("personal_generation_mode"),
                initial["human_review_result"],
                initial["vault_projection_result"],
                initial.get("last_error_stage"),
                initial.get("last_error_message"),
                now,
                now,
            ),
        )
        row = connection.execute(
            """
            SELECT *
            FROM production_candidate_metrics
            WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
        if row is None:
            raise DatabaseError(f"生产候选指标写入失败：{job_id}")
        return row

    def record_personal_candidate_failure(
        self,
        *,
        job_id: str,
        error_message: str,
        **changes: Any,
    ) -> dict[str, Any]:
        unsupported = sorted(set(changes) - PRODUCTION_METRIC_FIELDS)
        if unsupported:
            raise DatabaseError(
                "不允许更新的生产候选指标字段：" + "、".join(unsupported)
            )
        now = utc_now()
        safe_error = sanitize_notification_text(error_message, maximum=1000)
        metric_changes = dict(changes)
        metric_changes.update(
            {
                "personal_note_status": "failed",
                "last_error_stage": "personal_note",
                "last_error_message": safe_error,
            }
        )
        with self.transaction(immediate=True) as connection:
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            row = self._upsert_production_candidate_metric_in_transaction(
                connection,
                job=job,
                changes=metric_changes,
                now=now,
            )
            self._event(
                connection,
                job_id=job_id,
                event_type="personal_candidate_failed",
                stage="personal_note",
                status="failed",
                detail={"message": safe_error},
                created_at=now,
            )
            self._record_failure_incident_in_transaction(
                connection,
                job=job,
                error_kind="personal_candidate_failed",
                error_stage="笔记整理",
                error_message=safe_error,
                retry_delay_seconds=None,
                final=True,
                now=now,
            )
            connection.execute(
                """
                UPDATE jobs
                SET current_stage = 'personal_failed',
                    review_status = 'needs_revision',
                    updated_at = ?
                WHERE job_id = ?
                """,
                (now, job_id),
            )
            connection.execute(
                """
                UPDATE review_requests
                SET status = 'needs_revision', updated_at = ?
                WHERE job_id = ? AND status = 'pending'
                """,
                (now, job_id),
            )
        return dict(row)

    def record_personal_candidate_retry_wait(
        self,
        *,
        job_id: str,
        error_message: str,
        **changes: Any,
    ) -> dict[str, Any]:
        unsupported = sorted(set(changes) - PRODUCTION_METRIC_FIELDS)
        if unsupported:
            raise DatabaseError(
                "不允许更新的生产候选指标字段：" + "、".join(unsupported)
            )
        now = utc_now()
        safe_error = sanitize_notification_text(error_message, maximum=1000)
        metric_changes = dict(changes)
        metric_changes.update(
            {
                "personal_note_status": "pending",
                "last_error_stage": "personal_note",
                "last_error_message": safe_error,
            }
        )
        with self.transaction(immediate=True) as connection:
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            row = self._upsert_production_candidate_metric_in_transaction(
                connection,
                job=job,
                changes=metric_changes,
                now=now,
            )
            self._event(
                connection,
                job_id=job_id,
                event_type="personal_candidate_retry_scheduled",
                stage="personal_note",
                status="retry_wait",
                detail={"message": safe_error, "retryable": True},
                created_at=now,
            )
            self._record_failure_incident_in_transaction(
                connection,
                job=job,
                error_kind="personal_candidate_failed",
                error_stage="笔记整理",
                error_message=safe_error,
                retry_delay_seconds=0,
                final=False,
                now=now,
            )
            connection.execute(
                """
                UPDATE jobs
                SET current_stage = 'personal_retry_wait',
                    review_status = 'pending',
                    updated_at = ?
                WHERE job_id = ?
                """,
                (now, job_id),
            )
            connection.execute(
                """
                UPDATE review_requests
                SET status = 'pending', updated_at = ?
                WHERE job_id = ? AND status = 'needs_revision'
                """,
                (now, job_id),
            )
        return dict(row)

    def record_personal_candidate_not_eligible(
        self,
        *,
        job_id: str,
        reason: str,
        **changes: Any,
    ) -> dict[str, Any]:
        unsupported = sorted(set(changes) - PRODUCTION_METRIC_FIELDS)
        if unsupported:
            raise DatabaseError(
                "不允许更新的生产候选指标字段：" + "、".join(unsupported)
            )
        now = utc_now()
        safe_reason = sanitize_notification_text(reason, maximum=1000)
        metric_changes = dict(changes)
        metric_changes.update(
            {
                "personal_note_status": "not_eligible",
                "human_review_result": "rejected",
                "last_error_stage": None,
                "last_error_message": safe_reason,
            }
        )
        with self.transaction(immediate=True) as connection:
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            row = self._upsert_production_candidate_metric_in_transaction(
                connection,
                job=job,
                changes=metric_changes,
                now=now,
            )
            connection.execute(
                """
                UPDATE jobs
                SET processing_status = 'completed',
                    current_stage = 'personal_not_eligible',
                    review_status = 'rejected',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_error_kind = NULL,
                    last_error_stage = NULL,
                    last_error_message = NULL,
                    updated_at = ?
                WHERE job_id = ?
                """,
                (now, job_id),
            )
            connection.execute(
                """
                UPDATE review_requests
                SET status = 'rejected',
                    reviewer_id = COALESCE(
                        reviewer_id,
                        'system:content-classification'
                    ),
                    decision_note = ?,
                    resolved_at = COALESCE(resolved_at, ?),
                    updated_at = ?
                WHERE job_id = ?
                  AND status IN ('pending', 'needs_revision')
                """,
                (safe_reason, now, now, job_id),
            )
            self._event(
                connection,
                job_id=job_id,
                event_type="personal_candidate_not_eligible",
                stage="personal_note",
                status="not_eligible",
                detail={"reason": safe_reason},
                created_at=now,
            )
            self._recover_incidents_in_transaction(
                connection,
                job=job,
                recovery_stage="内容分类已完成，不自动生成知识笔记",
                now=now,
                include_final=True,
            )
            self._close_runtime_heartbeat_in_transaction(
                connection,
                job_id=job_id,
                now=now,
            )
        return dict(row)

    def reopen_personal_not_eligible_after_classification_fix(
        self,
        *,
        job_id: str,
        expected_content_class: str,
        reason: str,
    ) -> dict[str, Any]:
        normalized_class = expected_content_class.strip()
        if not normalized_class:
            raise DatabaseError("修复后的内容分类不能为空")
        safe_reason = sanitize_notification_text(reason, maximum=1000)
        if not safe_reason:
            raise DatabaseError("分类修复原因不能为空")
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            row = connection.execute(
                """
                SELECT jobs.*, metric.personal_note_status
                FROM jobs
                JOIN production_candidate_metrics AS metric
                  ON metric.job_id = jobs.job_id
                WHERE jobs.job_id = ?
                """,
                (job_id,),
            ).fetchone()
            if row is None:
                raise DatabaseError(f"任务或生产候选指标不存在：{job_id}")
            pending_review = connection.execute(
                """
                SELECT 1
                FROM review_requests
                WHERE job_id = ?
                  AND object_kind = 'source_note'
                  AND status = 'pending'
                LIMIT 1
                """,
                (job_id,),
            ).fetchone()
            recovery_allowed = (
                str(row["processing_status"]) == "completed"
                and str(row["current_stage"]) == "analysis_materialized"
                and str(row["analysis_status"]) == "draft"
                and str(row["review_status"]) == "pending"
                and str(row["projection_status"]) != "committed"
                and str(row["personal_note_status"]) == "not_eligible"
                and str(row["content_class"]) == normalized_class
                and pending_review is not None
            )
            if not recovery_allowed:
                raise DatabaseError(
                    "任务不满足分类误判恢复条件，拒绝重新生成候选"
                )
            metric_cursor = connection.execute(
                """
                UPDATE production_candidate_metrics
                SET analyzer_status = 'draft',
                    personal_note_status = 'pending',
                    human_review_result = 'pending',
                    last_error_stage = NULL,
                    last_error_message = NULL,
                    updated_at = ?
                WHERE job_id = ?
                  AND personal_note_status = 'not_eligible'
                """,
                (now, job_id),
            )
            if metric_cursor.rowcount != 1:
                raise DatabaseError("分类误判恢复状态竞争，事务已回滚")
            job_cursor = connection.execute(
                """
                UPDATE jobs
                SET processing_status = 'processing',
                    current_stage = 'analysis_completed',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_error_kind = NULL,
                    last_error_stage = NULL,
                    last_error_message = NULL,
                    updated_at = ?
                WHERE job_id = ?
                  AND processing_status = 'completed'
                  AND current_stage = 'analysis_materialized'
                  AND review_status = 'pending'
                """,
                (now, job_id),
            )
            if job_cursor.rowcount != 1:
                raise DatabaseError("分类误判恢复状态竞争，事务已回滚")
            self._event(
                connection,
                job_id=job_id,
                event_type="classification_false_positive_reopened",
                stage="analysis_completed",
                status="pending",
                detail={
                    "content_class": normalized_class,
                    "reason": safe_reason,
                    "reuse_download": True,
                    "reuse_asr": True,
                    "reuse_ocr": True,
                    "reuse_evidence": True,
                    "vault_projection_requested": False,
                },
                created_at=now,
            )
            updated = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        return dict(updated)

    def record_personal_candidate_success(
        self,
        *,
        job_id: str,
        **changes: Any,
    ) -> dict[str, Any]:
        unsupported = sorted(set(changes) - PRODUCTION_METRIC_FIELDS)
        if unsupported:
            raise DatabaseError(
                "不允许更新的生产候选指标字段：" + "、".join(unsupported)
            )
        now = utc_now()
        metric_changes = dict(changes)
        metric_changes.update(
            {
                "personal_note_status": str(
                    metric_changes.get(
                        "personal_note_status",
                        "candidate_ready",
                    )
                ),
                "last_error_stage": None,
                "last_error_message": None,
            }
        )
        with self.transaction(immediate=True) as connection:
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            row = self._upsert_production_candidate_metric_in_transaction(
                connection,
                job=job,
                changes=metric_changes,
                now=now,
            )
            connection.execute(
                """
                UPDATE jobs
                SET current_stage = 'personal_candidate_ready',
                    review_status = 'pending',
                    updated_at = ?
                WHERE job_id = ?
                """,
                (now, job_id),
            )
            connection.execute(
                """
                UPDATE review_requests
                SET status = 'pending', updated_at = ?
                WHERE job_id = ? AND status = 'needs_revision'
                """,
                (now, job_id),
            )
            self._event(
                connection,
                job_id=job_id,
                event_type="personal_candidate_ready",
                stage="personal_note",
                status=str(row["personal_note_status"]),
                detail={},
                created_at=now,
            )
            self._recover_incidents_in_transaction(
                connection,
                job=job,
                recovery_stage="笔记整理完成，正在准备审核文件",
                now=now,
                include_final=True,
            )
        return dict(row)

    @staticmethod
    def _start_runtime_heartbeat_in_transaction(
        connection: sqlite3.Connection,
        *,
        job_id: str,
        worker_id: str,
        claim_epoch: int,
        current_stage: str,
        stage_deadline_at: str,
        now: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO job_runtime_heartbeats(
                job_id,
                claim_epoch,
                worker_id,
                worker_pid,
                child_pid,
                process_group_id,
                process_started_at,
                current_stage,
                stage_started_at,
                last_heartbeat_at,
                stage_deadline_at,
                recovery_state,
                updated_at
            ) VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, 'active', ?)
            ON CONFLICT(job_id) DO UPDATE SET
                claim_epoch = excluded.claim_epoch,
                worker_id = excluded.worker_id,
                worker_pid = excluded.worker_pid,
                child_pid = NULL,
                process_group_id = NULL,
                process_started_at = excluded.process_started_at,
                current_stage = excluded.current_stage,
                stage_started_at = excluded.stage_started_at,
                last_heartbeat_at = excluded.last_heartbeat_at,
                stage_deadline_at = excluded.stage_deadline_at,
                recovery_state = 'active',
                updated_at = excluded.updated_at
            """,
            (
                job_id,
                claim_epoch,
                worker_id,
                os.getpid(),
                now,
                current_stage,
                now,
                now,
                stage_deadline_at,
                now,
            ),
        )

    @staticmethod
    def _close_runtime_heartbeat_in_transaction(
        connection: sqlite3.Connection,
        *,
        job_id: str,
        now: str,
    ) -> None:
        connection.execute(
            """
            UPDATE job_runtime_heartbeats
            SET recovery_state = 'closed',
                child_pid = NULL,
                process_group_id = NULL,
                updated_at = ?
            WHERE job_id = ?
              AND recovery_state != 'closed'
            """,
            (now, job_id),
        )

    def list_stale_runtime_heartbeats(
        self,
        *,
        heartbeat_grace_seconds: int,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        if heartbeat_grace_seconds < 30:
            raise DatabaseError("heartbeat grace 必须至少为 30 秒")
        current = now or utc_now_datetime()
        stale_before = (
            current - timedelta(seconds=heartbeat_grace_seconds)
        ).isoformat()
        current_text = current.isoformat()
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT
                    heartbeat.*,
                    jobs.processing_status,
                    jobs.lease_owner,
                    jobs.lease_expires_at,
                    jobs.account_id,
                    jobs.sender_id,
                    jobs.conversation_id,
                    jobs.channel_id,
                    jobs.chat_type,
                    jobs.created_at
                FROM job_runtime_heartbeats AS heartbeat
                JOIN jobs ON jobs.job_id = heartbeat.job_id
                WHERE heartbeat.recovery_state = 'active'
                  AND jobs.processing_status = 'processing'
                  AND heartbeat.last_heartbeat_at <= ?
                  AND heartbeat.stage_deadline_at <= ?
                ORDER BY heartbeat.stage_deadline_at, heartbeat.job_id
                """,
                (stale_before, current_text),
            ).fetchall()
        return [dict(row) for row in rows]

    def record_watchdog_timeout(
        self,
        *,
        job_id: str,
        claim_epoch: int,
        worker_id: str,
        observed_stage: str,
    ) -> bool:
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            cursor = connection.execute(
                """
                UPDATE job_runtime_heartbeats
                SET recovery_state = 'timeout_pending',
                    updated_at = ?
                WHERE job_id = ?
                  AND claim_epoch = ?
                  AND worker_id = ?
                  AND recovery_state = 'active'
                """,
                (now, job_id, claim_epoch, worker_id),
            )
            if cursor.rowcount != 1:
                return False
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            self._event(
                connection,
                job_id=job_id,
                event_type="watchdog_timeout_observed",
                stage=observed_stage,
                status="timeout_pending",
                detail={
                    "claim_epoch": claim_epoch,
                    "worker_id": worker_id,
                    "notify_only": True,
                },
                created_at=now,
            )
            self._record_failure_incident_in_transaction(
                connection,
                job=job,
                error_kind="watchdog_timeout",
                error_stage=observed_stage,
                error_message="Worker heartbeat and stage deadline expired",
                retry_delay_seconds=None,
                final=False,
                now=now,
            )
        return True

    def claim_next(
        self,
        *,
        worker_id: str,
        lease_seconds: int = 90,
    ) -> dict[str, Any] | None:
        if not worker_id.strip():
            raise DatabaseError("worker_id 不能为空")
        if lease_seconds < 3:
            raise DatabaseError("lease_seconds 必须至少为 3")
        now = utc_now_datetime()
        now_text = now.isoformat()
        expires = (now + timedelta(seconds=lease_seconds)).isoformat()
        with self.transaction(immediate=True) as connection:
            expired_rows = connection.execute(
                """
                SELECT *
                FROM jobs
                WHERE processing_status = 'processing'
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= ?
                """,
                (now_text,),
            ).fetchall()
            for expired in expired_rows:
                exhausted = int(expired["attempt_count"]) >= int(
                    expired["max_attempts"]
                )
                new_status = "failed" if exhausted else "retry_wait"
                cursor = connection.execute(
                    """
                    UPDATE jobs
                    SET processing_status = ?,
                        current_stage = ?,
                        available_at = ?,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        last_error_kind = 'lease_expired',
                        last_error_message = 'Worker lease expired',
                        updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        new_status,
                        "failed" if exhausted else "retry_wait",
                        now_text,
                        now_text,
                        expired["job_id"],
                    ),
                )
                self._event(
                    connection,
                    job_id=str(expired["job_id"]),
                    event_type="lease_expired",
                    stage="worker",
                    status=new_status,
                    detail={"exhausted": exhausted},
                    created_at=now_text,
                )
                self._close_runtime_heartbeat_in_transaction(
                    connection,
                    job_id=str(expired["job_id"]),
                    now=now_text,
                )
                updated_expired = connection.execute(
                    "SELECT * FROM jobs WHERE job_id = ?",
                    (str(expired["job_id"]),),
                ).fetchone()
                self._record_failure_incident_in_transaction(
                    connection,
                    job=updated_expired,
                    error_kind=(
                        "lease_expired_final"
                        if exhausted
                        else "lease_expired"
                    ),
                    error_stage=str(
                        expired["last_error_stage"] or "worker"
                    ),
                    error_message="Worker lease expired",
                    retry_delay_seconds=0 if not exhausted else None,
                    final=exhausted,
                    now=now_text,
                )

            row = connection.execute(
                """
                SELECT *
                FROM jobs
                WHERE processing_status IN ('queued', 'retry_wait')
                  AND available_at <= ?
                  AND attempt_count < max_attempts
                ORDER BY available_at, created_at, job_id
                LIMIT 1
                """,
                (now_text,),
            ).fetchone()
            if row is None:
                return None
            job_id = str(row["job_id"])
            cursor = connection.execute(
                """
                UPDATE jobs
                SET processing_status = 'processing',
                    current_stage = 'claimed',
                    attempt_count = attempt_count + 1,
                    lease_owner = ?,
                    lease_expires_at = ?,
                    updated_at = ?
                WHERE job_id = ?
                  AND processing_status IN ('queued', 'retry_wait')
                """,
                (worker_id, expires, now_text, job_id),
            )
            if cursor.rowcount != 1:
                return None
            self._event(
                connection,
                job_id=job_id,
                event_type="claimed",
                stage="worker",
                status="processing",
                detail={"worker_id": worker_id, "lease_expires_at": expires},
                created_at=now_text,
            )
            claimed = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            self._start_runtime_heartbeat_in_transaction(
                connection,
                job_id=job_id,
                worker_id=worker_id,
                claim_epoch=int(claimed["attempt_count"]),
                current_stage=str(claimed["current_stage"]),
                stage_deadline_at=expires,
                now=now_text,
            )
        return dict(claimed) if claimed else None

    def reconcile_expired_job_leases(self) -> list[str]:
        """Recover crashed Worker leases without requiring a generic claim."""
        now = utc_now_datetime()
        now_text = now.isoformat()
        reconciled: list[str] = []
        with self.transaction(immediate=True) as connection:
            expired_rows = connection.execute(
                """
                SELECT *
                FROM jobs
                WHERE processing_status = 'processing'
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= ?
                ORDER BY job_id
                """,
                (now_text,),
            ).fetchall()
            for expired in expired_rows:
                job_id = str(expired["job_id"])
                exhausted = int(expired["attempt_count"]) >= int(
                    expired["max_attempts"]
                )
                new_status = "failed" if exhausted else "retry_wait"
                connection.execute(
                    """
                    UPDATE jobs
                    SET processing_status = ?,
                        current_stage = ?,
                        available_at = ?,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        last_error_kind = 'lease_expired',
                        last_error_message = 'Worker lease expired',
                        updated_at = ?
                    WHERE job_id = ?
                      AND processing_status = 'processing'
                    """,
                    (
                        new_status,
                        "failed" if exhausted else "retry_wait",
                        now_text,
                        now_text,
                        job_id,
                    ),
                )
                self._event(
                    connection,
                    job_id=job_id,
                    event_type="lease_expired",
                    stage="worker",
                    status=new_status,
                    detail={"exhausted": exhausted},
                    created_at=now_text,
                )
                self._close_runtime_heartbeat_in_transaction(
                    connection,
                    job_id=job_id,
                    now=now_text,
                )
                self._reconcile_gray_claims_for_job_in_transaction(
                    connection,
                    job_id=job_id,
                    resolved=exhausted,
                    reason="expired_job_lease",
                    now=now_text,
                )
                updated = connection.execute(
                    "SELECT * FROM jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if exhausted:
                    self._finalize_open_incidents_in_transaction(
                        connection,
                        job_id=job_id,
                        now=now_text,
                    )
                self._record_failure_incident_in_transaction(
                    connection,
                    job=updated,
                    error_kind=(
                        "lease_expired_final"
                        if exhausted
                        else "lease_expired"
                    ),
                    error_stage=str(expired["last_error_stage"] or "worker"),
                    error_message="Worker lease expired",
                    retry_delay_seconds=0 if not exhausted else None,
                    final=exhausted,
                    now=now_text,
                )
                reconciled.append(job_id)
        return reconciled

    def _reconcile_gray_claims_for_job_in_transaction(
        self,
        connection: sqlite3.Connection,
        *,
        job_id: str,
        resolved: bool,
        reason: str,
        now: str,
    ) -> list[str]:
        """Release stale gray claims without disturbing unrelated tasks."""

        rows = connection.execute(
            """
            SELECT authorization.release_id
            FROM gray_release_authorizations AS authorization
            JOIN gray_releases AS release
              ON release.release_id = authorization.release_id
            WHERE authorization.job_id = ?
              AND authorization.status = 'claimed'
              AND release.status = 'active'
            ORDER BY authorization.release_id
            """,
            (job_id,),
        ).fetchall()
        next_status = "consumed" if resolved else "cancelled"
        reconciled_release_ids: list[str] = []
        for row in rows:
            release_id = str(row["release_id"])
            connection.execute(
                """
                UPDATE gray_release_authorizations
                SET status = ?,
                    consumed_at = CASE
                        WHEN ? = 'consumed' THEN ?
                        ELSE consumed_at
                    END,
                    cancelled_at = CASE
                        WHEN ? = 'cancelled' THEN ?
                        ELSE cancelled_at
                    END
                WHERE release_id = ?
                  AND job_id = ?
                  AND status = 'claimed'
                """,
                (
                    next_status,
                    next_status,
                    now,
                    next_status,
                    now,
                    release_id,
                    job_id,
                ),
            )
            self._event(
                connection,
                job_id=job_id,
                event_type="gray_authorization_reconciled",
                stage="gray_release",
                status=next_status,
                detail={"release_id": release_id, "reason": reason},
                created_at=now,
            )
            active_authorization = connection.execute(
                """
                SELECT 1
                FROM gray_release_authorizations
                WHERE release_id = ?
                  AND status IN ('authorized', 'claimed')
                LIMIT 1
                """,
                (release_id,),
            ).fetchone()
            if active_authorization is None:
                connection.execute(
                    """
                    UPDATE gray_releases
                    SET status = 'closed',
                        closed_at = ?,
                        updated_at = ?
                    WHERE release_id = ?
                      AND status = 'active'
                    """,
                    (now, now, release_id),
                )
            reconciled_release_ids.append(release_id)
        return reconciled_release_ids

    @staticmethod
    def _normalized_gray_release_id(release_id: str) -> str:
        normalized = str(release_id).strip()
        if not normalized:
            raise GrayReleaseError(
                "gray_release_not_found",
                "Gray Release ID 不能为空",
            )
        if not GRAY_RELEASE_ID_PATTERN.fullmatch(normalized):
            raise GrayReleaseError(
                "invalid_gray_release_id",
                "Gray Release ID 必须是 8 到 96 位安全字符",
            )
        return normalized

    @staticmethod
    def _parsed_timestamp(value: str, *, field: str) -> datetime:
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError as exc:
            raise GrayReleaseError(
                "invalid_gray_release_timestamp",
                f"{field} 不是有效 ISO-8601 时间",
            ) from exc
        if parsed.tzinfo is None:
            raise GrayReleaseError(
                "invalid_gray_release_timestamp",
                f"{field} 必须包含时区",
            )
        return parsed.astimezone(timezone.utc)

    def create_gray_release(
        self,
        *,
        release_id: str,
        job_ids: Sequence[str],
        expires_at: str,
        max_unique_tasks: int,
        allow_vault_projection: bool = False,
        allow_publication: bool = False,
        purpose: str,
        created_by: str,
        retry_allowed: bool = True,
    ) -> dict[str, Any]:
        normalized_release_id = self._normalized_gray_release_id(release_id)
        normalized_job_ids = tuple(
            dict.fromkeys(
                str(job_id).strip()
                for job_id in job_ids
                if str(job_id).strip()
            )
        )
        if not normalized_job_ids:
            raise GrayReleaseError(
                "gray_task_not_authorized",
                "Gray Release 至少需要一个明确 Job ID",
            )
        if len(normalized_job_ids) != len(job_ids):
            raise GrayReleaseError(
                "duplicate_gray_task_authorization",
                "Gray Release 的 Job ID 不得为空或重复",
            )
        if not 1 <= max_unique_tasks <= 3:
            raise GrayReleaseError(
                "invalid_gray_release_capacity",
                "max_unique_tasks 必须是 1 到 3",
            )
        if len(normalized_job_ids) > 100:
            raise GrayReleaseError(
                "invalid_gray_release_authorization_scope",
                "单个 Gray Release 最多允许声明 100 个候选任务",
            )
        normalized_purpose = str(purpose).strip()
        normalized_created_by = str(created_by).strip()
        if not normalized_purpose or not normalized_created_by:
            raise GrayReleaseError(
                "invalid_gray_release_metadata",
                "purpose 与 created_by 均不能为空",
            )
        parsed_expiry = self._parsed_timestamp(
            expires_at,
            field="expires_at",
        )
        now_datetime = utc_now_datetime()
        if parsed_expiry <= now_datetime:
            raise GrayReleaseError(
                "gray_release_expired",
                "Gray Release 过期时间必须晚于当前时间",
            )
        now = now_datetime.isoformat()
        normalized_expiry = parsed_expiry.isoformat()
        with self.transaction(immediate=True) as connection:
            existing = connection.execute(
                "SELECT * FROM gray_releases WHERE release_id = ?",
                (normalized_release_id,),
            ).fetchone()
            if existing is not None:
                existing_authorizations = connection.execute(
                    """
                    SELECT job_id, retry_allowed
                    FROM gray_release_authorizations
                    WHERE release_id = ?
                    ORDER BY job_id
                    """,
                    (normalized_release_id,),
                ).fetchall()
                existing_jobs = tuple(
                    str(row["job_id"])
                    for row in existing_authorizations
                )
                existing_retry_values = {
                    bool(row["retry_allowed"])
                    for row in existing_authorizations
                }
                exact_reuse = (
                    str(existing["status"]) == "active"
                    and str(existing["expires_at"]) == normalized_expiry
                    and int(existing["max_unique_tasks"]) == max_unique_tasks
                    and bool(existing["allow_vault_projection"])
                    == bool(allow_vault_projection)
                    and bool(existing["allow_publication"])
                    == bool(allow_publication)
                    and str(existing["purpose"]) == normalized_purpose
                    and str(existing["created_by"]) == normalized_created_by
                    and existing_jobs == tuple(sorted(normalized_job_ids))
                    and existing_retry_values == {bool(retry_allowed)}
                )
                if not exact_reuse:
                    raise GrayReleaseError(
                        "gray_release_conflict",
                        "同名 Gray Release 已存在但契约不一致",
                    )
                result = dict(existing)
                result["created"] = False
                result["authorized_job_ids"] = list(existing_jobs)
                return result

            placeholders = ",".join("?" for _ in normalized_job_ids)
            jobs = connection.execute(
                f"""
                SELECT job_id, source_fingerprint
                FROM jobs
                WHERE job_id IN ({placeholders})
                ORDER BY job_id
                """,
                normalized_job_ids,
            ).fetchall()
            found_job_ids = {str(row["job_id"]) for row in jobs}
            missing = sorted(set(normalized_job_ids) - found_job_ids)
            if missing:
                raise GrayReleaseError(
                    "job_not_found",
                    "Gray Release 引用了不存在的任务：" + "、".join(missing),
                )
            fingerprints = [str(row["source_fingerprint"]) for row in jobs]
            if len(fingerprints) != len(set(fingerprints)):
                raise GrayReleaseError(
                    "duplicate_gray_source",
                    "同一 Gray Release 不得重复授权相同来源",
                )
            conflicts = connection.execute(
                f"""
                SELECT authorization.job_id, authorization.release_id
                FROM gray_release_authorizations AS authorization
                JOIN gray_releases AS release
                  ON release.release_id = authorization.release_id
                WHERE authorization.job_id IN ({placeholders})
                  AND authorization.status IN (
                      'authorized',
                      'claimed',
                      'consumed'
                  )
                  AND release.status = 'active'
                  AND release.expires_at > ?
                  AND NOT (
                      ? = ?
                      AND release.purpose = ?
                  )
                ORDER BY authorization.job_id
                """,
                (
                    *normalized_job_ids,
                    now,
                    normalized_purpose,
                    PRODUCTION_CANDIDATE_GRAY_PURPOSE,
                    KNOWLEDGE_ANCHOR_LIVE_GRAY_PURPOSE,
                ),
            ).fetchall()
            if conflicts:
                conflict = conflicts[0]
                raise GrayReleaseError(
                    "gray_task_already_authorized",
                    "任务已属于其他有效 Gray Release："
                    f"{conflict['job_id']} / {conflict['release_id']}",
                )
            connection.execute(
                """
                INSERT INTO gray_releases(
                    release_id,
                    status,
                    created_at,
                    expires_at,
                    max_unique_tasks,
                    allow_vault_projection,
                    allow_publication,
                    purpose,
                    created_by,
                    closed_at,
                    updated_at
                ) VALUES (?, 'active', ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    normalized_release_id,
                    now,
                    normalized_expiry,
                    max_unique_tasks,
                    int(bool(allow_vault_projection)),
                    int(bool(allow_publication)),
                    normalized_purpose,
                    normalized_created_by,
                    now,
                ),
            )
            for authorized_job_id in normalized_job_ids:
                connection.execute(
                    """
                    INSERT INTO gray_release_authorizations(
                        release_id,
                        job_id,
                        authorization_type,
                        status,
                        retry_allowed,
                        authorized_at,
                        claim_count
                    ) VALUES (?, ?, 'single_task', 'authorized', ?, ?, 0)
                    """,
                    (
                        normalized_release_id,
                        authorized_job_id,
                        int(bool(retry_allowed)),
                        now,
                    ),
                )
                self._event(
                    connection,
                    job_id=authorized_job_id,
                    event_type="gray_task_authorized",
                    stage="gray_release",
                    status="authorized",
                    detail={
                        "release_id": normalized_release_id,
                        "authorization_type": "single_task",
                        "retry_allowed": bool(retry_allowed),
                    },
                    created_at=now,
                )
            created = connection.execute(
                "SELECT * FROM gray_releases WHERE release_id = ?",
                (normalized_release_id,),
            ).fetchone()
        result = dict(created)
        result["created"] = True
        result["authorized_job_ids"] = sorted(normalized_job_ids)
        return result

    def get_gray_release(self, release_id: str) -> dict[str, Any] | None:
        normalized = self._normalized_gray_release_id(release_id)
        with self.connect() as connection:
            release = connection.execute(
                "SELECT * FROM gray_releases WHERE release_id = ?",
                (normalized,),
            ).fetchone()
            if release is None:
                return None
            authorizations = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT *
                    FROM gray_release_authorizations
                    WHERE release_id = ?
                    ORDER BY job_id
                    """,
                    (normalized,),
                )
            ]
        result = dict(release)
        result["authorizations"] = authorizations
        result["active_unique_tasks"] = sum(
            authorization["status"]
            in {"claimed", "consumed"}
            for authorization in authorizations
        )
        return result

    def get_knowledge_anchor_gray_authorization(
        self,
        *,
        job_id: str,
        require_vault_projection: bool,
    ) -> dict[str, Any] | None:
        """Return the active v1.1 Anchor authorization for exactly one Job."""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT
                    release.*,
                    authorization.status AS authorization_status
                FROM gray_release_authorizations AS authorization
                JOIN gray_releases AS release
                  ON release.release_id = authorization.release_id
                WHERE authorization.job_id = ?
                  AND authorization.authorization_type = 'single_task'
                  AND authorization.status IN ('authorized', 'claimed', 'consumed')
                  AND release.status = 'active'
                  AND release.expires_at > ?
                  AND release.purpose = ?
                  AND release.allow_publication = 0
                  AND (
                      ? = 0
                      OR release.allow_vault_projection = 1
                  )
                ORDER BY release.created_at DESC, release.release_id DESC
                LIMIT 1
                """,
                (
                    job_id,
                    utc_now(),
                    KNOWLEDGE_ANCHOR_LIVE_GRAY_PURPOSE,
                    int(require_vault_projection),
                ),
            ).fetchone()
        return dict(row) if row is not None else None

    def complete_knowledge_anchor_gray_authorization(
        self,
        *,
        release_id: str,
        job_id: str,
    ) -> dict[str, Any]:
        """Consume the exact v1.1 projection authorization after commit."""

        normalized = self._normalized_gray_release_id(release_id)
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            row = connection.execute(
                """
                SELECT
                    release.status AS release_status,
                    release.purpose,
                    release.allow_vault_projection,
                    release.allow_publication,
                    authorization.status AS authorization_status,
                    jobs.processing_status,
                    jobs.review_status,
                    jobs.projection_status
                FROM gray_releases AS release
                JOIN gray_release_authorizations AS authorization
                  ON authorization.release_id = release.release_id
                JOIN jobs
                  ON jobs.job_id = authorization.job_id
                WHERE release.release_id = ?
                  AND authorization.job_id = ?
                  AND authorization.authorization_type = 'single_task'
                """,
                (normalized, job_id),
            ).fetchone()
            if row is None:
                raise GrayReleaseError(
                    "knowledge_anchor_authorization_not_found",
                    "Knowledge Anchor 灰度授权不存在",
                )
            if (
                str(row["purpose"]) != KNOWLEDGE_ANCHOR_LIVE_GRAY_PURPOSE
                or not bool(row["allow_vault_projection"])
                or bool(row["allow_publication"])
            ):
                raise GrayReleaseError(
                    "knowledge_anchor_authorization_scope_mismatch",
                    "Knowledge Anchor 灰度授权范围不匹配",
                )
            if (
                str(row["authorization_status"]) == "consumed"
                and str(row["release_status"]) == "closed"
            ):
                return {
                    "release_id": normalized,
                    "job_id": job_id,
                    "status": "consumed",
                    "completed": False,
                }
            if (
                str(row["release_status"]) != "active"
                or str(row["authorization_status"]) != "authorized"
            ):
                raise GrayReleaseError(
                    "knowledge_anchor_authorization_not_active",
                    "Knowledge Anchor 灰度授权已不处于可完成状态",
                )
            if (
                str(row["processing_status"]) != "completed"
                or str(row["review_status"]) != "approved"
                or str(row["projection_status"]) != "committed"
            ):
                raise GrayReleaseError(
                    "knowledge_anchor_projection_not_committed",
                    "Knowledge Anchor 投影尚未完成，拒绝消费授权",
                )
            authorization_cursor = connection.execute(
                """
                UPDATE gray_release_authorizations
                SET status = 'consumed',
                    consumed_at = ?,
                    cancelled_at = NULL
                WHERE release_id = ?
                  AND job_id = ?
                  AND status = 'authorized'
                """,
                (now, normalized, job_id),
            )
            if authorization_cursor.rowcount != 1:
                raise GrayReleaseError(
                    "knowledge_anchor_authorization_consume_failed",
                    "Knowledge Anchor 灰度授权消费失败",
                )
            connection.execute(
                """
                UPDATE gray_releases
                SET status = 'closed',
                    closed_at = ?,
                    updated_at = ?
                WHERE release_id = ?
                  AND status = 'active'
                """,
                (now, now, normalized),
            )
            self._event(
                connection,
                job_id=job_id,
                event_type="gray_authorization_consumed",
                stage="knowledge_anchor_projection",
                status="consumed",
                detail={"release_id": normalized},
                created_at=now,
            )
        return {
            "release_id": normalized,
            "job_id": job_id,
            "status": "consumed",
            "completed": True,
        }

    @staticmethod
    def _gray_release_claim_context(
        connection: sqlite3.Connection,
        *,
        release_id: str,
        job_id: str,
        allowed_sender_ids: Sequence[str],
        max_gray_jobs: int,
        now_text: str,
    ) -> tuple[sqlite3.Row, sqlite3.Row, sqlite3.Row, int]:
        release = connection.execute(
            "SELECT * FROM gray_releases WHERE release_id = ?",
            (release_id,),
        ).fetchone()
        if release is None:
            raise GrayJobClaimError(
                "gray_release_not_found",
                f"Gray Release 不存在：{release_id}",
            )
        if str(release["status"]) != "active":
            raise GrayJobClaimError(
                "gray_release_inactive",
                f"Gray Release 不是 active：{release['status']}",
            )
        if str(release["expires_at"]) <= now_text:
            raise GrayJobClaimError(
                "gray_release_expired",
                "Gray Release 已过期",
            )
        if bool(release["allow_vault_projection"]):
            raise GrayJobClaimError(
                "gray_vault_projection_forbidden",
                "本 Gray Worker 禁止使用允许 Vault 投影的 Release",
            )
        if bool(release["allow_publication"]):
            raise GrayJobClaimError(
                "gray_publication_forbidden",
                "本 Gray Worker 禁止使用允许 Publication 的 Release",
            )
        if int(release["max_unique_tasks"]) > max_gray_jobs:
            raise GrayJobClaimError(
                "gray_release_capacity_reached",
                "Gray Release 容量超过当前 max_jobs 安全上限",
            )
        authorization = connection.execute(
            """
            SELECT *
            FROM gray_release_authorizations
            WHERE release_id = ?
              AND job_id = ?
            """,
            (release_id, job_id),
        ).fetchone()
        if authorization is None or str(authorization["status"]) == "cancelled":
            raise GrayJobClaimError(
                "gray_task_not_authorized",
                "任务不在该 Gray Release 的精确授权范围内",
            )
        if str(authorization["status"]) == "consumed":
            raise GrayJobClaimError(
                "gray_authorization_already_consumed",
                "任务的一次性 Gray Release 授权已经消费",
            )
        active_count = int(
            connection.execute(
                """
                SELECT COUNT(*)
                FROM gray_release_authorizations
                WHERE release_id = ?
                  AND status IN ('claimed', 'consumed')
                """,
                (release_id,),
            ).fetchone()[0]
        )
        if (
            str(authorization["status"]) == "authorized"
            and active_count >= int(release["max_unique_tasks"])
        ):
            raise GrayJobClaimError(
                "gray_release_capacity_reached",
                "Gray Release 已消费的唯一任务数量达到容量",
            )
        job = connection.execute(
            "SELECT * FROM jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if job is None:
            raise GrayJobClaimError(
                "job_not_found",
                f"灰度任务不存在：{job_id}",
            )
        if str(job["processing_status"]) not in {"queued", "retry_wait"}:
            raise GrayJobClaimError(
                "status_not_queued",
                "灰度任务状态不是 queued 或 retry_wait："
                f"{job['processing_status']}",
            )
        if (
            str(authorization["status"]) == "claimed"
            and not bool(authorization["retry_allowed"])
        ):
            raise GrayJobClaimError(
                "gray_authorization_already_consumed",
                "该授权不允许失败后重试",
            )
        if str(job["chat_type"]) != "direct":
            raise GrayJobClaimError(
                "chat_type_not_direct",
                f"灰度任务不是私聊：{job['chat_type']}",
            )
        allowed = {
            str(sender_id).strip()
            for sender_id in allowed_sender_ids
            if str(sender_id).strip()
        }
        if str(job["sender_id"]) not in allowed:
            raise GrayJobClaimError(
                "sender_not_allowed",
                "任务 sender_id 不在灰度白名单中",
            )
        if str(job["available_at"]) > now_text:
            raise GrayJobClaimError(
                "job_not_available",
                "灰度任务尚未到可领取时间",
            )
        if int(job["attempt_count"]) >= int(job["max_attempts"]):
            raise GrayJobClaimError(
                "attempts_exhausted",
                "灰度任务已达到最大尝试次数",
            )
        return release, authorization, job, active_count

    def inspect_gray_release_claim(
        self,
        *,
        release_id: str,
        job_id: str,
        allowed_sender_ids: Sequence[str],
        max_gray_jobs: int,
    ) -> dict[str, Any]:
        normalized_release_id = self._normalized_gray_release_id(release_id)
        now_text = utc_now()
        with self.connect() as connection:
            release, authorization, job, active_count = (
                self._gray_release_claim_context(
                    connection,
                    release_id=normalized_release_id,
                    job_id=job_id,
                    allowed_sender_ids=allowed_sender_ids,
                    max_gray_jobs=max_gray_jobs,
                    now_text=now_text,
                )
            )
            all_authorized = [
                str(row["job_id"])
                for row in connection.execute(
                    """
                    SELECT job_id
                    FROM gray_release_authorizations
                    WHERE release_id = ?
                    ORDER BY job_id
                    """,
                    (normalized_release_id,),
                )
            ]
        return {
            "allowed": True,
            "checked_at": now_text,
            "release_id": normalized_release_id,
            "release_status": str(release["status"]),
            "matched_job_id": str(job["job_id"]),
            "unmatched_authorized_job_ids": [
                authorized_job_id
                for authorized_job_id in all_authorized
                if authorized_job_id != job_id
            ],
            "authorization_status": str(authorization["status"]),
            "claim_count": int(authorization["claim_count"]),
            "active_unique_tasks": active_count,
            "max_unique_tasks": int(release["max_unique_tasks"]),
            "config_max_jobs": max_gray_jobs,
            "allow_vault_projection": bool(
                release["allow_vault_projection"]
            ),
            "allow_publication": bool(release["allow_publication"]),
        }

    def close_gray_release(self, release_id: str) -> dict[str, Any]:
        normalized = self._normalized_gray_release_id(release_id)
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            release = connection.execute(
                "SELECT * FROM gray_releases WHERE release_id = ?",
                (normalized,),
            ).fetchone()
            if release is None:
                raise GrayReleaseError(
                    "gray_release_not_found",
                    f"Gray Release 不存在：{normalized}",
                )
            if str(release["status"]) == "closed":
                result = dict(release)
                result["closed"] = False
                return result
            claimed = connection.execute(
                """
                SELECT job_id
                FROM gray_release_authorizations
                WHERE release_id = ?
                  AND status = 'claimed'
                ORDER BY job_id
                """,
                (normalized,),
            ).fetchall()
            if claimed:
                raise GrayReleaseError(
                    "gray_release_has_active_claim",
                    "Gray Release 仍有 claimed 授权，拒绝关闭："
                    + "、".join(str(row["job_id"]) for row in claimed),
                )
            cancelled = [
                str(row["job_id"])
                for row in connection.execute(
                    """
                    SELECT job_id
                    FROM gray_release_authorizations
                    WHERE release_id = ?
                      AND status = 'authorized'
                    ORDER BY job_id
                    """,
                    (normalized,),
                )
            ]
            authorization_cursor = connection.execute(
                """
                UPDATE gray_release_authorizations
                SET status = 'cancelled',
                    cancelled_at = ?
                WHERE release_id = ?
                  AND status = 'authorized'
                """,
                (now, normalized),
            )
            connection.execute(
                """
                UPDATE gray_releases
                SET status = 'closed',
                    closed_at = ?,
                    updated_at = ?
                WHERE release_id = ?
                """,
                (now, now, normalized),
            )
            for cancelled_job_id in cancelled:
                self._event(
                    connection,
                    job_id=cancelled_job_id,
                    event_type="gray_authorization_cancelled",
                    stage="gray_release",
                    status="cancelled",
                    detail={"release_id": normalized},
                    created_at=now,
                )
            updated = connection.execute(
                "SELECT * FROM gray_releases WHERE release_id = ?",
                (normalized,),
            ).fetchone()
        result = dict(updated)
        result["closed"] = True
        result["cancelled_job_ids"] = cancelled
        return result

    def reconcile_expired_gray_releases(self) -> list[dict[str, Any]]:
        """Close expired or orphaned releases after ownership is gone."""

        now = utc_now()
        reconciled: list[dict[str, Any]] = []
        with self.transaction(immediate=True) as connection:
            releases = connection.execute(
                """
                SELECT *
                FROM gray_releases AS release
                WHERE release.status = 'active'
                  AND (
                      release.expires_at <= ?
                      OR EXISTS (
                          SELECT 1
                          FROM gray_release_authorizations AS authorization
                          JOIN jobs
                            ON jobs.job_id = authorization.job_id
                          LEFT JOIN job_runtime_heartbeats AS heartbeat
                            ON heartbeat.job_id = jobs.job_id
                          WHERE authorization.release_id = release.release_id
                            AND authorization.status = 'claimed'
                            AND jobs.processing_status != 'processing'
                            AND (
                                heartbeat.recovery_state IS NULL
                                OR heartbeat.recovery_state = 'closed'
                            )
                      )
                  )
                ORDER BY expires_at, release_id
                """,
                (now,),
            ).fetchall()
            for release in releases:
                release_id = str(release["release_id"])
                still_owned = connection.execute(
                    """
                    SELECT 1
                    FROM gray_release_authorizations AS authorization
                    JOIN jobs
                      ON jobs.job_id = authorization.job_id
                    LEFT JOIN job_runtime_heartbeats AS heartbeat
                      ON heartbeat.job_id = jobs.job_id
                    WHERE authorization.release_id = ?
                      AND authorization.status = 'claimed'
                      AND (
                          (
                              jobs.lease_owner IS NOT NULL
                              AND jobs.lease_expires_at IS NOT NULL
                              AND jobs.lease_expires_at > ?
                          )
                          OR heartbeat.recovery_state IN (
                              'active',
                              'timeout_pending',
                              'recovering'
                          )
                      )
                    LIMIT 1
                    """,
                    (release_id, now),
                ).fetchone()
                if still_owned is not None:
                    continue

                authorizations = connection.execute(
                    """
                    SELECT
                        authorization.job_id,
                        authorization.status,
                        jobs.processing_status,
                        jobs.review_status,
                        jobs.current_stage
                    FROM gray_release_authorizations AS authorization
                    JOIN jobs
                      ON jobs.job_id = authorization.job_id
                    WHERE authorization.release_id = ?
                      AND authorization.status IN ('authorized', 'claimed')
                    ORDER BY authorization.job_id
                    """,
                    (release_id,),
                ).fetchall()
                consumed_job_ids: list[str] = []
                cancelled_job_ids: list[str] = []
                for authorization in authorizations:
                    job_id = str(authorization["job_id"])
                    resolved = (
                        str(authorization["processing_status"])
                        in {"completed", "failed", "blocked_config"}
                        or str(authorization["review_status"])
                        in {"approved", "rejected", "expired"}
                    )
                    next_status = "consumed" if resolved else "cancelled"
                    connection.execute(
                        """
                        UPDATE gray_release_authorizations
                        SET status = ?,
                            consumed_at = CASE
                                WHEN ? = 'consumed' THEN ?
                                ELSE consumed_at
                            END,
                            cancelled_at = CASE
                                WHEN ? = 'cancelled' THEN ?
                                ELSE cancelled_at
                            END
                        WHERE release_id = ?
                          AND job_id = ?
                          AND status IN ('authorized', 'claimed')
                        """,
                        (
                            next_status,
                            next_status,
                            now,
                            next_status,
                            now,
                            release_id,
                            job_id,
                        ),
                    )
                    target = (
                        consumed_job_ids
                        if next_status == "consumed"
                        else cancelled_job_ids
                    )
                    target.append(job_id)
                    self._event(
                        connection,
                        job_id=job_id,
                        event_type="gray_authorization_reconciled",
                        stage="gray_release",
                        status=next_status,
                        detail={
                            "release_id": release_id,
                            "reason": (
                                "expired_release_without_live_owner"
                                if str(release["expires_at"]) <= now
                                else "orphaned_claim_without_live_owner"
                            ),
                        },
                        created_at=now,
                    )

                connection.execute(
                    """
                    UPDATE gray_releases
                    SET status = 'closed',
                        closed_at = ?,
                        updated_at = ?
                    WHERE release_id = ?
                      AND status = 'active'
                    """,
                    (now, now, release_id),
                )
                reconciled.append(
                    {
                        "release_id": release_id,
                        "consumed_job_ids": consumed_job_ids,
                        "cancelled_job_ids": cancelled_job_ids,
                    }
                )
        return reconciled

    def claim_gray_job(
        self,
        *,
        job_id: str,
        release_id: str,
        worker_id: str,
        allowed_sender_ids: Sequence[str],
        gray_mode_enabled: bool,
        max_gray_jobs: int,
        lease_seconds: int = 90,
    ) -> dict[str, Any]:
        if not gray_mode_enabled:
            raise GrayJobClaimError(
                "gray_mode_disabled",
                "灰度模式未启用，拒绝领取任务",
            )
        if not job_id.strip():
            raise GrayJobClaimError("invalid_job_id", "job_id 不能为空")
        try:
            normalized_release_id = self._normalized_gray_release_id(
                release_id
            )
        except GrayReleaseError as exc:
            raise GrayJobClaimError(exc.reason, str(exc)) from exc
        if not worker_id.strip():
            raise GrayJobClaimError("invalid_worker_id", "worker_id 不能为空")
        if lease_seconds < 3:
            raise GrayJobClaimError(
                "invalid_lease",
                "lease_seconds 必须至少为 3",
            )
        if not 1 <= max_gray_jobs <= 3:
            raise GrayJobClaimError(
                "invalid_gray_job_limit",
                "max_gray_jobs 必须是 1 到 3",
            )
        if not any(
            str(sender_id).strip() for sender_id in allowed_sender_ids
        ):
            raise GrayJobClaimError(
                "empty_sender_allowlist",
                "灰度 sender_id 白名单为空，拒绝领取任务",
            )

        now = utc_now_datetime()
        now_text = now.isoformat()
        expires = (now + timedelta(seconds=lease_seconds)).isoformat()
        with self.transaction(immediate=True) as connection:
            _, authorization, row, _ = self._gray_release_claim_context(
                connection,
                release_id=normalized_release_id,
                job_id=job_id,
                allowed_sender_ids=allowed_sender_ids,
                max_gray_jobs=max_gray_jobs,
                now_text=now_text,
            )

            cursor = connection.execute(
                """
                UPDATE jobs
                SET processing_status = 'processing',
                    current_stage = 'processing',
                    attempt_count = attempt_count + 1,
                    lease_owner = ?,
                    lease_expires_at = ?,
                    last_error_kind = NULL,
                    last_error_stage = NULL,
                    last_error_message = NULL,
                    updated_at = ?
                WHERE job_id = ?
                  AND processing_status IN ('queued', 'retry_wait')
                  AND chat_type = 'direct'
                  AND sender_id = ?
                """,
                (
                    worker_id,
                    expires,
                    now_text,
                    job_id,
                    str(row["sender_id"]),
                ),
            )
            if cursor.rowcount != 1:
                raise GrayJobClaimError(
                    "claim_race_lost",
                    "灰度任务状态已变化，拒绝继续处理",
                )
            authorization_cursor = connection.execute(
                """
                UPDATE gray_release_authorizations
                SET status = 'claimed',
                    first_claimed_at = COALESCE(first_claimed_at, ?),
                    last_claimed_at = ?,
                    claim_count = claim_count + 1
                WHERE release_id = ?
                  AND job_id = ?
                  AND status IN ('authorized', 'claimed')
                """,
                (
                    now_text,
                    now_text,
                    normalized_release_id,
                    job_id,
                ),
            )
            if authorization_cursor.rowcount != 1:
                raise GrayJobClaimError(
                    "gray_authorization_update_failed",
                    "Gray Release 授权状态已变化，领取事务已回滚",
                )
            self._event(
                connection,
                job_id=job_id,
                event_type="claimed_gray",
                stage="processing",
                status="processing",
                detail={
                    "release_id": normalized_release_id,
                    "worker_id": worker_id,
                    "lease_expires_at": expires,
                    "authorization_status_before": str(
                        authorization["status"]
                    ),
                    "claim_number": int(authorization["claim_count"]) + 1,
                },
                created_at=now_text,
            )
            claimed = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if claimed is None:
                raise GrayJobClaimError(
                    "claim_result_missing",
                    "灰度任务领取后无法读取",
                )
            self._start_runtime_heartbeat_in_transaction(
                connection,
                job_id=job_id,
                worker_id=worker_id,
                claim_epoch=int(claimed["attempt_count"]),
                current_stage=str(claimed["current_stage"]),
                stage_deadline_at=expires,
                now=now_text,
            )
        if claimed is None:
            raise GrayJobClaimError(
                "claim_result_missing",
                "灰度任务领取后无法读取",
            )
        return dict(claimed)

    def mark_gray_waiting_review(
        self,
        *,
        job_id: str,
        release_id: str,
        worker_id: str,
        review_id: str,
    ) -> dict[str, Any]:
        if not review_id.strip():
            raise DatabaseError("review_id 不能为空")
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            row = connection.execute(
                """
                SELECT jobs.*, review_requests.status AS bound_review_status
                FROM jobs
                LEFT JOIN review_requests
                  ON review_requests.review_id = ?
                 AND review_requests.job_id = jobs.job_id
                WHERE jobs.job_id = ?
                """,
                (review_id, job_id),
            ).fetchone()
            if row is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            if str(row["processing_status"]) != "processing":
                raise DatabaseError("只有 processing 灰度任务可以等待审核")
            if str(row["lease_owner"] or "") != worker_id:
                raise DatabaseError(
                    f"任务 {job_id} 的租约不属于 Worker {worker_id}"
                )
            if str(row["bound_review_status"] or "") != "pending":
                raise DatabaseError("任务缺少匹配的 pending 审核请求")
            if str(row["review_status"]) != "pending":
                raise DatabaseError("任务审核状态不是 pending")
            authorization = connection.execute(
                """
                SELECT *
                FROM gray_release_authorizations
                WHERE release_id = ?
                  AND job_id = ?
                """,
                (release_id, job_id),
            ).fetchone()
            if authorization is None:
                raise DatabaseError(
                    "任务缺少匹配的 Gray Release 授权"
                )
            if str(authorization["status"]) != "claimed":
                raise DatabaseError(
                    "Gray Release 授权状态不是 claimed："
                    f"{authorization['status']}"
                )

            connection.execute(
                """
                UPDATE jobs
                SET current_stage = 'analysis_completed',
                    updated_at = ?
                WHERE job_id = ?
                """,
                (now, job_id),
            )
            self._event(
                connection,
                job_id=job_id,
                event_type="analysis_completed",
                stage="analysis_completed",
                status="draft",
                detail={
                    "review_id": review_id,
                    "release_id": release_id,
                },
                created_at=now,
            )
            connection.execute(
                """
                UPDATE jobs
                SET lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_error_kind = NULL,
                    last_error_stage = NULL,
                    last_error_message = NULL,
                    updated_at = ?
                WHERE job_id = ?
                """,
                (now, job_id),
            )
            self._close_runtime_heartbeat_in_transaction(
                connection,
                job_id=job_id,
                now=now,
            )
            authorization_cursor = connection.execute(
                """
                UPDATE gray_release_authorizations
                SET status = 'consumed',
                    consumed_at = ?
                WHERE release_id = ?
                  AND job_id = ?
                  AND status = 'claimed'
                """,
                (now, release_id, job_id),
            )
            if authorization_cursor.rowcount != 1:
                raise DatabaseError(
                    "Gray Release 授权消费失败，等待审核事务已回滚"
                )
            self._event(
                connection,
                job_id=job_id,
                event_type="gray_authorization_consumed",
                stage="analysis_completed",
                status="consumed",
                detail={
                    "release_id": release_id,
                    "review_id": review_id,
                },
                created_at=now,
            )
            updated = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            self._recover_incidents_in_transaction(
                connection,
                job=updated,
                recovery_stage="分析完成，正在整理笔记",
                now=now,
                include_final=True,
            )
        return dict(updated)

    def record_projection_blocked_gray_mode(self, *, job_id: str) -> None:
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            cursor = connection.execute(
                """
                UPDATE jobs
                SET projection_status = 'blocked',
                    updated_at = ?
                WHERE job_id = ?
                """,
                (now, job_id),
            )
            if cursor.rowcount != 1:
                raise DatabaseError(f"任务不存在：{job_id}")
            row = connection.execute(
                "SELECT current_stage FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            self._event(
                connection,
                job_id=job_id,
                event_type="projection_blocked_gray_mode",
                stage=str(row["current_stage"]),
                status="blocked",
                detail={"reason": "gray_mode"},
                created_at=now,
            )

    def renew_lease(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_seconds: int = 90,
    ) -> str:
        now = utc_now_datetime()
        expires = (now + timedelta(seconds=lease_seconds)).isoformat()
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs
                SET lease_expires_at = ?, updated_at = ?
                WHERE job_id = ?
                  AND processing_status = 'processing'
                  AND lease_owner = ?
                """,
                (expires, now.isoformat(), job_id, worker_id),
            )
            if cursor.rowcount != 1:
                raise DatabaseError(
                    f"任务 {job_id} 的租约不属于 Worker {worker_id}"
                )
            connection.execute(
                """
                UPDATE job_runtime_heartbeats
                SET last_heartbeat_at = ?,
                    stage_deadline_at = ?,
                    recovery_state = 'active',
                    updated_at = ?
                WHERE job_id = ?
                  AND worker_id = ?
                  AND recovery_state != 'closed'
                """,
                (
                    now.isoformat(),
                    expires,
                    now.isoformat(),
                    job_id,
                    worker_id,
                ),
            )
        return expires

    def update_job_state(
        self,
        *,
        job_id: str,
        event_type: str = "state_changed",
        detail: Mapping[str, Any] | None = None,
        **changes: Any,
    ) -> dict[str, Any]:
        if not changes:
            job = self.get_job(job_id)
            if job is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            return job
        unsupported = sorted(set(changes) - JOB_STATE_FIELDS)
        if unsupported:
            raise DatabaseError(
                "不允许更新的任务字段：" + "、".join(unsupported)
            )
        assignments = ", ".join(f"{field} = ?" for field in changes)
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            cursor = connection.execute(
                f"""
                UPDATE jobs
                SET {assignments}, updated_at = ?
                WHERE job_id = ?
                """,
                (*changes.values(), now, job_id),
            )
            if cursor.rowcount != 1:
                raise DatabaseError(f"任务不存在：{job_id}")
            stage = str(changes.get("current_stage") or "state")
            status = str(changes.get("analysis_status") or "updated")
            self._event(
                connection,
                job_id=job_id,
                event_type=event_type,
                stage=stage,
                status=status,
                detail=detail or changes,
                created_at=now,
            )
            if "current_stage" in changes:
                connection.execute(
                    """
                    UPDATE job_runtime_heartbeats
                    SET current_stage = ?,
                        stage_started_at = ?,
                        updated_at = ?
                    WHERE job_id = ?
                      AND recovery_state != 'closed'
                    """,
                    (
                        str(changes["current_stage"]),
                        now,
                        now,
                        job_id,
                    ),
                )
            updated = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if (
                "current_stage" in changes
                and str(changes["current_stage"])
                not in {"retry_wait", "failed"}
                and str(updated["processing_status"]) == "processing"
            ):
                self._recover_incidents_in_transaction(
                    connection,
                    job=updated,
                    recovery_stage=str(changes["current_stage"]),
                    now=now,
                )
        return dict(updated)

    def complete_job(self, *, job_id: str, stage: str = "complete") -> None:
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            self._complete_job_in_transaction(
                connection,
                job_id=job_id,
                stage=stage,
                now=now,
            )

    def _complete_job_in_transaction(
        self,
        connection: sqlite3.Connection,
        *,
        job_id: str,
        stage: str,
        now: str,
        detail: Mapping[str, Any] | None = None,
        skip_if_completed: bool = False,
    ) -> bool:
        row = connection.execute(
            """
            SELECT processing_status
            FROM jobs
            WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
        if row is None:
            raise DatabaseError(f"任务不存在：{job_id}")
        if skip_if_completed and str(row["processing_status"]) == "completed":
            return False
        connection.execute(
            """
            UPDATE jobs
            SET processing_status = 'completed',
                current_stage = ?,
                lease_owner = NULL,
                lease_expires_at = NULL,
                last_error_kind = NULL,
                last_error_stage = NULL,
                last_error_message = NULL,
                updated_at = ?
            WHERE job_id = ?
            """,
            (stage, now, job_id),
        )
        self._event(
            connection,
            job_id=job_id,
            event_type="processing_completed",
            stage=stage,
            status="completed",
            detail=detail,
            created_at=now,
        )
        self._close_runtime_heartbeat_in_transaction(
            connection,
            job_id=job_id,
            now=now,
        )
        updated = connection.execute(
            "SELECT * FROM jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        self._recover_incidents_in_transaction(
            connection,
            job=updated,
            recovery_stage=stage,
            now=now,
            include_final=True,
        )
        return True

    def list_stale_projection_completions(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT
                    job_id,
                    processing_status,
                    current_stage,
                    projection_status,
                    lease_owner,
                    lease_expires_at,
                    updated_at
                FROM jobs
                WHERE projection_status = 'committed'
                  AND current_stage = 'projection_committed'
                  AND processing_status IN (
                      'queued',
                      'processing',
                      'retry_wait'
                  )
                ORDER BY job_id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def repair_stale_projection_completions(self) -> list[str]:
        now = utc_now()
        repaired: list[str] = []
        with self.transaction(immediate=True) as connection:
            rows = connection.execute(
                """
                SELECT job_id
                FROM jobs
                WHERE projection_status = 'committed'
                  AND current_stage = 'projection_committed'
                  AND processing_status IN (
                      'queued',
                      'processing',
                      'retry_wait'
                  )
                ORDER BY job_id
                """
            ).fetchall()
            for row in rows:
                job_id = str(row["job_id"])
                changed = self._complete_job_in_transaction(
                    connection,
                    job_id=job_id,
                    stage="projection_committed",
                    now=now,
                    detail={
                        "reason": "repair_stale_projection_completion",
                    },
                    skip_if_completed=True,
                )
                if changed:
                    repaired.append(job_id)
        return repaired

    def list_invalid_waiting_reviews(self) -> list[dict[str, Any]]:
        """Return jobs that claim review readiness without a frozen PDF."""
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT
                    jobs.job_id,
                    jobs.current_stage,
                    jobs.review_status,
                    COALESCE(metric.personal_note_status, '')
                        AS personal_note_status
                FROM jobs
                LEFT JOIN production_candidate_metrics AS metric
                  ON metric.job_id = jobs.job_id
                WHERE jobs.current_stage = 'waiting_review'
                  AND (
                    COALESCE(metric.personal_note_status, '')
                        != 'candidate_ready'
                    OR NOT EXISTS (
                        SELECT 1
                        FROM review_deliveries AS delivery
                        WHERE delivery.job_id = jobs.job_id
                          AND length(delivery.candidate_sha256) = 64
                          AND length(COALESCE(delivery.pdf_sha256, '')) = 64
                          AND delivery.status IN (
                            'rendered',
                            'queued',
                            'accepted_by_provider',
                            'delivery_uncertain'
                          )
                    )
                  )
                ORDER BY jobs.job_id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def repair_invalid_waiting_reviews(self) -> list[str]:
        """Restore the review state invariant without generating content."""
        now = utc_now()
        repaired: list[str] = []
        with self.transaction(immediate=True) as connection:
            rows = connection.execute(
                """
                SELECT
                    jobs.job_id,
                    COALESCE(metric.personal_note_status, '')
                        AS personal_note_status
                FROM jobs
                LEFT JOIN production_candidate_metrics AS metric
                  ON metric.job_id = jobs.job_id
                WHERE jobs.current_stage = 'waiting_review'
                  AND (
                    COALESCE(metric.personal_note_status, '')
                        != 'candidate_ready'
                    OR NOT EXISTS (
                        SELECT 1
                        FROM review_deliveries AS delivery
                        WHERE delivery.job_id = jobs.job_id
                          AND length(delivery.candidate_sha256) = 64
                          AND length(COALESCE(delivery.pdf_sha256, '')) = 64
                          AND delivery.status IN (
                            'rendered',
                            'queued',
                            'accepted_by_provider',
                            'delivery_uncertain'
                          )
                    )
                  )
                ORDER BY jobs.job_id
                """
            ).fetchall()
            for row in rows:
                job_id = str(row["job_id"])
                candidate_ready = (
                    str(row["personal_note_status"]) == "candidate_ready"
                )
                next_stage = (
                    "personal_candidate_ready"
                    if candidate_ready
                    else "personal_failed"
                )
                next_review_status = (
                    "pending" if candidate_ready else "needs_revision"
                )
                connection.execute(
                    """
                    UPDATE jobs
                    SET current_stage = ?,
                        review_status = ?,
                        updated_at = ?
                    WHERE job_id = ?
                      AND current_stage = 'waiting_review'
                    """,
                    (next_stage, next_review_status, now, job_id),
                )
                if not candidate_ready:
                    connection.execute(
                        """
                        UPDATE review_requests
                        SET status = 'needs_revision', updated_at = ?
                        WHERE job_id = ? AND status = 'pending'
                        """,
                        (now, job_id),
                    )
                self._event(
                    connection,
                    job_id=job_id,
                    event_type="waiting_review_invariant_repaired",
                    stage=next_stage,
                    status=next_review_status,
                    detail={
                        "personal_note_status": str(
                            row["personal_note_status"]
                        ),
                        "vault_projection_requested": False,
                    },
                    created_at=now,
                )
                self._close_runtime_heartbeat_in_transaction(
                    connection,
                    job_id=job_id,
                    now=now,
                )
                repaired.append(job_id)
        return repaired

    def fail_job(
        self,
        *,
        job_id: str,
        error_kind: str,
        error_stage: str,
        error_message: str,
    ) -> None:
        now = utc_now()
        safe_kind = sanitize_notification_text(error_kind, maximum=120)
        safe_stage = sanitize_notification_text(error_stage, maximum=120)
        safe_message = sanitize_notification_text(
            error_message,
            maximum=2_000,
        )
        with self.transaction(immediate=True) as connection:
            cursor = connection.execute(
                """
                UPDATE jobs
                SET processing_status = 'failed',
                    current_stage = 'failed',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_error_kind = ?,
                    last_error_stage = ?,
                    last_error_message = ?,
                    updated_at = ?
                WHERE job_id = ?
                """,
                (safe_kind, safe_stage, safe_message, now, job_id),
            )
            if cursor.rowcount != 1:
                raise DatabaseError(f"任务不存在：{job_id}")
            self._event(
                connection,
                job_id=job_id,
                event_type="failed",
                stage=safe_stage,
                status="failed",
                detail={"kind": safe_kind, "message": safe_message},
                created_at=now,
            )
            self._close_runtime_heartbeat_in_transaction(
                connection,
                job_id=job_id,
                now=now,
            )
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            self._finalize_open_incidents_in_transaction(
                connection,
                job_id=job_id,
                now=now,
            )
            self._record_failure_incident_in_transaction(
                connection,
                job=job,
                error_kind=safe_kind,
                error_stage=safe_stage,
                error_message=safe_message,
                retry_delay_seconds=None,
                final=True,
                now=now,
            )

    def schedule_retry(
        self,
        *,
        job_id: str,
        error_stage: str,
        error_message: str,
        retryable: bool = True,
        delay_seconds: int | None = None,
    ) -> bool:
        now = utc_now_datetime()
        safe_stage = sanitize_notification_text(error_stage, maximum=120)
        safe_message = sanitize_notification_text(
            error_message,
            maximum=2_000,
        )
        with self.transaction(immediate=True) as connection:
            row = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            attempt_count = int(row["attempt_count"])
            exhausted = attempt_count >= int(row["max_attempts"])
            if not retryable or exhausted:
                connection.execute(
                    """
                    UPDATE jobs
                    SET processing_status = 'failed',
                        current_stage = 'failed',
                        analysis_status = CASE
                            WHEN analysis_status = 'analyzing' THEN 'failed'
                            ELSE analysis_status
                        END,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        last_error_kind = ?,
                        last_error_stage = ?,
                        last_error_message = ?,
                        updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        "non_retryable" if not retryable else "retry_exhausted",
                        safe_stage,
                        safe_message,
                        now.isoformat(),
                        job_id,
                    ),
                )
                self._release_gray_claims_after_attempt_in_transaction(
                    connection,
                    job_id=job_id,
                    retry_allowed=False,
                    now=now.isoformat(),
                )
                self._event(
                    connection,
                    job_id=job_id,
                    event_type="retry_rejected",
                    stage=safe_stage,
                    status="failed",
                    detail={
                        "retryable": retryable,
                        "attempt_count": attempt_count,
                    },
                    created_at=now.isoformat(),
                )
                self._close_runtime_heartbeat_in_transaction(
                    connection,
                    job_id=job_id,
                    now=now.isoformat(),
                )
                failed_job = connection.execute(
                    "SELECT * FROM jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if failed_job is None:
                    raise DatabaseError(f"任务不存在：{job_id}")
                self._finalize_open_incidents_in_transaction(
                    connection,
                    job_id=job_id,
                    now=now.isoformat(),
                )
                self._record_failure_incident_in_transaction(
                    connection,
                    job=failed_job,
                    error_kind=(
                        "non_retryable"
                        if not retryable
                        else "retryable"
                    ),
                    error_stage=safe_stage,
                    error_message=safe_message,
                    retry_delay_seconds=None,
                    final=True,
                    now=now.isoformat(),
                )
                return False

            delay = (
                max(0, delay_seconds)
                if delay_seconds is not None
                else RETRY_DELAYS_SECONDS[
                    min(max(attempt_count - 1, 0), len(RETRY_DELAYS_SECONDS) - 1)
                ]
            )
            available_at = (now + timedelta(seconds=delay)).isoformat()
            connection.execute(
                """
                UPDATE jobs
                SET processing_status = 'retry_wait',
                    current_stage = 'retry_wait',
                    analysis_status = CASE
                        WHEN analysis_status = 'analyzing' THEN 'failed'
                        ELSE analysis_status
                    END,
                    available_at = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_error_kind = 'retryable',
                    last_error_stage = ?,
                    last_error_message = ?,
                    updated_at = ?
                WHERE job_id = ?
                """,
                (
                    available_at,
                    safe_stage,
                    safe_message,
                    now.isoformat(),
                    job_id,
                ),
            )
            self._release_gray_claims_after_attempt_in_transaction(
                connection,
                job_id=job_id,
                retry_allowed=True,
                now=now.isoformat(),
            )
            self._event(
                connection,
                job_id=job_id,
                event_type="retry_scheduled",
                stage=safe_stage,
                status="retry_wait",
                detail={"delay_seconds": delay, "attempt_count": attempt_count},
                created_at=now.isoformat(),
            )
            self._close_runtime_heartbeat_in_transaction(
                connection,
                job_id=job_id,
                now=now.isoformat(),
            )
            retry_job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if retry_job is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            self._record_failure_incident_in_transaction(
                connection,
                job=retry_job,
                error_kind="retryable",
                error_stage=safe_stage,
                error_message=safe_message,
                retry_delay_seconds=delay,
                final=False,
                now=now.isoformat(),
            )
        return True

    def _release_gray_claims_after_attempt_in_transaction(
        self,
        connection: sqlite3.Connection,
        *,
        job_id: str,
        retry_allowed: bool,
        now: str,
    ) -> None:
        claimed = connection.execute(
            """
            SELECT release_id, retry_allowed
            FROM gray_release_authorizations
            WHERE job_id = ?
              AND status = 'claimed'
            ORDER BY release_id
            """,
            (job_id,),
        ).fetchall()
        for authorization in claimed:
            can_retry_with_release = (
                retry_allowed and bool(authorization["retry_allowed"])
            )
            next_status = (
                "authorized" if can_retry_with_release else "cancelled"
            )
            connection.execute(
                """
                UPDATE gray_release_authorizations
                SET status = ?,
                    cancelled_at = CASE
                        WHEN ? = 'cancelled' THEN ?
                        ELSE NULL
                    END
                WHERE release_id = ?
                  AND job_id = ?
                  AND status = 'claimed'
                """,
                (
                    next_status,
                    next_status,
                    now,
                    str(authorization["release_id"]),
                    job_id,
                ),
            )
            self._event(
                connection,
                job_id=job_id,
                event_type=(
                    "gray_authorization_released_for_retry"
                    if can_retry_with_release
                    else "gray_authorization_cancelled"
                ),
                stage="gray_release",
                status=next_status,
                detail={
                    "release_id": str(authorization["release_id"]),
                    "reason": (
                        "retry_scheduled"
                        if can_retry_with_release
                        else "attempt_finished_without_retry"
                    ),
                },
                created_at=now,
            )

    def retry_failed_job(self, *, job_id: str) -> bool:
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            row = connection.execute(
                """
                SELECT processing_status, attempt_count, max_attempts
                FROM jobs
                WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
            if row is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            if row["processing_status"] != "failed":
                raise DatabaseError("只有 failed 任务可以人工重试")
            if int(row["attempt_count"]) >= int(row["max_attempts"]):
                return False
            connection.execute(
                """
                UPDATE jobs
                SET processing_status = 'queued',
                    current_stage = 'manual_retry',
                    available_at = ?,
                    last_error_kind = NULL,
                    last_error_stage = NULL,
                    last_error_message = NULL,
                    updated_at = ?
                WHERE job_id = ?
                """,
                (now, now, job_id),
            )
            self._event(
                connection,
                job_id=job_id,
                event_type="manual_retry",
                stage="queue",
                status="queued",
                created_at=now,
            )
        return True

    def reopen_failed_job_after_fix(
        self,
        *,
        job_id: str,
        expected_error_stage: str,
        reason: str,
        reuse_upstream: bool,
    ) -> dict[str, Any]:
        """Reopen an exhausted failure after a verified implementation fix.

        This is deliberately separate from ordinary retry. It requires the
        operator to bind the recovery to the observed failure stage and, when
        requested, verifies that reusable Evidence is still attached.
        """
        normalized_stage = sanitize_notification_text(
            expected_error_stage, maximum=120
        )
        normalized_reason = sanitize_notification_text(reason, maximum=500)
        if not normalized_stage:
            raise DatabaseError("恢复阶段不能为空")
        if not normalized_reason:
            raise DatabaseError("恢复原因不能为空")
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            row = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            if str(row["processing_status"]) != "failed":
                raise DatabaseError("只有 failed 任务可以执行修复后恢复")
            if str(row["last_error_stage"] or "") != normalized_stage:
                raise DatabaseError("任务失败阶段与恢复阶段不匹配")
            if str(row["projection_status"]) == "committed":
                raise DatabaseError("已投影任务禁止重新进入处理链")
            if reuse_upstream and not all(
                str(row[field] or "").strip()
                for field in (
                    "runtime_item_relative_path",
                    "source_id",
                    "current_artifact_hash",
                )
            ):
                raise DatabaseError("任务缺少可复用的 Evidence 绑定")
            connection.execute(
                """
                UPDATE jobs
                SET processing_status = 'queued',
                    current_stage = 'recovery_queued',
                    attempt_count = 0,
                    available_at = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    last_error_kind = NULL,
                    last_error_stage = NULL,
                    last_error_message = NULL,
                    download_error_type = NULL,
                    updated_at = ?
                WHERE job_id = ?
                """,
                (now, now, job_id),
            )
            self._event(
                connection,
                job_id=job_id,
                event_type="reopened_after_verified_fix",
                stage=normalized_stage,
                status="queued",
                detail={
                    "reason": normalized_reason,
                    "reuse_upstream": bool(reuse_upstream),
                    "attempt_budget_reset": True,
                },
                created_at=now,
            )
            updated = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        return dict(updated)

    def bind_analysis_artifacts(
        self,
        *,
        job_id: str,
        draft_sha256: str,
        evidence_manifest_hash: str,
        analyzer_version: str,
        prompt_version: str,
        schema_version: str,
    ) -> None:
        new_bindings = {
            "draft_sha256": draft_sha256,
            "evidence_manifest_hash": evidence_manifest_hash,
            "analyzer_version": analyzer_version,
            "prompt_version": prompt_version,
            "schema_version": schema_version,
        }
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            changed = any(
                job[field] is not None and str(job[field]) != value
                for field, value in new_bindings.items()
            )
            if changed:
                connection.execute(
                    """
                    UPDATE review_requests
                    SET status = 'expired',
                        resolved_at = ?,
                        updated_at = ?
                    WHERE job_id = ? AND status = 'pending'
                    """,
                    (now, now, job_id),
                )
            connection.execute(
                """
                UPDATE jobs
                SET draft_sha256 = ?,
                    evidence_manifest_hash = ?,
                    analyzer_version = ?,
                    prompt_version = ?,
                    schema_version = ?,
                    analysis_status = 'draft',
                    review_status = ?,
                    updated_at = ?
                WHERE job_id = ?
                """,
                (
                    draft_sha256,
                    evidence_manifest_hash,
                    analyzer_version,
                    prompt_version,
                    schema_version,
                    "expired" if changed else "not_requested",
                    now,
                    job_id,
                ),
            )

    @staticmethod
    def _review_values(job: sqlite3.Row) -> dict[str, str]:
        result: dict[str, str] = {}
        for field in REVIEW_BINDING_FIELDS:
            value = job[field]
            if value is None or not str(value):
                raise ReviewBindingError(f"任务缺少审核绑定字段：{field}")
            result[field] = str(value)
        return result

    def create_review(
        self,
        *,
        job_id: str,
        object_kind: str = "source_note",
        object_id: str,
        review_id: str | None = None,
    ) -> str:
        if object_kind != "source_note":
            raise DatabaseError("P0 只允许审核 source_note")
        now = utc_now()
        resolved = review_id or f"REV-{uuid.uuid4().hex[:20].upper()}"
        with self.transaction(immediate=True) as connection:
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise DatabaseError(f"任务不存在：{job_id}")
            bindings = self._review_values(job)
            connection.execute(
                """
                UPDATE review_requests
                SET status = 'expired',
                    resolved_at = ?,
                    updated_at = ?
                WHERE job_id = ?
                  AND object_kind = ?
                  AND object_id = ?
                  AND status = 'pending'
                """,
                (now, now, job_id, object_kind, object_id),
            )
            connection.execute(
                """
                INSERT INTO review_requests(
                    review_id,
                    job_id,
                    object_kind,
                    object_id,
                    draft_sha256,
                    evidence_manifest_hash,
                    analyzer_version,
                    prompt_version,
                    schema_version,
                    target_profile_id,
                    target_root_snapshot,
                    status,
                    created_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    resolved,
                    job_id,
                    object_kind,
                    object_id,
                    bindings["draft_sha256"],
                    bindings["evidence_manifest_hash"],
                    bindings["analyzer_version"],
                    bindings["prompt_version"],
                    bindings["schema_version"],
                    bindings["target_profile_id"],
                    bindings["target_root_snapshot"],
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE jobs
                SET review_status = 'pending', updated_at = ?
                WHERE job_id = ?
                """,
                (now, job_id),
            )
        return resolved

    def resolve_review(
        self,
        *,
        review_id: str,
        decision: str,
        reviewer_id: str,
        bindings: Mapping[str, str],
        decision_note: str | None = None,
    ) -> dict[str, Any]:
        allowed = {"approved", "rejected", "needs_revision"}
        if decision not in allowed:
            raise DatabaseError(f"审核决定无效：{decision}")
        now = utc_now()
        mismatch_reason: str | None = None
        result: dict[str, Any] | None = None
        with self.transaction(immediate=True) as connection:
            review = connection.execute(
                "SELECT * FROM review_requests WHERE review_id = ?",
                (review_id,),
            ).fetchone()
            if review is None:
                raise DatabaseError(f"审核请求不存在：{review_id}")
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (review["job_id"],),
            ).fetchone()
            if job is None:
                raise DatabaseError(f"审核任务不存在：{review['job_id']}")

            for field in REVIEW_BINDING_FIELDS:
                supplied = bindings.get(field)
                review_value = str(review[field])
                job_value = str(job[field])
                if supplied != review_value or job_value != review_value:
                    mismatch_reason = f"审核绑定字段已变化：{field}"
                    break

            if mismatch_reason:
                connection.execute(
                    """
                    UPDATE review_requests
                    SET status = 'expired',
                        decision_note = ?,
                        resolved_at = ?,
                        updated_at = ?
                    WHERE review_id = ?
                    """,
                    (mismatch_reason, now, now, review_id),
                )
                connection.execute(
                    """
                    UPDATE jobs
                    SET review_status = 'expired',
                        projection_status = 'blocked',
                        updated_at = ?
                    WHERE job_id = ?
                    """,
                    (now, review["job_id"]),
                )
            elif review["status"] == decision:
                result = dict(review)
            elif review["status"] != "pending":
                raise DatabaseError(
                    f"审核请求不是 pending：{review['status']}"
                )
            else:
                connection.execute(
                    """
                    UPDATE review_requests
                    SET status = ?,
                        reviewer_id = ?,
                        decision_note = ?,
                        resolved_at = ?,
                        updated_at = ?
                    WHERE review_id = ?
                    """,
                    (
                        decision,
                        reviewer_id,
                        decision_note,
                        now,
                        now,
                        review_id,
                    ),
                )
                connection.execute(
                    """
                    UPDATE jobs
                    SET review_status = ?,
                        projection_status = ?,
                        updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        decision,
                        "eligible" if decision == "approved" else "blocked",
                        now,
                        review["job_id"],
                    ),
                )
                updated = connection.execute(
                    "SELECT * FROM review_requests WHERE review_id = ?",
                    (review_id,),
                ).fetchone()
                result = dict(updated)
        if mismatch_reason:
            raise ReviewBindingError(mismatch_reason)
        if result is None:
            raise DatabaseError("审核未产生结果")
        return result

    def approve_review(
        self,
        *,
        review_id: str,
        reviewer_id: str,
        bindings: Mapping[str, str],
        decision_note: str | None = None,
    ) -> dict[str, Any]:
        return self.resolve_review(
            review_id=review_id,
            decision="approved",
            reviewer_id=reviewer_id,
            bindings=bindings,
            decision_note=decision_note,
        )

    def review_bindings(self, review_id: str) -> dict[str, str]:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM review_requests WHERE review_id = ?",
                (review_id,),
            ).fetchone()
        if row is None:
            raise DatabaseError(f"审核请求不存在：{review_id}")
        return {field: str(row[field]) for field in REVIEW_BINDING_FIELDS}

    def get_review(self, review_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM review_requests WHERE review_id = ?",
                (review_id,),
            ).fetchone()
        return dict(row) if row else None

    def pending_reviews(
        self,
        *,
        job_id: str | None = None,
        conversation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["review_requests.status = 'pending'"]
        values: list[str] = []
        if job_id:
            clauses.append("review_requests.job_id = ?")
            values.append(job_id)
        if conversation_id:
            clauses.append("jobs.conversation_id = ?")
            values.append(conversation_id)
        query = f"""
            SELECT review_requests.*
            FROM review_requests
            JOIN jobs ON jobs.job_id = review_requests.job_id
            WHERE {' AND '.join(clauses)}
            ORDER BY review_requests.created_at, review_requests.review_id
        """
        with self.connect() as connection:
            rows = connection.execute(query, values).fetchall()
        return [dict(row) for row in rows]

    def select_pending_review(
        self,
        *,
        job_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        rows = self.pending_reviews(
            job_id=job_id,
            conversation_id=conversation_id,
        )
        if not rows:
            target = job_id or conversation_id or "当前范围"
            raise DatabaseError(f"没有待审核任务：{target}")
        if len(rows) != 1:
            raise DatabaseError(
                "存在多个待审核任务，必须明确指定 Job ID"
            )
        return rows[0]

    @staticmethod
    def _assert_review_matches_job(
        review: sqlite3.Row,
        job: sqlite3.Row,
    ) -> None:
        for field in REVIEW_BINDING_FIELDS:
            if str(review[field]) != str(job[field]):
                raise ReviewBindingError(f"审核绑定字段已变化：{field}")

    def create_projection_operation(
        self,
        *,
        operation_id: str,
        projection_key: str,
        review_id: str,
        target_relative_path: str,
        temp_relative_path: str,
        expected_previous_sha256: str | None = None,
        projection_kind: str = "audit_source_note",
        candidate_sha256: str | None = None,
    ) -> dict[str, Any]:
        if projection_kind not in {
            "audit_source_note",
            "personal_source_note",
        }:
            raise ProjectionStateError(f"未知投影类型：{projection_kind}")
        if projection_kind == "audit_source_note" and candidate_sha256 is not None:
            raise ProjectionStateError("Audit 投影不得绑定 Personal 候选哈希")
        if projection_kind == "personal_source_note" and not candidate_sha256:
            raise ProjectionStateError("Personal 投影必须绑定候选 SHA-256")
        if Path(target_relative_path).is_absolute() or target_relative_path.startswith(
            "../"
        ):
            raise ProjectionStateError("投影目标必须是 Vault 内相对路径")
        if Path(temp_relative_path).is_absolute() or temp_relative_path.startswith(
            "../"
        ):
            raise ProjectionStateError("投影临时文件必须是 Vault 内相对路径")
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            existing = connection.execute(
                "SELECT * FROM projection_operations WHERE projection_key = ?",
                (projection_key,),
            ).fetchone()
            if existing is not None:
                expected = {
                    "operation_id": operation_id,
                    "review_id": review_id,
                    "target_relative_path": target_relative_path,
                    "temp_relative_path": temp_relative_path,
                    "projection_kind": projection_kind,
                    "candidate_sha256": candidate_sha256,
                }
                if any(
                    (None if existing[key] is None else str(existing[key])) != value
                    for key, value in expected.items()
                ):
                    raise ProjectionStateError("projection_key 与既有操作冲突")
                return dict(existing)

            review = connection.execute(
                "SELECT * FROM review_requests WHERE review_id = ?",
                (review_id,),
            ).fetchone()
            if review is None:
                raise ProjectionStateError(f"审核请求不存在：{review_id}")
            if review["status"] != "approved":
                raise ProjectionStateError("只有 approved Source Note 可以投影")
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (review["job_id"],),
            ).fetchone()
            if job is None:
                raise ProjectionStateError(f"任务不存在：{review['job_id']}")
            self._assert_review_matches_job(review, job)
            if projection_kind == "personal_source_note":
                approval = connection.execute(
                    """
                    SELECT * FROM personal_candidate_approvals
                    WHERE review_id = ?
                    """,
                    (review_id,),
                ).fetchone()
                if approval is None:
                    raise ProjectionStateError("Personal 候选尚未绑定人工批准记录")
                if (
                    str(approval["job_id"]) != str(review["job_id"])
                    or str(approval["source_id"]) != str(review["object_id"])
                    or str(approval["candidate_sha256"]) != candidate_sha256
                ):
                    raise ProjectionStateError("Personal 候选批准绑定不匹配")
            if (
                str(job["target_mode"]) != "default_write"
                or str(job["target_projection_policy"])
                not in {"source_note_only", "approved_source_only"}
            ):
                raise ProjectionStateError("冻结目标不允许 P0 Source Note 投影")
            connection.execute(
                """
                INSERT INTO projection_operations(
                    operation_id,
                    projection_key,
                    job_id,
                    review_id,
                    target_profile_id,
                    target_root_snapshot,
                    target_relative_path,
                    draft_sha256,
                    expected_previous_sha256,
                    projection_kind,
                    candidate_sha256,
                    status,
                    temp_relative_path,
                    created_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'planned', ?, ?, ?)
                """,
                (
                    operation_id,
                    projection_key,
                    review["job_id"],
                    review_id,
                    review["target_profile_id"],
                    review["target_root_snapshot"],
                    target_relative_path,
                    review["draft_sha256"],
                    expected_previous_sha256,
                    projection_kind,
                    candidate_sha256,
                    temp_relative_path,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE jobs
                SET projection_status = 'planned',
                    current_stage = 'projection_planned',
                    updated_at = ?
                WHERE job_id = ?
                """,
                (now, review["job_id"]),
            )
            self._event(
                connection,
                job_id=str(review["job_id"]),
                event_type="projection_planned",
                stage="projection",
                status="planned",
                detail={
                    "operation_id": operation_id,
                    "target_relative_path": target_relative_path,
                },
                created_at=now,
            )
            created = connection.execute(
                "SELECT * FROM projection_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return dict(created)

    def get_projection_operation(self, operation_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM projection_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_projection_operations(
        self,
        *,
        statuses: Sequence[str] | None = None,
        projection_kind: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[str] = []
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            values.extend(statuses)
        if projection_kind is not None:
            clauses.append("projection_kind = ?")
            values.append(projection_kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT *
                FROM projection_operations
                {where}
                ORDER BY created_at, operation_id
                """,
                tuple(values),
            ).fetchall()
        return [dict(row) for row in rows]

    def bind_personal_candidate_approval(
        self,
        *,
        review_id: str,
        job_id: str,
        source_id: str,
        candidate_relative_path: str,
        candidate_sha256: str,
        candidate_record_sha256: str,
    ) -> dict[str, Any]:
        relative = Path(candidate_relative_path)
        if relative.is_absolute() or ".." in relative.parts:
            raise ProjectionStateError(
                "Personal 候选路径必须是 runtime 内安全相对路径"
            )
        for label, value in (
            ("candidate_sha256", candidate_sha256),
            ("candidate_record_sha256", candidate_record_sha256),
        ):
            if not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ProjectionStateError(f"{label} 不是有效 SHA-256")
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            existing = connection.execute(
                """
                SELECT * FROM personal_candidate_approvals
                WHERE review_id = ? OR job_id = ?
                """,
                (review_id, job_id),
            ).fetchone()
            expected = {
                "review_id": review_id,
                "job_id": job_id,
                "source_id": source_id,
                "candidate_relative_path": candidate_relative_path,
                "candidate_sha256": candidate_sha256,
                "candidate_record_sha256": candidate_record_sha256,
            }
            if existing is not None:
                if any(str(existing[key]) != value for key, value in expected.items()):
                    raise ProjectionStateError(
                        "Personal 候选批准记录与既有不可变绑定冲突"
                    )
                return dict(existing)
            review = connection.execute(
                "SELECT * FROM review_requests WHERE review_id = ?",
                (review_id,),
            ).fetchone()
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if review is None or job is None:
                raise ProjectionStateError("Personal 候选对应的审核或任务不存在")
            if review["status"] != "approved":
                raise ProjectionStateError("Personal 候选必须先通过人工审核")
            if (
                str(review["job_id"]) != job_id
                or str(review["object_id"]) != source_id
                or str(job["source_id"]) != source_id
            ):
                raise ProjectionStateError("Personal 候选审核、任务与来源不匹配")
            self._assert_review_matches_job(review, job)
            reviewer_id = str(review["reviewer_id"] or "").strip()
            approved_at = str(review["resolved_at"] or "").strip()
            if not reviewer_id or not approved_at:
                raise ProjectionStateError("审核缺少人工批准人或批准时间")
            connection.execute(
                """
                INSERT INTO personal_candidate_approvals(
                    review_id,
                    job_id,
                    source_id,
                    candidate_relative_path,
                    candidate_sha256,
                    candidate_record_sha256,
                    approved_by,
                    approved_at,
                    bound_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    review_id,
                    job_id,
                    source_id,
                    candidate_relative_path,
                    candidate_sha256,
                    candidate_record_sha256,
                    reviewer_id,
                    approved_at,
                    now,
                ),
            )
            created = connection.execute(
                """
                SELECT * FROM personal_candidate_approvals
                WHERE review_id = ?
                """,
                (review_id,),
            ).fetchone()
        return dict(created)

    def get_personal_candidate_approval(
        self,
        review_id: str,
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM personal_candidate_approvals
                WHERE review_id = ?
                """,
                (review_id,),
            ).fetchone()
        return dict(row) if row else None

    def mark_projection_file_written(
        self,
        *,
        operation_id: str,
        written_sha256: str,
    ) -> dict[str, Any]:
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            operation = connection.execute(
                "SELECT * FROM projection_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if operation is None:
                raise ProjectionStateError(f"投影操作不存在：{operation_id}")
            if operation["status"] == "file_written":
                if str(operation["written_sha256"]) != written_sha256:
                    raise ProjectionStateError("已写入文件的哈希发生变化")
                return dict(operation)
            if operation["status"] == "committed":
                if str(operation["written_sha256"]) != written_sha256:
                    raise ProjectionStateError("已提交文件的哈希发生变化")
                return dict(operation)
            if operation["status"] != "planned":
                raise ProjectionStateError(
                    f"投影状态不能进入 file_written：{operation['status']}"
                )
            connection.execute(
                """
                UPDATE projection_operations
                SET status = 'file_written',
                    written_sha256 = ?,
                    error_message = NULL,
                    updated_at = ?
                WHERE operation_id = ?
                """,
                (written_sha256, now, operation_id),
            )
            connection.execute(
                """
                UPDATE jobs
                SET projection_status = 'file_written',
                    current_stage = 'projection_file_written',
                    updated_at = ?
                WHERE job_id = ?
                """,
                (now, operation["job_id"]),
            )
            self._event(
                connection,
                job_id=str(operation["job_id"]),
                event_type="projection_file_written",
                stage="projection",
                status="file_written",
                detail={
                    "operation_id": operation_id,
                    "written_sha256": written_sha256,
                },
                created_at=now,
            )
            updated = connection.execute(
                "SELECT * FROM projection_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return dict(updated)

    def mark_projection_conflict(
        self,
        *,
        operation_id: str,
        message: str,
    ) -> dict[str, Any]:
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            operation = connection.execute(
                "SELECT * FROM projection_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if operation is None:
                raise ProjectionStateError(f"投影操作不存在：{operation_id}")
            connection.execute(
                """
                UPDATE projection_operations
                SET status = 'conflict',
                    error_message = ?,
                    updated_at = ?
                WHERE operation_id = ?
                """,
                (message, now, operation_id),
            )
            connection.execute(
                """
                UPDATE jobs
                SET projection_status = 'conflict',
                    current_stage = 'projection_conflict',
                    last_error_kind = 'projection_conflict',
                    last_error_stage = 'projection',
                    last_error_message = ?,
                    updated_at = ?
                WHERE job_id = ?
                """,
                (message, now, operation["job_id"]),
            )
            self._event(
                connection,
                job_id=str(operation["job_id"]),
                event_type="projection_conflict",
                stage="projection",
                status="conflict",
                detail={"operation_id": operation_id, "message": message},
                created_at=now,
            )
            updated = connection.execute(
                "SELECT * FROM projection_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return dict(updated)

    def mark_committed_projection_anomaly(
        self,
        *,
        operation_id: str,
        message: str,
    ) -> None:
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            operation = connection.execute(
                "SELECT * FROM projection_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if operation is None:
                raise ProjectionStateError(f"投影操作不存在：{operation_id}")
            if operation["status"] != "committed":
                raise ProjectionStateError("只有 committed 投影可标记提交后异常")
            connection.execute(
                """
                UPDATE projection_operations
                SET error_message = ?, updated_at = ?
                WHERE operation_id = ?
                """,
                (message, now, operation_id),
            )
            connection.execute(
                """
                UPDATE jobs
                SET projection_status = 'failed',
                    current_stage = 'projection_anomaly',
                    last_error_kind = 'projection_anomaly',
                    last_error_stage = 'projection',
                    last_error_message = ?,
                    updated_at = ?
                WHERE job_id = ?
                """,
                (message, now, operation["job_id"]),
            )
            self._event(
                connection,
                job_id=str(operation["job_id"]),
                event_type="projection_anomaly",
                stage="projection",
                status="failed",
                detail={"operation_id": operation_id, "message": message},
                created_at=now,
            )

    def commit_projection(
        self,
        *,
        operation_id: str,
        publication_id: str,
    ) -> dict[str, Any]:
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            operation = connection.execute(
                "SELECT * FROM projection_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if operation is None:
                raise ProjectionStateError(f"投影操作不存在：{operation_id}")
            if operation["status"] == "committed":
                existing = connection.execute(
                    """
                    SELECT * FROM publications
                    WHERE projection_operation_id = ?
                    """,
                    (operation_id,),
                ).fetchone()
                if existing is None:
                    raise ProjectionStateError("committed 投影缺少 publication")
                return dict(existing)
            if operation["status"] != "file_written":
                raise ProjectionStateError(
                    f"投影状态不能提交：{operation['status']}"
                )
            review = connection.execute(
                "SELECT * FROM review_requests WHERE review_id = ?",
                (operation["review_id"],),
            ).fetchone()
            job = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (operation["job_id"],),
            ).fetchone()
            if review is None or job is None:
                raise ProjectionStateError("投影对应的任务或审核不存在")
            if review["status"] != "approved":
                raise ProjectionStateError("审核已不再是 approved")
            self._assert_review_matches_job(review, job)
            connection.execute(
                """
                INSERT INTO publications(
                    publication_id,
                    job_id,
                    review_id,
                    projection_operation_id,
                    target_profile_id,
                    target_root_snapshot,
                    target_relative_path,
                    content_sha256,
                    committed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(projection_operation_id) DO NOTHING
                """,
                (
                    publication_id,
                    operation["job_id"],
                    operation["review_id"],
                    operation_id,
                    operation["target_profile_id"],
                    operation["target_root_snapshot"],
                    operation["target_relative_path"],
                    operation["written_sha256"],
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE projection_operations
                SET status = 'committed',
                    error_message = NULL,
                    updated_at = ?,
                    committed_at = ?
                WHERE operation_id = ?
                """,
                (now, now, operation_id),
            )
            connection.execute(
                """
                UPDATE jobs
                SET projection_status = 'committed',
                    current_stage = 'projection_committed',
                    updated_at = ?
                WHERE job_id = ?
                """,
                (now, operation["job_id"]),
            )
            self._event(
                connection,
                job_id=str(operation["job_id"]),
                event_type="projection_committed",
                stage="projection",
                status="committed",
                detail={"operation_id": operation_id},
                created_at=now,
            )
            self._complete_job_in_transaction(
                connection,
                job_id=str(operation["job_id"]),
                stage="projection_committed",
                now=now,
                detail={
                    "operation_id": operation_id,
                    "reason": "projection_committed",
                },
                skip_if_completed=True,
            )
            publication = connection.execute(
                """
                SELECT * FROM publications
                WHERE projection_operation_id = ?
                """,
                (operation_id,),
            ).fetchone()
        return dict(publication)

    def add_evidence(
        self,
        *,
        evidence_id: str,
        evidence_ref: str,
        job_id: str,
        source_id: str,
        evidence_type: str,
        confidence: float,
        start_ms: int | None = None,
        end_ms: int | None = None,
        frame_ref: str | None = None,
        excerpt: str | None = None,
        artifact_relative_path: str | None = None,
        artifact_sha256: str | None = None,
        quality_warnings: Sequence[str] = (),
    ) -> None:
        warning_json = json.dumps(
            list(quality_warnings),
            ensure_ascii=False,
            sort_keys=True,
        )
        with self.transaction(immediate=True) as connection:
            existing = connection.execute(
                """
                SELECT * FROM evidence_items
                WHERE evidence_id = ? OR evidence_ref = ?
                """,
                (evidence_id, evidence_ref),
            ).fetchone()
            if existing is not None:
                expected = {
                    "evidence_id": evidence_id,
                    "evidence_ref": evidence_ref,
                    "job_id": job_id,
                    "source_id": source_id,
                    "evidence_type": evidence_type,
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "frame_ref": frame_ref,
                    "excerpt": excerpt,
                    "artifact_relative_path": artifact_relative_path,
                    "artifact_sha256": artifact_sha256,
                    "confidence": confidence,
                    "quality_warnings_json": warning_json,
                }
                for key, value in expected.items():
                    if existing[key] != value:
                        raise DatabaseError(
                            f"Evidence 身份与现有记录冲突：{evidence_id}"
                        )
                return
            connection.execute(
                """
                INSERT INTO evidence_items(
                    evidence_id,
                    evidence_ref,
                    job_id,
                    source_id,
                    evidence_type,
                    start_ms,
                    end_ms,
                    frame_ref,
                    excerpt,
                    artifact_relative_path,
                    artifact_sha256,
                    confidence,
                    quality_warnings_json,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    evidence_id,
                    evidence_ref,
                    job_id,
                    source_id,
                    evidence_type,
                    start_ms,
                    end_ms,
                    frame_ref,
                    excerpt,
                    artifact_relative_path,
                    artifact_sha256,
                    confidence,
                    warning_json,
                    utc_now(),
                ),
            )

    def register_evidence_manifest(
        self,
        *,
        job_id: str,
        manifest: Mapping[str, Any],
    ) -> None:
        job = self.get_job(job_id)
        if job is None:
            raise DatabaseError(f"任务不存在：{job_id}")
        source_id = str(manifest.get("source_id") or "")
        if source_id != str(job["source_id"]):
            raise DatabaseError("Evidence Manifest source_id 与任务不一致")
        for item in manifest.get("items") or []:
            self.add_evidence(
                evidence_id=str(item["evidence_id"]),
                evidence_ref=str(item["evidence_ref"]),
                job_id=job_id,
                source_id=source_id,
                evidence_type=str(item["evidence_type"]),
                start_ms=item.get("start_ms"),
                end_ms=item.get("end_ms"),
                frame_ref=item.get("frame_id"),
                excerpt=item.get("excerpt"),
                artifact_relative_path=item.get("artifact_relative_path"),
                artifact_sha256=item.get("artifact_sha256"),
                confidence=float(item.get("confidence") or 0.0),
                quality_warnings=list(item.get("quality_warnings") or []),
            )

    def register_legacy_sources(
        self,
        notes: Sequence[Mapping[str, Any]],
    ) -> None:
        now = utc_now()
        with self.transaction(immediate=True) as connection:
            for note in notes:
                legacy_id = str(note["legacy_id"])
                absolute_path = str(Path(str(note["path"])).resolve())
                sha256 = str(note["sha256"])
                existing = connection.execute(
                    "SELECT * FROM legacy_sources WHERE legacy_id = ?",
                    (legacy_id,),
                ).fetchone()
                if existing is not None:
                    if (
                        str(existing["absolute_path"]) != absolute_path
                        or str(existing["sha256"]) != sha256
                    ):
                        raise DatabaseError(
                            f"Legacy 登记与现有记录冲突：{legacy_id}"
                        )
                    continue
                connection.execute(
                    """
                    INSERT INTO legacy_sources(
                        legacy_id,
                        absolute_path,
                        sha256,
                        read_only,
                        registered_at
                    ) VALUES (?, ?, ?, 1, ?)
                    """,
                    (legacy_id, absolute_path, sha256, now),
                )

    def frozen_target_for_job(self, job: Mapping[str, Any]) -> VaultTarget:
        return VaultTarget(
            profile_id=str(job["target_profile_id"]),
            root_snapshot=Path(str(job["target_root_snapshot"])).resolve(),
            config_hash=str(job["target_config_hash"]),
            mode=str(job["target_mode"]),
            projection_policy=str(job["target_projection_policy"]),
            frozen_at=str(job["target_frozen_at"]),
        )

    def rebind_pending_job_target_hashes(
        self,
        *,
        job_ids: Sequence[str],
        config: VaultConfig,
        dry_run: bool,
    ) -> list[dict[str, Any]]:
        """Rebind legacy config hashes after all frozen target fields match.

        The operation is deliberately limited to pending, unprojected review
        jobs. Apply mode validates every requested Job first and then updates
        all rows in one immediate transaction.
        """
        normalized = [str(job_id).strip() for job_id in job_ids]
        if not normalized or any(not job_id for job_id in normalized):
            raise DatabaseError("至少需要一个有效 Job ID")
        if len(normalized) != len(set(normalized)):
            raise DatabaseError("Job ID 列表包含重复项")

        def inspect(
            connection: sqlite3.Connection,
        ) -> list[dict[str, Any]]:
            plans: list[dict[str, Any]] = []
            for job_id in normalized:
                row = connection.execute(
                    "SELECT * FROM jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if row is None:
                    raise DatabaseError(f"任务不存在：{job_id}")
                job = dict(row)
                if (
                    str(job["current_stage"]) != "waiting_review"
                    or str(job["review_status"])
                    not in {"pending", "approved"}
                    or str(job["projection_status"])
                    not in {"not_requested", "eligible"}
                ):
                    raise DatabaseError(
                        f"任务不满足待审核/已批准且未投影条件：{job_id}"
                    )
                projection_count = int(
                    connection.execute(
                        """
                        SELECT COUNT(*)
                        FROM projection_operations
                        WHERE job_id = ?
                        """,
                        (job_id,),
                    ).fetchone()[0]
                )
                publication_count = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM publications WHERE job_id = ?",
                        (job_id,),
                    ).fetchone()[0]
                )
                if projection_count or publication_count:
                    raise DatabaseError(
                        f"任务已有投影或发布账本记录，拒绝重绑定：{job_id}"
                    )
                target = self.frozen_target_for_job(job)
                validate_frozen_target_semantics(
                    target,
                    config,
                    purpose="normal",
                )
                old_hash = str(job["target_config_hash"])
                plans.append(
                    {
                        "job_id": job_id,
                        "source_id": str(job["source_id"]),
                        "old_config_hash": old_hash,
                        "new_config_hash": config.config_hash,
                        "status": (
                            "unchanged"
                            if old_hash == config.config_hash
                            else "would_rebind"
                        ),
                    }
                )
            return plans

        if dry_run:
            with self.connect() as connection:
                return inspect(connection)

        now = utc_now()
        with self.transaction(immediate=True) as connection:
            plans = inspect(connection)
            for profile in config.profiles.values():
                self._sync_profile(
                    connection,
                    profile=profile,
                    config_hash=config.config_hash,
                    now=now,
                )
            for plan in plans:
                if plan["status"] == "unchanged":
                    continue
                cursor = connection.execute(
                    """
                    UPDATE jobs
                    SET target_config_hash = ?,
                        updated_at = ?
                    WHERE job_id = ?
                      AND target_config_hash = ?
                    """,
                    (
                        plan["new_config_hash"],
                        now,
                        plan["job_id"],
                        plan["old_config_hash"],
                    ),
                )
                if cursor.rowcount != 1:
                    raise DatabaseError(
                        f"任务冻结哈希并发变化，拒绝重绑定：{plan['job_id']}"
                    )
                self._event(
                    connection,
                    job_id=str(plan["job_id"]),
                    event_type="vault_target_hash_rebound",
                    stage="waiting_review",
                    status="pending",
                    detail={
                        "old_config_hash": plan["old_config_hash"],
                        "new_config_hash": plan["new_config_hash"],
                        "reason": "canonical_vault_config_fingerprint_v2",
                    },
                    created_at=now,
                )
                plan["status"] = "rebound"
            return plans
