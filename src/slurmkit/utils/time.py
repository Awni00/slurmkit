"""Timestamp helpers shared across slurmkit.

SLURM (sacct/squeue) reports naive timestamps in the cluster's local time, and
older slurmkit files store naive local timestamps too. New timestamps are
written with an explicit UTC offset. Every reader goes through ``parse_ts`` so
naive values are always interpreted as *local* time, never as UTC.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

_UNKNOWN = {"", "N/A", "NONE", "UNKNOWN", "INVALID", "NOT_SET"}


def now() -> datetime:
    """Current time as an aware datetime in the local timezone."""
    return datetime.now().astimezone().replace(microsecond=0)


def now_iso() -> str:
    """Current local time as ISO-8601 with UTC offset (e.g. 2026-11-18T10:02:11-05:00)."""
    return now().isoformat(timespec="seconds")


def parse_ts(value: Any) -> Optional[datetime]:
    """Parse a timestamp into an aware datetime.

    Accepts datetimes, ISO strings (with or without offset, ``Z`` suffix,
    space or ``T`` separator) and returns None for empty/unknown values.
    Naive values are interpreted as local time.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if text.upper() in _UNKNOWN:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()  # naive -> local
    return parsed


def to_iso(value: Any) -> Optional[str]:
    """Normalize a timestamp to ISO-8601 with offset (None when unparseable)."""
    parsed = parse_ts(value)
    return parsed.isoformat(timespec="seconds") if parsed else None


def seconds_between(start: Any, end: Any = None) -> Optional[int]:
    """Whole seconds from ``start`` to ``end`` (default: now). None if unknown or negative."""
    start_dt = parse_ts(start)
    if start_dt is None:
        return None
    end_dt = parse_ts(end) if end is not None else now()
    if end_dt is None:
        return None
    delta = int((end_dt - start_dt).total_seconds())
    return delta if delta >= 0 else None


def format_duration(seconds: Optional[int]) -> str:
    """Compact duration: 45s, 3m 05s, 2h 04m, 3d 02h."""
    if seconds is None:
        return ""
    seconds = max(int(seconds), 0)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours:02d}h"
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def humanize_delta(value: Any, *, reference: Optional[datetime] = None) -> str:
    """Relative time such as 'just now', '5m ago', 'in 2h', '3d ago'."""
    parsed = parse_ts(value)
    if parsed is None:
        return ""
    ref = reference or datetime.now().astimezone()
    if ref.tzinfo is None:
        ref = ref.astimezone()
    delta = round((parsed - ref).total_seconds())
    future = delta > 0
    span = abs(delta)
    if span < 45:
        return "just now"
    if span < 3600:
        text = f"{round(span / 60)}m"
    elif span < 86400:
        text = f"{span // 3600}h"
    else:
        text = f"{span // 86400}d"
    return f"in {text}" if future else f"{text} ago"


def format_local(value: Any, *, with_date: bool = True) -> str:
    """Format a timestamp in local time, e.g. '2026-11-18 10:02 EST'."""
    parsed = parse_ts(value)
    if parsed is None:
        return ""
    local = parsed.astimezone()
    fmt = "%Y-%m-%d %H:%M %Z" if with_date else "%H:%M %Z"
    return local.strftime(fmt).strip()


def sort_key(value: Any) -> float:
    """Epoch seconds for sorting (unknown timestamps sort first)."""
    parsed = parse_ts(value)
    return parsed.timestamp() if parsed else float("-inf")


__all__ = [
    "format_duration",
    "format_local",
    "humanize_delta",
    "now",
    "now_iso",
    "parse_ts",
    "seconds_between",
    "sort_key",
    "to_iso",
]
