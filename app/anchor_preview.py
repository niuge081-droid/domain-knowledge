from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence

from app.db import Database
from app.knowledge_anchors import (
    KnowledgeAnchorRegistry,
    load_reviewed_registry,
    reader_anchor_text,
    render_related_anchors,
)


class AnchorPreviewError(RuntimeError):
    """An isolated v1.1 preview cannot be built safely."""


PREVIEW_MARKER = ".douyin-knowledge-v11-preview"
ALLOWED_OUTPUT_NAMES = {
    "v1.1-anchor-preview-vault-v2",
    "v1.1-recent10-preview",
    "v1.1-full-vault-preview",
    "v1.1-final-full-preview",
}
WIKILINK_PATTERN = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
RELATED_SECTION_PATTERN = re.compile(
    r"(?ms)^## 相关(?:主题|知识)\s*\n.*?(?=^##\s|\Z)"
)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def body_without_anchor_section(text: str) -> str:
    # Anchor insertion at EOF may add one Markdown separator newline.  Ignore
    # newline-count differences only; all non-newline body bytes remain strict.
    return RELATED_SECTION_PATTERN.sub("", text, count=1).rstrip("\n")


def _validate_paths(source_vault: Path, output_vault: Path) -> None:
    source = source_vault.resolve()
    output = output_vault.resolve()
    if output.name not in ALLOWED_OUTPUT_NAMES:
        raise AnchorPreviewError("Preview 输出目录名称不在白名单")
    if source == output or source in output.parents or output in source.parents:
        raise AnchorPreviewError("Preview 不能与生产 Vault 重合或嵌套")
    if output.exists() and not (output / PREVIEW_MARKER).is_file():
        raise AnchorPreviewError("拒绝覆盖没有 v1.1 Preview 标记的目录")


def _anchor_note(
    *,
    canonical_name: str,
    aliases: Sequence[str],
    source_count: int,
    reviewed_at: str,
) -> str:
    lines = [
        "---",
        "type: knowledge_anchor",
        f"canonical: {json.dumps(canonical_name, ensure_ascii=False)}",
    ]
    if aliases:
        lines.append("aliases:")
        lines.extend(
            f"  - {json.dumps(value, ensure_ascii=False)}" for value in aliases
        )
    else:
        lines.append("aliases: []")
    lines.extend(
        [
            "status: promoted",
            f"source_count: {source_count}",
            f"reviewed_at: {json.dumps(reviewed_at, ensure_ascii=False)}",
            "---",
            "",
            f"# {canonical_name}",
            "",
            "该锚点用于汇总相关 Source Note；具体内容通过 Obsidian Backlinks 查看。",
            "",
        ]
    )
    return "\n".join(lines)


def _components(source_links: Mapping[str, Sequence[str]]) -> list[list[str]]:
    neighbors = {source: set() for source in source_links}
    anchor_sources: dict[str, set[str]] = {}
    for source, links in source_links.items():
        for link in set(links):
            anchor_sources.setdefault(link, set()).add(source)
    for linked_sources in anchor_sources.values():
        for source in linked_sources:
            neighbors[source].update(linked_sources - {source})
    remaining = set(source_links)
    components = []
    while remaining:
        stack = [next(iter(remaining))]
        seen = set()
        while stack:
            value = stack.pop()
            if value in seen:
                continue
            seen.add(value)
            stack.extend(neighbors[value] - seen)
        remaining -= seen
        components.append(sorted(seen))
    return sorted(components, key=lambda item: (-len(item), item))


def audit_preview(vault: Path) -> dict[str, Any]:
    sources = sorted((vault / "10-视频来源").glob("*.md"))
    anchors = sorted((vault / "20-知识锚点").glob("*.md"))
    anchor_stems = {path.stem for path in anchors}
    source_links = {
        path.name: tuple(WIKILINK_PATTERN.findall(path.read_text(encoding="utf-8")))
        for path in sources
    }
    counts = Counter(link for links in source_links.values() for link in set(links))
    total = sum(len(links) for links in source_links.values())
    resolved = sum(
        1 for links in source_links.values() for link in links if link in anchor_stems
    )
    components = _components(source_links)
    degrees = []
    for source, links in source_links.items():
        peers = set()
        for link in set(links):
            peers.update(
                other
                for other, other_links in source_links.items()
                if other != source and link in other_links
            )
        degrees.append(len(peers))
    return {
        "source_note_count": len(sources),
        "anchor_note_count": len(anchors),
        "unique_anchor_count": len(counts),
        "single_use_anchor_count": sum(1 for count in counts.values() if count == 1),
        "multi_source_anchor_count": sum(1 for count in counts.values() if count >= 2),
        "semantic_island_count": sum(1 for value in degrees if value == 0),
        "connected_component_count": len(components),
        "component_sizes": [len(value) for value in components],
        "link_mentions": total,
        "resolved_links": resolved,
        "unresolved_links": total - resolved,
        "resolved_link_ratio": resolved / total if total else 1.0,
    }


