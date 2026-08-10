from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


P0_EVIDENCE_TYPES = {
    "metadata",
    "transcript",
    "visual_ocr",
    "audio_metric",
    "human_note",
}


class EvidenceError(RuntimeError):
    """Evidence is missing, unstable, or points outside the runtime boundary."""


def file_sha256(path: Path) -> str:
    if not path.is_file():
        raise EvidenceError(f"Evidence 文件不存在：{path.name}")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_evidence_identity(
    *,
    source_id: str,
    evidence_type: str,
    start_ms: int | None,
    end_ms: int | None,
    frame_id: str | None,
    excerpt: str | None,
    artifact_sha256: str | None,
) -> str:
    return json.dumps(
        {
            "source_id": source_id,
            "evidence_type": evidence_type,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "frame_id": frame_id,
            "excerpt": excerpt,
            "artifact_sha256": artifact_sha256,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def stable_evidence_id(
    *,
    source_id: str,
    evidence_type: str,
    start_ms: int | None,
    end_ms: int | None,
    frame_id: str | None,
    excerpt: str | None,
    artifact_sha256: str | None,
) -> str:
    canonical = _canonical_evidence_identity(
        source_id=source_id,
        evidence_type=evidence_type,
        start_ms=start_ms,
        end_ms=end_ms,
        frame_id=frame_id,
        excerpt=excerpt,
        artifact_sha256=artifact_sha256,
    )
    return "EVD-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24].upper()


def _format_time(milliseconds: int | None) -> str:
    if milliseconds is None:
        return "na"
    seconds = max(0, milliseconds // 1000)
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes:02d}:{seconds:02d}"


def stable_evidence_ref(
    *,
    source_id: str,
    evidence_type: str,
    start_ms: int | None,
    end_ms: int | None,
    page_or_frame: str | None = None,
    excerpt: str | None,
    evidence_id: str | None = None,
) -> str:
    suffix = (
        evidence_id[-8:]
        if evidence_id
        else hashlib.sha256(
            _canonical_evidence_identity(
                source_id=source_id,
                evidence_type=evidence_type,
                start_ms=start_ms,
                end_ms=end_ms,
                frame_id=page_or_frame,
                excerpt=excerpt,
                artifact_sha256=None,
            ).encode("utf-8")
        ).hexdigest()[:8].upper()
    )
    if page_or_frame:
        location = page_or_frame
    elif start_ms is not None:
        location = f"{_format_time(start_ms)}-{_format_time(end_ms)}"
    else:
        location = "source"
    return f"{source_id}/{evidence_type}/{location}/{suffix}"


def _resolve_artifact(project_root: Path, value: str | None) -> Path | None:
    if not value:
        return None
    candidate = Path(value)
    return candidate.resolve() if candidate.is_absolute() else (project_root / candidate).resolve()


def runtime_relative_path(runtime_root: Path, artifact_path: Path) -> str:
    try:
        relative = artifact_path.resolve().relative_to(runtime_root.resolve())
    except ValueError as exc:
        raise EvidenceError(
            f"Evidence 文件不在 runtime 根目录：{artifact_path.name}"
        ) from exc
    return str(relative)


def _evidence_item(
    *,
    source_id: str,
    evidence_type: str,
    start_ms: int | None,
    end_ms: int | None,
    frame_id: str | None,
    excerpt: str,
    artifact_relative_path: str | None,
    artifact_sha256: str | None,
    confidence: float,
    quality_warnings: list[str],
    created_at: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    evidence_id = stable_evidence_id(
        source_id=source_id,
        evidence_type=evidence_type,
        start_ms=start_ms,
        end_ms=end_ms,
        frame_id=frame_id,
        excerpt=excerpt,
        artifact_sha256=artifact_sha256,
    )
    item: dict[str, Any] = {
        "evidence_id": evidence_id,
        "evidence_ref": stable_evidence_ref(
            source_id=source_id,
            evidence_type=evidence_type,
            start_ms=start_ms,
            end_ms=end_ms,
            page_or_frame=frame_id,
            excerpt=excerpt,
            evidence_id=evidence_id,
        ),
        "source_id": source_id,
        "evidence_type": evidence_type,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "frame_id": frame_id,
        "excerpt": excerpt,
        "artifact_relative_path": artifact_relative_path,
        "artifact_sha256": artifact_sha256,
        "confidence": round(min(1.0, max(0.0, confidence)), 4),
        "quality_warnings": sorted(set(quality_warnings)),
        "created_at": created_at,
    }
    item.update(extra or {})
    return item


def _segment_warnings(segment: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    if float(segment.get("no_speech_prob") or 0.0) >= 0.6:
        warnings.append("high_no_speech_probability")
    if float(segment.get("avg_logprob") or -0.5) < -1.1:
        warnings.append("low_average_log_probability")
    if float(segment.get("compression_ratio") or 0.0) >= 2.4:
        warnings.append("high_compression_ratio")
    return warnings


def _manifest_hash(items: list[dict[str, Any]]) -> str:
    identity_items = [
        {key: value for key, value in item.items() if key != "created_at"}
        for item in items
    ]
    canonical = json.dumps(
        identity_items,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_evidence_manifest(manifest: dict[str, Any]) -> None:
    if manifest.get("schema_version") != "0.12":
        raise EvidenceError("Evidence Manifest schema_version 必须为 0.12")
    source_id = str(manifest.get("source_id") or "")
    items = manifest.get("items")
    if not source_id or not isinstance(items, list) or not items:
        raise EvidenceError("Evidence Manifest 缺少 source_id 或 items")
    seen_ids: set[str] = set()
    seen_refs: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise EvidenceError(f"Evidence 第 {index} 项不是对象")
        evidence_id = str(item.get("evidence_id") or "")
        evidence_ref = str(item.get("evidence_ref") or "")
        evidence_type = str(item.get("evidence_type") or "")
        if not evidence_id or evidence_id in seen_ids:
            raise EvidenceError(f"Evidence 第 {index} 项 ID 缺失或重复")
        if not evidence_ref or evidence_ref in seen_refs:
            raise EvidenceError(f"Evidence 第 {index} 项 ref 缺失或重复")
        if evidence_type not in P0_EVIDENCE_TYPES:
            raise EvidenceError(f"Evidence 类型不属于 P0：{evidence_type}")
        if str(item.get("source_id") or "") != source_id:
            raise EvidenceError(f"Evidence 第 {index} 项 source_id 不一致")
        relative = item.get("artifact_relative_path")
        if relative and (
            Path(str(relative)).is_absolute()
            or str(relative).startswith("../")
        ):
            raise EvidenceError(f"Evidence 第 {index} 项包含非安全相对路径")
        seen_ids.add(evidence_id)
        seen_refs.add(evidence_ref)
    expected_hash = _manifest_hash(items)
    if manifest.get("manifest_hash") != expected_hash:
        raise EvidenceError("Evidence Manifest 哈希不匹配")


def build_evidence_manifest(
    *,
    record: dict[str, Any],
    project_root: Path,
    source_id: str,
    runtime_root: Path | None = None,
) -> dict[str, Any]:
    resolved_runtime_root = (runtime_root or project_root / "runtime").resolve()
    created_at = str(record.get("updated_at") or record.get("created_at") or "")
    video = record.get("video") or {}
    source = record.get("source") or {}
    artifacts = record.get("artifacts") or {}
    quality = record.get("quality") or {}
    items: list[dict[str, Any]] = []

    metadata_excerpt = str(video.get("title") or "").strip()
    items.append(
        _evidence_item(
            source_id=source_id,
            evidence_type="metadata",
            start_ms=None,
            end_ms=None,
            frame_id=None,
            excerpt=metadata_excerpt,
            artifact_relative_path=None,
            artifact_sha256=None,
            confidence=1.0 if metadata_excerpt else 0.5,
            quality_warnings=[] if metadata_excerpt else ["title_missing"],
            created_at=created_at,
            extra={
                "source_url": (
                    video.get("webpage_url") or source.get("input_url") or ""
                )
            },
        )
    )

    transcript_value = (artifacts.get("transcript") or {}).get("json")
    transcript_path = _resolve_artifact(project_root, transcript_value)
    if transcript_path and transcript_path.is_file():
        try:
            transcript = json.loads(transcript_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise EvidenceError("转写 Evidence JSON 无法读取") from exc
        transcript_hash = file_sha256(transcript_path)
        transcript_relative = runtime_relative_path(
            resolved_runtime_root,
            transcript_path,
        )
        for index, segment in enumerate(transcript.get("segments") or []):
            excerpt = str(segment.get("text") or "").strip()
            if not excerpt:
                continue
            start_ms = max(0, int(float(segment.get("start") or 0) * 1000))
            end_ms = max(
                start_ms,
                int(
                    float(
                        segment.get("end")
                        or segment.get("start")
                        or 0
                    )
                    * 1000
                ),
            )
            avg_logprob = float(segment.get("avg_logprob") or -0.5)
            no_speech_prob = float(segment.get("no_speech_prob") or 0.0)
            confidence = (1.0 - no_speech_prob) * (1.0 + avg_logprob / 5.0)
            items.append(
                _evidence_item(
                    source_id=source_id,
                    evidence_type="transcript",
                    start_ms=start_ms,
                    end_ms=end_ms,
                    frame_id=None,
                    excerpt=excerpt,
                    artifact_relative_path=transcript_relative,
                    artifact_sha256=transcript_hash,
                    confidence=confidence,
                    quality_warnings=_segment_warnings(segment),
                    created_at=created_at,
                    extra={"segment_index": index},
                )
            )

        transcript_quality = quality.get("transcript") or {}
        metric_excerpt = json.dumps(
            {
                key: transcript_quality.get(key)
                for key in (
                    "status",
                    "speech_coverage_ratio",
                    "average_log_probability",
                    "average_no_speech_probability",
                    "maximum_compression_ratio",
                    "repeated_ngram_ratio",
                    "timestamps_valid",
                )
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        items.append(
            _evidence_item(
                source_id=source_id,
                evidence_type="audio_metric",
                start_ms=None,
                end_ms=None,
                frame_id=None,
                excerpt=metric_excerpt,
                artifact_relative_path=transcript_relative,
                artifact_sha256=transcript_hash,
                confidence=1.0,
                quality_warnings=list(
                    transcript_quality.get("quality_warnings") or []
                ),
                created_at=created_at,
            )
        )

    visual_value = (artifacts.get("visual") or {}).get("ocr_json")
    visual_path = _resolve_artifact(project_root, visual_value)
    if visual_path and visual_path.is_file():
        try:
            visual = json.loads(visual_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise EvidenceError("视觉 OCR Evidence JSON 无法读取") from exc
        visual_hash = file_sha256(visual_path)
        visual_relative = runtime_relative_path(resolved_runtime_root, visual_path)
        for frame in visual.get("frames") or []:
            frame_id = str(frame.get("frame_id") or "").strip() or None
            timestamp_ms = frame.get("timestamp_ms")
            seen_frame_excerpts: set[str] = set()
            for observation in frame.get("observations") or []:
                excerpt = str(observation.get("text") or "").strip()
                if not excerpt or excerpt in seen_frame_excerpts:
                    continue
                seen_frame_excerpts.add(excerpt)
                confidence = float(observation.get("confidence") or 0.0)
                warnings = (
                    ["low_ocr_confidence"] if confidence < 0.5 else []
                )
                items.append(
                    _evidence_item(
                        source_id=source_id,
                        evidence_type="visual_ocr",
                        start_ms=timestamp_ms,
                        end_ms=timestamp_ms,
                        frame_id=frame_id,
                        excerpt=excerpt,
                        artifact_relative_path=visual_relative,
                        artifact_sha256=visual_hash,
                        confidence=confidence,
                        quality_warnings=warnings,
                        created_at=created_at,
                        extra={
                            "bounding_box": observation.get("bounding_box")
                            or {}
                        },
                    )
                )

    manifest = {
        "schema_version": "0.12",
        "source_id": source_id,
        "items": items,
    }
    manifest["manifest_hash"] = _manifest_hash(items)
    validate_evidence_manifest(manifest)
    return manifest


def evidence_prompt_text(manifest: dict[str, Any]) -> str:
    validate_evidence_manifest(manifest)
    lines: list[str] = []
    for item in manifest["items"]:
        evidence_type = item["evidence_type"]
        if evidence_type == "transcript":
            location = _format_time(item.get("start_ms"))
        elif evidence_type == "visual_ocr":
            location = str(item.get("frame_id") or "frame")
        else:
            location = "source"
        lines.append(
            f"- {item['evidence_ref']} | {evidence_type} | "
            f"{location} | {item.get('excerpt') or ''}"
        )
    return "\n".join(lines)
