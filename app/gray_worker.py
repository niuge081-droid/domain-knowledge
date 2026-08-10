from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app.analyzer import AnalyzerError, load_evidence_manifest_for_record
from app.db import DEFAULT_DB_PATH, Database, DatabaseError, GrayJobClaimError
from app.notification_outbox import sanitize_notification_text
from app.pipeline import DOWNLOAD_ERROR_TYPES, RETRYABLE_DOWNLOAD_ERROR_TYPES
from app.pipeline import DEFAULT_MODEL, DEFAULT_PROMPT, PROJECT_ROOT
from app.runtime_budget import runtime_budget_for_duration
from app.settings import AppConfig, AppConfigError, load_app_config
from app.subprocess_control import ProcessTimeoutError, run_with_wall_timeout
from app.vaults import VaultConfigError
from app.worker import LeaseHeartbeat, NonRetryableJobError, RetryableJobError


DEFAULT_RUNTIME_ROOT = PROJECT_ROOT / "runtime"
TRANSCRIPT_STATUSES = {
    "usable",
    "short_but_usable",
    "low_confidence",
    "hallucination_suspected",
    "no_speech",
    "failed",
}
VISUAL_STATUSES = {
    "usable",
    "low_confidence",
    "no_text",
    "insufficient_frames",
    "failed",
}


@dataclass(frozen=True)
class GrayHandlerResult:
    review_id: str
    record_path: Path


GrayJobHandler = Callable[[dict[str, Any]], GrayHandlerResult]


def _remaining_seconds(deadline: float) -> float:
    remaining = deadline - time.time()
    if remaining <= 0:
        raise RetryableJobError(
            "timeout",
            "灰度任务超过 max_runtime_minutes",
        )
    return remaining


