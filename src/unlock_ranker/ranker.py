"""Core blocker aggregation, normalization, and Unlock ROI ranking."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Sequence

from unlock_ranker.loader import parse_timestamp
from unlock_ranker.models import (
    BlockerKey,
    HeldEvent,
    LabelRecord,
    PerformanceRecord,
    RankSummary,
    RankedBlocker,
    RateConfig,
    SampleRecord,
)

WINDOW_HOURS: dict[str, float] = {
    "24h": 24.0,
    "72h": 72.0,
    "7d": 168.0,
}

# Precompiled patterns for PII-free reason normalization.
_QUOTED_RE = re.compile(r"""(?:"[^"]*"|'[^']*'|「[^」]*」|『[^』]*』)""")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_ISO_DATE_RE = re.compile(r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b")
_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_PREF_ID_RE = re.compile(r"\b[A-Za-z]{1,4}[-_]?\d{6,}\b")
_PHONE_LIKE_RE = re.compile(r"\b\d{2,4}[-–]\d{2,4}[-–]\d{3,4}\b")
_NUMBER_RE = re.compile(r"(?:[$€£¥])?-?\d[\d,]*(?:\.\d+)?%?")
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_reason_pattern(reason: str) -> str:
    """Scrub raw values, numbers, dates, emails, and IDs from a reason string."""
    if not reason or not reason.strip():
        return "<NONE>"

    text = reason.strip()
    text = _QUOTED_RE.sub("<STR>", text)
    text = _EMAIL_RE.sub("<EMAIL>", text)
    text = _UUID_RE.sub("<ID>", text)
    text = _ISO_DATE_RE.sub("<DATE>", text)
    text = _TIME_RE.sub("<TIME>", text)
    text = _PREF_ID_RE.sub("<ID>", text)
    text = _PHONE_LIKE_RE.sub("<NUM>", text)
    text = _NUMBER_RE.sub("<NUM>", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text or "<NONE>"


def _resolve_window(
    window: str,
    events: Sequence[HeldEvent],
    ref_now: datetime,
) -> tuple[datetime | None, float]:
    normalized = window.strip().lower()
    if normalized == "all":
        if len(events) >= 2:
            earliest = min(e.timestamp for e in events)
            latest = max(e.timestamp for e in events)
            span_days = (latest - earliest).total_seconds() / 86400.0
            return None, max(1.0, span_days)
        return None, 1.0

    if normalized not in WINDOW_HOURS:
        supported = ", ".join((*WINDOW_HOURS.keys(), "all"))
        raise ValueError(f"Unsupported window '{window}'. Expected one of: {supported}")

    hours = WINDOW_HOURS[normalized]
    cutoff = ref_now - timedelta(hours=hours)
    return cutoff, hours / 24.0


def rank_blockers(
    events: Sequence[HeldEvent],
    *,
    rates: RateConfig | None = None,
    samples: Sequence[SampleRecord] | None = None,
    labels: Sequence[LabelRecord] | None = None,
    perf: Sequence[PerformanceRecord] | None = None,
    window: str = "7d",
    mode: str | None = None,
    now: datetime | str | None = None,
    repro_target: int = 3,
    holdout_target: int = 5,
) -> RankSummary:
    """Aggregate held events and rank actionable blockers by expected daily Unlock ROI."""
    if repro_target < 0 or holdout_target < 0:
        raise ValueError("repro_target and holdout_target must be non-negative")

    rate_config = rates if rates is not None else RateConfig()
    mode_filter = mode.strip() if isinstance(mode, str) and mode.strip() else None

    if now is not None:
        ref_now = parse_timestamp(now)
    elif events:
        ref_now = max(e.timestamp for e in events)
    else:
        ref_now = datetime.now(timezone.utc)

    # Apply mode filter first, then window filter.
    mode_filtered = [
        e for e in events if mode_filter is None or e.mode == mode_filter
    ]
    cutoff, window_days = _resolve_window(window, mode_filtered, ref_now)
    filtered_events = [
        e
        for e in mode_filtered
        if cutoff is None or (cutoff <= e.timestamp <= ref_now)
    ]

    # Index samples and labels by sample_id.
    sample_has_image: dict[str, bool] = {}
    for s in samples or ():
        sample_has_image[s.sample_id] = sample_has_image.get(s.sample_id, False) or s.image_available

    audited_samples: set[str] = set()
    repro_samples: set[str] = set()
    holdout_samples: set[str] = set()
    for lbl in labels or ():
        if lbl.audited:
            audited_samples.add(lbl.sample_id)
        if lbl.split == "repro":
            repro_samples.add(lbl.sample_id)
        elif lbl.split == "holdout":
            holdout_samples.add(lbl.sample_id)

    # Optional performance totals in the same mode + window.
    perf_submitted = 0
    perf_held = 0
    for p in perf or ():
        if mode_filter is not None and p.mode != mode_filter:
            continue
        if cutoff is not None and not (cutoff <= p.timestamp <= ref_now):
            continue
        perf_submitted += p.submitted
        perf_held += p.held

    bucket_counts = {"0": 0, "1": 0, "2+": 0}
    group_counts: dict[BlockerKey, int] = defaultdict(int)
    group_bucket: dict[BlockerKey, str] = {}
    group_sample_ids: dict[BlockerKey, set[str]] = defaultdict(set)

    for ev in filtered_events:
        bcount = ev.blocker_count
        if bcount == 0:
            bucket_counts["0"] += 1
            key = BlockerKey(
                kind=ev.kind,
                stage_or_field=f"stage:{ev.stage}",
                reason_code=ev.stage_reason_code or "stage_hold",
                normalized_reason_pattern=normalize_reason_pattern(ev.stage_reason),
            )
            group_counts[key] += 1
            group_bucket[key] = "post_stage_only"
            group_sample_ids[key].add(ev.sample_id or ev.event_id)
        elif bcount == 1:
            bucket_counts["1"] += 1
            blk = ev.field_blockers[0]
            key = BlockerKey(
                kind=ev.kind,
                stage_or_field=blk.field,
                reason_code=blk.reason_code or "unspecified",
                normalized_reason_pattern=normalize_reason_pattern(blk.reason),
            )
            group_counts[key] += 1
            group_bucket[key] = "single_field"
            group_sample_ids[key].add(ev.sample_id or ev.event_id)
        else:
            bucket_counts["2+"] += 1

    ranked: list[RankedBlocker] = []
    for key, count in group_counts.items():
        daily_inflow = count / window_days
        expected_daily_unlocks = daily_inflow
        spec = rate_config.for_kind(key.kind)
        expected_daily_value = expected_daily_unlocks * spec.value_per_unlock

        sids = group_sample_ids[key]
        with_image = sum(1 for sid in sids if sample_has_image.get(sid, False))
        audited = sum(1 for sid in sids if sid in audited_samples)
        repro_cnt = sum(1 for sid in sids if sid in repro_samples)
        holdout_cnt = sum(1 for sid in sids if sid in holdout_samples)

        ranked.append(
            RankedBlocker(
                kind=key.kind,
                stage_or_field=key.stage_or_field,
                blocker_bucket=group_bucket[key],
                reason_code=key.reason_code,
                normalized_reason_pattern=key.normalized_reason_pattern,
                count=count,
                daily_inflow_rate=daily_inflow,
                expected_daily_unlocks=expected_daily_unlocks,
                expected_daily_value=expected_daily_value,
                samples_with_image=with_image,
                audited_count=audited,
                missing_repro=max(0, repro_target - repro_cnt),
                missing_holdout=max(0, holdout_target - holdout_cnt),
            )
        )

    ranked.sort(
        key=lambda r: (
            -r.expected_daily_value,
            -r.expected_daily_unlocks,
            -r.count,
            r.kind,
            r.stage_or_field,
            r.reason_code,
            r.normalized_reason_pattern,
        )
    )

    total_unlocks = sum(r.expected_daily_unlocks for r in ranked)
    total_value = sum(r.expected_daily_value for r in ranked)

    return RankSummary(
        window=window.strip().lower(),
        window_days=window_days,
        mode=mode_filter,
        reference_time=ref_now,
        total_events=len(filtered_events),
        bucket_counts=bucket_counts,
        total_expected_daily_unlocks=total_unlocks,
        total_expected_daily_value=total_value,
        rankings=tuple(ranked),
        perf_submitted=perf_submitted,
        perf_held=perf_held,
    )
