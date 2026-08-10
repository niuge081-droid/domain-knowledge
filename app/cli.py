from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from app.analyzer import (
    ANALYZER_VERSION,
    PROMPT_VERSION,
    SCHEMA_VERSION,
    AnalyzerError,
    analyze_record_with_runner,
    load_evidence_manifest_for_record,
    run_codex_analyzer,
)
from app.bootstrap import add_vault_parser
from app.db import (
    DEFAULT_DB_PATH,
    Database,
    DatabaseError,
    ProjectionStateError,
    QueueCapacityError,
    ReviewCapacityError,
)
from app.jobs import JobInputError, enqueue_message
from app.inbound import enqueue_weixin_contract
from app.projection import (
    ProjectionError,
    project_approved_source,
    reconcile_projections,
)
from app.review_commands import (
    DEFAULT_RUNTIME_ROOT as REVIEW_RUNTIME_ROOT,
    ReviewCommandError,
    handle_review_command,
)
from app.settings import AppConfigError, load_app_config
from app.vaults import VaultConfigError


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def add_database_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="SQLite 数据库路径",
    )


def add_intake_parser(subparsers: argparse._SubParsersAction) -> None:
    intake_parser = subparsers.add_parser(
        "intake",
        help="通过严格入站契约快速创建任务",
    )
    intake_subparsers = intake_parser.add_subparsers(
        dest="intake_command",
        required=True,
    )
    weixin_parser = intake_subparsers.add_parser(
        "weixin",
        help="从 OpenClaw 微信可信元数据契约入队",
    )
    weixin_parser.add_argument(
        "--input",
        default="-",
        help="JSON 文件路径；使用 - 从标准输入读取",
    )
    weixin_parser.add_argument("--config", type=Path)
    weixin_parser.add_argument("--profile")
    weixin_parser.add_argument("--max-attempts", type=int, default=3)
    add_database_argument(weixin_parser)
    weixin_parser.set_defaults(handler=run_intake_weixin)


def add_job_parser(subparsers: argparse._SubParsersAction) -> None:
    job_parser = subparsers.add_parser("job", help="管理本地持久任务队列")
    job_subparsers = job_parser.add_subparsers(dest="job_command", required=True)

    enqueue_parser = job_subparsers.add_parser(
        "enqueue",
        help="从一条消息批量提取抖音链接并入队",
    )
    enqueue_parser.add_argument("share_text")
    enqueue_parser.add_argument("--config", type=Path)
    enqueue_parser.add_argument("--profile")
    enqueue_parser.add_argument("--channel-id", default="local")
    enqueue_parser.add_argument("--conversation-id", default="local")
    enqueue_parser.add_argument("--message-id")
    enqueue_parser.add_argument("--max-attempts", type=int, default=3)
    add_database_argument(enqueue_parser)
    enqueue_parser.set_defaults(handler=run_job_enqueue)

    list_parser = job_subparsers.add_parser("list", help="列出任务")
    list_parser.add_argument("--limit", type=int, default=50)
    list_parser.add_argument("--status")
    add_database_argument(list_parser)
    list_parser.set_defaults(handler=run_job_list)

    status_parser = job_subparsers.add_parser("status", help="查看单个任务")
    status_parser.add_argument("job_id")
    add_database_argument(status_parser)
    status_parser.set_defaults(handler=run_job_status)

    retry_parser = job_subparsers.add_parser("retry", help="人工重试失败任务")
    retry_parser.add_argument("job_id")
    add_database_argument(retry_parser)
    retry_parser.set_defaults(handler=run_job_retry)

    recover_parser = job_subparsers.add_parser(
        "recover", help="在已验证代码修复后恢复一个耗尽重试次数的任务"
    )
    recover_parser.add_argument("job_id")
    recover_parser.add_argument("--expected-stage", required=True)
    recover_parser.add_argument("--reason", required=True)
    recover_parser.add_argument(
        "--reuse-upstream",
        action="store_true",
        help="要求并复用已绑定的下载、转写和 Evidence 产物",
    )
    add_database_argument(recover_parser)
    recover_parser.set_defaults(handler=run_job_recover)


