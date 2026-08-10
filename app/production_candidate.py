from __future__ import annotations

import argparse
import fcntl
import json
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable

from app.db import (
    DEFAULT_DB_PATH,
    Database,
    DatabaseError,
    GrayJobClaimError,
    GrayReleaseError,
    utc_now_datetime,
)
from app.gray_worker import (
    ExistingPipelineHandler,
    GrayWorker,
    has_valid_reusable_evidence,
)
from app.personal_source_note import (
    CandidateGenerationTimeout,
    CandidatePipeline,
    CodexSourceNoteGenerator,
    DEFAULT_OUTPUT_ROOT,
    PersonalSourceNoteError,
)
from app.personal_source_note_fallback import DeterministicSourceNoteGenerator
from app.knowledge_anchors import (
    KnowledgeAnchorRegistry,
    load_reviewed_registry,
)
from app.pipeline import DEFAULT_MODEL, DEFAULT_PROMPT, PROJECT_ROOT
from app.runtime_budget import (
    candidate_generation_timeout_seconds,
    maximum_runtime_budget_minutes,
)
from app.settings import AppConfig, AppConfigError, load_app_config
from app.vaults import VaultConfigError
from app.worker import NonRetryableJobError, RetryableJobError


DEFAULT_RUNTIME_ROOT = PROJECT_ROOT / "runtime"
DEFAULT_LOCK_PATH = DEFAULT_RUNTIME_ROOT / "production-candidate.lock"
CandidateGenerator = Callable[[Path], dict[str, Any]]


class ProductionCandidateError(RuntimeError):
    """Production Candidate execution cannot continue safely."""


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProductionCandidateError(f"无法读取运行产物：{path}") from exc
    if not isinstance(value, dict):
        raise ProductionCandidateError(f"运行产物根节点不是对象：{path}")
    return value


def _default_candidate_generator(
    item_dir: Path,
    *,
    anchor_registry: KnowledgeAnchorRegistry | None = None,
    retry_attempt: int = 0,
) -> dict[str, Any]:
    duration_seconds = 0.0
    source_path = item_dir / "source.json"
    if source_path.is_file():
        source = _read_json(source_path)
        duration = ((source.get("quality") or {}).get("media") or {}).get(
            "duration_seconds"
        )
        if isinstance(duration, (int, float)) and duration >= 0:
            duration_seconds = float(duration)
    generator = CodexSourceNoteGenerator(
        timeout_seconds=candidate_generation_timeout_seconds(
            duration_seconds,
            retry_attempt=retry_attempt,
        )
    )
    pipeline_options: dict[str, Any] = {"output_root": DEFAULT_OUTPUT_ROOT}
    if anchor_registry is not None:
        pipeline_options["anchor_registry"] = anchor_registry
    return CandidatePipeline(**pipeline_options).run(
        item_dir,
        generator=generator,
        generator_id=generator.generator_id,
        personal_generation_mode="retry" if retry_attempt else "normal",
    )


def _default_fallback_candidate_generator(
    item_dir: Path,
    *,
    anchor_registry: KnowledgeAnchorRegistry | None = None,
) -> dict[str, Any]:
    generator = DeterministicSourceNoteGenerator()
    pipeline_options: dict[str, Any] = {"output_root": DEFAULT_OUTPUT_ROOT}
    if anchor_registry is not None:
        pipeline_options["anchor_registry"] = anchor_registry
    return CandidatePipeline(**pipeline_options).run(
        item_dir,
        generator=generator,
        generator_id=generator.generator_id,
        personal_generation_mode="deterministic_fallback",
    )


