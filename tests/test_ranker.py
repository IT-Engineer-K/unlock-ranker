"""Unit tests for unlock_ranker core ranking, normalization, and CLI."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from unlock_ranker.cli import main as cli_main
from unlock_ranker.models import (
    FieldBlocker,
    HeldEvent,
    LabelRecord,
    PerformanceRecord,
    RateConfig,
    RateSpec,
    SampleRecord,
)
from unlock_ranker.ranker import normalize_reason_pattern, rank_blockers


class TestNormalizeReasonPattern(unittest.TestCase):
    def test_scrubs_pii_and_raw_values(self) -> None:
        raw = (
            "Expected 'Sample Merchant' on 2026-03-14 at 14:30:00 "
            "for user@example.org amount $1,250.50 ref INV-987654321"
        )
        normalized = normalize_reason_pattern(raw)
        self.assertNotIn("Sample Merchant", normalized)
        self.assertNotIn("2026-03-14", normalized)
        self.assertNotIn("14:30:00", normalized)
        self.assertNotIn("user@example.org", normalized)
        self.assertNotIn("1,250.50", normalized)
        self.assertNotIn("INV-987654321", normalized)
        self.assertIn("<STR>", normalized)
        self.assertIn("<DATE>", normalized)
        self.assertIn("<TIME>", normalized)
        self.assertIn("<EMAIL>", normalized)
        self.assertIn("<NUM>", normalized)
        self.assertIn("<ID>", normalized)

    def test_scrubs_jp_quotes_and_empty(self) -> None:
        self.assertEqual(normalize_reason_pattern(""), "<NONE>")
        self.assertEqual(normalize_reason_pattern("   "), "<NONE>")
        norm = normalize_reason_pattern("Value 「Alpha Corp」 != 4200")
        self.assertEqual(norm, "Value <STR> != <NUM>")


class TestRankBlockers(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 3, 20, 12, 0, 0, tzinfo=timezone.utc)
        self.rates = RateConfig(
            kinds={
                "form_high": RateSpec(expected_units=50.0, unit_rate=1.0),
                "form_low": RateSpec(expected_units=5.0, unit_rate=1.0),
            },
            default=RateSpec(expected_units=10.0, unit_rate=0.5),
        )

    def _event(
        self,
        event_id: str,
        hours_ago: float,
        *,
        kind: str = "form_low",
        mode: str = "autosubmit",
        stage: str = "fields",
        blockers: tuple[FieldBlocker, ...] = (),
        stage_reason_code: str = "",
        stage_reason: str = "",
        sample_id: str | None = None,
    ) -> HeldEvent:
        return HeldEvent(
            event_id=event_id,
            timestamp=self.now - timedelta(hours=hours_ago),
            kind=kind,
            mode=mode,
            stage=stage,
            field_blockers=blockers,
            stage_reason_code=stage_reason_code,
            stage_reason=stage_reason,
            sample_id=sample_id,
        )

    def test_window_filtering(self) -> None:
        blk = (FieldBlocker(field="date", reason_code="invalid_format", reason="bad 2026-01-01"),)
        events = [
            self._event("e1", hours_ago=2, blockers=blk),
            self._event("e2", hours_ago=30, blockers=blk),
            self._event("e3", hours_ago=100, blockers=blk),
            self._event("e4", hours_ago=200, blockers=blk),
        ]

        s24 = rank_blockers(events, rates=self.rates, window="24h", now=self.now)
        s72 = rank_blockers(events, rates=self.rates, window="72h", now=self.now)
        s7d = rank_blockers(events, rates=self.rates, window="7d", now=self.now)
        sall = rank_blockers(events, rates=self.rates, window="all", now=self.now)

        self.assertEqual(s24.total_events, 1)
        self.assertEqual(s72.total_events, 2)
        self.assertEqual(s7d.total_events, 3)
        self.assertEqual(sall.total_events, 4)

        with self.assertRaises(ValueError):
            rank_blockers(events, window="30d", now=self.now)

    def test_mode_filtering(self) -> None:
        blk = (FieldBlocker(field="total", reason_code="mismatch", reason="diff 10"),)
        events = [
            self._event("e1", hours_ago=1, mode="autosubmit", blockers=blk),
            self._event("e2", hours_ago=2, mode="trial", blockers=blk),
            self._event("e3", hours_ago=3, mode="shadow_v2", blockers=blk),
        ]

        auto = rank_blockers(events, mode="autosubmit", window="24h", now=self.now)
        trial = rank_blockers(events, mode="trial", window="24h", now=self.now)
        custom = rank_blockers(events, mode="shadow_v2", window="24h", now=self.now)
        unfiltered = rank_blockers(events, mode=None, window="24h", now=self.now)

        self.assertEqual(auto.total_events, 1)
        self.assertEqual(trial.total_events, 1)
        self.assertEqual(custom.total_events, 1)
        self.assertEqual(unfiltered.total_events, 3)

    def test_blocker_bucket_separation_and_post_stage_only(self) -> None:
        events = [
            # 0 field blockers -> post-stage only (items stage hold)
            self._event(
                "e-stage-1",
                hours_ago=1,
                kind="form_high",
                stage="items",
                blockers=(),
                stage_reason_code="items_sum_mismatch",
                stage_reason="Sum of 4 items (800) != 850",
            ),
            self._event(
                "e-stage-2",
                hours_ago=2,
                kind="form_high",
                stage="items",
                blockers=(),
                stage_reason_code="items_sum_mismatch",
                stage_reason="Sum of 2 items (300) != 320",
            ),
            # 1 field blocker -> single_field
            self._event(
                "e-single",
                hours_ago=3,
                kind="form_low",
                blockers=(FieldBlocker(field="tax", reason_code="missing", reason="empty"),),
            ),
            # 2+ field blockers -> multi_blocker (counted but excluded from rankings)
            self._event(
                "e-multi",
                hours_ago=4,
                kind="form_high",
                blockers=(
                    FieldBlocker(field="date", reason_code="missing"),
                    FieldBlocker(field="total", reason_code="missing"),
                ),
            ),
        ]

        summary = rank_blockers(events, rates=self.rates, window="24h", now=self.now)
        self.assertEqual(summary.bucket_counts, {"0": 2, "1": 1, "2+": 1})
        self.assertEqual(len(summary.rankings), 2)

        top = summary.rankings[0]
        self.assertEqual(top.blocker_bucket, "post_stage_only")
        self.assertEqual(top.stage_or_field, "stage:items")
        self.assertEqual(top.reason_code, "items_sum_mismatch")
        self.assertEqual(top.normalized_reason_pattern, "Sum of <NUM> items (<NUM>) != <NUM>")
        self.assertEqual(top.count, 2)

    def test_roi_ranking_order(self) -> None:
        # form_high has value_per_unlock = 50.0; 1 event/day => 50.0/day
        # form_low has value_per_unlock = 5.0; 4 events/day => 20.0/day
        high_ev = self._event(
            "h1",
            hours_ago=1,
            kind="form_high",
            blockers=(FieldBlocker(field="issuer", reason_code="low_conf", reason="score 0.41"),),
        )
        low_evs = [
            self._event(
                f"l{i}",
                hours_ago=i + 1,
                kind="form_low",
                blockers=(FieldBlocker(field="total", reason_code="missing", reason="none"),),
            )
            for i in range(4)
        ]

        summary = rank_blockers([*low_evs, high_ev], rates=self.rates, window="24h", now=self.now)
        self.assertEqual(len(summary.rankings), 2)
        self.assertEqual(summary.rankings[0].kind, "form_high")
        self.assertAlmostEqual(summary.rankings[0].expected_daily_value, 50.0)
        self.assertEqual(summary.rankings[1].kind, "form_low")
        self.assertAlmostEqual(summary.rankings[1].expected_daily_value, 20.0)

    def test_missing_evidence_counts(self) -> None:
        blk = (FieldBlocker(field="date", reason_code="ambiguous", reason="year 2026"),)
        events = [
            self._event("e1", hours_ago=1, blockers=blk, sample_id="s1"),
            self._event("e2", hours_ago=2, blockers=blk, sample_id="s2"),
            self._event("e3", hours_ago=3, blockers=blk, sample_id="s3"),
            self._event("e4", hours_ago=4, blockers=blk, sample_id="s4"),
        ]
        samples = [
            SampleRecord(sample_id="s1", has_image=True),
            SampleRecord(sample_id="s2", image_path="/local/s2.png"),
            SampleRecord(sample_id="s3", has_image=False),
        ]
        labels = [
            LabelRecord(sample_id="s1", audited=True, split="repro"),
            LabelRecord(sample_id="s2", audited=True, split="repro"),
            LabelRecord(sample_id="s3", audited=True, split="holdout"),
        ]

        summary = rank_blockers(
            events,
            rates=self.rates,
            samples=samples,
            labels=labels,
            window="24h",
            now=self.now,
        )
        row = summary.rankings[0]
        self.assertEqual(row.samples_with_image, 2)
        self.assertEqual(row.audited_count, 3)
        self.assertEqual(row.missing_repro, 1)    # default target 3 - 2 = 1
        self.assertEqual(row.missing_holdout, 4)  # default target 5 - 1 = 4

    def test_cli_json_and_table_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            events_path = tmp / "events.jsonl"
            samples_path = tmp / "samples.json"
            labels_path = tmp / "labels.jsonl"
            perf_path = tmp / "perf.jsonl"
            rates_path = tmp / "rates.json"

            events_lines = [
                json.dumps(
                    {
                        "event_id": "ev-1",
                        "timestamp": "2026-03-20T10:00:00Z",
                        "kind": "form_a",
                        "mode": "autosubmit",
                        "stage": "fields",
                        "sample_id": "smp-1",
                        "field_blockers": [
                            {
                                "field": "total",
                                "reason_code": "sum_mismatch",
                                "reason": "Expected '1200' got 1150",
                            }
                        ],
                    }
                ),
                json.dumps(
                    {
                        "event_id": "ev-2",
                        "timestamp": "2026-03-20T11:00:00Z",
                        "kind": "form_a",
                        "mode": "autosubmit",
                        "stage": "items",
                        "stage_reason_code": "items_empty",
                        "stage_reason": "0 line items detected",
                        "sample_id": "smp-2",
                        "field_blockers": [],
                    }
                ),
            ]
            events_path.write_text("\n".join(events_lines) + "\n", encoding="utf-8")
            samples_path.write_text(
                json.dumps([{"sample_id": "smp-1", "has_image": True}]),
                encoding="utf-8",
            )
            labels_path.write_text(
                json.dumps({"sample_id": "smp-1", "audited": True, "split": "repro"}) + "\n",
                encoding="utf-8",
            )
            perf_path.write_text(
                json.dumps(
                    {
                        "timestamp": "2026-03-20T11:00:00Z",
                        "kind": "form_a",
                        "mode": "autosubmit",
                        "submitted": 50,
                        "held": 2,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            rates_path.write_text(
                json.dumps({"kinds": {"form_a": {"expected_units": 20.0, "unit_rate": 0.5}}}),
                encoding="utf-8",
            )

            buf_json = io.StringIO()
            with redirect_stdout(buf_json):
                rc = cli_main(
                    [
                        "--events",
                        str(events_path),
                        "--samples",
                        str(samples_path),
                        "--labels",
                        str(labels_path),
                        "--perf",
                        str(perf_path),
                        "--rates",
                        str(rates_path),
                        "--window",
                        "24h",
                        "--mode",
                        "autosubmit",
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf_json.getvalue())
            self.assertEqual(payload["total_events"], 2)
            self.assertEqual(payload["bucket_counts"], {"0": 1, "1": 1, "2+": 0})
            self.assertEqual(payload["perf_submitted"], 50)
            self.assertEqual(payload["perf_held"], 2)
            self.assertEqual(len(payload["rankings"]), 2)
            patterns = {r["normalized_reason_pattern"] for r in payload["rankings"]}
            self.assertIn("Expected <STR> got <NUM>", patterns)
            self.assertIn("<NUM> line items detected", patterns)

            buf_table = io.StringIO()
            with redirect_stdout(buf_table):
                rc_table = cli_main(
                    [
                        "--events",
                        str(events_path),
                        "--rates",
                        str(rates_path),
                        "--window",
                        "24h",
                        "--format",
                        "table",
                    ]
                )
            self.assertEqual(rc_table, 0)
            table_out = buf_table.getvalue()
            self.assertIn("Stage/Field", table_out)
            self.assertIn("stage:items", table_out)
            self.assertIn("Expected <STR> got <NUM>", table_out)

    def test_p1_mode_filtered_ref_now_and_label_fixes(self) -> None:
        blk = (FieldBlocker(field="total", reason_code="mismatch", reason="Can't parse 2026-03-14T10:20:30Z"),)
        # Other mode has much newer event (10 days later)
        events = [
            self._event("old-auto", hours_ago=240, mode="autosubmit", blockers=blk, sample_id="s1"),
            self._event("new-trial", hours_ago=1, mode="trial", blockers=blk, sample_id="s2"),
        ]
        labels = [
            LabelRecord(sample_id="s1", audited=False, split="REPRO"),
            LabelRecord(sample_id="s1", audited=True, split="HOLDOUT"),
        ]
        summary = rank_blockers(events, rates=self.rates, labels=labels, mode="autosubmit", window="24h")
        self.assertEqual(summary.total_events, 1)
        row = summary.rankings[0]
        self.assertEqual(row.normalized_reason_pattern, "Can't parse <DATETIME>")
        self.assertEqual(row.audited_count, 1)
        self.assertEqual(row.missing_repro, 3)
        self.assertEqual(row.missing_holdout, 4)

    def test_p1_loader_robustness(self) -> None:
        from unlock_ranker.loader import load_events, load_labels, load_samples

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            # Single event JSON with "items" list should NOT be unwrapped as wrapper
            single_ev = tmp / "single.json"
            single_ev.write_text(
                json.dumps(
                    {
                        "event_id": "e0",
                        "timestamp": 0,
                        "kind": "receipt",
                        "field_blockers": "total:mismatch",
                        "items": [{"name": "A", "price": 100}],
                    }
                ),
                encoding="utf-8",
            )
            evs = load_events(single_ev)
            self.assertEqual(len(evs), 1)
            self.assertEqual(evs[0].blocker_count, 1)

            # Corrupt NDJSON line skipped, lowercase z parsed
            ndjson = tmp / "events.ndjson"
            ndjson.write_text(
                "{broken\n"
                + json.dumps({"event_id": "e1", "timestamp": "2026-03-20T10:00:00z", "field_blockers": {"field": "date", "reason_code": "missing"}})
                + "\n",
                encoding="utf-8",
            )
            evs2 = load_events(ndjson)
            self.assertEqual(len(evs2), 1)
            self.assertEqual(evs2[0].blocker_count, 1)

            # String "false" parsed as False
            smp = tmp / "samples.json"
            smp.write_text(json.dumps([{"sample_id": "s1", "has_image": "false"}]), encoding="utf-8")
            self.assertFalse(load_samples(smp)[0].has_image)

            lbl = tmp / "labels.json"
            lbl.write_text(json.dumps([{"sample_id": "s1", "audited": "false", "split": "REPRO"}]), encoding="utf-8")
            self.assertFalse(load_labels(lbl)[0].audited)


if __name__ == "__main__":
    unittest.main()
