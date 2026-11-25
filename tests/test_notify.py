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
    p = project_with(tmp_path, '[[notify.routes]]\ntype = "command"\ncommand = "mail -s x me@example.org"\n')
    rs = notify.routes(p)
    assert [r.type for r in rs] == ["slack", "command"]
    assert rs[1].describe() == "command1 (command: mail …)"  # arguments may hold a token
    with pytest.raises(RuntimeError, match="SK_TEST_SLACK"):
        rs[0].target()
    monkeypatch.setenv("SK_TEST_SLACK", "https://hooks.example/x")
    assert rs[0].target() == "https://hooks.example/x"
    assert "hooks.example/…" in notify.Route("s", "slack", url="https://hooks.example/secret/token").describe()


@pytest.mark.parametrize(
    "text, message",
    [
        ('[[notify.routes]]\ntype = "email"\nurl = "x"\n', "type must be"),
        ('[[notify.routes]]\ntype = "slack"\n', "exactly one of url or url_env"),
        ('[[notify.routes]]\ntype = "slack"\nurl = "https://x"\nevents = ["final"]\n', "unknown key"),
        ('[[notify.routes]]\ntype = "command"\n', "needs command"),
        ('notify = 3\n', "must be a table"),
    ],
)
def test_bad_routes_are_rejected(tmp_path, text, message):
    p = project_with(tmp_path, text)
    with pytest.raises(ConfigError, match=message):
        notify.routes(p)


def test_a_user_config_that_is_not_utf8_is_one_error(tmp_path, monkeypatch):
    xdg = tmp_path / "xdg"
    (xdg / "slurmkit").mkdir(parents=True)
    (xdg / "slurmkit" / "config.toml").write_bytes(b"\xff\xfe[notify]")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    with pytest.raises(ConfigError, match="config.toml"):
        notify.routes(None)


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


def st(run, token="tok1", **kw):
    return RunState(run, attempt=kw.pop("attempt", 1), intent={"token": token}, **kw)


def test_the_summary_of_a_submission_is_sent_once(tmp_path):
    out = tmp_path / "out.txt"
    p = project_with(tmp_path, f'[[notify.routes]]\ntype = "command"\ncommand = "cat >> {out}"\n')
    store = MemoryStore()
    snap = snapshot([st("a", phase="final", job_id="1_0", cause="ok"),
                     st("b", phase="final", job_id="1_1", cause="timeout", state="TIMEOUT"),
                     st("x", token="tok2", phase="running", job_id="2_0")])
    assert notify.send_summary(p, snap, store, "tok1") == {"command1": "sent"}
    assert notify.send_summary(p, snap, store, "tok1") is None  # claimed: at most once
    text = out.read_text()
    assert "c submission ended, 1 ok, 1 timeout" in text and "b: timeout" in text
    assert "--status timeout" in text and "1 run(s) of other submissions" in text
    assert notify.send_summary(p, snap, store, "tok2") == {"command1": "sent"}  # another submission
    assert len(notify.sent_notifications(store)) == 2


def test_no_routes_means_no_claims(tmp_path):
    p = project_with(tmp_path, "")
    store = MemoryStore()
    assert notify.send_summary(p, snapshot([st("a", phase="final", cause="ok")]), store, "tok1") == {}
    assert store.names() == []


def test_summary_lists_statuses_in_order():
    from slurmkit.fold import STATUS_ORDER
    causes = ["cancelled", "timeout", "error", "no_result", "oom"]
    snap = snapshot([st(f"r{i}", phase="final", job_id=f"1_{i}", cause=c) for i, c in enumerate(causes)]
                    + [st("ok", phase="final", job_id="1_9", cause="ok")])
    event = notify.summary_event(snap, "tok1")
    expected = sorted(causes, key=STATUS_ORDER.index)
    assert list(event["counts"]) == ["ok"] + expected
    assert event["text"].splitlines()[0] == "ok 1  " + "  ".join(f"{c} 1" for c in expected)
    assert event["text"].rstrip().endswith("--status " + ",".join(expected))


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


def test_a_post_that_times_out_is_not_sent_again(monkeypatch):
    import time as _time

    hits = []

    class Slow(BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append(1)
            _time.sleep(0.6)
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setattr(notify, "_TIMEOUT", 0.2)
    try:
        with pytest.raises(RuntimeError, match="may have arrived"):
            notify._post(f"http://127.0.0.1:{httpd.server_port}/x", {"text": "hi"})
        _time.sleep(0.8)
        assert len(hits) == 1  # a second POST could duplicate the message
    finally:
        httpd.shutdown()
