from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Mapping

from app.anchor_preview import (
    PREVIEW_MARKER,
    audit_preview,
    body_without_anchor_section,
)
from app.personal_projection import _atomic_write_exact, _fsync_directory


class FormalAnchorMigrationError(RuntimeError):
    """The approved v1.1 preview cannot be applied to the formal Vault safely."""


MigrationHook = Callable[[str, dict[str, object]], None]


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _load_receipt(preview: Path) -> dict[str, Any]:
    path = preview / ".preview" / "receipt.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FormalAnchorMigrationError("Preview receipt 不存在或损坏") from exc
    if not isinstance(value, dict):
        raise FormalAnchorMigrationError("Preview receipt 格式错误")
    return value


def _formal_documents(root: Path, directory: str) -> dict[str, Path]:
    path = root / directory
    if not path.is_dir():
        raise FormalAnchorMigrationError(f"Vault 缺少目录：{directory}")
    return {item.name: item for item in sorted(path.glob("*.md"))}


def _validate_anchor_documents(paths: Mapping[str, Path]) -> None:
    canonical_names: set[str] = set()
    for name, path in paths.items():
        text = path.read_text(encoding="utf-8")
        expected = Path(name).stem
        canonical_line = next(
            (line for line in text.splitlines() if line.startswith("canonical:")),
            None,
        )
        if canonical_line is None:
            raise FormalAnchorMigrationError(f"知识锚点缺少 canonical：{name}")
        raw = canonical_line.split(":", 1)[1].strip()
        try:
            canonical = json.loads(raw)
        except json.JSONDecodeError:
            canonical = raw.strip("'\"")
        if canonical != expected:
            raise FormalAnchorMigrationError(f"知识锚点文件名与 canonical 不一致：{name}")
        if canonical in canonical_names:
            raise FormalAnchorMigrationError(f"重复 canonical anchor：{canonical}")
        canonical_names.add(canonical)


def _validate_preview_contract(
    *,
    vault: Path,
    preview: Path,
    expected_registry_sha256: str,
) -> tuple[dict[str, Any], dict[str, Path], dict[str, Path], dict[str, Path], dict[str, Path]]:
    vault = vault.resolve()
    preview = preview.resolve()
    if vault == preview or vault in preview.parents or preview in vault.parents:
        raise FormalAnchorMigrationError("Preview 与正式 Vault 不得重合或嵌套")
    if not (preview / PREVIEW_MARKER).is_file():
        raise FormalAnchorMigrationError("Preview 缺少 v1.1 隔离标记")

    receipt = _load_receipt(preview)
    if receipt.get("status") != "preview_ready":
        raise FormalAnchorMigrationError("Preview 未处于 preview_ready")
    if receipt.get("writes_to_production_vault") is not False:
        raise FormalAnchorMigrationError("Preview receipt 生产写入声明异常")
    if Path(str(receipt.get("source_vault", ""))).resolve() != vault:
        raise FormalAnchorMigrationError("Preview 不属于当前正式 Vault")
    if Path(str(receipt.get("output_vault", ""))).resolve() != preview:
        raise FormalAnchorMigrationError("Preview receipt 输出路径不匹配")
    if receipt.get("reviewed_registry_sha256") != expected_registry_sha256:
        raise FormalAnchorMigrationError("Preview Registry SHA-256 不匹配")

    formal_sources = _formal_documents(vault, "10-视频来源")
    preview_sources = _formal_documents(preview, "10-视频来源")
    formal_anchors = _formal_documents(vault, "20-知识锚点")
    preview_anchors = _formal_documents(preview, "20-知识锚点")
    if set(formal_sources) != set(preview_sources):
        raise FormalAnchorMigrationError("Preview 与正式 Vault 的 Source Note 集合不一致")
    extra_anchors = sorted(set(formal_anchors) - set(preview_anchors))
    if extra_anchors:
        raise FormalAnchorMigrationError(f"正式 Vault 存在计划外额外知识锚点：{extra_anchors}")
    _validate_anchor_documents(preview_anchors)

    for name, source in formal_sources.items():
        before = source.read_text(encoding="utf-8")
        after = preview_sources[name].read_text(encoding="utf-8")
        if body_without_anchor_section(before) != body_without_anchor_section(after):
            raise FormalAnchorMigrationError(f"Source 正文保护失败：{name}")

    actual_metrics = audit_preview(preview)
    if actual_metrics != receipt.get("metrics"):
        raise FormalAnchorMigrationError("Preview 实际 Graph 指标与 receipt 不一致")
    if actual_metrics["unresolved_links"] != 0:
        raise FormalAnchorMigrationError("Preview 存在 unresolved WikiLink")
    return receipt, formal_sources, preview_sources, formal_anchors, preview_anchors


