"""Command-line interface for unlock-ranker."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from unlock_ranker.loader import (
    load_events,
    load_labels,
    load_perf,
    load_rates,
    load_samples,
)
from unlock_ranker.models import RankSummary, RateConfig
from unlock_ranker.ranker import SUPPORTED_SORT_KEYS, build_capture_targets, rank_blockers


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="unlock-ranker",
        description="Rank actionable document-processing hold blockers by expected daily Unlock ROI.",
    )
    parser.add_argument(
        "--events",
        required=True,
        help="Path to held-event JSON/JSONL file or directory.",
    )
    parser.add_argument(
        "--samples",
        default=None,
        help="Optional path to sample index JSON/JSONL file or directory.",
    )
    parser.add_argument(
        "--labels",
        default=None,
        help="Optional path to audit label JSON/JSONL file or directory.",
    )
    parser.add_argument(
        "--perf",
        default=None,
        help="Optional path to performance log JSON/JSONL file or directory.",
    )
    parser.add_argument(
        "--rates",
        default=None,
        help="Optional path to JSON rate config file.",
    )
    parser.add_argument(
        "--window",
        default="7d",
        choices=("24h", "72h", "7d", "all"),
        help="Time window for aggregation (default: 7d).",
    )
    parser.add_argument(
        "--mode",
        default=None,
        help="Optional mode filter (e.g. autosubmit, trial, or custom).",
    )
    parser.add_argument(
        "--now",
        default=None,
        help="Optional ISO-8601 UTC reference timestamp (defaults to latest event timestamp).",
    )
    parser.add_argument(
        "--repro-target",
        type=int,
        default=3,
        help="Target reproduction sample count per blocker (default: 3).",
    )
    parser.add_argument(
        "--holdout-target",
        type=int,
        default=5,
        help="Target holdout sample count per blocker (default: 5).",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        default="table",
        choices=("table", "json"),
        help="Output format: table or json (default: table).",
    )
    parser.add_argument(
        "--sort-by",
        default="roi",
        choices=SUPPORTED_SORT_KEYS,
        help="Ranking order: roi, ai-cost, or ai-attempts (default: roi).",
    )
    parser.add_argument(
        "--ai-only",
        action="store_true",
        help="Filter to held events where AI was attempted or incurred estimated cost.",
    )
    parser.add_argument(
        "--emit-targets",
        default=None,
        help="Write targeted-sampler capture_targets.json to PATH (or '-' for stdout).",
    )
    parser.add_argument(
        "--targets-top",
        type=int,
        default=None,
        help="Optional max number of top blockers to include in --emit-targets.",
    )
    return parser


def format_json(summary: RankSummary) -> str:
    """Serialize RankSummary to deterministic formatted JSON."""
    return json.dumps(summary.to_dict(), indent=2, ensure_ascii=False)


def format_table(summary: RankSummary) -> str:
    """Render RankSummary as an aligned plain-text table."""
    lines: list[str] = [
        (
            f"Window: {summary.window} ({summary.window_days:.2f}d) | "
            f"Mode: {summary.mode or 'all'} | "
            f"Events: {summary.total_events} "
            f"(0-field={summary.bucket_counts['0']}, "
            f"1-field={summary.bucket_counts['1']}, "
            f"2+-field={summary.bucket_counts['2+']})"
        ),
        (
            f"Total Expected Daily Unlocks: {summary.total_expected_daily_unlocks:.2f} | "
            f"Total Expected Daily Value: {summary.total_expected_daily_value:.2f}"
        ),
    ]
    if summary.perf_submitted or summary.perf_held:
        lines.append(
            f"Perf Log Totals: submitted={summary.perf_submitted}, held={summary.perf_held}"
        )
    if summary.total_ai_attempted or summary.total_estimated_cost_units > 0:
        lines.append(
            f"AI Totals: attempted={summary.total_ai_attempted}, "
            f"estimated_cost_units={summary.total_estimated_cost_units:.2f}"
        )

    if not summary.rankings:
        lines.append("")
        lines.append("No actionable (0-field or 1-field) blockers found.")
        return "\n".join(lines)

    headers = [
        "Rank",
        "Kind",
        "Stage/Field",
        "Bucket",
        "Reason Code",
        "Count",
        "Daily Unlocks",
        "Daily Value",
        "AIAtt",
        "AICost",
        "Img",
        "Aud",
        "MissRepro",
        "MissHold",
        "Pattern",
    ]
    rows: list[list[str]] = []
    for idx, item in enumerate(summary.rankings, start=1):
        rows.append(
            [
                str(idx),
                item.kind,
                item.stage_or_field,
                item.blocker_bucket,
                item.reason_code,
                str(item.count),
                f"{item.expected_daily_unlocks:.2f}",
                f"{item.expected_daily_value:.2f}",
                str(item.ai_attempted_count),
                f"{item.total_estimated_cost_units:.2f}",
                str(item.samples_with_image),
                str(item.audited_count),
                str(item.missing_repro),
                str(item.missing_holdout),
                item.normalized_reason_pattern,
            ]
        )

    widths = [len(h) for h in headers]
    for row in rows:
        for col_idx, cell in enumerate(row):
            widths[col_idx] = max(widths[col_idx], len(cell))

    def _fmt_row(values: Sequence[str]) -> str:
        return " | ".join(val.ljust(widths[i]) for i, val in enumerate(values))

    lines.append("")
    lines.append(_fmt_row(headers))
    lines.append("-+-".join("-" * w for w in widths))
    for row in rows:
        lines.append(_fmt_row(row))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        events = load_events(args.events)
        samples = load_samples(args.samples) if args.samples else None
        labels = load_labels(args.labels) if args.labels else None
        perf = load_perf(args.perf) if args.perf else None
        rates = load_rates(args.rates) if args.rates else RateConfig()

        summary = rank_blockers(
            events,
            rates=rates,
            samples=samples,
            labels=labels,
            perf=perf,
            window=args.window,
            mode=args.mode,
            now=args.now,
            repro_target=args.repro_target,
            holdout_target=args.holdout_target,
            sort_by=args.sort_by,
            ai_only=args.ai_only,
        )

        if args.emit_targets is not None:
            targets_payload = build_capture_targets(summary, top_n=args.targets_top)
            targets_text = json.dumps(targets_payload, indent=2, ensure_ascii=False)
            if args.emit_targets == "-":
                print(targets_text)
                return 0
            target_path = Path(args.emit_targets)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(targets_text + "\n", encoding="utf-8")
    except (FileNotFoundError, json.JSONDecodeError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.output_format == "json":
        print(format_json(summary))
    else:
        print(format_table(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
