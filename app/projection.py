from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from app.analyzer import (
    AnalyzerError,
    file_sha256,
    load_evidence_manifest_for_record,
    render_source_note,
    validate_analyzer_input,
    validate_analyzer_output,
)
from app.db import (
    Database,
    DatabaseError,
    ProjectionStateError,
    sha256_text,
)
from app.vaults import (
    VaultConfig,
    VaultConfigError,
    validate_frozen_target,
    validate_vault_layout,
)


SOURCE_DIRECTORY = Path("10-视频来源")
SOURCE_NOTE_PROJECTION_POLICIES = {
    "source_note_only",
    "approved_source_only",
}
SOURCE_NOTE_FRONTMATTER_FIELDS = (
    "graph_id",
    "source_id",
    "review_id",
    "type",
    "platform",
    "video_id",
    "content_mode",
    "content_class",
    "evidence_manifest_hash",
    "analyzer_version",
    "prompt_version",
    "schema_version",
    "review_status",
    "external_verification_status",
)


class ProjectionError(RuntimeError):
    """A Source Note projection cannot advance without risking inconsistency."""


class GrayModeProjectionBlocked(ProjectionError):
    """Gray mode forbids every Vault projection and publication side effect."""


class ProjectionPolicyViolation(ProjectionError):
    """The configured projection policy forbids the requested target."""

    reason = "projection_policy_violation"

    def __init__(self, message: str):
        super().__init__(f"{self.reason}: {message}")


ProjectionHook = Callable[[str, Mapping[str, Any]], None]


@dataclass(frozen=True)
class ProjectionContext:
    job: dict[str, Any]
    review: dict[str, Any]
    analyzer_input: dict[str, Any]
    analysis: dict[str, Any]
    content: str
    content_sha256: str
    target_relative_path: Path


def filename_slug(value: str) -> str:
    slug = value.replace("“", "").replace("”", "")
    slug = re.sub(r'[<>:"/\\|?*：。！？；，、]+', "-", slug)
    slug = re.sub(r"\s+", "-", slug)
    slug = re.sub(r"-+", "-", slug).strip("-. ")
    return (slug or "抖音来源笔记")[:80].rstrip("-")


def _runtime_path(runtime_root: Path, value: str | Path) -> Path:
    raw = Path(value)
    candidate = raw.resolve() if raw.is_absolute() else (runtime_root / raw).resolve()
    try:
        candidate.relative_to(runtime_root.resolve())
    except ValueError as exc:
        raise ProjectionError("投影只能读取项目 runtime 内的分析产物") from exc
    return candidate


