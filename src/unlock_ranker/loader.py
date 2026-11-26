"""Read-only JSON/JSONL loaders for unlock-ranker."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from unlock_ranker.models import (
    FieldBlocker,
    HeldEvent,
    LabelRecord,
    PerformanceRecord,
    RateConfig,
    SampleRecord,
)

_WRAPPER_KEYS = ("events", "samples", "labels", "records", "items", "entries")


def parse_timestamp(value: str | int | float | datetime) -> datetime:
    """Parse an ISO-8601 string or epoch seconds into a UTC-aware datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)

    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iter_input_files(path_or_paths: Path | str | Iterable[Path | str]) -> list[Path]:
    if isinstance(path_or_paths, (str, Path)):
        raw_paths: list[Path] = [Path(path_or_paths)]
    else:
        raw_paths = [Path(p) for p in path_or_paths]

    files: list[Path] = []
    for candidate in raw_paths:
        if not candidate.exists():
            raise FileNotFoundError(f"Input path does not exist: {candidate}")
        if candidate.is_dir():
            for child in sorted(candidate.iterdir(), key=lambda p: p.name):
                if child.is_file() and child.suffix.lower() in {".json", ".jsonl"}:
                    files.append(child)
        else:
            files.append(candidate)
    return files


def load_records(path_or_paths: Path | str | Iterable[Path | str]) -> list[dict[str, Any]]:
    """Load JSON or JSONL records from a file, directory, or iterable of paths."""
    records: list[dict[str, Any]] = []
    for file_path in _iter_input_files(path_or_paths):
        text = file_path.read_text(encoding="utf-8").strip()
        if not text:
            continue
        if file_path.suffix.lower() == ".jsonl":
            for line_no, raw_line in enumerate(text.splitlines(), start=1):
                line = raw_line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if not isinstance(obj, dict):
                    raise ValueError(
                        f"Expected JSON object in {file_path}:{line_no}, got {type(obj).__name__}"
                    )
                records.append(obj)
        else:
            data = json.loads(text)
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict):
                        records.append(item)
            elif isinstance(data, dict):
                unwrapped = False
                for key in _WRAPPER_KEYS:
                    if isinstance(data.get(key), list):
                        for item in data[key]:
                            if isinstance(item, dict):
                                records.append(item)
                        unwrapped = True
                        break
                if not unwrapped:
                    records.append(data)
            else:
                raise ValueError(f"Unsupported JSON root type in {file_path}: {type(data).__name__}")
    return records


def _parse_field_blockers(raw: Any) -> tuple[FieldBlocker, ...]:
    if not raw:
        return ()
    blockers: list[FieldBlocker] = []
    for entry in raw:
        if isinstance(entry, Mapping):
            field_name = str(entry.get("field") or entry.get("name") or "unknown_field")
            reason_code = str(entry.get("reason_code") or entry.get("code") or "unspecified")
            reason = str(entry.get("reason") or entry.get("message") or "")
            blockers.append(FieldBlocker(field=field_name, reason_code=reason_code, reason=reason))
        elif isinstance(entry, str):
            parts = entry.split(":", 1)
            if len(parts) == 2:
                blockers.append(FieldBlocker(field=parts[0].strip(), reason_code=parts[1].strip()))
            else:
                blockers.append(FieldBlocker(field=entry.strip(), reason_code="unspecified"))
    return tuple(blockers)


def load_events(path_or_paths: Path | str | Iterable[Path | str]) -> list[HeldEvent]:
    """Load held-event logs into HeldEvent records."""
    events: list[HeldEvent] = []
    for idx, rec in enumerate(load_records(path_or_paths)):
        ts_raw = rec.get("timestamp") or rec.get("created_at") or rec.get("ts")
        if ts_raw is None:
            raise ValueError(f"Event record at index {idx} is missing a timestamp field")

        event_id = str(
            rec.get("event_id")
            or rec.get("id")
            or rec.get("document_id")
            or f"event-{idx}"
        )
        kind = str(rec.get("kind") or rec.get("document_kind") or "unknown")
        mode = str(rec.get("mode") or "default")
        stage = str(rec.get("stage") or "fields")
        raw_blockers = rec.get("field_blockers")
        if raw_blockers is None:
            raw_blockers = rec.get("blockers")
        blockers = _parse_field_blockers(raw_blockers)

        stage_reason_code = str(
            rec.get("stage_reason_code")
            or rec.get("reason_code")
            or ("stage_hold" if not blockers else "")
        )
        stage_reason = str(rec.get("stage_reason") or rec.get("reason") or "")
        sample_raw = rec.get("sample_id")
        sample_id = str(sample_raw) if sample_raw not in (None, "") else None

        events.append(
            HeldEvent(
                event_id=event_id,
                timestamp=parse_timestamp(ts_raw),
                kind=kind,
                mode=mode,
                stage=stage,
                field_blockers=blockers,
                stage_reason_code=stage_reason_code,
                stage_reason=stage_reason,
                sample_id=sample_id,
            )
        )
    return events


def load_samples(path_or_paths: Path | str | Iterable[Path | str]) -> list[SampleRecord]:
    """Load sample index records."""
    samples: list[SampleRecord] = []
    for rec in load_records(path_or_paths):
        sample_id = rec.get("sample_id") or rec.get("id")
        if not sample_id:
            continue
        image_path = rec.get("image_path")
        has_image = bool(rec.get("has_image", False))
        samples.append(
            SampleRecord(
                sample_id=str(sample_id),
                kind=str(rec.get("kind") or rec.get("document_kind") or ""),
                has_image=has_image,
                image_path=str(image_path) if image_path else None,
            )
        )
    return samples


def load_labels(path_or_paths: Path | str | Iterable[Path | str]) -> list[LabelRecord]:
    """Load audit/label records."""
    labels: list[LabelRecord] = []
    for rec in load_records(path_or_paths):
        sample_id = rec.get("sample_id") or rec.get("id")
        if not sample_id:
            continue
        audited = bool(rec.get("audited", True))
        split = str(rec.get("split") or rec.get("bucket") or "").strip().lower()
        verdict = str(rec.get("verdict") or rec.get("status") or "").strip()
        labels.append(
            LabelRecord(
                sample_id=str(sample_id),
                audited=audited,
                split=split,
                verdict=verdict,
            )
        )
    return labels


def load_perf(path_or_paths: Path | str | Iterable[Path | str]) -> list[PerformanceRecord]:
    """Load optional performance log records."""
    perf: list[PerformanceRecord] = []
    for rec in load_records(path_or_paths):
        ts_raw = rec.get("timestamp") or rec.get("ts")
        if ts_raw is None:
            continue
        perf.append(
            PerformanceRecord(
                timestamp=parse_timestamp(ts_raw),
                kind=str(rec.get("kind") or rec.get("document_kind") or "unknown"),
                mode=str(rec.get("mode") or "default"),
                submitted=int(rec.get("submitted", 0)),
                held=int(rec.get("held", 0)),
            )
        )
    return perf


def load_rates(path: Path | str) -> RateConfig:
    """Load a RateConfig from a JSON file."""
    rate_path = Path(path)
    if not rate_path.exists():
        raise FileNotFoundError(f"Rate config file does not exist: {rate_path}")
    data = json.loads(rate_path.read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
        raise ValueError(f"Expected JSON object in rate config {rate_path}")
    return RateConfig.from_dict(data)
