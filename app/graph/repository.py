from __future__ import annotations

import hashlib
import json
import re
import unicodedata
import uuid
from pathlib import Path
from typing import Any

from app.db import Database, utc_now
from app.evidence import file_sha256


ALLOWED_RELATIONS = {
    "about",
    "defines",
    "supports",
    "contradicts",
    "refines",
    "depends_on",
    "causes",
    "applies_to",
    "example_of",
    "part_of",
    "requires",
    "limited_by",
}


def stable_id(prefix: str, *parts: str) -> str:
    canonical = "\x1f".join(parts)
    return f"{prefix}_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def normalize_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold().strip()
    return re.sub(r"\s+", " ", normalized)


def source_id_for_record(record: dict[str, Any], record_path: Path) -> str:
    video = record.get("video") or {}
    source = record.get("source") or {}
    stable_value = str(
        video.get("id")
        or video.get("webpage_url")
        or source.get("input_url")
        or record_path.parent.name
    )
    return stable_id("src", "douyin", stable_value)


class GraphRepository:
    def __init__(self, database: Database):
        self.database = database

    def upsert_source(
        self,
        *,
        record: dict[str, Any],
        record_path: Path,
        legacy: bool = False,
        read_only: bool = False,
    ) -> str:
        now = utc_now()
        source_id = source_id_for_record(record, record_path)
        video = record.get("video") or {}
        source = record.get("source") or {}
        media_value = (record.get("artifacts") or {}).get("media")
        media_path: Path | None = None
        if media_value:
            candidate = Path(str(media_value))
            media_path = (
                candidate
                if candidate.is_absolute()
                else Path(__file__).resolve().parents[2] / candidate
            )
        media_hash = file_sha256(media_path) if media_path else None
        canonical_url = str(
            video.get("webpage_url") or source.get("input_url") or ""
        )
        job_id = str((record.get("job") or {}).get("job_id") or "") or None
        content_class = str(
            ((record.get("analysis") or {}).get("content_class"))
            or ((record.get("classification") or {}).get("content_class"))
            or ""
        ) or None
        confidence = 1.0 if legacy else 0.95
        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO graph_nodes(
                    node_id,
                    node_type,
                    proposal_status,
                    human_review_status,
                    external_verification_status,
                    confidence,
                    created_by,
                    created_at,
                    updated_at
                ) VALUES (?, 'source', 'proposed', 'pending', 'not_applicable',
                          ?, 'system', ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    confidence = MAX(graph_nodes.confidence, excluded.confidence),
                    updated_at = excluded.updated_at
                """,
                (source_id, confidence, now, now),
            )
            connection.execute(
                """
                INSERT INTO sources(
                    source_id,
                    job_id,
                    platform,
                    canonical_url,
                    platform_video_id,
                    media_sha256,
                    title,
                    creator,
                    published_at,
                    content_class,
                    legacy,
                    read_only
                ) VALUES (?, ?, 'douyin', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    job_id = COALESCE(excluded.job_id, sources.job_id),
                    canonical_url = excluded.canonical_url,
                    media_sha256 = COALESCE(
                        excluded.media_sha256, sources.media_sha256
                    ),
                    title = excluded.title,
                    creator = COALESCE(excluded.creator, sources.creator),
                    published_at = COALESCE(
                        excluded.published_at, sources.published_at
                    ),
                    content_class = COALESCE(
                        excluded.content_class, sources.content_class
                    ),
                    legacy = MAX(sources.legacy, excluded.legacy),
                    read_only = MAX(sources.read_only, excluded.read_only)
                """,
                (
                    source_id,
                    job_id,
                    canonical_url,
                    str(video.get("id") or "") or None,
                    media_hash,
                    str(video.get("title") or "未命名抖音来源"),
                    video.get("creator"),
                    video.get("published_at"),
                    content_class,
                    int(legacy),
                    int(read_only),
                ),
            )
        return source_id

    def ingest_evidence(self, manifest: dict[str, Any]) -> None:
        with self.database.connect() as connection:
            for item in manifest.get("items") or []:
                connection.execute(
                    """
                    INSERT INTO evidence_items(
                        evidence_ref,
                        source_id,
                        evidence_type,
                        start_ms,
                        end_ms,
                        page_or_frame,
                        excerpt,
                        artifact_path,
                        artifact_sha256,
                        confidence,
                        created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(evidence_ref) DO UPDATE SET
                        excerpt = excluded.excerpt,
                        artifact_path = excluded.artifact_path,
                        artifact_sha256 = excluded.artifact_sha256,
                        confidence = excluded.confidence
                    """,
                    (
                        item["evidence_ref"],
                        item["source_id"],
                        item["evidence_type"],
                        item.get("start_ms"),
                        item.get("end_ms"),
                        item.get("page_or_frame"),
                        item.get("excerpt"),
                        item.get("artifact_path"),
                        item.get("artifact_sha256"),
                        float(item.get("confidence") or 0.0),
                        item.get("created_at") or utc_now(),
                    ),
                )

    def ingest_proposals(
        self,
        *,
        record: dict[str, Any],
        record_path: Path,
        analysis: dict[str, Any],
        evidence_manifest: dict[str, Any],
    ) -> dict[str, str]:
        source_id = self.upsert_source(record=record, record_path=record_path)
        self.ingest_evidence(evidence_manifest)
        now = utc_now()
        valid_evidence = {
            str(item["evidence_ref"])
            for item in evidence_manifest.get("items") or []
        }
        reference_map: dict[str, str] = {
            "source": source_id,
            source_id: source_id,
        }
        with self.database.connect() as connection:
            for concept in analysis.get("concepts") or []:
                proposal_ref = str(concept.get("proposal_ref") or "").strip()
                name = str(concept.get("name") or "").strip()
                if not proposal_ref or not name:
                    continue
                normalized = normalize_name(name)
                concept_id = stable_id("concept", normalized)
                reference_map[proposal_ref] = concept_id
                connection.execute(
                    """
                    INSERT OR IGNORE INTO graph_nodes(
                        node_id,
                        node_type,
                        proposal_status,
                        human_review_status,
                        external_verification_status,
                        confidence,
                        created_by,
                        created_at,
                        updated_at
                    ) VALUES (?, 'concept', 'proposed', 'pending', 'unverified',
                              ?, 'model', ?, ?)
                    """,
                    (
                        concept_id,
                        float(concept.get("confidence") or 0.0),
                        now,
                        now,
                    ),
                )
                connection.execute(
                    """
                    INSERT OR IGNORE INTO concepts(
                        concept_id,
                        canonical_name,
                        normalized_name,
                        definition,
                        concept_scope,
                        created_at,
                        updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        concept_id,
                        name,
                        normalized,
                        concept.get("definition"),
                        concept.get("scope"),
                        now,
                        now,
                    ),
                )
                for alias in concept.get("aliases") or []:
                    alias_text = str(alias).strip()
                    if not alias_text:
                        continue
                    normalized_alias = normalize_name(alias_text)
                    alias_id = stable_id(
                        "alias",
                        concept_id,
                        normalized_alias,
                    )
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO concept_aliases(
                            alias_id,
                            concept_id,
                            alias,
                            normalized_alias,
                            alias_type,
                            proposal_status,
                            human_review_status,
                            created_by,
                            created_at
                        ) VALUES (?, ?, ?, ?, 'synonym', 'proposed', 'pending',
                                  'model', ?)
                        """,
                        (
                            alias_id,
                            concept_id,
                            alias_text,
                            normalized_alias,
                            now,
                        ),
                    )

            for unit in analysis.get("knowledge_units") or []:
                proposal_ref = str(unit.get("proposal_ref") or "").strip()
                statement = str(unit.get("statement") or "").strip()
                if not proposal_ref or not statement:
                    continue
                unit_id = stable_id("ku", source_id, proposal_ref)
                reference_map[proposal_ref] = unit_id
                connection.execute(
                    """
                    INSERT OR IGNORE INTO graph_nodes(
                        node_id,
                        node_type,
                        proposal_status,
                        human_review_status,
                        external_verification_status,
                        confidence,
                        created_by,
                        created_at,
                        updated_at
                    ) VALUES (?, 'knowledge_unit', 'proposed', 'pending', ?,
                              ?, 'model', ?, ?)
                    """,
                    (
                        unit_id,
                        unit.get("external_verification_status")
                        or "unverified",
                        float(unit.get("confidence") or 0.0),
                        now,
                        now,
                    ),
                )
                connection.execute(
                    """
                    INSERT OR IGNORE INTO knowledge_units(
                        unit_id,
                        unit_type,
                        statement,
                        normalized_statement,
                        applicability,
                        limitations,
                        stability_class,
                        created_at,
                        updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        unit_id,
                        unit.get("unit_type") or "claim",
                        statement,
                        normalize_name(statement),
                        unit.get("applicability"),
                        unit.get("limitations"),
                        unit.get("stability_class") or "contextual",
                        now,
                        now,
                    ),
                )
                for evidence_ref in unit.get("evidence_refs") or []:
                    evidence_ref = str(evidence_ref)
                    if evidence_ref not in valid_evidence:
                        continue
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO knowledge_unit_sources(
                            unit_id,
                            source_id,
                            evidence_ref,
                            source_role,
                            confidence,
                            created_at
                        ) VALUES (?, ?, ?, 'primary', ?, ?)
                        """,
                        (
                            unit_id,
                            source_id,
                            evidence_ref,
                            float(unit.get("confidence") or 0.0),
                            now,
                        ),
                    )

            for relation in analysis.get("candidate_relations") or []:
                predicate = str(relation.get("predicate") or "").strip()
                subject_id = reference_map.get(
                    str(relation.get("subject_ref") or "")
                )
                object_id = reference_map.get(
                    str(relation.get("object_ref") or "")
                )
                evidence_refs = [
                    str(value)
                    for value in relation.get("evidence_refs") or []
                    if str(value) in valid_evidence
                ]
                if (
                    predicate not in ALLOWED_RELATIONS
                    or not subject_id
                    or not object_id
                    or subject_id == object_id
                    or not evidence_refs
                ):
                    continue
                proposal_ref = str(
                    relation.get("proposal_ref") or uuid.uuid4().hex
                )
                relation_id = stable_id("rel", source_id, proposal_ref)
                primary_evidence_ref = evidence_refs[0]
                connection.execute(
                    """
                    INSERT OR IGNORE INTO relations(
                        relation_id,
                        subject_node_id,
                        predicate,
                        object_node_id,
                        primary_source_id,
                        primary_evidence_ref,
                        confidence,
                        external_verification_status,
                        human_review_status,
                        proposal_status,
                        created_by,
                        created_at,
                        updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'proposed',
                              'model', ?, ?)
                    """,
                    (
                        relation_id,
                        subject_id,
                        predicate,
                        object_id,
                        source_id,
                        primary_evidence_ref,
                        float(relation.get("confidence") or 0.0),
                        relation.get("external_verification_status")
                        or "unverified",
                        now,
                        now,
                    ),
                )
                for evidence_ref in evidence_refs:
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO relation_sources(
                            relation_id,
                            source_id,
                            evidence_ref,
                            evidence_role,
                            confidence,
                            created_at
                        ) VALUES (?, ?, ?, 'primary', ?, ?)
                        """,
                        (
                            relation_id,
                            source_id,
                            evidence_ref,
                            float(relation.get("confidence") or 0.0),
                            now,
                        ),
                    )
        return reference_map

    def approve_source(self, *, source_id: str, reviewer_id: str) -> None:
        now = utc_now()
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT read_only FROM sources WHERE source_id = ?",
                (source_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"来源节点不存在：{source_id}")
            if int(row["read_only"]):
                raise ValueError("Legacy 来源是只读对象，不能修改审核状态")
            connection.execute(
                """
                UPDATE graph_nodes
                SET proposal_status = 'approved',
                    human_review_status = 'approved',
                    reviewer_id = ?,
                    reviewed_at = ?,
                    updated_at = ?
                WHERE node_id = ?
                """,
                (reviewer_id, now, now, source_id),
            )

    def register_legacy(
        self,
        *,
        record: dict[str, Any],
        record_path: Path,
        note_path: Path,
    ) -> dict[str, Any]:
        source_id = self.upsert_source(
            record=record,
            record_path=record_path,
            legacy=True,
            read_only=True,
        )
        note_hash = file_sha256(note_path)
        if not note_hash:
            raise FileNotFoundError(note_path)
        now = utc_now()
        video = record.get("video") or {}
        source = record.get("source") or {}
        legacy_id = stable_id("legacy", str(note_path.resolve()))
        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO legacy_sources(
                    legacy_id,
                    source_id,
                    note_path,
                    note_sha256,
                    source_url,
                    title,
                    registered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(note_path) DO UPDATE SET
                    note_sha256 = excluded.note_sha256,
                    source_url = excluded.source_url,
                    title = excluded.title
                """,
                (
                    legacy_id,
                    source_id,
                    str(note_path.resolve()),
                    note_hash,
                    str(
                        video.get("webpage_url")
                        or source.get("input_url")
                        or ""
                    ),
                    str(video.get("title") or note_path.stem),
                    now,
                ),
            )
        return {
            "legacy_id": legacy_id,
            "source_id": source_id,
            "note_path": str(note_path.resolve()),
            "note_sha256": note_hash,
        }

    def record_publication(
        self,
        *,
        job_id: str,
        source_id: str,
        target_profile_id: str,
        relative_path: str,
        content_sha256: str,
        review_id: str,
    ) -> str:
        publication_id = stable_id(
            "publication",
            source_id,
            target_profile_id,
        )
        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO publications(
                    publication_id,
                    job_id,
                    source_id,
                    target_profile_id,
                    relative_path,
                    content_sha256,
                    review_id,
                    status,
                    published_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'published', ?)
                ON CONFLICT(source_id, target_profile_id) DO UPDATE SET
                    relative_path = excluded.relative_path,
                    content_sha256 = excluded.content_sha256,
                    review_id = excluded.review_id,
                    status = 'published',
                    published_at = excluded.published_at
                """,
                (
                    publication_id,
                    job_id,
                    source_id,
                    target_profile_id,
                    relative_path,
                    content_sha256,
                    review_id,
                    utc_now(),
                ),
            )
        return publication_id