def build_preview(
    *,
    source_vault: Path,
    output_vault: Path,
    reviewed_registry: Path,
    source_mapping: Mapping[str, Sequence[str]],
    database_path: Path,
    reviewed_at: str,
) -> dict[str, Any]:
    source_vault = source_vault.resolve()
    output_vault = output_vault.resolve()
    _validate_paths(source_vault, output_vault)
    database = Database(database_path)
    database.migrate()
    registry = KnowledgeAnchorRegistry(database)
    load_reviewed_registry(registry, reviewed_registry)
    promoted = {item.canonical_name: item for item in registry.list_promoted()}
    source_dir = source_vault / "10-视频来源"
    before_manifest = {
        name: file_sha256(source_dir / name) for name in sorted(source_mapping)
    }
    staging = Path(
        tempfile.mkdtemp(prefix=f".{output_vault.name}.staging-", dir=output_vault.parent)
    )
    body_checks = []
    counts: Counter[str] = Counter()
    try:
        (staging / PREVIEW_MARKER).write_text("preview-only\n", encoding="utf-8")
        (staging / "10-视频来源").mkdir()
        (staging / "20-知识锚点").mkdir()
        (staging / ".preview").mkdir()
        for source_name in sorted(source_mapping):
            source_path = source_dir / source_name
            if not source_path.is_file():
                raise AnchorPreviewError(f"Source Note 不存在：{source_name}")
            canonical_names = tuple(dict.fromkeys(source_mapping[source_name]))
            unknown = sorted(set(canonical_names) - set(promoted))
            if unknown:
                raise AnchorPreviewError(f"映射包含未晋升锚点：{unknown}")
            original = source_path.read_text(encoding="utf-8")
            rendered = render_related_anchors(original, canonical_names)
            if body_without_anchor_section(original) != body_without_anchor_section(rendered):
                raise AnchorPreviewError(f"Source 正文保护失败：{source_name}")
            (staging / "10-视频来源" / source_name).write_text(
                rendered, encoding="utf-8"
            )
            body_checks.append({"source": source_name, "identical": True})
            counts.update(set(canonical_names))
        for canonical_name in sorted(counts):
            anchor = promoted[canonical_name]
            (staging / "20-知识锚点" / anchor.file_name).write_text(
                _anchor_note(
                    canonical_name=canonical_name,
                    aliases=registry.aliases(anchor.anchor_id),
                    source_count=counts[canonical_name],
                    reviewed_at=reviewed_at,
                ),
                encoding="utf-8",
            )
        metrics = audit_preview(staging)
        if metrics["unresolved_links"]:
            raise AnchorPreviewError("正式 Preview 出现 unresolved WikiLink")
        if not all(item["identical"] for item in body_checks):
            raise AnchorPreviewError("正式 Preview 修改了 Source 正文")
        receipt = {
            "schema_version": "v1.1-formal-anchor-preview-1",
            "status": "preview_ready",
            "writes_to_production_vault": False,
            "source_vault": str(source_vault),
            "output_vault": str(output_vault),
            "reviewed_registry_sha256": file_sha256(reviewed_registry),
            "metrics": metrics,
            "body_protection": body_checks,
        }
        (staging / ".preview" / "receipt.json").write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        if any(
            file_sha256(source_dir / name) != digest
            for name, digest in before_manifest.items()
        ):
            raise AnchorPreviewError("构建期间生产 Source Note 发生变化")
        previous = None
        if output_vault.exists():
            previous = output_vault.with_name(output_vault.name + ".previous")
            if previous.exists():
                shutil.rmtree(previous)
            output_vault.rename(previous)
        staging.rename(output_vault)
        if previous is not None:
            shutil.rmtree(previous)
        return receipt
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def exact_registry_mapping(
    *,
    source_files: Sequence[Path],
    registry: KnowledgeAnchorRegistry,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    mapping: dict[str, list[str]] = {}
    candidates: dict[str, list[str]] = {}
    for path in source_files:
        text = path.read_text(encoding="utf-8")
        links = tuple(WIKILINK_PATTERN.findall(text))
        unresolved: list[str] = []
        for link in links:
            try:
                anchor = registry.lookup(link)
            except Exception:
                anchor = None
            if anchor is None:
                unresolved.append(link)
        promoted = [
            anchor.canonical_name
            for anchor in registry.find_promoted_mentions(reader_anchor_text(text))
        ]
        mapping[path.name] = promoted
        candidates[path.name] = list(dict.fromkeys(unresolved))
    return mapping, candidates


def build_migration_plan(
    *,
    source_files: Sequence[Path],
    registry: KnowledgeAnchorRegistry,
) -> list[dict[str, Any]]:
    """Describe a body-preserving historical Source anchor migration."""

    mapping, candidates = exact_registry_mapping(
        source_files=source_files,
        registry=registry,
    )
    plan: list[dict[str, Any]] = []
    for path in sorted(source_files, key=lambda item: item.name):
        original = path.read_text(encoding="utf-8")
        old_links = list(dict.fromkeys(WIKILINK_PATTERN.findall(original)))
        new_links = list(mapping[path.name])
        represented: set[str] = set()
        reused: list[str] = []
        canonicalized: list[dict[str, str]] = []
        removed: list[str] = []
        for link in old_links:
            try:
                anchor = registry.lookup(link)
            except Exception:
                anchor = None
            if anchor is None or anchor.canonical_name not in new_links:
                removed.append(link)
                continue
            represented.add(anchor.canonical_name)
            if link == anchor.canonical_name:
                reused.append(anchor.canonical_name)
            else:
                canonicalized.append(
                    {"from": link, "to": anchor.canonical_name}
                )
        rendered = render_related_anchors(original, new_links)
        before_body = body_without_anchor_section(original)
        after_body = body_without_anchor_section(rendered)
        plan.append(
            {
                "source": path.name,
                "sha_before": file_sha256(path),
                "old_links": old_links,
                "new_links": new_links,
                "removed": removed,
                "added": [
                    value for value in new_links if value not in represented
                ],
                "canonicalized": canonicalized,
                "reused": reused,
                "new_promoted": [],
                "candidate_only": list(candidates[path.name]),
                "body_sha_before": hashlib.sha256(
                    before_body.encode("utf-8")
                ).hexdigest(),
                "body_sha_after": hashlib.sha256(
                    after_body.encode("utf-8")
                ).hexdigest(),
                "body_identical": before_body == after_body,
            }
        )
    return plan
