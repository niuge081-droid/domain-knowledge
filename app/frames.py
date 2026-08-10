from __future__ import annotations

import hashlib
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence


SCENE_TIME_PATTERN = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")


class FrameExtractionError(RuntimeError):
    """FFmpeg could not produce a safe keyframe artifact."""


@dataclass(frozen=True)
class FrameCandidate:
    timestamp_ms: int
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class FrameRecord:
    frame_id: str
    timestamp_ms: int
    perceptual_hash: str
    artifact_relative_path: str
    selection_reasons: tuple[str, ...]
    artifact_sha256: str


def plan_frame_candidates(
    duration_seconds: float,
    *,
    scene_timestamps: Iterable[float] = (),
    maximum_frames: int = 80,
) -> list[FrameCandidate]:
    if duration_seconds <= 0:
        raise FrameExtractionError("视频时长必须大于 0")
    interval = 2.0 if duration_seconds <= 30 else 5.0 if duration_seconds <= 90 else 10.0
    reasons_by_ms: dict[int, set[str]] = {}

    def add(timestamp: float, reason: str) -> None:
        bounded = min(max(0.0, timestamp), max(0.0, duration_seconds - 0.05))
        milliseconds = int(round(bounded * 1000))
        reasons_by_ms.setdefault(milliseconds, set()).add(reason)

    add(0.0, "first_frame")
    add(max(0.0, duration_seconds - 0.1), "last_frame")
    timestamp = interval
    while timestamp < duration_seconds:
        add(timestamp, "fixed_interval_short" if interval == 2.0 else "fixed_interval")
        timestamp += interval
    for timestamp in scene_timestamps:
        if 0 <= float(timestamp) <= duration_seconds:
            add(float(timestamp), "scene_change")

    candidates = [
        FrameCandidate(timestamp_ms=timestamp, reasons=tuple(sorted(reasons)))
        for timestamp, reasons in sorted(reasons_by_ms.items())
    ]
    if len(candidates) <= maximum_frames:
        return candidates
    required = {
        candidate.timestamp_ms: candidate
        for candidate in candidates
        if {"first_frame", "last_frame", "scene_change"} & set(candidate.reasons)
    }
    remaining = [
        candidate
        for candidate in candidates
        if candidate.timestamp_ms not in required
    ]
    slots = max(0, maximum_frames - len(required))
    if slots and remaining:
        stride = max(1, len(remaining) // slots)
        sampled = remaining[::stride][:slots]
    else:
        sampled = []
    return sorted([*required.values(), *sampled], key=lambda item: item.timestamp_ms)


def detect_scene_changes(
    *,
    ffmpeg: Path,
    media_path: Path,
    threshold: float = 0.35,
) -> list[float]:
    completed = subprocess.run(
        [
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "info",
            "-i",
            str(media_path),
            "-vf",
            f"select='gt(scene,{threshold})',showinfo",
            "-an",
            "-f",
            "null",
            "-",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        final_line = completed.stderr.strip().splitlines()
        raise FrameExtractionError(
            "场景变化检测失败："
            + (final_line[-1] if final_line else f"退出码 {completed.returncode}")
        )
    return sorted(
        {
            float(match.group(1))
            for match in SCENE_TIME_PATTERN.finditer(completed.stderr)
        }
    )


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def perceptual_dhash(*, ffmpeg: Path, image_path: Path) -> str:
    completed = subprocess.run(
        [
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(image_path),
            "-vf",
            "scale=9:8,format=gray",
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-",
        ],
        check=False,
        capture_output=True,
    )
    if completed.returncode != 0 or len(completed.stdout) < 72:
        raise FrameExtractionError(
            f"无法计算感知哈希：{image_path.name}"
        )
    pixels = completed.stdout[:72]
    bits = 0
    for row in range(8):
        for column in range(8):
            left = pixels[row * 9 + column]
            right = pixels[row * 9 + column + 1]
            bits = (bits << 1) | int(left > right)
    return f"{bits:016x}"


def _inside_runtime(runtime_root: Path, path: Path) -> str:
    resolved_root = runtime_root.resolve()
    resolved = path.resolve()
    if resolved_root not in resolved.parents:
        raise FrameExtractionError(
            f"关键帧不在 runtime 根目录内：{path.name}"
        )
    return str(resolved.relative_to(resolved_root))


def extract_candidate_frames(
    *,
    ffmpeg: Path,
    media_path: Path,
    output_dir: Path,
    runtime_root: Path,
    candidates: Sequence[FrameCandidate],
) -> list[FrameRecord]:
    output_dir.mkdir(parents=True, exist_ok=True)
    records: list[FrameRecord] = []
    for candidate in candidates:
        output_path = output_dir / f"frame-{candidate.timestamp_ms:010d}.jpg"
        completed = subprocess.run(
            [
                str(ffmpeg),
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{candidate.timestamp_ms / 1000:.3f}",
                "-i",
                str(media_path),
                "-frames:v",
                "1",
                "-q:v",
                "2",
                "-y",
                str(output_path),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0 or not output_path.is_file():
            raise FrameExtractionError(
                f"关键帧提取失败：{candidate.timestamp_ms}ms"
            )
        artifact_sha256 = _file_sha256(output_path)
        frame_id = "FRM-" + hashlib.sha256(
            f"{candidate.timestamp_ms}:{artifact_sha256}".encode("utf-8")
        ).hexdigest()[:20].upper()
        records.append(
            FrameRecord(
                frame_id=frame_id,
                timestamp_ms=candidate.timestamp_ms,
                perceptual_hash=perceptual_dhash(
                    ffmpeg=ffmpeg,
                    image_path=output_path,
                ),
                artifact_relative_path=_inside_runtime(runtime_root, output_path),
                selection_reasons=candidate.reasons,
                artifact_sha256=artifact_sha256,
            )
        )
    return records


def hamming_distance(left: str, right: str) -> int:
    return (int(left, 16) ^ int(right, 16)).bit_count()


def _new_ocr_information(text: str, known_tokens: set[str]) -> set[str]:
    normalized = re.sub(r"\s+", "", text)
    if len(normalized) < 2:
        return set()
    tokens = {
        normalized[index : index + 2]
        for index in range(len(normalized) - 1)
    }
    return tokens - known_tokens


def select_keyframe_records(
    records: Sequence[FrameRecord],
    *,
    ocr_text_by_frame: dict[str, str] | None = None,
    maximum_hash_distance: int = 4,
) -> list[FrameRecord]:
    selected: list[FrameRecord] = []
    known_ocr_tokens: set[str] = set()
    ocr_text_by_frame = ocr_text_by_frame or {}
    for record in sorted(records, key=lambda item: item.timestamp_ms):
        duplicate = any(
            hamming_distance(record.perceptual_hash, item.perceptual_hash)
            <= maximum_hash_distance
            for item in selected
        )
        new_tokens = _new_ocr_information(
            ocr_text_by_frame.get(record.frame_id, ""),
            known_ocr_tokens,
        )
        if duplicate and not new_tokens and not (
            {"first_frame", "last_frame"} & set(record.selection_reasons)
        ):
            continue
        if new_tokens:
            known_ocr_tokens.update(new_tokens)
            reasons = tuple(
                sorted(set(record.selection_reasons) | {"new_ocr_information"})
            )
            record = FrameRecord(
                frame_id=record.frame_id,
                timestamp_ms=record.timestamp_ms,
                perceptual_hash=record.perceptual_hash,
                artifact_relative_path=record.artifact_relative_path,
                selection_reasons=reasons,
                artifact_sha256=record.artifact_sha256,
            )
        selected.append(record)
    return selected


def records_to_manifest(records: Sequence[FrameRecord]) -> dict[str, object]:
    return {
        "schema_version": "0.12",
        "frames": [
            {
                "frame_id": record.frame_id,
                "timestamp_ms": record.timestamp_ms,
                "perceptual_hash": record.perceptual_hash,
                "artifact_relative_path": record.artifact_relative_path,
                "artifact_sha256": record.artifact_sha256,
                "selection_reasons": list(record.selection_reasons),
            }
            for record in records
        ],
    }
