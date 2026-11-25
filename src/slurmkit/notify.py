"""Notifications: routes, events and at-most-once sending (design, section 7).

Routes are ``[[notify.routes]]`` tables in the user's config (``~/.config/slurmkit/config.toml``,
never in git) and in the project's ``.slurmkit/config.toml``; project routes add to the user's::

    [[notify.routes]]
    type = "slack"                      # slack | discord | webhook | command
    url_env = "SLACK_WEBHOOK_URL"       # or url = "https://hooks.slack.com/..."
    events = ["final", "job_failed"]    # the default

    [[notify.routes]]
    type = "command"                    # message on stdin, details in SLURMKIT_* variables
    command = 'mail -s "$SLURMKIT_SUBJECT" me@example.org'

Events:

- ``final``: every latest attempt of a collection has ended. Sent once per *epoch* (the set of
  latest attempts' job ids), so a resubmit gets its own ``final``.
- ``job_failed``: a command returned non-zero (not a kill by SLURM; those are in ``final``).
  At most :data:`FAILURE_SLOTS` per submission, so one bug failing 1,000 tasks sends 5 messages.

Every send is a claim first (``@notify~<event>~<key>``), so each event is sent at most once,
then the outcome is published as ``@notify~result~<hash>``.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

try:  # Python 3.11+
    import tomllib as _toml
except ModuleNotFoundError:  # pragma: no cover - Python 3.10
    import tomli as _toml  # type: ignore[no-redef]

from . import facts
from ._version import __version__
from .fold import Snapshot, status_rank
from .project import ConfigError, Project
from .store import _Base as FactStore

__all__ = [
    "EVENTS",
    "FAILURE_SLOTS",
    "Route",
    "final_epoch",
    "mode",
    "routes",
    "send_due",
    "send_final",
    "send_job_failed",
    "send_test",
    "sent_notifications",
    "user_config_path",
]

EVENTS = ("final", "job_failed")
ROUTE_TYPES = ("slack", "discord", "webhook", "command")
FAILURE_SLOTS = 5
_TIMEOUT = 15.0


# --------------------------------------------------------------------------- configuration


def user_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "slurmkit" / "config.toml"


def _user_notify() -> Mapping[str, Any]:
    path = user_config_path()
    if not path.is_file():
        return {}
    try:
        config = _toml.loads(path.read_text())
    except (OSError, _toml.TOMLDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from None
    return config.get("notify") or {}


@dataclass(frozen=True)
class Route:
    name: str
    type: str
    events: tuple[str, ...]
    url: str | None = None
    url_env: str | None = None
    command: str | None = None
    origin: str = ""

    def target(self) -> str:
        if self.type == "command":
            return self.command or ""
        if self.url:
            return self.url
        value = os.environ.get(self.url_env or "", "").strip()
        if not value:
            raise RuntimeError(f"environment variable {self.url_env} is not set")
        if not _is_http(value):
            raise RuntimeError(f"environment variable {self.url_env} does not hold an http(s):// URL")
        return value

    def describe(self) -> str:
        where = self.command if self.type == "command" else (f"${self.url_env}" if self.url_env else _redact(self.url or ""))
        return f"{self.name} ({self.type}: {where}; events: {', '.join(self.events)})"


def _is_http(url: str) -> bool:
    return url.startswith(("https://", "http://")) and not any(c.isspace() for c in url)


def _redact(url: str) -> str:
    """Webhook URLs are secrets: show only the scheme and host."""
    head, sep, rest = url.partition("://")
    host = (rest if sep else head).split("/")[0]
    return f"{head}://{host}/…" if sep else f"{host}/…"


def _scrub(message: str, url: str) -> str:
    """Remove a webhook URL, or its path (the secret part), from an error message."""
    if not url:
        return message
    message = message.replace(url, _redact(url))
    path = url.partition("://")[2].partition("/")[2]
    for piece in (path, path.strip(), path.split()[0] if path.split() else ""):
        if len(piece) >= 4:
            message = message.replace(piece, "…")
    return message


def _parse_routes(table: Any, origin: str) -> list[Route]:
    if table is None:
        return []
    if not isinstance(table, list):
        raise ConfigError(f"{origin}: [notify] routes must be an array of tables ([[notify.routes]]).")
    out = []
    for i, r in enumerate(table):
        if not isinstance(r, Mapping):
            raise ConfigError(f"{origin}: notify route {i + 1} must be a table.")
        unknown = set(r) - {"name", "type", "url", "url_env", "command", "events"}
        if unknown:
            raise ConfigError(f"{origin}: notify route {i + 1}: unknown key(s) {', '.join(sorted(unknown))}.")
        kind = r.get("type")
        if kind not in ROUTE_TYPES:
            raise ConfigError(f"{origin}: notify route {i + 1}: type must be one of {', '.join(ROUTE_TYPES)}.")
        events = tuple(r.get("events") or EVENTS)
        bad = [e for e in events if e not in EVENTS]
        if bad:
            raise ConfigError(f"{origin}: notify route {i + 1}: unknown event(s) {', '.join(bad)}; use {', '.join(EVENTS)}.")
        if kind == "command":
            if not r.get("command"):
                raise ConfigError(f"{origin}: notify route {i + 1}: a command route needs command = \"...\".")
        elif bool(r.get("url")) == bool(r.get("url_env")):
            raise ConfigError(f"{origin}: notify route {i + 1}: give exactly one of url or url_env.")
        elif r.get("url") and not _is_http(str(r["url"]).strip()):
            raise ConfigError(f"{origin}: notify route {i + 1}: url must start with https:// (and contain no spaces).")
        out.append(Route(str(r.get("name") or f"{kind}{i + 1}"), kind, events, r.get("url"), r.get("url_env"), r.get("command"), origin))
    return out


def routes(project: Project | None, event: str | None = None) -> list[Route]:
    """Routes from the user config, then the project config; only those for ``event`` if given."""
    found = _parse_routes(_user_notify().get("routes"), str(user_config_path()))
    if project is not None:
        found += _parse_routes((project.notify or {}).get("routes"), str(project.root / ".slurmkit" / "config.toml"))
    names: dict[str, int] = {}
    unique = []
    for r in found:  # make names unique (user and project may both have "slack1")
        n = names.get(r.name, 0)
        names[r.name] = n + 1
        unique.append(r if n == 0 else Route(f"{r.name}-{n + 1}", r.type, r.events, r.url, r.url_env, r.command, r.origin))
    return [r for r in unique if event is None or event in r.events]


def mode(project: Project | None) -> str:
    """``"job"`` (jobs and the finalizer send) or ``"login"`` (commands run on a login node send)."""
    value = ((project.notify if project else {}) or {}).get("from") or _user_notify().get("from") or "job"
    if value not in ("job", "login"):
        raise ConfigError(f"[notify] from must be \"job\" or \"login\", not {value!r}.")
    return value


# --------------------------------------------------------------------------- sending


def _post(url: str, payload: Mapping[str, Any]) -> None:
    data = json.dumps(payload).encode()
    try:
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", "User-Agent": f"slurmkit/{__version__}"})
    except ValueError:
        raise RuntimeError(f"invalid webhook URL {_redact(url)}") from None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
                resp.read()
            return
        except ValueError:  # http.client.InvalidURL and similar: never echo the URL
            raise RuntimeError(f"invalid webhook URL {_redact(url)}") from None
        except urllib.error.HTTPError as exc:
            if exc.code in (408, 429, 500, 502, 503, 504) and attempt < 2:
                try:
                    wait = float(exc.headers.get("Retry-After") or 2)
                except ValueError:
                    wait = 2.0
                time.sleep(min(max(wait, 0.5), 10.0))
                continue
            body = exc.read().decode(errors="replace")[:200]
            raise RuntimeError(f"HTTP {exc.code}: {body}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < 2:
                time.sleep(2)
                continue
            raise RuntimeError(f"cannot reach {_redact(url)}: {getattr(exc, 'reason', exc)}") from None


def _fenced(subject: str, body: str, limit: int, bold: str) -> str:
    head = f"{bold}{subject}{bold}"
    if not body:
        return head[:limit]
    room = limit - len(head) - len("\n```\n```") - 1
    if len(body) > room:
        body = "…" + body[-max(room - 1, 0):]
    return f"{head}\n```\n{body}\n```"


def deliver(route: Route, event: Mapping[str, Any]) -> None:
    subject, text = event["subject"], event.get("text", "")
    if route.type == "slack":
        _post(route.target(), {"text": _fenced(subject, text, 39000, "*")})
    elif route.type == "discord":
        _post(route.target(), {"content": _fenced(subject, text, 2000, "**")})
    elif route.type == "webhook":
        _post(route.target(), dict(event))
    else:
        env = {**os.environ, "SLURMKIT_EVENT": event["event"], "SLURMKIT_SUBJECT": subject,
               "SLURMKIT_EVENT_JSON": json.dumps(event, default=str)}
        for key in ("collection", "run", "attempt", "status", "log"):
            if event.get(key) is not None:
                env[f"SLURMKIT_{key.upper()}"] = str(event[key])
        proc = subprocess.run(route.target(), shell=True, input=f"{subject}\n\n{text}\n", text=True, env=env,
                              capture_output=True, timeout=120)
        if proc.returncode != 0:
            raise RuntimeError(f"command exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[-200:]}")


def _send(event: Mapping[str, Any], targets: Iterable[Route]) -> dict[str, str]:
    outcome = {}
    for route in targets:
        try:
            deliver(route, event)
            outcome[route.name] = "sent"
        except Exception as exc:  # one failing route never stops the others
            url = route.url or (os.environ.get(route.url_env or "", "") if route.type != "command" else "")
            outcome[route.name] = "error: " + (_scrub(str(exc), url) if route.type != "command" else str(exc))
    return outcome


def _claim_and_send(store: FactStore, event_name: str, key: str, event: dict, targets: list[Route]) -> dict[str, str] | None:
    """Claim the event, send it, record the outcome. ``None`` if someone else claimed it first."""
    claim = facts.notify(event_name, key)
    won, _ = store.claim_json(claim, {"subject": event["subject"], "host": socket.gethostname().split(".")[0], "pid": os.getpid(), "time": time.time()})
    if not won:
        return None
    outcome = _send(event, targets)
    store.publish_json(facts.notify("result", hashlib.sha1(claim.encode()).hexdigest()[:16]),
                       {"claim": claim, "event": event_name, "outcome": outcome, "time": time.time()})
    return outcome


def sent_notifications(store: FactStore) -> list[dict[str, Any]]:
    """Recorded outcomes, newest last (for ``status``)."""
    out = []
    for name in store.names():
        f = facts.parse(name)
        if f is not None and f.kind == "notify" and f.event == "result":
            body = store.read_json(name)
            if isinstance(body, dict):
                out.append(body)
    return sorted(out, key=lambda b: b.get("time") or 0)


# --------------------------------------------------------------------------- events


def _host() -> str:
    return socket.gethostname().split(".")[0]


def final_epoch(snapshot: Snapshot) -> str | None:
    """A key for "this set of latest attempts": changes when any run is resubmitted."""
    ids = sorted(f"{st.run}={st.job_id}" for st in snapshot.runs.values() if st.attempt is not None and st.job_id)
    if not ids:
        return None
    return hashlib.sha1("\n".join(ids).encode()).hexdigest()[:16]


def finished(snapshot: Snapshot) -> bool:
    """The scheduler answered, at least one run was submitted, and none is still being submitted,
    queued or running. Without the scheduler's answer, runs it was not asked about fold to
    ``unknown``, which says nothing about whether they ended."""
    if not snapshot.scheduler_ok:
        return False
    submitted = [st for st in snapshot.runs.values() if st.attempt is not None]
    still_running_orphans = any(st.active for st in snapshot.orphan_runs.values())  # removed from the definition
    return bool(submitted) and not any(st.active for st in submitted) and not still_running_orphans


def final_event(snapshot: Snapshot, store: FactStore | None = None) -> dict[str, Any]:
    c = snapshot.collection
    submitted = [st for st in snapshot.runs.values() if st.attempt is not None]
    counts: dict[str, int] = {}
    for st in submitted:
        key = st.cause if st.phase == "final" else st.phase
        counts[key] = counts.get(key, 0) + 1
    ok = counts.get("ok", 0)
    bad = [st for st in submitted if not st.ok]
    subject = f"slurmkit: {c.name} finished, " + (f"all {ok} ok" if not bad else f"{ok} ok, {len(bad)} not ok")
    counts = dict(sorted(counts.items(), key=lambda kv: status_rank(kv[0])))
    lines = ["  ".join(f"{k} {v}" for k, v in counts.items())]
    if bad:
        lines.append("")
        for st in bad[:15]:
            what = st.cause or st.phase
            code = f" (exit {st.exit_code})" if st.exit_code not in (None, 0) else ""
            lines.append(f"{st.run}: {what}{code}, attempt {st.attempt}, job {st.job_id}")
        if len(bad) > 15:
            lines.append(f"... and {len(bad) - 15} more")
        causes = sorted({st.cause for st in bad if st.cause}, key=status_rank)
        if causes:
            lines.append("")
            lines.append(f"Resubmit: slurmkit resubmit {c.name} --cause {','.join(causes)}")
    if store is not None:
        tokens = {(st.intent or {}).get("token") for st in submitted}
        suppressed = 0
        for token in tokens:
            if token and store.exists(facts.notify("job_failed_slot", f"{token}.s{FAILURE_SLOTS - 1}")):
                suppressed += 1
        if suppressed:
            lines.append(f"(failure messages were capped at {FAILURE_SLOTS} per submission)")
    return {
        "event": "final",
        "collection": c.name,
        "subject": subject,
        "text": "\n".join(lines),
        "counts": counts,
        "failed": [{"run": st.run, "cause": st.cause, "phase": st.phase, "exit_code": st.exit_code, "attempt": st.attempt, "job_id": st.job_id} for st in bad],
        "host": _host(),
        "time": time.time(),
    }


def send_final(project: Project | None, snapshot: Snapshot, store: FactStore) -> tuple[str, dict[str, str] | None]:
    """("sent", outcome) | ("already sent", None) | ("not finished", None) | ("no routes", None)."""
    if not finished(snapshot):
        return "not finished", None
    targets = routes(project, "final")
    if not targets:
        return "no routes", None
    epoch = final_epoch(snapshot)
    if epoch is None:
        return "not finished", None
    outcome = _claim_and_send(store, "final", epoch, final_event(snapshot, store), targets)
    return ("already sent", None) if outcome is None else ("sent", outcome)


def _tail(path: str | None, lines: int = 30) -> str:
    if not path or path.startswith("/dev/"):
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 16384))
            text = f.read().decode(errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def describe_status(status: str) -> str:
    """``exit 3``; ``exit 137: killed by SIGKILL, often out of memory``; ``setup failed``."""
    if status == "setup":
        return "setup failed"
    try:
        code = int(status)
    except ValueError:
        return f"exit {status}"
    if 128 < code < 128 + 65:
        try:
            name = signal.Signals(code - 128).name
        except ValueError:
            name = f"signal {code - 128}"
        hint = ", often out of memory" if name == "SIGKILL" else ""
        return f"exit {code}: killed by {name}{hint}"
    return f"exit {code}"


def send_job_failed(
    project: Project | None,
    store: FactStore,
    *,
    collection: str,
    run: str,
    attempt: int,
    restart: int,
    status: str,
    token: str,
    log: str | None = None,
    host: str | None = None,
    job_id: str | None = None,
) -> tuple[str, dict[str, str] | None]:
    """At most once per failure, at most :data:`FAILURE_SLOTS` per submission (token)."""
    targets = routes(project, "job_failed")
    if not targets:
        return "no routes", None
    won, _ = store.claim_json(facts.notify("job_failed", f"{run}.a{attempt}.r{restart}"), {"host": _host(), "time": time.time()})
    if not won:
        return "already sent", None
    for k in range(FAILURE_SLOTS):
        name = facts.notify("job_failed_slot", f"{token}.s{k}")
        won, _ = store.claim_json(name, {"run": run, "attempt": attempt, "time": time.time()})
        if won:
            break
    else:
        return "suppressed", None
    what = describe_status(status)
    tail = _tail(log)
    event = {
        "event": "job_failed",
        "collection": collection,
        "run": run,
        "attempt": attempt,
        "restart": restart,
        "status": status,
        "job_id": job_id,
        "subject": f"slurmkit: {collection}/{run} failed ({what}; attempt {attempt})",
        "text": (f"node {host}  job {job_id}  log {log}\n\n" if host or job_id else "") + tail,
        "log": log,
        "host": host or _host(),
        "time": time.time(),
    }
    if k == FAILURE_SLOTS - 1:
        event["text"] += f"\n\n(last failure message for submission {token}; the final summary has the rest)"
    outcome = _send(event, targets)
    store.publish_json(facts.notify("result", hashlib.sha1(f"{run}.a{attempt}.r{restart}".encode()).hexdigest()[:16]),
                       {"claim": facts.notify("job_failed", f"{run}.a{attempt}.r{restart}"), "event": "job_failed", "outcome": outcome, "time": time.time()})
    return "sent", outcome


def send_due(project: Project, snapshot: Snapshot, store: FactStore) -> list[str]:
    """``notify_from = "login"``: send failures and the final summary that are due, once each."""
    messages = []
    if routes(project, "job_failed"):
        for st in snapshot.runs.values():
            if st.phase != "final" or st.cause not in ("error", "setup") or st.attempt is None:
                continue
            intent = st.intent or {}
            status = "setup" if st.cause == "setup" else str(st.exit_code if st.exit_code is not None else "?")
            result, _ = send_job_failed(project, store, collection=snapshot.collection.name, run=st.run, attempt=st.attempt,
                                        restart=st.restart, status=status, token=str(intent.get("token") or "unknown"),
                                        log=intent.get("log"), job_id=st.job_id)
            if result == "sent":
                messages.append(f"sent job_failed for {st.run}")
    result, _ = send_final(project, snapshot, store)
    if result == "sent":
        messages.append("sent the final summary")
    return messages


def send_test(project: Project | None, only: str | None = None) -> dict[str, str]:
    targets = [r for r in routes(project) if only is None or r.name == only]
    event = {"event": "test", "collection": None, "subject": "slurmkit: test notification",
             "text": f"from {_host()} at {time.strftime('%Y-%m-%d %H:%M:%S')}", "host": _host(), "time": time.time()}
    return _send(event, targets)
