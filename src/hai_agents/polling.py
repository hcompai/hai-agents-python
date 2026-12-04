"""Convenience helpers for the common create-and-poll session workflow."""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import enum
import inspect
import json
import logging
import os
import pathlib
import threading
import time
import typing
from dataclasses import dataclass, field

import pydantic
import typing_extensions

from .core.api_error import ApiError
from .core.request_options import RequestOptions
from .sessions import SendSessionMessagesRequestBody_UserMessage
from .tools import Tool, ToolInput, as_tools
from .types.connected_server import ConnectedServer
from .types.session_request_agent import SessionRequestAgent
from .types.session_request_messages import SessionRequestMessages
from .types.session_changes import SessionChanges
from .types.session_changes_answer import SessionChangesAnswer
from .types.file_content import FileContent
from .types.session_event import SessionEvent
from .types.tool_approval_request import ToolApprovalRequest
from .types.tool_definition import ToolDefinition
from .types.trajectory_status import TrajectoryStatus

# Type-only: the client subclasses import from this module, so importing them at
# runtime here would be circular. Annotations are strings (PEP 563), so this is safe.
if typing.TYPE_CHECKING:
    from .client import AsyncClient, Client
    from .types.session import Session
    from .types.session_status import SessionStatus

_logger = logging.getLogger(__name__)


class SessionState(str, enum.Enum):
    """A session's status, the values `TrajectoryStatus` names; each equals its string, so it compares with raw ones.

    Not `SessionStatus`, the model of a session's status response: this is just the status value."""

    QUEUED = "queued"
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    IDLE = "idle"
    AWAITING_TOOL_RESULTS = "awaiting_tool_results"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    INTERRUPTED = "interrupted"

    def __str__(self) -> str:
        return self.value


TERMINAL_SESSION_STATUSES = frozenset(
    {SessionState.COMPLETED, SessionState.FAILED, SessionState.TIMED_OUT, SessionState.INTERRUPTED}
)

# Polling also stops on "idle": the agent finished its turn and is waiting for the next
# user message, which a one-shot wait will never send.
SETTLED_SESSION_STATUSES = TERMINAL_SESSION_STATUSES | {SessionState.IDLE}

# Largest request body the SDK sends, enforced client-side for a clear early error.
MAX_REQUEST_BYTES = 10_000_000


class CreateSessionParams(typing_extensions.TypedDict, total=False):
    """Typed ``create_session`` kwargs; mirror new ``SessionRequest`` fields here to keep autocomplete.

    ``workspace`` and ``sandbox`` stay on this machine, for its shell-mode desktop: the folder it works in, and
    ``False`` to run its commands outside the sandbox.
    """

    agent: typing_extensions.Required[SessionRequestAgent]
    capture_end_state: typing.Optional[bool]
    workflow_type: typing.Optional[str]
    idempotency_key: typing.Optional[str]
    messages: typing.Optional[SessionRequestMessages]
    overrides: typing.Optional[typing.Dict[str, typing.Any]]
    max_steps: typing.Optional[int]
    max_time_s: typing.Optional[float]
    idle_timeout_s: typing.Optional[int]
    group_id: typing.Optional[str]
    metadata: typing.Optional[typing.Dict[str, typing.Any]]
    parent_session_id: typing.Optional[str]
    timezone: typing.Optional[str]
    connections: typing.Optional[typing.Sequence[ConnectedServer]]
    delete_after_min: typing.Optional[int]
    delete_screenshot_after_min: typing.Optional[int]
    queue: typing.Optional[bool]
    workspace: typing.Optional[str]
    sandbox: typing.Union[str, typing.Literal[False], None]


AnswerT = typing_extensions.TypeVar("AnswerT", default=SessionChangesAnswer)


class AnswerValidationError(ValueError):
    """The session's final answer did not match the requested ``answer_schema``."""

    def __init__(self, raw: typing.Any, model: typing.Type[pydantic.BaseModel], error: Exception) -> None:
        self.raw = raw
        super().__init__(f"Final answer does not match {model.__name__}: {error}")


class SessionTimeoutError(TimeoutError):
    """The wait ran out before the session settled; the session may still be running."""

    def __init__(self, session_id: str, budget: str) -> None:
        self.session_id = session_id
        self.budget = budget
        super().__init__(f"Session {session_id} did not settle {budget}")

    def __reduce__(self) -> typing.Tuple[typing.Any, ...]:
        return type(self), (self.session_id, self.budget)


@dataclass(frozen=True)
class SessionRunResult(typing.Generic[AnswerT]):
    """Result returned by ``run_session`` and ``wait_for_session``.

    ``answer`` is the validated ``answer_schema`` instance when one was requested and the
    session completed; otherwise the raw wire value (also at ``final_changes.answer``).

    ``outcome`` is the agent's self-assessed task outcome (``success``/``partial``/
    ``infeasible``/``blocked``), when reported. ``error`` and ``error_code`` describe the
    failure when the session failed or timed out; they come from the authoritative
    ``/status`` response, falling back to ``final_changes``.

    ``pending_approvals`` lists the tool calls held for a decision when the wait stopped on
    them: answer each with ``approve``/``deny`` on the session handle, then wait again.
    """

    id: str
    status: TrajectoryStatus
    events: typing.List[SessionEvent]
    next_from_index: int
    final_changes: typing.Optional[SessionChanges] = None
    answer: typing.Optional[AnswerT] = None
    outcome: typing.Optional[str] = None
    error: typing.Optional[str] = None
    error_code: typing.Optional[str] = None
    pending_approvals: typing.List[ToolApprovalRequest] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.answer is None and self.final_changes is not None:
            object.__setattr__(self, "answer", self.final_changes.answer)
        if self.final_changes is not None:
            for field in ("outcome", "error", "error_code"):
                if getattr(self, field) is None:
                    object.__setattr__(self, field, getattr(self.final_changes, field, None))


def _attach_answer_schema(params: typing.Dict[str, typing.Any], model: typing.Type[typing.Any]) -> None:
    """Bind the model's JSON schema as the agent's ``answer_format``."""
    if not (isinstance(model, type) and issubclass(model, pydantic.BaseModel)):
        raise TypeError(f"answer_schema must be a pydantic.BaseModel subclass, got {model!r}.")
    schema = model.model_json_schema()
    if (params.get("overrides") or {}).get("agent.answer_format") is not None:
        raise ValueError("answer_schema conflicts with overrides['agent.answer_format']; pass only one.")
    agent = params.get("agent")
    if isinstance(agent, str):
        overrides = dict(params.get("overrides") or {})
        overrides["agent.answer_format"] = schema
        params["overrides"] = overrides
    elif isinstance(agent, dict):
        if agent.get("answer_format") is not None:
            raise ValueError("answer_schema conflicts with agent['answer_format']; pass only one.")
        params["agent"] = {**agent, "answer_format": schema}
    elif isinstance(agent, pydantic.BaseModel):
        if getattr(agent, "answer_format", None) is not None:
            raise ValueError("answer_schema conflicts with agent.answer_format; pass only one.")
        params["agent"] = agent.model_copy(update={"answer_format": schema})
    else:
        raise TypeError(f"answer_schema requires an agent reference, got {type(agent).__name__}.")


