"""Formatting helpers for notification route payloads."""

from __future__ import annotations

import copy
from typing import Any, Callable, Dict, Optional, Tuple

EVENT_JOB_COMPLETED = "job_completed"
EVENT_JOB_FAILED = "job_failed"
EVENT_COLLECTION_COMPLETED = "collection_completed"
EVENT_COLLECTION_FAILED = "collection_failed"
EVENT_TEST = "test_notification"
COLLECTION_EVENTS = (EVENT_COLLECTION_COMPLETED, EVENT_COLLECTION_FAILED)

# Maximum message length accepted by each chat transport.
CHAT_MESSAGE_LIMITS = {"discord": 2000, "slack": 40000}

_ALLOWED_FORMATTER_FIELDS = {"chat", "email_subject", "email_body"}
_TITLES = {
    EVENT_JOB_FAILED: "SLURMKIT ALERT: Job failed",
    EVENT_JOB_COMPLETED: "SLURMKIT: Job completed",
    EVENT_COLLECTION_FAILED: "SLURMKIT ALERT: Collection failed",
    EVENT_COLLECTION_COMPLETED: "SLURMKIT: Collection completed",
}
_FENCE = "```"
_TRUNCATED = "\n... (truncated)"
_TAIL_OMITTED = "... (earlier lines omitted)"


def render_default_chat(payload: Dict[str, Any], *, fence: bool = True) -> str:
    """Render human-readable message for chat adapters (and the default email body)."""
    event = payload.get("event")
    job = payload.get("job", {}) or {}
    collection = payload.get("collection", {}) or {}
    lines = [_TITLES.get(event, "SLURMKIT: Test notification"), f"Event: {event}"]

    if event in COLLECTION_EVENTS:
        lines.append(f"Collection: {collection.get('name') or 'unknown'}")
        report = payload.get("collection_report", {}) or {}
        summary = report.get("summary", {}) or {}
        counts = summary.get("counts", {}) or {}
        lines.append(f"Total jobs: {summary.get('total_jobs', 'unknown')}")
        lines.append(
            "Counts: "
            f"completed={counts.get('completed', 0)}, "
            f"failed={counts.get('failed', 0)}, "
            f"unknown={counts.get('unknown', 0)}, "
            f"running={counts.get('running', 0)}, "
            f"pending={counts.get('pending', 0)}"
        )
        failed_jobs = report.get("failed_jobs", []) or []
        if failed_jobs:
            first = failed_jobs[0]
            lines.append(
                f"Sample issue: {first.get('job_name')} ({first.get('job_id')}) state={first.get('state')}"
            )
    else:
        lines.append(f"Job: {job.get('job_name') or 'unknown'}")
        lines.append(f"Job ID: {job.get('job_id') or 'unknown'}")
        if collection:
            lines.append(f"Collection: {collection.get('name') or 'unknown'}")
        if job.get("exit_code") is not None:
            lines.append(f"Exit code: {job.get('exit_code')}")
        if job.get("state"):
            lines.append(f"State: {job.get('state')}")
        output_tail = job.get("output_tail")
        if output_tail:
            lines.append("Output tail:")
            lines.extend([_FENCE, output_tail, _FENCE] if fence else [output_tail])

    ai_summary = payload.get("ai_summary")
    if ai_summary:
        lines.append("AI summary:")
        lines.append(ai_summary)

    lines.append(f"Host: {payload.get('host', {}).get('hostname', 'unknown')}")
    return "\n".join(lines)


def truncate_message(text: str, limit: int) -> str:
    """Cut ``text`` to at most ``limit`` characters, closing an open code fence."""
    if len(text) <= limit:
        return text
    closing = "\n" + _FENCE
    cut = text[: max(limit - len(_TRUNCATED) - len(closing), 0)]
    if cut.count(_FENCE) % 2 == 1:
        cut += closing
    return (cut + _TRUNCATED)[:limit]


def fit_chat_message(payload: Dict[str, Any], limit: int) -> str:
    """Render the default chat message within ``limit`` characters.

    The job output tail is shortened first (keeping its last lines, which are
    usually the error); anything still too long is truncated at the end.
    """
    text = render_default_chat(payload)
    tail = (payload.get("job") or {}).get("output_tail")
    if len(text) > limit and tail:
        budget = len(tail) - (len(text) - limit) - len(_TAIL_OMITTED) - 1
        kept = []
        for line in reversed(tail.splitlines()):
            if sum(len(item) + 1 for item in kept) + len(line) + 1 > budget:
                break
            kept.insert(0, line)
        trimmed = copy.deepcopy(payload)
        trimmed["job"]["output_tail"] = "\n".join([_TAIL_OMITTED, *kept])
        text = render_default_chat(trimmed)
    return truncate_message(text, limit)


