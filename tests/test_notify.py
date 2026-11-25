"""Notification routes, payloads, claims and the failure cap."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from slurmkit import Collection, Run, facts, notify
from slurmkit.fold import RunState, Snapshot
from slurmkit.project import ConfigError, Project
from slurmkit.store import MemoryStore


@pytest.fixture
def server():
    """A local HTTP endpoint that records POSTs; ``fail_first`` makes the first N return 429."""
    received = []
    state = {"fail_first": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if state["fail_first"] > 0:
                state["fail_first"] -= 1
                self.send_response(429)
                self.send_header("Retry-After", "0.5")
                self.end_headers()
                return
            received.append((self.path, body))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_port}", received, state
    httpd.shutdown()


def project_with(tmp_path, text):
    (tmp_path / ".slurmkit").mkdir(exist_ok=True)
    (tmp_path / ".slurmkit" / "config.toml").write_text(text)
    return Project.at(tmp_path)


def user_config(tmp_path, monkeypatch, text):
    xdg = tmp_path / "xdg"
    (xdg / "slurmkit").mkdir(parents=True)
    (xdg / "slurmkit" / "config.toml").write_text(text)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))


def test_routes_merge_user_and_project(tmp_path, monkeypatch):
    user_config(tmp_path, monkeypatch, '[[notify.routes]]\ntype = "slack"\nurl_env = "SK_TEST_SLACK"\n')
    p = project_with(tmp_path, '[[notify.routes]]\ntype = "command"\ncommand = "cat"\nevents = ["final"]\n')
    rs = notify.routes(p)
    assert [(r.type, r.events) for r in rs] == [("slack", ("final", "job_failed")), ("command", ("final",))]
    assert [r.type for r in notify.routes(p, "job_failed")] == ["slack"]
    assert notify.mode(p) == "job"
    with pytest.raises(RuntimeError, match="SK_TEST_SLACK"):
        rs[0].target()
    monkeypatch.setenv("SK_TEST_SLACK", "https://hooks.example/x")
    assert rs[0].target() == "https://hooks.example/x"
    assert "hooks.example/…" in notify.Route("s", "slack", ("final",), url="https://hooks.example/secret/token").describe()


@pytest.mark.parametrize(
    "text, message",
    [
        ('[[notify.routes]]\ntype = "email"\nurl = "x"\n', "type must be"),
        ('[[notify.routes]]\ntype = "slack"\n', "exactly one of url or url_env"),
        ('[[notify.routes]]\ntype = "slack"\nurl = "x"\nevents = ["finished"]\n', "unknown event"),
        ('[[notify.routes]]\ntype = "command"\n', "needs command"),
        ('[notify]\nfrom = "anywhere"\n', "must be"),
    ],
)
def test_bad_routes_are_rejected(tmp_path, text, message):
    p = project_with(tmp_path, text)
    with pytest.raises(ConfigError, match=message):
        notify.routes(p)
        notify.mode(p)


def test_slack_discord_and_webhook_payloads_with_retry(tmp_path, server):
    url, received, state = server
    p = project_with(tmp_path, f"""
[[notify.routes]]
type = "slack"
url = "{url}/slack"
[[notify.routes]]
type = "discord"
url = "{url}/discord"
[[notify.routes]]
type = "webhook"
url = "{url}/hook"
""")
    state["fail_first"] = 1  # the first POST gets 429 and is retried
    outcome = notify.send_test(p)
    assert outcome == {"slack1": "sent", "discord2": "sent", "webhook3": "sent"}
    by_path = dict(received)
    assert by_path["/slack"]["text"].startswith("*slurmkit: test notification*")
    assert by_path["/discord"]["content"].startswith("**slurmkit: test notification**")
    assert by_path["/hook"]["event"] == "test"


def test_discord_messages_fit_2000_characters():
    text = notify._fenced("subject", "x" * 5000 + "END", 2000, "**")
    assert len(text) <= 2000 and text.endswith("END\n```") and text.startswith("**subject**")


def test_a_failing_route_does_not_stop_the_others(tmp_path, server):
    url, received, _ = server
    p = project_with(tmp_path, f"""