def _parse_answer(
    raw: typing.Any,
    status: TrajectoryStatus,
    model: typing.Optional[typing.Type[typing.Any]],
) -> typing.Any:
    """Validate a completed or idle session's answer into ``model``; other answers pass through raw.

    An idle session may legitimately have no answer yet, so ``None`` passes through;
    a completed session without a valid answer raises.
    """
    if model is None or status not in (SessionState.COMPLETED, SessionState.IDLE):
        return raw
    if status == SessionState.IDLE and raw is None:
        return None
    try:
        if isinstance(raw, str):
            return model.model_validate_json(raw)
        return model.model_validate(raw)
    except pydantic.ValidationError as exc:
        raise AnswerValidationError(raw, model, exc) from exc


def is_terminal_session_status(status: TrajectoryStatus) -> bool:
    """Return whether a session status is terminal."""
    return status in TERMINAL_SESSION_STATUSES


def is_settled_session_status(status: TrajectoryStatus) -> bool:
    """Return whether a session status should end a polling loop."""
    return status in SETTLED_SESSION_STATUSES


def _request_bytes(payload: typing.Any) -> int:
    def default(obj: typing.Any) -> typing.Any:
        dump = getattr(obj, "model_dump", None)
        return dump(mode="json") if callable(dump) else str(obj)

    return len(json.dumps(payload, default=default).encode("utf-8"))


def assert_request_under_limit(payload: typing.Any, max_bytes: int = MAX_REQUEST_BYTES) -> None:
    """Raise if a request body exceeds ``max_bytes`` once serialized to JSON."""
    size = _request_bytes(payload)
    if size > max_bytes:
        raise ValueError(
            f"Request payload is {size / 1e6:.2f}MB, over the {max_bytes / 1e6:.2f}MB limit. "
            "Downscale images or attach smaller files."
        )


def file_from_path(
    path: typing.Union[str, os.PathLike[str]], *, media_type: typing.Optional[str] = None
) -> FileContent:
    """A file to attach to a user message; the platform guesses ``media_type`` from the name when omitted."""
    file = pathlib.Path(path)
    return FileContent(
        type="base64", source=base64.b64encode(file.read_bytes()).decode("ascii"), name=file.name, media_type=media_type
    )


def _attach_tool_definitions(create_params: typing.Dict[str, typing.Any], tools: typing.Sequence[Tool]) -> None:
    """Set the agent's tools: on an inline agent directly, since the server validates it before applying overrides."""
    if (create_params.get("overrides") or {}).get("agent.tools") is not None:
        raise ValueError("tools conflicts with overrides['agent.tools']; pass only one.")
    definitions = [t.definition() for t in tools]
    agent = create_params.get("agent")
    if isinstance(agent, dict):
        create_params["agent"] = {**agent, "tools": definitions}
    elif isinstance(agent, pydantic.BaseModel):
        create_params["agent"] = agent.model_copy(update={"tools": [ToolDefinition(**d) for d in definitions]})
    else:
        overrides = dict(create_params.get("overrides") or {})
        overrides["agent.tools"] = definitions
        create_params["overrides"] = overrides


class _Advertised:
    """One loop's view of the pending custom tool calls, per the latest ``ActiveStateChangeEvent``.

    The agent re-publishes the surviving list whenever a call settles and reports another
    state once the last one resolves, so a stretch of ``awaiting_tool_results`` events is
    one step's calls. ``stretch`` is the index of the event that opened it: every loop
    reading the same log agrees on it, and it tells a reused call id (``xml_0``) apart
    from the same id in a later step. ``anchored`` is whether this loop read the log from
    where the stretch could have begun.
    """

    def __init__(self, anchored: bool) -> None:
        self.stretch: typing.Optional[int] = None
        self.calls: typing.List[typing.Dict[str, typing.Any]] = []
        self.anchored = anchored

    def read(self, batch: typing.Sequence[SessionEvent], end: int) -> None:
        """Fold in ``batch``, the events just before index ``end``."""
        for index, event in enumerate(batch, start=end - len(batch)):
            if event.type != "ActiveStateChangeEvent":
                continue
            data = event.data
            if hasattr(data, "model_dump"):
                data = data.model_dump()
            if not isinstance(data, dict):
                data = {}
            if data.get("state") == SessionState.AWAITING_TOOL_RESULTS:
                if self.stretch is None:
                    self.stretch = index
                pending = data.get("pending_tool_calls") or []
                self.calls = [c.model_dump() if hasattr(c, "model_dump") else c for c in pending]
            else:
                self.stretch, self.calls, self.anchored = None, [], True

    def adopt(self, other: "_Advertised") -> None:
        self.stretch, self.calls, self.anchored = other.stretch, other.calls, other.anchored


def _json_safe(value: typing.Any) -> typing.Any:
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return str(value)


def _tool_req(call: typing.Dict[str, typing.Any]) -> typing.Dict[str, typing.Any]:
    return {"tool_name": call.get("tool_name", ""), "args": call.get("args") or {}, "id": call.get("id")}


def _call_key(call: typing.Dict[str, typing.Any]) -> str:
    """Dedup key for an advertised call: its id, or a content signature when id is null."""
    cid = call.get("id")
    if cid is not None:
        return str(cid)
    return json.dumps(
        {"tool_name": call.get("tool_name", ""), "args": call.get("args") or {}}, sort_keys=True, default=str
    )


def _tool_result_payload(
    call: typing.Dict[str, typing.Any], result: typing.Any, is_error: bool
) -> typing.Dict[str, typing.Any]:
    if is_error:
        return {"kind": "error_event", "error": str(result), "origin": "client", "tool_req": _tool_req(call)}
    return {"kind": "tool_result", "tool_req": _tool_req(call), "result": _json_safe(result)}


def _execute_tool_call(
    tools_by_name: typing.Mapping[str, Tool], call: typing.Dict[str, typing.Any]
) -> typing.Dict[str, typing.Any]:
    """Run one pending call locally and shape the ``tool_result`` payload."""
    name = call.get("tool_name", "")
    local_tool = tools_by_name.get(name)
    result: typing.Any
    is_error = True
    if local_tool is None:
        result = f"Tool {name!r} is not registered with this client."
    else:
        try:
            result = local_tool.fn(**(call.get("args") or {}))
            if inspect.isawaitable(result):
                result = _run_awaitable(result)
        except Exception as exc:
            result = f"{type(exc).__name__}: {exc}"
        else:
            is_error = False
    return _tool_result_payload(call, result, is_error)


