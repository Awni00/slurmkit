"""Export a collection as one row per job: params, state, timing and metrics.

The output is meant for analysis tools::

    slurmkit collections export lr-sweep/v1 -o runs.csv
    python -c "import pandas as pd; print(pd.read_csv('runs.csv').groupby('param.lr')['metric.val_acc'].mean())"
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import yaml

from slurmkit.collections import Collection
from slurmkit.config import Config
from slurmkit.slurm import classify_state
from slurmkit.utils.time import seconds_between, to_iso

BASE_COLUMNS = [
    "collection",
    "job_name",
    "job_id",
    "attempt",
    "attempts",
    "state",
    "raw_state",
    "done",
    "runtime_s",
    "submitted_at",
    "started_at",
    "completed_at",
    "output_path",
    "results_dir",
    "tags",
]


class _SafeDict(dict):
    def __missing__(self, key: str) -> str:
        raise KeyError(key)


def _flatten(value: Any, prefix: str, out: Dict[str, Any]) -> None:
    if isinstance(value, dict):
        for key, inner in value.items():
            _flatten(inner, f"{prefix}.{key}" if prefix else str(key), out)
    elif isinstance(value, (list, tuple)):
        out[prefix] = json.dumps(value)
    else:
        out[prefix] = value


def _relative(path: Any, root: Path) -> Optional[str]:
    if not path:
        return None
    candidate = Path(str(path))
    if candidate.is_absolute():
        try:
            return str(candidate.relative_to(root))
        except ValueError:
            try:
                return str(candidate.resolve().relative_to(root.resolve()))
            except ValueError:
                return str(candidate)
    return str(candidate)


def _read_metrics(path: Path) -> Dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = yaml.safe_load(text) if path.suffix in {".yaml", ".yml"} else json.loads(text)
    except (ValueError, yaml.YAMLError):
        # JSON-lines logs: use the last record
        lines = [line for line in text.splitlines() if line.strip()]
        try:
            data = json.loads(lines[-1]) if lines else {}
        except ValueError:
            return {}
    flat: Dict[str, Any] = {}
    if isinstance(data, dict):
        _flatten(data, "", flat)
    return flat


def _metrics_path(
    *,
    template: Optional[str],
    job: Dict[str, Any],
    row: Dict[str, Any],
    root: Path,
) -> Optional[Path]:
    raw = template or job.get("metrics_path")
    if not raw:
        return None
    values = _SafeDict({**(job.get("parameters") or {})})
    values.update(
        job_name=row["job_name"],
        job_id=row["job_id"] or "",
        collection=row["collection"],
        results_dir=row["results_dir"] or "",
    )
    try:
        rendered = str(raw).format_map(values)
    except (KeyError, IndexError, ValueError):
        return None
    path = Path(rendered)
    return path if path.is_absolute() else root / path


def collection_rows(
    collection: Collection,
    *,
    config: Config,
    attempt_mode: str = "latest",
    metrics_template: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """One dict per job with ``params`` and ``metrics`` sub-dicts."""
    root = Path(config.project_root)
    template = metrics_template or config.get("export.metrics_path")
    rows: List[Dict[str, Any]] = []
    for effective in collection.get_effective_jobs(attempt_mode=attempt_mode):
        job = effective["job"]
        attempt = job["attempts"][effective["effective_attempt_index"]]
        submitted = attempt.get("job_id") is not None
        done_path = job.get("done_path")
        row: Dict[str, Any] = {
            "collection": collection.name,
            "job_name": job["job_name"],
            "job_id": attempt.get("job_id"),
            "attempt": effective["effective_attempt_label"],
            "attempts": len(job["attempts"]),
            "state": classify_state(attempt.get("state")) if submitted else "not_submitted",
            "raw_state": attempt.get("state"),
            "done": bool(done_path and (root / str(done_path)).exists()) if done_path else None,
            "runtime_s": seconds_between(attempt.get("started_at"), attempt.get("completed_at"))
            if attempt.get("completed_at")
            else (seconds_between(attempt.get("started_at")) if classify_state(attempt.get("state")) == "running" else None),
            "submitted_at": to_iso(attempt.get("submitted_at")),
            "started_at": to_iso(attempt.get("started_at")),
            "completed_at": to_iso(attempt.get("completed_at")),
            "output_path": _relative(attempt.get("output_path"), root),
            "results_dir": job.get("results_dir"),
            "tags": ",".join(job.get("tags") or []) or None,
        }
        metrics_file = _metrics_path(template=template, job=job, row=row, root=root)
        # What this attempt actually ran with (resubmit --extra-params included).
        row["params"] = {
            **dict(attempt.get("parameters") or job.get("parameters") or {}),
            **dict(attempt.get("extra_params") or {}),
        }
        row["metrics"] = _read_metrics(metrics_file) if metrics_file is not None else {}
        rows.append(row)
    return rows


def _flat_row(row: Dict[str, Any]) -> Dict[str, Any]:
    flat = {key: row[key] for key in BASE_COLUMNS}
    params: Dict[str, Any] = {}
    _flatten(row["params"], "", params)
    flat.update({f"param.{key}": value for key, value in params.items()})
    flat.update({f"metric.{key}": value for key, value in row["metrics"].items()})
    return flat


def _columns(flat_rows: Iterable[Dict[str, Any]]) -> List[str]:
    columns = list(BASE_COLUMNS)
    seen = set(columns)
    extra_params: List[str] = []
    extra_metrics: List[str] = []
    for row in flat_rows:
        for key in row:
            if key in seen:
                continue
            seen.add(key)
            (extra_params if key.startswith("param.") else extra_metrics).append(key)
    # Drop base columns that are empty for every row (e.g. done, tags).
    return columns + extra_params + extra_metrics


def format_rows(rows: List[Dict[str, Any]], fmt: str = "csv") -> str:
    """Serialize rows as csv, tsv (flat ``param.*``/``metric.*`` columns) or json (nested)."""
    fmt = fmt.lower()
    if fmt == "json":
        return json.dumps(rows, indent=2, default=str) + "\n"
    if fmt not in {"csv", "tsv"}:
        raise ValueError(f"Unknown export format {fmt!r}; use csv, tsv or json.")
    flat_rows = [_flat_row(row) for row in rows]
    columns = _columns(flat_rows)
    non_empty = [col for col in columns if col not in BASE_COLUMNS or any(r.get(col) not in (None, "") for r in flat_rows)]
    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer,
        fieldnames=non_empty,
        delimiter="\t" if fmt == "tsv" else ",",
        extrasaction="ignore",
        lineterminator="\n",
    )
    writer.writeheader()
    for row in flat_rows:
        writer.writerow({key: ("" if row.get(key) is None else row.get(key)) for key in non_empty})
    return buffer.getvalue()


__all__ = ["BASE_COLUMNS", "collection_rows", "format_rows"]
