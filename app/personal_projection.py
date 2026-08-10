from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from app.db import (
    DEFAULT_DB_PATH,
    Database,
    ProjectionStateError,
)
from app.personal_note import file_sha256, load_json_object
from app.vaults import (
    VaultConfig,
    VaultConfigError,
    VaultTarget,
    load_vault_config,
    validate_frozen_target,
    validate_vault_layout,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RUNTIME_ROOT = PROJECT_ROOT / "runtime"
PERSONAL_CANDIDATE_DIRECTORY = Path("personal-source-note-candidates")
SOURCE_NOTE_DIRECTORY = Path("10-视频来源")
PERSONAL_PROJECTION_KIND = "personal_source_note"
HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
ProjectionHook = Callable[[str, Mapping[str, Any]], None]


class PersonalProjectionError(RuntimeError):
    """A Personal Source Note cannot be projected without breaking its binding."""


@dataclass(frozen=True)
class PersonalProjectionContext:
    job: dict[str, Any]
    review: dict[str, Any]
    approval: dict[str, Any]
    candidate_path: Path
    candidate_record_path: Path
    candidate_sha256: str
    candidate_bytes: bytes
    target_relative_path: Path
    target_path: Path


@dataclass(frozen=True)
class PersonalProjectionPlan:
    status: str
    dry_run: bool
    job_id: str
    review_id: str
    source_id: str
    candidate_path: str
    candidate_sha256: str
    target_path: str
    target_relative_path: str
    target_exists: bool
    target_sha256: str | None
    would_create_projection_operations: int
    would_create_internal_publication_ledger: int
    vault_write: bool
    external_publication: bool
    personal_main_write: bool


def _runtime_candidate_path(runtime_root: Path, value: str | Path) -> Path:
    runtime = runtime_root.expanduser().resolve()
    root = (runtime / PERSONAL_CANDIDATE_DIRECTORY).resolve()
    raw = Path(value).expanduser()
    if raw.is_absolute():
        candidate = raw.resolve()
    elif raw.exists():
        candidate = raw.resolve()
    else:
        candidate = (runtime / raw).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise PersonalProjectionError(
            "Personal 候选必须位于 runtime/personal-source-note-candidates"
        ) from exc
    if candidate.name != "personal-source-note.md" or not candidate.is_file():
        raise PersonalProjectionError("Personal 候选文件不存在或文件名不正确")
    return candidate


def _relative_to_runtime(path: Path, runtime_root: Path) -> str:
    try:
        return str(path.resolve().relative_to(runtime_root.resolve()))
    except ValueError as exc:
        raise PersonalProjectionError("Personal 候选路径逃逸 runtime") from exc


def _safe_target(root: Path, relative: Path) -> Path:
    if relative.is_absolute() or ".." in relative.parts:
        raise PersonalProjectionError("Personal 投影目标必须是 Vault 内相对路径")
    target = (root / relative).resolve()
    if root.resolve() not in target.parents:
        raise PersonalProjectionError("Personal 投影目标逃逸 Vault")
    return target


def _filename_slug(value: str) -> str:
    slug = value.replace("“", "").replace("”", "")
    slug = re.sub(r'[<>:"/\\|?*：。！？；，、]+', "-", slug)
    slug = re.sub(r"\s+", "-", slug)
    slug = re.sub(r"-+", "-", slug).strip("-. ")
    return (slug or "抖音来源笔记")[:80].rstrip("-")


def _frontmatter_scalars(content: str) -> dict[str, str]:
    lines = content.splitlines()
    if not lines or lines[0] != "---":
        raise PersonalProjectionError("Personal 候选缺少 Frontmatter")
    try:
        end = lines.index("---", 1)
    except ValueError as exc:
        raise PersonalProjectionError("Personal 候选 Frontmatter 未闭合") from exc
    values: dict[str, str] = {}
    for line in lines[1:end]:
        key, separator, value = line.partition(":")
        if not separator:
            continue
        key = key.strip()
        value = value.strip()
        if key and value and not value.startswith("["):
            values[key] = value.strip("\"'")
    return values


def _title(content: str) -> str:
    lines = content.splitlines()
    try:
        frontmatter_end = lines.index("---", 1)
    except ValueError as exc:
        raise PersonalProjectionError("Personal 候选 Frontmatter 未闭合") from exc
    for line in lines[frontmatter_end + 1 :]:
        if line.startswith("# "):
            title = line[2:].strip()
            if title:
                return title
    raise PersonalProjectionError("Personal 候选缺少一级标题")


def _target_for(
    *,
    vault_root: Path,
    source_id: str,
    title: str,
) -> tuple[Path, Path]:
    relative = SOURCE_NOTE_DIRECTORY / f"{_filename_slug(title)}--{source_id}.md"
    return relative, _safe_target(vault_root, relative)


def _candidate_record(
    *,
    candidate_path: Path,
    candidate_sha256: str,
    job: Mapping[str, Any],
) -> tuple[Path, dict[str, Any]]:
    record_path = candidate_path.with_name("record.json")
    if not record_path.is_file():
        raise PersonalProjectionError("Personal 候选缺少 record.json")
    record = load_json_object(record_path)
    if record.get("status") != "candidate_ready":
        raise PersonalProjectionError("Personal 候选不是 candidate_ready")
    if bool(record.get("vault_written")):
        raise PersonalProjectionError("Personal 候选记录声称已经写入 Vault")
    expected = {
        "source_id": str(job["source_id"]),
        "video_id": str(job["source_id"]).removeprefix("SRC-DY-"),
        "note_sha256": candidate_sha256,
    }
    mismatched = [
        key for key, value in expected.items() if str(record.get(key)) != value
    ]
    if mismatched:
        raise PersonalProjectionError(
            "Personal 候选记录绑定不匹配：" + "、".join(mismatched)
        )
    note_path = Path(str(record.get("note_path") or "")).expanduser().resolve()
    if note_path != candidate_path.resolve():
        raise PersonalProjectionError("Personal 候选 record.json 的 note_path 不匹配")
    return record_path, record


def _validate_config_target(
    *,
    config: VaultConfig,
    job: Mapping[str, Any],
    require_write: bool,
) -> Path:
    if str(job["target_profile_id"]) != config.default_profile:
        raise PersonalProjectionError("Personal 投影只允许冻结的默认独立 Vault")
    if str(job["target_profile_id"]) == "personal_main":
        raise PersonalProjectionError("Personal 投影禁止写入个人主知识库")
    target = VaultTarget(
        profile_id=str(job["target_profile_id"]),
        root_snapshot=Path(str(job["target_root_snapshot"])).resolve(),
        config_hash=str(job["target_config_hash"]),
        mode=str(job["target_mode"]),
        projection_policy=str(job["target_projection_policy"]),
        frozen_at=str(job["target_frozen_at"]),
    )
    try:
        profile = validate_frozen_target(target, config, purpose="normal")
        return validate_vault_layout(profile, require_write=require_write)
    except VaultConfigError as exc:
        raise PersonalProjectionError(str(exc)) from exc


def validate_personal_projection(
    *,
    database: Database,
    config: VaultConfig,
    runtime_root: Path,
    job_id: str,
    review_id: str,
    candidate: str | Path,
    candidate_sha256: str,
    require_write: bool,
    require_approval_binding: bool = True,
) -> PersonalProjectionContext:
    if not HASH_PATTERN.fullmatch(candidate_sha256):
        raise PersonalProjectionError("候选 SHA-256 格式无效")
    job = database.get_job(job_id)
    review = database.get_review(review_id)
    if job is None:
        raise PersonalProjectionError(f"任务不存在：{job_id}")
    if review is None or str(review["job_id"]) != job_id:
        raise PersonalProjectionError("审核请求与任务不匹配")
    if review["status"] != "approved":
        raise PersonalProjectionError("Personal 候选尚未通过人工审核")
    if str(review["object_id"]) != str(job["source_id"]):
        raise PersonalProjectionError("审核对象与任务来源不匹配")
    candidate_path = _runtime_candidate_path(runtime_root, candidate)
    candidate_bytes = candidate_path.read_bytes()
    actual_sha256 = hashlib.sha256(candidate_bytes).hexdigest()
    if actual_sha256 != candidate_sha256:
        raise PersonalProjectionError("Personal 候选实际哈希与批准哈希不一致")
    candidate_record_path, _ = _candidate_record(
        candidate_path=candidate_path,
        candidate_sha256=candidate_sha256,
        job=job,
    )
    content = candidate_bytes.decode("utf-8")
    frontmatter = _frontmatter_scalars(content)
    expected_frontmatter = {
        "source_id": str(job["source_id"]),
        "video_id": str(job["source_id"]).removeprefix("SRC-DY-"),
        "platform": "douyin",
        "status": "organized",
    }
    mismatched = [
        key
        for key, value in expected_frontmatter.items()
        if frontmatter.get(key) != value
    ]
    if mismatched:
        raise PersonalProjectionError(
            "Personal 候选 Frontmatter 绑定不匹配：" + "、".join(mismatched)
        )
    approval = database.get_personal_candidate_approval(review_id)
    if require_approval_binding:
        if approval is None:
            raise PersonalProjectionError("Personal 候选缺少不可变批准绑定")
        expected_approval = {
            "job_id": job_id,
            "source_id": str(job["source_id"]),
            "candidate_relative_path": _relative_to_runtime(
                candidate_path,
                runtime_root,
            ),
            "candidate_sha256": candidate_sha256,
            "candidate_record_sha256": file_sha256(candidate_record_path),
        }
        mismatched = [
            key
            for key, value in expected_approval.items()
            if str(approval.get(key)) != value
        ]
        if mismatched:
            raise PersonalProjectionError(
                "Personal 候选批准绑定已失效：" + "、".join(mismatched)
            )
    elif approval is None:
        approval = {}
    vault_root = _validate_config_target(
        config=config,
        job=job,
        require_write=require_write,
    )
    target_relative_path, target_path = _target_for(
        vault_root=vault_root,
        source_id=str(job["source_id"]),
        title=_title(content),
    )
    return PersonalProjectionContext(
        job=job,
        review=review,
        approval=approval,
        candidate_path=candidate_path,
        candidate_record_path=candidate_record_path,
        candidate_sha256=candidate_sha256,
        candidate_bytes=candidate_bytes,
        target_relative_path=target_relative_path,
        target_path=target_path,
    )


def bind_approved_candidate(
    *,
    database: Database,
    config: VaultConfig,
    runtime_root: Path,
    job_id: str,
    review_id: str,
    candidate: str | Path,
    candidate_sha256: str,
) -> dict[str, Any]:
    context = validate_personal_projection(
        database=database,
        config=config,
        runtime_root=runtime_root,
        job_id=job_id,
        review_id=review_id,
        candidate=candidate,
        candidate_sha256=candidate_sha256,
        require_write=False,
        require_approval_binding=False,
    )
    return database.bind_personal_candidate_approval(
        review_id=review_id,
        job_id=job_id,
        source_id=str(context.job["source_id"]),
        candidate_relative_path=_relative_to_runtime(
            context.candidate_path,
            runtime_root,
        ),
        candidate_sha256=context.candidate_sha256,
        candidate_record_sha256=file_sha256(context.candidate_record_path),
    )


def _operation_identity(context: PersonalProjectionContext) -> tuple[str, str, str]:
    seed = "|".join(
        (
            PERSONAL_PROJECTION_KIND,
            str(context.review["review_id"]),
            context.candidate_sha256,
            str(context.target_relative_path),
        )
    )
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest().upper()
    return (
        f"PROJ-PERSONAL-{digest[:20]}",
        f"personal:{digest.lower()}",
        f"PUB-PERSONAL-{digest[:20]}",
    )


def dry_run_personal_projection(
    *,
    database: Database,
    config: VaultConfig,
    runtime_root: Path,
    job_id: str,
    review_id: str,
    candidate: str | Path,
    candidate_sha256: str,
) -> PersonalProjectionPlan:
    context = validate_personal_projection(
        database=database,
        config=config,
        runtime_root=runtime_root,
        job_id=job_id,
        review_id=review_id,
        candidate=candidate,
        candidate_sha256=candidate_sha256,
        require_write=False,
    )
    target_exists = context.target_path.exists()
    target_sha256 = file_sha256(context.target_path) if target_exists else None
    if target_sha256 is not None and target_sha256 != context.candidate_sha256:
        raise PersonalProjectionError("目标文件已存在且内容与批准候选冲突")
    operation_id, _, _ = _operation_identity(context)
    existing = database.get_projection_operation(operation_id)
    if existing is not None:
        if (
            str(existing["projection_kind"]) != PERSONAL_PROJECTION_KIND
            or str(existing["candidate_sha256"]) != context.candidate_sha256
        ):
            raise PersonalProjectionError("既有 Personal 投影操作绑定冲突")
    committed = bool(existing and existing["status"] == "committed")
    return PersonalProjectionPlan(
        status="already_committed" if committed else "ready",
        dry_run=True,
        job_id=job_id,
        review_id=review_id,
        source_id=str(context.job["source_id"]),
        candidate_path=str(context.candidate_path),
        candidate_sha256=context.candidate_sha256,
        target_path=str(context.target_path),
        target_relative_path=str(context.target_relative_path),
        target_exists=target_exists,
        target_sha256=target_sha256,
        would_create_projection_operations=0 if existing else 1,
        would_create_internal_publication_ledger=0 if committed else 1,
        vault_write=False,
        external_publication=False,
        personal_main_write=False,
    )


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _atomic_write_exact(
    *,
    target: Path,
    temporary: Path,
    content: bytes,
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with temporary.open("xb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, target)
    _fsync_directory(target.parent)


def project_personal_source_note(
    *,
    database: Database,
    config: VaultConfig,
    runtime_root: Path,
    job_id: str,
    review_id: str,
    candidate: str | Path,
    candidate_sha256: str,
    hook: ProjectionHook | None = None,
) -> Path:
    context = validate_personal_projection(
        database=database,
        config=config,
        runtime_root=runtime_root,
        job_id=job_id,
        review_id=review_id,
        candidate=candidate,
        candidate_sha256=candidate_sha256,
        require_write=True,
    )
    operation_id, projection_key, publication_id = _operation_identity(context)
    target_relative = str(context.target_relative_path)
    temp_relative = str(
        context.target_relative_path.with_name(f".{operation_id}.tmp")
    )
    existing_hash = (
        file_sha256(context.target_path) if context.target_path.exists() else None
    )
    if existing_hash is not None and existing_hash != context.candidate_sha256:
        raise PersonalProjectionError("目标文件已存在且内容与批准候选冲突")
    operation = database.create_projection_operation(
        operation_id=operation_id,
        projection_key=projection_key,
        review_id=review_id,
        target_relative_path=target_relative,
        temp_relative_path=temp_relative,
        expected_previous_sha256=existing_hash,
        projection_kind=PERSONAL_PROJECTION_KIND,
        candidate_sha256=context.candidate_sha256,
    )
    if hook:
        hook("after_planned", operation)
    if operation["status"] == "committed":
        if existing_hash != context.candidate_sha256:
            raise PersonalProjectionError("已提交投影的目标文件缺失或哈希变化")
        return context.target_path
    if operation["status"] in {"conflict", "failed"}:
        raise PersonalProjectionError(
            f"Personal 投影操作不可继续：{operation['status']}"
        )
    temporary = _safe_target(
        Path(str(context.job["target_root_snapshot"])),
        Path(temp_relative),
    )
    if operation["status"] == "planned":
        if context.target_path.exists():
            actual_hash = file_sha256(context.target_path)
            if actual_hash != context.candidate_sha256:
                database.mark_projection_conflict(
                    operation_id=operation_id,
                    message="目标文件已存在且哈希不匹配",
                )
                raise PersonalProjectionError("目标文件已存在且哈希不匹配")
        else:
            if temporary.exists():
                temporary.unlink()
            _atomic_write_exact(
                target=context.target_path,
                temporary=temporary,
                content=context.candidate_bytes,
            )
        actual_hash = file_sha256(context.target_path)
        if actual_hash != context.candidate_sha256:
            database.mark_projection_conflict(
                operation_id=operation_id,
                message="Personal Source Note 写入后哈希不匹配",
            )
            raise PersonalProjectionError(
                "Personal Source Note 写入后哈希不匹配"
            )
        operation = database.mark_projection_file_written(
            operation_id=operation_id,
            written_sha256=actual_hash,
        )
        if hook:
            hook("after_file_written", operation)
    if file_sha256(context.target_path) != context.candidate_sha256:
        raise PersonalProjectionError("提交前目标文件哈希与批准候选不一致")
    database.commit_projection(
        operation_id=operation_id,
        publication_id=publication_id,
    )
    return context.target_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bind, dry-run, or project one approved Personal Source Note."
    )
    parser.add_argument(
        "command",
        choices=("bind", "dry-run", "run"),
    )
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--review-id", required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--candidate-sha256", required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--runtime-root", type=Path, default=DEFAULT_RUNTIME_ROOT)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    database = Database(args.db)
    config = load_vault_config(args.config)
    try:
        if args.command == "bind":
            database.migrate()
            result: Any = bind_approved_candidate(
                database=database,
                config=config,
                runtime_root=args.runtime_root,
                job_id=args.job_id,
                review_id=args.review_id,
                candidate=args.candidate,
                candidate_sha256=args.candidate_sha256,
            )
        elif args.command == "dry-run":
            result = asdict(
                dry_run_personal_projection(
                    database=database,
                    config=config,
                    runtime_root=args.runtime_root,
                    job_id=args.job_id,
                    review_id=args.review_id,
                    candidate=args.candidate,
                    candidate_sha256=args.candidate_sha256,
                )
            )
        else:
            result = {
                "status": "committed",
                "target_path": str(
                    project_personal_source_note(
                        database=database,
                        config=config,
                        runtime_root=args.runtime_root,
                        job_id=args.job_id,
                        review_id=args.review_id,
                        candidate=args.candidate,
                        candidate_sha256=args.candidate_sha256,
                    )
                ),
                "external_publication": False,
            }
    except (PersonalProjectionError, ProjectionStateError, VaultConfigError) as exc:
        print(json.dumps({"status": "blocked", "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