async def _await_result(value: typing.Awaitable[typing.Any]) -> typing.Any:
    return await value


def _run_awaitable(value: typing.Awaitable[typing.Any]) -> typing.Any:
    """``asyncio.run`` fails inside a running loop (e.g. notebooks); run on a fresh thread there."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_await_result(value))
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _await_result(value)).result()


async def _async_execute_tool_call(
    tools_by_name: typing.Mapping[str, Tool], call: typing.Dict[str, typing.Any]
) -> typing.Dict[str, typing.Any]:
    """Async version of ``_execute_tool_call``; awaits coroutine tools."""
    name = call.get("tool_name", "")
    local_tool = tools_by_name.get(name)
    result: typing.Any
    is_error = True
    if local_tool is None:
        result = f"Tool {name!r} is not registered with this client."
    else:
        try:
            args = call.get("args") or {}
            result = await asyncio.get_running_loop().run_in_executor(None, lambda: local_tool.fn(**args))
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            result = f"{type(exc).__name__}: {exc}"
        else:
            is_error = False
    return _tool_result_payload(call, result, is_error)


def _tool_results_body(results: typing.List[typing.Dict[str, typing.Any]]) -> typing.Dict[str, typing.Any]:
    return results[0] if len(results) == 1 else {"type": "batch", "results": results}


def _approval_body(call_id: str, action: str, message: typing.Optional[str]) -> typing.Dict[str, typing.Any]:
    body: typing.Dict[str, typing.Any] = {"type": "tool_approval_response", "call_id": call_id, "action": action}
    if message is not None:
        body["message"] = message
    return body


def _holds_for_approval(status: typing.Any) -> bool:
    """Only held calls block the session: nothing a tool loop runs will settle them."""
    return (
        status.status == SessionState.AWAITING_TOOL_RESULTS
        and bool(getattr(status, "pending_approvals", None))
        and not getattr(status, "pending_tool_calls", None)
    )


class _Decisions:
    """Held calls a handle approved or denied, each tied to the step count it was held at."""

    def __init__(self) -> None:
        self._held: typing.Dict[typing.Optional[str], typing.Optional[int]] = {}
        self._decided: typing.Dict[str, typing.Optional[int]] = {}

    def add(self, call_id: str, status: typing.Any) -> None:
        """Tie a decision to the step ``status``, read after it, holds the call at; a call no longer held needs none."""
        if status is not None:
            self.undecided(status)
        if call_id in self._held:
            self._decided[call_id] = self._held[call_id]

    def undecided(self, status: typing.Any) -> typing.List[ToolApprovalRequest]:
        """Held calls not yet decided; a decision lapses once its call leaves the list or a later step holds it."""
        held = list(getattr(status, "pending_approvals", None) or [])
        steps = getattr(status, "steps", None)
        listed = {request.tool_req.id for request in held}
        self._decided = {
            call_id: at
            for call_id, at in self._decided.items()
            if call_id in listed and (at is None or steps is None or at == steps)
        }
        undecided = [request for request in held if request.tool_req.id not in self._decided]
        self._held = {request.tool_req.id: steps for request in undecided}
        return undecided


def _ends_wait(
    status: SessionStatus, dispatch: typing.Optional[_ToolDispatch], undecided: typing.Sequence[ToolApprovalRequest]
) -> bool:
    """Whether a wait stops on ``status``; a hold on decided calls lasts until the agent picks the decisions up."""
    if _holds_for_approval(status):
        return bool(undecided)
    return is_settled_session_status(status.status) or (
        status.status == SessionState.AWAITING_TOOL_RESULTS and dispatch is None
    )


def _raise_unless_posted(response: typing.Any) -> None:
    """409 means the session finished and settled the calls itself; the status poll will exit the loop."""
    if 200 <= response.status_code < 300 or response.status_code == 409:
        return
    raise ApiError(status_code=response.status_code, headers=dict(response.headers), body=response.text)


def _replayed(changes: typing.Optional[SessionChanges]) -> _Advertised:
    replayed = _Advertised(anchored=True)
    if changes is not None:
        events = changes.new_events or []
        replayed.read(events, (getattr(changes, "first_index", None) or 0) + len(events))
    return replayed


def _recover_pending_tool_calls(client: Client, id: str) -> _Advertised:
    """A loop that joins mid-stream may start past the advertising event; replay from 0 to find the latest batch."""
    return _replayed(
        client.sessions.get_session_changes(id, from_index=0, limit=None, include_events=True, wait_for_seconds=0)
    )


async def _async_recover_pending_tool_calls(client: AsyncClient, id: str) -> _Advertised:
    return _replayed(
        await client.sessions.get_session_changes(id, from_index=0, limit=None, include_events=True, wait_for_seconds=0)
    )


def _is_transient(status_code: int) -> bool:
    return status_code in (408, 429) or status_code >= 500


def _post_tool_results(client: Client, id: str, results: typing.List[typing.Dict[str, typing.Any]]) -> None:
    _post_settlement(client, id, "tool_results", _tool_results_body(results))


def _post_settlement(client: Client, id: str, route: str, body: typing.Dict[str, typing.Any]) -> None:
    # The shared client would retry 409s; here a 409 is a final answer (session settled), so retry transient codes only.
    for attempt in range(3):
        response = client._client_wrapper.httpx_client.request(
            f"api/v2/sessions/{id}/{route}",
            method="POST",
            json=body,
            headers={"content-type": "application/json"},
            request_options=RequestOptions(max_retries=0),
        )
        if not _is_transient(response.status_code) or attempt == 2:
            break
        time.sleep(min(0.5 * 2**attempt, 2.0))
    _raise_unless_posted(response)


async def _async_post_tool_results(
    client: AsyncClient, id: str, results: typing.List[typing.Dict[str, typing.Any]]
) -> None:
    await _async_post_settlement(client, id, "tool_results", _tool_results_body(results))


async def _async_post_settlement(client: AsyncClient, id: str, route: str, body: typing.Dict[str, typing.Any]) -> None:
    for attempt in range(3):
        response = await client._client_wrapper.httpx_client.request(
            f"api/v2/sessions/{id}/{route}",
            method="POST",
            json=body,
            headers={"content-type": "application/json"},
            request_options=RequestOptions(max_retries=0),
        )
        if not _is_transient(response.status_code) or attempt == 2:
            break
        await asyncio.sleep(min(0.5 * 2**attempt, 2.0))
    _raise_unless_posted(response)


class _UnpostedResults:
    """Results run but not yet posted, per step and call: a retry after a failed post re-sends them instead of running
    the tool again. A handle shares one across every dispatch it builds, a wait's own ``tools`` included."""

    def __init__(self) -> None:
        self._results: typing.Dict[typing.Tuple[typing.Optional[int], str], typing.Dict[str, typing.Any]] = {}
        self._lock = threading.Lock()

    def get(
        self, stretch: typing.Optional[int], call: typing.Dict[str, typing.Any]
    ) -> typing.Optional[typing.Dict[str, typing.Any]]:
        with self._lock:
            return self._results.get((stretch, _call_key(call)))

    def keep(
        self, stretch: typing.Optional[int], call: typing.Dict[str, typing.Any], result: typing.Dict[str, typing.Any]
    ) -> None:
        with self._lock:
            self._results[(stretch, _call_key(call))] = result

    def posted(self, stretch: typing.Optional[int], calls: typing.Sequence[typing.Dict[str, typing.Any]]) -> None:
        with self._lock:
            for c in calls:
                self._results.pop((stretch, _call_key(c)), None)


