from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from hai_agents import Client
from hai_agents_cli import app as cli

runner = CliRunner()
NOTE = {
    "id": "note-1",
    "namespace": "research",
    "key": "preferences/report",
    "value": "Tables with sources",
    "created_at": "2026-12-02T10:00:00Z",
    "updated_at": "2026-12-02T10:00:00Z",
    "delete_after_min": None,
}


@pytest.fixture
def api(monkeypatch):
    calls = []

    def respond(request):
        calls.append(request)
        if request.url.path.endswith("/compact") or request.method == "DELETE":
            return httpx.Response(202)
        if request.method == "GET" and request.url.path.endswith("/memories"):
            return httpx.Response(200, json={"items": [NOTE], "total": 1, "page": 2})
        return httpx.Response(200, json=NOTE)

    http = httpx.Client(transport=httpx.MockTransport(respond))
    client = Client(api_key="test", base_url="https://api.example.test", httpx_client=http)
    client.auto_bridges = False
    monkeypatch.setattr(cli, "_client", lambda _: client)
    yield client, calls
    client.close()
    http.close()


@pytest.mark.parametrize("command", [["compact"], ["sessions", "compact"]])
def test_compact_requests_once_without_starting_a_turn(api, command):
    _, calls = api
    result = runner.invoke(cli.app, ["--json", *command, "session-1"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"ack": True, "action": "compaction requested"}
    assert [(r.method, r.url.path) for r in calls] == [("POST", "/api/v2/sessions/session-1/compact")]
    assert not calls[0].content


@pytest.mark.parametrize("local", [False, True])
def test_chat_compact_uses_the_current_session_without_resetting_it(api, local):
    client, calls = api
    session = SimpleNamespace(id="session-1")
    convo = cli._Conversation(
        cli.AppState(None, None, False), "h/web", None, None, {}, client=client, session=session, local=local
    )
    convo.next_index, convo.steps = 7, 3
    assert convo.command("/compact")
    assert convo.session is session and (convo.next_index, convo.steps) == (7, 3)
    assert [(r.method, r.url.path) for r in calls] == [("POST", "/api/v2/sessions/session-1/compact")]
    convo.session = None
    assert convo.command("/compact")
    assert len(calls) == 1


@pytest.mark.parametrize("operation", ["set", "update"])
@pytest.mark.parametrize(
    "flags,retention",
    [([], {}), (["--forever"], {"delete_after_min": None}), (["--expires-in", "60"], {"delete_after_min": 60})],
)
def test_memory_writes_preserve_omitted_null_and_explicit_retention(api, operation, flags, retention):
    _, calls = api
    target = ["research", "preferences/report"] if operation == "set" else ["note-1"]
    result = runner.invoke(
        cli.app, ["--json", "memories", operation, *target, "-", *flags], input="line one\nline two\n"
    )
    assert result.exit_code == 0, result.output
    expected = {"value": "line one\nline two\n", **retention}
    if operation == "set":
        expected.update(namespace="research", key="preferences/report")
    assert json.loads(calls[0].content) == expected
    assert calls[0].method == ("POST" if operation == "set" else "PUT")
    assert json.loads(result.output)["id"] == "note-1"


def test_memory_filters_pagination_read_and_delete(api):
    _, calls = api
    result = runner.invoke(
        cli.app,
        [
            "--json",
            "memories",
            "list",
            "--namespace",
            "research",
            "--key",
            "report",
            "--search",
            "sources",
            "--page",
            "2",
            "--size",
            "5",
        ],
    )
    assert result.exit_code == 0, result.output
    assert dict(calls[-1].url.params) == {
        "namespace": "research",
        "key": "report",
        "search": "sources",
        "page": "2",
        "size": "5",
    }
    assert json.loads(result.output)["items"][0]["value"] == NOTE["value"]
    result = runner.invoke(cli.app, ["memories", "get", "note-1"])
    assert result.exit_code == 0 and json.loads(result.output)["value"] == NOTE["value"]
    result = runner.invoke(cli.app, ["--json", "memories", "delete", "note-1", "--yes"])
    assert result.exit_code == 0, result.output
    assert (calls[-1].method, calls[-1].url.path) == ("DELETE", "/api/v2/memories/note-1")


@pytest.mark.parametrize("flags", [["--forever", "--expires-in", "60"], ["--expires-in", "0"]])
def test_invalid_retention_does_not_send_a_write(api, flags):
    _, calls = api
    result = runner.invoke(cli.app, ["memories", "set", "research", "key", "value", *flags])
    assert result.exit_code == 2
    assert not calls


def test_compaction_failure_is_not_reported_as_accepted(api):
    client, _ = api
    from hai_agents.core.api_error import ApiError

    def fail(_):
        raise ApiError(status_code=409, body={"message": "Session has finished"})

    client.sessions.compact_session = fail
    result = runner.invoke(cli.app, ["compact", "session-1"])
    assert result.exit_code == 1
    assert "Session has finished" in result.output
