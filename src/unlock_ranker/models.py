"""Data models for unlock-ranker."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping


def _validate_non_negative_finite(value: Any, field_name: str) -> float:
    """Coerce numeric input and enforce finite non-negative bounds."""
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a finite non-negative number, got {value!r}")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a finite non-negative number, got {value!r}") from exc
    if not math.isfinite(num) or num < 0.0:
        raise ValueError(f"{field_name} must be a finite non-negative number, got {value!r}")
    return num


@dataclass(frozen=True)
class RateSpec:
    """Expected unit volume and unit rate for a document kind."""

    expected_units: float
    unit_rate: float

    def __post_init__(self) -> None:
        _validate_non_negative_finite(self.expected_units, "expected_units")
        _validate_non_negative_finite(self.unit_rate, "unit_rate")

    @property
    def value_per_unlock(self) -> float:
        return self.expected_units * self.unit_rate


@dataclass(frozen=True)
class RateConfig:
    """Caller-provided rate configuration mapping document kinds to RateSpec."""

    kinds: Mapping[str, RateSpec] = field(default_factory=dict)
    default: RateSpec = field(default_factory=lambda: RateSpec(expected_units=1.0, unit_rate=1.0))

    def for_kind(self, kind: str) -> RateSpec:
        return self.kinds.get(kind, self.default)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RateConfig:
        raw_default = data.get("default")
        if isinstance(raw_default, Mapping):
            default_spec = RateSpec(
                expected_units=_validate_non_negative_finite(
                    raw_default.get("expected_units", 1.0), "default.expected_units"
                ),
                unit_rate=_validate_non_negative_finite(
                    raw_default.get("unit_rate", 1.0), "default.unit_rate"
                ),
            )
        else:
            default_spec = RateSpec(expected_units=1.0, unit_rate=1.0)

        raw_kinds = data.get("kinds")
        if not isinstance(raw_kinds, Mapping):
            # Also accept flat mapping {kind_name: {expected_units, unit_rate}}
            raw_kinds = {
                k: v
                for k, v in data.items()
                if k != "default" and isinstance(v, Mapping)
            }

        kinds: dict[str, RateSpec] = {}
        for kind_name, spec in raw_kinds.items():
            if not isinstance(spec, Mapping):
                continue
            kinds[str(kind_name)] = RateSpec(
                expected_units=_validate_non_negative_finite(
                    spec.get("expected_units", default_spec.expected_units),
                    f"kinds.{kind_name}.expected_units",
                ),
                unit_rate=_validate_non_negative_finite(
                    spec.get("unit_rate", default_spec.unit_rate),
                    f"kinds.{kind_name}.unit_rate",
                ),
            )
        return cls(kinds=kinds, default=default_spec)


@dataclass(frozen=True)
class FieldBlocker:
    """A single base-field blocker attached to a held event."""

    field: str
    reason_code: str
    reason: str = ""


@dataclass(frozen=True)
class HeldEvent:
    """A single held document-processing event."""

    event_id: str
    timestamp: datetime
    kind: str
    mode: str
    stage: str = "fields"
    field_blockers: tuple[FieldBlocker, ...] = ()
    stage_reason_code: str = ""
    stage_reason: str = ""
    sample_id: str | None = None
    ai_attempted: bool = False
    ai_rejected_reason: str = ""
    estimated_cost_units: float = 0.0

    def __post_init__(self) -> None:
        _validate_non_negative_finite(self.estimated_cost_units, "estimated_cost_units")

    @property
    def blocker_count(self) -> int:
        return len(self.field_blockers)


@dataclass(frozen=True)
class SampleRecord:
    """Metadata for a stored sample referenced by held events."""

    sample_id: str
    kind: str = ""
    has_image: bool = False
    image_path: str | None = None

    @property
    def image_available(self) -> bool:
        return bool(self.has_image or (self.image_path and self.image_path.strip()))


@dataclass(frozen=True)
class LabelRecord:
    """Audit/ground-truth label entry for a sample."""

    sample_id: str
    audited: bool = True
    split: str = ""
    verdict: str = ""


@dataclass(frozen=True)
class PerformanceRecord:
    """Aggregated submission/hold performance entry."""

    timestamp: datetime
    kind: str
    mode: str
    submitted: int = 0
    held: int = 0


@dataclass(frozen=True)
class BlockerKey:
    """Canonical grouping key for an actionable blocker."""

    kind: str
    stage_or_field: str
    reason_code: str
    normalized_reason_pattern: str
    blocker_bucket: str = ""


@dataclass(frozen=True)
class RankedBlocker:
    """Ranked ROI and evidence summary for a single actionable blocker group."""

    kind: str
    stage_or_field: str
    blocker_bucket: str
    reason_code: str
    normalized_reason_pattern: str
    count: int
    daily_inflow_rate: float
    expected_daily_unlocks: float
    expected_daily_value: float
    samples_with_image: int
    audited_count: int
    missing_repro: int
    missing_holdout: int
    ai_attempted_count: int = 0
    total_estimated_cost_units: float = 0.0
    top_ai_rejected_reasons: tuple[tuple[str, int], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "stage_or_field": self.stage_or_field,
            "blocker_bucket": self.blocker_bucket,
            "reason_code": self.reason_code,
            "normalized_reason_pattern": self.normalized_reason_pattern,
            "count": self.count,
            "daily_inflow_rate": round(self.daily_inflow_rate, 6),
            "expected_daily_unlocks": round(self.expected_daily_unlocks, 6),
            "expected_daily_value": round(self.expected_daily_value, 6),
            "samples_with_image": self.samples_with_image,
            "audited_count": self.audited_count,
            "missing_repro": self.missing_repro,
            "missing_holdout": self.missing_holdout,
            "ai_attempted_count": self.ai_attempted_count,
            "total_estimated_cost_units": round(self.total_estimated_cost_units, 6),
            "top_ai_rejected_reasons": [
                {"reason": reason, "count": cnt}
                for reason, cnt in self.top_ai_rejected_reasons
            ],
        }


@dataclass(frozen=True)
class RankSummary:
    """Complete output of a ranking run."""

    window: str
    window_days: float
    mode: str | None
    reference_time: datetime
    total_events: int
    bucket_counts: Mapping[str, int]
    total_expected_daily_unlocks: float
    total_expected_daily_value: float
    rankings: tuple[RankedBlocker, ...]
    perf_submitted: int = 0
    perf_held: int = 0
    total_ai_attempted: int = 0
    total_estimated_cost_units: float = 0.0
    sort_by: str = "roi"

    def to_dict(self) -> dict[str, Any]:
        return {
            "window": self.window,
            "window_days": round(self.window_days, 6),
            "mode": self.mode,
            "sort_by": self.sort_by,
            "reference_time": self.reference_time.isoformat(),
            "total_events": self.total_events,
            "bucket_counts": dict(self.bucket_counts),
            "total_expected_daily_unlocks": round(self.total_expected_daily_unlocks, 6),
            "total_expected_daily_value": round(self.total_expected_daily_value, 6),
            "total_ai_attempted": self.total_ai_attempted,
            "total_estimated_cost_units": round(self.total_estimated_cost_units, 6),
            "perf_submitted": self.perf_submitted,
            "perf_held": self.perf_held,
            "rankings": [item.to_dict() for item in self.rankings],
        }
