"""Core blocker aggregation, normalization, and Unlock ROI ranking."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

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
_URL_RE = re.compile(r"\b(?:https?|s3)://[^\s'\"<>]+", re.IGNORECASE)
_QUOTED_RE = re.compile(
    r"""(?:"(?:\\.|[^"\\])*"|(?<!\w)'(?:\\.|[^'\\])*'(?!\w)|「[^」]*」|『[^』]*』)"""
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_ISO_DATETIME_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[Zz]|[+-]\d{2}:?\d{2})?\b"
)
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
    """Scrub raw values, URLs, numbers, dates, emails, and IDs from a reason string."""
    if not reason or not reason.strip():
        return "<NONE>"

    text = reason.strip()
    text = _URL_RE.sub("<URL>", text)
    text = _QUOTED_RE.sub("<STR>", text)
    text = _EMAIL_RE.sub("<EMAIL>", text)
    text = _UUID_RE.sub("<ID>", text)
    text = _ISO_DATETIME_RE.sub("<DATETIME>", text)
    text = _ISO_DATE_RE.sub("<DATE>", text)
    text = _TIME_RE.sub("<TIME>", text)
    text = _PREF_ID_RE.sub("<ID>", text)
    text = _PHONE_LIKE_RE.sub("<NUM>", text)
    text = _NUMBER_RE.sub("<NUM>", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text or "<NONE>"


SUPPORTED_SORT_KEYS = ("roi", "ai-cost", "ai-attempts")


def _resolve_window(
    window: str,
    timestamps: Sequence[datetime],
    ref_now: datetime,
) -> tuple[datetime | None, float]:
    normalized = window.strip().lower()
    if normalized == "all":
        if len(timestamps) >= 2:
            earliest = min(timestamps)
            latest = max(timestamps)
            span_days = (latest - earliest).total_seconds() / 86400.0
            return None, max(1.0, span_days)
        return None, 1.0

    if normalized not in WINDOW_HOURS:
        supported = ", ".join((*WINDOW_HOURS.keys(), "all"))
        raise ValueError(f"Unsupported window '{window}'. Expected one of: {supported}")

    hours = WINDOW_HOURS[normalized]
    cutoff = ref_now - timedelta(hours=hours)
    return cutoff, hours / 24.0


def _normalize_sort_by(sort_by: str) -> str:
    normalized = sort_by.strip().lower().replace("_", "-")
    if normalized not in SUPPORTED_SORT_KEYS:
        supported = ", ".join(SUPPORTED_SORT_KEYS)
        raise ValueError(f"Unsupported sort_by '{sort_by}'. Expected one of: {supported}")
    return normalized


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
    sort_by: str = "roi",
    ai_only: bool = False,
) -> RankSummary:
    """Aggregate held events and rank actionable blockers by expected daily Unlock ROI."""
    if repro_target < 0 or holdout_target < 0:
        raise ValueError("repro_target and holdout_target must be non-negative")
    sort_key = _normalize_sort_by(sort_by)

    rate_config = rates if rates is not None else RateConfig()
    mode_filter = mode.strip() if isinstance(mode, str) and mode.strip() else None

    # Normalize naive datetimes to UTC first, then apply mode filter BEFORE computing ref_now.
    normalized_events = [
        (e, parse_timestamp(e.timestamp)) for e in events
    ]
    mode_filtered_pairs = [
        (e, ts) for e, ts in normalized_events if mode_filter is None or e.mode == mode_filter
    ]

    explicit_now = now is not None
    if explicit_now:
        ref_now = parse_timestamp(now)  # type: ignore[arg-type]
    elif mode_filtered_pairs:
        ref_now = max(ts for _, ts in mode_filtered_pairs)
    elif normalized_events:
        ref_now = max(ts for _, ts in normalized_events)
    else:
        ref_now = datetime.now(timezone.utc)

    # Apply upper bound when --now is explicitly provided, even for window="all".
    bounded_pairs = [
        (e, ts) for e, ts in mode_filtered_pairs if (not explicit_now or ts <= ref_now)
    ]
    cutoff, window_days = _resolve_window(
        window,
        [ts for _, ts in bounded_pairs],
        ref_now,
    )
    filtered_events = [
        e
        for e, ts in bounded_pairs
        if cutoff is None or (cutoff <= ts <= ref_now)
    ]
    if ai_only:
        filtered_events = [
            e
            for e in filtered_events
            if e.ai_attempted or e.estimated_cost_units > 0.0 or bool(e.ai_rejected_reason.strip())
        ]

    # Index samples and labels by sample_id (latest label wins; audited=False excluded from splits).
    sample_has_image: dict[str, bool] = {}
    for s in samples or ():
        sample_has_image[s.sample_id] = sample_has_image.get(s.sample_id, False) or s.image_available

    latest_labels: dict[str, tuple[bool, str]] = {}
    for lbl in labels or ():
        latest_labels[lbl.sample_id] = (bool(lbl.audited), lbl.split.strip().lower())

    audited_samples: set[str] = set()
    repro_samples: set[str] = set()
    holdout_samples: set[str] = set()
    for sid, (is_audited, split_norm) in latest_labels.items():
        if not is_audited:
            continue
        audited_samples.add(sid)
        if split_norm == "repro":
            repro_samples.add(sid)
        elif split_norm == "holdout":
            holdout_samples.add(sid)

    # Optional performance totals in the same mode + window.
    perf_submitted = 0
    perf_held = 0
    for p in perf or ():
        if mode_filter is not None and p.mode != mode_filter:
            continue
        pts = parse_timestamp(p.timestamp)
        if explicit_now and pts > ref_now:
            continue
        if cutoff is not None and not (cutoff <= pts <= ref_now):
            continue
        perf_submitted += p.submitted
        perf_held += p.held

    bucket_counts = {"0": 0, "1": 0, "2+": 0}
    group_counts: dict[BlockerKey, int] = defaultdict(int)
    group_bucket: dict[BlockerKey, str] = {}
    group_sample_ids: dict[BlockerKey, set[str]] = defaultdict(set)
    group_ai_attempted: dict[BlockerKey, int] = defaultdict(int)
    group_ai_cost: dict[BlockerKey, float] = defaultdict(float)
    group_ai_reasons: dict[BlockerKey, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    total_ai_attempted = 0
    total_estimated_cost_units = 0.0

    def _record_group(key: BlockerKey, bucket_label: str, ev: HeldEvent) -> None:
        group_counts[key] += 1
        group_bucket[key] = bucket_label
        group_sample_ids[key].add(ev.sample_id or ev.event_id)
        if ev.ai_attempted:
            group_ai_attempted[key] += 1
        group_ai_cost[key] += ev.estimated_cost_units
        if ev.ai_rejected_reason.strip():
            norm_ai_reason = normalize_reason_pattern(ev.ai_rejected_reason)
            group_ai_reasons[key][norm_ai_reason] += 1

    for ev in filtered_events:
        if ev.ai_attempted:
            total_ai_attempted += 1
        total_estimated_cost_units += ev.estimated_cost_units

        bcount = ev.blocker_count
        if bcount == 0:
            bucket_counts["0"] += 1
            key = BlockerKey(
                kind=ev.kind,
                stage_or_field=f"stage:{ev.stage}",
                reason_code=ev.stage_reason_code or "stage_hold",
                normalized_reason_pattern=normalize_reason_pattern(ev.stage_reason),
                blocker_bucket="post_stage_only",
            )
            _record_group(key, "post_stage_only", ev)
        elif bcount == 1:
            bucket_counts["1"] += 1
            blk = ev.field_blockers[0]
            key = BlockerKey(
                kind=ev.kind,
                stage_or_field=blk.field,
                reason_code=blk.reason_code or "unspecified",
                normalized_reason_pattern=normalize_reason_pattern(blk.reason),
                blocker_bucket="single_field",
            )
            _record_group(key, "single_field", ev)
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
        top_ai_reasons = tuple(
            sorted(group_ai_reasons[key].items(), key=lambda pair: (-pair[1], pair[0]))[:3]
        )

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
                ai_attempted_count=group_ai_attempted[key],
                total_estimated_cost_units=group_ai_cost[key],
                top_ai_rejected_reasons=top_ai_reasons,
            )
        )

    if sort_key == "ai-cost":
        ranked.sort(
            key=lambda r: (
                -r.total_estimated_cost_units,
                -r.ai_attempted_count,
                -r.expected_daily_value,
                -r.count,
                r.kind,
                r.stage_or_field,
                r.reason_code,
                r.normalized_reason_pattern,
            )
        )
    elif sort_key == "ai-attempts":
        ranked.sort(
            key=lambda r: (
                -r.ai_attempted_count,
                -r.total_estimated_cost_units,
                -r.expected_daily_value,
                -r.count,
                r.kind,
                r.stage_or_field,
                r.reason_code,
                r.normalized_reason_pattern,
            )
        )
    else:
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
        total_ai_attempted=total_ai_attempted,
        total_estimated_cost_units=total_estimated_cost_units,
        sort_by=sort_key,
    )


