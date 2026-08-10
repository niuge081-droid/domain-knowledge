from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.db import DEFAULT_DB_PATH, Database, DatabaseError
from app.settings import AppConfig, AppConfigError, load_app_config


class WatchdogError(RuntimeError):
    """The operational Watchdog cannot continue safely."""


@dataclass
class Watchdog:
    database: Database
    config: AppConfig

    def validate_safety(self, *, allow_disabled: bool = False) -> None:
        settings = self.config.watchdog
        if not settings.enabled and not allow_disabled:
            raise WatchdogError("watchdog.enabled 未开启")
        if not settings.notify_only:
            raise WatchdogError("P0 Watchdog 只允许 notify-only")

    def run_once(self, *, allow_disabled: bool = False) -> dict[str, Any]:
        self.validate_safety(allow_disabled=allow_disabled)
        stale = self.database.list_stale_runtime_heartbeats(
            heartbeat_grace_seconds=(
                self.config.watchdog.heartbeat_grace_seconds
            )
        )
        observed: list[str] = []
        for item in stale:
            if self.database.record_watchdog_timeout(
                job_id=str(item["job_id"]),
                claim_epoch=int(item["claim_epoch"]),
                worker_id=str(item["worker_id"]),
                observed_stage=str(item["current_stage"]),
            ):
                observed.append(str(item["job_id"]))
        return {
            "status": "ok",
            "notify_only": True,
            "observed_jobs": observed,
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Observe stale worker heartbeats without killing processes",
    )
    parser.add_argument("--config", type=Path)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--simulate",
        action="store_true",
        help="Allow one read/DB-only scan while disabled",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.once:
        raise WatchdogError("P0 只允许 --once；长期服务需后续门禁")
    config = load_app_config(args.config)
    if not config.watchdog.enabled and not args.simulate:
        raise WatchdogError("Watchdog 未启用")
    database = Database(args.db)
    database.migrate()
    result = Watchdog(database=database, config=config).run_once(
        allow_disabled=args.simulate
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (AppConfigError, DatabaseError, WatchdogError) as exc:
        print(str(exc))
        raise SystemExit(2) from exc
