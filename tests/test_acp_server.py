"""`hai acp`: ACP prompts, updates, approvals and cancel, mapped onto a scripted session handle."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

pytest.importorskip("acp")

from acp import RequestError  # noqa: E402
from acp.schema import (  # noqa: E402
    AgentMessageChunk,
    AgentThoughtChunk,
    AllowedOutcome,
    DeniedOutcome,
    Implementation,
    RequestPermissionResponse,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
)

from hai_agents.types import ApprovalRequirement, ToolApprovalRequest, ToolRequest  # noqa: E402
from hai_agents_cli import acp_server  # noqa: E402
from hai_agents_common import credentials  # noqa: E402


def agent_event(kind: str, **data: Any) -> dict[str, Any]:
    return {"type": "AgentEvent", "data": {"kind": kind, **data}}


def held(call_id: str, tool: str = "send_email") -> dict[str, Any]:
    request = {"tool_req": {"id": call_id, "tool_name": tool, "args": {"to": "a@b.c"}}, "requirements": []}
    return {
        "type": "ActiveStateChangeEvent",
        "data": {"state": "awaiting_tool_results", "pending_approvals": [request]},
    }


def status(state: str, *held_ids: str, tool: str = "send_email", **extra: Any) -> SimpleNamespace:
    approvals = [
        ToolApprovalRequest(
            tool_req=ToolRequest(id=call_id, tool_name=tool, args={"to": "a@b.c"}),
            requirements=[ApprovalRequirement(source="guardrail", reason="Sends an email")],
        )
        for call_id in held_ids
    ]
    return SimpleNamespace(status=state, pending_approvals=approvals, **extra)


class FakeHandle:
    """Each stream() call yields the next scripted batch; each status() call returns the next status."""

    def __init__(self, batches: list[list[Any]], statuses: list[SimpleNamespace]) -> None:
        self.id = "sess-1"
        self.batches, self.statuses = batches, statuses
        self.calls: list[tuple[str, Any]] = []

    async def stream(self):
        for event in self.batches.pop(0) if self.batches else []:
            yield event

    async def status(self) -> SimpleNamespace:
        return self.statuses.pop(0)

    async def get(self) -> SimpleNamespace:
        return SimpleNamespace(agent_view_url="https://view/sess-1")

    async def send_message(self, message: str) -> None:
        self.calls.append(("send_message", message))

    async def approve(self, call_id: str) -> None:
        self.calls.append(("approve", call_id))

    async def deny(self, call_id: str, message: str | None = None) -> None:
        self.calls.append(("deny", call_id))

    async def pause(self) -> None:
        self.calls.append(("pause", None))

    async def cancel(self) -> None:
        self.calls.append(("cancel", None))


class FakeClient:
    def __init__(self, handle: FakeHandle) -> None:
        self.handle = handle
        self.started: dict[str, Any] = {}
        page = SimpleNamespace(items=[SimpleNamespace(name="h/web-surfer-flash", description="Web")])
        self.agents = SimpleNamespace(list_agents=self._list_agents)
        self._page = page

    async def _list_agents(self, **kwargs: Any) -> SimpleNamespace:
        return self._page

    async def start_session(self, **params: Any) -> FakeHandle:
        self.started = params
        return self.handle

    async def aclose(self) -> None:
        pass


class FakeConn:
    def __init__(self, choices: list[str | None] | None = None) -> None:
        self.updates: list[Any] = []
        self.asked: list[Any] = []
        self.choices = choices or []

    async def session_update(self, session_id: str, update: Any) -> None:
        self.updates.append(update)

    async def request_permission(self, session_id: str, tool_call: Any, options: list[Any]) -> Any:
        self.asked.append(tool_call)
        choice = self.choices.pop(0)
        outcome = (
            DeniedOutcome(outcome="cancelled")
            if choice is None
            else AllowedOutcome(option_id=choice, outcome="selected")
        )
        return RequestPermissionResponse(outcome=outcome)


@pytest.fixture(autouse=True)
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "current_api_key", lambda explicit=None: "hk-test")
    monkeypatch.setattr(credentials, "default_agent", lambda: "h/web-surfer-flash")
    monkeypatch.setattr(acp_server, "IDLE_RECHECK_S", 0)
    monkeypatch.setattr(acp_server, "PAUSE_POLL_S", 0)


async def open_session(handle: FakeHandle, conn: FakeConn) -> tuple[acp_server.HaiAcpAgent, FakeClient, str]:
    client = FakeClient(handle)
    agent = acp_server.HaiAcpAgent(client_factory=lambda name: client)  # type: ignore[arg-type,return-value]
    agent.on_connect(conn)  # type: ignore[arg-type]
    created = await agent.new_session(cwd="/tmp")
    return agent, client, created.session_id


def prompt(text: str) -> list[TextContentBlock]:
    return [TextContentBlock(text=text)]


async def test_first_prompt_streams_steps_and_answers() -> None:
    step = agent_event(
        "policy_event",
        content="Opening the site",
        tool_reqs=[{"id": "c1", "tool_name": "navigate", "args": {"url": "x"}}],
    )
    events = [step, agent_event("tool_result", tool_req={"id": "c1", "tool_name": "navigate"}, result="ok")]
    events.append(agent_event("answer_event", answer="14 °C"))
    handle, conn = FakeHandle([events], [status("idle")]), FakeConn()
    agent, client, session_id = await open_session(handle, conn)

    response = await agent.prompt(session_id=session_id, prompt=prompt("Weather in Paris?"))

    assert response.stop_reason == "end_turn"
    assert client.started == {"agent": "h/web-surfer-flash", "messages": "Weather in Paris?", "idle_timeout_s": 3600}
    kinds = [type(update) for update in conn.updates]
    assert kinds == [AgentMessageChunk, AgentThoughtChunk, ToolCallStart, ToolCallProgress, AgentMessageChunk]
    assert conn.updates[0].content.uri == "https://view/sess-1"
    assert conn.updates[3].status == "completed"
    assert conn.updates[-1].content.text == "14 °C"


async def test_held_call_asks_the_editor_and_remembers_allow_always() -> None:
    answer = agent_event("answer_event", answer="sent")
    batches = [[held("c1")], [held("c2")], [answer]]
    statuses = [status("awaiting_tool_results", "c1"), status("awaiting_tool_results", "c2"), status("idle")]
    handle, conn = FakeHandle(batches, statuses), FakeConn(choices=["allow_always"])
    agent, _, session_id = await open_session(handle, conn)

    response = await agent.prompt(session_id=session_id, prompt=prompt("Email Bob"))

    assert response.stop_reason == "end_turn"
    assert len(conn.asked) == 1 and conn.asked[0].tool_call_id == "c1"
    assert ("approve", "c1") in handle.calls and ("approve", "c2") in handle.calls


async def test_permission_cancelled_denies_and_cancels_the_turn() -> None:
    handle, conn = FakeHandle([[held("c1")]], [status("awaiting_tool_results", "c1")]), FakeConn(choices=[None])
    agent, _, session_id = await open_session(handle, conn)

    response = await agent.prompt(session_id=session_id, prompt=prompt("Email Bob"))

    assert response.stop_reason == "cancelled"
    assert ("deny", "c1") in handle.calls


async def test_follow_up_waits_past_the_previous_idle() -> None:
    first = [agent_event("answer_event", answer="one")]
    follow_up = [agent_event("answer_event", answer="two")]
    handle = FakeHandle([first, [], follow_up], [status("idle"), status("idle"), status("idle")])
    conn = FakeConn()
    agent, _, session_id = await open_session(handle, conn)
    await agent.prompt(session_id=session_id, prompt=prompt("first"))

    response = await agent.prompt(session_id=session_id, prompt=prompt("second"))

    assert response.stop_reason == "end_turn"
    assert ("send_message", "second") in handle.calls
    assert conn.updates[-1].content.text == "two"


async def test_a_timed_out_long_poll_polls_again() -> None:
    class FlakyHandle(FakeHandle):
        async def stream(self):
            if not self.calls:
                self.calls.append(("timeout", None))
                raise httpx.ReadTimeout("held too long")
            async for event in super().stream():
                yield event

    handle, conn = FlakyHandle([[agent_event("answer_event", answer="ok")]], [status("idle")]), FakeConn()
    agent, _, session_id = await open_session(handle, conn)

    response = await agent.prompt(session_id=session_id, prompt=prompt("task"))

    assert response.stop_reason == "end_turn"
    assert conn.updates[-1].content.text == "ok"


async def test_failed_session_is_an_error() -> None:
    failed = status("failed", error="no answer", error_code="no_answer")
    handle, conn = FakeHandle([[]], [failed]), FakeConn()
    agent, _, session_id = await open_session(handle, conn)

    with pytest.raises(RequestError):
        await agent.prompt(session_id=session_id, prompt=prompt("task"))


async def test_cancel_stops_a_waiting_turn_and_pauses_the_session() -> None:
    class SilentHandle(FakeHandle):
        async def stream(self):
            await asyncio.Event().wait()  # a long poll that never returns an event
            yield  # pragma: no cover

    handle, conn = SilentHandle([], [status("running"), status("paused")]), FakeConn()
    agent, _, session_id = await open_session(handle, conn)
    turn = asyncio.create_task(agent.prompt(session_id=session_id, prompt=prompt("task")))
    while agent._sessions[session_id].turn is None:
        await asyncio.sleep(0)

    await agent.cancel(session_id=session_id)

    assert (await asyncio.wait_for(turn, timeout=1)).stop_reason == "cancelled"
    assert handle.calls == [("pause", None)]
    assert handle.statuses == []  # the turn ended only once the session read paused


async def test_agent_is_fixed_once_the_session_started() -> None:
    handle, conn = FakeHandle([[agent_event("answer_event", answer="a")]], [status("idle")]), FakeConn()
    agent, client, session_id = await open_session(handle, conn)
    await agent.set_config_option(config_id="agent", session_id=session_id, value="acme/agent")
    await agent.prompt(session_id=session_id, prompt=prompt("task"))

    assert client.started["agent"] == "acme/agent"
    with pytest.raises(RequestError):
        await agent.set_config_option(config_id="agent", session_id=session_id, value="h/web-surfer-flash")


async def test_new_session_requires_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "current_api_key", lambda explicit=None: None)
    agent = acp_server.HaiAcpAgent()

    with pytest.raises(RequestError):
        await agent.new_session(cwd="/tmp")


async def test_factory_receives_the_client_name_given_at_initialize() -> None:
    seen: list[str | None] = []
    agent = acp_server.HaiAcpAgent(client_factory=lambda name: seen.append(name) or FakeClient(FakeHandle([], [])))  # type: ignore[arg-type,return-value]
    agent.on_connect(FakeConn())  # type: ignore[arg-type]

    await agent.initialize(protocol_version=1, client_info=Implementation(name="zed", version="1"))
    await agent.new_session(cwd="/tmp")

    assert seen == ["zed"]


async def test_factory_receives_none_without_client_info() -> None:
    seen: list[str | None] = []
    agent = acp_server.HaiAcpAgent(client_factory=lambda name: seen.append(name) or FakeClient(FakeHandle([], [])))  # type: ignore[arg-type,return-value]
    agent.on_connect(FakeConn())  # type: ignore[arg-type]

    await agent.initialize(protocol_version=1)
    await agent.new_session(cwd="/tmp")

    assert seen == [None]


def test_make_client_tags_requests_with_client_type_and_caller_name() -> None:
    headers = acp_server.make_client("zed")._client_wrapper.get_headers()

    assert headers["X-HCompany-Client-Type"] == "acp"
    assert headers[credentials.CALLER_NAME_HEADER] == "zed"


def test_make_client_omits_caller_name_when_unknown() -> None:
    headers = acp_server.make_client()._client_wrapper.get_headers()

    assert headers["X-HCompany-Client-Type"] == "acp"
    assert "X-HCompany-Caller-Name" not in headers


def test_make_client_headers_are_ascii_for_a_non_ascii_caller_name() -> None:
    headers = acp_server.make_client("Zed Éditeur")._client_wrapper.get_headers()

    for value in headers.values():
        value.encode("ascii")
