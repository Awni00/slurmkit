"""Regression tests for notification race, locking, routing and delivery fixes."""

from __future__ import annotations

import threading

import pytest
import yaml

import slurmkit.collections as collections_module
import slurmkit.notifications as notifications_module
from slurmkit.collections import Collection, CollectionManager
from slurmkit.config import get_config
from slurmkit.notifications import NotificationRoute, NotificationService
from slurmkit.workflows.notifications import run_collection_final_notification, run_job_notification

WEBHOOK = {"name": "hook", "type": "webhook", "url": "https://example.invalid/hook"}


class _Response:
    def __init__(self, status_code=200, text="", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}


class _FakeTransport:
    """Records POSTs; returns queued responses (default 200)."""

    def __init__(self, responses=()):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json})
        return self.responses.pop(0) if self.responses else _Response(200)


@pytest.fixture
def transport(monkeypatch):
    fake = _FakeTransport()
    monkeypatch.setattr(notifications_module.requests, "post", fake)
    sleeps = []
    monkeypatch.setattr(notifications_module.time, "sleep", sleeps.append)
    fake.sleeps = sleeps
    return fake


def _service(tmp_path, notifications):
    config_path = tmp_path / ".slurmkit" / "config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.dump({"notifications": notifications}), encoding="utf-8")
    config = get_config(config_path=config_path, project_root=tmp_path, reload=True)
    manager = CollectionManager(config=config)
    return NotificationService(config=config, collection_manager=manager), manager


def _sacct_reports_running(monkeypatch):
    """sacct sees every queried job as still RUNNING (the trap runs before SLURM finalizes)."""
    queried = []

    def fake(job_ids):
        queried.append(list(job_ids))
        return {str(j): {"state": "RUNNING", "raw_state": None} for j in job_ids}

    monkeypatch.setattr(collections_module, "get_canonical_sacct_states", fake)
    return queried


def _final(service, job_id, exit_code, **overrides):
    kwargs = dict(
        service=service,
        job_id=job_id,
        trigger_exit_code=exit_code,
        collection_name=None,
        routes=None,
        strict=False,
        dry_run=False,
        force=False,
        no_refresh=False,
    )
    kwargs.update(overrides)
    return run_collection_final_notification(**kwargs)


def _route_config(events=("collection_failed", "collection_completed")):
    return {"routes": [{**WEBHOOK, "events": list(events)}]}


# ------------------------------------------------------------ collection final


def test_collection_final_with_refresh_does_not_deadlock(tmp_path, monkeypatch, transport):
    service, manager = _service(tmp_path, _route_config())
    collection = Collection("exp")
    collection.add_job("a", job_id="100", state="RUNNING")
    manager.save(collection)
    _sacct_reports_running(monkeypatch)

    outcome = {}
    worker = threading.Thread(target=lambda: outcome.update(run=_final(service, "100", 0)), daemon=True)
    worker.start()
    worker.join(timeout=10)

    assert "run" in outcome, "collection-final deadlocked"
    assert outcome["run"].exit_code == 0
    assert outcome["run"].payload["event"] == "collection_completed"
    assert len(transport.calls) == 1
    meta = manager.load("exp").notifications["collection_final"]
    assert meta["last_event"] == "collection_completed"
    assert "claim" not in meta


def test_collection_final_with_unavailable_slurm_still_sends(tmp_path, monkeypatch, transport):
    service, manager = _service(tmp_path, _route_config())
    collection = Collection("exp")
    collection.add_job("a", job_id="100", state="RUNNING")
    manager.save(collection)

    def unavailable(job_ids):
        raise collections_module.SlurmUnavailableError("sacct not found")

    monkeypatch.setattr(collections_module, "get_canonical_sacct_states", unavailable)
    run = _final(service, "100", 1)
    assert run.exit_code == 0
    assert run.payload["event"] == "collection_failed"
    assert any("Could not refresh" in line for line in run.messages)


def test_two_jobs_finishing_together_send_exactly_one_final(tmp_path, monkeypatch, transport):
    service, manager = _service(tmp_path, _route_config())
    collection = Collection("exp")
    collection.add_job("a", job_id="100", state="RUNNING")
    collection.add_job("b", job_id="200", state="RUNNING")
    manager.save(collection)
    queried = _sacct_reports_running(monkeypatch)

    first = _final(service, "100", 0)
    assert "not terminal" in first.messages[-1]
    assert transport.calls == []
    stored = manager.load("exp").jobs[0]["attempts"][0]
    assert stored["state"] == "COMPLETED" and stored["completed_at"]

    second = _final(service, "200", 1)
    assert second.exit_code == 0
    assert second.payload["event"] == "collection_failed"
    assert len(transport.calls) == 1
    # Job 100's outcome came from its own trap, so sacct is still asked about it,
    # but its RUNNING answer never moves it back to running.
    assert queried[-1] == ["100", "200"]
    assert manager.load("exp").jobs[0]["attempts"][0]["state"] == "COMPLETED"

    again = _final(service, "200", 1)
    assert "already sent" in again.messages[-1]
    assert len(transport.calls) == 1


