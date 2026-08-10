from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable, Mapping

from app.db import Database
from app.knowledge_anchors import (
    AnchorError,
    KnowledgeAnchorRegistry,
    safe_anchor_filename,
    utc_now,
)
from app.personal_note import file_sha256, load_json_object
from app.personal_projection import (
    PersonalProjectionError,
    _atomic_write_exact,
    project_personal_source_note,
    validate_personal_projection,
)
from app.vaults import VaultConfig


class AnchorProjectionError(RuntimeError):
    """An approved anchored note cannot be projected consistently."""


AnchorProjectionHook = Callable[[str, Mapping[str, Any]], None]
WIKILINK_PATTERN = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]")
RELATED_SECTION_PATTERN = re.compile(
    r"(?ms)^## 相关知识\s*\n(.*?)(?=^##\s|\Z)"
)


def _operation_id(job_id: str, candidate_sha256: str, snapshot_sha256: str) -> str:
    digest = hashlib.sha256(
        f"{job_id}|{candidate_sha256}|{snapshot_sha256}".encode("utf-8")
    ).hexdigest()
    return "ANCHOR-PROJ-" + digest[:20].upper()


def _snapshot(database: Database, snapshot_sha256: str) -> dict[str, Any]:
    with database.connect() as connection:
        row = connection.execute(
            """
            SELECT * FROM candidate_anchor_snapshots
            WHERE snapshot_sha256 = ?
            """,
            (snapshot_sha256,),
        ).fetchone()
    if row is None:
        raise AnchorProjectionError("知识锚点快照不存在")
    return dict(row)


def _related_link_targets(markdown: str) -> tuple[str, ...]:
    match = RELATED_SECTION_PATTERN.search(markdown)
    if match is None:
        return ()
    return tuple(dict.fromkeys(WIKILINK_PATTERN.findall(match.group(1))))


