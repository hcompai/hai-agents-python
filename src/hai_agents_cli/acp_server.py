"""`hai acp`: H agents in Agent Client Protocol editors (Zed, JetBrains, Neovim), over stdio.

One ACP session is one Agents API session, kept open between prompts. The editor sees each step as it
happens, answers held tool calls in its own permission UI, and cancels a turn without ending the session.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from acp import (
    PROTOCOL_VERSION,
    InitializeResponse,
    NewSessionResponse,
    PromptResponse,
    RequestError,
    SetSessionConfigOptionResponse,
    run_agent,
)
from acp.interfaces import Client
from acp.schema import (
    AgentCapabilities,
    AgentMessageChunk,
    AgentThoughtChunk,
    AllowedOutcome,
    CloseSessionResponse,
    ContentToolCallContent,
    EmbeddedResourceContentBlock,
    Implementation,
    PermissionOption,
    PromptCapabilities,
    ResourceContentBlock,
    SessionCapabilities,
    SessionCloseCapabilities,
    SessionConfigOptionSelect,
    SessionConfigSelectOption,
    SessionUpdateNotice,
    TerminalAuthMethod,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
)

from hai_agents import AsyncClient
from hai_agents.polling import AsyncSessionHandle, is_terminal_session_status
from hai_agents_common import credentials
from hai_agents_common.jsonable import to_jsonable

from . import tools, ui
from .welcome import current_version

# How long a session stays open after each answer, waiting for the next prompt.
KEEP_OPEN_S = 3600
AGENT_OPTION = "agent"
LOGIN_METHOD = "hai-login"
MAX_AGENTS = 100
MAX_RESULT_CHARS = 2000
# Right after a follow-up is sent, the session can still read idle from the previous answer.
IDLE_RECHECKS = 20
IDLE_RECHECK_S = 0.5
# How long a cancel waits for the server to apply the pause.
PAUSE_WAIT_S = 10
PAUSE_POLL_S = 0.2

_ALLOW_ONCE, _ALLOW_ALWAYS, _REJECT_ONCE, _REJECT_ALWAYS = "allow_once", "allow_always", "reject_once", "reject_always"
_PERMISSION_OPTIONS = [
    PermissionOption(option_id=_ALLOW_ONCE, name="Allow", kind=_ALLOW_ONCE),
    PermissionOption(option_id=_ALLOW_ALWAYS, name="Always allow this tool", kind=_ALLOW_ALWAYS),
    PermissionOption(option_id=_REJECT_ONCE, name="Deny", kind=_REJECT_ONCE),
    PermissionOption(option_id=_REJECT_ALWAYS, name="Always deny this tool", kind=_REJECT_ALWAYS),
]
DENIED_IN_EDITOR = "The user declined this in their editor."


def make_client(client_name: str | None = None) -> AsyncClient:
    """The signed-in user's client, tagged so ACP traffic counts apart from the SDK's and names the editor."""
    headers = {"X-HCompany-Client-Type": "acp", **credentials.caller_headers("agent", client_name)}
    return credentials.make_async_client(headers=headers)


@dataclass
class _Session:
    agent: str
    ignored_mcp_servers: list[str]
    handle: AsyncSessionHandle[Any] | None = None
    turn: asyncio.Task[str] | None = None
    decided: set[str] = field(default_factory=set)
    # Standing decisions per tool name, for the life of this process.
    allow: set[str] = field(default_factory=set)
    deny: set[str] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class HaiAcpAgent:
    """Maps ACP sessions onto Agents API sessions through the SDK's async session handle."""

    _conn: Client

    def __init__(self, client_factory: Callable[[str | None], AsyncClient] = make_client) -> None:
        self._client_factory = client_factory
        self._client: AsyncClient | None = None
        self._client_name: str | None = None
        self._agents: list[SessionConfigSelectOption] | None = None
        self._sessions: dict[str, _Session] = {}

    def on_connect(self, conn: Client) -> None:
        self._conn = conn

    def _api(self) -> AsyncClient:
        if self._client is None:
            if credentials.current_api_key() is None:
                raise RequestError.auth_required({"reason": "not signed in: run `hai login`"})
            self._client = self._client_factory(self._client_name)
        return self._client

    async def initialize(
        self, protocol_version: int, client_info: Implementation | None = None, **kwargs: Any
    ) -> InitializeResponse:
        self._client_name = client_info.name if client_info else None
        return InitializeResponse(
            protocol_version=PROTOCOL_VERSION,
            agent_capabilities=AgentCapabilities(
                prompt_capabilities=PromptCapabilities(embedded_context=True),
                session_capabilities=SessionCapabilities(close=SessionCloseCapabilities()),
            ),
            auth_methods=[
                TerminalAuthMethod(
                    id=LOGIN_METHOD, name="Sign in to H", description="Runs `hai login`.", args=["login"]
                )
            ],
            agent_info=Implementation(name="hai-agents", title="H agents", version=current_version()),
        )

    async def authenticate(self, method_id: str, **kwargs: Any) -> None:
        """The editor ran `hai login` in a terminal; the key is now in the user's config."""
        self._api()

    async def new_session(self, cwd: str, mcp_servers: list[Any] | None = None, **kwargs: Any) -> NewSessionResponse:
        """A local id only: the Agents API session starts with the first prompt, which carries the task."""
        self._api()
        session_id = uuid.uuid4().hex
        ignored = [server.name for server in mcp_servers or []]
        self._sessions[session_id] = session = _Session(agent=credentials.default_agent(), ignored_mcp_servers=ignored)
        return NewSessionResponse(session_id=session_id, config_options=await self._config_options(session))

    async def set_config_option(
        self, config_id: str, session_id: str, value: str | bool, **kwargs: Any
    ) -> SetSessionConfigOptionResponse:
        session = self._session(session_id)
        if config_id != AGENT_OPTION or not isinstance(value, str):
            raise RequestError.invalid_params({"config_id": config_id, "reason": "unknown option"})
        if session.handle is not None:
            raise RequestError.invalid_params({"reason": "the agent is fixed once the session has started"})
        session.agent = value
        return SetSessionConfigOptionResponse(config_options=await self._config_options(session))

    async def prompt(self, session_id: str, prompt: list[Any], **kwargs: Any) -> PromptResponse:
        session = self._session(session_id)
        task = _task(prompt)
        if not task:
            raise RequestError.invalid_params({"reason": "the prompt has no text"})
        async with session.lock:
            if session.handle is None:
                session.handle = await self._api().start_session(
                    agent=session.agent, messages=task, idle_timeout_s=KEEP_OPEN_S
                )
                await self._announce(session_id, session)
            else:
                # A message to a paused session (a cancelled turn) also resumes it.
                await session.handle.send_message(task)
            # A task, so that cancel() stops the turn at once, wherever it waits.
            turn = session.turn = asyncio.create_task(self._turn(session_id, session))
            try:
                await asyncio.wait({turn})
            finally:
                turn.cancel()
                session.turn = None
            return PromptResponse(stop_reason="cancelled" if turn.cancelled() else turn.result())

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        """Stop the turn, keep the session: pause it, so the next prompt picks it up again."""
        session = self._sessions.get(session_id)
        if session is None or session.turn is None:
            return
        assert session.handle is not None
        try:
            # Only a session that reads paused is resumed by the next prompt's message.
            await session.handle.pause()
            await _until_paused(session.handle)
        finally:
            session.turn.cancel()

    async def close_session(self, session_id: str, **kwargs: Any) -> CloseSessionResponse:
        session = self._sessions.pop(session_id, None)
        if session is not None and session.handle is not None:
            await session.handle.cancel()
        return CloseSessionResponse()

    async def aclose(self) -> None:
        """End every session this process started; the editor is gone."""
        for session_id in list(self._sessions):
            try:
                await self.close_session(session_id)
            except Exception:  # noqa: BLE001 - best effort on shutdown, one failure must not keep others open
                continue
        if self._client is not None:
            await self._client.aclose()

    def _session(self, session_id: str) -> _Session:
        session = self._sessions.get(session_id)
        if session is None:
            raise RequestError.resource_not_found({"session_id": session_id})
        return session

    async def _config_options(self, session: _Session) -> list[SessionConfigOptionSelect]:
        if self._agents is None:
            page = await self._api().agents.list_agents(size=MAX_AGENTS)
            self._agents = [
                SessionConfigSelectOption(value=item.name, name=item.name, description=item.description or None)
                for item in page.items
            ]
        options = self._agents
        if session.agent not in {option.value for option in options}:
            options = [SessionConfigSelectOption(value=session.agent, name=session.agent), *options]
        return [
            SessionConfigOptionSelect(
                id=AGENT_OPTION,
                name="Agent",
                description="The H agent that runs this session.",
                category="mode",
                current_value=session.agent,
                options=options,
            )
        ]

    async def _announce(self, session_id: str, session: _Session) -> None:
        """Once per session: where to watch the run, and what it cannot use."""
        assert session.handle is not None
        if view_url := (await session.handle.get()).agent_view_url:
            link = ResourceContentBlock(uri=view_url, name="Watch the run", title="Watch the run")
            await self._conn.session_update(session_id=session_id, update=AgentMessageChunk(content=link))
        if session.ignored_mcp_servers:
            await self._conn.session_update(
                session_id=session_id,
                update=SessionUpdateNotice(
                    severity="warning",
                    title="Your editor's MCP servers are not available to this agent",
                    description=f"The agent runs in the cloud, out of reach of: {', '.join(session.ignored_mcp_servers)}.",
                ),
            )

    async def _turn(self, session_id: str, session: _Session) -> str:
        """Forward the turn's events until it settles, asking the editor about each held call."""
        handle = session.handle
        assert handle is not None
        answered, rechecks = False, 0
        while True:
            try:
                async for event in handle.stream():
                    answered = await self._forward(session_id, event) or answered
                    if ui.awaits_approval(event):
                        break
            except httpx.TimeoutException:
                continue  # the server held a long poll past the client's timeout: poll again from the cursor
            status = await handle.status()
            held = [request for request in status.pending_approvals or [] if request.tool_req.id not in session.decided]
            if held:
                for request in held:
                    if not await self._decide(session_id, session, request):
                        return "cancelled"
                continue
            if is_terminal_session_status(status.status):
                return _stop_reason(status)
            if status.status == "idle" and not answered and rechecks < IDLE_RECHECKS:
                rechecks += 1
                await asyncio.sleep(IDLE_RECHECK_S)
                continue
            if status.status == "idle":
                return "end_turn"

    async def _decide(self, session_id: str, session: _Session, request: Any) -> bool:
        """Approve or deny one held call; False when the editor cancelled the turn instead."""
        assert session.handle is not None
        call = to_jsonable(request.tool_req)
        call_id, name = call["id"], str(call.get("tool_name") or "")
        session.decided.add(call_id)
        if name in session.allow:
            await session.handle.approve(call_id)
            return True
        if name in session.deny:
            await session.handle.deny(call_id, DENIED_IN_EDITOR)
            return True
        reasons = "\n".join(need.reason for need in request.requirements or [] if need.reason)
        response = await self._conn.request_permission(
            session_id=session_id,
            tool_call=ToolCallUpdate(
                tool_call_id=call_id,
                title=" ".join(tools.label(call)),
                status="pending",
                raw_input=call.get("args"),
                content=[ContentToolCallContent(content=TextContentBlock(text=reasons))] if reasons else None,
            ),
            options=_PERMISSION_OPTIONS,
        )
        choice = response.outcome.option_id if isinstance(response.outcome, AllowedOutcome) else None
        if choice is None:
            await session.handle.deny(call_id, DENIED_IN_EDITOR)
            return False
        if choice == _ALLOW_ALWAYS:
            session.allow.add(name)
        if choice == _REJECT_ALWAYS:
            session.deny.add(name)
        if choice in (_ALLOW_ONCE, _ALLOW_ALWAYS):
            await session.handle.approve(call_id)
        else:
            await session.handle.deny(call_id, DENIED_IN_EDITOR)
        return True

    async def _forward(self, session_id: str, event: Any) -> bool:
        """Send one event to the editor; True when it is the agent's answer."""
        kind, data, _ = ui.unwrap(event)
        updates: list[Any] = []
        if kind == "policy_event":
            thought = str(data.get("content") or data.get("reasoning_content") or "").strip()
            if thought:
                updates.append(AgentThoughtChunk(content=TextContentBlock(text=thought)))
            for req in data.get("tool_reqs") or []:
                if isinstance(req, dict) and req.get("id") and req.get("tool_name") != "answer":
                    updates.append(
                        ToolCallStart(
                            tool_call_id=req["id"],
                            title=" ".join(tools.label(req)),
                            status="in_progress",
                            raw_input=req.get("args"),
                        )
                    )
        elif kind == "tool_result":
            req = data.get("tool_req") or {}
            if req.get("id") and req.get("tool_name") != "answer":
                error = ui.tool_error(data.get("result"))
                updates.append(
                    ToolCallProgress(
                        tool_call_id=req["id"],
                        status="failed" if error else "completed",
                        content=_text_content(error or data.get("result")),
                    )
                )
        elif kind == "error_event":
            req = data.get("tool_req") or {}
            if req.get("id") and data.get("origin") in ("tool", "tool_validation"):
                updates.append(
                    ToolCallProgress(tool_call_id=req["id"], status="failed", content=_text_content(data.get("error")))
                )
        elif kind == "AttachmentEvent" and data.get("origin") == "agent" and data.get("url"):
            name = str(data.get("name") or "file")
            link = ResourceContentBlock(uri=data["url"], name=name, mime_type=data.get("media_type"))
            updates.append(AgentMessageChunk(content=link))
        elif kind == "answer_event":
            answer = data.get("answer")
            text = answer if isinstance(answer, str) else json.dumps(answer, default=str)
            updates.append(AgentMessageChunk(content=TextContentBlock(text=text)))
        for update in updates:
            await self._conn.session_update(session_id=session_id, update=update)
        return kind == "answer_event"


