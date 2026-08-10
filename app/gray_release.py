from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from app.db import (
    DEFAULT_DB_PATH,
    Database,
    GrayJobClaimError,
    GrayReleaseError,
)


def _print(payload: dict[str, Any]) -> None:
    print(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="创建、检查和关闭可审计的 Gray Release。",
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    subparsers = parser.add_subparsers(dest="command", required=True)

    create = subparsers.add_parser("create")
    create.add_argument("--release-id", required=True)
    create.add_argument("--job-id", action="append", required=True)
    create.add_argument("--expires-at", required=True)
    create.add_argument("--max-unique-tasks", type=int, required=True)
    create.add_argument("--purpose", required=True)
    create.add_argument("--created-by", required=True)
    create.add_argument("--allow-vault-projection", action="store_true")
    create.add_argument("--allow-publication", action="store_true")
    create.add_argument("--no-retry", action="store_true")

    dry_run = subparsers.add_parser("dry-run")
    dry_run.add_argument("--release-id", required=True)
    dry_run.add_argument("--job-id", required=True)
    dry_run.add_argument(
        "--allowed-sender-id",
        action="append",
        required=True,
    )
    dry_run.add_argument("--max-gray-jobs", type=int, required=True)

    status = subparsers.add_parser("status")
    status.add_argument("--release-id", required=True)

    close = subparsers.add_parser("close")
    close.add_argument("--release-id", required=True)
    return parser


def run(args: argparse.Namespace) -> int:
    database = Database(args.db)
    applied = database.migrate()
    if args.command == "create":
        result = database.create_gray_release(
            release_id=args.release_id,
            job_ids=args.job_id,
            expires_at=args.expires_at,
            max_unique_tasks=args.max_unique_tasks,
            allow_vault_projection=args.allow_vault_projection,
            allow_publication=args.allow_publication,
            purpose=args.purpose,
            created_by=args.created_by,
            retry_allowed=not args.no_retry,
        )
        release_status = result.pop("status")
        _print(
            {
                **result,
                "release_status": release_status,
                "migrations": applied,
                "status": "created",
            }
        )
        return 0
    if args.command == "dry-run":
        result = database.inspect_gray_release_claim(
            release_id=args.release_id,
            job_id=args.job_id,
            allowed_sender_ids=args.allowed_sender_id,
            max_gray_jobs=args.max_gray_jobs,
        )
        _print({"status": "allowed", "migrations": applied, **result})
        return 0
    if args.command == "status":
        result = database.get_gray_release(args.release_id)
        if result is None:
            raise GrayReleaseError(
                "gray_release_not_found",
                f"Gray Release 不存在：{args.release_id}",
            )
        release_status = result.pop("status")
        _print(
            {
                **result,
                "release_status": release_status,
                "migrations": applied,
                "status": "found",
            }
        )
        return 0
    if args.command == "close":
        result = database.close_gray_release(args.release_id)
        release_status = result.pop("status")
        _print(
            {
                **result,
                "release_status": release_status,
                "migrations": applied,
                "status": "closed",
            }
        )
        return 0
    raise GrayReleaseError(
        "unknown_gray_release_command",
        f"未知 Gray Release 命令：{args.command}",
    )


def main() -> int:
    args = build_parser().parse_args()
    try:
        return run(args)
    except (GrayReleaseError, GrayJobClaimError) as exc:
        _print(
            {
                "status": "blocked",
                "error_code": exc.reason,
                "message": str(exc),
            }
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
