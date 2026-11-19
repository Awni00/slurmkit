"""
Notification utilities for job lifecycle events.

This module provides:
- Effective notification settings (global config + collection spec overrides)
- Notification route parsing and selection
- Job/collection context lookup from collection metadata
- Collection-final finality, reports and de-duplication (claim -> send -> mark)
- Canonical payloads for webhook notifications
- Slack/Discord/email/webhook delivery with bounded retries
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import importlib.util
import json
import os
import re
import smtplib
import socket
import sys
import time
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

from slurmkit.collections import (
    Collection,
    CollectionManager,
    JOB_STATE_COMPLETED,
    JOB_STATE_FAILED,
    JOB_STATE_PENDING,
    JOB_STATE_RUNNING,
    JOB_STATE_UNKNOWN,
)
from slurmkit.config import Config, get_config
from slurmkit.notification_formatters import (
    CHAT_MESSAGE_LIMITS,
    COLLECTION_EVENTS,
    EVENT_COLLECTION_COMPLETED,
    EVENT_COLLECTION_FAILED,
    EVENT_JOB_COMPLETED,
    EVENT_JOB_FAILED,
    EVENT_TEST,
    apply_formatter_callback,
    fit_chat_message,
    render_default_email_body,
    render_default_email_subject,
    resolve_formatter_callback_path,
    resolve_global_formatter_callback,
    truncate_message,
)
from slurmkit.slurm import classify_state, find_job_output
from slurmkit.utils.time import now, now_iso, parse_ts

try:
    import requests
except ImportError:  # pragma: no cover - guarded by packaging dependency
    requests = None

__all__ = [
    "COLLECTION_EVENTS",
    "EVENT_COLLECTION_COMPLETED",
    "EVENT_COLLECTION_FAILED",
    "EVENT_JOB_COMPLETED",
    "EVENT_JOB_FAILED",
    "EVENT_TEST",
    "NotificationConfigError",
    "NotificationService",
]

ROUTE_TYPES = {"webhook", "slack", "discord", "email"}
DEFAULT_EVENT_FAILED = EVENT_JOB_FAILED
SCHEMA_VERSION = "v1"
COLLECTION_ENV_VAR = "SLURMKIT_COLLECTION"
# A collection-final claim older than this is treated as abandoned (the claiming
# process died mid-send) and may be taken over by a later trigger.
CLAIM_TTL_SECONDS = 15 * 60
# Upper bound on how long one Retry-After response may make us wait.
MAX_RETRY_AFTER_SECONDS = 30.0
_TERMINAL = (JOB_STATE_COMPLETED, JOB_STATE_FAILED)

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_EMPTY_JOB = {
    "job_id": None,
    "job_name": None,
    "exit_code": None,
    "state": None,
    "submitted_at": None,
    "started_at": None,
    "completed_at": None,
    "output_path": None,
    "output_tail": None,
}


class NotificationConfigError(ValueError):
    """Raised when notification configuration is invalid."""


@dataclass
class NotificationDefaults:
    """Default values used by notification routes."""

    events: List[str]
    timeout_seconds: float
    max_attempts: int
    backoff_seconds: float
    output_tail_lines: int


@dataclass
class CollectionFinalConfig:
    """Config settings for collection-final reporting."""

    attempt_mode: str
    min_support: int
    top_k: int
    include_failed_output_tail_lines: int


@dataclass
class NotificationSettings:
    """Effective notification settings for one collection (or the global config)."""

    raw: Dict[str, Any]
    defaults: NotificationDefaults
    collection_final: CollectionFinalConfig
    warnings: List[str] = field(default_factory=list)


@dataclass
class NotificationRoute:
    """Normalized notification route definition."""

    name: str
    route_type: str
    url: str
    enabled: bool
    events: List[str]
    headers: Dict[str, str]
    timeout_seconds: float
    max_attempts: int
    backoff_seconds: float
    email_to: List[str] = field(default_factory=list)
    email_from: Optional[str] = None
    smtp_host: Optional[str] = None
    smtp_port: int = 587
    smtp_username: Optional[str] = None
    smtp_password: Optional[str] = None
    smtp_starttls: bool = True
    smtp_ssl: bool = False
    formatter_callback: Optional[str] = None


@dataclass
class RouteResolution:
    """Result of route selection for an event."""

    routes: List[NotificationRoute]
    errors: List[str]
    skipped: List[str]
    warnings: List[str] = field(default_factory=list)


@dataclass
class DeliveryResult:
    """Delivery status for a single route attempt."""

    route_name: str
    route_type: str
    success: bool
    attempts: int
    status_code: Optional[int] = None
    error: Optional[str] = None
    dry_run: bool = False
    warning: Optional[str] = None


@dataclass
class CollectionResolution:
    """Collection (and matching job/attempt) resolved for a job ID."""

    collection: Optional[Collection]
    context_source: str
    warnings: List[str]
    job: Optional[Dict[str, Any]] = None
    attempt: Optional[Dict[str, Any]] = None


@dataclass
class CollectionFinality:
    """Computed collection finality for latest/primary attempt semantics."""

    terminal: bool
    event: Optional[str]
    counts: Dict[str, int]
    effective_rows: List[Dict[str, Any]]
    warnings: List[str] = field(default_factory=list)


class _SendError(Exception):
    """One failed delivery attempt."""

    def __init__(
        self,
        message: str,
        *,
        status: Optional[int] = None,
        retryable: bool = True,
        retry_after: Optional[float] = None,
    ):
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after


# --------------------------------------------------------------------------- helpers


def _normalize_events(value: Any, fallback: List[str]) -> List[str]:
    """Normalize event configuration values (deduplicated, order-preserving)."""
    if isinstance(value, str):
        events = [value]
    elif isinstance(value, list):
        events = [str(x) for x in value if str(x).strip()]
    else:
        events = []
    return list(dict.fromkeys(events)) or list(fallback)


def _number(value: Any, default: Any, cast: Callable = float, *, allow_zero: bool = False) -> Any:
    """Convert ``value`` to a positive number (or zero when allowed); else ``default``."""
    try:
        parsed = cast(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 or (allow_zero and parsed == 0) else default


def _to_bool(value: Any, default: Any) -> Any:
    """Convert common scalar values to bool with default fallback."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "y", "on"}:
            return True
        if lowered in {"0", "false", "no", "n", "off"}:
            return False
    return default