[[notify.routes]]
type = "command"
command = "exit 3"
[[notify.routes]]
type = "webhook"
url = "{url}/hook"
""")
    outcome = notify.send_test(p)
    assert outcome["command1"].startswith("error: command exited 3") and outcome["webhook2"] == "sent"


def snapshot(states):
    c = Collection(name="c", command=["true"], runs=[Run(s.run) for s in states])
    return Snapshot(c, {s.run: s for s in states})


def test_final_is_sent_once_per_epoch(tmp_path):
    out = tmp_path / "out.txt"
    p = project_with(tmp_path, f'[[notify.routes]]\ntype = "command"\ncommand = "cat >> {out}"\n')
    store = MemoryStore()
    running = snapshot([RunState("a", phase="final", attempt=1, job_id="1_0", cause="ok"),
                        RunState("b", phase="running", attempt=1, job_id="1_1")])
    assert notify.send_final(p, running, store) == ("not finished", None)
    done = snapshot([RunState("a", phase="final", attempt=1, job_id="1_0", cause="ok"),
                     RunState("b", phase="final", attempt=1, job_id="1_1", cause="timeout", state="TIMEOUT")])
    assert notify.send_final(p, done, store)[0] == "sent"
    assert notify.send_final(p, done, store) == ("already sent", None)
    text = out.read_text()
    assert "c finished, 1 ok, 1 not ok" in text and "b: timeout" in text and "--cause timeout" in text
    # A resubmit of b is a new epoch: its own final.
    again = snapshot([RunState("a", phase="final", attempt=1, job_id="1_0", cause="ok"),
                      RunState("b", phase="final", attempt=2, job_id="2_0", cause="ok")])
    assert notify.send_final(p, again, store)[0] == "sent"
    assert "all 2 ok" in out.read_text()
    results = notify.sent_notifications(store)
    assert len(results) == 2 and all(r["outcome"] == {"command1": "sent"} for r in results)


def test_job_failed_is_capped_per_submission(tmp_path):
    out = tmp_path / "out.txt"
    p = project_with(tmp_path, f'[[notify.routes]]\ntype = "command"\ncommand = "cat >> {out}"\nevents = ["job_failed"]\n')
    store = MemoryStore()
    results = [notify.send_job_failed(p, store, collection="c", run=f"r{i}", attempt=1, restart=0, status="3", token="tok1")[0]
               for i in range(8)]
    assert results == ["sent"] * notify.FAILURE_SLOTS + ["suppressed"] * 3
    assert notify.send_job_failed(p, store, collection="c", run="r0", attempt=1, restart=0, status="3", token="tok1")[0] == "already sent"
    assert out.read_text().count("slurmkit: c/") == notify.FAILURE_SLOTS
    assert "last failure message" in out.read_text()
    # Another submission has its own slots.
    assert notify.send_job_failed(p, store, collection="c", run="x", attempt=1, restart=0, status="setup", token="tok2")[0] == "sent"
    assert "setup failed" in out.read_text()
    assert store.exists(facts.notify("job_failed_slot", "tok1.s4"))


def test_no_routes_means_no_claims(tmp_path):
    p = project_with(tmp_path, "")
    store = MemoryStore()
    assert notify.send_job_failed(p, store, collection="c", run="r", attempt=1, restart=0, status="1", token="t")[0] == "no routes"
    assert store.names() == []


@pytest.mark.parametrize("status, text", [
    ("3", "exit 3"),
    ("setup", "setup failed"),
    ("137", "exit 137: killed by SIGKILL, often out of memory"),
    ("143", "exit 143: killed by SIGTERM"),
    ("255", "exit 255"),
])
def test_describe_status(status, text):
    assert notify.describe_status(status) == text


def test_final_lists_causes_in_the_status_order():
    from slurmkit.fold import STATUS_ORDER
    causes = ["cancelled", "timeout", "error", "no_result", "oom"]
    snap = snapshot([RunState(f"r{i}", phase="final", attempt=1, job_id=f"1_{i}", cause=c) for i, c in enumerate(causes)]
                    + [RunState("ok", phase="final", attempt=1, job_id="1_9", cause="ok")])
    event = notify.final_event(snap)
    expected = sorted(causes, key=STATUS_ORDER.index)
    assert list(event["counts"]) == ["ok"] + expected
    assert event["text"].splitlines()[0] == "ok 1  " + "  ".join(f"{c} 1" for c in expected)
    assert event["text"].rstrip().endswith("--cause " + ",".join(expected))


def test_webhook_urls_never_appear_in_errors_or_listings(tmp_path, monkeypatch):
    secret = "T000/B000/SECRETTOKEN"
    with pytest.raises(ConfigError, match="must start with https://") as exc:
        notify.routes(project_with(tmp_path, f'[[notify.routes]]\ntype = "slack"\nurl = "hooks.slack.com/services/{secret}"\n'))
    assert "SECRET" not in str(exc.value)
    assert notify._redact(f"hooks.slack.com/services/{secret}") == "hooks.slack.com/…"
    # A bad value in an environment variable is only found when sending.
    p = project_with(tmp_path, '[[notify.routes]]\ntype = "slack"\nurl_env = "SK_TEST_HOOK"\n')
    for value in (f"hooks.slack.com/services/{secret}", f"https://hooks.slack.com/services/{secret} X"):
        monkeypatch.setenv("SK_TEST_HOOK", value)
        outcome = notify.send_test(p)
        assert outcome["slack1"].startswith("error:") and "SECRET" not in outcome["slack1"]
    # Whatever an HTTP library puts in its message, the URL's path is scrubbed.
    url = f"https://hooks.slack.com/services/{secret}"
    assert "SECRET" not in notify._scrub(f"bad request for '/services/{secret}'", url)