class _ToolDispatch(typing.List[Tool]):
    """Custom tools plus the calls already claimed; a handle shares one across its waits and streams."""

    def __init__(
        self, tools: typing.Sequence[ToolInput], unposted: typing.Optional[_UnpostedResults] = None
    ) -> None:
        super().__init__(as_tools(tools))
        self.tools_by_name = {t.name: t for t in self}
        self.unposted = unposted if unposted is not None else _UnpostedResults()
        self._claimed: typing.Set[typing.Tuple[typing.Optional[int], str]] = set()
        self._lock = threading.Lock()

    def claim(self, advertised: _Advertised) -> typing.List[typing.Dict[str, typing.Any]]:
        """Return the advertised calls no loop has claimed yet, claiming them."""
        with self._lock:
            fresh = [c for c in advertised.calls if (advertised.stretch, _call_key(c)) not in self._claimed]
            self._claimed.update((advertised.stretch, _call_key(c)) for c in fresh)
        return fresh

    def release(self, stretch: typing.Optional[int], calls: typing.Sequence[typing.Dict[str, typing.Any]]) -> None:
        with self._lock:
            self._claimed.difference_update((stretch, _call_key(c)) for c in calls)


def _tool_dispatch(tools: typing.Optional[typing.Sequence[ToolInput]]) -> typing.Optional[_ToolDispatch]:
    if isinstance(tools, _ToolDispatch):
        return tools
    return _ToolDispatch(tools) if tools else None


def _caught_up(batch: typing.Sequence[SessionEvent], limit: typing.Optional[int]) -> bool:
    """Only a short page proves the cursor reached the live tip; without a positive ``limit`` no page is full."""
    return not limit or len(batch) < limit


def _answer_tool_calls(
    client: Client,
    id: str,
    dispatch: _ToolDispatch,
    advertised: _Advertised,
    status: SessionStatus,
    caught_up: bool,
) -> None:
    """Run and post the calls the session awaits, each once per step."""
    # The live status describes the tip: a lagging cursor's advertised calls may already be answered.
    if not caught_up or status.status != SessionState.AWAITING_TOOL_RESULTS or _holds_for_approval(status):
        return
    if not advertised.anchored or not advertised.calls:
        advertised.adopt(_recover_pending_tool_calls(client, id))
    calls = dispatch.claim(advertised)
    if calls:
        try:
            results = []
            for c in calls:
                result = dispatch.unposted.get(advertised.stretch, c)
                if result is None:
                    result = _execute_tool_call(dispatch.tools_by_name, c)
                    dispatch.unposted.keep(advertised.stretch, c, result)
                results.append(result)
            _post_tool_results(client, id, results)
            dispatch.unposted.posted(advertised.stretch, calls)
        except BaseException:
            dispatch.release(advertised.stretch, calls)
            raise


async def _async_answer_tool_calls(
    client: AsyncClient,
    id: str,
    dispatch: _ToolDispatch,
    advertised: _Advertised,
    status: SessionStatus,
    caught_up: bool,
) -> None:
    """Async version of ``_answer_tool_calls``."""
    if not caught_up or status.status != SessionState.AWAITING_TOOL_RESULTS or _holds_for_approval(status):
        return
    if not advertised.anchored or not advertised.calls:
        advertised.adopt(await _async_recover_pending_tool_calls(client, id))
    calls = dispatch.claim(advertised)
    if calls:
        try:
            results = []
            for c in calls:
                result = dispatch.unposted.get(advertised.stretch, c)
                if result is None:
                    result = await _async_execute_tool_call(dispatch.tools_by_name, c)
                    dispatch.unposted.keep(advertised.stretch, c, result)
                results.append(result)
            await _async_post_tool_results(client, id, results)
            dispatch.unposted.posted(advertised.stretch, calls)
        except BaseException:
            dispatch.release(advertised.stretch, calls)
            raise


def _cursor_after(cursor: int, changes: typing.Optional[SessionChanges]) -> int:
    """Cursor past ``changes``; starts at the server's ``first_index`` when it skipped evicted events."""
    if changes is None:
        return cursor
    # Duck-typed changes (the SDK's test fakes) may omit the field.
    first_index = getattr(changes, "first_index", None)
    start = cursor if first_index is None else first_index
    if start > cursor:
        _logger.warning("Skipped %d session events evicted before they were read", start - cursor)
    return start + len(changes.new_events or [])


def _settled_cleanly(status: TrajectoryStatus) -> bool:
    return status in (SessionState.COMPLETED, SessionState.IDLE)


def _final_changes(
    client: Client,
    id: str,
    last_changes: typing.Optional[SessionChanges],
    limit: typing.Optional[int],
    status: TrajectoryStatus,
) -> typing.Optional[SessionChanges]:
    """The terminal answer lives in ``/changes``; fetch it once if streaming didn't surface it.

    On failure statuses the error fields land after the last streamed poll, so always refetch.
    """
    if _settled_cleanly(status) and last_changes is not None and last_changes.answer is not None:
        return last_changes
    fetched = client.sessions.get_session_changes(
        id, from_index=0, limit=limit, include_events=False, wait_for_seconds=0
    )
    return fetched or last_changes


def wait_for_session(
    client: Client,
    id: str,
    *,
    from_index: int = 0,
    wait_for_seconds: int = 20,
    limit: typing.Optional[int] = None,
    include_events: bool = True,
    timeout_seconds: typing.Optional[float] = None,
    poll_backoff_seconds: float = 0.0,
    max_polls: typing.Optional[int] = None,
    answer_schema: typing.Optional[typing.Type[AnswerT]] = None,
    tools: typing.Optional[typing.Sequence[ToolInput]] = None,
) -> SessionRunResult[AnswerT]:
    """Poll a session until it settles (terminal, or idle awaiting the next message), running custom tools along the way.

    Without ``tools``, a session awaiting tool results also ends the wait, since nothing here will answer it.
    Calls held for approval end it too, listed on ``result.pending_approvals``.

    Status is read from ``/status`` (authoritative); ``/changes`` only feeds
    events and the final answer, since it 204s whenever no new events exist past
    ``from_index`` -- even after the session has finished.
    """
    return _wait(
        client,
        id,
        _Decisions(),
        from_index=from_index,
        wait_for_seconds=wait_for_seconds,
        limit=limit,
        include_events=include_events,
        timeout_seconds=timeout_seconds,
        poll_backoff_seconds=poll_backoff_seconds,
        max_polls=max_polls,
        answer_schema=answer_schema,
        tools=tools,
    )