def _task(prompt: list[Any]) -> str:
    """The prompt as one task: its text, then each file the editor attached as context."""
    parts: list[str] = []
    for block in prompt:
        if isinstance(block, TextContentBlock) and block.text.strip():
            parts.append(block.text.strip())
        elif isinstance(block, EmbeddedResourceContentBlock) and (text := getattr(block.resource, "text", None)):
            parts.append(f"<file uri={json.dumps(block.resource.uri)}>\n{text}\n</file>")
        elif isinstance(block, ResourceContentBlock):
            parts.append(f"Linked: {block.uri}")
    return "\n\n".join(parts)


async def _until_paused(handle: AsyncSessionHandle[Any]) -> None:
    """Wait for a pause to land, or for the session to end on its own."""
    deadline = time.monotonic() + PAUSE_WAIT_S
    while time.monotonic() < deadline:
        status = (await handle.status()).status
        if status == "paused" or is_terminal_session_status(status):
            return
        await asyncio.sleep(PAUSE_POLL_S)


def _stop_reason(status: Any) -> str:
    """A finished turn's ACP stop reason; a failure is an error the editor shows."""
    if status.status == "completed":
        return "end_turn"
    if status.status == "interrupted":
        return "cancelled"
    raise RequestError.internal_error(
        {
            "status": status.status,
            "error": getattr(status, "error", None),
            "error_code": getattr(status, "error_code", None),
        }
    )


def _text_content(value: Any) -> list[ContentToolCallContent] | None:
    if value is None or value == "":
        return None
    text = value if isinstance(value, str) else json.dumps(to_jsonable(value), default=str)
    return [ContentToolCallContent(content=TextContentBlock(text=text[:MAX_RESULT_CHARS]))]


def serve() -> None:
    """Serve ACP over stdin and stdout until the editor closes the connection."""

    async def _serve() -> None:
        agent = HaiAcpAgent()
        try:
            await run_agent(agent)
        finally:
            await agent.aclose()

    asyncio.run(_serve())
