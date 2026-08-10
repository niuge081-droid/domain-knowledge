from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Sequence

if TYPE_CHECKING:
    from app.db import Database


class AnchorError(RuntimeError):
    """A knowledge anchor operation violated a fail-closed invariant."""


ANCHOR_NAME_PATTERN = re.compile(r"https?://", re.IGNORECASE)
RELATED_SECTION_PATTERN = re.compile(
    r"(?ms)^## 相关(?:主题|知识)\s*\n.*?(?=^##\s|\Z)"
)
FRONTMATTER_PATTERN = re.compile(
    r"(?s)\A---[ \t]*\n.*?\n---[ \t]*(?:\n|\Z)"
)
SOURCE_INFO_SECTION_PATTERN = re.compile(
    r"(?ms)^## 来源信息\s*\n.*\Z"
)
UNSAFE_FILENAME_PATTERN = re.compile(r"[/\\:?#\[\]\x00-\x1f]")
SPACE_PATTERN = re.compile(r"\s+")
GENERIC_CANDIDATE_NAMES = {
    "视频",
    "作者",
    "内容",
    "方法",
    "平台",
    "工具",
    "数据",
    "岗位",
    "知识",
    "学习",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_anchor_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    normalized = SPACE_PATTERN.sub(" ", normalized).strip().casefold()
    return normalized


def _validate_anchor_name(value: str) -> tuple[str, str]:
    raw = unicodedata.normalize("NFKC", str(value or "")).strip()
    normalized = normalize_anchor_name(raw)
    if not normalized:
        raise AnchorError("知识锚点名称不能为空")
    if ANCHOR_NAME_PATTERN.search(raw):
        raise AnchorError("URL 不得作为知识锚点")
    if len(raw) > 120:
        raise AnchorError("知识锚点名称过长")
    return raw, normalized


def safe_anchor_filename(value: str) -> str:
    raw, _ = _validate_anchor_name(value)
    safe = UNSAFE_FILENAME_PATTERN.sub("-", raw)
    safe = re.sub(r"-+", "-", safe).strip(" .-")
    if not safe:
        raise AnchorError("知识锚点无法生成安全文件名")
    return safe + ".md"


def reader_anchor_text(markdown: str) -> str:
    """Return only reader-facing knowledge prose eligible for mention matching.

    Frontmatter, an existing legacy/canonical related section, and source
    metadata may contain model suggestions, URLs, authors, or historical free
    topics.  They are useful inputs and audit records, but they are not
    semantic evidence for a formal Source-to-Anchor edge.
    """

    text = FRONTMATTER_PATTERN.sub("", str(markdown or ""), count=1)
    text = RELATED_SECTION_PATTERN.sub("", text, count=1)
    return SOURCE_INFO_SECTION_PATTERN.sub("", text, count=1)


def _stable_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return f"{prefix}-{digest[:20].upper()}"


@dataclass(frozen=True)
class Anchor:
    anchor_id: str
    canonical_name: str
    normalized_name: str
    file_name: str
    status: str


@dataclass(frozen=True)
class AnchorResolution:
    status: str
    candidate_id: str
    raw_name: str
    candidate_kind: str
    anchor_id: str | None = None
    canonical_name: str | None = None
    possible_existing_anchor_id: str | None = None
    promotion_reason: str | None = None
    definition: str | None = None


@dataclass(frozen=True)
class AnchorSnapshot:
    snapshot_id: str
    source_id: str
    candidate_sha256: str
    anchor_ids: tuple[str, ...]
    anchor_names: tuple[str, ...]
    snapshot_sha256: str


class KnowledgeAnchorRegistry:
    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def _row_to_anchor(row: object) -> Anchor:
        return Anchor(
            anchor_id=str(row["anchor_id"]),  # type: ignore[index]
            canonical_name=str(row["canonical_name"]),  # type: ignore[index]
            normalized_name=str(row["normalized_name"]),  # type: ignore[index]
            file_name=str(row["file_name"]),  # type: ignore[index]
            status=str(row["status"]),  # type: ignore[index]
        )

    def create_promoted_anchor(
        self,
        *,
        canonical_name: str,
        aliases: Sequence[str] = (),
        description: str | None = None,
        promotion_reason: str | None = None,
    ) -> Anchor:
        raw, normalized = _validate_anchor_name(canonical_name)
        now = utc_now()
        anchor_id = _stable_id("KA", normalized)
        with self.database.transaction(immediate=True) as connection:
            existing = connection.execute(
                """
                SELECT * FROM knowledge_anchors
                WHERE normalized_name = ?
                """,
                (normalized,),
            ).fetchone()
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO knowledge_anchors(
                        anchor_id, canonical_name, normalized_name, file_name,
                        status, description, promotion_reason, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'promoted', ?, ?, ?, ?)
                    """,
                    (
                        anchor_id,
                        raw,
                        normalized,
                        safe_anchor_filename(raw),
                        description,
                        promotion_reason,
                        now,
                        now,
                    ),
                )
            else:
                anchor_id = str(existing["anchor_id"])
                if str(existing["canonical_name"]) != raw:
                    raise AnchorError("规范名与已有知识锚点冲突")
            for alias in aliases:
                alias_raw, alias_normalized = _validate_anchor_name(alias)
                conflict = connection.execute(
                    """
                    SELECT anchor_id FROM knowledge_anchor_aliases
                    WHERE normalized_alias = ?
                    """,
                    (alias_normalized,),
                ).fetchone()
                if conflict is not None and str(conflict["anchor_id"]) != anchor_id:
                    raise AnchorError(f"别名已属于其他知识锚点：{alias_raw}")
                if alias_normalized == normalized:
                    continue
                connection.execute(
                    """
                    INSERT OR IGNORE INTO knowledge_anchor_aliases(
                        alias_id, anchor_id, alias, normalized_alias, created_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        _stable_id("KAA", anchor_id, alias_normalized),
                        anchor_id,
                        alias_raw,
                        alias_normalized,
                        now,
                    ),
                )
            row = connection.execute(
                "SELECT * FROM knowledge_anchors WHERE anchor_id = ?",
                (anchor_id,),
            ).fetchone()
        assert row is not None
        return self._row_to_anchor(row)

    def update_anchor(
        self,
        anchor_id: str,
        *,
        description: str | None = None,
        promotion_reason: str | None = None,
    ) -> Anchor:
        with self.database.transaction(immediate=True) as connection:
            row = connection.execute(
                "SELECT * FROM knowledge_anchors WHERE anchor_id = ?",
                (anchor_id,),
            ).fetchone()
            if row is None:
                raise AnchorError("知识锚点不存在")
            connection.execute(
                """
                UPDATE knowledge_anchors
                SET description = COALESCE(?, description),
                    promotion_reason = COALESCE(?, promotion_reason),
                    updated_at = ?
                WHERE anchor_id = ?
                """,
                (description, promotion_reason, utc_now(), anchor_id),
            )
            row = connection.execute(
                "SELECT * FROM knowledge_anchors WHERE anchor_id = ?",
                (anchor_id,),
            ).fetchone()
        assert row is not None
        return self._row_to_anchor(row)

    def add_alias(self, anchor_id: str, alias: str) -> None:
        alias_raw, alias_normalized = _validate_anchor_name(alias)
        with self.database.transaction(immediate=True) as connection:
            anchor = connection.execute(
                "SELECT * FROM knowledge_anchors WHERE anchor_id = ?",
                (anchor_id,),
            ).fetchone()
            if anchor is None or str(anchor["status"]) != "promoted":
                raise AnchorError("别名只能添加到正式知识锚点")
            canonical_conflict = connection.execute(
                """
                SELECT anchor_id FROM knowledge_anchors
                WHERE normalized_name = ? AND anchor_id != ?
                """,
                (alias_normalized, anchor_id),
            ).fetchone()
            alias_conflict = connection.execute(
                """
                SELECT anchor_id FROM knowledge_anchor_aliases
                WHERE normalized_alias = ? AND anchor_id != ?
                """,
                (alias_normalized, anchor_id),
            ).fetchone()
            if canonical_conflict is not None or alias_conflict is not None:
                raise AnchorError("知识锚点别名发生冲突")
            if alias_normalized == str(anchor["normalized_name"]):
                return
            connection.execute(
                """
                INSERT OR IGNORE INTO knowledge_anchor_aliases(
                    alias_id, anchor_id, alias, normalized_alias, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    _stable_id("KAA", anchor_id, alias_normalized),
                    anchor_id,
                    alias_raw,
                    alias_normalized,
                    utc_now(),
                ),
            )

    def merge_anchor(
        self,
        *,
        source_anchor_id: str,
        target_anchor_id: str,
    ) -> Anchor:
        if source_anchor_id == target_anchor_id:
            raise AnchorError("知识锚点不能合并到自身")
        now = utc_now()
        with self.database.transaction(immediate=True) as connection:
            source = connection.execute(
                "SELECT * FROM knowledge_anchors WHERE anchor_id = ?",
                (source_anchor_id,),
            ).fetchone()
            target = connection.execute(
                "SELECT * FROM knowledge_anchors WHERE anchor_id = ?",
                (target_anchor_id,),
            ).fetchone()
            if source is None or target is None:
                raise AnchorError("待合并知识锚点不存在")
            if str(source["status"]) != "promoted" or str(target["status"]) != "promoted":
                raise AnchorError("只允许合并正式知识锚点")
            connection.execute(
                """
                UPDATE knowledge_anchor_aliases SET anchor_id = ?
                WHERE anchor_id = ?
                """,
                (target_anchor_id, source_anchor_id),
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO knowledge_anchor_aliases(
                    alias_id, anchor_id, alias, normalized_alias, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    _stable_id(
                        "KAA", target_anchor_id, str(source["normalized_name"])
                    ),
                    target_anchor_id,
                    str(source["canonical_name"]),
                    str(source["normalized_name"]),
                    now,
                ),
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO knowledge_anchor_sources(
                    anchor_id, source_id, candidate_id, created_at
                )
                SELECT ?, source_id, candidate_id, created_at
                FROM knowledge_anchor_sources WHERE anchor_id = ?
                """,
                (target_anchor_id, source_anchor_id),
            )
            connection.execute(
                "DELETE FROM knowledge_anchor_sources WHERE anchor_id = ?",
                (source_anchor_id,),
            )
            connection.execute(
                """
                UPDATE knowledge_anchor_candidates
                SET resolved_anchor_id = ?, updated_at = ?
                WHERE resolved_anchor_id = ?
                """,
                (target_anchor_id, now, source_anchor_id),
            )
            connection.execute(
                """
                UPDATE knowledge_anchors
                SET status = 'merged', merged_into = ?, source_count = 0,
                    updated_at = ?
                WHERE anchor_id = ?
                """,
                (target_anchor_id, now, source_anchor_id),
            )
            connection.execute(
                """
                UPDATE knowledge_anchors SET source_count = (
                    SELECT COUNT(*) FROM knowledge_anchor_sources
                    WHERE anchor_id = ?
                ), updated_at = ? WHERE anchor_id = ?
                """,
                (target_anchor_id, now, target_anchor_id),
            )
            row = connection.execute(
                "SELECT * FROM knowledge_anchors WHERE anchor_id = ?",
                (source_anchor_id,),
            ).fetchone()
        assert row is not None
        return self._row_to_anchor(row)

    def reject_candidate(self, candidate_id: str) -> AnchorResolution:
        with self.database.transaction(immediate=True) as connection:
            row = connection.execute(
                """
                SELECT * FROM knowledge_anchor_candidates
                WHERE candidate_id = ?
                """,
                (candidate_id,),
            ).fetchone()
            if row is None:
                raise AnchorError("知识锚点候选不存在")
            if row["resolved_anchor_id"] is not None:
                raise AnchorError("已解析候选不能直接拒绝")
            connection.execute(
                """
                UPDATE knowledge_anchor_candidates
                SET status = 'rejected', updated_at = ?
                WHERE candidate_id = ?
                """,
                (utc_now(), candidate_id),
            )
        return AnchorResolution(
            status="rejected",
            candidate_id=candidate_id,
            raw_name=str(row["raw_name"]),
            candidate_kind=str(row["candidate_kind"]),
            possible_existing_anchor_id=(
                str(row["possible_existing_anchor_id"])
                if row["possible_existing_anchor_id"] is not None
                else None
            ),
        )

    @staticmethod
    def _find_anchor(connection: object, normalized: str):
        row = connection.execute(  # type: ignore[attr-defined]
            """
            SELECT a.* FROM knowledge_anchors a
            LEFT JOIN knowledge_anchor_aliases x ON x.anchor_id = a.anchor_id
            WHERE a.normalized_name = ? OR x.normalized_alias = ?
            ORDER BY CASE WHEN a.normalized_name = ? THEN 0 ELSE 1 END
            LIMIT 1
            """,
            (normalized, normalized, normalized),
        ).fetchone()
        return row

    def lookup(self, value: str) -> Anchor | None:
        _, normalized = _validate_anchor_name(value)
        with self.database.connect() as connection:
            row = self._find_anchor(connection, normalized)
            if row is not None and str(row["status"]) == "merged":
                row = connection.execute(
                    "SELECT * FROM knowledge_anchors WHERE anchor_id = ?",
                    (row["merged_into"],),
                ).fetchone()
        return self._row_to_anchor(row) if row is not None else None

    def aliases(self, anchor_id: str) -> tuple[str, ...]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT alias FROM knowledge_anchor_aliases
                WHERE anchor_id = ? ORDER BY normalized_alias
                """,
                (anchor_id,),
            ).fetchall()
        return tuple(str(row["alias"]) for row in rows)

    def list_promoted(self) -> tuple[Anchor, ...]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM knowledge_anchors
                WHERE status = 'promoted' ORDER BY canonical_name
                """
            ).fetchall()
        return tuple(self._row_to_anchor(row) for row in rows)

    def find_promoted_mentions(self, text: str) -> tuple[Anchor, ...]:
        normalized_text = unicodedata.normalize("NFKC", str(text or "")).casefold()
        found: list[Anchor] = []
        for anchor in self.list_promoted():
            terms = (anchor.canonical_name, *self.aliases(anchor.anchor_id))
            matched = False
            for term in terms:
                normalized_term = unicodedata.normalize("NFKC", term).casefold().strip()
                if not normalized_term:
                    continue
                if normalized_term.isascii() and re.fullmatch(
                    r"[a-z0-9 ._+-]+", normalized_term
                ):
                    pattern = re.compile(
                        r"(?<![a-z0-9])"
                        + re.escape(normalized_term)
                        + r"(?![a-z0-9])"
                    )
                    matched = bool(pattern.search(normalized_text))
                else:
                    matched = normalized_term in normalized_text
                if matched:
                    break
            if matched:
                found.append(anchor)
        return tuple(found)

    @staticmethod
    def _attach_source(
        connection: object,
        *,
        anchor_id: str,
        source_id: str,
        candidate_id: str | None,
        now: str,
    ) -> None:
        connection.execute(  # type: ignore[attr-defined]
            """
            INSERT OR IGNORE INTO knowledge_anchor_sources(
                anchor_id, source_id, candidate_id, created_at
            ) VALUES (?, ?, ?, ?)
            """,
            (anchor_id, source_id, candidate_id, now),
        )
        connection.execute(  # type: ignore[attr-defined]
            """
            UPDATE knowledge_anchors
            SET source_count = (
                SELECT COUNT(*) FROM knowledge_anchor_sources
                WHERE anchor_id = ?
            ), updated_at = ?
            WHERE anchor_id = ?
            """,
            (anchor_id, now, anchor_id),
        )

    def resolve(
        self,
        *,
        source_id: str,
        raw_name: str,
        candidate_kind: str,
        possible_existing_anchor_id: str | None = None,
        confidence: float | None = None,
        definition: str | None = None,
        user_designated: bool = False,
        stable_definition: bool = False,
    ) -> AnchorResolution:
        if candidate_kind not in {"knowledge", "topic", "entity"}:
            raise AnchorError("未知知识锚点候选类型")
        if not str(source_id or "").strip():
            raise AnchorError("source_id 不能为空")
        raw, normalized = _validate_anchor_name(raw_name)
        candidate_id = _stable_id("KAC", source_id, normalized)
        now = utc_now()
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO knowledge_anchor_candidates(
                    candidate_id, source_id, raw_name, normalized_name,
                    candidate_kind, status, possible_existing_anchor_id,
                    confidence, definition, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'candidate', ?, ?, ?, ?, ?)
                ON CONFLICT(source_id, normalized_name) DO NOTHING
                """,
                (
                    candidate_id,
                    source_id,
                    raw,
                    normalized,
                    candidate_kind,
                    possible_existing_anchor_id,
                    confidence,
                    definition,
                    now,
                    now,
                ),
            )
            stored_candidate = connection.execute(
                """
                SELECT * FROM knowledge_anchor_candidates
                WHERE source_id = ? AND normalized_name = ?
                """,
                (source_id, normalized),
            ).fetchone()
            assert stored_candidate is not None
            candidate_id = str(stored_candidate["candidate_id"])
            anchor_row = self._find_anchor(connection, normalized)
            promotion_status = "resolved"
            if anchor_row is None and candidate_kind != "entity":
                sources = connection.execute(
                    """
                    SELECT DISTINCT source_id
                    FROM knowledge_anchor_candidates
                    WHERE normalized_name = ? AND candidate_kind != 'entity'
                    """,
                    (normalized,),
                ).fetchall()
                should_promote = (
                    user_designated or stable_definition or len(sources) >= 2
                )
                if should_promote:
                    anchor_id = _stable_id("KA", normalized)
                    reason = (
                        "user_designated"
                        if user_designated
                        else "stable_definition"
                        if stable_definition
                        else "multiple_independent_sources"
                    )
                    return AnchorResolution(
                        status="proposed_promotion",
                        candidate_id=candidate_id,
                        raw_name=raw,
                        candidate_kind=candidate_kind,
                        anchor_id=anchor_id,
                        canonical_name=raw,
                        possible_existing_anchor_id=possible_existing_anchor_id,
                        promotion_reason=reason,
                        definition=definition,
                    )
            if anchor_row is not None:
                if str(anchor_row["status"]) == "merged":
                    merged_into = anchor_row["merged_into"]
                    anchor_row = connection.execute(
                        "SELECT * FROM knowledge_anchors WHERE anchor_id = ?",
                        (merged_into,),
                    ).fetchone()
                    if anchor_row is None:
                        raise AnchorError("合并知识锚点缺少目标")
                anchor = self._row_to_anchor(anchor_row)
                connection.execute(
                    """
                    UPDATE knowledge_anchor_candidates
                    SET status = 'resolved', resolved_anchor_id = ?, updated_at = ?
                    WHERE candidate_id = ?
                    """,
                    (anchor.anchor_id, now, candidate_id),
                )
                return AnchorResolution(
                    status=promotion_status,
                    candidate_id=candidate_id,
                    raw_name=raw,
                    candidate_kind=candidate_kind,
                    anchor_id=anchor.anchor_id,
                    canonical_name=anchor.canonical_name,
                    possible_existing_anchor_id=possible_existing_anchor_id,
                )
        return AnchorResolution(
            status="candidate",
            candidate_id=candidate_id,
            raw_name=raw,
            candidate_kind=candidate_kind,
            possible_existing_anchor_id=possible_existing_anchor_id,
        )

    def source_count(self, anchor_id: str | None) -> int:
        if not anchor_id:
            return 0
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT source_count FROM knowledge_anchors WHERE anchor_id = ?",
                (anchor_id,),
            ).fetchone()
        return int(row["source_count"]) if row else 0

    def create_snapshot(
        self,
        *,
        source_id: str,
        candidate_sha256: str,
        resolutions: Iterable[AnchorResolution],
    ) -> AnchorSnapshot:
        if not re.fullmatch(r"[0-9a-f]{64}", candidate_sha256):
            raise AnchorError("候选 SHA-256 格式无效")
        resolutions = tuple(resolutions)
        pairs = sorted(
            {
                (str(item.anchor_id), str(item.canonical_name))
                for item in resolutions
                if item.anchor_id and item.canonical_name
            }
        )
        anchor_ids = tuple(item[0] for item in pairs)
        anchor_names = tuple(item[1] for item in pairs)
        new_anchor_specs = sorted(
            (
                {
                    "anchor_id": str(item.anchor_id),
                    "canonical_name": str(item.canonical_name),
                    "normalized_name": normalize_anchor_name(str(item.canonical_name)),
                    "file_name": safe_anchor_filename(str(item.canonical_name)),
                    "description": item.definition,
                    "promotion_reason": item.promotion_reason,
                }
                for item in resolutions
                if item.status == "proposed_promotion"
                and item.anchor_id
                and item.canonical_name
            ),
            key=lambda item: item["anchor_id"],
        )
        payload = {
            "source_id": source_id,
            "candidate_sha256": candidate_sha256,
            "anchor_ids": anchor_ids,
            "anchor_names": anchor_names,
            "new_anchor_specs": new_anchor_specs,
        }
        canonical = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        snapshot_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        snapshot_id = _stable_id("KAS", snapshot_sha256)
        now = utc_now()
        with self.database.transaction(immediate=True) as connection:
            existing = connection.execute(
                """
                SELECT * FROM candidate_anchor_snapshots
                WHERE candidate_sha256 = ?
                """,
                (candidate_sha256,),
            ).fetchone()
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO candidate_anchor_snapshots(
                        snapshot_id, source_id, candidate_sha256,
                        anchor_ids_json, anchor_names_json,
                        new_anchor_specs_json, snapshot_sha256, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        snapshot_id,
                        source_id,
                        candidate_sha256,
                        json.dumps(anchor_ids, ensure_ascii=False),
                        json.dumps(anchor_names, ensure_ascii=False),
                        json.dumps(
                            new_anchor_specs,
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                        snapshot_sha256,
                        now,
                    ),
                )
            elif str(existing["snapshot_sha256"]) != snapshot_sha256:
                raise AnchorError("候选 SHA 已绑定其他知识锚点集合")
        return AnchorSnapshot(
            snapshot_id=snapshot_id,
            source_id=source_id,
            candidate_sha256=candidate_sha256,
            anchor_ids=anchor_ids,
            anchor_names=anchor_names,
            snapshot_sha256=snapshot_sha256,
        )

    def commit_snapshot(self, snapshot_sha256: str) -> tuple[Anchor, ...]:
        now = utc_now()
        with self.database.transaction(immediate=True) as connection:
            row = connection.execute(
                """
                SELECT * FROM candidate_anchor_snapshots
                WHERE snapshot_sha256 = ?
                """,
                (snapshot_sha256,),
            ).fetchone()
            if row is None:
                raise AnchorError("知识锚点快照不存在")
            anchor_ids = tuple(json.loads(str(row["anchor_ids_json"])))
            specs = tuple(json.loads(str(row["new_anchor_specs_json"])))
            for spec in specs:
                existing = connection.execute(
                    """
                    SELECT anchor_id FROM knowledge_anchors
                    WHERE normalized_name = ?
                    """,
                    (str(spec["normalized_name"]),),
                ).fetchone()
                if existing is not None and str(existing["anchor_id"]) != str(
                    spec["anchor_id"]
                ):
                    raise AnchorError("待晋升锚点与正式 Registry 冲突")
                connection.execute(
                    """
                    INSERT OR IGNORE INTO knowledge_anchors(
                        anchor_id, canonical_name, normalized_name, file_name,
                        status, description, promotion_reason,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'promoted', ?, ?, ?, ?)
                    """,
                    (
                        str(spec["anchor_id"]),
                        str(spec["canonical_name"]),
                        str(spec["normalized_name"]),
                        str(spec["file_name"]),
                        spec.get("description"),
                        spec.get("promotion_reason"),
                        now,
                        now,
                    ),
                )
            source_id = str(row["source_id"])
            for anchor_id in anchor_ids:
                candidate = connection.execute(
                    """
                    SELECT candidate_id FROM knowledge_anchor_candidates
                    WHERE source_id = ? AND (
                        resolved_anchor_id = ? OR normalized_name = (
                            SELECT normalized_name FROM knowledge_anchors
                            WHERE anchor_id = ?
                        )
                    )
                    ORDER BY candidate_id LIMIT 1
                    """,
                    (source_id, anchor_id, anchor_id),
                ).fetchone()
                if candidate is None:
                    raise AnchorError("快照锚点缺少来源候选记录")
                candidate_id = str(candidate["candidate_id"])
                connection.execute(
                    """
                    UPDATE knowledge_anchor_candidates
                    SET status = 'resolved', resolved_anchor_id = ?, updated_at = ?
                    WHERE candidate_id = ?
                    """,
                    (anchor_id, now, candidate_id),
                )
                self._attach_source(
                    connection,
                    anchor_id=anchor_id,
                    source_id=source_id,
                    candidate_id=candidate_id,
                    now=now,
                )
            rows = connection.execute(
                """
                SELECT * FROM knowledge_anchors
                WHERE anchor_id IN ({}) ORDER BY canonical_name
                """.format(",".join("?" for _ in anchor_ids) or "NULL"),
                anchor_ids,
            ).fetchall()
        return tuple(self._row_to_anchor(item) for item in rows)


def render_related_anchors(markdown: str, canonical_names: Sequence[str]) -> str:
    names = tuple(
        dict.fromkeys(
            str(value).strip()
            for value in canonical_names
            if str(value).strip()
        )
    )
    replacement = ""
    if names:
        links = []
        for value in names:
            target = safe_anchor_filename(value).removesuffix(".md")
            links.append(
                f"[[{target}]]" if target == value else f"[[{target}|{value}]]"
            )
        replacement = (
            "## 相关知识\n\n"
            + " · ".join(links)
            + "\n\n"
        )
    if RELATED_SECTION_PATTERN.search(markdown):
        return RELATED_SECTION_PATTERN.sub(replacement, markdown, count=1)
    if not replacement:
        return markdown
    source_match = re.search(r"(?m)^## 来源信息\s*$", markdown)
    if source_match:
        return markdown[: source_match.start()] + replacement + markdown[source_match.start() :]
    return markdown.rstrip() + "\n\n" + replacement


def resolve_personal_output_anchors(
    registry: KnowledgeAnchorRegistry,
    *,
    source_id: str,
    output: object,
) -> tuple[AnchorResolution, ...]:
    if not isinstance(output, dict) or not isinstance(
        output.get("source_note"), dict
    ):
        raise AnchorError("Personal 输出缺少 source_note")
    note = output["source_note"]
    topics = tuple(str(value).strip() for value in note.get("topics") or ())
    entities = tuple(str(value).strip() for value in note.get("entities") or ())
    links = tuple(str(value).strip() for value in note.get("links") or ())
    entity_keys = {normalize_anchor_name(value) for value in entities if value}
    ordered = []
    seen = set()
    for value in (*links, *topics, *entities):
        normalized = normalize_anchor_name(value)
        if (
            not normalized
            or normalized in seen
            or ANCHOR_NAME_PATTERN.search(value)
            or len(value) > 120
            or normalized in {
                normalize_anchor_name(item) for item in GENERIC_CANDIDATE_NAMES
            }
        ):
            continue
        seen.add(normalized)
        ordered.append((value, normalized))
    return tuple(
        registry.resolve(
            source_id=source_id,
            raw_name=value,
            candidate_kind="entity" if normalized in entity_keys else "topic",
        )
        for value, normalized in ordered
    )


def load_reviewed_registry(
    registry: KnowledgeAnchorRegistry,
    path: Path,
) -> tuple[Anchor, ...]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    decisions = payload.get("decisions")
    if not isinstance(decisions, list):
        raise AnchorError("人工审阅 Registry 缺少 decisions")
    anchors = []
    for decision in decisions:
        if not isinstance(decision, dict) or decision.get("decision") not in {
            "KEEP",
            "RENAME",
        }:
            continue
        canonical_name = str(
            decision.get("proposed_canonical_name")
            if decision.get("decision") == "RENAME"
            else decision.get("canonical_name")
            or ""
        )
        aliases = [str(value) for value in decision.get("aliases") or ()]
        if decision.get("decision") == "RENAME":
            previous = str(decision.get("canonical_name") or "").strip()
            if previous and previous != canonical_name:
                aliases.append(previous)
        anchor = registry.create_promoted_anchor(
            canonical_name=canonical_name,
            aliases=tuple(dict.fromkeys(aliases)),
            description=str(decision.get("knowledge_scope") or "") or None,
            promotion_reason=str(decision.get("promotion_reason") or "") or None,
        )
        source_ids = []
        for source_note in decision.get("source_notes") or ():
            match = re.search(r"--(SRC-DY-[^.]+)\.md$", str(source_note))
            if match and match.group(1) not in source_ids:
                source_ids.append(match.group(1))
        if source_ids:
            now = utc_now()
            with registry.database.transaction(immediate=True) as connection:
                for source_id in source_ids:
                    registry._attach_source(
                        connection,
                        anchor_id=anchor.anchor_id,
                        source_id=source_id,
                        candidate_id=None,
                        now=now,
                    )
        anchors.append(anchor)
    return tuple(anchors)
