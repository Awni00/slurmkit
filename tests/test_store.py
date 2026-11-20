import json
import os
import subprocess
import sys
import textwrap
import time

import pytest

from slurmkit import facts
from slurmkit.store import MemoryStore, Store


# --------------------------------------------------------------------------- fact names


@pytest.mark.parametrize(
    "name, kind, fields",
    [
        ("lr0.1-s0~a1~intent", "intent", {"run": "lr0.1-s0", "attempt": 1}),
        ("r~a12~exit~r0~0", "exit", {"run": "r", "attempt": 12, "restart": 0, "value": "0"}),
        ("r~a2~exit~r3~setup", "exit", {"restart": 3, "value": "setup"}),
        ("r~a2~exit~r1~-9", "exit", {"value": "-9"}),
        ("r~a2~done~r1", "done", {"restart": 1}),
        ("r~a2~obs~r1~OUT_OF_MEMORY", "obs", {"value": "OUT_OF_MEMORY"}),
        ("@sub~3f2a91bc~g0~manifest", "manifest", {"token": "3f2a91bc", "group": 0}),
        ("@sub~3f2a91bc~g12~bind", "bind", {"group": 12}),
        ("@notify~final~ab12", "notify", {"event": "final", "value": "ab12"}),
    ],
)
def test_parse(name, kind, fields):
    f = facts.parse(name)
    assert f is not None and f.kind == kind
    for key, value in fields.items():
        assert getattr(f, key) == value


@pytest.mark.parametrize(
    "name",
    [".tmp~host~1~ab", "r~a0~intent", "r~a01~intent", "r~intent", "r~a1~exit~r0", "r~a1~obs~r0~lower",
     "r~a1~done~x1", "@sub~TOKEN~g0~bind", "@sub~abcd~g0~other", "@x~y", "r~a1~intent~extra", "stray.txt"],
)
def test_parse_rejects(name):
    assert facts.parse(name) is None


def test_builders_round_trip():
    for name in (facts.intent("r", 3), facts.exit_("r", 3, 1, 137), facts.done("r", 3, 0), facts.obs("r", 3, 2, "TIMEOUT"),
                 facts.manifest("abcd1234", 4), facts.bind("abcd1234", 4), facts.notify("final", "e1")):
        assert facts.parse(name) is not None, name


# --------------------------------------------------------------------------- store semantics


@pytest.fixture(params=["disk", "memory"])
def store(request, tmp_path):
    return Store(tmp_path / "state" / "c") if request.param == "disk" else MemoryStore()


def test_publish_is_write_once(store):
    assert store.names() == []
    assert store.publish("a~a1~intent", "first") is True
    assert store.publish("a~a1~intent", "second") is False
    assert store.read("a~a1~intent") == "first"
    assert store.claim("a~a1~intent", "third") == (False, "first")
    assert store.claim("b~a1~intent", "mine") == (True, "mine")
    assert store.names() == ["a~a1~intent", "b~a1~intent"]


def test_json_helpers(store):
    assert store.publish_json("x~a1~intent", {"b": 1, "a": [1, 2]})
    assert store.read_json("x~a1~intent") == {"a": [1, 2], "b": 1}
    assert store.claim_json("x~a1~intent", {"other": True}) == (False, {"a": [1, 2], "b": 1})


@pytest.mark.parametrize("bad", ["", ".hidden", "a/b", "x" * 256])
def test_bad_names(store, bad):
    with pytest.raises(ValueError):
        store.publish(bad, "x")


def test_disk_store_leaves_no_temporaries_and_ignores_them(tmp_path):
    s = Store(tmp_path)
    for i in range(20):
        s.publish(f"r{i}~a1~intent", "x" * 1000)
    assert not [n for n in os.listdir(tmp_path) if n.startswith(".")]
    (tmp_path / ".tmp~crashed~1~abc").write_text("partial")
    assert len(s.names()) == 20


def test_fresh_store_sees_other_writers(tmp_path):
    a, b = Store(tmp_path), Store(tmp_path)
    assert a.publish("r~a1~intent", "from a")
    assert b.claim("r~a1~intent", "from b") == (False, "from a")


def test_missing_folder_reads_as_empty(tmp_path):
    s = Store(tmp_path / "nope")
    assert s.names() == []
    assert not (tmp_path / "nope").exists()


# --------------------------------------------------------------------------- real processes racing

WORKER = textwrap.dedent(
    """
    import json, os, sys, time
    from slurmkit.store import Store
    folder, start, count, me = sys.argv[1], float(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
    s = Store(folder)
    while time.time() < start:
        time.sleep(0.001)
    wins = [i for i in range(count) if s.publish(f"r{i}~a1~intent", me)]
    print(json.dumps(wins))
    """
)


def test_processes_racing_get_exactly_one_winner_each(tmp_path):
    script = tmp_path / "worker.py"
    script.write_text(WORKER)
    folder = tmp_path / "state"
    n_workers, count = 6, 300
    start = time.time() + 1.5
    procs = [
        subprocess.Popen([sys.executable, str(script), str(folder), str(start), str(count), f"w{w}"], stdout=subprocess.PIPE, text=True)
        for w in range(n_workers)
    ]
    wins = {}
    for w, p in enumerate(procs):
        out, _ = p.communicate(timeout=60)
        assert p.returncode == 0
        for i in json.loads(out):
            wins.setdefault(i, []).append(f"w{w}")
    assert sorted(wins) == list(range(count))
    assert all(len(v) == 1 for v in wins.values()), {k: v for k, v in wins.items() if len(v) > 1}
    s = Store(folder)
    assert all(s.read(f"r{i}~a1~intent") == wins[i][0] for i in range(count))
    assert not [n for n in os.listdir(folder) if n.startswith(".")]
