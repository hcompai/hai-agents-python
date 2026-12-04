from __future__ import annotations

import json
import stat
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml
from typer.testing import CliRunner

from hai_agents_cli import mcp_hosts
from hai_agents_cli.app import app
from hai_agents_cli.mcp_hosts import Client, Status, resolve_mcp_url, wire_mcp, wire_skill

runner = CliRunner()


def test_resolve_mcp_url_prefers_override_then_base_origin_then_eu() -> None:
    assert resolve_mcp_url(None, None) == mcp_hosts.DEFAULT_MCP_URL
    assert resolve_mcp_url(None, "https://x.test/mcp") == "https://x.test/mcp"
    assert resolve_mcp_url("https://agp.staging.sandboxh.ai/api/v2", None) == "https://agp.staging.sandboxh.ai/mcp"


def test_registry_leaves_carry_bearer_and_client_specific_url_key() -> None:
    rendered = {
        cid: mcp_hosts._render(c.leaf, _subs("https://u/mcp", "hk-1")) for cid, c in mcp_hosts.CLIENTS.items() if c.leaf
    }
    assert rendered["cursor"] == {"url": "https://u/mcp", "headers": {"Authorization": "Bearer hk-1"}}
    assert rendered["vscode"]["type"] == "http" and rendered["vscode"]["url"] == "https://u/mcp"
    assert rendered["windsurf"]["serverUrl"] == "https://u/mcp"
    assert rendered["hermes"] == rendered["cursor"]


def _subs(url: str, key: str) -> dict[str, str]:
    return {mcp_hosts.URL: url, mcp_hosts.KEY: key}


_LEAF = {"url": mcp_hosts.URL, "headers": {"Authorization": f"Bearer {mcp_hosts.KEY}"}}


def test_wire_json_merges_preserves_and_is_idempotent(tmp_path) -> None:
    path = tmp_path / "mcp.json"
    path.write_text(
        json.dumps({"mcpServers": {"other": {"url": "keep"}, "hai-agents": {"url": "old", "env": {"A": "1"}}}}),
        encoding="utf-8",
    )
    c = Client(name="X", config_path=str(path), key_path=("mcpServers", "hai-agents"), leaf=_LEAF)

    status, _ = wire_mcp(c, _subs("https://u/mcp", "hk-secret"), secret="hk-secret")
    assert status is Status.INSTALLED
    data = json.loads(path.read_text())
    assert data["mcpServers"]["other"] == {"url": "keep"}
    assert data["mcpServers"]["hai-agents"] == {
        "url": "https://u/mcp",
        "env": {"A": "1"},
        "headers": {"Authorization": "Bearer hk-secret"},
    }
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    assert wire_mcp(c, _subs("https://u/mcp", "hk-secret"))[0] is Status.SKIPPED