def _wait(
    client: Client,
    id: str,
    decisions: _Decisions,
    *,
    from_index: int = 0,
    wait_for_seconds: int = 20,
    limit: typing.Optional[int] = None,
    include_events: bool = True,
    timeout_seconds: typing.Optional[float] = None,
    poll_backoff_seconds: float = 0.0,
    max_polls: typing.Optional[int] = None,
    answer_schema: typing.Optional[typing.Type[AnswerT]] = None,
    tools: typing.Optional[typing.Sequence[ToolInput]] = None,
) -> SessionRunResult[AnswerT]:
    """``wait_for_session``, which a hold on calls in ``decisions`` alone does not stop."""
    dispatch = _tool_dispatch(tools)
    advertised = _Advertised(anchored=from_index == 0)
    if dispatch is not None and not include_events:
        raise ValueError("tools require include_events=True: pending calls arrive on the event stream.")
    events: typing.List[SessionEvent] = []
    next_from_index = from_index
    last_changes: typing.Optional[SessionChanges] = None
    polls = 0
    # The first poll never blocks: past the last event of a settled session, it would wait out the long-poll.
    caught_up = False
    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds

    while max_polls is None or polls < max_polls:
        polls += 1
        if deadline is not None and time.monotonic() >= deadline:
            raise SessionTimeoutError(id, f"within {timeout_seconds}s")

        batch: typing.List[SessionEvent] = []
        if include_events:
            changes = client.sessions.get_session_changes(
                id,
                from_index=next_from_index,
                limit=limit,
                include_events=True,
                wait_for_seconds=wait_for_seconds if caught_up else 0,
            )
            if changes is not None:
                last_changes = changes
                batch = changes.new_events or []
                events.extend(batch)
                next_from_index = _cursor_after(next_from_index, changes)
                advertised.read(batch, next_from_index)
        caught_up = _caught_up(batch, limit)

        status = client.sessions.get_session_status(id)
        undecided = decisions.undecided(status)
        if _ends_wait(status, dispatch, undecided):
            if include_events:
                while True:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise SessionTimeoutError(id, f"within {timeout_seconds}s")
                    tail = client.sessions.get_session_changes(
                        id, from_index=next_from_index, limit=limit, include_events=True, wait_for_seconds=0
                    )
                    batch = tail.new_events or [] if tail is not None else []
                    if not batch:
                        break
                    if tail.answer is not None:
                        last_changes = tail
                    events.extend(batch)
                    next_from_index = _cursor_after(next_from_index, tail)
            changes = _final_changes(client, id, last_changes, limit, status.status)
            raw = changes.answer if changes is not None else None
            return SessionRunResult(
                id=id,
                status=status.status,
                events=events,
                next_from_index=next_from_index,
                final_changes=changes,
                answer=_parse_answer(raw, status.status, answer_schema),
                outcome=status.outcome,
                error=status.error,
                error_code=status.error_code,
                pending_approvals=undecided,
            )

        if dispatch is not None:
            _answer_tool_calls(client, id, dispatch, advertised, status, caught_up)

        # The long-poll above paces the loop when streaming events; otherwise sleep.
        if not include_events:
            time.sleep(poll_backoff_seconds or wait_for_seconds)
        elif poll_backoff_seconds > 0:
            time.sleep(poll_backoff_seconds)

    raise SessionTimeoutError(id, f"before max_polls={max_polls}")


def run_session(
    client: Client,
    *,
    wait_for_seconds: int = 20,
    include_events: bool = True,
    timeout_seconds: typing.Optional[float] = None,
    poll_backoff_seconds: float = 0.0,
    max_polls: typing.Optional[int] = None,
    answer_schema: typing.Optional[typing.Type[AnswerT]] = None,
    tools: typing.Optional[typing.Sequence[ToolInput]] = None,
    **create_params: typing_extensions.Unpack[CreateSessionParams],
) -> SessionRunResult[AnswerT]:
    """Create a session, then poll until it settles, running custom tools along the way.

    ``answer_schema`` binds a pydantic model as the agent's ``answer_format`` and
    validates the final answer back into it: ``result.answer`` is a model instance.
    """
    normalized_tools = as_tools(tools) if tools else []
    params: typing.Dict[str, typing.Any] = dict(create_params)
    if normalized_tools:
        _attach_tool_definitions(params, normalized_tools)
    if answer_schema is not None:
        _attach_answer_schema(params, answer_schema)
    assert_request_under_limit(params)
    session = client.sessions.create_session(**params)
    return wait_for_session(
        client,
        session.id,
        wait_for_seconds=wait_for_seconds,
        include_events=include_events,
        timeout_seconds=timeout_seconds,
        poll_backoff_seconds=poll_backoff_seconds,
        max_polls=max_polls,
        answer_schema=answer_schema,
        tools=normalized_tools or None,
    )


async def _async_final_changes(
    client: AsyncClient,
    id: str,
    last_changes: typing.Optional[SessionChanges],
    limit: typing.Optional[int],
    status: TrajectoryStatus,
) -> typing.Optional[SessionChanges]:
    """Async version of ``_final_changes``."""
    if _settled_cleanly(status) and last_changes is not None and last_changes.answer is not None:
        return last_changes
    fetched = await client.sessions.get_session_changes(
        id, from_index=0, limit=limit, include_events=False, wait_for_seconds=0
    )
    return fetched or last_changes


async def async_wait_for_session(
    client: AsyncClient,
    id: str,
    *,
    from_index: int = 0,
    wait_for_seconds: int = 20,
    limit: typing.Optional[int] = None,
    include_events: bool = True,
    timeout_seconds: typing.Optional[float] = None,
    poll_backoff_seconds: float = 0.0,
    max_polls: typing.Optional[int] = None,
    answer_schema: typing.Optional[typing.Type[AnswerT]] = None,
    tools: typing.Optional[typing.Sequence[ToolInput]] = None,
) -> SessionRunResult[AnswerT]:
    """Async version of ``wait_for_session``."""
    return await _async_wait(
        client,
        id,
        _Decisions(),
        from_index=from_index,
        wait_for_seconds=wait_for_seconds,
        limit=limit,
        include_events=include_events,
        timeout_seconds=timeout_seconds,
        poll_backoff_seconds=poll_backoff_seconds,
        max_polls=max_polls,
        answer_schema=answer_schema,
        tools=tools,
    )


