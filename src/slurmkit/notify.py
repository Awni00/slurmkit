"""Notifications: one summary per submission, sent when its jobs have ended (design, section 7).

Routes are ``[[notify.routes]]`` tables in the user's config (``~/.config/slurmkit/config.toml``,
never in git) and in the project's ``.slurmkit/config.toml``; project routes add to the user's::

    [[notify.routes]]
    type = "slack"                      # slack | discord | webhook | command
    url_env = "SLACK_WEBHOOK_URL"       # or url = "https://hooks.slack.com/..."

    [[notify.routes]]
    type = "command"                    # message on stdin, details in SLURMKIT_* variables
    command = 'mail -s "$SLURMKIT_SUBJECT" me@example.org'

The finalizer job of a submission (see :mod:`slurmkit.finalizer`) sends its summary. It claims
``@notify~final~<token>`` first, so the summary is sent at most once, and publishes the outcome
as ``@notify~result~<hash>``. Anything more specific (a message per failure, a digest) is a
script over ``slurmkit.load(...)`` or a ``command`` route.
"""

from __future__ import annotations

import hashlib
import json
import os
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
    "Route",
    "routes",
    "send_summary",
    "send_test",
    "sent_notifications",
    "summary_event",
    "user_config_path",
]

ROUTE_TYPES = ("slack", "discord", "webhook", "command")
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
        config = _toml.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, _toml.TOMLDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from None
    table = config.get("notify") or {}
    if not isinstance(table, Mapping):
        raise ConfigError(f"{path}: notify must be a table ([notify] or [[notify.routes]]).")
    return table


@dataclass(frozen=True)
class Route:
    name: str
    type: str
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
        if self.type == "command":  # the command may carry a token: show its program only
            words = (self.command or "").split()
            where = (words[0] + (" …" if len(words) > 1 else "")) if words else ""
        else:
            where = f"${self.url_env}" if self.url_env else _redact(self.url or "")
        return f"{self.name} ({self.type}: {where})"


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
        unknown = set(r) - {"name", "type", "url", "url_env", "command"}
        if unknown:
            raise ConfigError(f"{origin}: notify route {i + 1}: unknown key(s) {', '.join(sorted(unknown))}.")
        kind = r.get("type")
        if kind not in ROUTE_TYPES:
            raise ConfigError(f"{origin}: notify route {i + 1}: type must be one of {', '.join(ROUTE_TYPES)}.")
        if kind == "command":
            if not r.get("command"):
                raise ConfigError(f"{origin}: notify route {i + 1}: a command route needs command = \"...\".")
        elif bool(r.get("url")) == bool(r.get("url_env")):
            raise ConfigError(f"{origin}: notify route {i + 1}: give exactly one of url or url_env.")
        elif r.get("url") and not _is_http(str(r["url"]).strip()):
            raise ConfigError(f"{origin}: notify route {i + 1}: url must start with https:// (and contain no spaces).")
        out.append(Route(str(r.get("name") or f"{kind}{i + 1}"), kind, r.get("url"), r.get("url_env"), r.get("command"), origin))
    return out


def routes(project: Project | None) -> list[Route]:
    """Routes from the user config, then the project config."""
    found = _parse_routes(_user_notify().get("routes"), str(user_config_path()))
    if project is not None:
        table = project.notify or {}
        where = str(project.root / ".slurmkit" / "config.toml")
        if not isinstance(table, Mapping):
            raise ConfigError(f"{where}: notify must be a table ([notify] or [[notify.routes]]).")
        found += _parse_routes(table.get("routes"), where)
    names: dict[str, int] = {}
    unique = []
    for r in found:  # make names unique (user and project may both have "slack1")
        n = names.get(r.name, 0)
        names[r.name] = n + 1
        unique.append(r if n == 0 else Route(f"{r.name}-{n + 1}", r.type, r.url, r.url_env, r.command, r.origin))
    return unique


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
            reason = getattr(exc, "reason", exc)
            if isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError):
                # The request may have arrived; sending it again could post the message twice.
                raise RuntimeError(f"no answer from {_redact(url)} within {_TIMEOUT:g}s (the message may have arrived)") from None
            if attempt < 2:
                time.sleep(2)
                continue
            raise RuntimeError(f"cannot reach {_redact(url)}: {reason}") from None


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
        for key in ("collection", "token"):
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


