from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.classification import (
    classify_content_mode,
    classify_content_rules,
    reconcile_content_classification,
)
from app.evidence import build_evidence_manifest
from app.frames import (
    FrameExtractionError,
    detect_scene_changes,
    extract_candidate_frames,
    plan_frame_candidates,
    records_to_manifest,
    select_keyframe_records,
)
from app.ocr import OCRError, build_vision_ocr, run_vision_ocr


class MultimodalError(RuntimeError):
    """A visual, classification, or evidence stage failed safely."""


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _visual_quality(ocr_payload: dict[str, Any], frame_count: int) -> dict[str, Any]:
    observations = [
        observation
        for frame in ocr_payload.get("frames") or []
        for observation in frame.get("observations") or []
    ]
    characters = sum(
        len(str(observation.get("text") or "").strip())
        for observation in observations
    )
    average_confidence = (
        sum(float(item.get("confidence") or 0.0) for item in observations)
        / len(observations)
        if observations
        else 0.0
    )
    if frame_count < 2:
        status = "insufficient_frames"
        reasons = ["关键帧少于 2 帧"]
    elif not observations:
        status = "no_text"
        reasons = ["Apple Vision 未检测到文字"]
    elif average_confidence < 0.45:
        status = "low_confidence"
        reasons = ["OCR 平均置信度偏低"]
    else:
        status = "usable"
        reasons = ["OCR 已形成可引用的视觉文字证据"]
    return {
        "status": status,
        "frame_count": frame_count,
        "observation_count": len(observations),
        "text_characters": characters,
        "average_confidence": round(average_confidence, 4),
        "reasons": reasons,
    }


def process_visual_evidence(
    *,
    project_root: Path,
    runtime_root: Path,
    item_dir: Path,
    media_path: Path,
    duration_seconds: float,
    ffmpeg: Path,
) -> tuple[dict[str, Any], dict[str, str], list[str]]:
    warnings: list[str] = []
    try:
        scene_timestamps = detect_scene_changes(
            ffmpeg=ffmpeg,
            media_path=media_path,
        )
    except FrameExtractionError as exc:
        scene_timestamps = []
        warnings.append(f"scene_detection_failed:{exc}")
    candidates = plan_frame_candidates(
        duration_seconds,
        scene_timestamps=scene_timestamps,
    )
    frame_dir = item_dir / "visual" / "frames"
    records = extract_candidate_frames(
        ffmpeg=ffmpeg,
        media_path=media_path,
        output_dir=frame_dir,
        runtime_root=runtime_root,
        candidates=candidates,
    )

    binary_path = runtime_root / "tools" / "vision-ocr"
    if not binary_path.is_file():
        build_vision_ocr(
            source_path=project_root / "tools" / "vision_ocr.swift",
            output_path=binary_path,
        )
    metadata = {
        record.artifact_relative_path: {
            "frame_id": record.frame_id,
            "timestamp_ms": record.timestamp_ms,
        }
        for record in records
    }
    ocr_payload = run_vision_ocr(
        binary_path=binary_path,
        image_paths=[
            runtime_root / record.artifact_relative_path for record in records
        ],
        runtime_root=runtime_root,
        frame_metadata=metadata,
    )
    ocr_text_by_frame = {
        str(frame.get("frame_id") or ""): "\n".join(
            str(observation.get("text") or "")
            for observation in frame.get("observations") or []
        )
        for frame in ocr_payload.get("frames") or []
    }
    selected = select_keyframe_records(
        records,
        ocr_text_by_frame=ocr_text_by_frame,
    )
    selected_ids = {record.frame_id for record in selected}
    ocr_payload["frames"] = [
        frame
        for frame in ocr_payload.get("frames") or []
        if frame.get("frame_id") in selected_ids
    ]
    keyframe_manifest = records_to_manifest(selected)
    keyframe_manifest["candidate_count"] = len(candidates)
    keyframe_manifest["scene_change_count"] = len(scene_timestamps)
    keyframe_path = item_dir / "visual" / "keyframes.json"
    ocr_path = item_dir / "visual" / "ocr.json"
    atomic_write_json(keyframe_path, keyframe_manifest)
    atomic_write_json(ocr_path, ocr_payload)
    artifacts = {
        "keyframes": str(keyframe_path.resolve().relative_to(project_root.resolve())),
        "ocr_json": str(ocr_path.resolve().relative_to(project_root.resolve())),
    }
    quality = _visual_quality(ocr_payload, len(selected))
    quality["warnings"] = warnings
    return quality, artifacts, ocr_text_by_frame


def classify_record(
    record: dict[str, Any],
    *,
    transcript_text: str,
    ocr_payload: dict[str, Any] | None,
    model_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ocr_text = "\n".join(
        str(observation.get("text") or "")
        for frame in (ocr_payload or {}).get("frames") or []
        for observation in frame.get("observations") or []
    )
    title = str((record.get("video") or {}).get("title") or "")
    rules = classify_content_rules(
        title=title,
        transcript_text=transcript_text,
        ocr_text=ocr_text,
    )
    content = reconcile_content_classification(rules, model_result)
    transcript_quality = (record.get("quality") or {}).get("transcript") or {}
    visual_quality = (record.get("quality") or {}).get("visual") or {}
    mode = classify_content_mode(
        transcript_status=str(transcript_quality.get("status") or "failed"),
        transcript_characters=int(
            transcript_quality.get("text_characters") or 0
        ),
        ocr_characters=int(visual_quality.get("text_characters") or 0),
        visual_status=str(visual_quality.get("status") or "not_run"),
    )
    return {
        **content,
        **mode,
        "rule_result": rules,
    }


def materialize_evidence_manifest(
    *,
    record: dict[str, Any],
    project_root: Path,
    runtime_root: Path,
    item_dir: Path,
    source_id: str,
) -> tuple[Path, dict[str, Any]]:
    manifest = build_evidence_manifest(
        record=record,
        project_root=project_root,
        runtime_root=runtime_root,
        source_id=source_id,
    )
    path = item_dir / "evidence" / "manifest.json"
    atomic_write_json(path, manifest)
    return path, manifest
