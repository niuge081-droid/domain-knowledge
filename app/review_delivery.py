from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.db import DEFAULT_DB_PATH, Database
from app.personal_note import load_json_object
from app.personal_source_note import DEFAULT_OUTPUT_ROOT
from app.review_pdf import (
    PdfValidation,
    ReviewPdfError,
    file_sha256,
    markdown_title,
    render_review_pdf,
)
from app.settings import AppConfig, load_app_config


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RUNTIME_ROOT = PROJECT_ROOT / "runtime"
_UNSAFE_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class ReviewDeliveryError(RuntimeError):
    """A review PDF delivery cannot be planned without violating a gate."""


@dataclass(frozen=True)
class FrozenCandidate:
    note_path: Path
    markdown_relative_path: str
    candidate_sha256: str
    title: str


def _ensure_child(path: Path, root: Path, *, label: str) -> Path:
    resolved = path.expanduser().resolve()
    try:
        resolved.relative_to(root.expanduser().resolve())
    except ValueError as exc:
        raise ReviewDeliveryError(f"{label} 越出允许目录") from exc
    return resolved


def _safe_source_id(value: str) -> str:
    safe = "".join(
        character
        for character in value
        if character.isalnum() or character in {"-", "_"}
    )
    if not safe or safe != value:
        raise ReviewDeliveryError("source_id 无法形成安全候选路径")
    return safe


def _safe_filename(title: str, *, local_date: str, sequence: int) -> str:
    clean = _UNSAFE_FILENAME.sub("_", title)
    clean = re.sub(r"\s+", " ", clean).strip(" ._")
    if not clean:
        clean = "Personal知识笔记"
    clean = clean[:70].rstrip(" ._")
    return f"{local_date}_第{sequence:02d}个_{clean}.pdf"


def resolve_frozen_candidate(
    job: dict[str, Any],
    *,
    runtime_root: Path,
) -> FrozenCandidate:
    runtime = runtime_root.expanduser().resolve()
    source_id = str(job.get("source_id") or "")
    candidate_root = _ensure_child(
        DEFAULT_OUTPUT_ROOT,
        runtime,
        label="候选根目录",
    )
    source_root = _ensure_child(
        candidate_root / _safe_source_id(source_id),
        candidate_root,
        label="候选来源目录",
    )
    candidates: list[tuple[str, Path, dict[str, Any]]] = []
    for record_path in source_root.glob("*/record.json"):
        note_path = record_path.parent / "personal-source-note.md"
        if not note_path.is_file():
            continue
        record = load_json_object(record_path)
        if (
            str(record.get("status")) == "candidate_ready"
            and str(record.get("source_id")) == source_id
            and str(record.get("note_sha256") or "").lower()
            == file_sha256(note_path)
        ):
            candidates.append(
                (str(record.get("created_at") or ""), note_path, record)
            )
    if not candidates:
        raise ReviewDeliveryError("没有找到可发送的 Personal 候选")
    _, note_path, record = sorted(candidates, key=lambda item: item[0])[-1]
    candidate_hash = str(record["note_sha256"]).lower()
    markdown_relative = note_path.resolve().relative_to(runtime).as_posix()
    markdown = note_path.read_text(encoding="utf-8")
    return FrozenCandidate(
        note_path=note_path.resolve(),
        markdown_relative_path=markdown_relative,
        candidate_sha256=candidate_hash,
        title=markdown_title(markdown),
    )