def _mapping(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _interpolate_env(value: Any) -> Any:
    """Recursively resolve ${VAR} placeholders for strings/dicts/lists."""
    if isinstance(value, str):

        def replace(match: re.Match) -> str:
            var_value = os.environ.get(match.group(1))
            if var_value is None:
                raise NotificationConfigError(
                    f"Missing environment variable '{match.group(1)}' required by notification config."
                )
            return var_value

        return _ENV_PATTERN.sub(replace, value)
    if isinstance(value, list):
        return [_interpolate_env(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _interpolate_env(item) for key, item in value.items()}
    return value


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Deep-merge dictionaries with override precedence and list replacement."""
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(merged.get(key), dict) and isinstance(value, dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _read_output_tail(path: Path, lines: int) -> Optional[str]:
    """Read the trailing lines from an output file."""
    if lines <= 0 or not path.exists():
        return None
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    return "\n".join(content[-lines:])


def _find_attempt(
    collection: Collection,
    job_id: str,
) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Find the (job, attempt) whose attempt has ``job_id``."""
    for job in collection.jobs:
        for attempt in job.get("attempts", []):
            if str(attempt.get("job_id")) == str(job_id):
                return job, attempt
    return None


def _collection_summary(collection: Collection) -> Dict[str, Any]:
    return {
        "name": collection.name,
        "description": collection.description,
        "parameters": collection.parameters,
    }


def _envelope(
    event: str,
    *,
    job: Optional[Dict[str, Any]] = None,
    collection: Optional[Dict[str, Any]] = None,
    context_source: str = "env_only",
    **extra: Any,
) -> Dict[str, Any]:
    """Build the canonical v1 payload envelope shared by every event."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "event": event,
        "generated_at": now_iso(),
        "context_source": context_source,
        "job": {**_EMPTY_JOB, **(job or {})},
        "collection": collection,
        "host": {"hostname": socket.gethostname()},
        "meta": {"route_name": None, "route_type": None},
    }
    payload.update(extra)
    return payload


def _final_meta(collection: Collection) -> Dict[str, Any]:
    """Mutable metadata namespace for collection-final notifications."""
    if not isinstance(collection.notifications, dict):
        collection.notifications = {}
    meta = collection.notifications.get("collection_final")
    if not isinstance(meta, dict):
        meta = collection.notifications["collection_final"] = {}
    return meta


def _retry_after(response: Any) -> Optional[float]:
    try:
        return max(float(response.headers.get("Retry-After")), 0.0)
    except (TypeError, ValueError, AttributeError):
        return None


# --------------------------------------------------------------------------- service


class NotificationService:
    """Service for building and delivering notifications."""

    def __init__(
        self,
        config: Optional[Config] = None,
        collection_manager: Optional[CollectionManager] = None,
    ):
        self.config = config if config is not None else get_config()
        self.collection_manager = collection_manager or CollectionManager(config=self.config)
        self._settings_cache: Dict[Any, NotificationSettings] = {}

    @property
    def _project_root(self) -> Path:
        return Path(getattr(self.config, "project_root", None) or Path.cwd())

    # ------------------------------------------------------------- settings

    def _spec_path(self, collection: Collection) -> Optional[Path]:
        """Resolve the generation spec path recorded on a collection."""
        generation = collection.generation if isinstance(collection.generation, dict) else {}
        raw = str(generation.get("spec_path") or "").strip()
        if not raw:
            return None
        path = Path(raw).expanduser()
        return path if path.is_absolute() else self._project_root / path

    def _spec_override(
        self,
        collection: Collection,
        spec_path: Path,
        warnings: List[str],
    ) -> Optional[Dict[str, Any]]:
        """Load the optional top-level ``notifications`` block of a collection's spec."""
        where = f"for collection '{collection.name}' at {spec_path}"
        fallback = "falling back to global notifications config."
        if not spec_path.exists():
            warnings.append(f"Spec file not found {where}; {fallback}")
            return None
        try:
            with open(spec_path, "r") as handle:
                spec_data = yaml.safe_load(handle) or {}
        except (yaml.YAMLError, OSError) as exc:
            warnings.append(f"Failed to read spec file {where}: {exc}; {fallback}")
            return None
        if not isinstance(spec_data, dict):
            warnings.append(f"Spec file {where} must be a mapping; {fallback}")
            return None
        override = spec_data.get("notifications")
        if override is not None and not isinstance(override, dict):
            warnings.append(f"Spec file notifications block {where} must be a mapping; {fallback}")
            return None
        return override

    def settings(self, collection: Optional[Collection] = None) -> NotificationSettings:
        """Effective settings: global config deep-merged with the collection spec (cached)."""
        spec_path = self._spec_path(collection) if collection is not None else None
        key = (collection.name, str(spec_path)) if spec_path is not None else None
        if key in self._settings_cache:
            return self._settings_cache[key]

        warnings: List[str] = []
        raw = copy.deepcopy(_mapping(self.config.get("notifications", {})))
        if spec_path is not None:
            override = self._spec_override(collection, spec_path, warnings)
            if override:
                raw = _deep_merge(raw, override)

        defaults_raw = _mapping(raw.get("defaults"))
        final_raw = _mapping(raw.get("collection_final"))
        attempt_mode = str(final_raw.get("attempt_mode", "latest")).strip().lower()
        settings = NotificationSettings(
            raw=raw,
            defaults=NotificationDefaults(
                events=_normalize_events(defaults_raw.get("events"), [DEFAULT_EVENT_FAILED]),
                timeout_seconds=_number(defaults_raw.get("timeout_seconds"), 5.0),
                max_attempts=_number(defaults_raw.get("max_attempts"), 3, int),
                backoff_seconds=_number(defaults_raw.get("backoff_seconds"), 0.5, allow_zero=True),
                output_tail_lines=_number(defaults_raw.get("output_tail_lines"), 40, int, allow_zero=True),
            ),
            collection_final=CollectionFinalConfig(
                attempt_mode=attempt_mode if attempt_mode in ("primary", "latest") else "latest",
                min_support=_number(final_raw.get("min_support"), 3, int),
                top_k=_number(final_raw.get("top_k"), 10, int),
                include_failed_output_tail_lines=_number(
                    final_raw.get("include_failed_output_tail_lines"), 20, int, allow_zero=True
                ),
            ),
            warnings=warnings,
        )
        self._settings_cache[key] = settings
        return settings

    # --------------------------------------------------------------- routes

    def _parse_route(
        self,
        raw_route: Dict[str, Any],
        name: str,
        events: List[str],
        defaults: NotificationDefaults,
        global_formatter_callback: Optional[str],
    ) -> Tuple[NotificationRoute, Optional[str]]:
        """Validate and normalize one (already selected) notification route."""
        if not name:
            raise NotificationConfigError("Route is missing required field 'name'.")
        route_type = str(raw_route.get("type", "webhook")).strip().lower()
        if route_type not in ROUTE_TYPES:
            raise NotificationConfigError(
                f"Route '{name}' has unsupported type '{route_type}'. "
                f"Supported: {', '.join(sorted(ROUTE_TYPES))}."
            )

        def required(key: str) -> str:
            raw_value = raw_route.get(key)
            if raw_value is None or str(raw_value).strip() == "":
                raise NotificationConfigError(
                    f"Route '{name}' of type 'email' is missing required field '{key}'."
                )
            value = str(_interpolate_env(raw_value)).strip()
            if not value:
                raise NotificationConfigError(f"Route '{name}' field '{key}' resolved to an empty value.")
            return value

        def optional(key: str) -> Optional[str]:
            raw_value = raw_route.get(key)
            if raw_value is None or str(raw_value).strip() == "":
                return None
            return str(_interpolate_env(raw_value)).strip() or None

        extra: Dict[str, Any] = {}
        url = ""
        headers: Dict[str, str] = {}
        if route_type == "email":
            for forbidden in ("url", "headers"):
                if forbidden in raw_route:
                    raise NotificationConfigError(
                        f"Route '{name}' of type 'email' must not define field '{forbidden}'."
                    )
            raw_to = raw_route.get("to")
            if raw_to is None:
                raise NotificationConfigError(f"Route '{name}' of type 'email' is missing required field 'to'.")
            resolved_to = _interpolate_env(raw_to)
            if isinstance(resolved_to, str):
                resolved_to = [resolved_to]
            if not isinstance(resolved_to, list):
                raise NotificationConfigError(f"Route '{name}' field 'to' must be a string or list of strings.")
            email_to = list(
                dict.fromkeys(
                    part.strip() for entry in resolved_to for part in str(entry).split(",") if part.strip()
                )
            )
            if not email_to:
                raise NotificationConfigError(f"Route '{name}' field 'to' must contain at least one recipient.")

            # Port 465 is implicit TLS; STARTTLS defaults on only for plain SMTP.
            port = _number(_interpolate_env(raw_route.get("smtp_port")), None, int)
            ssl = _to_bool(_interpolate_env(raw_route.get("smtp_ssl")), port == 465)
            starttls = _to_bool(_interpolate_env(raw_route.get("smtp_starttls")), not ssl)
            if starttls and ssl:
                raise NotificationConfigError(f"Route '{name}' cannot enable both smtp_starttls and smtp_ssl.")
            username, password = optional("smtp_username"), optional("smtp_password")
            if bool(username) != bool(password):
                raise NotificationConfigError(
                    f"Route '{name}' must set both smtp_username and smtp_password together."
                )
            extra = {
                "email_to": email_to,
                "email_from": required("from"),
                "smtp_host": required("smtp_host"),
                "smtp_port": port or (465 if ssl else 587),
                "smtp_username": username,
                "smtp_password": password,
                "smtp_starttls": starttls,
                "smtp_ssl": ssl,
            }
        else:
            raw_url = raw_route.get("url")
            if raw_url is None or str(raw_url).strip() == "":
                raise NotificationConfigError(f"Route '{name}' is missing required field 'url'.")
            url = str(_interpolate_env(raw_url))
            raw_headers = raw_route.get("headers", {}) or {}
            if not isinstance(raw_headers, dict):
                raise NotificationConfigError(f"Route '{name}' field 'headers' must be a mapping.")
            headers = {str(k): str(v) for k, v in _interpolate_env(raw_headers).items()}

        formatter_callback, formatter_warning = resolve_formatter_callback_path(
            route_config=raw_route,
            route_name=name,
            global_callback_path=global_formatter_callback,
        )
        route = NotificationRoute(
            name=name,
            route_type=route_type,
            url=url,
            enabled=True,
            events=events,
            headers=headers,
            timeout_seconds=_number(raw_route.get("timeout_seconds"), defaults.timeout_seconds),
            max_attempts=_number(raw_route.get("max_attempts"), defaults.max_attempts, int),
            backoff_seconds=_number(raw_route.get("backoff_seconds"), defaults.backoff_seconds, allow_zero=True),
            formatter_callback=formatter_callback,
            **extra,
        )
        return route, formatter_warning

    def resolve_routes(
        self,
        event: Optional[str],
        route_names: Optional[List[str]] = None,
        collection: Optional[Collection] = None,
    ) -> RouteResolution:
        """
        Select routes for ``event`` (None = no event filter) and optional route names.

        Routes are filtered by name, ``enabled`` and ``events`` *before* they are
        validated, so a disabled or unsubscribed route with a missing ${VAR}
        never produces an error.
        """
        settings = self.settings(collection)
        global_formatter, global_warning = resolve_global_formatter_callback(settings.raw)
        warnings = [global_warning] if global_warning else []
        raw_routes = settings.raw.get("routes", []) or []
        if not isinstance(raw_routes, list):
            return RouteResolution(
                routes=[],
                errors=["Configuration key 'notifications.routes' must be a list."],
                skipped=[],
                warnings=warnings,
            )

        selected = set(route_names or [])
        known_names: set = set()
        routes: List[NotificationRoute] = []
        errors: List[str] = []
        skipped: List[str] = []
        for idx, raw in enumerate(raw_routes):
            if not isinstance(raw, dict):
                if not selected:
                    errors.append(f"Route entry at index {idx} must be a mapping.")
                continue
            name = str(raw.get("name", "")).strip()
            known_names.add(name)
            events = _normalize_events(raw.get("events"), settings.defaults.events)
            if (
                (selected and name not in selected)
                or not _to_bool(raw.get("enabled"), True)
                or (event is not None and event not in events)
            ):
                if name:
                    skipped.append(name)
                continue
            try:
                route, warning = self._parse_route(raw, name, events, settings.defaults, global_formatter)
            except NotificationConfigError as exc:
                errors.append(str(exc))
                continue
            if warning:
                warnings.append(warning)
            routes.append(route)

        errors.extend(f"Unknown notification route '{name}'." for name in sorted(selected - known_names))
        return RouteResolution(
            routes=routes,
            errors=errors,
            skipped=skipped,
            warnings=list(dict.fromkeys(warnings)),
        )

    # -------------------------------------------------------------- context

    def resolve_collection_for_job(
        self,
        job_id: str,
        collection_name: Optional[str] = None,
    ) -> CollectionResolution:
        """Find the collection tracking ``job_id``.

        Order: explicit ``collection_name``; then ``$SLURMKIT_COLLECTION`` (used
        only if it really tracks the job); then a scan of every collection.
        """
        manager = self.collection_manager
        if collection_name:
            if not manager.exists(collection_name):
                return CollectionResolution(None, "env_only", [f"Collection '{collection_name}' was not found."])
            try:
                collection = manager.load(collection_name)
            except Exception as exc:
                return CollectionResolution(
                    None, "env_only", [f"Failed to load collection '{collection_name}': {exc}"]
                )
            return CollectionResolution(collection, "collection_match", [], *(_find_attempt(collection, job_id) or ()))

        env_name = os.environ.get(COLLECTION_ENV_VAR, "").strip()
        if env_name:
            try:
                collection = manager.load(env_name) if manager.exists(env_name) else None
            except Exception:
                collection = None
            match = _find_attempt(collection, job_id) if collection is not None else None
            if match is not None:
                return CollectionResolution(collection, "collection_match", [], *match)

        lookup = manager.resolve_job_id(job_id)
        warnings = list(lookup.warnings)
        if len(lookup.matches) == 1:
            collection = lookup.matches[0].collection
            return CollectionResolution(
                collection, "collection_match", warnings, *(_find_attempt(collection, job_id) or ())
            )
        if lookup.matches:
            names = ", ".join(sorted(match.collection_name for match in lookup.matches))
            warnings.append(
                f"Job ID '{job_id}' matched multiple collections ({names}). Pass --collection to disambiguate."
            )
            return CollectionResolution(None, "ambiguous_match", warnings)
        warnings.append(f"No collection found for job ID '{job_id}'.")
        return CollectionResolution(None, "env_only", warnings)

    def build_job_payload(
        self,
        job_id: str,
        exit_code: int,
        resolution: CollectionResolution,
        tail_lines: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Build canonical payload for a job lifecycle event."""
        event = EVENT_JOB_FAILED if int(exit_code) != 0 else EVENT_JOB_COMPLETED
        derived_state = "FAILED" if event == EVENT_JOB_FAILED else "COMPLETED"
        job: Dict[str, Any] = {
            "job_id": job_id,
            "job_name": os.environ.get("SLURM_JOB_NAME"),
            "exit_code": int(exit_code),
            "state": derived_state,
        }
        collection_payload = None
        context_source = resolution.context_source if resolution.collection is None else "env_only"
        if resolution.collection is not None and resolution.job is not None:
            context_source = "collection_match"
            collection_payload = _collection_summary(resolution.collection)
            attempt = resolution.attempt or {}
            stored_state = attempt.get("state")
            output_path = Path(str(attempt["output_path"])) if attempt.get("output_path") else None
            if output_path is None or not output_path.exists():
                output_path = None
                jobs_dir = self.config.get_path("jobs_dir")
                if jobs_dir is not None and jobs_dir.exists():
                    found = find_job_output(job_id, jobs_dir, self.config)
                    output_path = found[0] if found else None
            job.update(
                {
                    "job_name": resolution.job.get("job_name") or job["job_name"],
                    # While the trap runs the stored state is usually still RUNNING;
                    # only trust it once SLURM reports a terminal state.
                    "state": stored_state if classify_state(stored_state) in _TERMINAL else derived_state,
                    "submitted_at": attempt.get("submitted_at"),
                    "started_at": attempt.get("started_at"),
                    "completed_at": attempt.get("completed_at"),
                    "output_path": str(output_path) if output_path else None,
                }
            )
            if event == EVENT_JOB_FAILED and output_path is not None:
                tail_n = (
                    tail_lines
                    if tail_lines is not None
                    else self.settings(resolution.collection).defaults.output_tail_lines
                )
                job["output_tail"] = _read_output_tail(output_path, tail_n)

        return _envelope(
            event,
            job=job,
            collection=collection_payload,
            context_source=context_source,
            ai_status="disabled",
            ai_summary=None,
        )

    def build_test_payload(self) -> Dict[str, Any]:
        """Build synthetic payload for notification route testing."""
        return _envelope(
            EVENT_TEST,
            job={"job_id": os.environ.get("SLURM_JOB_ID"), "job_name": os.environ.get("SLURM_JOB_NAME")},
        )

    # ------------------------------------------------------ collection final

    @staticmethod
    def _effective_row(job: Dict[str, Any], attempt_mode: str) -> Dict[str, Any]:
        """Effective job row for primary/latest attempt semantics."""
        attempts = job.get("attempts", [])
        primary = attempts[0] if attempts else {}
        effective = attempts[-1] if attempt_mode == "latest" and attempts else primary
        return {
            "job_name": job.get("job_name"),
            "job_id": effective.get("job_id"),
            "state": classify_state(effective.get("state")),
            "raw_state": effective.get("state"),
            "parameters": job.get("parameters", {}) or {},
            "output_path": effective.get("output_path"),
            "primary_job_id": primary.get("job_id"),
            "resubmission_count": max(len(attempts) - 1, 0),
        }

    @staticmethod
    def apply_trigger_state(
        collection: Collection,
        trigger_job_id: str,
        trigger_exit_code: Optional[int],
    ) -> bool:
        """Record the trigger job's terminal state from its exit code.

        The EXIT trap runs before SLURM marks the job finished, so sacct still
        reports it RUNNING. Persisting the outcome lets the *last* job of a batch
        that finished together see every other job as terminal. Returns True when
        the collection changed.
        """
        match = _find_attempt(collection, trigger_job_id)
        if match is None or trigger_exit_code is None:
            return False
        attempt = match[1]
        raw = attempt.get("raw_state") if isinstance(attempt.get("raw_state"), dict) else {}
        provisional = (raw.get("resolution") or {}).get("rule") == "trigger_exit_code"
        # A provisional outcome from an earlier run of this job (before a requeue)
        # is replaced by the newer trap's; one confirmed by SLURM is kept.
        if classify_state(attempt.get("state")) in _TERMINAL and not provisional:
            return False
        attempt["state"] = "COMPLETED" if int(trigger_exit_code) == 0 else "FAILED"
        attempt["completed_at"] = now_iso()
        # Provisional: refresh keeps it until sacct reports a final state (which
        # may refine it, e.g. FAILED -> TIMEOUT) and never moves it back to RUNNING.
        attempt["raw_state"] = {
            "resolution": {"canonical_state": attempt["state"], "rule": "trigger_exit_code"}
        }
        collection._touch()
        return True

    def evaluate_collection_finality(
        self,
        collection: Collection,
        attempt_mode: str = "latest",
        trigger_job_id: Optional[str] = None,
        trigger_exit_code: Optional[int] = None,
    ) -> CollectionFinality:
        """Evaluate terminal status and event type for a collection.

        If the trigger job is the only active row it is treated as finished
        (state from ``trigger_exit_code``, or unknown when that is missing).
        """
        if attempt_mode not in ("primary", "latest"):
            raise ValueError("attempt_mode must be 'primary' or 'latest'")
        rows = [self._effective_row(job, attempt_mode) for job in collection.jobs]
        warnings: List[str] = []
        active = [row for row in rows if row["state"] in (JOB_STATE_PENDING, JOB_STATE_RUNNING)]
        if (
            trigger_job_id is not None
            and len(active) == 1
            and str(active[0].get("job_id")) == str(trigger_job_id)
        ):
            if trigger_exit_code is None:
                warnings.append(
                    "Trigger job is the only active effective row but --trigger-exit-code was not "
                    "provided; using state='unknown' for finality inference."
                )
                active[0]["state"] = JOB_STATE_UNKNOWN
            else:
                active[0]["state"] = JOB_STATE_COMPLETED if int(trigger_exit_code) == 0 else JOB_STATE_FAILED

        counts = {"total": len(rows)}
        for state in (JOB_STATE_PENDING, JOB_STATE_RUNNING, JOB_STATE_COMPLETED, JOB_STATE_FAILED, JOB_STATE_UNKNOWN):
            counts[state] = sum(1 for row in rows if row["state"] == state)
        terminal = counts[JOB_STATE_PENDING] + counts[JOB_STATE_RUNNING] == 0
        event = None
        if terminal:
            failed = counts[JOB_STATE_FAILED] + counts[JOB_STATE_UNKNOWN] > 0
            event = EVENT_COLLECTION_FAILED if failed else EVENT_COLLECTION_COMPLETED
        return CollectionFinality(terminal, event, counts, rows, warnings)

    def build_collection_report(
        self,
        collection: Collection,
        trigger_job_id: str,
        finality: CollectionFinality,
        cfg: Optional[CollectionFinalConfig] = None,
    ) -> Dict[str, Any]:
        """Build deterministic structured report for a terminal collection."""
        cfg = cfg or self.settings(collection).collection_final
        analysis = collection.analyze_status_by_params(
            attempt_mode=cfg.attempt_mode,
            min_support=cfg.min_support,
            top_k=cfg.top_k,
        )
        failed_jobs = []
        for row in finality.effective_rows:
            if row["state"] not in (JOB_STATE_FAILED, JOB_STATE_UNKNOWN):
                continue
            output_path = row.get("output_path")
            failed_jobs.append(
                {
                    "job_name": row.get("job_name"),
                    "job_id": row.get("job_id"),
                    "state": row.get("state"),
                    "output_path": output_path,
                    "output_tail": (
                        _read_output_tail(Path(str(output_path)), cfg.include_failed_output_tail_lines)
                        if output_path
                        else None
                    ),
                }
            )

        counts = finality.counts
        if counts[JOB_STATE_FAILED] + counts[JOB_STATE_UNKNOWN] > 0:
            recommendations = [
                f"Review failed/unknown jobs and consider: slurmkit resubmit {collection.name} --filter failed",
                f"Run detailed parameter analysis locally: slurmkit collections analyze {collection.name}",
            ]
        else:
            recommendations = [
                "All jobs completed successfully.",
                "Review top stable parameter values from the report before launching the next sweep.",
            ]

        return {
            "collection_name": collection.name,
            "generated_at": now_iso(),
            "trigger_job_id": trigger_job_id,
            "attempt_mode": cfg.attempt_mode,
            "summary": {
                "total_jobs": counts["total"],
                "counts": {
                    state: counts[state]
                    for state in (JOB_STATE_COMPLETED, JOB_STATE_FAILED, JOB_STATE_UNKNOWN, JOB_STATE_RUNNING, JOB_STATE_PENDING)
                },
                "terminal": finality.terminal,
            },
            "failed_jobs": failed_jobs,
            "top_risky_values": analysis.get("top_risky_values", []),
            "top_stable_values": analysis.get("top_stable_values", []),
            "analysis_metadata": analysis.get("metadata", {}),
            "recommendations": recommendations,
            "effective_rows": finality.effective_rows,
        }

    def build_collection_final_payload(
        self,
        collection: Collection,
        event: str,
        trigger_job_id: str,
        report: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Build canonical payload for collection-final events."""
        return _envelope(
            event,
            job={"job_id": trigger_job_id, "job_name": os.environ.get("SLURM_JOB_NAME")},
            collection=_collection_summary(collection),
            context_source="collection_match",
            collection_report=report,
            trigger_job_id=trigger_job_id,
            ai_status="disabled",
            ai_summary=None,
        )

    @staticmethod
    def compute_collection_final_fingerprint(
        collection_name: str,
        event: str,
        effective_rows: List[Dict[str, Any]],
    ) -> str:
        """Compute stable fingerprint for deduplicating collection-final sends."""
        snapshot = sorted(
            ({"job_name": row.get("job_name"), "job_id": row.get("job_id"), "state": row.get("state")} for row in effective_rows),
            key=lambda item: (str(item["job_name"]), str(item["job_id"])),
        )
        encoded = json.dumps(
            {"collection": collection_name, "event": event, "snapshot": snapshot},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def collection_final_skip_reason(collection: Collection, event: str, fingerprint: str) -> Optional[str]:
        """Why this terminal snapshot must not be sent again (None = send it)."""
        meta = _mapping(_mapping(collection.notifications).get("collection_final"))
        if meta.get("last_event") == event and meta.get("last_fingerprint") == fingerprint:
            return "Skipping notification: collection-final notification for this terminal snapshot was already sent."
        claim = _mapping(meta.get("claim"))
        if claim.get("fingerprint") == fingerprint:
            claimed_at = parse_ts(claim.get("claimed_at"))
            if claimed_at is not None and (now() - claimed_at).total_seconds() < CLAIM_TTL_SECONDS:
                return (
                    "Skipping notification: another trigger "
                    f"(job {claim.get('trigger_job_id')}) is already sending this collection-final notification."
                )
        return None

    @staticmethod
    def claim_collection_final(collection: Collection, event: str, fingerprint: str, trigger_job_id: str) -> None:
        """Record that ``trigger_job_id`` is sending this snapshot (call under the lock)."""
        _final_meta(collection)["claim"] = {
            "event": event,
            "fingerprint": fingerprint,
            "trigger_job_id": trigger_job_id,
            "claimed_at": now_iso(),
        }
        collection._touch()

    @staticmethod
    def finish_collection_final(
        collection: Collection,
        event: str,
        fingerprint: str,
        trigger_job_id: str,
        *,
        sent: bool,
    ) -> None:
        """Release our claim and, when ``sent``, persist the de-duplication marker."""
        meta = _final_meta(collection)
        claim = _mapping(meta.get("claim"))
        if claim.get("fingerprint") == fingerprint and claim.get("trigger_job_id") == trigger_job_id:
            meta.pop("claim", None)
        if sent:
            meta.update(
                last_event=event,
                last_fingerprint=fingerprint,
                sent_at=now_iso(),
                trigger_job_id=trigger_job_id,
            )
        collection._touch()

    # ---------------------------------------------------------------- callbacks

    def _load_callback(self, callback_path: str) -> Callable[[Dict[str, Any]], Any]:
        """Load a callback from ``module.path:function`` or ``path/to/file.py:function``.

        Module paths are imported with the project root on ``sys.path``; file
        paths are relative to the project root.
        """
        target, _, func_name = str(callback_path).rpartition(":")
        target, func_name = target.strip(), func_name.strip()
        if not target or not func_name:
            raise NotificationConfigError(
                "Callback must use 'module.path:function_name' or 'path/to/file.py:function_name' format."
            )
        if target.endswith(".py"):
            path = Path(target).expanduser()
            path = path if path.is_absolute() else self._project_root / path
            if not path.is_file():
                raise NotificationConfigError(f"Callback file '{path}' does not exist.")
            module_name = "_slurmkit_callback_" + hashlib.sha1(str(path.resolve()).encode()).hexdigest()[:12]
            module = sys.modules.get(module_name)
            if module is None:
                spec = importlib.util.spec_from_file_location(module_name, path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                sys.modules[module_name] = module
        else:
            root = str(self._project_root.resolve())
            if root not in sys.path:
                sys.path.append(root)
            module = importlib.import_module(target)

        callback = getattr(module, func_name, None)
        if callback is None:
            raise NotificationConfigError(f"Callback '{func_name}' not found in '{target}'.")
        if not callable(callback):
            raise NotificationConfigError(f"Callback '{callback_path}' is not callable.")
        return callback

    def run_ai_callback(
        self,
        scope: str,
        data: Dict[str, Any],
        collection: Optional[Collection] = None,
    ) -> Tuple[Optional[str], str, Optional[str]]:
        """Run the optional ``notifications.<scope>.ai`` callback (scope: job / collection_final).

        Returns:
            (ai_summary_markdown, ai_status, warning_message)
        """
        ai_cfg = _mapping(_mapping(self.settings(collection).raw.get(scope)).get("ai"))
        if not ai_cfg.get("enabled", False):
            return None, "disabled", None
        callback_path = str(ai_cfg.get("callback") or "").strip()
        if not callback_path:
            return None, "unavailable", "AI callback is enabled but callback path is empty."
        try:
            output = self._load_callback(callback_path)(copy.deepcopy(data))
        except Exception as exc:
            return None, "unavailable", f"AI callback failed: {exc}"
        if isinstance(output, dict):
            summary = "```json\n" + json.dumps(output, indent=2, default=str) + "\n```"
        else:
            summary = str(output).strip()
        if not summary:
            return None, "unavailable", "AI callback returned empty output."
        return summary, "available", None

    # ----------------------------------------------------------------- delivery

    @staticmethod
    def _with_retries(route: NotificationRoute, send_once: Callable[[], Optional[int]]) -> DeliveryResult:
        """Call ``send_once`` up to ``route.max_attempts`` times with exponential backoff."""
        attempts = 0
        while True:
            attempts += 1
            try:
                status = send_once()
            except _SendError as exc:
                if not exc.retryable or attempts >= route.max_attempts:
                    return DeliveryResult(
                        route_name=route.name,
                        route_type=route.route_type,
                        success=False,
                        attempts=attempts,
                        status_code=exc.status,
                        error=str(exc),
                    )
                delay = route.backoff_seconds * (2 ** (attempts - 1))
                if exc.retry_after is not None:
                    delay = max(delay, min(exc.retry_after, MAX_RETRY_AFTER_SECONDS))
                time.sleep(delay)
                continue
            return DeliveryResult(
                route_name=route.name,
                route_type=route.route_type,
                success=True,
                attempts=attempts,
                status_code=status,
            )

    def _send_json(self, route: NotificationRoute, body: Dict[str, Any]) -> DeliveryResult:
        """POST JSON to a webhook/chat route."""
        if requests is None:
            return DeliveryResult(route.name, route.route_type, False, 0, error="requests dependency is not available")
        headers = {"Content-Type": "application/json", **route.headers}

        def send_once() -> int:
            try:
                response = requests.post(route.url, json=body, headers=headers, timeout=route.timeout_seconds)
            except requests.RequestException as exc:
                raise _SendError(str(exc)) from exc
            status = response.status_code
            if 200 <= status < 300:
                return status
            excerpt = (response.text or "").strip()[:200]
            raise _SendError(
                f"HTTP {status}: {excerpt}" if excerpt else f"HTTP {status}",
                status=status,
                # 4xx is final except rate limiting (429) and request timeout (408).
                retryable=status >= 500 or status in (408, 429),
                retry_after=_retry_after(response),
            )

        return self._with_retries(route, send_once)

    def _send_email(self, route: NotificationRoute, subject: str, body: str) -> DeliveryResult:
        """Send a plain-text email through SMTP."""
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = route.email_from
        message["To"] = ", ".join(route.email_to)
        message.set_content(body)

        def send_once() -> None:
            try:
                if route.smtp_ssl:
                    conn = smtplib.SMTP_SSL(route.smtp_host, route.smtp_port, timeout=route.timeout_seconds)
                else:
                    conn = smtplib.SMTP(route.smtp_host, route.smtp_port, timeout=route.timeout_seconds)
                with conn:
                    if not route.smtp_ssl:
                        conn.ehlo()
                        if route.smtp_starttls:
                            conn.starttls()
                            conn.ehlo()
                    if route.smtp_username and route.smtp_password:
                        conn.login(route.smtp_username, route.smtp_password)
                    conn.send_message(message)
            except (smtplib.SMTPException, OSError) as exc:
                raise _SendError(str(exc)) from exc

        return self._with_retries(route, send_once)

    def dispatch(
        self,
        payload: Dict[str, Any],
        routes: List[NotificationRoute],
        dry_run: bool = False,
    ) -> List[DeliveryResult]:
        """Format ``payload`` for each route and deliver it (or only format, on dry run)."""
        results = []
        for route in routes:
            route_payload = copy.deepcopy(payload)
            route_payload["meta"] = {
                **(route_payload.get("meta") or {}),
                "route_name": route.name,
                "route_type": route.route_type,
            }
            overrides: Dict[str, str] = {}
            warning: Optional[str] = None
            if route.route_type != "webhook":
                overrides, warning = apply_formatter_callback(
                    payload=route_payload,
                    callback_loader=self._load_callback,
                    callback_path=route.formatter_callback,
                )

            if dry_run:
                result = DeliveryResult(route.name, route.route_type, True, 0, dry_run=True)
            elif route.route_type == "webhook":
                result = self._send_json(route, route_payload)
            elif route.route_type in CHAT_MESSAGE_LIMITS:
                limit = CHAT_MESSAGE_LIMITS[route.route_type]
                text = (
                    truncate_message(overrides["chat"], limit)
                    if "chat" in overrides
                    else fit_chat_message(route_payload, limit)
                )
                key = "content" if route.route_type == "discord" else "text"
                result = self._send_json(route, {key: text})
            else:
                result = self._send_email(
                    route,
                    overrides.get("email_subject", render_default_email_subject(route_payload)),
                    overrides.get("email_body", render_default_email_body(route_payload)),
                )
            result.warning = warning
            results.append(result)
        return results