def _yaml_text(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _anchor_note(
    *,
    canonical_name: str,
    aliases: tuple[str, ...],
    description: str | None,
    source_count: int,
) -> bytes:
    alias_lines = ["aliases:"]
    alias_lines.extend(f"  - {_yaml_text(value)}" for value in aliases)
    if not aliases:
        alias_lines = ["aliases: []"]
    lines = [
        "---",
        "type: knowledge_anchor",
        f"canonical: {_yaml_text(canonical_name)}",
        *alias_lines,
        "status: promoted",
        f"source_count: {source_count}",
        "---",
        "",
        f"# {canonical_name}",
        "",
    ]
    if description:
        lines.extend([description.strip(), ""])
    lines.extend(
        [
            "该锚点用于汇总相关 Source Note；具体内容通过 Obsidian Backlinks 查看。",
            "",
        ]
    )
    return "\n".join(lines).encode("utf-8")


def _anchor_documents(
    *,
    database: Database,
    snapshot: Mapping[str, Any],
) -> tuple[dict[str, Any], ...]:
    source_id = str(snapshot["source_id"])
    anchor_ids = tuple(json.loads(str(snapshot["anchor_ids_json"])))
    specs = {
        str(item["anchor_id"]): item
        for item in json.loads(str(snapshot["new_anchor_specs_json"]))
    }
    documents = []
    with database.connect() as connection:
        for anchor_id in anchor_ids:
            row = connection.execute(
                "SELECT * FROM knowledge_anchors WHERE anchor_id = ?",
                (anchor_id,),
            ).fetchone()
            if row is not None:
                canonical_name = str(row["canonical_name"])
                file_name = str(row["file_name"])
                description = (
                    str(row["description"]) if row["description"] is not None else None
                )
                source_count = int(row["source_count"])
                attached = connection.execute(
                    """
                    SELECT 1 FROM knowledge_anchor_sources
                    WHERE anchor_id = ? AND source_id = ?
                    """,
                    (anchor_id, source_id),
                ).fetchone()
                if attached is None:
                    source_count += 1
                aliases = tuple(
                    str(item["alias"])
                    for item in connection.execute(
                        """
                        SELECT alias FROM knowledge_anchor_aliases
                        WHERE anchor_id = ? ORDER BY normalized_alias
                        """,
                        (anchor_id,),
                    ).fetchall()
                )
            else:
                spec = specs.get(str(anchor_id))
                if spec is None:
                    raise AnchorProjectionError("快照引用了不存在的正式锚点")
                canonical_name = str(spec["canonical_name"])
                file_name = str(spec["file_name"])
                description = spec.get("description")
                source_count = 1
                aliases = ()
            documents.append(
                {
                    "anchor_id": str(anchor_id),
                    "canonical_name": canonical_name,
                    "file_name": file_name,
                    "content": _anchor_note(
                        canonical_name=canonical_name,
                        aliases=aliases,
                        description=description,
                        source_count=source_count,
                    ),
                }
            )
    return tuple(documents)


def _set_operation(
    database: Database,
    *,
    operation_id: str,
    status: str,
    created_paths: tuple[str, ...] = (),
    reused_paths: tuple[str, ...] = (),
    error: str | None = None,
) -> None:
    with database.transaction(immediate=True) as connection:
        connection.execute(
            """
            UPDATE anchor_projection_operations
            SET status = ?, created_paths_json = ?, reused_paths_json = ?,
                error_summary = ?, updated_at = ?,
                committed_at = CASE WHEN ? = 'committed' THEN ? ELSE committed_at END
            WHERE operation_id = ?
            """,
            (
                status,
                json.dumps(created_paths, ensure_ascii=False),
                json.dumps(reused_paths, ensure_ascii=False),
                error,
                utc_now(),
                status,
                utc_now(),
                operation_id,
            ),
        )


def project_anchored_personal_source_note(
    *,
    database: Database,
    registry: KnowledgeAnchorRegistry,
    config: VaultConfig,
    runtime_root: Path,
    job_id: str,
    review_id: str,
    candidate: str | Path,
    candidate_sha256: str,
    hook: AnchorProjectionHook | None = None,
) -> Path:
    try:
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
    except PersonalProjectionError as exc:
        raise AnchorProjectionError(str(exc)) from exc
    record = load_json_object(context.candidate_record_path)
    snapshot_sha256 = str(record.get("anchor_snapshot_sha256") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", snapshot_sha256):
        raise AnchorProjectionError("候选记录缺少知识锚点快照 SHA")
    snapshot = _snapshot(database, snapshot_sha256)
    if str(snapshot["candidate_sha256"]) != candidate_sha256:
        raise AnchorProjectionError("候选 SHA 与知识锚点快照不一致")
    anchor_names = tuple(json.loads(str(snapshot["anchor_names_json"])))
    expected_targets = tuple(
        safe_anchor_filename(str(value)).removesuffix(".md") for value in anchor_names
    )
    actual_targets = _related_link_targets(context.candidate_bytes.decode("utf-8"))
    if set(actual_targets) != set(expected_targets):
        raise AnchorProjectionError("候选正文与批准的知识锚点集合不一致")

    operation_id = _operation_id(job_id, candidate_sha256, snapshot_sha256)
    now = utc_now()
    with database.transaction(immediate=True) as connection:
        existing = connection.execute(
            """
            SELECT * FROM anchor_projection_operations
            WHERE operation_id = ?
            """,
            (operation_id,),
        ).fetchone()
        if existing is None:
            connection.execute(
                """
                INSERT INTO anchor_projection_operations(
                    operation_id, job_id, review_id, candidate_sha256,
                    snapshot_sha256, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'planned', ?, ?)
                """,
                (
                    operation_id,
                    job_id,
                    review_id,
                    candidate_sha256,
                    snapshot_sha256,
                    now,
                    now,
                ),
            )
        elif str(existing["status"]) == "committed":
            return context.target_path
        elif str(existing["status"]) == "failed":
            connection.execute(
                """
                UPDATE anchor_projection_operations
                SET status = 'planned', error_summary = NULL, updated_at = ?
                WHERE operation_id = ?
                """,
                (now, operation_id),
            )

    vault_root = Path(str(context.job["target_root_snapshot"])).resolve()
    documents = _anchor_documents(database=database, snapshot=snapshot)
    backups: dict[Path, bytes | None] = {}
    created_paths: list[str] = []
    reused_paths: list[str] = []
    source_committed = False
    try:
        for document in documents:
            target = (vault_root / "20-知识锚点" / document["file_name"]).resolve()
            if vault_root not in target.parents:
                raise AnchorProjectionError("知识锚点文件逃逸 Vault")
            previous = target.read_bytes() if target.exists() else None
            backups[target] = previous
            content = bytes(document["content"])
            if previous == content:
                reused_paths.append(str(target.relative_to(vault_root)))
                continue
            temporary = target.with_name(f".{operation_id}-{target.name}.tmp")
            temporary.unlink(missing_ok=True)
            _atomic_write_exact(target=target, temporary=temporary, content=content)
            created_paths.append(str(target.relative_to(vault_root)))
        _set_operation(
            database,
            operation_id=operation_id,
            status="files_written",
            created_paths=tuple(created_paths),
            reused_paths=tuple(reused_paths),
        )
        if hook:
            hook("after_anchor_files", {"operation_id": operation_id})
        target = project_personal_source_note(
            database=database,
            config=config,
            runtime_root=runtime_root,
            job_id=job_id,
            review_id=review_id,
            candidate=candidate,
            candidate_sha256=candidate_sha256,
        )
        source_committed = True
        if hook:
            hook("after_source_projected", {"operation_id": operation_id})
        registry.commit_snapshot(snapshot_sha256)
        _set_operation(
            database,
            operation_id=operation_id,
            status="committed",
            created_paths=tuple(created_paths),
            reused_paths=tuple(reused_paths),
        )
        return target
    except Exception as exc:
        if not source_committed:
            for target, previous in reversed(tuple(backups.items())):
                if previous is None:
                    target.unlink(missing_ok=True)
                else:
                    temporary = target.with_name(f".{operation_id}-restore.tmp")
                    temporary.unlink(missing_ok=True)
                    _atomic_write_exact(
                        target=target,
                        temporary=temporary,
                        content=previous,
                    )
            _set_operation(
                database,
                operation_id=operation_id,
                status="failed",
                error=str(exc)[:500],
            )
        else:
            _set_operation(
                database,
                operation_id=operation_id,
                status="files_written",
                created_paths=tuple(created_paths),
                reused_paths=tuple(reused_paths),
                error=str(exc)[:500],
            )
        raise