@dataclass
class ProductionCandidateRunner:
    database: Database
    config: AppConfig
    runtime_root: Path
    candidate_generator: CandidateGenerator = _default_candidate_generator
    fallback_candidate_generator: CandidateGenerator = (
        _default_fallback_candidate_generator
    )
    model: str = DEFAULT_MODEL
    initial_prompt: str = DEFAULT_PROMPT

    def validate_safety(self) -> None:
        production = self.config.production_candidate
        if not production.enabled:
            raise ProductionCandidateError(
                "production_candidate.enabled 未开启"
            )
        if not (
            self.config.worker.enabled
            and self.config.worker.gray_mode.enabled
            and self.config.gray.enabled
        ):
            raise ProductionCandidateError("安全 Worker 或 gray 未完整启用")
        if self.config.worker.gray_mode.allow_projection:
            raise ProductionCandidateError("生产候选禁止自动 Projection")
        if self.config.worker.gray_mode.allow_vault_write:
            raise ProductionCandidateError("生产候选禁止自动 Vault 写入")
        if not self.config.gray.allowed_sender_ids:
            raise ProductionCandidateError("生产候选 sender 白名单为空")
        for profile in self.config.vaults.profiles.values():
            if profile.allow_automatic_write:
                raise ProductionCandidateError(
                    f"Vault profile 禁止自动写入：{profile.profile_id}"
                )

    def _artifact_metrics(self, job: dict[str, Any]) -> dict[str, Any]:
        relative = str(job.get("runtime_item_relative_path") or "").strip()
        if not relative:
            return {}
        item_dir = (self.runtime_root / relative).resolve()
        try:
            item_dir.relative_to(self.runtime_root.resolve())
        except ValueError as exc:
            raise ProductionCandidateError(
                "任务 runtime_item_relative_path 越界"
            ) from exc
        result: dict[str, Any] = {}
        source_path = item_dir / "source.json"
        if source_path.is_file():
            source = _read_json(source_path)
            result["content_mode"] = str(
                (source.get("classification") or {}).get("content_mode")
                or job.get("content_mode")
                or "unknown"
            )
            duration = (
                (source.get("quality") or {}).get("media") or {}
            ).get("duration_seconds")
            if isinstance(duration, (int, float)) and duration >= 0:
                result["video_duration"] = float(duration)
        preflight_path = item_dir / "analysis" / "analyzer-preflight.json"
        if preflight_path.is_file():
            preflight = _read_json(preflight_path)
            input_chars = preflight.get("input_chars")
            if isinstance(input_chars, int) and input_chars >= 0:
                result["input_chars"] = input_chars
        evidence_view_path = item_dir / "analysis" / "evidence-view.json"
        if evidence_view_path.is_file():
            try:
                result["evidence_view_chars"] = len(
                    evidence_view_path.read_text(encoding="utf-8")
                )
            except (OSError, UnicodeDecodeError) as exc:
                raise ProductionCandidateError(
                    "Evidence View 无法读取"
                ) from exc
        return result

    def _generate_candidate_for_metric(
        self,
        metric: dict[str, Any],
    ) -> dict[str, Any] | None:
        job = self.database.get_job(str(metric["job_id"]))
        if job is None or str(job["current_stage"]) not in {
            "analysis_completed",
            "personal_retry_wait",
        }:
            return None
        if str(metric["personal_note_status"]) != "pending":
            return None
        is_retry_attempt = str(job["current_stage"]) == "personal_retry_wait"
        generation_mode = "retry" if is_retry_attempt else "normal"
        registry: KnowledgeAnchorRegistry | None = None
        relative = str(job.get("runtime_item_relative_path") or "").strip()
        if not relative:
            self.database.record_personal_candidate_failure(
                job_id=str(job["job_id"]),
                analyzer_status=str(job["analysis_status"]),
                human_review_result=str(job["review_status"]),
                vault_projection_result="not_requested",
                error_message="任务缺少 runtime_item_relative_path",
            )
            return {"job_id": job["job_id"], "status": "candidate_failed"}
        item_dir = (self.runtime_root / relative).resolve()
        analyzer_input_path = item_dir / "analysis" / "analyzer-input.json"
        analyzer_output_path = item_dir / "analysis" / "analyzer-output.json"
        if analyzer_input_path.is_file() and analyzer_output_path.is_file():
            analyzer_input = _read_json(analyzer_input_path)
            analyzer_output = _read_json(analyzer_output_path)
            classification = analyzer_input.get("classification") or {}
            source_classification: dict[str, Any] = {}
            source_path = item_dir / "source.json"
            if source_path.is_file():
                source_classification = (
                    _read_json(source_path).get("classification") or {}
                )
            source_note = analyzer_output.get("source_note") or {}
            knowledge_proposals_allowed = classification.get(
                "knowledge_proposals_allowed"
            )
            if knowledge_proposals_allowed is None:
                knowledge_proposals_allowed = source_classification.get(
                    "knowledge_proposals_allowed",
                    True,
                )
            if (
                not bool(knowledge_proposals_allowed)
                and not list(source_note.get("core_points") or [])
            ):
                content_class = str(
                    classification.get("content_class")
                    or source_classification.get("content_class")
                    or "unknown"
                )
                reason = (
                    f"内容分类为 {content_class}，不自动生成 Personal 候选"
                )
                metric_result = self.database.record_personal_candidate_not_eligible(
                    job_id=str(job["job_id"]),
                    reason=reason,
                    **self._artifact_metrics(job),
                    analyzer_status=str(job["analysis_status"]),
                    vault_projection_result="not_requested",
                )
                return {
                    "job_id": job["job_id"],
                    "source_id": job["source_id"],
                    "status": metric_result["personal_note_status"],
                    "content_class": content_class,
                    "vault_written": False,
                }
        try:
            anchor_gray_release = (
                self.database.get_knowledge_anchor_gray_authorization(
                    job_id=str(job["job_id"]),
                    require_vault_projection=False,
                )
            )
            if self.candidate_generator is _default_candidate_generator:
                if (
                    self.config.knowledge_anchors.enabled
                    or anchor_gray_release is not None
                ):
                    reviewed_registry = (
                        self.config.knowledge_anchors.reviewed_registry
                    )
                    if (
                        reviewed_registry is None
                        or not reviewed_registry.is_file()
                    ):
                        raise ProductionCandidateError(
                            "Knowledge Anchor Registry 未配置"
                        )
                    registry = KnowledgeAnchorRegistry(self.database)
                    load_reviewed_registry(registry, reviewed_registry)
                record = _default_candidate_generator(
                    item_dir,
                    anchor_registry=registry,
                    retry_attempt=1 if is_retry_attempt else 0,
                )
            else:
                record = self.candidate_generator(item_dir)
        except CandidateGenerationTimeout:
            timeout_error = (
                "CandidateGenerationTimeout: "
                "Personal Source Note 生成超时"
            )
            if not is_retry_attempt:
                self.database.record_personal_candidate_retry_wait(
                    job_id=str(job["job_id"]),
                    **self._artifact_metrics(job),
                    analyzer_status=str(job["analysis_status"]),
                    human_review_result="pending",
                    vault_projection_result="not_requested",
                    error_message=timeout_error,
                )
                return {
                    "job_id": job["job_id"],
                    "status": "candidate_retry_wait",
                    "error": "CandidateGenerationTimeout",
                }
            try:
                if (
                    self.fallback_candidate_generator
                    is _default_fallback_candidate_generator
                ):
                    record = _default_fallback_candidate_generator(
                        item_dir,
                        anchor_registry=registry,
                    )
                else:
                    record = self.fallback_candidate_generator(item_dir)
                generation_mode = "deterministic_fallback"
            except Exception as fallback_exc:
                self.database.record_personal_candidate_failure(
                    job_id=str(job["job_id"]),
                    **self._artifact_metrics(job),
                    analyzer_status=str(job["analysis_status"]),
                    human_review_result=str(job["review_status"]),
                    vault_projection_result="not_requested",
                    error_message=(
                        "CandidateFallbackFailure: "
                        f"{type(fallback_exc).__name__}: {fallback_exc}"
                    ),
                )
                return {
                    "job_id": job["job_id"],
                    "status": "candidate_failed",
                    "error": type(fallback_exc).__name__,
                }
        except Exception as exc:
            self.database.record_personal_candidate_failure(
                job_id=str(job["job_id"]),
                **self._artifact_metrics(job),
                analyzer_status=str(job["analysis_status"]),
                human_review_result=str(job["review_status"]),
                vault_projection_result="not_requested",
                error_message=f"{type(exc).__name__}: {exc}",
            )
            return {
                "job_id": job["job_id"],
                "status": "candidate_failed",
                "error": type(exc).__name__,
            }
        if bool(record.get("vault_written")):
            raise ProductionCandidateError(
                "Personal Source Note 候选意外写入 Vault"
            )
        candidate_status = str(record.get("status") or "candidate_ready")
        if candidate_status == "reused":
            candidate_status = "candidate_ready"
        metric_result = self.database.record_personal_candidate_success(
            job_id=str(job["job_id"]),
            **self._artifact_metrics(job),
            analyzer_status=str(job["analysis_status"]),
            personal_note_status=candidate_status,
            personal_generation_mode=str(
                record.get("personal_generation_mode") or generation_mode
            ),
            human_review_result="pending",
            vault_projection_result="not_requested",
            last_error_stage=None,
            last_error_message=None,
        )
        return {
            "job_id": job["job_id"],
            "source_id": job["source_id"],
            "status": metric_result["personal_note_status"],
            "note_path": record.get("note_path"),
            "vault_written": False,
        }

    def _resume_pending_candidate(self) -> dict[str, Any] | None:
        for metric in self.database.list_production_candidate_metrics(
            limit=self.config.production_candidate.max_samples
        ):
            result = self._generate_candidate_for_metric(metric)
            if result is not None:
                return result
        return None

    def run_once(self) -> dict[str, Any]:
        self.validate_safety()
        self.database.reconcile_expired_job_leases()
        self.database.reconcile_expired_gray_releases()
        pending = self._resume_pending_candidate()
        if pending is not None:
            return pending
        job = self.database.next_production_candidate_job(
            started_at=self.config.production_candidate.started_at,
            allowed_sender_ids=self.config.gray.allowed_sender_ids,
        )
        if job is None:
            sample_count = self.database.count_production_candidate_metrics()
            if sample_count >= self.config.production_candidate.max_samples:
                return {
                    "status": "sample_limit_reached",
                    "sample_count": sample_count,
                }
            return {"status": "idle"}
        job_id = str(job["job_id"])
        existing_metric = self.database.get_production_candidate_metric(job_id)
        sample_count = self.database.count_production_candidate_metrics()
        if (
            existing_metric is None
            and sample_count >= self.config.production_candidate.max_samples
        ):
            return {
                "status": "sample_limit_reached",
                "sample_count": sample_count,
            }
        self.database.upsert_production_candidate_metric(
            job_id=job_id,
            analyzer_status="pending",
            personal_note_status="pending",
            human_review_result="not_requested",
            vault_projection_result="not_requested",
        )
        release_id = (
            f"PCV1-{job_id}-{utc_now_datetime().strftime('%Y%m%dT%H%M%S')}-"
            f"{uuid.uuid4().hex[:8]}"
        )
        expires_at = (
            utc_now_datetime()
            + timedelta(
                minutes=(
                    maximum_runtime_budget_minutes(
                        base_minutes=(
                            self.config.worker.gray_mode.max_runtime_minutes
                        )
                    )
                    + 10
                )
            )
        ).isoformat()
        self.database.create_gray_release(
            release_id=release_id,
            job_ids=(job_id,),
            expires_at=expires_at,
            max_unique_tasks=1,
            allow_vault_projection=False,
            allow_publication=False,
            purpose="Douyin Knowledge v1.0 Production Candidate auto processing",
            created_by="production-candidate-runner",
            retry_allowed=True,
        )
        try:
            worker = GrayWorker(
                database=self.database,
                config=self.config,
                release_id=release_id,
                worker_id=f"pc-{uuid.uuid4().hex[:12]}",
                handler=ExistingPipelineHandler(
                    database=self.database,
                    runtime_root=self.runtime_root,
                    model=self.model,
                    initial_prompt=self.initial_prompt,
                    max_runtime_minutes=(
                        self.config.worker.gray_mode.max_runtime_minutes
                    ),
                    reuse_evidence=has_valid_reusable_evidence(
                        job,
                        self.runtime_root,
                    ),
                ),
            )
            worker_result = worker.run(job_id)
            updated = self.database.get_job(job_id)
            if updated is None:
                raise ProductionCandidateError(
                    f"Worker 完成后找不到任务：{job_id}"
                )
            self.database.upsert_production_candidate_metric(
                job_id=job_id,
                **self._artifact_metrics(updated),
                analyzer_status=str(updated["analysis_status"]),
                personal_note_status="pending",
                human_review_result="not_requested",
                vault_projection_result="not_requested",
                last_error_stage=None,
                last_error_message=None,
            )
            candidate = self._generate_candidate_for_metric(
                self.database.get_production_candidate_metric(job_id) or {}
            )
            final_job = self.database.get_job(job_id)
            return {
                "status": (
                    str(final_job["current_stage"])
                    if final_job is not None
                    else "unknown"
                ),
                "job_id": job_id,
                "review_id": worker_result["review_id"],
                "candidate": candidate,
                "projection_status": "not_requested",
            }
        except (
            GrayJobClaimError,
            RetryableJobError,
            NonRetryableJobError,
            DatabaseError,
        ) as exc:
            updated = self.database.get_job(job_id) or job
            self.database.upsert_production_candidate_metric(
                job_id=job_id,
                **self._artifact_metrics(updated),
                analyzer_status=str(updated.get("analysis_status") or "failed"),
                personal_note_status="not_started",
                human_review_result="not_requested",
                vault_projection_result="not_requested",
                last_error_stage=str(updated.get("last_error_stage") or "worker"),
                last_error_message=str(
                    updated.get("last_error_message")
                    or f"{type(exc).__name__}: {exc}"
                ),
            )
            return {
                "status": str(updated.get("processing_status") or "failed"),
                "job_id": job_id,
                "error": type(exc).__name__,
            }
        finally:
            try:
                self.database.close_gray_release(release_id)
            except GrayReleaseError:
                pass

    def status(self) -> dict[str, Any]:
        self.validate_safety()
        metrics = self.database.list_production_candidate_metrics(
            limit=self.config.production_candidate.max_samples
        )
        return {
            "status": "production_candidate",
            "enabled": True,
            "started_at": self.config.production_candidate.started_at,
            "sample_count": len(metrics),
            "sample_target": self.config.production_candidate.max_samples,
            "projection_allowed": False,
            "publication_allowed": False,
            "metrics": metrics,
        }


