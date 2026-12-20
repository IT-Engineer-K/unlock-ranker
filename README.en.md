# unlock-ranker

`unlock-ranker` is a zero-dependency, read-only Python CLI and library that ranks document-processing hold blockers by expected daily Unlock ROI.

- [日本語 README](./README.md)
- [Requirements Specification](./docs/REQUIREMENTS.md)
- [License](./LICENSE)

It aggregates held-event logs, sample indexes, performance logs, and audit label files to answer a single operational question: **which single blocker or post-stage hold, if resolved, unlocks the highest daily value?**

## Key Features

- **Zero runtime dependencies**: Python `>=3.10` standard library only.
- **Read-only & deterministic**: Never mutates inputs, makes no network calls, and runs in under a second on typical log volumes.
- **Blocker-count separation**:
  - `0` field blockers (`post_stage_only`): all base fields passed, held at a post-stage check (for example `items` or `summary` validation).
  - `1` field blocker (`single_field`): exactly one base field blocked submission.
  - `2+` field blockers (`multi_blocker`): counted separately so multi-blocker holds do not inflate single-fix ROI estimates.
- **PII-free pattern normalization**: Raw quoted values, numbers, dates, emails, and ID tokens are scrubbed into placeholders (`<STR>`, `<NUM>`, `<DATE>`, `<EMAIL>`, `<ID>`) before grouping.
- **Config-driven ROI**: Document kinds, expected units, and unit rates are supplied externally via a JSON config file or `RateConfig` object—never hardcoded.
- **Evidence gap tracking**: Reports `samples_with_image`, `audited_count`, `missing_repro` (default target `3`), and `missing_holdout` (default target `5`) per blocker group.

## Installation

```bash
pip install -e .
```

Or run directly from source without installing:

```bash
PYTHONPATH=src python -m unlock_ranker.cli --help
```

## Quick Start

Create a rates config file (example `rates.json`):

```json
{
  "default": { "expected_units": 10.0, "unit_rate": 0.5 },
  "kinds": {
    "form_a": { "expected_units": 20.0, "unit_rate": 0.5 },
    "form_b": { "expected_units": 12.0, "unit_rate": 0.25 }
  }
}
```

Run the CLI:

```bash
unlock-ranker \
  --events path/to/events.jsonl \
  --samples path/to/samples.jsonl \
  --labels path/to/labels.jsonl \
  --rates path/to/rates.json \
  --window 7d \
  --mode autosubmit \
  --format table
```

For machine-readable output:

```bash
unlock-ranker --events path/to/events.jsonl --rates path/to/rates.json --window 24h --format json
```

## CLI Options

| Flag | Description | Default |
| --- | --- | --- |
| `--events` | Path to held-event JSON/JSONL file or directory (required) | — |
| `--samples` | Path to sample index JSON/JSONL file or directory | None |
| `--labels` | Path to audit label JSON/JSONL file or directory | None |
| `--perf` | Path to performance log JSON/JSONL file or directory | None |
| `--rates` | Path to rate config JSON file | Neutral `1.0 * 1.0` |
| `--window` | Time window: `24h`, `72h`, `7d`, `all` | `7d` |
| `--mode` | Filter by execution mode (e.g. `autosubmit`, `trial`, or custom) | All modes |
| `--now` | Optional ISO-8601 UTC reference timestamp (defaults to latest event timestamp) | Latest event |
| `--repro-target` | Target reproduction sample count per blocker | `3` |
| `--holdout-target` | Target holdout sample count per blocker | `5` |
| `--format` | Output format: `table` or `json` | `table` |
| `--sort-by` | Ranking order: `roi`, `ai-cost`, or `ai-attempts` | `roi` |
| `--ai-only` | Include only events with AI attempt/cost metadata | `false` |
| `--emit-targets` | Write `targeted-sampler` `capture_targets.json` to `PATH` (or `-` for stdout) | None |
| `--targets-top` | Max top blockers to emit with `--emit-targets` | All |

## Testing

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

See [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) for the full data contract and specification.
