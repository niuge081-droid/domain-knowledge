from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Sequence


class OCRError(RuntimeError):
    """Apple Vision OCR failed or returned unsafe output."""


ABSOLUTE_USER_PATH = re.compile(r"/Users/[^/\s]+/[^\s]*")


def _safe_diagnostic(value: str) -> str:
    return ABSOLUTE_USER_PATH.sub("<local-path>", value).strip()


def build_vision_ocr(
    *,
    source_path: Path,
    output_path: Path,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(
        [
            "xcrun",
            "swiftc",
            str(source_path),
            "-o",
            str(output_path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        details = _safe_diagnostic(completed.stderr)
        raise OCRError(
            "Apple Vision OCR 构建失败："
            + (details.splitlines()[-1] if details else f"退出码 {completed.returncode}")
        )
    return output_path


def normalize_vision_output(
    payload: dict[str, Any],
    *,
    runtime_root: Path,
) -> dict[str, Any]:
    raw_frames = payload.get("frames")
    if not isinstance(raw_frames, list):
        raise OCRError("OCR 输出缺少 frames 数组")
    frames: list[dict[str, Any]] = []
    for index, raw_frame in enumerate(raw_frames):
        if not isinstance(raw_frame, dict):
            raise OCRError(f"OCR 第 {index} 帧不是对象")
        raw_image = str(raw_frame.get("image") or "").strip()
        image_path = Path(raw_image)
        if image_path.is_absolute():
            try:
                artifact_relative_path = str(
                    image_path.resolve().relative_to(runtime_root.resolve())
                )
            except ValueError as exc:
                raise OCRError("OCR 图片不在 runtime 根目录内") from exc
        else:
            artifact_relative_path = raw_image
        if (
            not artifact_relative_path
            or artifact_relative_path.startswith("../")
            or Path(artifact_relative_path).is_absolute()
        ):
            raise OCRError("OCR 图片路径不是安全的 runtime 相对路径")
        observations: list[dict[str, Any]] = []
        raw_observations = raw_frame.get("observations") or []
        if not isinstance(raw_observations, list):
            raise OCRError(f"OCR 第 {index} 帧 observations 不是数组")
        for raw_observation in raw_observations:
            if not isinstance(raw_observation, dict):
                continue
            text = str(raw_observation.get("text") or "").strip()
            if not text:
                continue
            confidence = min(
                1.0,
                max(0.0, float(raw_observation.get("confidence") or 0.0)),
            )
            bbox = raw_observation.get("bounding_box") or {}
            if isinstance(bbox, list) and len(bbox) == 4:
                bbox = {
                    "x": bbox[0],
                    "y": bbox[1],
                    "width": bbox[2],
                    "height": bbox[3],
                }
            if not isinstance(bbox, dict):
                bbox = {}
            normalized_bbox = {
                key: min(1.0, max(0.0, float(bbox.get(key) or 0.0)))
                for key in ("x", "y", "width", "height")
            }
            observations.append(
                {
                    "text": text,
                    "confidence": round(confidence, 4),
                    "bounding_box": normalized_bbox,
                }
            )
        frames.append(
            {
                "frame_id": str(raw_frame.get("frame_id") or f"frame-{index}"),
                "timestamp_ms": raw_frame.get("timestamp_ms"),
                "artifact_relative_path": artifact_relative_path,
                "observations": observations,
            }
        )
    return {
        "schema_version": "0.12",
        "engine": "apple_vision",
        "languages": ["zh-Hans", "en-US"],
        "frames": frames,
    }


def run_vision_ocr(
    *,
    binary_path: Path,
    image_paths: Sequence[Path],
    runtime_root: Path,
    frame_metadata: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not binary_path.is_file():
        raise OCRError(f"Apple Vision OCR 工具不存在：{binary_path.name}")
    if not image_paths:
        return {
            "schema_version": "0.12",
            "engine": "apple_vision",
            "languages": ["zh-Hans", "en-US"],
            "frames": [],
        }
    resolved_images: list[Path] = []
    for image_path in image_paths:
        resolved = image_path.resolve()
        try:
            resolved.relative_to(runtime_root.resolve())
        except ValueError as exc:
            raise OCRError(f"OCR 图片不在 runtime 根目录：{image_path.name}") from exc
        resolved_images.append(resolved)
    completed = subprocess.run(
        [str(binary_path), *[str(path) for path in resolved_images]],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        details = _safe_diagnostic(completed.stderr)
        raise OCRError(
            "Apple Vision OCR 执行失败："
            + (details.splitlines()[-1] if details else f"退出码 {completed.returncode}")
        )
    try:
        raw_payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise OCRError("Apple Vision OCR 没有返回有效 JSON") from exc
    if not isinstance(raw_payload, dict):
        raise OCRError("Apple Vision OCR 返回值不是对象")
    metadata = frame_metadata or {}
    raw_frames = raw_payload.get("frames")
    if not isinstance(raw_frames, list) or len(raw_frames) != len(resolved_images):
        raise OCRError("Apple Vision OCR 返回的帧数量与输入不一致")
    for raw_frame, image_path in zip(raw_frames, resolved_images, strict=True):
        relative = str(image_path.relative_to(runtime_root.resolve()))
        raw_frame["image"] = relative
        frame_info = metadata.get(relative) or {}
        raw_frame["frame_id"] = frame_info.get("frame_id")
        raw_frame["timestamp_ms"] = frame_info.get("timestamp_ms")
    return normalize_vision_output(raw_payload, runtime_root=runtime_root)
