# unlock-ranker Specification

> **日本語概要**: `unlock-ranker` は、保留イベント（`--events`）・サンプルインデックス（`--samples`）・監査ラベル（`--labels`）・実績ログ（`--perf`）・外部レート設定（`--rates`）を入力として、ブロッカー件数分離（`0` / `1` / `2+`）、PII 非保持の理由パターン正規化、日次アンロック ROI 算出および証跡ギャップ集計をオフライン・読み取り専用・決定的かつ外部依存ゼロ（Python `>=3.10`）で実行するランク付けツールです。詳細は以下の英語仕様（原文）および [日本語 README](../README.md) を参照してください。

## 1. Purpose

`unlock-ranker` ranks actionable hold blockers in an automated document-processing pipeline by their expected daily Unlock ROI. It is completely domain-agnostic: document kinds, expected units per document, and unit rates are provided externally at runtime.

## 2. Non-Functional Requirements

- **Python version**: `>=3.10`, typed (`py.typed` included).
- **Zero runtime dependencies**: Standard library only.
- **Read-only**: Never creates, modifies, or deletes input data files.
- **Deterministic & offline**: No network calls, deterministic tie-breaking, and deterministic windowing (using `--now` or the latest event timestamp when `--now` is omitted).
- **Fast**: Executes in under 5 seconds for standard operational logs.
- **Sanitized outputs**: Reason strings are normalized to remove raw values, numbers, quoted text, dates, emails, and ID-like tokens before aggregation and display.

## 3. Input Data Contracts

All log inputs accept either JSONL (one JSON object per line) or JSON (a list of objects, or an object wrapping a list under `events`, `samples`, `labels`, `records`, or `items`). A directory path may also be passed; all `.json` and `.jsonl` files inside are read in sorted filename order.

### 3.1 Held Events (`--events`)

```json
{
  "event_id": "evt-001",
  "timestamp": "2026-03-15T10:00:00Z",
  "kind": "form_a",
  "mode": "autosubmit",
  "stage": "fields",
  "sample_id": "smp-001",
  "ai_attempted": true,
  "ai_rejected_reason": "Corroboration mismatch",
  "estimated_cost_units": 1.0,
  "field_blockers": [
    {
      "field": "total_amount",
      "reason_code": "sum_mismatch",
      "reason": "Expected '1250' but parsed 1200"
    }
  ]
}
```

Optional AI trial fields (`ai_attempted`, `ai_rejected_reason`, `estimated_cost_units`) may be supplied at the top level or under an `ai` mapping; `ai_rejected_reason` is scrubbed with `normalize_reason_pattern()` before aggregation.

When all base fields pass and the document is held at a post-stage check (e.g., `items` validation), `field_blockers` is empty (`[]`) and the stage hold is described via `stage`, `stage_reason_code` (or `reason_code`), and `stage_reason` (or `reason`):

```json
{
  "event_id": "evt-002",
  "timestamp": "2026-03-15T10:05:00Z",
  "kind": "form_a",
  "mode": "autosubmit",
  "stage": "items",
  "stage_reason_code": "line_item_sum_mismatch",
  "stage_reason": "Sum of 3 items (900) != total 950",
  "sample_id": "smp-002",
  "field_blockers": []
}
```

### 3.2 Sample Index (`--samples`)

```json
{"sample_id": "smp-001", "kind": "form_a", "has_image": true}
```

If `image_path` is non-empty, `has_image` is treated as `true`.

### 3.3 Audit Labels (`--labels`)

```json
{"sample_id": "smp-001", "audited": true, "split": "repro", "verdict": "confirmed"}
```

Supported `split` values include `"repro"` and `"holdout"` (case-insensitive).

### 3.4 Performance Logs (`--perf`, optional)

```json
{"timestamp": "2026-03-15T10:00:00Z", "kind": "form_a", "mode": "autosubmit", "submitted": 42, "held": 8}
```

### 3.5 Rate Config (`--rates`)

```json
{
  "default": {"expected_units": 1.0, "unit_rate": 1.0},
  "kinds": {
    "form_a": {"expected_units": 20.0, "unit_rate": 0.5}
  }
}
```

## 4. Ranking Semantics

1. **Filtering**:
   - Mode filter: if `--mode` is set, retain only events matching `event.mode == mode`.
   - Window filter: retain events within `[now - window, now]` for `24h` (1 day), `72h` (3 days), `7d` (7 days), or all events for `all`.
2. **Blocker-Count Separation**:
   - `0`: `len(field_blockers) == 0` -> bucket `"0"`, ranked as `post_stage_only` using `stage`, `stage_reason_code`, and normalized `stage_reason`.
   - `1`: `len(field_blockers) == 1` -> bucket `"1"`, ranked as `single_field` using `field`, `reason_code`, and normalized `reason`.
   - `2+`: `len(field_blockers) >= 2` -> bucket `"2+"`, counted in summary totals but excluded from single-fix ROI ranking.
3. **Grouping Key**:
   - `(kind, stage_or_field, reason_code, normalized_reason_pattern)`
4. **ROI Metrics**:
   - `daily_inflow_rate = count / window_days`
   - `expected_daily_unlocks = daily_inflow_rate`
   - `expected_daily_value = expected_daily_unlocks * expected_units * unit_rate`
5. **Evidence Metrics** (computed over unique sample IDs in each group):
   - `samples_with_image`: unique samples with an available image.
   - `audited_count`: unique samples with an audited label.
   - `missing_repro = max(0, repro_target - repro_count)` (default `repro_target = 3`).
   - `missing_holdout = max(0, holdout_target - holdout_count)` (default `holdout_target = 5`).
6. **Ordering**:
   - Descending by `expected_daily_value`, then `expected_daily_unlocks`, then `count`, then ascending by `(kind, stage_or_field, reason_code, normalized_reason_pattern)`.
