from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class RuntimeBudget:
    duration_seconds: float
    total_minutes: int
    tier: str


_DURATION_TIERS: tuple[tuple[float, int, str], ...] = (
    (10 * 60, 30, "up_to_10m"),
    (30 * 60, 50, "up_to_30m"),
    (60 * 60, 80, "up_to_60m"),
    (120 * 60, 140, "up_to_120m"),
)
_LONG_VIDEO_MINUTES = 210
_CANDIDATE_TIMEOUT_TIERS: tuple[tuple[float, int], ...] = (
    (10 * 60, 600),
    (30 * 60, 900),
    (60 * 60, 1_200),
    (120 * 60, 1_800),
)
_LONG_VIDEO_CANDIDATE_TIMEOUT_SECONDS = 2_400


def runtime_budget_for_duration(
    duration_seconds: float,
    *,
    base_minutes: int,
) -> RuntimeBudget:
    """Return a deterministic whole-task budget for a known video duration."""

    duration = float(duration_seconds)
    if not math.isfinite(duration) or duration < 0:
        raise ValueError("duration_seconds must be a finite non-negative value")
    if base_minutes <= 0:
        raise ValueError("base_minutes must be positive")
    for upper_bound, tier_minutes, tier_name in _DURATION_TIERS:
        if duration <= upper_bound:
            return RuntimeBudget(
                duration_seconds=duration,
                total_minutes=max(base_minutes, tier_minutes),
                tier=tier_name,
            )
    return RuntimeBudget(
        duration_seconds=duration,
        total_minutes=max(base_minutes, _LONG_VIDEO_MINUTES),
        tier="over_120m",
    )


def maximum_runtime_budget_minutes(*, base_minutes: int) -> int:
    if base_minutes <= 0:
        raise ValueError("base_minutes must be positive")
    return max(base_minutes, _LONG_VIDEO_MINUTES)


def candidate_generation_timeout_seconds(
    duration_seconds: float,
    *,
    retry_attempt: int = 0,
) -> int:
    """Return a deterministic Personal candidate deadline for video duration."""

    duration = float(duration_seconds)
    if not math.isfinite(duration) or duration < 0:
        raise ValueError("duration_seconds must be a finite non-negative value")
    if retry_attempt not in (0, 1):
        raise ValueError("retry_attempt must be 0 or 1")
    for upper_bound, timeout_seconds in _CANDIDATE_TIMEOUT_TIERS:
        if duration <= upper_bound:
            return timeout_seconds * (2 if retry_attempt else 1)
    return _LONG_VIDEO_CANDIDATE_TIMEOUT_SECONDS * (
        2 if retry_attempt else 1
    )