def render_default_email_subject(payload: Dict[str, Any]) -> str:
    """Render concise subject line for email delivery."""
    event = payload.get("event")
    job = payload.get("job", {}) or {}
    collection = payload.get("collection", {}) or {}

    if event == EVENT_JOB_FAILED:
        return f"SLURMKIT ALERT: job_failed ({job.get('job_id') or 'unknown'})"
    if event == EVENT_JOB_COMPLETED:
        return f"SLURMKIT: job_completed ({job.get('job_id') or 'unknown'})"
    if event == EVENT_COLLECTION_FAILED:
        return f"SLURMKIT ALERT: collection_failed ({collection.get('name') or 'unknown'})"
    if event == EVENT_COLLECTION_COMPLETED:
        return f"SLURMKIT: collection_completed ({collection.get('name') or 'unknown'})"
    return "SLURMKIT: test_notification"


def render_default_email_body(payload: Dict[str, Any]) -> str:
    """Render plain-text email body."""
    return render_default_chat(payload, fence=False)


def _callback_setting(value: Any, where: str) -> Tuple[Optional[str], Optional[str]]:
    """Normalize a callback path setting into (path, warning)."""
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, f"{where} must be a string or null; ignoring."
    return (value.strip() or None), None


def resolve_global_formatter_callback(
    notifications_cfg: Dict[str, Any],
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve optional global formatter callback from notifications config."""
    formatter_cfg = notifications_cfg.get("formatter", {}) or {}
    if not isinstance(formatter_cfg, dict):
        return (
            None,
            "Configuration key 'notifications.formatter' must be a mapping; ignoring formatter callback.",
        )
    return _callback_setting(
        formatter_cfg.get("callback"),
        "Configuration key 'notifications.formatter.callback'",
    )


def resolve_formatter_callback_path(
    route_config: Dict[str, Any],
    route_name: str,
    global_callback_path: Optional[str],
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve callback path for one route with route-level override precedence."""
    if "formatter_callback" not in route_config:
        return global_callback_path, None
    return _callback_setting(
        route_config.get("formatter_callback"),
        f"Route '{route_name}' field 'formatter_callback'",
    )


def apply_formatter_callback(
    payload: Dict[str, Any],
    callback_loader: Callable[[str], Callable[[Dict[str, Any]], Any]],
    callback_path: Optional[str],
) -> Tuple[Dict[str, str], Optional[str]]:
    """Apply formatter callback and return valid overrides plus optional warning."""
    if callback_path is None:
        return {}, None

    route_name = str(((payload.get("meta") or {}).get("route_name")) or "unknown")
    prefix = f"Route '{route_name}' formatter callback '{callback_path}'"

    try:
        callback = callback_loader(callback_path)
    except Exception as exc:
        return {}, f"{prefix} failed to load: {exc}. Falling back to built-in formatter."

    try:
        output = callback(copy.deepcopy(payload))
    except Exception as exc:
        return {}, f"{prefix} failed: {exc}. Falling back to built-in formatter."

    if not isinstance(output, dict):
        return (
            {},
            f"{prefix} must return a mapping, got {type(output).__name__}; "
            "falling back to built-in formatter.",
        )

    overrides: Dict[str, str] = {}
    invalid_fields: set = set()
    invalid_type_fields: set = set()
    for key, value in output.items():
        normalized_key = str(key)
        if normalized_key not in _ALLOWED_FORMATTER_FIELDS:
            invalid_fields.add(normalized_key)
        elif not isinstance(value, str):
            invalid_type_fields.add(normalized_key)
        else:
            overrides[normalized_key] = value

    warning_parts = []
    if invalid_fields:
        warning_parts.append("ignored unsupported keys: " + ", ".join(sorted(invalid_fields)))
    if invalid_type_fields:
        warning_parts.append("fields must be strings: " + ", ".join(sorted(invalid_type_fields)))
    if warning_parts:
        return (
            overrides,
            f"{prefix} "
            + "; ".join(warning_parts)
            + ". Falling back to built-in formatter for missing/invalid fields.",
        )
    return overrides, None
