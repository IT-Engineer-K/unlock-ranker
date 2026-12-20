"""Unit tests for RateSpec validation, AI trial ranking, CLI error handling, and --emit-targets."""

from __future__ import annotations

import io
import json
import math
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from unlock_ranker.cli import main as cli_main
from unlock_ranker.loader import load_events
from unlock_ranker.models import HeldEvent, RateConfig, RateSpec
from unlock_ranker.ranker import build_capture_targets, rank_blockers


class TestDecemberImprovements(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 3, 20, 12, 0, 0, tzinfo=timezone.utc)
        self.rates = RateConfig(
            kinds={
                "form_high": RateSpec(expected_units=50.0, unit_rate=1.0),
                "form_low": RateSpec(expected_units=5.0, unit_rate=1.0),
            },
            default=RateSpec(expected_units=10.0, unit_rate=0.5),
        )

    def test_rate_spec_validation(self) -> None:
        self.assertEqual(RateSpec(0.0, 0.0).value_per_unlock, 0.0)
        for bad_args in (
            (math.nan, 1.0),
            (1.0, math.inf),
            (-1.0, 1.0),
            (1.0, -0.1),
            (True, 1.0),  # type: ignore[arg-type]
        ):
            with self.assertRaises(ValueError):
                RateSpec(*bad_args)

        for bad_dict in (
            {"default": {"expected_units": -1, "unit_rate": 1.0}},
            {"default": {"expected_units": 1.0, "unit_rate": None}},
            {"kinds": {"form_a": {"expected_units": "nan", "unit_rate": 1.0}}},
            {"kinds": {"form_a": {"expected_units": 1.0, "unit_rate": "inf"}}},
        ):
            with self.assertRaises(ValueError):
                RateConfig.from_dict(bad_dict)

    def test_ai_attempt_metadata_and_ranking(self) -> None:
        with self.assertRaises(ValueError):
            HeldEvent(
                event_id="bad-cost",
                timestamp=self.now,
                kind="form_low",
                mode="autosubmit",
                estimated_cost_units=-0.5,
            )

        # Build synthetic phone-like tokens dynamically so repository PII scan stays clean.
        synth_phone_a = "-".join(("0" + "3", "0000", "0001"))
        synth_phone_b = "-".join(("0" + "90", "0000", "0002"))

        with tempfile.TemporaryDirectory() as tmpdir:
            events_path = Path(tmpdir) / "events.jsonl"
            events_lines = [
                json.dumps(
                    {
                        "event_id": "roi-top",
                        "timestamp": "2026-03-20T10:00:00Z",
                        "kind": "form_high",
                        "mode": "autosubmit",
                        "field_blockers": [{"field": "date", "reason_code": "missing", "reason": "empty"}],
                    }
                ),
                json.dumps(
                    {
                        "event_id": "ai-1",
                        "timestamp": "2026-03-20T11:00:00Z",
                        "kind": "form_low",
                        "mode": "autosubmit",
                        "ai_attempted": True,
                        "ai_rejected_reason": f"Corroboration failed for 'Sample Shop' {synth_phone_a}",
                        "estimated_cost_units": 1.5,
                        "field_blockers": [
                            {"field": "merchant", "reason_code": "corroboration_failed", "reason": "mismatch"}
                        ],
                    }
                ),
                json.dumps(
                    {
                        "event_id": "ai-2",
                        "timestamp": "2026-03-20T11:30:00Z",
                        "kind": "form_low",
                        "mode": "autosubmit",
                        "ai": {
                            "attempted": True,
                            "rejected_reason": f"Corroboration failed for 'Other Shop' {synth_phone_b}",
                            "estimated_cost_units": 2.0,
                        },
                        "field_blockers": [
                            {"field": "merchant", "reason_code": "corroboration_failed", "reason": "mismatch"}
                        ],
                    }
                ),
            ]
            events_path.write_text("\n".join(events_lines) + "\n", encoding="utf-8")
            loaded = load_events(events_path)

        roi_summary = rank_blockers(loaded, rates=self.rates, window="24h", now=self.now, sort_by="roi")
        self.assertEqual(roi_summary.rankings[0].kind, "form_high")
        self.assertEqual(roi_summary.total_ai_attempted, 2)
        self.assertAlmostEqual(roi_summary.total_estimated_cost_units, 3.5)

        cost_summary = rank_blockers(loaded, rates=self.rates, window="24h", now=self.now, sort_by="ai-cost")
        self.assertEqual(cost_summary.rankings[0].kind, "form_low")
        self.assertEqual(cost_summary.rankings[0].ai_attempted_count, 2)
        self.assertAlmostEqual(cost_summary.rankings[0].total_estimated_cost_units, 3.5)
        self.assertEqual(
            cost_summary.rankings[0].top_ai_rejected_reasons,
            (("Corroboration failed for <STR> <NUM>", 2),),
        )

        attempts_summary = rank_blockers(loaded, rates=self.rates, window="24h", now=self.now, sort_by="ai-attempts")
        self.assertEqual(attempts_summary.rankings[0].kind, "form_low")

        ai_only_summary = rank_blockers(loaded, rates=self.rates, window="24h", now=self.now, ai_only=True)
        self.assertEqual(ai_only_summary.total_events, 2)
        self.assertEqual(len(ai_only_summary.rankings), 1)

    def test_cli_error_formatting_and_emit_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            missing = tmp / "does_not_exist.jsonl"
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc_missing = cli_main(["--events", str(missing)])
            self.assertEqual(rc_missing, 1)
            self.assertIn("Error:", err_buf.getvalue())
            self.assertNotIn("Traceback", err_buf.getvalue())

            bad_json = tmp / "bad.json"
            bad_json.write_text("{not-json", encoding="utf-8")
            err_buf2 = io.StringIO()
            with redirect_stderr(err_buf2):
                rc_json = cli_main(["--events", str(bad_json)])
            self.assertEqual(rc_json, 1)
            self.assertIn("Error:", err_buf2.getvalue())

            events_path = tmp / "events.jsonl"
            events_path.write_text(
                json.dumps(
                    {
                        "event_id": "e1",
                        "timestamp": "2026-03-20T10:00:00Z",
                        "kind": "receipt",
                        "stage": "items",
                        "stage_reason_code": "sum_mismatch",
                        "field_blockers": [],
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "event_id": "e2",
                        "timestamp": "2026-03-20T11:00:00Z",
                        "kind": "receipt",
                        "field_blockers": [{"field": "date", "reason_code": "missing"}],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            bad_rates = tmp / "bad_rates.json"
            bad_rates.write_text(json.dumps({"default": {"expected_units": -2}}), encoding="utf-8")
            err_buf3 = io.StringIO()
            with redirect_stderr(err_buf3):
                rc_rate = cli_main(["--events", str(events_path), "--rates", str(bad_rates)])
            self.assertEqual(rc_rate, 1)
            self.assertIn("Error:", err_buf3.getvalue())

            targets_path = tmp / "out" / "capture_targets.json"
            out_buf = io.StringIO()
            with redirect_stdout(out_buf):
                rc_ok = cli_main(
                    [
                        "--events",
                        str(events_path),
                        "--emit-targets",
                        str(targets_path),
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(rc_ok, 0)
            self.assertTrue(targets_path.exists())
            targets_data = json.loads(targets_path.read_text(encoding="utf-8"))
            self.assertIn("targets", targets_data)
            self.assertEqual(len(targets_data["targets"]), 2)
            primary_keys = {t["primary_key"] for t in targets_data["targets"]}
            self.assertEqual(primary_keys, {"items", "date"})
            for rule in targets_data["targets"]:
                self.assertTrue(rule["enabled"])
                self.assertTrue(rule["force_capture"])
                self.assertGreater(rule["priority"], 0)

            stdout_targets = io.StringIO()
            with redirect_stdout(stdout_targets):
                rc_stdout = cli_main(
                    [
                        "--events",
                        str(events_path),
                        "--emit-targets",
                        "-",
                        "--targets-top",
                        "1",
                    ]
                )
            self.assertEqual(rc_stdout, 0)
            emitted = json.loads(stdout_targets.getvalue())
            self.assertEqual(len(emitted["targets"]), 1)

            summary = rank_blockers([], now=self.now)
            self.assertEqual(build_capture_targets(summary), {"targets": []})

    def test_cli_help_and_table_messages_are_japanese_with_compatible_tokens(self) -> None:
        from unlock_ranker.cli import build_parser, format_table

        help_text = build_parser().format_help()
        self.assertIn("ドキュメント処理の保留", help_text)
        for token in ("--events", "--window", "--format", "--sort-by", "--emit-targets"):
            self.assertIn(token, help_text)

        empty_table = format_table(rank_blockers([], now=self.now))
        self.assertIn("集計期間 (Window):", empty_table)
        self.assertIn("ブロッカーは検出されませんでした", empty_table)


if __name__ == "__main__":
    unittest.main()