def test_wire_yaml_merges_and_backs_up_the_original(tmp_path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("# user comment\nmodel: hermes-4\nmcp_servers:\n  other:\n    url: keep\n", encoding="utf-8")
    c = Client(name="X", config_path=str(path), key_path=("mcp_servers", "hai-agents"), leaf=_LEAF)

    assert wire_mcp(c, _subs("https://u/mcp", "hk-1"))[0] is Status.INSTALLED
    data = yaml.safe_load(path.read_text())
    assert data["model"] == "hermes-4" and data["mcp_servers"]["other"] == {"url": "keep"}
    assert data["mcp_servers"]["hai-agents"]["url"] == "https://u/mcp"
    assert "# user comment" in (tmp_path / "config.yaml.bak").read_text()


def test_unwritable_config_fails_that_host_only(tmp_path) -> None:
    (tmp_path / "not-a-dir").write_text("", encoding="utf-8")
    c = Client(name="X", config_path=str(tmp_path / "not-a-dir" / "mcp.json"), key_path=("mcpServers", "h"), leaf=_LEAF)

    assert wire_mcp(c, _subs("https://u/mcp", "hk-1"))[0] is Status.FAILED


def test_cli_install_removes_then_adds_at_user_scope(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(mcp_hosts.shutil, "which", lambda name: f"/usr/bin/{name}")

    def fake_run(cmd, **_):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mcp_hosts.subprocess, "run", fake_run)

    status, _ = wire_mcp(mcp_hosts.CLIENTS["claude-code"], _subs("https://u/mcp", "hk-rotated"), secret="hk-rotated")

    assert status is Status.INSTALLED
    *removes, add = calls
    assert {rm[rm.index("--scope") + 1] for rm in removes} == {"local", "user"}
    assert all(rm[1:3] == ["mcp", "remove"] for rm in removes)
    assert add[1:3] == ["mcp", "add"] and add[add.index("--scope") + 1] == "user"
    assert "Authorization: Bearer hk-rotated" in add


def test_install_writes_detected_client_and_warns(monkeypatch, tmp_path) -> None:
    path = tmp_path / "mcp.json"
    monkeypatch.setitem(
        mcp_hosts.CLIENTS,
        "cursor",
        Client(
            name="Cursor",
            config_path=str(path),
            key_path=("mcpServers", "hai-agents"),
            leaf=mcp_hosts.CLIENTS["cursor"].leaf,
        ),
    )

    result = runner.invoke(app, ["mcp", "install", "cursor", "--remote"], env={"HAI_API_KEY": "hk-test"})

    assert result.exit_code == 0, result.output
    assert "plaintext" in result.output
    assert json.loads(path.read_text())["mcpServers"]["hai-agents"]["headers"]["Authorization"] == "Bearer hk-test"


def test_install_requires_api_key(monkeypatch, tmp_path) -> None:
    from hai_agents_common import credentials

    monkeypatch.delenv("HAI_API_KEY", raising=False)
    monkeypatch.setattr(credentials, "GLOBAL_ENV_PATH", tmp_path / "global.env")

    result = runner.invoke(app, ["mcp", "install", "cursor", "--remote"], env={})

    assert result.exit_code != 0
    text = "\n".join(part for part in (result.output, result.stderr, str(result.exception)) if part)
    assert "No API key found" in text


def test_install_wires_this_holo_and_keeps_only_the_endpoint(monkeypatch, tmp_path) -> None:
    path = tmp_path / "mcp.json"
    monkeypatch.setitem(
        mcp_hosts.STDIO_CLIENTS, "cursor", replace(mcp_hosts.STDIO_CLIENTS["cursor"], config_path=str(path))
    )
    monkeypatch.setattr(mcp_hosts, "holo_command", lambda: "/opt/holo/bin/holo")
    from hai_agents_common import credentials

    monkeypatch.setattr(credentials, "GLOBAL_ENV_PATH", tmp_path / "global.env")
    env = {"HAI_API_KEY": "hk-test", "HAI_API_BASE_URL": "https://us.example.test"}

    result = runner.invoke(app, ["mcp", "install", "cursor"], env=env)

    assert result.exit_code == 0, result.output
    assert json.loads(path.read_text())["mcpServers"]["holo"] == {
        "type": "stdio",
        "command": "/opt/holo/bin/holo",
        "args": ["mcp"],
    }
    assert "hk-test" not in path.read_text() and "plaintext" not in result.output
    assert "holo login" in result.output
    assert credentials._stored("HAI_API_BASE_URL") == "https://us.example.test"


@pytest.mark.parametrize(
    ("status", "stopped", "answer"),
    [("idle", False, "Calculator is open"), ("interrupted", True, "The user stopped this run")],
)
async def test_a_desktop_run_streams_progress_under_the_kill_switch_and_always_ends(
    monkeypatch, status, stopped, answer
) -> None:
    from mcp import Client as McpClient

    from hai_agents_cli import mcp_server

    switch: list[str] = []

    class Listener:
        def stop(self):
            switch.append("disarmed")

    monkeypatch.setattr(mcp_server, "arm_esc_listener", lambda: switch.append("armed") or Listener())
    monkeypatch.setattr(mcp_server, "StopSentinel", lambda _: SimpleNamespace(stop_requested=lambda: stopped))

    class Handle:
        id = "sess_1"
        cancelled = False

        async def stream(self):
            assert switch == ["armed"]
            yield {"type": "AgentEvent", "data": {"kind": "policy_event", "tool_reqs": [{"tool_name": "wait"}]}}

        async def wait_for_completion(self):
            return SimpleNamespace(status=status, answer="Calculator is open", error=None)

        async def cancel(self):
            Handle.cancelled = True

    class Client:
        def __init__(self, **_):
            pass

        sessions = SimpleNamespace(bridged_kinds=lambda session_id: ["desktop"] if session_id == "sess_1" else [])

        async def start_session(self, **params):
            assert params == {"agent": "h/holo-desktop", "messages": "open Calculator"}
            return Handle()

        async def aclose(self):
            pass

    monkeypatch.setattr(mcp_server.credentials, "make_async_client", Client)
    progress: list[str] = []
    logged: list[str] = []

    async def on_progress(_progress, _total, message):
        progress.append(message)

    async def on_log(params):
        logged.append(params.data)

    async with McpClient(mcp_server.server, mode="legacy", logging_callback=on_log) as session:
        result = await session.call_tool(
            "run_agent", {"task": "open Calculator", "agent": "h/holo-desktop"}, progress_callback=on_progress
        )

    assert result.content[0].text.startswith(answer) and not result.is_error
    assert progress == logged == ["Wait"], "hosts on logging and on the 2026-07-28 protocol both see each step"
    assert Handle.cancelled and switch == ["armed", "disarmed"]


async def test_a_held_call_ends_the_run_and_tells_the_host_what_waits(monkeypatch) -> None:
    from mcp import Client as McpClient

    from hai_agents_cli import mcp_server

    held = {"tool_req": {"id": "call_1", "tool_name": "shell", "args": {"command": "rm -rf build"}}, "requirements": []}

    class Handle:
        id = "sess_1"
        cancelled = False

        async def stream(self):
            yield {
                "type": "ActiveStateChangeEvent",
                "data": {"state": "awaiting_tool_results", "pending_approvals": [held]},
            }
            pytest.fail("the stream of a held session never ends")

        async def wait_for_completion(self):
            return SimpleNamespace(status="awaiting_tool_results", answer=None, error=None, pending_approvals=[held])

        async def cancel(self):
            Handle.cancelled = True

    class Client:
        def __init__(self, **_):
            pass

        sessions = SimpleNamespace(bridged_kinds=lambda session_id: [])

        async def start_session(self, **params):
            return Handle()

        async def aclose(self):
            pass

    monkeypatch.setattr(mcp_server.credentials, "make_async_client", Client)

    async with McpClient(mcp_server.server) as session:
        result = await session.call_tool("run_agent", {"task": "clean up"})

    assert result.is_error and "run rm -rf build" in result.content[0].text and Handle.cancelled


async def test_a_run_cancelled_while_its_session_is_created_cancels_that_session() -> None:
    import asyncio

    from hai_agents_cli import mcp_server

    creating, cancelled = asyncio.Event(), []

    class Handle:
        async def cancel(self):
            cancelled.append(True)

    class Client:
        async def start_session(self, **_):
            creating.set()
            await asyncio.sleep(0.05)
            return Handle()

    call = asyncio.ensure_future(mcp_server._start(Client(), {}))
    await creating.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert cancelled == [True]


def test_install_list_enumerates_clients() -> None:
    result = runner.invoke(app, ["mcp", "install", "list"])

    assert result.exit_code == 0
    assert "cursor" in result.output and "windsurf" in result.output


def test_wire_skill_symlinks_bundled_skill_and_is_idempotent(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".cursor").mkdir()
    c = Client(name="X", skills_dir=".cursor/skills")

    assert wire_skill(c, "hai-agents", mcp_hosts.bundled_skill())[0] is Status.INSTALLED
    link = tmp_path / ".cursor" / "skills" / "hai-agents"
    assert link.is_symlink() and (link / "SKILL.md").exists()
    assert wire_skill(c, "hai-agents", mcp_hosts.bundled_skill())[0] is Status.SKIPPED


def test_wire_skill_absent_when_client_dir_missing(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    c = Client(name="X", skills_dir=".cursor/skills")
    assert wire_skill(c, "hai-agents", mcp_hosts.bundled_skill())[0] is Status.ABSENT


async def test_mcp_cloud_client_tags_its_requests_as_mcp(monkeypatch) -> None:
    from hai_agents_cli import mcp_server

    built: dict = {}
    monkeypatch.setattr(mcp_server.credentials, "make_async_client", lambda **kwargs: built.update(kwargs) or object())
    ctx = _mcp_ctx(client_params=None)

    await mcp_server._client(ctx, local=False)

    assert built["headers"] == {"X-HCompany-Client-Type": "mcp"}


async def test_mcp_cloud_client_forwards_the_connecting_client_name(monkeypatch) -> None:
    from hai_agents_cli import mcp_server

    built: dict = {}
    monkeypatch.setattr(mcp_server.credentials, "make_async_client", lambda **kwargs: built.update(kwargs) or object())
    ctx = _mcp_ctx(client_params=SimpleNamespace(client_info=SimpleNamespace(name="claude-code")))

    await mcp_server._client(ctx, local=False)

    assert built["headers"] == {"X-HCompany-Client-Type": "mcp", "X-HCompany-Caller-Name": "claude-code"}


def _mcp_ctx(client_params) -> SimpleNamespace:
    return SimpleNamespace(
        request_context=SimpleNamespace(lifespan_context={}),
        session=SimpleNamespace(client_params=client_params),
    )
