"""The demo project and the docs show the same files, and the example definitions load."""

import re
from pathlib import Path

from slurmkit import load_collection

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples" / "demo_project"


def _page_file(page: str, path: str) -> str:
    """The code block on ``page`` that starts with the comment ``# path``, without that line."""
    text = (ROOT / "docs" / page).read_text()
    m = re.search(rf"```python\n# {re.escape(path)}\n(.*?)```", text, re.S)
    assert m, f"{page} has no code block for {path}"
    return m.group(1)


def test_demo_matches_getting_started():
    for path in ("experiments/lr-sweep/collection.py", "experiments/lr-sweep/train.py"):
        assert (DEMO / path).read_text() == _page_file("getting-started.md", path), path


def test_demo_collection_loads():
    c = load_collection(DEMO / "experiments" / "lr-sweep" / "collection.py")
    assert c.name == "lr-sweep" and len(c.runs) == 8
    assert c.command_line(c.run("sgd-lr0.001-s0")) == (
        "python experiments/lr-sweep/train.py --optimizer sgd --lr 0.001 --seed 0")


def test_skill_reference_collection_loads():
    c = load_collection(ROOT / "skills" / "slurmkit" / "references" / "mini_collection.py")
    assert len(c.runs) == 6 and c.signal_before_end == "10m"
    assert c.resources_for(c.run("lr0.01-bs256-s0")).mem == "64G"