def _run_subprocess(
    command: list[str],
    *,
    deadline: float,
    timeout_extension: Callable[[], float | None] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return run_with_wall_timeout(
            command,
            cwd=PROJECT_ROOT,
            encoding="utf-8",
            timeout_seconds=_remaining_seconds(deadline),
            timeout_extension=timeout_extension,
        )
    except ProcessTimeoutError as exc:
        budget_minutes = max(1, round(exc.timeout_seconds / 60))
        raise RetryableJobError(
            "timeout",
            f"任务超过按视频时长分配的 {budget_minutes} 分钟运行预算",
        ) from exc


def _record_path_from_pipeline(output: str, runtime_root: Path) -> Path:
    record_value = ""
    for line in output.splitlines():
        if line.startswith("记录："):
            record_value = line.removeprefix("记录：").strip()
    if not record_value:
        raise RetryableJobError(
            "pipeline",
            "媒体流水线未返回任务记录路径",
        )
    record_path = Path(record_value).expanduser().resolve()
    try:
        record_path.relative_to(runtime_root.resolve())
    except ValueError as exc:
        raise NonRetryableJobError(
            "pipeline",
            "媒体流水线返回了 runtime 之外的记录路径",
        ) from exc
    if not record_path.is_file():
        raise RetryableJobError(
            "pipeline",
            "媒体流水线返回的任务记录不存在",
        )
    return record_path


def _record_path_from_existing_job(
    job: dict[str, Any],
    runtime_root: Path,
) -> Path:
    relative_value = str(
        job.get("runtime_item_relative_path") or ""
    ).strip()
    if not relative_value:
        raise NonRetryableJobError(
            "evidence",
            "复用 Evidence 时任务缺少 runtime_item_relative_path",
        )
    relative_path = Path(relative_value)
    if relative_path.is_absolute():
        raise NonRetryableJobError(
            "evidence",
            "复用 Evidence 时任务路径必须是 runtime 内的相对路径",
        )
    resolved_runtime = runtime_root.resolve()
    record_path = (resolved_runtime / relative_path / "source.json").resolve()
    try:
        record_path.relative_to(resolved_runtime)
    except ValueError as exc:
        raise NonRetryableJobError(
            "evidence",
            "复用 Evidence 时任务路径越出了 runtime",
        ) from exc
    if not record_path.is_file():
        raise NonRetryableJobError(
            "evidence",
            "复用 Evidence 时找不到现有任务记录",
        )
    return record_path


def has_valid_reusable_evidence(
    job: dict[str, Any],
    runtime_root: Path,
) -> bool:
    """Return whether a retry can safely skip media acquisition."""

    try:
        record_path = _record_path_from_existing_job(job, runtime_root)
        record = json.loads(record_path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            return False
        _, manifest = load_evidence_manifest_for_record(
            record,
            runtime_root=runtime_root,
        )
    except (
        OSError,
        json.JSONDecodeError,
        AnalyzerError,
        RetryableJobError,
        NonRetryableJobError,
    ):
        return False
    expected_hash = str(job.get("current_artifact_hash") or "").strip()
    expected_source_id = str(job.get("source_id") or "").strip()
    return bool(
        expected_hash
        and expected_source_id
        and expected_hash == str(manifest.get("manifest_hash") or "").strip()
        and expected_source_id == str(manifest.get("source_id") or "").strip()
    )


def _json_from_stdout(output: str, *, stage: str) -> dict[str, Any]:
    start = output.find("{")
    if start < 0:
        raise RetryableJobError(stage, f"{stage} 未返回结构化结果")
    try:
        value = json.loads(output[start:])
    except json.JSONDecodeError as exc:
        raise RetryableJobError(
            stage,
            f"{stage} 返回的结构化结果无效",
        ) from exc
    if not isinstance(value, dict):
        raise RetryableJobError(stage, f"{stage} 结果根节点不是对象")
    return value


def _subprocess_failure_summary(
    result: subprocess.CompletedProcess[str],
    *,
    fallback: str,
) -> str:
    """Return the most useful safe terminal error without persisting logs."""

    lines = [
        line.strip()
        for line in f"{result.stderr}\n{result.stdout}".splitlines()
        if line.strip()
    ]
    reason_lines = [
        line.removeprefix("原因：").strip()
        for line in lines
        if line.startswith("原因：")
    ]
    detail = reason_lines[-1] if reason_lines else (lines[-1] if lines else "")
    safe_detail = sanitize_notification_text(detail, maximum=420)
    if not safe_detail:
        return fallback
    return f"{fallback}：{safe_detail}"


@dataclass
class ExistingPipelineHandler:
    database: Database
    runtime_root: Path
    model: str
    initial_prompt: str
    max_runtime_minutes: int
    reuse_evidence: bool = False

    def __call__(self, job: dict[str, Any]) -> GrayHandlerResult:
        job_id = str(job["job_id"])
        started_at = time.time()
        deadline = started_at + self.max_runtime_minutes * 60
        pipeline_result: subprocess.CompletedProcess[str] | None = None
        if self.reuse_evidence:
            record_path = _record_path_from_existing_job(
                job,
                self.runtime_root,
            )
        else:
            duration_signal = (
                self.runtime_root
                / "job-control"
                / f"{job_id}-duration.json"
            )
            duration_signal.parent.mkdir(parents=True, exist_ok=True)
            duration_signal.unlink(missing_ok=True)
            selected_budget: dict[str, Any] = {}

            def duration_timeout_extension() -> float | None:
                if selected_budget:
                    return float(selected_budget["seconds"])
                try:
                    payload = json.loads(
                        duration_signal.read_text(encoding="utf-8")
                    )
                except (OSError, json.JSONDecodeError):
                    return None
                duration_seconds = payload.get("duration_seconds")
                if not isinstance(duration_seconds, (int, float)):
                    return None
                try:
                    budget = runtime_budget_for_duration(
                        float(duration_seconds),
                        base_minutes=self.max_runtime_minutes,
                    )
                except ValueError:
                    return None
                selected_budget.update(
                    {
                        "seconds": budget.total_minutes * 60,
                        "minutes": budget.total_minutes,
                        "tier": budget.tier,
                        "duration_seconds": budget.duration_seconds,
                    }
                )
                self.database.update_job_state(
                    job_id=job_id,
                    event_type="runtime_budget_selected",
                    detail={
                        "duration_seconds": budget.duration_seconds,
                        "runtime_budget_minutes": budget.total_minutes,
                        "tier": budget.tier,
                    },
                    current_stage="download",
                )
                return float(selected_budget["seconds"])

            self.database.update_job_state(
                job_id=job_id,
                event_type="gray_stage_started",
                current_stage="download",
                acquisition_status="resolving",
            )
            try:
                pipeline_result = _run_subprocess(
                    [
                        sys.executable,
                        "-m",
                        "app.pipeline",
                        str(job["canonical_url"]),
                        "--runtime-root",
                        str(self.runtime_root / "items"),
                        "--model",
                        self.model,
                        "--initial-prompt",
                        self.initial_prompt,
                        "--duration-signal",
                        str(duration_signal),
                    ],
                    deadline=deadline,
                    timeout_extension=duration_timeout_extension,
                )
            finally:
                duration_signal.unlink(missing_ok=True)
            if selected_budget:
                deadline = started_at + float(selected_budget["seconds"])
            record_path = _record_path_from_pipeline(
                pipeline_result.stdout,
                self.runtime_root,
            )
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RetryableJobError(
                "pipeline",
                "媒体流水线任务记录无法读取",
            ) from exc
        if not isinstance(record, dict):
            raise RetryableJobError(
                "pipeline",
                "媒体流水线任务记录根节点不是对象",
            )

        record_status = str(record.get("status") or "failed")
        artifacts = record.get("artifacts") or {}
        acquisition = record.get("acquisition") or {}
        download_error_type = str(
            acquisition.get("download_error_type") or ""
        ).strip()
        if (
            pipeline_result is not None
            and pipeline_result.returncode not in {0, 2}
        ):
            if record_status in {"link_only", "failed"}:
                if download_error_type in DOWNLOAD_ERROR_TYPES:
                    self.database.update_job_state(
                        job_id=job_id,
                        event_type="download_failure_classified",
                        detail={"download_error_type": download_error_type},
                        download_error_type=download_error_type,
                    )
                    error_class = (
                        RetryableJobError
                        if download_error_type in RETRYABLE_DOWNLOAD_ERROR_TYPES
                        else NonRetryableJobError
                    )
                    raise error_class(
                        "download",
                        "视频获取未形成可分析 Evidence；详情见本地任务日志",
                    )
                raise RetryableJobError(
                    "download",
                    "视频获取未形成可分析 Evidence；详情见本地任务日志",
                )
            raise NonRetryableJobError(
                "media",
                "媒体处理未形成可分析 Evidence；详情见本地任务日志",
            )
        if not artifacts.get("evidence_manifest"):
            self.database.update_job_state(
                job_id=job_id,
                event_type="gray_quality_blocked",
                current_stage="blocked_quality",
                analysis_status="blocked_quality",
            )
            raise NonRetryableJobError(
                "evidence",
                "任务缺少标准 Evidence Manifest",
            )

        try:
            _, manifest = load_evidence_manifest_for_record(
                record,
                runtime_root=self.runtime_root,
            )
        except AnalyzerError as exc:
            self.database.update_job_state(
                job_id=job_id,
                event_type="gray_quality_blocked",
                current_stage="blocked_quality",
                analysis_status="blocked_quality",
            )
            raise NonRetryableJobError("evidence", str(exc)) from exc

        if self.reuse_evidence:
            expected_hash = str(
                job.get("current_artifact_hash") or ""
            ).strip()
            expected_source_id = str(job.get("source_id") or "").strip()
            actual_hash = str(manifest.get("manifest_hash") or "").strip()
            actual_source_id = str(manifest.get("source_id") or "").strip()
            if not expected_hash or expected_hash != actual_hash:
                raise NonRetryableJobError(
                    "evidence",
                    "现有 Evidence Manifest 与 Job 绑定哈希不一致",
                )
            if not expected_source_id or expected_source_id != actual_source_id:
                raise NonRetryableJobError(
                    "evidence",
                    "现有 Evidence Manifest 与 Job 来源绑定不一致",
                )

        quality = record.get("quality") or {}
        classification = record.get("classification") or {}
        transcript_status = str(
            (quality.get("transcript") or {}).get("status") or "failed"
        )
        visual_status = str(
            (quality.get("visual") or {}).get("status") or "failed"
        )
        if transcript_status not in TRANSCRIPT_STATUSES:
            transcript_status = "failed"
        if visual_status not in VISUAL_STATUSES:
            visual_status = "failed"
        runtime_relative_record = record_path.relative_to(
            self.runtime_root.resolve()
        )
        media_available = bool(artifacts.get("media"))
        self.database.update_job_state(
            job_id=job_id,
            event_type=(
                "gray_evidence_reused"
                if self.reuse_evidence
                else "gray_evidence_ready"
            ),
            detail={
                "record": str(runtime_relative_record),
                "manifest_hash": str(manifest["manifest_hash"]),
                "source_id": str(manifest["source_id"]),
                "reuse_evidence": self.reuse_evidence,
            },
            current_stage="evidence_ready",
            acquisition_status="downloaded" if media_available else "link_only",
            media_status="available" if media_available else "not_required",
            transcript_status=transcript_status,
            visual_status=visual_status,
            content_mode=str(
                classification.get("content_mode") or "unknown"
            ),
            content_class=str(
                classification.get("content_class") or "uncertain"
            ),
            analysis_status="ready",
            runtime_item_relative_path=str(runtime_relative_record.parent),
            source_id=str(manifest["source_id"]),
            current_artifact_hash=str(manifest["manifest_hash"]),
            download_error_type=None,
        )

        self.database.update_job_state(
            job_id=job_id,
            event_type="gray_stage_started",
            current_stage="analyzing",
            analysis_status="analyzing",
        )
        analyzer_result = _run_subprocess(
            [
                sys.executable,
                "-m",
                "app.cli",
                "analyze",
                job_id,
                "--record",
                str(record_path),
                "--runtime-root",
                str(self.runtime_root),
                "--db",
                str(self.database.path),
            ],
            deadline=deadline,
        )
        if analyzer_result.returncode != 0:
            raise RetryableJobError(
                "analyzer",
                _subprocess_failure_summary(
                    analyzer_result,
                    fallback="Analyzer 未完成",
                ),
            )
        analyzer_payload = _json_from_stdout(
            analyzer_result.stdout,
            stage="analyzer",
        )
        review_id = str(analyzer_payload.get("review_id") or "").strip()
        if (
            str(analyzer_payload.get("job_id") or "") != job_id
            or not review_id
        ):
            raise RetryableJobError(
                "analyzer",
                "Analyzer 结果没有匹配的 Job 或 review_id",
            )
        review = self.database.get_review(review_id)
        if (
            review is None
            or str(review["job_id"]) != job_id
            or str(review["status"]) != "pending"
        ):
            raise RetryableJobError(
                "review",
                "Analyzer 未建立匹配的 pending 审核请求",
            )
        return GrayHandlerResult(
            review_id=review_id,
            record_path=record_path,
        )


@dataclass
class GrayWorker:
    database: Database
    config: AppConfig
    release_id: str
    worker_id: str
    handler: GrayJobHandler
    lease_seconds: int = 90

    def run(self, job_id: str) -> dict[str, Any]:
        gray_enabled = (
            self.config.worker.enabled
            and self.config.worker.gray_mode.enabled
            and self.config.gray.enabled
        )
        job = self.database.claim_gray_job(
            job_id=job_id,
            release_id=self.release_id,
            worker_id=self.worker_id,
            allowed_sender_ids=self.config.gray.allowed_sender_ids,
            gray_mode_enabled=gray_enabled,
            max_gray_jobs=self.config.worker.gray_mode.max_jobs,
            lease_seconds=self.lease_seconds,
        )
        try:
            with LeaseHeartbeat(
                database=self.database,
                job_id=job_id,
                worker_id=self.worker_id,
                lease_seconds=self.lease_seconds,
            ) as heartbeat:
                result = self.handler(job)
            if heartbeat.error is not None:
                raise RetryableJobError(
                    "lease",
                    f"租约续期失败：{type(heartbeat.error).__name__}",
                )
            updated = self.database.mark_gray_waiting_review(
                job_id=job_id,
                release_id=self.release_id,
                worker_id=self.worker_id,
                review_id=result.review_id,
            )
            return {
                "job_id": job_id,
                "release_id": self.release_id,
                "status": str(updated["current_stage"]),
                "review_id": result.review_id,
                "runtime_item": updated.get("runtime_item_relative_path"),
                "projection_status": str(updated["projection_status"]),
            }
        except NonRetryableJobError as exc:
            self.database.schedule_retry(
                job_id=job_id,
                error_stage=exc.stage,
                error_message=str(exc),
                retryable=False,
            )
            raise
        except RetryableJobError as exc:
            self.database.schedule_retry(
                job_id=job_id,
                error_stage=exc.stage,
                error_message=str(exc),
                retryable=True,
            )
            raise
        except DatabaseError as exc:
            self.database.schedule_retry(
                job_id=job_id,
                error_stage="database",
                error_message=f"{type(exc).__name__}: {exc}",
                retryable=True,
            )
            raise RetryableJobError(
                "database",
                "Gray Worker 数据库状态更新失败",
            ) from exc
        except Exception as exc:
            self.database.schedule_retry(
                job_id=job_id,
                error_stage="gray_worker",
                error_message=f"{type(exc).__name__}: {exc}",
                retryable=True,
            )
            raise RetryableJobError(
                "gray_worker",
                "Gray Worker 出现未预期错误",
            ) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="仅处理一个明确 Job 的 P0-E 灰度 Worker。",
    )
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--release-id", required=True)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument(
        "--runtime-root",
        type=Path,
        default=DEFAULT_RUNTIME_ROOT,
    )
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--initial-prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--lease-seconds", type=int, default=90)
    parser.add_argument(
        "--reuse-evidence",
        action="store_true",
        help="复用 Job 已绑定的 Evidence，只重新执行 Analyzer。",
    )
    return parser