def test_active_claim_blocks_second_sender_and_failed_send_releases_claim(tmp_path, transport):
    service, manager = _service(tmp_path, _route_config())
    collection = Collection("exp")
    collection.add_job("a", job_id="100", state="COMPLETED")
    manager.save(collection)

    # Every route fails -> claim is dropped and nothing is marked sent.
    transport.responses = [_Response(400, "bad")]
    failed = _final(service, "100", 0, no_refresh=True)
    assert failed.exit_code == 1
    meta = manager.load("exp").notifications["collection_final"]
    assert "claim" not in meta and "last_fingerprint" not in meta

    # Another trigger holding a fresh claim for the same snapshot blocks us.
    finality = service.evaluate_collection_finality(manager.load("exp"))
    fingerprint = service.compute_collection_final_fingerprint("exp", finality.event, finality.effective_rows)
    with manager.transaction("exp") as current:
        service.claim_collection_final(current, finality.event, fingerprint, "999")
    blocked = _final(service, "100", 0, no_refresh=True)
    assert "already sending" in blocked.messages[-1]
    assert len(transport.calls) == 1


def test_dry_run_does_not_persist_trigger_state_or_claim(tmp_path, transport):
    service, manager = _service(tmp_path, _route_config())
    collection = Collection("exp")
    collection.add_job("a", job_id="100", state="RUNNING")
    manager.save(collection)

    run = _final(service, "100", 0, dry_run=True, no_refresh=True)
    assert run.exit_code == 0 and run.payload["event"] == "collection_completed"
    assert transport.calls == []
    saved = manager.load("exp")
    assert saved.jobs[0]["attempts"][0]["state"] == "RUNNING"
    assert "collection_final" not in saved.notifications


# ------------------------------------------------------------- job context


def test_job_payload_uses_exit_code_state_while_stored_state_is_running(tmp_path, monkeypatch):
    service, manager = _service(tmp_path, {"routes": [WEBHOOK]})
    collection = Collection("exp")
    collection.add_job("a", job_id="100", state="RUNNING")
    manager.save(collection)
    monkeypatch.setenv("SLURMKIT_COLLECTION", "exp")
    monkeypatch.setattr(manager, "resolve_job_id", lambda *a, **k: pytest.fail("scanned collections"))

    run = run_job_notification(
        service=service,
        job_id="100",
        collection_name=None,
        exit_code=3,
        on="failed",
        routes=None,
        tail_lines=None,
        strict=False,
        dry_run=True,
    )
    assert run.exit_code == 0
    assert run.payload["context_source"] == "collection_match"
    assert run.payload["job"]["state"] == "FAILED"
    assert run.payload["job"]["exit_code"] == 3


def test_output_tail_lines_zero_disables_tail(tmp_path):
    service, manager = _service(
        tmp_path,
        {
            "defaults": {"output_tail_lines": 0},
            "collection_final": {"include_failed_output_tail_lines": 0},
            "routes": [WEBHOOK],
        },
    )
    log = tmp_path / "a.out"
    log.write_text("line1\nline2\n", encoding="utf-8")
    collection = Collection("exp")
    collection.add_job("a", job_id="100", state="FAILED", output_path=log)
    manager.save(collection)

    settings = service.settings(collection)
    assert settings.defaults.output_tail_lines == 0
    assert settings.collection_final.include_failed_output_tail_lines == 0
    resolution = service.resolve_collection_for_job("100", "exp")
    payload = service.build_job_payload("100", 1, resolution)
    assert payload["job"]["output_path"] == str(log)
    assert payload["job"]["output_tail"] is None
    finality = service.evaluate_collection_finality(collection)
    report = service.build_collection_report(collection, "100", finality)
    assert report["failed_jobs"][0]["output_tail"] is None


# --------------------------------------------------------------------- routes


def test_disabled_and_unsubscribed_routes_are_not_validated(tmp_path, monkeypatch):
    monkeypatch.delenv("NOT_SET_ANYWHERE", raising=False)
    service, _ = _service(
        tmp_path,
        {
            "routes": [
                {**WEBHOOK, "events": ["job_failed"]},
                {"name": "off", "type": "slack", "url": "${NOT_SET_ANYWHERE}", "enabled": False},
                {"name": "other", "type": "discord", "url": "${NOT_SET_ANYWHERE}", "events": ["collection_failed"]},
            ]
        },
    )
    resolution = service.resolve_routes(event="job_failed")
    assert resolution.errors == []
    assert [route.name for route in resolution.routes] == ["hook"]
    assert sorted(resolution.skipped) == ["off", "other"]

    # A subscribed route with a missing variable is still an error.
    assert service.resolve_routes(event="collection_failed").errors