async def _async_wait(
    client: AsyncClient,
    id: str,
    decisions: _Decisions,
    *,
    from_index: int = 0,
    wait_for_seconds: int = 20,
    limit: typing.Optional[int] = None,
    include_events: bool = True,
    timeout_seconds: typing.Optional[float] = None,
    poll_backoff_seconds: float = 0.0,
    max_polls: typing.Optional[int] = None,
    answer_schema: typing.Optional[typing.Type[AnswerT]] = None,
    tools: typing.Optional[typing.Sequence[ToolInput]] = None,
) -> SessionRunResult[AnswerT]:
    """Async version of ``_wait``."""
    dispatch = _tool_dispatch(tools)
    advertised = _Advertised(anchored=from_index == 0)
    if dispatch is not None and not include_events:
        raise ValueError("tools require include_events=True: pending calls arrive on the event stream.")
    events: typing.List[SessionEvent] = []
    next_from_index = from_index
    last_changes: typing.Optional[SessionChanges] = None
    polls = 0
    caught_up = False
    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds

    while max_polls is None or polls < max_polls:
        polls += 1
        if deadline is not None and time.monotonic() >= deadline:
            raise SessionTimeoutError(id, f"within {timeout_seconds}s")

        batch: typing.List[SessionEvent] = []
        if include_events:
            changes = await client.sessions.get_session_changes(
                id,
                from_index=next_from_index,
                limit=limit,
                include_events=True,
                wait_for_seconds=wait_for_seconds if caught_up else 0,
            )
            if changes is not None:
                last_changes = changes
                batch = changes.new_events or []
                events.extend(batch)
                next_from_index = _cursor_after(next_from_index, changes)
                advertised.read(batch, next_from_index)
        caught_up = _caught_up(batch, limit)

        status = await client.sessions.get_session_status(id)
        undecided = decisions.undecided(status)
        if _ends_wait(status, dispatch, undecided):
            if include_events:
                while True:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise SessionTimeoutError(id, f"within {timeout_seconds}s")
                    tail = await client.sessions.get_session_changes(
                        id, from_index=next_from_index, limit=limit, include_events=True, wait_for_seconds=0
                    )
                    batch = tail.new_events or [] if tail is not None else []
                    if not batch:
                        break
                    if tail.answer is not None:
                        last_changes = tail
                    events.extend(batch)
                    next_from_index = _cursor_after(next_from_index, tail)
            changes = await _async_final_changes(client, id, last_changes, limit, status.status)
            raw = changes.answer if changes is not None else None
            return SessionRunResult(
                id=id,
                status=status.status,
                events=events,
                next_from_index=next_from_index,
                final_changes=changes,
                answer=_parse_answer(raw, status.status, answer_schema),
                outcome=status.outcome,
                error=status.error,
                error_code=status.error_code,
                pending_approvals=undecided,
            )

        if dispatch is not None:
            await _async_answer_tool_calls(client, id, dispatch, advertised, status, caught_up)

        if not include_events:
            await asyncio.sleep(poll_backoff_seconds or wait_for_seconds)
        elif poll_backoff_seconds > 0:
            await asyncio.sleep(poll_backoff_seconds)

    raise SessionTimeoutError(id, f"before max_polls={max_polls}")


async def async_run_session(
    client: AsyncClient,
    *,
    wait_for_seconds: int = 20,
    include_events: bool = True,
    timeout_seconds: typing.Optional[float] = None,
    poll_backoff_seconds: float = 0.0,
    max_polls: typing.Optional[int] = None,
    answer_schema: typing.Optional[typing.Type[AnswerT]] = None,
    tools: typing.Optional[typing.Sequence[ToolInput]] = None,
    **create_params: typing_extensions.Unpack[CreateSessionParams],
) -> SessionRunResult[AnswerT]:
    """Async version of ``run_session``."""
    normalized_tools = as_tools(tools) if tools else []
    params: typing.Dict[str, typing.Any] = dict(create_params)
    if normalized_tools:
        _attach_tool_definitions(params, normalized_tools)
    if answer_schema is not None:
        _attach_answer_schema(params, answer_schema)
    assert_request_under_limit(params)
    session = await client.sessions.create_session(**params)
    return await async_wait_for_session(
        client,
        session.id,
        wait_for_seconds=wait_for_seconds,
        include_events=include_events,
        timeout_seconds=timeout_seconds,
        poll_backoff_seconds=poll_backoff_seconds,
        max_polls=max_polls,
        answer_schema=answer_schema,
        tools=normalized_tools or None,
    )


def stream_session(
    client: Client,
    id: str,
    *,
    from_index: int = 0,
    wait_for_seconds: int = 20,
    limit: typing.Optional[int] = None,
    until: typing_extensions.Literal["settled", "terminal"] = "settled",
    timeout_seconds: typing.Optional[float] = None,
    tools: typing.Optional[typing.Sequence[ToolInput]] = None,
) -> typing.Iterator[SessionEvent]:
    """Yield a session's events incrementally as they arrive, until it stops.

    Wraps the long-poll loop: each poll yields the events past the cursor, then the
    loop reads the authoritative status and stops per ``until`` (``"settled"`` =
    terminal or idle; ``"terminal"`` keeps the stream open across the idle turns of
    an interactive session). A final non-blocking drain loop flushes any backlog
    remaining when it stops.

    With ``tools``, each poll then runs the custom tool calls the session awaits and
    posts their results. Without them the stream is a read-only view that keeps
    polling through ``awaiting_tool_results``, for calls another process answers.
    Calls held for approval keep either stream open: answer each with ``approve``/``deny``
    on the session handle when its ``ToolApprovalRequestedEvent`` arrives.

    Args:
        client: Client bound to the session.
        id: Session id to stream.
        from_index: Event index to start from; 0 replays the whole trajectory.
        wait_for_seconds: Server long-poll window per request.
        limit: Optional cap on events returned per poll.
        until: Stop on ``"settled"`` (terminal or idle) or only on ``"terminal"``.
        timeout_seconds: Optional overall wall-clock budget.
        tools: Custom tools to run when the agent calls them.

    Yields:
        Each new ``SessionEvent`` in order.

    Raises:
        SessionTimeoutError: If ``timeout_seconds`` elapses before the session stops.
    """
    for _, event in _indexed_stream(
        client,
        id,
        from_index=from_index,
        wait_for_seconds=wait_for_seconds,
        limit=limit,
        until=until,
        timeout_seconds=timeout_seconds,
        tools=tools,
    ):
        yield event