@dataclass
class ReviewDeliveryService:
    database: Database
    config: AppConfig
    runtime_root: Path = DEFAULT_RUNTIME_ROOT

    def validate_safety(self, *, allow_disabled: bool = False) -> None:
        settings = self.config.review_delivery
        if not settings.enabled and not allow_disabled:
            raise ReviewDeliveryError("review_delivery.enabled 未开启")
        if not self.config.notifications.enabled and not allow_disabled:
            raise ReviewDeliveryError("notifications.enabled 未开启")
        if not self.config.notifications.allowed_sender_ids:
            raise ReviewDeliveryError("审核文件 sender 白名单为空")
        for profile in self.config.vaults.profiles.values():
            if profile.allow_automatic_write:
                raise ReviewDeliveryError(
                    f"Vault profile 禁止自动写入：{profile.profile_id}"
                )
        artifact_root = settings.artifact_root.resolve()
        runtime_root = self.runtime_root.resolve()
        _ensure_child(
            artifact_root,
            runtime_root,
            label="PDF 审核文件根目录",
        )

    def _eligible_job(
        self,
        *,
        job_id: str | None,
        excluded_job_ids: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        started_at = self.config.review_delivery.started_at
        if job_id is not None and not started_at:
            started_at = "1970-01-01T00:00:00+00:00"
        if not started_at:
            raise ReviewDeliveryError(
                "review_delivery.started_at 未配置"
            )
        return self.database.next_review_delivery_job(
            started_at=started_at,
            allowed_sender_ids=(
                self.config.notifications.allowed_sender_ids
            ),
            job_id=job_id,
            excluded_job_ids=excluded_job_ids,
        )

    def run_once(
        self,
        *,
        job_id: str | None = None,
        dry_run: bool = False,
        allow_disabled: bool = False,
    ) -> dict[str, Any]:
        self.validate_safety(allow_disabled=allow_disabled)
        excluded_job_ids: list[str] = []
        while True:
            job = self._eligible_job(
                job_id=job_id,
                excluded_job_ids=tuple(excluded_job_ids),
            )
            if job is None:
                return {"status": "idle", "job_id": job_id}
            candidate = resolve_frozen_candidate(
                job,
                runtime_root=self.runtime_root,
            )
            published = self.database.find_published_candidate(
                job_id=str(job["job_id"]),
                source_id=str(job["source_id"]),
                candidate_sha256=candidate.candidate_sha256,
            )
            if published is not None:
                result = {
                    "status": (
                        "already_published"
                        if dry_run
                        else "reused_existing_publication"
                    ),
                    "job_id": str(job["job_id"]),
                    "source_id": str(job["source_id"]),
                    "candidate_sha256": candidate.candidate_sha256,
                    "published_job_id": str(published["published_job_id"]),
                    "publication_id": str(published["publication_id"]),
                    "target_relative_path": str(
                        published["target_relative_path"]
                    ),
                    "vault_written": False,
                }
                if dry_run:
                    return result
                self.database.reuse_published_candidate(
                    job_id=str(job["job_id"]),
                    source_id=str(job["source_id"]),
                    candidate_sha256=candidate.candidate_sha256,
                )
                return result
            if job_id is not None:
                break
            deliveries = self.database.list_review_deliveries(
                job_id=str(job["job_id"])
            )
            already_accepted = any(
                str(delivery["candidate_sha256"])
                == candidate.candidate_sha256
                and str(delivery["renderer_version"])
                == self.config.review_delivery.renderer_version
                and str(delivery["status"]) == "accepted_by_provider"
                for delivery in deliveries
            )
            if not already_accepted:
                break
            excluded_job_ids.append(str(job["job_id"]))
        local_date = str(job["local_date"])
        sequence = int(job["daily_sequence"])
        filename = _safe_filename(
            candidate.title,
            local_date=local_date,
            sequence=sequence,
        )
        artifact_root = self.config.review_delivery.artifact_root.resolve()
        pdf_relative = (
            Path(str(job["job_id"]))
            / candidate.candidate_sha256[:16]
            / filename
        )
        output_path = _ensure_child(
            artifact_root / pdf_relative,
            artifact_root,
            label="PDF 输出路径",
        )
        plan = {
            "status": "dry_run" if dry_run else "planned",
            "job_id": str(job["job_id"]),
            "review_id": str(job["pending_review_id"]),
            "source_id": str(job["source_id"]),
            "candidate_sha256": candidate.candidate_sha256,
            "markdown_relative_path": candidate.markdown_relative_path,
            "pdf_relative_path": pdf_relative.as_posix(),
            "filename": filename,
            "local_date": local_date,
            "daily_sequence": sequence,
            "vault_written": False,
        }
        if dry_run:
            return plan
        delivery = self.database.plan_review_delivery(
            job_id=str(job["job_id"]),
            review_id=str(job["pending_review_id"]),
            source_id=str(job["source_id"]),
            candidate_sha256=candidate.candidate_sha256,
            renderer_version=self.config.review_delivery.renderer_version,
            markdown_relative_path=candidate.markdown_relative_path,
            pdf_relative_path=pdf_relative.as_posix(),
            filename=filename,
        )
        if str(delivery["status"]) == "accepted_by_provider":
            return {
                **plan,
                "status": "reused_accepted",
                "delivery_id": str(delivery["delivery_id"]),
                "pdf_sha256": str(delivery["pdf_sha256"]),
            }
        try:
            validation: PdfValidation = render_review_pdf(
                candidate.note_path,
                output_path,
                expected_candidate_sha256=candidate.candidate_sha256,
                footer_text=(
                    f"{local_date} · 今天第{sequence}个视频 · "
                    f"{job['job_id']}"
                ),
                max_pdf_bytes=self.config.review_delivery.max_pdf_bytes,
                timeout_seconds=(
                    self.config.review_delivery.render_timeout_seconds
                ),
            )
        except ReviewPdfError:
            raise
        caption = (
            f"{local_date}，今天第{sequence}个视频的知识笔记已整理完成。"
            "\n\n请直接打开 PDF 审核。"
            "\n确认写入 Obsidian，请回复：通过 或 确认。"
            "\n不保存，请回复：不通过。"
            "\n需要重新发送文件，请回复：重发。"
            f"\n\n内部编号：{job['job_id']}"
        )
        outbox = self.database.queue_rendered_review_delivery(
            delivery_id=str(delivery["delivery_id"]),
            pdf_sha256=validation.sha256,
            caption=caption,
        )
        return {
            **plan,
            "status": "queued",
            "delivery_id": str(delivery["delivery_id"]),
            "notification_id": str(outbox["notification_id"]),
            "pdf_sha256": validation.sha256,
            "pdf_size_bytes": validation.size_bytes,
            "pdf_page_count": validation.page_count,
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Render and queue one frozen Personal note review PDF",
    )
    parser.add_argument("--config", type=Path)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument(
        "--runtime-root",
        type=Path,
        default=DEFAULT_RUNTIME_ROOT,
    )
    parser.add_argument("--job-id")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--allow-disabled",
        action="store_true",
        help="Explicit one-job gray gate; requires --job-id",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.once:
        raise ReviewDeliveryError("审核文件服务只允许 --once")
    if args.allow_disabled and not args.job_id:
        raise ReviewDeliveryError("--allow-disabled 必须绑定 --job-id")
    config = load_app_config(args.config)
    if (
        not config.review_delivery.enabled
        and not args.allow_disabled
        and not args.dry_run
    ):
        raise ReviewDeliveryError("review_delivery.enabled 未开启")
    database = Database(args.db)
    database.migrate()
    result = ReviewDeliveryService(
        database=database,
        config=config,
        runtime_root=args.runtime_root,
    ).run_once(
        job_id=args.job_id,
        dry_run=args.dry_run,
        allow_disabled=args.allow_disabled or args.dry_run,
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ReviewDeliveryError, ReviewPdfError) as exc:
        raise SystemExit(str(exc)) from exc