def _read_json(path: Path, *, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProjectionError(f"{label} 无法读取或不是有效 JSON") from exc
    if not isinstance(value, dict):
        raise ProjectionError(f"{label} 根节点必须是对象")
    return value


def _safe_target(root: Path, relative: Path) -> Path:
    if relative.is_absolute() or ".." in relative.parts:
        raise ProjectionError("投影目标必须是 Vault 内安全相对路径")
    target = (root / relative).resolve()
    if root.resolve() not in target.parents:
        raise ProjectionError("投影目标逃逸 Vault")
    return target


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _atomic_write(path: Path, content: str, *, temporary: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    _fsync_directory(path.parent)


def _frontmatter(content: str) -> dict[str, str]:
    lines = content.splitlines()
    if not lines or lines[0] != "---":
        raise ProjectionError("Source Note 缺少 Frontmatter")
    try:
        end = lines.index("---", 1)
    except ValueError as exc:
        raise ProjectionError("Source Note Frontmatter 未闭合") from exc
    values: dict[str, str] = {}
    for line in lines[1:end]:
        if not line.strip():
            continue
        key, separator, value = line.partition(":")
        key = key.strip()
        if not separator or not key or not value.strip():
            raise ProjectionError("Source Note Frontmatter 包含无效字段")
        if key in values:
            raise ProjectionError(f"Source Note Frontmatter 字段重复：{key}")
        values[key] = value.strip()
    return values


def _validate_approved_frontmatter(
    *,
    content: str,
    analyzer_input: Mapping[str, Any],
    review: Mapping[str, Any],
) -> None:
    values = _frontmatter(content)
    required = set(SOURCE_NOTE_FRONTMATTER_FIELDS)
    missing = sorted(required - set(values))
    extra = sorted(set(values) - required)
    if missing:
        raise ProjectionError(
            "Source Note Frontmatter 缺少字段：" + "、".join(missing)
        )
    if extra:
        raise ProjectionError(
            "Source Note Frontmatter 包含未授权字段：" + "、".join(extra)
        )
    source = analyzer_input["source"]
    classification = analyzer_input["classification"]
    manifest = analyzer_input["evidence_manifest"]

    def quoted(value: Any) -> str:
        return json.dumps(str(value), ensure_ascii=False)

    expected = {
        "graph_id": quoted(source["source_id"]),
        "source_id": quoted(source["source_id"]),
        "review_id": quoted(review["review_id"]),
        "type": "source",
        "platform": "douyin",
        "video_id": quoted(source["video_id"]),
        "content_mode": quoted(classification["content_mode"]),
        "content_class": quoted(classification["content_class"]),
        "evidence_manifest_hash": quoted(manifest["manifest_hash"]),
        "analyzer_version": quoted(analyzer_input["analyzer_version"]),
        "prompt_version": quoted(analyzer_input["prompt_version"]),
        "schema_version": quoted(analyzer_input["schema_version"]),
        "review_status": "approved",
        "external_verification_status": "unverified",
    }
    mismatched = sorted(
        key
        for key, expected_value in expected.items()
        if values.get(key) != expected_value
    )
    if mismatched:
        raise ProjectionError(
            "Source Note Frontmatter 绑定值不匹配："
            + "、".join(mismatched)
        )


def _validate_source_note_target(relative: Path) -> None:
    if (
        relative.parent != SOURCE_DIRECTORY
        or relative.suffix.lower() != ".md"
        or relative.name.startswith(".")
    ):
        raise ProjectionPolicyViolation(
            "source_note_only 仅允许 10-视频来源/*.md"
        )


def _context_for_job(
    *,
    database: Database,
    job_id: str,
    review_id: str,
    runtime_root: Path,
) -> ProjectionContext:
    job = database.get_job(job_id)
    review = database.get_review(review_id)
    if job is None:
        raise ProjectionError(f"任务不存在：{job_id}")
    if review is None or str(review["job_id"]) != job_id:
        raise ProjectionError("审核请求与任务不匹配")
    if review["status"] != "approved":
        raise ProjectionError("只有 approved Source Note 可以投影")
    for field in (
        "draft_sha256",
        "evidence_manifest_hash",
        "analyzer_version",
        "prompt_version",
        "schema_version",
        "target_profile_id",
        "target_root_snapshot",
    ):
        if str(review[field]) != str(job[field]):
            raise ProjectionError(f"审核绑定字段已变化：{field}")

    runtime_item = str(job.get("runtime_item_relative_path") or "")
    if not runtime_item:
        raise ProjectionError("任务缺少 runtime_item_relative_path")
    item_path = _runtime_path(runtime_root, runtime_item)
    record_path = item_path if item_path.is_file() else item_path / "source.json"
    record = _read_json(record_path, label="任务记录")
    analysis_entry = record.get("analysis") or {}
    input_value = analysis_entry.get("analyzer_input")
    output_value = analysis_entry.get("structured_output")
    draft_value = analysis_entry.get("note_draft")
    if not input_value or not output_value or not draft_value:
        raise ProjectionError("任务记录缺少完整 Analyzer 草稿绑定")
    input_path = _runtime_path(runtime_root, str(input_value))
    output_path = _runtime_path(runtime_root, str(output_value))
    draft_path = _runtime_path(runtime_root, str(draft_value))
    analyzer_input = _read_json(input_path, label="Analyzer 输入")
    analysis = _read_json(output_path, label="Analyzer 输出")
    try:
        _, canonical_manifest = load_evidence_manifest_for_record(
            record,
            project_root=runtime_root.parent,
            runtime_root=runtime_root,
        )
        validate_analyzer_input(analyzer_input)
        validate_analyzer_output(
            analysis,
            canonical_manifest,
            content_class=analyzer_input["classification"]["content_class"],
        )
    except AnalyzerError as exc:
        raise ProjectionError(str(exc)) from exc
    if file_sha256(draft_path) != str(review["draft_sha256"]):
        raise ProjectionError("Source Note 草稿哈希与审核绑定不一致")
    if (
        str(analyzer_input["evidence_manifest"]["manifest_hash"])
        != str(review["evidence_manifest_hash"])
    ):
        raise ProjectionError("Evidence Manifest 哈希与审核绑定不一致")
    try:
        content = render_source_note(
            analyzer_input,
            analysis,
            review_status="approved",
            review_id=str(review["review_id"]),
        )
    except AnalyzerError as exc:
        raise ProjectionError(str(exc)) from exc
    _validate_approved_frontmatter(
        content=content,
        analyzer_input=analyzer_input,
        review=review,
    )
    content_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
    title = str(analysis["source_note"]["title"])
    source_id = str(analyzer_input["source"]["source_id"])
    filename = f"{filename_slug(title)}--{filename_slug(source_id)}.md"
    return ProjectionContext(
        job=job,
        review=review,
        analyzer_input=analyzer_input,
        analysis=analysis,
        content=content,
        content_sha256=content_sha256,
        target_relative_path=SOURCE_DIRECTORY / filename,
    )


def _projection_identity(context: ProjectionContext) -> tuple[str, str, str]:
    payload = json.dumps(
        [
            context.review["review_id"],
            context.review["draft_sha256"],
            context.review["evidence_manifest_hash"],
            context.review["target_profile_id"],
            context.review["target_root_snapshot"],
            str(context.target_relative_path),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    projection_key = sha256_text(payload)
    operation_id = f"PROJ-{projection_key[:20].upper()}"
    publication_id = f"PUB-{projection_key[:20].upper()}"
    return projection_key, operation_id, publication_id


def _validate_projection_target(
    *,
    database: Database,
    context: ProjectionContext,
    config: VaultConfig,
) -> Path:
    target = database.frozen_target_for_job(context.job)
    profile = validate_frozen_target(target, config, purpose="normal")
    if (
        profile.mode != "default_write"
        or profile.projection_policy not in SOURCE_NOTE_PROJECTION_POLICIES
        or profile.allow_automatic_write
    ):
        raise ProjectionPolicyViolation(
            "Vault Profile 不允许 Source Note Only 投影"
        )
    _validate_source_note_target(context.target_relative_path)
    return validate_vault_layout(profile)


def project_approved_source(
    *,
    database: Database,
    config: VaultConfig,
    job_id: str,
    review_id: str,
    runtime_root: Path,
    gray_mode_enabled: bool,
    hook: ProjectionHook | None = None,
) -> Path:
    if gray_mode_enabled:
        database.record_projection_blocked_gray_mode(job_id=job_id)
        raise GrayModeProjectionBlocked(
            "P0-E 灰度模式禁止 projection 与 publication"
        )
    context = _context_for_job(
        database=database,
        job_id=job_id,
        review_id=review_id,
        runtime_root=runtime_root,
    )
    try:
        vault_root = _validate_projection_target(
            database=database,
            context=context,
            config=config,
        )
    except (VaultConfigError, DatabaseError) as exc:
        raise ProjectionError(str(exc)) from exc
    projection_key, operation_id, publication_id = _projection_identity(context)
    temporary_relative = context.target_relative_path.with_name(
        f".{context.target_relative_path.name}.{operation_id}.tmp"
    )
    try:
        operation = database.create_projection_operation(
            operation_id=operation_id,
            projection_key=projection_key,
            review_id=review_id,
            target_relative_path=context.target_relative_path.as_posix(),
            temp_relative_path=temporary_relative.as_posix(),
        )
    except (DatabaseError, ProjectionStateError) as exc:
        raise ProjectionError(str(exc)) from exc
    target_path = _safe_target(vault_root, context.target_relative_path)
    temporary_path = _safe_target(vault_root, temporary_relative)

    status = str(operation["status"])
    if status == "conflict":
        raise ProjectionError("投影已处于 conflict，必须人工处理")
    if status == "failed":
        raise ProjectionError("投影已处于 failed，必须人工处理")
    if status == "committed":
        if not target_path.is_file():
            database.mark_committed_projection_anomaly(
                operation_id=operation_id,
                message="committed Source Note 文件缺失",
            )
            raise ProjectionError("已提交 Source Note 文件缺失，拒绝静默重建")
        current_hash = file_sha256(target_path)
        if current_hash != str(operation["written_sha256"]):
            database.mark_projection_conflict(
                operation_id=operation_id,
                message="已提交 Source Note 内容哈希不匹配",
            )
            raise ProjectionError("已提交 Source Note 内容发生冲突")
        return target_path

    if target_path.is_file():
        current_hash = file_sha256(target_path)
        if current_hash != context.content_sha256:
            database.mark_projection_conflict(
                operation_id=operation_id,
                message="同名 Source Note 已存在且内容不同",
            )
            raise ProjectionError("同名 Source Note 已存在且内容不同")
    elif status == "file_written":
        database.mark_projection_conflict(
            operation_id=operation_id,
            message="file_written Source Note 文件缺失",
        )
        raise ProjectionError("file_written Source Note 文件缺失")
    else:
        _atomic_write(
            target_path,
            context.content,
            temporary=temporary_path,
        )
        if hook:
            hook("after_atomic_rename", {"operation_id": operation_id})

    actual_hash = file_sha256(target_path)
    if actual_hash != context.content_sha256:
        database.mark_projection_conflict(
            operation_id=operation_id,
            message="Source Note 写入后哈希不匹配",
        )
        raise ProjectionError("Source Note 写入后哈希不匹配")
    operation = database.mark_projection_file_written(
        operation_id=operation_id,
        written_sha256=actual_hash,
    )
    if hook:
        hook("after_file_written", operation)
    database.commit_projection(
        operation_id=operation_id,
        publication_id=publication_id,
    )
    return target_path


def reconcile_projections(
    *,
    database: Database,
    config: VaultConfig,
    runtime_root: Path,
    gray_mode_enabled: bool,
) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    operations = database.list_projection_operations(
        projection_kind="audit_source_note"
    )
    if gray_mode_enabled:
        job_ids = {
            str(operation["job_id"])
            for operation in operations
        }
        for job_id in sorted(job_ids):
            database.record_projection_blocked_gray_mode(job_id=job_id)
        raise GrayModeProjectionBlocked(
            "P0-E 灰度模式禁止 projection reconcile"
        )
    for operation in operations:
        operation_id = str(operation["operation_id"])
        status = str(operation["status"])
        if status in {"conflict", "failed"}:
            results.append(
                {"operation_id": operation_id, "status": status}
            )
            continue
        try:
            target = project_approved_source(
                database=database,
                config=config,
                job_id=str(operation["job_id"]),
                review_id=str(operation["review_id"]),
                runtime_root=runtime_root,
                gray_mode_enabled=False,
            )
            results.append(
                {
                    "operation_id": operation_id,
                    "status": "committed",
                    "target_relative_path": str(
                        target.relative_to(
                            Path(str(operation["target_root_snapshot"]))
                        )
                    ),
                }
            )
        except ProjectionError as exc:
            current = database.get_projection_operation(operation_id)
            results.append(
                {
                    "operation_id": operation_id,
                    "status": str((current or operation)["status"]),
                    "error": str(exc),
                }
            )
    return results