def _email_route(**fields):
    return {"name": "mail", "type": "email", "to": "a@example.com", "from": "b@example.com", "smtp_host": "smtp", **fields}


@pytest.mark.parametrize(
    "fields, expected",
    [
        ({"smtp_ssl": True}, (True, False, 465)),
        ({"smtp_port": 465}, (True, False, 465)),
        ({}, (False, True, 587)),
        ({"smtp_port": 465, "smtp_ssl": False}, (False, True, 465)),
    ],
)
def test_smtp_ssl_defaults(tmp_path, fields, expected):
    service, _ = _service(tmp_path, {"routes": [_email_route(**fields)]})
    resolution = service.resolve_routes(event=None)
    assert resolution.errors == []
    route = resolution.routes[0]
    assert (route.smtp_ssl, route.smtp_starttls, route.smtp_port) == expected


def test_smtp_ssl_and_starttls_together_still_rejected(tmp_path):
    service, _ = _service(tmp_path, {"routes": [_email_route(smtp_ssl=True, smtp_starttls=True)]})
    assert "cannot enable both" in service.resolve_routes(event=None).errors[0]


# ------------------------------------------------------------------- delivery


def _route(route_type, **extra):
    return NotificationRoute(
        name=route_type,
        route_type=route_type,
        url="https://example.invalid/x",
        enabled=True,
        events=["job_failed"],
        headers={},
        timeout_seconds=1.0,
        max_attempts=3,
        backoff_seconds=0.5,
        **extra,
    )


def _failed_job_payload(service, tail):
    payload = service.build_test_payload()
    payload.update(event="job_failed")
    payload["job"].update(job_id="100", job_name="a", exit_code=1, output_tail=tail)
    return payload


def test_discord_message_is_truncated_and_keeps_tail_end(tmp_path, transport):
    service, _ = _service(tmp_path, {})
    tail = "\n".join(f"log line {i:05d}" for i in range(5000))
    results = service.dispatch(_failed_job_payload(service, tail), [_route("discord")])
    assert results[0].success
    content = transport.calls[0]["json"]["content"]
    assert len(content) <= 2000
    assert "log line 04999" in content
    assert content.count("```") % 2 == 0

    # Slack has a much higher limit, so the same message is sent whole.
    service.dispatch(_failed_job_payload(service, "\n".join(tail.splitlines()[:100])), [_route("slack")])
    assert "log line 00000" in transport.calls[1]["json"]["text"]


def test_formatter_chat_override_is_truncated_for_discord(tmp_path, transport, monkeypatch):
    service, _ = _service(tmp_path, {})
    monkeypatch.setattr(service, "_load_callback", lambda path: lambda payload: {"chat": "```\n" + "x" * 5000})
    service.dispatch(_failed_job_payload(service, None), [_route("discord", formatter_callback="m:f")])
    content = transport.calls[0]["json"]["content"]
    assert len(content) <= 2000 and content.count("```") % 2 == 0


def test_rate_limited_requests_are_retried_with_retry_after(tmp_path, transport):
    service, _ = _service(tmp_path, {})
    transport.responses = [_Response(429, "slow down", {"Retry-After": "2"}), _Response(204)]
    result = service.dispatch(service.build_test_payload(), [_route("webhook")])[0]
    assert result.success and result.attempts == 2
    assert transport.sleeps == [2.0]

    transport.responses = [_Response(429, headers={"Retry-After": "3600"}), _Response(200)]
    service.dispatch(service.build_test_payload(), [_route("webhook")])
    assert transport.sleeps[-1] == notifications_module.MAX_RETRY_AFTER_SECONDS

    transport.responses = [_Response(400, "bad request")]
    result = service.dispatch(service.build_test_payload(), [_route("webhook")])[0]
    assert not result.success and result.attempts == 1 and result.status_code == 400


# ------------------------------------------------------------------ callbacks


def test_callbacks_load_from_project_root_and_file_paths(tmp_path):
    package = tmp_path / "nfx_callbacks_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "ai.py").write_text("def summarize(data):\n    return 'module summary'\n", encoding="utf-8")
    (tmp_path / "loose_cb.py").write_text("def summarize(data):\n    return 'file summary'\n", encoding="utf-8")

    for path, expected in (
        ("nfx_callbacks_pkg.ai:summarize", "module summary"),
        ("loose_cb.py:summarize", "file summary"),
    ):
        service, _ = _service(tmp_path, {"job": {"ai": {"enabled": True, "callback": path}}})
        assert service.run_ai_callback("job", {}) == (expected, "available", None)


# ------------------------------------------------------------------------ CLI


def test_notify_on_rejects_unknown_values():
    from typer.testing import CliRunner

    from slurmkit.cli.commands_notify import notify_app

    result = CliRunner().invoke(notify_app, ["job", "--job-id", "1", "--on", "alwayz"])
    assert result.exit_code == 2
    assert "always" in result.output