def add_db_parser(subparsers: argparse._SubParsersAction) -> None:
    db_parser = subparsers.add_parser("db", help="管理 P0 SQLite 数据层")
    db_subparsers = db_parser.add_subparsers(dest="db_command", required=True)
    migrate_parser = db_subparsers.add_parser("migrate", help="执行安全迁移")
    add_database_argument(migrate_parser)
    migrate_parser.set_defaults(handler=run_db_migrate)
    repair_review_parser = db_subparsers.add_parser(
        "repair-waiting-reviews",
        help="检查或修复缺少合格 Personal PDF 的 waiting_review 状态",
    )
    repair_review_parser.add_argument("--apply", action="store_true")
    add_database_argument(repair_review_parser)
    repair_review_parser.set_defaults(handler=run_db_repair_waiting_reviews)


def add_notification_parser(subparsers: argparse._SubParsersAction) -> None:
    notification_parser = subparsers.add_parser(
        "notification", help="查看并人工处理不确定的微信投递"
    )
    notification_subparsers = notification_parser.add_subparsers(
        dest="notification_command", required=True
    )
    uncertain_parser = notification_subparsers.add_parser(
        "uncertain", help="列出投递结果不确定的通知（不显示正文）"
    )
    uncertain_parser.add_argument("--limit", type=int, default=100)
    add_database_argument(uncertain_parser)
    uncertain_parser.set_defaults(handler=run_notification_uncertain)

    resend_parser = notification_subparsers.add_parser(
        "resend", help="明确人工重发一条投递结果不确定的通知"
    )
    resend_parser.add_argument("notification_id")
    resend_parser.add_argument("--request-id", required=True)
    add_database_argument(resend_parser)
    resend_parser.set_defaults(handler=run_notification_resend)


def add_analyze_parser(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "analyze",
        help="只依据标准 Evidence Manifest 生成待审核 Source Note",
    )
    parser.add_argument("job_id")
    parser.add_argument(
        "--record",
        type=Path,
        required=True,
        help="项目 runtime 内的 source.json",
    )
    parser.add_argument(
        "--fixture",
        type=Path,
        help="固定 Analyzer JSON；仅用于离线测试或受控回放",
    )
    parser.add_argument(
        "--runtime-root",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "runtime",
        help="runtime 根目录；测试时可指向临时目录",
    )
    add_database_argument(parser)
    parser.set_defaults(handler=run_analyze)