def _runner(args: argparse.Namespace) -> ProductionCandidateRunner:
    config = load_app_config(args.config)
    database = Database(args.db)
    database.migrate()
    database.sync_vault_config(config.vaults)
    return ProductionCandidateRunner(
        database=database,
        config=config,
        runtime_root=args.runtime_root.expanduser().resolve(),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Douyin Knowledge v1.0 Production Candidate runner."
    )
    parser.add_argument("--config", type=Path)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument(
        "--runtime-root",
        type=Path,
        default=DEFAULT_RUNTIME_ROOT,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    run_parser = subparsers.add_parser("run")
    run_parser.add_argument("--once", action="store_true")
    status_parser = subparsers.add_parser("status")
    review_parser = subparsers.add_parser("review")
    review_parser.add_argument("--job-id", required=True)
    review_parser.add_argument(
        "--result",
        choices=("approved", "rejected", "needs_revision"),
        required=True,
    )
    return parser


def _run_loop(runner: ProductionCandidateRunner, *, once: bool) -> int:
    lock_path = DEFAULT_LOCK_PATH
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ProductionCandidateError(
                "已有 Production Candidate runner 正在运行"
            )
        while True:
            result = runner.run_once()
            print(_json(result), flush=True)
            if once:
                return 0
            time.sleep(runner.config.production_candidate.poll_seconds)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        runner = _runner(args)
        if args.command == "run":
            return _run_loop(runner, once=args.once)
        if args.command == "status":
            print(_json(runner.status()))
            return 0
        if args.command == "review":
            metric = runner.database.get_production_candidate_metric(args.job_id)
            if metric is None:
                raise ProductionCandidateError(
                    f"生产候选指标不存在：{args.job_id}"
                )
            updated = runner.database.upsert_production_candidate_metric(
                job_id=args.job_id,
                analyzer_status=metric["analyzer_status"],
                personal_note_status=metric["personal_note_status"],
                human_review_result=args.result,
                vault_projection_result=metric["vault_projection_result"],
                last_error_stage=metric["last_error_stage"],
                last_error_message=metric["last_error_message"],
            )
            print(_json(updated))
            return 0
        raise ProductionCandidateError(f"未知命令：{args.command}")
    except (
        AppConfigError,
        DatabaseError,
        PersonalSourceNoteError,
        ProductionCandidateError,
        VaultConfigError,
    ) as exc:
        print(f"状态：blocked", file=sys.stderr)
        print(f"原因：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