def _write_plan(
    *,
    vault: Path,
    formal_sources: Mapping[str, Path],
    preview_sources: Mapping[str, Path],
    formal_anchors: Mapping[str, Path],
    preview_anchors: Mapping[str, Path],
) -> list[dict[str, Any]]:
    plan: list[dict[str, Any]] = []
    for directory, current, approved in (
        ("10-视频来源", formal_sources, preview_sources),
        ("20-知识锚点", formal_anchors, preview_anchors),
    ):
        for name, approved_path in approved.items():
            target = (vault / directory / name).resolve()
            if vault.resolve() not in target.parents:
                raise FormalAnchorMigrationError("迁移目标逃逸正式 Vault")
            approved_bytes = approved_path.read_bytes()
            previous_bytes = current[name].read_bytes() if name in current else None
            if previous_bytes == approved_bytes:
                continue
            plan.append(
                {
                    "relative_path": f"{directory}/{name}",
                    "target": target,
                    "previous": previous_bytes,
                    "previous_sha256": (
                        _sha256(previous_bytes) if previous_bytes is not None else None
                    ),
                    "approved": approved_bytes,
                    "approved_sha256": _sha256(approved_bytes),
                    "create": previous_bytes is None,
                }
            )
    return plan


def migrate_formal_vault(
    *,
    vault: str | Path,
    preview: str | Path,
    expected_registry_sha256: str,
    apply: bool,
    hook: MigrationHook | None = None,
) -> dict[str, Any]:
    """Dry-run or atomically apply one approved Full Preview to the formal Vault.

    This release migration intentionally never deletes files.  It applies only
    the two approved v1.1 directories and rolls back every completed write if a
    later write or verification step fails.
    """

    vault_path = Path(vault).resolve()
    preview_path = Path(preview).resolve()
    (
        preview_receipt,
        formal_sources,
        preview_sources,
        formal_anchors,
        preview_anchors,
    ) = _validate_preview_contract(
        vault=vault_path,
        preview=preview_path,
        expected_registry_sha256=expected_registry_sha256,
    )
    plan = _write_plan(
        vault=vault_path,
        formal_sources=formal_sources,
        preview_sources=preview_sources,
        formal_anchors=formal_anchors,
        preview_anchors=preview_anchors,
    )
    source_changes = sum(
        item["relative_path"].startswith("10-视频来源/") for item in plan
    )
    anchors_to_create = sum(
        item["relative_path"].startswith("20-知识锚点/")
        and item["create"]
        for item in plan
    )
    anchors_to_modify = sum(
        item["relative_path"].startswith("20-知识锚点/")
        and not item["create"]
        for item in plan
    )
    result: dict[str, Any] = {
        "schema_version": "v1.1-formal-vault-migration-1",
        "status": "dry_run_ready",
        "vault": str(vault_path),
        "preview": str(preview_path),
        "reviewed_registry_sha256": expected_registry_sha256,
        "files_to_modify": source_changes,
        "anchors_to_create": anchors_to_create,
        "anchors_to_modify": anchors_to_modify,
        "total_writes": len(plan),
        "paths": [item["relative_path"] for item in plan],
        "preview_metrics": preview_receipt["metrics"],
    }
    if not apply:
        return result

    written: list[dict[str, Any]] = []
    try:
        for item in plan:
            target = item["target"]
            current = target.read_bytes() if target.exists() else None
            if current != item["previous"]:
                raise FormalAnchorMigrationError(
                    f"正式 Vault 在 dry-run 后发生变化：{item['relative_path']}"
                )
            temporary = target.with_name(f".v1.1-formal-{target.name}.tmp")
            temporary.unlink(missing_ok=True)
            _atomic_write_exact(
                target=target,
                temporary=temporary,
                content=item["approved"],
            )
            written.append(item)
            if hook:
                hook("after_write", {"relative_path": item["relative_path"]})

        for item in plan:
            if _sha256(item["target"].read_bytes()) != item["approved_sha256"]:
                raise FormalAnchorMigrationError(
                    f"迁移后 SHA-256 不匹配：{item['relative_path']}"
                )
        production_metrics = audit_preview(vault_path)
        if production_metrics != preview_receipt["metrics"]:
            raise FormalAnchorMigrationError("正式 Vault Graph 指标与 Preview 不一致")
        result["status"] = "committed"
        result["production_metrics"] = production_metrics
        return result
    except Exception:
        for item in reversed(written):
            target = item["target"]
            previous = item["previous"]
            if previous is None:
                target.unlink(missing_ok=True)
                _fsync_directory(target.parent)
            else:
                temporary = target.with_name(f".v1.1-formal-restore-{target.name}.tmp")
                temporary.unlink(missing_ok=True)
                _atomic_write_exact(
                    target=target,
                    temporary=temporary,
                    content=previous,
                )
        raise