def add_review_parser(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("review", help="精确审核 Source Note")
    review_subparsers = parser.add_subparsers(
        dest="review_command",
        required=True,
    )
    list_parser = review_subparsers.add_parser("list", help="列出待审核任务")
    list_parser.add_argument("--job-id")
    list_parser.add_argument("--conversation-id")
    add_database_argument(list_parser)
    list_parser.set_defaults(handler=run_review_list)

    weixin_parser = review_subparsers.add_parser(
        "weixin",
        help="处理当前私聊中唯一活动审核 PDF 的简化命令",
    )
    weixin_parser.add_argument(
        "--input",
        default="-",
        help="JSON 文件路径；使用 - 从标准输入读取",
    )
    weixin_parser.add_argument("--config", type=Path)
    weixin_parser.add_argument(
        "--runtime-root",
        type=Path,
        default=REVIEW_RUNTIME_ROOT,
    )
    add_database_argument(weixin_parser)
    weixin_parser.set_defaults(handler=run_review_weixin)

    for command, decision in (
        ("approve", "approved"),
        ("reject", "rejected"),
        ("revise", "needs_revision"),
    ):
        decision_parser = review_subparsers.add_parser(
            command,
            help=f"将精确绑定的审核设为 {decision}",
        )
        decision_parser.add_argument("job_id", nargs="?")
        decision_parser.add_argument("--conversation-id")
        decision_parser.add_argument("--reviewer-id", default="local-human")
        decision_parser.add_argument("--note")
        add_database_argument(decision_parser)
        decision_parser.set_defaults(
            handler=run_review_decision,
            decision=decision,
        )


def add_projection_parser(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "projection",
        help="执行或协调可恢复 Source Note 投影",
    )
    projection_subparsers = parser.add_subparsers(
        dest="projection_command",
        required=True,
    )
    run_parser = projection_subparsers.add_parser(
        "run",
        help="投影一条已批准 Source Note",
    )
    run_parser.add_argument("job_id")
    run_parser.add_argument("--review-id", required=True)
    run_parser.add_argument("--config", type=Path)
    run_parser.add_argument(
        "--runtime-root",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "runtime",
    )
    add_database_argument(run_parser)
    run_parser.set_defaults(handler=run_projection)

    reconcile_parser = projection_subparsers.add_parser(
        "reconcile",
        help="协调 planned、file_written 与 committed 投影",
    )
    reconcile_parser.add_argument("--config", type=Path)
    reconcile_parser.add_argument(
        "--runtime-root",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "runtime",
    )
    add_database_argument(reconcile_parser)
    reconcile_parser.set_defaults(handler=run_projection_reconcile)


def _open_database(path: Path) -> Database:
    database = Database(path)
    database.migrate()
    return database


def run_db_migrate(args: argparse.Namespace) -> int:
    database = Database(args.db)
    applied = database.migrate()
    _print_json(
        {
            "status": "ok",
            "database": str(database.path),
            "applied": applied,
        }
    )
    return 0


def run_db_repair_waiting_reviews(args: argparse.Namespace) -> int:
    database = _open_database(args.db)
    before = database.list_invalid_waiting_reviews()
    repaired = database.repair_invalid_waiting_reviews() if args.apply else []
    _print_json(
        {
            "status": "applied" if args.apply else "dry_run",
            "invalid_jobs": [row["job_id"] for row in before],
            "repaired_jobs": repaired,
        }
    )
    return 0


def run_notification_uncertain(args: argparse.Namespace) -> int:
    database = _open_database(args.db)
    _print_json(
        {
            "status": "ok",
            "notifications": database.list_uncertain_notifications(
                limit=args.limit
            ),
        }
    )
    return 0


def run_notification_resend(args: argparse.Namespace) -> int:
    database = _open_database(args.db)
    result = database.queue_uncertain_notification_resend(
        notification_id=args.notification_id,
        request_id=args.request_id,
    )
    _print_json(
        {
            "status": "queued",
            "notification_id": result["notification_id"],
            "manual_retry_of_notification_id": result[
                "manual_retry_of_notification_id"
            ],
        }
    )
    return 0


def _read_json_input(value: str) -> dict[str, Any]:
    if value == "-":
        raw = sys.stdin.read(65_537)
    else:
        raw = Path(value).expanduser().read_text(encoding="utf-8")
    if len(raw.encode("utf-8")) > 65_536:
        raise JobInputError("微信入站契约超过 64 KiB")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise JobInputError("微信入站契约不是有效 JSON") from exc
    if not isinstance(payload, dict):
        raise JobInputError("微信入站契约根节点必须是对象")
    return payload


def run_intake_weixin(args: argparse.Namespace) -> int:
    app_config = load_app_config(args.config)
    config = app_config.vaults
    database = _open_database(args.db)
    database.sync_vault_config(config)
    contract, results = enqueue_weixin_contract(
        database=database,
        config=config,
        payload=_read_json_input(args.input),
        profile_id=args.profile,
        max_attempts=args.max_attempts,
        max_pending_jobs=app_config.queue.max_pending_jobs,
        max_pending_reviews=app_config.queue.max_pending_reviews,
        capacity_started_at=(
            app_config.production_candidate.started_at
            if app_config.production_candidate.enabled
            else None
        ),
    )
    _print_json(
        {
            "status": "queued",
            "channel": contract.channel,
            "conversation_id": contract.conversation_id,
            "native_message_id": contract.native_message_id,
            "identity_quality": contract.identity_quality,
            "jobs": [
                {
                    "job_id": result.job_id,
                    "canonical_url": result.canonical_url,
                    "created": result.created,
                    "local_date": result.local_date,
                    "daily_sequence": result.daily_sequence,
                }
                for result in results
            ],
        }
    )
    return 0


def run_job_enqueue(args: argparse.Namespace) -> int:
    app_config = load_app_config(args.config)
    config = app_config.vaults
    database = _open_database(args.db)
    database.sync_vault_config(config)
    results = enqueue_message(
        database=database,
        config=config,
        share_text=args.share_text,
        channel_id=args.channel_id,
        conversation_id=args.conversation_id,
        message_id=args.message_id,
        profile_id=args.profile,
        max_attempts=args.max_attempts,
        max_pending_jobs=app_config.queue.max_pending_jobs,
        max_pending_reviews=app_config.queue.max_pending_reviews,
        capacity_started_at=(
            app_config.production_candidate.started_at
            if app_config.production_candidate.enabled
            else None
        ),
    )
    _print_json(
        {
            "status": "queued",
            "jobs": [
                {
                    "job_id": result.job_id,
                    "canonical_url": result.canonical_url,
                    "created": result.created,
                    "local_date": result.local_date,
                    "daily_sequence": result.daily_sequence,
                }
                for result in results
            ],
        }
    )
    return 0


def run_job_list(args: argparse.Namespace) -> int:
    database = _open_database(args.db)
    _print_json(
        database.list_jobs(
            limit=args.limit,
            processing_status=args.status,
        )
    )
    return 0


def run_job_status(args: argparse.Namespace) -> int:
    database = _open_database(args.db)
    job = database.get_job(args.job_id)
    if job is None:
        print(f"任务不存在：{args.job_id}", file=sys.stderr)
        return 2
    _print_json(job)
    return 0


def run_job_retry(args: argparse.Namespace) -> int:
    database = _open_database(args.db)
    queued = database.retry_failed_job(job_id=args.job_id)
    _print_json(
        {
            "job_id": args.job_id,
            "status": "queued" if queued else "retry_exhausted",
        }
    )
    return 0 if queued else 2


def run_job_recover(args: argparse.Namespace) -> int:
    database = _open_database(args.db)
    recovered = database.reopen_failed_job_after_fix(
        job_id=args.job_id,
        expected_error_stage=args.expected_stage,
        reason=args.reason,
        reuse_upstream=args.reuse_upstream,
    )
    _print_json(
        {
            "job_id": recovered["job_id"],
            "status": recovered["processing_status"],
            "current_stage": recovered["current_stage"],
            "reuse_upstream": bool(args.reuse_upstream),
        }
    )
    return 0


def _load_fixture(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AnalyzerError("Analyzer fixture 无法读取或不是有效 JSON") from exc
    if not isinstance(payload, dict):
        raise AnalyzerError("Analyzer fixture 根节点必须是对象")
    return payload


def run_analyze(args: argparse.Namespace) -> int:
    database = _open_database(args.db)
    job = database.get_job(args.job_id)
    if job is None:
        raise DatabaseError(f"任务不存在：{args.job_id}")
    runtime_root = args.runtime_root.expanduser().resolve()
    record_path = args.record.expanduser().resolve()
    try:
        runtime_relative_record = record_path.relative_to(runtime_root.resolve())
    except ValueError as exc:
        raise AnalyzerError("source.json 必须位于项目 runtime 内") from exc
    if args.fixture:
        fixture = _load_fixture(args.fixture.expanduser().resolve())
        runner = lambda _: fixture
    else:
        runner = lambda analyzer_input: run_codex_analyzer(
            analyzer_input,
            log_path=record_path.parent / "logs" / "analyzer-evidence-view-v013.log",
        )
    artifacts = analyze_record_with_runner(
        record_path=record_path,
        runner=runner,
        runtime_root=runtime_root,
    )
    record = json.loads(record_path.read_text(encoding="utf-8"))
    _, manifest = load_evidence_manifest_for_record(
        record,
        runtime_root=runtime_root,
    )
    classification = record.get("classification") or {}
    quality = record.get("quality") or {}
    database.update_job_state(
        job_id=args.job_id,
        current_stage="analysis_materialized",
        runtime_item_relative_path=str(runtime_relative_record.parent),
        source_id=str(manifest["source_id"]),
        transcript_status=str(
            (quality.get("transcript") or {}).get("status") or "failed"
        ),
        visual_status=str(
            (quality.get("visual") or {}).get("status") or "failed"
        ),
        content_mode=str(classification.get("content_mode") or "unknown"),
        content_class=str(classification.get("content_class") or "uncertain"),
    )
    database.register_evidence_manifest(
        job_id=args.job_id,
        manifest=manifest,
    )
    database.bind_analysis_artifacts(
        job_id=args.job_id,
        draft_sha256=artifacts.draft_sha256,
        evidence_manifest_hash=artifacts.evidence_manifest_hash,
        analyzer_version=ANALYZER_VERSION,
        prompt_version=PROMPT_VERSION,
        schema_version=SCHEMA_VERSION,
    )
    review_id = database.create_review(
        job_id=args.job_id,
        object_id=str(manifest["source_id"]),
    )
    _print_json(
        {
            "status": "pending_review",
            "job_id": args.job_id,
            "review_id": review_id,
            "draft_sha256": artifacts.draft_sha256,
            "evidence_manifest_hash": artifacts.evidence_manifest_hash,
        }
    )
    return 0


def run_review_list(args: argparse.Namespace) -> int:
    database = _open_database(args.db)
    _print_json(
        database.pending_reviews(
            job_id=args.job_id,
            conversation_id=args.conversation_id,
        )
    )
    return 0


def run_review_weixin(args: argparse.Namespace) -> int:
    app_config = load_app_config(args.config)
    database = _open_database(args.db)
    result = handle_review_command(
        database=database,
        config=app_config,
        payload=_read_json_input(args.input),
        runtime_root=args.runtime_root.expanduser().resolve(),
    )
    _print_json(result)
    return 0


def run_review_decision(args: argparse.Namespace) -> int:
    if not args.job_id and not args.conversation_id:
        raise DatabaseError(
            "模糊审核必须提供 conversation_id，或明确指定 Job ID"
        )
    database = _open_database(args.db)
    review = database.select_pending_review(
        job_id=args.job_id,
        conversation_id=args.conversation_id,
    )
    bindings = database.review_bindings(str(review["review_id"]))
    resolved = database.resolve_review(
        review_id=str(review["review_id"]),
        decision=args.decision,
        reviewer_id=args.reviewer_id,
        bindings=bindings,
        decision_note=args.note,
    )
    _print_json(
        {
            "job_id": resolved["job_id"],
            "review_id": resolved["review_id"],
            "status": resolved["status"],
        }
    )
    return 0


def run_projection(args: argparse.Namespace) -> int:
    app_config = load_app_config(args.config)
    config = app_config.vaults
    database = _open_database(args.db)
    target = project_approved_source(
        database=database,
        config=config,
        job_id=args.job_id,
        review_id=args.review_id,
        runtime_root=args.runtime_root.expanduser().resolve(),
        gray_mode_enabled=app_config.worker.gray_mode.enabled,
    )
    _print_json(
        {
            "job_id": args.job_id,
            "status": "committed",
            "target_relative_path": target.relative_to(
                Path(database.get_job(args.job_id)["target_root_snapshot"])
            ).as_posix(),
        }
    )
    return 0


def run_projection_reconcile(args: argparse.Namespace) -> int:
    app_config = load_app_config(args.config)
    config = app_config.vaults
    database = _open_database(args.db)
    _print_json(
        reconcile_projections(
            database=database,
            config=config,
            runtime_root=args.runtime_root.expanduser().resolve(),
            gray_mode_enabled=app_config.worker.gray_mode.enabled,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="douyin-knowledge")
    subparsers = parser.add_subparsers(dest="command", required=True)
    add_vault_parser(subparsers)
    add_intake_parser(subparsers)
    add_job_parser(subparsers)
    add_db_parser(subparsers)
    add_notification_parser(subparsers)
    add_analyze_parser(subparsers)
    add_review_parser(subparsers)
    add_projection_parser(subparsers)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        return int(args.handler(args))
    except QueueCapacityError as exc:
        _print_json(
            {
                "status": "blocked",
                "error_code": "queue_capacity",
                "message": str(exc),
            }
        )
        return 2
    except ReviewCapacityError as exc:
        _print_json(
            {
                "status": "blocked",
                "error_code": "review_capacity",
                "message": str(exc),
            }
        )
        return 2
    except (
        AnalyzerError,
        AppConfigError,
        DatabaseError,
        JobInputError,
        ProjectionError,
        ProjectionStateError,
        ReviewCommandError,
        VaultConfigError,
        OSError,
    ) as exc:
        print(f"状态：blocked", file=sys.stderr)
        print(f"原因：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
