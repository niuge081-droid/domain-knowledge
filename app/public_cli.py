from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import traceback

from app.public_config import (
    PublicConfigError,
    initialize_public_config,
    load_public_config,
)
from app.public_doctor import run_doctor
from app.public_pipeline import PublicPipelineError, ingest_source


JOB_ID = re.compile(r"^JOB-[A-F0-9]{16}$")


def _add_config(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", type=Path, help="Public TOML configuration path")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="domain-knowledge",
        description="Turn fragmented media into a connected, reviewable Obsidian knowledge graph.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="show an internal traceback for debugging",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init", help="create an isolated public configuration")
    _add_config(init_parser)
    init_parser.add_argument("--data-dir", type=Path)
    init_parser.add_argument("--vault", type=Path)
    init_parser.add_argument("--force", action="store_true")
    init_parser.set_defaults(handler=_run_init)

    doctor_parser = subparsers.add_parser("doctor", help="check public runtime readiness")
    _add_config(doctor_parser)
    doctor_parser.set_defaults(handler=_run_doctor)

    ingest_parser = subparsers.add_parser("ingest", help="generate Source Note and canonical anchors")
    ingest_parser.add_argument("source", help="demo, a JSON evidence fixture, or a local media file")
    ingest_parser.add_argument("--evidence", type=Path, help="explicit evidence JSON for local media")
    _add_config(ingest_parser)
    ingest_parser.set_defaults(handler=_run_ingest)

    status_parser = subparsers.add_parser("status", help="show public job results")
    status_parser.add_argument("job_id", nargs="?")
    _add_config(status_parser)
    status_parser.set_defaults(handler=_run_status)
    return parser


def _run_init(args: argparse.Namespace) -> int:
    config = initialize_public_config(
        config_path=args.config,
        data_dir=args.data_dir,
        vault_dir=args.vault,
        force=bool(args.force),
    )
    print("PASS configuration initialized")
    print(f"config: {config.path}")
    print(f"data: {config.data_dir}")
    print(f"vault: {config.vault_dir}")
    return 0


def _run_doctor(args: argparse.Namespace) -> int:
    report = run_doctor(args.config)
    for check in report.checks:
        print(f"{check.status} {check.name}: {check.detail}")
    return report.exit_code


def _run_ingest(args: argparse.Namespace) -> int:
    config = load_public_config(args.config)
    result = ingest_source(
        args.source,
        config=config,
        evidence_path=args.evidence,
    )
    print("PASS ingest completed")
    print(f"job: {result.job_id}")
    print(f"source_note: {result.source_note_path.relative_to(config.vault_dir).as_posix()}")
    print(f"anchors: {len(result.anchor_paths)}")
    print(f"wikilinks: {result.wikilinks.resolved_links}/{result.wikilinks.total_links}")
    return 0


def _status_records(data_dir: Path) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for path in sorted((data_dir / "jobs").glob("JOB-*/status.json")):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def _run_status(args: argparse.Namespace) -> int:
    config = load_public_config(args.config)
    records = _status_records(config.data_dir)
    if args.job_id:
        if not JOB_ID.fullmatch(args.job_id):
            raise PublicPipelineError("job ID format is invalid")
        records = [record for record in records if record.get("job_id") == args.job_id]
        if not records:
            raise PublicPipelineError("job does not exist")
    print("PASS status")
    if not records:
        print("no jobs")
        return 0
    for record in records:
        outputs = record.get("outputs") if isinstance(record.get("outputs"), dict) else {}
        source_note = outputs.get("source_note", "unknown")
        review_state = record.get("review_state", "unknown")
        print(
            f"{record.get('job_id')} {record.get('status')} {source_note} "
            f"review={review_state}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (PublicConfigError, PublicPipelineError) as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return 2
    except Exception:
        print("FAIL unexpected internal error", file=sys.stderr)
        if args.verbose:
            traceback.print_exc()
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
