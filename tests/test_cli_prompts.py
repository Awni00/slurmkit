"""Tests for the collection picker options."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from slurmkit.cli import prompts


def _manager(rows):
    return SimpleNamespace(list_collections_with_summary=lambda attempt_mode="latest": [dict(row) for row in rows])


def test_collection_options_sort_newest_first_and_tie_break_by_name():
    manager = _manager(
        [
            {"name": "gamma", "updated_at": "2026-03-23T10:00:00", "total": 2, "completed": 1},
            {"name": "beta", "updated_at": "2026-03-24T10:00:00", "total": 2, "completed": 2},
            {"name": "alpha", "updated_at": "2026-03-24T10:00:00", "total": 2, "completed": 0},
        ]
    )
    # Naive timestamps are local time: a local "now" two hours later reads "2h ago".
    now = datetime(2026, 3, 24, 12, 0).astimezone()

    options = prompts._collection_options(manager, now=now)

    assert [value for value, _label in options] == ["alpha", "beta", "gamma"]
    assert options[0][1] == "alpha  (0/2 completed, updated 2h ago)"
    assert options[2][1] == "gamma  (1/2 completed, updated 1d ago)"


def test_collection_options_naive_timestamps_are_local_time():
    """Regression: naive timestamps used to be read as UTC (hours off outside UTC)."""
    recent = (datetime.now() - timedelta(minutes=3)).replace(microsecond=0).isoformat()
    options = prompts._collection_options(_manager([{"name": "x", "updated_at": recent, "total": 1}]))
    assert options == [("x", "x  (0/1 completed, updated 3m ago)")]


def test_collection_options_active_first_and_unknown_updated_last():
    manager = _manager(
        [
            {"name": "dated_new", "updated_at": "2026-03-24T12:00:00"},
            {"name": "missing", "updated_at": None},
            {"name": "active_old", "updated_at": "2026-03-01T12:00:00", "running": 1},
            {"name": "invalid", "updated_at": "not-a-date"},
        ]
    )
    options = prompts._collection_options(manager, now=datetime(2026, 3, 24, 12, 0).astimezone())

    assert [value for value, _label in options] == ["active_old", "dated_new", "invalid", "missing"]
    assert options[-1][1].endswith("updated unknown)")


def test_pick_or_create_collection_keeps_create_sentinel_first(monkeypatch):
    manager = _manager(
        [
            {"name": "older", "updated_at": "2026-03-21T12:00:00"},
            {"name": "newer", "updated_at": "2026-03-24T12:00:00"},
        ]
    )
    captured: dict[str, list[tuple[str, str]]] = {}

    def _fake_prompt_choice(_message, options, **_kwargs):
        captured["options"] = options
        return "newer"

    monkeypatch.setattr(prompts, "prompt_choice", _fake_prompt_choice)

    selected = prompts.pick_or_create_collection(
        state=None,
        manager=manager,
        default_name="my_default_collection",
    )

    assert selected == "newer"
    assert captured["options"][0][0] == prompts._CREATE_NEW_SENTINEL
    assert [value for value, _label in captured["options"][1:]] == ["newer", "older"]