# --------------------------------------------------------------------------- the summary


def _host() -> str:
    return socket.gethostname().split(".")[0]


def summary_event(snapshot: Snapshot, token: str | None = None) -> dict[str, Any]:
    """The summary of one submission (``token``), or of every submitted run (``None``)."""
    c = snapshot.collection
    submitted = [st for st in snapshot.runs.values() if st.attempt is not None]
    mine = [st for st in submitted if token is None or (st.intent or {}).get("token") == token]
    others_active = sum(1 for st in submitted if st not in mine and st.active)
    counts: dict[str, int] = {}
    for st in mine:
        counts[st.status] = counts.get(st.status, 0) + 1
    counts = dict(sorted(counts.items(), key=lambda kv: status_rank(kv[0])))
    ok = counts.get("ok", 0)
    bad = [st for st in mine if st.failed]
    active = [st for st in mine if not st.phase == "final"]
    if bad or active:
        verdict = ", ".join(f"{v} {k}" for k, v in counts.items())
    else:
        verdict = f"all {ok} ok"
    subject = f"slurmkit: {c.name} " + ("submission ended" if token else "summary") + f", {verdict}"
    lines = ["  ".join(f"{k} {v}" for k, v in counts.items())]
    if bad:
        lines.append("")
        for st in bad[:15]:
            code = f" (exit {st.exit_code})" if st.exit_code not in (None, 0) else ""
            lines.append(f"{st.run}: {st.status}{code}, attempt {st.attempt}, job {st.job_id}")
        if len(bad) > 15:
            lines.append(f"... and {len(bad) - 15} more")
        statuses = sorted({st.status for st in bad}, key=status_rank)
        lines.append("")
        lines.append(f"Resubmit: slurmkit resubmit {c.name} --status {','.join(statuses)}")
    if others_active:
        lines.append("")
        lines.append(f"{others_active} run(s) of other submissions of {c.name} are still active.")
    if not snapshot.scheduler_ok:
        lines.append("(SLURM did not answer; states may be out of date.)")
    return {
        "event": "final",
        "collection": c.name,
        "token": token,
        "subject": subject,
        "text": "\n".join(lines),
        "counts": counts,
        "failed": [{"run": st.run, "status": st.status, "exit_code": st.exit_code, "attempt": st.attempt, "job_id": st.job_id} for st in bad],
        "others_active": others_active,
        "host": _host(),
        "time": time.time(),
    }


def send_summary(project: Project | None, snapshot: Snapshot, store: FactStore, token: str | None = None) -> dict[str, str] | None:
    """Send the summary to every route; with ``token``, at most once (``None`` if already sent).
    Returns each route's outcome (``{}`` without routes)."""
    targets = routes(project)
    if not targets:
        return {}
    event = summary_event(snapshot, token)
    if token is None:
        outcome = _send(event, targets)
        store.publish_json(facts.notify("result", hashlib.sha1(f"manual{time.time()}{os.getpid()}".encode()).hexdigest()[:16]),
                           {"claim": None, "event": "final", "outcome": outcome, "time": time.time()})
        return outcome
    return _claim_and_send(store, "final", token, event, targets)


def send_test(project: Project | None, only: str | None = None) -> dict[str, str]:
    targets = [r for r in routes(project) if only is None or r.name == only]
    event = {"event": "test", "collection": None, "subject": "slurmkit: test notification",
             "text": f"from {_host()} at {time.strftime('%Y-%m-%d %H:%M:%S')}", "host": _host(), "time": time.time()}
    return _send(event, targets)