def run(args: argparse.Namespace) -> int:
    config = load_app_config(args.config)
    database = Database(args.db)
    database.migrate()
    database.sync_vault_config(config.vaults)
    worker = GrayWorker(
        database=database,
        config=config,
        release_id=args.release_id,
        worker_id=f"gray-{uuid.uuid4().hex[:12]}",
        handler=ExistingPipelineHandler(
            database=database,
            runtime_root=args.runtime_root.expanduser().resolve(),
            model=args.model,
            initial_prompt=args.initial_prompt,
            max_runtime_minutes=config.worker.gray_mode.max_runtime_minutes,
            reuse_evidence=args.reuse_evidence,
        ),
        lease_seconds=args.lease_seconds,
    )
    print(
        json.dumps(
            worker.run(args.job_id),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def main() -> int:
    args = build_parser().parse_args()
    try:
        return run(args)
    except GrayJobClaimError as exc:
        print(f"状态：blocked", file=sys.stderr)
        print(f"原因代码：{exc.reason}", file=sys.stderr)
        print(f"原因：{exc}", file=sys.stderr)
        return 2
    except RetryableJobError as exc:
        print("状态：retry_wait", file=sys.stderr)
        print(f"阶段：{exc.stage}", file=sys.stderr)
        print(f"原因：{exc}", file=sys.stderr)
        return 3
    except NonRetryableJobError as exc:
        print("状态：blocked_quality", file=sys.stderr)
        print(f"阶段：{exc.stage}", file=sys.stderr)
        print(f"原因：{exc}", file=sys.stderr)
        return 4
    except (
        AppConfigError,
        DatabaseError,
        VaultConfigError,
        OSError,
    ) as exc:
        print("状态：blocked", file=sys.stderr)
        print(f"原因：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
