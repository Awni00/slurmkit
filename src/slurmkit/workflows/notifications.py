"""Notification workflows."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Dict, Optional

from slurmkit.collections import Collection, refresh_collection
from slurmkit.notifications import (
    COLLECTION_EVENTS,
    EVENT_JOB_COMPLETED,
    EVENT_JOB_FAILED,
    NotificationService,
)

# How long a trigger waits for the collection lock. The lock is only held for
# refresh + bookkeeping; network sends and AI callbacks happen outside it.
LOCK_TIMEOUT_SECONDS = 120.0
NOTIFY_ON_CHOICES = ("failed", "always")


@dataclass
class NotificationRun:
    payload: Dict[str, Any]
    route_names: list[str]
    messages: list[str]
    exit_code: int


def _compute_exit_code(*, success_count: int, attempted_count: int, strict: bool) -> int:
    if attempted_count == 0:
        return 0
    if success_count == 0:
        return 1
    if strict and success_count != attempted_count:
        return 1
    return 0


def summarize_delivery_results(
    *,
    delivery_results: list[Any],
    errors: list[str],
    warnings: list[str],
) -> list[str]:
    lines = [f"[route-warning] {warning}" for warning in warnings]
    lines.extend(f"[route-error] {error}" for error in errors)
    for result in delivery_results:
        if result.warning:
            lines.append(f"[delivery-warning] {result.route_name}: {result.warning}")
        if result.success:
            suffix = "dry-run" if result.dry_run else f"{result.attempts} attempt(s)"
            lines.append(f"[sent] {result.route_name} ({result.route_type}) - {suffix}")
        else:
            details = result.error or "unknown error"
            if result.status_code is not None and not details.startswith(f"HTTP {result.status_code}"):
                details = f"HTTP {result.status_code} - {details}"
            lines.append(f"[failed] {result.route_name} ({result.route_type}) - {details}")
    return lines


def _require_job_id(job_id: Optional[str]) -> str:
    resolved = job_id or os.environ.get("SLURM_JOB_ID")
    if not resolved:
        raise ValueError("Missing job ID. Pass --job-id or set SLURM_JOB_ID.")
    return resolved


def _deliver(
    service: NotificationService,
    *,
    payload: Dict[str, Any],
    event: Optional[str],
    routes: Optional[list[str]],
    collection: Optional[Collection],
    strict: bool,
    dry_run: bool,
    messages: list[str],
    no_routes_message: str,
) -> NotificationRun:
    """Resolve routes, preview (dry run), dispatch, summarize and compute the exit code."""
    resolution = service.resolve_routes(event=event, route_names=routes, collection=collection)
    if not resolution.routes and not resolution.errors:
        messages.append(no_routes_message)
        return NotificationRun(payload=payload, route_names=[], messages=messages, exit_code=0)

    route_names = [route.name for route in resolution.routes]
    if dry_run:
        messages.append("Dry run enabled. Payload preview:")
        messages.append(json.dumps(payload, indent=2, default=str))
        messages.append("Resolved routes: " + (", ".join(route_names) or "(none)"))

    results = service.dispatch(payload=payload, routes=resolution.routes, dry_run=dry_run)
    messages.extend(
        summarize_delivery_results(
            delivery_results=results,
            errors=resolution.errors,
            warnings=resolution.warnings,
        )
    )
    return NotificationRun(
        payload=payload,
        route_names=route_names,
        messages=messages,
        exit_code=_compute_exit_code(
            success_count=sum(1 for result in results if result.success),
            attempted_count=len(results) + len(resolution.errors),
            strict=strict,
        ),
    )


def _add_ai_summary(
    service: NotificationService,
    payload: Dict[str, Any],
    scope: str,
    data: Dict[str, Any],
    collection: Optional[Collection],
    messages: list[str],
) -> None:
    summary, status, warning = service.run_ai_callback(scope, data, collection)
    if warning:
        messages.append(f"[ai-warning] {warning}")
    payload["ai_status"] = status
    payload["ai_summary"] = summary


def run_job_notification(
    *,
    service: NotificationService,
    job_id: Optional[str],
    collection_name: Optional[str],
    exit_code: int,
    on: str,
    routes: Optional[list[str]],
    tail_lines: Optional[int],
    strict: bool,
    dry_run: bool,
) -> NotificationRun:
    resolved_job_id = _require_job_id(job_id)
    event = EVENT_JOB_FAILED if int(exit_code) != 0 else EVENT_JOB_COMPLETED
    if on == "failed" and event != EVENT_JOB_FAILED:
        return NotificationRun(
            payload={},
            route_names=[],
            messages=["Skipping notification: event is job_completed and --on failed is active."],
            exit_code=0,
        )

    resolution = service.resolve_collection_for_job(resolved_job_id, collection_name)
    collection = resolution.collection
    messages = [
        f"[context-warning] {warning}"
        for warning in [*resolution.warnings, *service.settings(collection).warnings]
    ]
    payload = service.build_job_payload(
        job_id=resolved_job_id,
        exit_code=int(exit_code),
        resolution=resolution,
        tail_lines=tail_lines,
    )
    _add_ai_summary(service, payload, "job", payload, collection, messages)
    return _deliver(
        service,
        payload=payload,
        event=event,
        routes=routes,
        collection=collection,
        strict=strict,
        dry_run=dry_run,
        messages=messages,
        no_routes_message=f"No notification routes matched event '{event}'.",
    )


def run_test_notification(
    *,
    service: NotificationService,
    routes: Optional[list[str]],
    strict: bool,
    dry_run: bool,
) -> NotificationRun:
    return _deliver(
        service,
        payload=service.build_test_payload(),
        event=None,
        routes=routes,
        collection=None,
        strict=strict,
        dry_run=dry_run,
        messages=[],
        no_routes_message="No enabled notification routes configured.",
    )


def run_collection_final_notification(
    *,
    service: NotificationService,
    job_id: Optional[str],
    trigger_exit_code: Optional[int],
    collection_name: Optional[str],
    routes: Optional[list[str]],
    strict: bool,
    dry_run: bool,
    force: bool,
    no_refresh: bool,
) -> NotificationRun:
    """Send one collection-final notification when the collection becomes terminal.

    Under the collection lock: refresh, record the trigger job's outcome,
    evaluate finality and claim the terminal snapshot. The lock is then
    released while the report, AI summary and deliveries run, and re-taken to
    mark the snapshot sent (or drop the claim so a later trigger can retry).
    """
    trigger_job_id = _require_job_id(job_id)
    resolution = service.resolve_collection_for_job(trigger_job_id, collection_name)
    messages = [f"[context-warning] {warning}" for warning in resolution.warnings]
    if resolution.collection is None:
        raise ValueError("Could not resolve a single collection for collection-final notification.")

    name = resolution.collection.name
    manager = service.collection_manager
    skip = NotificationRun(payload={}, route_names=[], messages=messages, exit_code=0)

    with manager.transaction(name, timeout=LOCK_TIMEOUT_SECONDS) as collection:
        if not no_refresh:
            refresh_result = refresh_collection(collection)
            if not refresh_result.ok:
                messages.append(f"[context-warning] Could not refresh from SLURM: {refresh_result.error}")
        if not dry_run:
            service.apply_trigger_state(collection, trigger_job_id, trigger_exit_code)

        settings = service.settings(collection)
        messages.extend(f"[context-warning] {warning}" for warning in settings.warnings)
        finality = service.evaluate_collection_finality(
            collection=collection,
            attempt_mode=settings.collection_final.attempt_mode,
            trigger_job_id=trigger_job_id,
            trigger_exit_code=trigger_exit_code,
        )
        messages.extend(f"[finality-warning] {warning}" for warning in finality.warnings)
        if not finality.terminal:
            messages.append(
                "Collection is not terminal yet: "
                f"pending={finality.counts.get('pending', 0)}, running={finality.counts.get('running', 0)}"
            )
            return skip

        event = finality.event
        if event not in COLLECTION_EVENTS:
            raise ValueError("Failed to determine collection terminal event.")
        fingerprint = service.compute_collection_final_fingerprint(
            collection_name=collection.name,
            event=event,
            effective_rows=finality.effective_rows,
        )
        skip_reason = None if force else service.collection_final_skip_reason(collection, event, fingerprint)
        if skip_reason:
            messages.append(skip_reason)
            return skip
        if not dry_run:
            service.claim_collection_final(collection, event, fingerprint, trigger_job_id)

    sent = False
    try:
        report = service.build_collection_report(
            collection=collection,
            trigger_job_id=trigger_job_id,
            finality=finality,
            cfg=settings.collection_final,
        )
        payload = service.build_collection_final_payload(
            collection=collection,
            event=event,
            trigger_job_id=trigger_job_id,
            report=report,
        )
        _add_ai_summary(service, payload, "collection_final", report, collection, messages)
        run = _deliver(
            service,
            payload=payload,
            event=event,
            routes=routes,
            collection=collection,
            strict=strict,
            dry_run=dry_run,
            messages=messages,
            no_routes_message=f"No notification routes matched event '{event}'.",
        )
        sent = run.exit_code == 0 and bool(run.route_names)
        return run
    finally:
        if not dry_run:
            with manager.transaction(name, timeout=LOCK_TIMEOUT_SECONDS) as latest:
                service.finish_collection_final(latest, event, fingerprint, trigger_job_id, sent=sent)