def _indexed_stream(
    client: Client,
    id: str,
    *,
    from_index: int,
    wait_for_seconds: int,
    limit: typing.Optional[int],
    until: typing_extensions.Literal["settled", "terminal"],
    timeout_seconds: typing.Optional[float],
    tools: typing.Optional[typing.Sequence[ToolInput]],
) -> typing.Iterator[typing.Tuple[int, SessionEvent]]:
    """``stream_session``, pairing each event with its index in the session's event log."""
    should_stop = is_terminal_session_status if until == "terminal" else is_settled_session_status
    dispatch = _tool_dispatch(tools)
    advertised = _Advertised(anchored=from_index == 0)
    next_from_index = from_index
    # The first poll never blocks: past the last event of a settled session, it would wait out the long-poll.
    caught_up = False
    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds

    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise SessionTimeoutError(id, f"within {timeout_seconds}s")

        batch: typing.List[SessionEvent] = []
        changes = client.sessions.get_session_changes(
            id,
            from_index=next_from_index,
            limit=limit,
            include_events=True,
            wait_for_seconds=wait_for_seconds if caught_up else 0,
        )
        if changes is not None:
            batch = changes.new_events or []
            next_from_index = _cursor_after(next_from_index, changes)
            yield from enumerate(batch, start=next_from_index - len(batch))
            advertised.read(batch, next_from_index)
        caught_up = _caught_up(batch, limit)

        status = client.sessions.get_session_status(id)
        if should_stop(status.status):
            # Drain to exhaustion: with ``limit``, one page may not cover the backlog past the
            # cursor. Keep honoring the wall-clock budget so a large tail cannot outlive
            # ``timeout_seconds``.
            while True:
                if deadline is not None and time.monotonic() >= deadline:
                    raise SessionTimeoutError(id, f"within {timeout_seconds}s")
                tail = client.sessions.get_session_changes(
                    id, from_index=next_from_index, limit=limit, include_events=True, wait_for_seconds=0
                )
                batch = tail.new_events or [] if tail is not None else []
                if not batch:
                    return
                next_from_index = _cursor_after(next_from_index, tail)
                yield from enumerate(batch, start=next_from_index - len(batch))

        if dispatch is not None:
            _answer_tool_calls(client, id, dispatch, advertised, status, caught_up)


async def async_stream_session(
    client: AsyncClient,
    id: str,
    *,
    from_index: int = 0,
    wait_for_seconds: int = 20,
    limit: typing.Optional[int] = None,
    until: typing_extensions.Literal["settled", "terminal"] = "settled",
    timeout_seconds: typing.Optional[float] = None,
    tools: typing.Optional[typing.Sequence[ToolInput]] = None,
) -> typing.AsyncIterator[SessionEvent]:
    """Async version of ``stream_session``."""
    async for _, event in _async_indexed_stream(
        client,
        id,
        from_index=from_index,
        wait_for_seconds=wait_for_seconds,
        limit=limit,
        until=until,
        timeout_seconds=timeout_seconds,
        tools=tools,
    ):
        yield event


async def _async_indexed_stream(
    client: AsyncClient,
    id: str,
    *,
    from_index: int,
    wait_for_seconds: int,
    limit: typing.Optional[int],
    until: typing_extensions.Literal["settled", "terminal"],
    timeout_seconds: typing.Optional[float],
    tools: typing.Optional[typing.Sequence[ToolInput]],
) -> typing.AsyncIterator[typing.Tuple[int, SessionEvent]]:
    """Async version of ``_indexed_stream``."""
    should_stop = is_terminal_session_status if until == "terminal" else is_settled_session_status
    dispatch = _tool_dispatch(tools)
    advertised = _Advertised(anchored=from_index == 0)
    next_from_index = from_index
    caught_up = False
    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds

    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise SessionTimeoutError(id, f"within {timeout_seconds}s")

        batch: typing.List[SessionEvent] = []
        changes = await client.sessions.get_session_changes(
            id,
            from_index=next_from_index,
            limit=limit,
            include_events=True,
            wait_for_seconds=wait_for_seconds if caught_up else 0,
        )
        if changes is not None:
            batch = changes.new_events or []
            next_from_index = _cursor_after(next_from_index, changes)
            for indexed in enumerate(batch, start=next_from_index - len(batch)):
                yield indexed
            advertised.read(batch, next_from_index)
        caught_up = _caught_up(batch, limit)

        status = await client.sessions.get_session_status(id)
        if should_stop(status.status):
            # Drain to exhaustion: with ``limit``, one page may not cover the backlog past the
            # cursor. Keep honoring the wall-clock budget so a large tail cannot outlive
            # ``timeout_seconds``.
            while True:
                if deadline is not None and time.monotonic() >= deadline:
                    raise SessionTimeoutError(id, f"within {timeout_seconds}s")
                tail = await client.sessions.get_session_changes(
                    id, from_index=next_from_index, limit=limit, include_events=True, wait_for_seconds=0
                )
                batch = tail.new_events or [] if tail is not None else []
                if not batch:
                    return
                next_from_index = _cursor_after(next_from_index, tail)
                for indexed in enumerate(batch, start=next_from_index - len(batch)):
                    yield indexed

        if dispatch is not None:
            await _async_answer_tool_calls(client, id, dispatch, advertised, status, caught_up)