def build_capture_targets(
    summary: RankSummary,
    *,
    top_n: int | None = None,
) -> dict[str, Any]:
    """Build a targeted-sampler capture_targets.json payload from ranked blockers."""
    if top_n is not None and top_n <= 0:
        raise ValueError("top_n must be positive when provided")

    items = summary.rankings[:top_n] if top_n is not None else summary.rankings
    targets: list[dict[str, Any]] = []
    for rank, item in enumerate(items, start=1):
        if item.blocker_bucket == "post_stage_only" and item.stage_or_field.startswith("stage:"):
            primary_key = item.stage_or_field[len("stage:") :]
            single_blocker: bool | None = None
        else:
            primary_key = item.stage_or_field
            single_blocker = True if item.blocker_bucket == "single_field" else None

        needs_evidence = (item.missing_repro > 0) or (item.missing_holdout > 0)
        targets.append(
            {
                "name": f"rank-{rank}:{item.kind}:{primary_key}:{item.reason_code}",
                "kind": item.kind,
                "single_blocker": single_blocker,
                "primary_key": primary_key,
                "reason_code": item.reason_code,
                "bucket_limit": None,
                "force_capture": needs_evidence,
                "priority": max(1, 1000 - (rank - 1) * 10),
                "enabled": True,
            }
        )
    return {"targets": targets}