class SessionHandle(typing.Generic[AnswerT]):
    """A created session bound to its client: object-oriented sugar over the polling helpers."""

    def __init__(
        self,
        client: Client,
        id: str,
        answer_schema: typing.Optional[typing.Type[AnswerT]] = None,
        tools: typing.Optional[typing.Sequence[ToolInput]] = None,
    ) -> None:
        self._client = client
        self._answer_schema = answer_schema
        self._unposted = _UnpostedResults()
        self._tools = _ToolDispatch(tools, self._unposted) if tools else None
        self._decisions = _Decisions()
        self._next_from_index = 0
        self.id = id

    def get(self) -> Session:
        return self._client.sessions.get_session(self.id)

    def status(self) -> SessionStatus:
        return self._client.sessions.get_session_status(self.id)

    def changes(self, *, from_index: int = 0, **kwargs: typing.Any) -> typing.Optional[SessionChanges]:
        return self._client.sessions.get_session_changes(self.id, from_index=from_index, **kwargs)

    def send_message(self, message: typing.Any) -> None:
        if isinstance(message, str):
            message = SendSessionMessagesRequestBody_UserMessage(message=message)
        assert_request_under_limit(message)
        self._client.sessions.send_session_messages(self.id, request=message)

    def pause(self) -> None:
        self._client.sessions.pause_session(self.id)

    def resume(self) -> None:
        self._client.sessions.resume_session(self.id)

    def cancel(self) -> None:
        self._client.sessions.cancel_session(self.id)

    def force_answer(self) -> None:
        self._client.sessions.force_session_answer(self.id)

    def approve(self, call_id: str) -> None:
        """Run a call listed in ``pending_approvals``."""
        _post_settlement(self._client, self.id, "tool_approvals", _approval_body(call_id, "approve", None))
        self._decisions.add(call_id, self._status_after_decision())

    def deny(self, call_id: str, message: typing.Optional[str] = None) -> None:
        """Refuse a call listed in ``pending_approvals``; the model reads ``message``."""
        _post_settlement(self._client, self.id, "tool_approvals", _approval_body(call_id, "deny", message))
        self._decisions.add(call_id, self._status_after_decision())

    def _status_after_decision(self) -> typing.Optional[SessionStatus]:
        try:
            return self.status()
        except Exception as exc:
            _logger.debug("status read after a decision on %s failed: %s", self.id, exc)
            return None

    def wait_for_completion(self, **kwargs: typing.Any) -> SessionRunResult[AnswerT]:
        """Block until settled (terminal or idle), reading past the cursor; holds this handle decided do not end it."""
        kwargs.setdefault("from_index", self._next_from_index)
        kwargs.setdefault("answer_schema", self._answer_schema)
        kwargs["tools"] = self._dispatch_for(kwargs.get("tools"))
        result = _wait(self._client, self.id, self._decisions, **kwargs)
        self._next_from_index = max(self._next_from_index, result.next_from_index)
        return result

    def stream(
        self,
        *,
        from_index: typing.Optional[int] = None,
        wait_for_seconds: int = 20,
        limit: typing.Optional[int] = None,
        until: typing_extensions.Literal["settled", "terminal"] = "settled",
        timeout_seconds: typing.Optional[float] = None,
        tools: typing.Optional[typing.Sequence[ToolInput]] = None,
    ) -> typing.Iterator[SessionEvent]:
        """Yield events from the cursor until settled; each ``tools`` call (default: the handle's) runs once."""
        for index, event in _indexed_stream(
            self._client,
            self.id,
            from_index=self._next_from_index if from_index is None else from_index,
            wait_for_seconds=wait_for_seconds,
            limit=limit,
            until=until,
            timeout_seconds=timeout_seconds,
            tools=self._dispatch_for(tools),
        ):
            self._next_from_index = max(self._next_from_index, index + 1)
            yield event

    def _dispatch_for(self, tools: typing.Optional[typing.Sequence[ToolInput]]) -> typing.Optional[_ToolDispatch]:
        """The handle's dispatch, or one for a wait's own ``tools`` that keeps the handle's unposted results."""
        if tools is None:
            return self._tools
        return _ToolDispatch(tools, self._unposted) if tools else None


class AsyncSessionHandle(typing.Generic[AnswerT]):
    """Async version of :class:`SessionHandle`."""

    def __init__(
        self,
        client: AsyncClient,
        id: str,
        answer_schema: typing.Optional[typing.Type[AnswerT]] = None,
        tools: typing.Optional[typing.Sequence[ToolInput]] = None,
    ) -> None:
        self._client = client
        self._answer_schema = answer_schema
        self._unposted = _UnpostedResults()
        self._tools = _ToolDispatch(tools, self._unposted) if tools else None
        self._decisions = _Decisions()
        self._next_from_index = 0
        self.id = id

    async def get(self) -> Session:
        return await self._client.sessions.get_session(self.id)

    async def status(self) -> SessionStatus:
        return await self._client.sessions.get_session_status(self.id)

    async def changes(self, *, from_index: int = 0, **kwargs: typing.Any) -> typing.Optional[SessionChanges]:
        return await self._client.sessions.get_session_changes(self.id, from_index=from_index, **kwargs)

    async def send_message(self, message: typing.Any) -> None:
        if isinstance(message, str):
            message = SendSessionMessagesRequestBody_UserMessage(message=message)
        assert_request_under_limit(message)
        await self._client.sessions.send_session_messages(self.id, request=message)

    async def pause(self) -> None:
        await self._client.sessions.pause_session(self.id)

    async def resume(self) -> None:
        await self._client.sessions.resume_session(self.id)

    async def cancel(self) -> None:
        await self._client.sessions.cancel_session(self.id)

    async def force_answer(self) -> None:
        await self._client.sessions.force_session_answer(self.id)

    async def approve(self, call_id: str) -> None:
        """Run a call listed in ``pending_approvals``."""
        await _async_post_settlement(self._client, self.id, "tool_approvals", _approval_body(call_id, "approve", None))
        self._decisions.add(call_id, await self._status_after_decision())

    async def deny(self, call_id: str, message: typing.Optional[str] = None) -> None:
        """Refuse a call listed in ``pending_approvals``; the model reads ``message``."""
        await _async_post_settlement(self._client, self.id, "tool_approvals", _approval_body(call_id, "deny", message))
        self._decisions.add(call_id, await self._status_after_decision())

    async def _status_after_decision(self) -> typing.Optional[SessionStatus]:
        try:
            return await self.status()
        except Exception as exc:
            _logger.debug("status read after a decision on %s failed: %s", self.id, exc)
            return None

    async def wait_for_completion(self, **kwargs: typing.Any) -> SessionRunResult[AnswerT]:
        """Block until settled (terminal or idle), reading past the cursor; holds this handle decided do not end it."""
        kwargs.setdefault("from_index", self._next_from_index)
        kwargs.setdefault("answer_schema", self._answer_schema)
        kwargs["tools"] = self._dispatch_for(kwargs.get("tools"))
        result = await _async_wait(self._client, self.id, self._decisions, **kwargs)
        self._next_from_index = max(self._next_from_index, result.next_from_index)
        return result

    async def stream(
        self,
        *,
        from_index: typing.Optional[int] = None,
        wait_for_seconds: int = 20,
        limit: typing.Optional[int] = None,
        until: typing_extensions.Literal["settled", "terminal"] = "settled",
        timeout_seconds: typing.Optional[float] = None,
        tools: typing.Optional[typing.Sequence[ToolInput]] = None,
    ) -> typing.AsyncIterator[SessionEvent]:
        """Yield events from the cursor until settled; each ``tools`` call (default: the handle's) runs once."""
        async for index, event in _async_indexed_stream(
            self._client,
            self.id,
            from_index=self._next_from_index if from_index is None else from_index,
            wait_for_seconds=wait_for_seconds,
            limit=limit,
            until=until,
            timeout_seconds=timeout_seconds,
            tools=self._dispatch_for(tools),
        ):
            self._next_from_index = max(self._next_from_index, index + 1)
            yield event

    def _dispatch_for(self, tools: typing.Optional[typing.Sequence[ToolInput]]) -> typing.Optional[_ToolDispatch]:
        """The handle's dispatch, or one for a wait's own ``tools`` that keeps the handle's unposted results."""
        if tools is None:
            return self._tools
        return _ToolDispatch(tools, self._unposted) if tools else None
