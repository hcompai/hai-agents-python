import asyncio
import base64
import hashlib
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import types
import zipfile
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from hai_agents import Client
from hai_agents.core.api_error import ApiError
from hai_agents.sessions.client import SessionsClient
from hai_agents.types import Agent, Desktop, Environment_Web, Workstation
from hai_agents.types.browser import Browser
from hai_agents_local import BridgeManager, LocalBridge, PyautoguiDesktopBridge, WorkstationBridge
from hai_agents_local.config import shell_sandbox
from hai_agents_local.errors import AuthError, RateLimitedError, SessionNotFoundError
from hai_agents_local.routing import localize_agent
from hai_agents_local.runtime.manifest import platform_key
from hai_agents_local.transport import (
    Command,
    CommandExchange,
    _parse_commands,
    deserialize_args,
    serialize_result,
)

API_KEY = "test-key"

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


class TestLocalizeAgent:
    def test_unclaimed_user_device_envs_get_bridges_with_fresh_session_ids(self):
        agent = {
            "name": "x",
            "environments": [
                {"id": "vm", "kind": "workstation", "host": "user_device"},
                {"id": "box", "kind": "desktop", "host": "user_device"},
            ],
        }
        localized, bridges, _ = localize_agent(agent, api_key=API_KEY)
        envs = localized["environments"]
        assert [type(b) for b in bridges] == [WorkstationBridge, PyautoguiDesktopBridge]
        assert [e["session_id"] for e in envs] == [b.session_id for b in bridges]
        assert len({b.session_id for b in bridges}) == 2
        assert "session_id" not in agent["environments"][0]

    @pytest.mark.parametrize(
        ("mode", "bridge_type"), [("visual", PyautoguiDesktopBridge), ("shell", WorkstationBridge)]
    )
    def test_a_desktop_is_this_machine_and_its_mode_picks_the_bridge(self, mode, bridge_type):
        agent = {"name": "x", "environments": [{"id": "box", "kind": "desktop", "mode": {"type": mode}}]}
        localized, [bridge], _ = localize_agent(agent, api_key=API_KEY)
        assert isinstance(bridge, bridge_type)
        assert localized["environments"][0] == {**agent["environments"][0], "session_id": bridge.session_id}

    @pytest.mark.parametrize(("spec", "width"), [({"screenshot_max_width": 1280}, 1280), ({}, 1920)])
    def test_a_shell_desktop_caps_its_cli_screenshots_at_the_spec_width(self, spec, width):
        agent = {"name": "x", "environments": [{"kind": "desktop", "mode": {"type": "shell"}, **spec}]}
        _, [bridge], _ = localize_agent(agent, api_key=API_KEY)
        assert (bridge.max_image_width, bridge.environment_variables) == (width, {})

    @pytest.mark.parametrize(
        ("options", "width"), [({}, 1920), ({"max_image_width": 1280}, 1280), ({"max_image_width": None}, None)]
    )
    def test_direct_and_subclassed_workstations_share_the_screenshot_default(self, options, width):
        class ProductBridge(WorkstationBridge):
            pass

        for bridge_type in (WorkstationBridge, ProductBridge):
            bridge = bridge_type(api_key=API_KEY, **options)
            assert bridge.max_image_width == width

    def test_a_shell_desktop_brings_what_its_mode_asks_of_the_machine(self):
        asks = {
            "command_approval": "required",
            "allowed_commands": ["git status"],
            "sandbox": "required",
            "allowed_domains": ["github.com"],
            "writable_folders": ["~/Projects/app"],
        }
        agent = {"name": "x", "environments": [{"kind": "desktop", "mode": {"type": "shell", **asks}}]}
        _, [bridge], _ = localize_agent(agent, api_key=API_KEY)
        assert bridge.policy and bridge.allowed_commands == ["git status"] and bridge.require_sandbox
        assert (bridge.allowed_domains, bridge.writable_folders) == (["github.com"], ["~/Projects/app"])

        agent["environments"][0]["mode"] = {"type": "shell", "allowed_commands": "git status"}
        with pytest.raises(TypeError, match="list of strings"):
            localize_agent(agent, api_key=API_KEY)

        agent["environments"][0]["mode"] = {"type": "shell"}
        _, [plain], _ = localize_agent(agent, api_key=API_KEY)
        assert plain.policy is None and not plain.require_sandbox and not plain.allowed_domains

    def test_a_shell_desktop_works_in_the_current_folder_unless_it_is_home_or_one_is_named(self, monkeypatch, tmp_path):
        agent = {"name": "x", "environments": [{"kind": "desktop", "mode": {"type": "shell"}}]}
        home, project = tmp_path.resolve(), tmp_path.resolve() / "project"
        project.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)

        monkeypatch.chdir(project)
        _, [here], _ = localize_agent(agent, api_key=API_KEY)
        assert here.workspace == project

        _, [asked], _ = localize_agent(agent, api_key=API_KEY, shell={"workspace": str(home / "app")})
        assert asked.workspace == home / "app"

        for above in (home, home.parent):
            monkeypatch.chdir(above)
            _, [own], _ = localize_agent(agent, api_key=API_KEY)
            assert own.workspace == home / "hai" / own.session_id

    def test_second_unclaimed_env_of_same_kind_raises(self):
        agent = {
            "name": "orchestrator",
            "environments": [{"id": "laptop", "kind": "desktop"}],
            "subagents": [{"name": "child", "environments": [{"id": "laptop-2", "kind": "desktop"}]}],
        }
        with pytest.raises(ValueError, match="multiple local desktop"):
            localize_agent(agent, api_key=API_KEY)

    def test_claimed_env_does_not_count_against_the_kind(self):
        agent = {
            "name": "x",
            "environments": [
                {"id": "pinned", "kind": "desktop", "session_id": "served-elsewhere"},
                {"id": "laptop", "kind": "desktop"},
            ],
        }
        localized, bridges, _ = localize_agent(agent, api_key=API_KEY)
        [bridge] = bridges
        assert localized["environments"][1]["session_id"] == bridge.session_id

    def test_claimed_remote_and_string_targets_left_alone(self):
        agent = {
            "name": "x",
            "environments": [
                {"id": "remote", "kind": "web"},
                {"id": "pinned", "kind": "desktop", "session_id": "keep"},
            ],
            "subagents": ["registered-agent"],
        }
        localized, bridges, _ = localize_agent(agent, api_key=API_KEY)
        assert localized is agent
        assert bridges == []
        assert localize_agent("named-agent", api_key=API_KEY) == ("named-agent", [], {})

    def test_named_leaves_are_routed_by_override_unless_claimed(self):
        resolved = {
            ("environment", "my-laptop"): Desktop(id="my-laptop"),
            ("agent", "helper"): {"name": "helper", "environments": [{"kind": "desktop", "mode": {"type": "shell"}}]},
            ("agent", "claimed"): {"name": "claimed", "environments": [{"kind": "workstation", "host": "user_device"}]},
        }
        agent = {
            "name": "x",
            "environments": ["my-laptop", "cloud-browser", {"id": "vm", "kind": "workstation"}],
            "subagents": ["helper", "claimed"],
        }
        claimed = {"agent.subagents[name=claimed].environments[kind=workstation].session_id": "elsewhere"}
        localized, [desktop, shell], overrides = localize_agent(
            agent, api_key=API_KEY, resolved=resolved, claimed=claimed
        )
        assert localized == agent
        assert isinstance(desktop, PyautoguiDesktopBridge) and isinstance(shell, WorkstationBridge)
        assert overrides == {
            "agent.environments[kind=desktop].session_id": desktop.session_id,
            "agent.subagents[name=helper].environments[kind=desktop].session_id": shell.session_id,
        }

    def test_seed_makes_bridge_ids_reproducible_for_idempotent_retries(self):
        agent = {"name": "x", "environments": [{"kind": "desktop", "host": "user_device"}]}

        def session_id(seed):
            return localize_agent(agent, api_key=API_KEY, seed=seed).bridges[0].session_id

        assert session_id("key-1") == session_id("key-1") != session_id("key-2")
        assert session_id(None) != session_id(None)

    def test_seeded_bridge_ids_are_scoped_to_the_caller(self):
        from hai_agents_local.sessions import _localize

        def session_id(api_key):
            wrapper = types.SimpleNamespace(_get_api_key=lambda: api_key, get_base_url=lambda: "https://agp.test")
            kwargs = {"agent": {"name": "x", "environments": [{"kind": "desktop", "host": "user_device"}]}}
            [bridge] = _localize(wrapper, None, {**kwargs, "idempotency_key": "retry-1"}, {})
            return bridge.session_id

        assert session_id("hk-org-a") == session_id("hk-org-a") != session_id("hk-org-b")

    def test_unaddressable_named_env_raises(self):
        resolved = {("agent", "v1.2"): {"name": "v1.2", "environments": [{"kind": "desktop"}]}}
        with pytest.raises(ValueError, match="cannot be addressed"):
            localize_agent({"name": "x", "subagents": ["v1.2"]}, api_key=API_KEY, resolved=resolved)

    def test_inline_subagents_are_walked(self):
        agent = {
            "name": "orchestrator",
            "subagents": [{"name": "child", "environments": [{"id": "box", "kind": "desktop", "host": "user_device"}]}],
        }
        localized, bridges, _ = localize_agent(agent, api_key=API_KEY)
        [bridge] = bridges
        assert isinstance(bridge, PyautoguiDesktopBridge)
        assert localized["subagents"][0]["environments"][0]["session_id"] == bridge.session_id

    def test_unsupported_user_device_kind_raises(self):
        with pytest.raises(ValueError, match="supported kinds"):
            localize_agent(
                {"name": "x", "environments": [{"id": "phone", "kind": "mobile", "host": "user_device"}]},
                api_key=API_KEY,
            )

    @pytest.mark.parametrize(
        ("model", "bridge_type"), [(Desktop, PyautoguiDesktopBridge), (Workstation, WorkstationBridge)]
    )
    def test_bare_env_model_gets_its_bridge_and_kind_tag(self, model, bridge_type):
        agent = {"name": "x", "environments": [model(id="box", host="user_device")]}
        localized, [bridge], _ = localize_agent(agent, api_key=API_KEY)
        assert isinstance(bridge, bridge_type)
        env = localized["environments"][0]
        assert env.session_id == bridge.session_id
        assert env.model_dump()["kind"] == bridge_type.environment_kind

    def test_bridge_mints_a_fresh_session_id(self):
        bridge = PyautoguiDesktopBridge(api_key=API_KEY)
        assert bridge.session_id
        assert bridge.session_id != PyautoguiDesktopBridge(api_key=API_KEY).session_id

    def test_bridge_without_api_key_raises(self):
        with pytest.raises(ValueError, match="api_key is required"):
            PyautoguiDesktopBridge(api_key="")

    def test_bridge_rejects_non_uuid_session_id(self):
        with pytest.raises(ValueError, match="must be a UUID"):
            PyautoguiDesktopBridge(api_key=API_KEY, session_id="my-laptop-1")

    def test_desktop_screenshots_are_scaled_at_the_source(self, monkeypatch):
        from hai_drivers.desktop.scaled import ScaledDesktopDriver

        _stub_local_driver(monkeypatch)
        bridge = PyautoguiDesktopBridge(api_key=API_KEY, max_width=1280, image_format="webp", quality=70)
        driver = bridge.create_driver()
        assert isinstance(driver, ScaledDesktopDriver)
        assert (driver._max_width, driver._image_format, driver._quality) == (1280, "webp", 70)
        assert isinstance(driver._driver, _FakeLocalDriver)

    def test_desktop_bridge_with_all_knobs_off_serves_the_raw_driver(self, monkeypatch):
        _stub_local_driver(monkeypatch)
        bridge = PyautoguiDesktopBridge(api_key=API_KEY, max_width=None, image_format=None)
        assert isinstance(bridge.create_driver(), _FakeLocalDriver)


class _FakeLocalDriver:
    """Stands in for LocalDesktopDriver, whose module cannot even import without a display."""


def _stub_local_driver(monkeypatch):
    module = types.ModuleType("hai_drivers.desktop.local")
    module.LocalDesktopDriver = _FakeLocalDriver
    monkeypatch.setitem(sys.modules, "hai_drivers.desktop.local", module)
    monkeypatch.setattr("hai_agents_local.desktop.ensure_macos_input_permissions", lambda prompt=True: None)


def _registry(monkeypatch, agents: dict | None = None, environments: dict | None = None) -> list:
    """Serve ``get_agent`` and ``get_environment`` from dicts, 404 otherwise; returns the agent fetches."""
    from hai_agents.agents.client import AgentsClient
    from hai_agents.environments.client import EnvironmentsClient

    fetched: list = []

    def lookup(table, name):
        if name not in (table or {}):
            raise ApiError(status_code=404, body={"detail": "not found"})
        return table[name]

    def get_agent(self, name, *, revision=None, resolve=None, **_):
        assert resolve is True, "only the resolved spec names its nested subagents and environments"
        fetched.append((name, revision))
        return lookup(agents, name)

    monkeypatch.setattr(AgentsClient, "get_agent", get_agent)
    monkeypatch.setattr(EnvironmentsClient, "get_environment", lambda self, name, **_: lookup(environments, name))
    return fetched


class TestAutoStart:
    @pytest.fixture(autouse=True)
    def _no_desktop_permission_prompt(self, monkeypatch):
        monkeypatch.setattr("hai_agents_local.desktop.ensure_macos_input_permissions", lambda prompt=True: None)

    @pytest.fixture(autouse=True)
    def _workspace_outside_the_sdk(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)

    def test_create_session_starts_bridges_and_stamps_matching_session_ids(self, monkeypatch):
        monkeypatch.setattr("hai_agents.client._LocalRuntimeAccess.auto_bridges", True)
        started: list = []
        captured: dict = {}
        monkeypatch.setattr("hai_agents_local.sessions.ensure_bridges", lambda bridges: started.extend(bridges) or [])
        monkeypatch.setattr(SessionsClient, "create_session", lambda self, **kw: captured.update(kw))
        Client(api_key=API_KEY).sessions.create_session(
            agent={
                "name": "x",
                "environments": [{"id": "box", "kind": "desktop", "host": "user_device"}],
                "subagents": [
                    {"name": "child", "environments": [{"id": "vm", "kind": "workstation", "host": "user_device"}]}
                ],
            },
            messages="hi",
        )
        desktop, shell = started
        assert isinstance(desktop, PyautoguiDesktopBridge) and isinstance(shell, WorkstationBridge)
        assert captured["agent"]["environments"][0]["session_id"] == desktop.session_id
        assert captured["agent"]["subagents"][0]["environments"][0]["session_id"] == shell.session_id

    def test_an_inline_user_device_browser_runs_as_a_shell_desktop_that_runs_only_web(self, monkeypatch):
        monkeypatch.setattr("hai_agents.client._LocalRuntimeAccess.auto_bridges", True)
        started: list = []
        sent: list = []
        monkeypatch.setattr("hai_agents_local.sessions.ensure_bridges", lambda bridges: started.extend(bridges) or [])

        def platform(request: httpx.Request) -> httpx.Response:
            sent.append(json.loads(request.content)["agent"]["environments"][0])
            return httpx.Response(418, text="stop")

        sessions = Client(api_key=API_KEY, httpx_client=httpx.Client(transport=httpx.MockTransport(platform))).sessions
        fields = {"id": "laptop", "host": "user_device", "start_url": "https://example.com"}
        for env in ({**fields, "kind": "web"}, Browser(**fields), Environment_Web(**fields)):
            with pytest.raises(ApiError):
                sessions.create_session(agent={"name": "x", "environments": [env]}, messages="hi")
        assert sent == [
            {
                "id": "laptop",
                "kind": "desktop",
                "mode": {"type": "shell", "allowed_commands": ["web"]},
                "session_id": bridge.session_id,
            }
            for bridge in started
        ]
        assert all(isinstance(bridge, WorkstationBridge) and bridge.only == ("web",) for bridge in started)
        assert all(bridge.workspace == Path.home() / "hai" / bridge.session_id for bridge in started)

    def test_a_named_served_or_overridden_user_device_browser_fails_the_session_before_any_bridge_or_request(
        self, monkeypatch
    ):
        monkeypatch.setattr("hai_agents.client._LocalRuntimeAccess.auto_bridges", True)
        calls: list = []
        monkeypatch.setattr("hai_agents_local.sessions.ensure_bridges", lambda bridges: calls.append(bridges) or [])
        monkeypatch.setattr(SessionsClient, "create_session", lambda self, **kw: calls.append(kw))
        served = {"kind": "web", "host": "user_device", "session_id": "mine"}
        _registry(monkeypatch, agents={"named": {"name": "named", "environments": [served]}})
        sessions = Client(api_key=API_KEY).sessions
        with pytest.raises(ValueError, match="pass it inline"):
            sessions.create_session(agent="named", messages="hi")
        with pytest.raises(ValueError, match="drop its session_id"):
            sessions.create_session(agent={"name": "x", "environments": [served]}, messages="hi")
        browser = {"kind": "web", "host": "user_device"}
        inline = {"name": "x", "environments": [browser]}
        for key in (
            "[kind=web].session_id",
            "[kind=desktop].session_id",
            "[kind=web].start_url",
            "[kind=desktop].mode",
        ):
            with pytest.raises(ValueError, match="drop its session_id, and any override"):
                sessions.create_session(agent=inline, messages="hi", overrides={f"agent.environments{key}": "mine"})
        shell = {"kind": "desktop", "host": "user_device", "mode": {"type": "shell"}}
        for environments in ([browser, browser], [shell, browser], [browser, shell]):
            with pytest.raises(ValueError, match="serves one shell|already has a desktop"):
                sessions.create_session(agent={"name": "x", "environments": environments}, messages="hi")
        visual = {"kind": "desktop", "host": "user_device"}
        for environments in ([visual, browser], [browser, visual]):
            with pytest.raises(ValueError, match="already has a desktop"):
                sessions.create_session(agent={"name": "x", "environments": environments}, messages="hi")
        child = {"name": "child", "environments": [browser]}
        with pytest.raises(ValueError, match="serves one shell"):
            sessions.create_session(agent={"name": "x", "environments": [shell], "subagents": [child]}, messages="hi")
        assert calls == []

    def test_what_the_caller_sets_for_a_shell_desktop_reaches_it_and_stays_on_this_machine(self, monkeypatch, tmp_path):
        monkeypatch.setattr("hai_agents.client._LocalRuntimeAccess.auto_bridges", True)
        started: list = []
        captured: dict = {}
        monkeypatch.setattr("hai_agents_local.sessions.ensure_bridges", lambda bridges: started.extend(bridges) or [])
        monkeypatch.setattr("hai_agents_local.workstation.WorkstationBridge.preflight", lambda self: None)
        monkeypatch.setattr(SessionsClient, "create_session", lambda self, **kw: captured.update(kw))
        sessions = Client(api_key=API_KEY).sessions
        shell = {"name": "x", "environments": [{"id": "box", "kind": "desktop", "mode": {"type": "shell"}}]}

        sessions.create_session(agent=shell, messages="hi", workspace=str(tmp_path), sandbox=str(tmp_path / "rules"))
        assert (started[0].workspace, started[0].sandbox) == (tmp_path, str(tmp_path / "rules"))
        assert not {"workspace", "sandbox"} & set(captured)

        sessions.create_session(agent=shell, messages="hi", sandbox=False)
        assert started[1].sandbox is None

        sessions.create_session(agent={"name": "x"}, messages="hi", workspace=str(tmp_path), sandbox=False)
        assert len(started) == 2 and not {"workspace", "sandbox"} & set(captured)

    def test_named_agent_routes_its_user_device_env_through_an_override(self, monkeypatch):
        monkeypatch.setattr("hai_agents.client._LocalRuntimeAccess.auto_bridges", True)
        started: list = []
        captured: dict = {}
        fetched = _registry(
            monkeypatch,
            agents={
                "my-agent": Agent.model_validate(
                    {
                        "name": "my-agent",
                        "description": "",
                        "environments": [{"kind": "desktop", "id": "box", "host": "user_device"}],
                    }
                )
            },
        )
        monkeypatch.setattr("hai_agents_local.sessions.ensure_bridges", lambda bridges: started.extend(bridges) or [])
        monkeypatch.setattr(SessionsClient, "create_session", lambda self, **kw: captured.update(kw))
        Client(api_key=API_KEY).sessions.create_session(
            agent="my-agent:3", messages="hi", overrides={"agent.model": "m"}
        )
        [bridge] = started
        assert isinstance(bridge, PyautoguiDesktopBridge)
        assert fetched == [("my-agent", 3)]
        assert captured["agent"] == "my-agent:3"
        assert captured["overrides"] == {
            "agent.environments[kind=desktop].session_id": bridge.session_id,
            "agent.model": "m",
        }

    @pytest.mark.parametrize("stop", ["ended", "cancelled"])
    def test_follow_up_to_a_stopped_session_serves_its_bridges_again(self, monkeypatch, stop):
        from hai_agents.sessions.types import SendSessionMessagesRequestBody_UserMessage
        from hai_agents_local import sessions as sessions_module

        monkeypatch.setattr("hai_agents.client._LocalRuntimeAccess.auto_bridges", True)
        monkeypatch.setattr(sessions_module, "_exit_cancels", {})
        events: list = []

        def ensure(bridges):
            events.append(("start", [bridge.environment_kind for bridge in bridges]))
            return [bridge.session_id for bridge in bridges]

        monkeypatch.setattr("hai_agents_local.sessions.ensure_bridges", ensure)
        monkeypatch.setattr("hai_agents_local.sessions.stop_bridges", lambda ids=None: events.append("stop"))
        monkeypatch.setattr(SessionsClient, "create_session", lambda self, **kw: types.SimpleNamespace(id="sess-1"))
        monkeypatch.setattr(
            SessionsClient, "get_session_status", lambda self, id, **kw: types.SimpleNamespace(status="completed")
        )
        failures = iter([RuntimeError("network down")])

        def send(self, id, **kw):
            if failure := next(failures, None):
                raise failure
            events.append("send")

        monkeypatch.setattr(SessionsClient, "send_session_messages", send)
        monkeypatch.setattr(SessionsClient, "cancel_session", lambda self, id, **kw: None)
        sessions = Client(api_key=API_KEY).sessions
        sessions.create_session(
            agent={"name": "x", "environments": [{"kind": "desktop", "host": "user_device"}]}, messages="hi"
        )
        if stop == "ended":
            sessions.get_session_status("sess-1")
        else:
            sessions.cancel_session("sess-1")
        more = SendSessionMessagesRequestBody_UserMessage(message="more")
        with pytest.raises(RuntimeError):
            sessions.send_session_messages("sess-1", request=more)
        sessions.send_session_messages("sess-1", request=more)
        sessions.send_session_messages("sess-1", request=SendSessionMessagesRequestBody_UserMessage(message="again"))

        restart = ("start", ["desktop"])
        assert events == [restart, "stop", restart, "stop", restart, "send", "send"]
        assert list(sessions_module._exit_cancels) == ["sess-1"]

    def test_create_session_failure_stops_newly_started_bridges(self, monkeypatch):
        monkeypatch.setattr("hai_agents.client._LocalRuntimeAccess.auto_bridges", True)
        stopped: list = []

        def stop_stuck(ids):
            stopped.extend(ids)
            raise TimeoutError("bridge did not stop")

        monkeypatch.setattr("hai_agents_local.sessions.ensure_bridges", lambda bridges: ["new-sid"])
        monkeypatch.setattr("hai_agents_local.sessions.stop_bridges", stop_stuck)
        monkeypatch.setattr(
            SessionsClient, "create_session", lambda self, **kw: (_ for _ in ()).throw(RuntimeError("api down"))
        )
        with pytest.raises(RuntimeError, match="api down"):
            Client(api_key=API_KEY).sessions.create_session(
                agent={"name": "x", "environments": [{"id": "box", "kind": "desktop", "host": "user_device"}]},
                messages="hi",
            )
        assert stopped == ["new-sid"]

    @staticmethod
    def _crash_wiring(monkeypatch, cancelled: list, stopped: list, bridges: list) -> None:
        monkeypatch.setattr("hai_agents.client._LocalRuntimeAccess.auto_bridges", True)
        monkeypatch.setattr("hai_agents_local.sessions.stop_bridges", stopped.extend)
        monkeypatch.setattr(SessionsClient, "cancel_session", lambda self, sid: cancelled.append(sid))
        monkeypatch.setattr(
            "hai_agents_local.sessions.ensure_bridges",
            lambda new: bridges.extend(new) or [b.session_id for b in new],
        )

    _TWO_ENV_AGENT = {
        "name": "x",
        "environments": [
            {"id": "box", "kind": "desktop", "host": "user_device"},
            {"id": "vm", "kind": "workstation", "host": "user_device"},
        ],
    }

    def test_bridge_loss_cancels_session_once_and_stops_sibling_bridges(self, monkeypatch):
        cancelled: list = []
        stopped: list = []
        bridges: list = []
        self._crash_wiring(monkeypatch, cancelled, stopped, bridges)
        monkeypatch.setattr(SessionsClient, "create_session", lambda self, **kw: type("S", (), {"id": "sess-1"})())
        Client(api_key=API_KEY).sessions.create_session(agent=dict(self._TWO_ENV_AGENT), messages="hi")
        bridges[0].on_crash()
        assert cancelled == ["sess-1"]
        assert stopped == [bridge.session_id for bridge in bridges]
        bridges[1].on_crash()
        assert cancelled == ["sess-1"]

    def test_crash_between_startup_and_session_creation_still_cancels(self, monkeypatch):
        cancelled: list = []
        stopped: list = []
        bridges: list = []
        self._crash_wiring(monkeypatch, cancelled, stopped, bridges)

        def create_and_crash(self, **kw):
            bridges[0].on_crash()
            return type("S", (), {"id": "sess-2"})()

        monkeypatch.setattr(SessionsClient, "create_session", create_and_crash)
        Client(api_key=API_KEY).sessions.create_session(agent=dict(self._TWO_ENV_AGENT), messages="hi")
        assert cancelled == ["sess-2"]
        assert stopped == [bridge.session_id for bridge in bridges]

    async def test_async_crash_before_session_creation_cancels_off_the_loop(self, monkeypatch):
        from hai_agents import AsyncClient
        from hai_agents.sessions.client import AsyncSessionsClient

        cancelled: list = []
        stopped: list = []
        bridges: list = []
        self._crash_wiring(monkeypatch, cancelled, stopped, bridges)
        monkeypatch.setattr(WorkstationBridge, "preflight", lambda self: None)

        async def create_and_crash(self, **kw):
            bridges[0].on_crash()
            return type("S", (), {"id": "sess-3"})()

        monkeypatch.setattr(AsyncSessionsClient, "create_session", create_and_crash)
        await AsyncClient(api_key=API_KEY).sessions.create_session(agent=dict(self._TWO_ENV_AGENT), messages="hi")
        assert cancelled == ["sess-3"]
        assert stopped == [bridge.session_id for bridge in bridges]

    def test_interpreter_exit_cancels_sessions_served_by_this_process(self, monkeypatch):
        from hai_agents_local import sessions as sessions_module

        cancelled: list = []
        stopped: list = []
        bridges: list = []
        self._crash_wiring(monkeypatch, cancelled, stopped, bridges)
        monkeypatch.setattr(SessionsClient, "create_session", lambda self, **kw: type("S", (), {"id": "sess-4"})())
        Client(api_key=API_KEY).sessions.create_session(agent=dict(self._TWO_ENV_AGENT), messages="hi")
        sessions_module._cancel_sessions_at_exit()
        assert cancelled == ["sess-4"]
        sessions_module._cancel_sessions_at_exit()
        assert cancelled == ["sess-4"]

    def test_crash_cancel_deregisters_the_exit_hook(self, monkeypatch):
        from hai_agents_local import sessions as sessions_module

        cancelled: list = []
        stopped: list = []
        bridges: list = []
        self._crash_wiring(monkeypatch, cancelled, stopped, bridges)
        monkeypatch.setattr(SessionsClient, "create_session", lambda self, **kw: type("S", (), {"id": "sess-5"})())
        Client(api_key=API_KEY).sessions.create_session(agent=dict(self._TWO_ENV_AGENT), messages="hi")
        bridges[0].on_crash()
        sessions_module._cancel_sessions_at_exit()
        assert cancelled == ["sess-5"]

    def test_local_sessions_get_default_runaway_budgets(self, monkeypatch):
        from hai_agents_local.sessions import DEFAULT_LOCAL_MAX_STEPS, DEFAULT_LOCAL_MAX_TIME_S

        monkeypatch.setattr("hai_agents.client._LocalRuntimeAccess.auto_bridges", True)
        captured: dict = {}
        monkeypatch.setattr("hai_agents_local.sessions.ensure_bridges", lambda bridges: [])
        monkeypatch.setattr(SessionsClient, "create_session", lambda self, **kw: captured.update(kw))
        client = Client(api_key=API_KEY)
        client.sessions.create_session(agent=dict(self._TWO_ENV_AGENT), messages="hi")
        assert captured["max_steps"] == DEFAULT_LOCAL_MAX_STEPS
        assert captured["max_time_s"] == DEFAULT_LOCAL_MAX_TIME_S
        captured.clear()
        client.sessions.create_session(agent=dict(self._TWO_ENV_AGENT), messages="hi", max_steps=None, max_time_s=10)
        assert captured["max_steps"] is None and captured["max_time_s"] == 10
        captured.clear()
        _registry(monkeypatch)
        client.sessions.create_session(agent="named-agent", messages="hi")
        assert "max_steps" not in captured and "max_time_s" not in captured

    def test_kill_switch_stops_bridges_then_cancels_local_sessions_even_if_a_bridge_hangs(self, monkeypatch, tmp_path):
        import time as _time

        from hai_agents_local import killswitch
        from hai_agents_local import sessions as sessions_module

        monkeypatch.setattr(killswitch, "STOP_PATH", tmp_path / "stop")
        monkeypatch.setattr(killswitch, "STOP_POLL_S", 0.02)
        # Stop the watcher a previous test may have left, or it races this test's watcher for the stop.
        if sessions_module._stop_watcher is not None:
            sessions_module._stop_watcher.stop()
        monkeypatch.setattr(sessions_module, "_stop_watcher", None)
        events: list = []
        self._crash_wiring(monkeypatch, events, [], [])

        def hanging_stop(*args):
            events.append(("stop", args))
            raise TimeoutError("bridge did not stop")

        monkeypatch.setattr("hai_agents_local.sessions.stop_bridges", hanging_stop)
        monkeypatch.setattr(SessionsClient, "create_session", lambda self, **kw: type("S", (), {"id": "sess-ks"})())
        Client(api_key=API_KEY).sessions.create_session(agent=dict(self._TWO_ENV_AGENT), messages="hi")
        killswitch.request_stop()
        deadline = _time.monotonic() + 3.0
        while len(events) < 2 and _time.monotonic() < deadline:
            _time.sleep(0.02)
        assert events == [("stop", ()), "sess-ks"]

    def test_stop_filed_during_session_creation_cancels_the_new_session(self, monkeypatch, tmp_path):
        import time as _time

        from hai_agents_local import killswitch
        from hai_agents_local import sessions as sessions_module

        monkeypatch.setattr(killswitch, "STOP_PATH", tmp_path / "stop")
        monkeypatch.setattr(killswitch, "STOP_POLL_S", 0.02)
        if sessions_module._stop_watcher is not None:
            sessions_module._stop_watcher.stop()
        monkeypatch.setattr(sessions_module, "_stop_watcher", None)
        cancelled: list = []
        stopped: list = []
        bridges: list = []
        self._crash_wiring(monkeypatch, cancelled, stopped, bridges)
        monkeypatch.setattr("hai_agents_local.sessions.stop_bridges", lambda *args: stopped.append(args))

        def create_while_stop_lands(self, **kw):
            killswitch.request_stop()
            deadline = _time.monotonic() + 3.0
            while sessions_module._stop_watcher.active and _time.monotonic() < deadline:
                _time.sleep(0.02)
            return type("S", (), {"id": "sess-mid"})()

        monkeypatch.setattr(SessionsClient, "create_session", create_while_stop_lands)
        Client(api_key=API_KEY).sessions.create_session(agent=dict(self._TWO_ENV_AGENT), messages="hi")
        deadline = _time.monotonic() + 3.0
        while not cancelled and _time.monotonic() < deadline:
            _time.sleep(0.02)
        assert cancelled == ["sess-mid"]

    def test_no_bridges_and_no_stamping_when_disabled(self, monkeypatch):
        monkeypatch.setattr("hai_agents.client._LocalRuntimeAccess.auto_bridges", True)
        started: list = []
        captured: dict = {}
        monkeypatch.setattr("hai_agents_local.sessions.ensure_bridges", lambda bridges: started.extend(bridges) or [])
        monkeypatch.setattr(SessionsClient, "create_session", lambda self, **kw: captured.update(kw))
        client = Client(api_key=API_KEY)
        client.auto_bridges = False
        client.sessions.create_session(
            agent={"name": "x", "environments": [{"id": "box", "kind": "desktop", "host": "user_device"}]},
            messages="hi",
        )
        assert started == []
        assert "session_id" not in captured["agent"]["environments"][0]

    def test_a_worker_told_by_a_variable_to_start_no_bridge_gets_no_session(self, monkeypatch):
        monkeypatch.setattr("hai_agents.client._LocalRuntimeAccess.auto_bridges", True)
        monkeypatch.setenv("HAI_AUTO_BRIDGE", "0")
        monkeypatch.setattr(SessionsClient, "create_session", lambda self, **kw: pytest.fail("created a session"))
        with pytest.raises(ValueError, match="HAI_AUTO_BRIDGE is not read"):
            Client(api_key=API_KEY).sessions.create_session(agent={"name": "x", "environments": []}, messages="hi")


class FakeDriver:
    def __init__(self) -> None:
        self.clicks = 0

    def click(self, x: int, y: int, button: str = "left") -> None:
        self.clicks += 1

    def execute_script(self, script: str, *args: Any, n_unsafe_attempts: int = 2) -> Any:
        return {"script": script, "args": list(args), "attempts": n_unsafe_attempts}

    def boom(self) -> None:
        raise RuntimeError("kaboom")

    def _internal(self) -> str:
        return "leak"


class FakeBridge(LocalBridge):
    environment_kind = "desktop"

    def create_driver(self) -> Any:
        return FakeDriver()

    def driver_interface(self) -> type:
        return FakeDriver


class FakeExchange:
    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []

    async def post_result(
        self, command_id: str, *, command_uid: str, result: Any, error: str | None, timeout: float
    ) -> None:
        self.posts.append({"id": command_id, "command_uid": command_uid, "result": result, "error": error})


def _bridge(driver: Any) -> FakeBridge:
    bridge = FakeBridge(api_key="k")
    bridge._driver = driver
    return bridge


async def _serve(
    bridge: FakeBridge, batches: list[list[dict[str, Any]]], post_replies: list[httpx.Response]
) -> list[dict[str, Any]]:
    """Poll command batches in order, answer result posts in order, stop after the last reply; returns the posts."""
    posts: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/commands"):
            return httpx.Response(200, json=batches.pop(0))
        posts.append({"id": request.url.path.split("/")[-2], **json.loads(request.content)})
        if len(post_replies) == 1:
            bridge.request_stop()
        return post_replies.pop(0)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        await bridge._poll_loop(CommandExchange(client, "http://test"))
    return posts


def _click(command_id: str) -> dict[str, Any]:
    return {"id": command_id, "command_uid": command_id, "name": "click", "args": {"x": 0, "y": 0}}


class TestChannelSetup:
    async def test_429_is_retried_with_backoff_then_succeeds(self, monkeypatch):
        import hai_agents_local.bridge as bridge_module

        async def instant_sleep(self, seconds: float) -> bool:
            return False

        monkeypatch.setattr(FakeBridge, "_interruptible_sleep", instant_sleep)
        calls = {"n": 0}
        paths: list[str] = []

        def responder(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            paths.append(request.url.path)
            return httpx.Response(429, headers={"Retry-After": "0"}) if calls["n"] < 3 else httpx.Response(200)

        bridge = FakeBridge(api_key="k")
        async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as client:
            exchange = bridge_module.CommandExchange(client, "http://test")
            assert await bridge._open_channel(exchange) is True
        assert calls["n"] == 3
        assert paths == [f"/api/v1/trajectories/{bridge.session_id}"] * 3

    async def test_429_gives_up_with_a_clear_error(self, monkeypatch):
        async def instant_sleep(self, seconds: float) -> bool:
            return False

        monkeypatch.setattr(FakeBridge, "_interruptible_sleep", instant_sleep)
        from hai_agents_local.transport import CommandExchange

        bridge = FakeBridge(api_key="k")
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(429, headers={"Retry-After": "0"}))
        ) as client:
            with pytest.raises(RuntimeError, match="rate-limiting"):
                await bridge._open_channel(CommandExchange(client, "http://test"))

    async def test_429_gives_up_with_the_platforms_reason(self, monkeypatch):
        async def instant_sleep(self, seconds: float) -> bool:
            return False

        monkeypatch.setattr(FakeBridge, "_interruptible_sleep", instant_sleep)
        from hai_agents_local.transport import CommandExchange

        full = {"message": "capacity is temporarily full. Please try again later.", "detail": [{"type": "capacity"}]}
        bridge = FakeBridge(api_key="k")
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(429, json=full, headers={"Retry-After": "0"}))
        ) as client:
            with pytest.raises(RuntimeError, match="refused command-channel setup: capacity is temporarily full"):
                await bridge._open_channel(CommandExchange(client, "http://test"))

    @pytest.mark.parametrize(
        ("status", "body", "error", "words"),
        [
            (401, {"message": "API key revoked"}, AuthError, "auth error checking channel (401): API key revoked"),
            (400, {"detail": "unknown agent surferh"}, httpx.HTTPStatusError, "HTTP 400 from POST"),
            (400, {"detail": "unknown agent surferh"}, httpx.HTTPStatusError, ": unknown agent surferh"),
            (400, "not json", httpx.HTTPStatusError, "HTTP 400 from POST /api/v1/trajectories/"),
        ],
    )
    async def test_errors_carry_the_platforms_words(self, status, body, error, words):
        from hai_agents_local.transport import CommandExchange

        def responder(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and status == 400:
                return httpx.Response(404)
            if isinstance(body, dict):
                return httpx.Response(status, json=body)
            return httpx.Response(status, text=body)

        bridge = FakeBridge(api_key="k")
        async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as client:
            with pytest.raises(error, match=re.escape(words)):
                await bridge._open_channel(CommandExchange(client, "http://test"))

    async def test_a_silent_network_error_is_retried_and_named(self, monkeypatch, caplog):
        async def instant_sleep(self, seconds: float) -> bool:
            return False

        monkeypatch.setattr(FakeBridge, "_interruptible_sleep", instant_sleep)
        from hai_agents_local.transport import CommandExchange

        calls = {"n": 0}

        def responder(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                raise httpx.ConnectError("", request=request)
            return httpx.Response(200)

        bridge = FakeBridge(api_key="k")
        async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as client:
            with caplog.at_level(logging.WARNING):
                assert await bridge._open_channel(CommandExchange(client, "http://test")) is True
        assert "channel setup failed (attempt 1/5): ConnectError; retrying" in caplog.text

    async def test_auth_error_is_not_retried(self):
        from hai_agents_local.transport import CommandExchange

        bridge = FakeBridge(api_key="k")
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(401))) as client:
            with pytest.raises(AuthError):
                await bridge._open_channel(CommandExchange(client, "http://test"))


class TestMacosPermissionPreflight:
    def _fake_frameworks(self, monkeypatch, *, ax: bool, screen: bool):
        import sys as _sys
        import types

        calls = {"ax_prompts": [], "ax_main_thread": [], "screen_requests": 0}
        apps = types.ModuleType("ApplicationServices")
        apps.kAXTrustedCheckOptionPrompt = "AXTrustedCheckOptionPrompt"

        def ax_check(options):
            calls["ax_prompts"].append(options["AXTrustedCheckOptionPrompt"])
            calls["ax_main_thread"].append(threading.current_thread() is threading.main_thread())
            return ax

        def screen_request():
            calls["screen_requests"] += 1
            return screen

        apps.AXIsProcessTrustedWithOptions = ax_check
        quartz = types.ModuleType("Quartz")
        quartz.CGPreflightScreenCaptureAccess = lambda: screen
        quartz.CGRequestScreenCaptureAccess = screen_request
        monkeypatch.setitem(_sys.modules, "ApplicationServices", apps)
        monkeypatch.setitem(_sys.modules, "Quartz", quartz)
        return calls

    def test_missing_grants_fail_fast_with_instructions(self, monkeypatch):
        from hai_agents_local.desktop import ensure_macos_input_permissions

        self._fake_frameworks(monkeypatch, ax=False, screen=True)
        with pytest.raises(PermissionError, match="Accessibility"):
            ensure_macos_input_permissions()
        self._fake_frameworks(monkeypatch, ax=True, screen=False)
        with pytest.raises(PermissionError, match="Screen Recording"):
            ensure_macos_input_permissions()

    def test_granted_passes(self, monkeypatch):
        from hai_agents_local.desktop import ensure_macos_input_permissions

        self._fake_frameworks(monkeypatch, ax=True, screen=True)
        ensure_macos_input_permissions()

    def test_prompt_false_never_triggers_dialogs(self, monkeypatch):
        """create_driver re-checks from a worker thread, where TCC dialogs cannot appear."""
        from hai_agents_local.desktop import ensure_macos_input_permissions

        calls = self._fake_frameworks(monkeypatch, ax=False, screen=False)
        with pytest.raises(PermissionError):
            ensure_macos_input_permissions(prompt=False)
        assert calls["ax_prompts"] == [False]
        assert calls["screen_requests"] == 0

    @pytest.mark.parametrize("missing", ["ApplicationServices", "Quartz"])
    def test_missing_desktop_extra_points_to_install(self, monkeypatch, missing):
        import sys as _sys

        from hai_agents_local.desktop import ensure_macos_input_permissions

        self._fake_frameworks(monkeypatch, ax=True, screen=True)
        monkeypatch.setitem(_sys.modules, missing, None)
        with pytest.raises(ImportError, match=r"hai-agents\[desktop\]"):
            ensure_macos_input_permissions()

    def test_a_shell_desktop_without_grants_prompts_once_warns_and_starts(self, monkeypatch, tmp_path, caplog):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(sys, "platform", "darwin")
        calls = self._fake_frameworks(monkeypatch, ax=False, screen=False)
        bridge = WorkstationBridge(api_key="k", workspace=str(tmp_path / "project"), sandbox=False)
        with caplog.at_level(logging.WARNING):
            bridge.preflight()
            bridge.preflight()
        assert calls["ax_prompts"] == [True] and calls["screen_requests"] == 1
        assert caplog.text.count("Missing permissions: Accessibility") == 1
        assert "System Settings > Privacy & Security" in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("granted", [False, True])
    async def test_async_session_prompts_before_worker_startup(self, monkeypatch, granted):
        from hai_agents import AsyncClient
        from hai_agents.sessions.client import AsyncSessionsClient

        monkeypatch.setattr("hai_agents.client._LocalRuntimeAccess.auto_bridges", True)
        monkeypatch.setattr(sys, "platform", "darwin")
        calls = self._fake_frameworks(monkeypatch, ax=granted, screen=granted)
        requested = []

        def start(bridges):
            assert threading.current_thread() is not threading.main_thread()
            for bridge in bridges:
                bridge.preflight()  # The manager re-checks before starting its driver thread.
            return []

        async def create(self, **kwargs):
            requested.append(kwargs)
            return types.SimpleNamespace(id=None)

        monkeypatch.setattr("hai_agents_local.sessions.ensure_bridges", start)
        monkeypatch.setattr("hai_agents_local.sessions._ensure_stop_watcher", lambda: None)
        monkeypatch.setattr(AsyncSessionsClient, "create_session", create)
        async with AsyncClient(api_key=API_KEY) as client:
            request = client.sessions.create_session(
                agent={"name": "qa", "environments": [{"id": "desktop", "kind": "desktop", "host": "user_device"}]},
                messages="test",
            )
            if granted:
                await request
            else:
                with pytest.raises(PermissionError):
                    await request
        assert calls["ax_prompts"] == ([True, False] if granted else [True])
        assert calls["ax_main_thread"] == ([True, False] if granted else [True])
        assert bool(requested) is granted


class TestBridgeProtocol:
    def test_bytes_results_are_base64(self):
        assert serialize_result(b"abc") == "YWJj"
        assert serialize_result({"png": b"abc"}) == {"png": "YWJj"}

    def test_commands_come_from_the_driver_interface(self):
        assert _bridge(FakeDriver()).commands == {"click", "execute_script", "boom"}

    def test_unknown_and_private_names_return_errors(self):
        bridge = _bridge(FakeDriver())
        for name in ("frobnicate", "_internal"):
            result, error = bridge._dispatch(name, {})
            assert result is None and "not supported" in error

    def test_driver_exception_becomes_error(self):
        result, error = _bridge(FakeDriver())._dispatch("boom", {})
        assert result is None and "kaboom" in error

    def test_silent_driver_exception_is_named(self):
        driver = FakeDriver()

        def silent() -> None:
            raise TimeoutError()

        driver.boom = silent
        assert _bridge(driver)._dispatch("boom", {}) == (None, "TimeoutError")

    def test_var_positional_args_are_splatted(self):
        result, error = _bridge(FakeDriver())._dispatch(
            "execute_script", {"script": "return 1;", "args": [1, "two"], "n_unsafe_attempts": 3}
        )
        assert error is None
        assert result == {"script": "return 1;", "args": [1, "two"], "attempts": 3}

    async def test_each_command_executes_once_and_result_posted(self):
        driver = FakeDriver()
        bridge = _bridge(driver)
        exchange = FakeExchange()
        cmd = Command(id="c1", command_uid="u1", name="click", args={"x": 0, "y": 0})
        await bridge._process_commands(exchange, [cmd, cmd.model_copy(update={"id": "c2", "command_uid": "u2"})])
        assert driver.clicks == 2
        assert [p["command_uid"] for p in exchange.posts] == ["u1", "u2"]

    async def test_redelivered_uid_reposts_cached_result_without_reexecuting(self):
        driver = FakeDriver()
        bridge = _bridge(driver)
        exchange = FakeExchange()
        cmd = Command(id="c1", command_uid="u1", name="click", args={"x": 0, "y": 0})
        await bridge._process_commands(exchange, [cmd])
        await bridge._process_commands(exchange, [cmd.model_copy(update={"id": "c1-retry"})])
        assert driver.clicks == 1
        assert [p["command_uid"] for p in exchange.posts] == ["u1", "u1"]

    async def test_expired_command_is_reported_without_executing(self):
        driver = FakeDriver()
        bridge = _bridge(driver)
        exchange = FakeExchange()
        platform_now = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=10)
        batch = httpx.Response(
            200,
            headers={"Date": format_datetime(platform_now, usegmt=True)},
            json=[
                {**_click("stale"), "expires_at": (platform_now - timedelta(seconds=1)).isoformat()},
                {**_click("fresh"), "expires_at": (platform_now + timedelta(minutes=1)).isoformat()},
            ],
        )
        await bridge._process_commands(exchange, _parse_commands(batch))
        assert driver.clicks == 1
        assert [(p["command_uid"], p["result"]) for p in exchange.posts] == [("stale", None), ("fresh", None)]
        assert "expired" in exchange.posts[0]["error"] and exchange.posts[1]["error"] is None

    async def test_undeliverable_result_raises_after_retries(self, monkeypatch):
        import hai_agents_local.bridge as bridge_module

        monkeypatch.setattr(bridge_module, "POST_RESULT_RETRIES", 1)
        bridge = _bridge(FakeDriver())
        attempts = []

        class FailingPostExchange:
            async def post_result(self, *args: Any, **kwargs: Any) -> None:
                attempts.append(1)
                request = httpx.Request("POST", "http://test")
                raise httpx.HTTPStatusError(
                    "bad gateway", request=request, response=httpx.Response(502, request=request)
                )

        with pytest.raises(httpx.HTTPStatusError):
            await bridge._deliver(FailingPostExchange(), "c1", "u1", None, None)
        assert len(attempts) == 2

    async def test_auth_error_mid_poll_propagates(self):
        bridge = _bridge(FakeDriver())

        class AuthFailingExchange:
            async def fetch_commands(self, *args: Any, **kwargs: Any) -> None:
                raise AuthError("key revoked")

        with pytest.raises(AuthError):
            await bridge._poll_loop(AuthFailingExchange())

    async def test_channel_recreation_backs_off_on_rate_limit(self, monkeypatch):
        """A 429 while recreating a lost channel must back off and retry, not kill the bridge."""
        bridge = _bridge(FakeDriver())

        async def instant_sleep(seconds: float) -> bool:
            return False

        monkeypatch.setattr(bridge, "_interruptible_sleep", instant_sleep)
        ensures = []

        class Exchange:
            def __init__(self) -> None:
                self.fetches = 0

            async def fetch_commands(self, *args: Any, **kwargs: Any) -> None:
                self.fetches += 1
                if self.fetches == 1:
                    raise SessionNotFoundError("channel gone")
                bridge.request_stop()
                return None

            async def ensure_channel(self, session_id: str) -> None:
                ensures.append(session_id)
                if len(ensures) == 1:
                    raise RateLimitedError(retry_after=0.0)

        await bridge._poll_loop(Exchange())
        assert ensures == [bridge.session_id, bridge.session_id]

    async def test_permanent_4xx_in_poll_loop_propagates(self):
        bridge = _bridge(FakeDriver())

        class BadRequestExchange:
            async def fetch_commands(self, *args: Any, **kwargs: Any) -> None:
                request = httpx.Request("GET", "http://test")
                raise httpx.HTTPStatusError(
                    "bad request", request=request, response=httpx.Response(400, request=request)
                )

        with pytest.raises(httpx.HTTPStatusError):
            await bridge._poll_loop(BadRequestExchange())

    async def test_command_poll_waits_well_past_the_server_hold(self):
        """A poll that times out here while the platform hands it a command loses that command."""
        import hai_agents_local.bridge as bridge_module

        assert bridge_module.LONG_POLL_READ_TIMEOUT_S >= bridge_module.LONG_POLL_SECONDS + 10

    async def test_command_poll_read_timeout_is_logged_and_serving_goes_on(self, monkeypatch, caplog):
        import hai_agents_local.bridge as bridge_module

        bridge = _bridge(FakeDriver())
        sleeps: list[float] = []

        async def record_sleep(seconds: float) -> bool:
            sleeps.append(seconds)
            return False

        monkeypatch.setattr(bridge, "_interruptible_sleep", record_sleep)
        polls: list[httpx.Request] = []
        posts: list[str] = []

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/commands"):
                polls.append(request)
                if len(polls) == 1:
                    raise httpx.ReadTimeout("", request=request)
                return httpx.Response(200, json=[_click("c1")])
            posts.append(request.url.path.split("/")[-2])
            bridge.request_stop()
            return httpx.Response(200)

        with caplog.at_level(logging.DEBUG, logger=bridge_module.__name__):
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                await bridge._poll_loop(CommandExchange(client, "http://test"))

        assert posts == ["c1"]
        assert sleeps == [1.0]
        assert [poll.url.params["wait_for_seconds"] for poll in polls] == ["20", "20"]
        assert polls[0].extensions["timeout"]["read"] == bridge_module.LONG_POLL_READ_TIMEOUT_S
        records = [r for r in caplog.records if r.name == bridge_module.__name__]
        assert [(r.levelno, r.getMessage()) for r in records if "poll" in r.getMessage()] == [
            (
                logging.INFO,
                f"command poll got no answer within {bridge_module.LONG_POLL_READ_TIMEOUT_S:.0f}s; retrying in 1s",
            )
        ]
        assert not [r for r in records if r.levelno >= logging.WARNING]

    async def test_post_result_auth_failure_propagates(self):
        bridge = _bridge(FakeDriver())

        class AuthPostExchange:
            async def post_result(self, *args: Any, **kwargs: Any) -> None:
                raise AuthError("key revoked")

        cmd = Command(id="c1", command_uid="u1", name="click", args={"x": 0, "y": 0})
        with pytest.raises(AuthError):
            await bridge._process_commands(AuthPostExchange(), [cmd])

    async def test_result_post_404_drops_that_result_and_keeps_serving(self):
        posts = await _serve(
            _bridge(FakeDriver()), [[_click("c1")], [_click("c2")]], [httpx.Response(404), httpx.Response(200)]
        )
        assert [post["id"] for post in posts] == ["c1", "c2"]

    @pytest.mark.parametrize(("retry_after", "waited"), [("3", 3.0), ("0", 1.0)])
    async def test_result_post_429_waits_retry_after_then_lands(self, monkeypatch, retry_after, waited):
        bridge = _bridge(FakeDriver())
        sleeps: list[float] = []

        async def record_sleep(seconds: float) -> bool:
            sleeps.append(seconds)
            return False

        monkeypatch.setattr(bridge, "_interruptible_sleep", record_sleep)
        posts = await _serve(
            bridge,
            [[_click("c1")]],
            [httpx.Response(429, headers={"Retry-After": retry_after}), httpx.Response(200)],
        )
        assert [post["id"] for post in posts] == ["c1", "c1"]
        assert sleeps == [waited]

    async def test_unserializable_result_is_answered_with_an_error_and_serving_goes_on(self):
        class WebElement:
            pass

        class ElementDriver(FakeDriver):
            def execute_script(self, script: str, *args: Any, n_unsafe_attempts: int = 2) -> Any:
                return {"element": WebElement()}

        script = {"id": "c1", "command_uid": "c1", "name": "execute_script", "args": {"script": "return el;"}}
        posts = await _serve(
            _bridge(ElementDriver()), [[script, _click("c2")]], [httpx.Response(200), httpx.Response(200)]
        )
        assert [(post["id"], post["error"]) for post in posts] == [
            ("c1", "result of 'execute_script' is not JSON-serializable: WebElement"),
            ("c2", None),
        ]


class TestDriverInterfaces:
    def test_desktop_commands_match_hai_drivers_interface(self):
        pytest.importorskip("hai_drivers.desktop.interface")
        commands = PyautoguiDesktopBridge(api_key="k").commands
        assert {"click", "write", "run_command", "read_file", "screenshot_b64"} <= commands
        assert not any(name.startswith("_") for name in commands)

    def test_args_decode_by_the_interface_types(self):
        pytest.importorskip("hai_drivers.code_sandbox.local.driver")
        for bridge in (PyautoguiDesktopBridge(api_key="k"), WorkstationBridge(api_key="k")):
            interface = bridge.driver_interface()
            for name in bridge.commands:
                if callable(getattr(interface, name)):
                    deserialize_args(interface, name, {"unused": 0})
        sandbox = WorkstationBridge(api_key="k").driver_interface()
        desktop = PyautoguiDesktopBridge(api_key="k").driver_interface()
        assert deserialize_args(sandbox, "write_bytes", {"path": "a", "content": "aGk="}) == {
            "path": "a",
            "content": b"hi",
        }
        assert deserialize_args(sandbox, "write_file", {"path": "a", "content": "aGk="})["content"] == "aGk="
        assert deserialize_args(desktop, "write_file", {"path": "a", "content": "aGk="})["content"] == b"hi"

    def test_workstation_serves_a_shell_in_its_session_folder_with_the_cli_commands(self, tmp_path, monkeypatch):
        pytest.importorskip("hai_drivers.code_sandbox.local.driver")
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PATH", os.defpath)
        bridge = WorkstationBridge(
            api_key="k",
            max_image_width=1280,
            environment_variables={
                "RUN_CONFIG": "/run/config.json",
                "CUA_SESSION": "other",
                "PATH": "/nowhere",
                "GIT_PAGER": "more",
            },
        )
        bridge._driver = bridge.create_driver()
        try:
            result, error = bridge._dispatch(
                "execute",
                {
                    "command": "pwd -P; echo $HOLO_SESSION_ID $CUA_SESSION $RUN_CONFIG $GIT_EDITOR $GIT_SEQUENCE_EDITOR"
                    " $GIT_PAGER $PAGER; desk session get coordinates max_image_width;"
                    " command -v desk web cua click holotab python3"
                },
            )
            assert error is None and result["exit_code"] == 0
            out = result["stdout"].split()
            assert out[0] == str((tmp_path / "hai" / bridge.session_id).resolve())
            assert out[1:4] == [*[bridge.session_id] * 2, "/run/config.json"]
            assert out[4:8] == ["true", "true", "more", "cat"]
            assert out[8:12] == ["coordinates=0-1000", "(session)", "max_image_width=1280", "(session)"]
            assert len(out) == 18
            assert not any(
                os.path.samefile(os.path.dirname(found), sysconfig.get_path("scripts")) for found in out[12:]
            )
        finally:
            bridge._driver.close()

    def test_workstation_holds_a_command_its_machine_does_not_allow_until_approved(self, tmp_path, monkeypatch, caplog):
        pytest.importorskip("hai_drivers.code_sandbox.local.allowlist")
        allowed = tmp_path / "allowed"
        allowed.write_text("echo\n")
        bridge = WorkstationBridge(api_key="k", workspace=str(tmp_path / "workspace"), policy=str(allowed))
        bridge._driver = bridge.create_driver()
        try:
            result, error = bridge._dispatch("execute", {"command": "echo hi"})
            assert error is None and result["stdout"].strip() == "hi"

            with caplog.at_level(logging.WARNING):
                result, error = bridge._dispatch("execute", {"command": "touch made"})
            assert result is None and error.startswith("approval required: ")
            assert not (tmp_path / "workspace" / "made").exists()
            assert "raised" not in caplog.text

            assert bridge._dispatch("approve_command", {"command": "touch made"}) == (None, None)
            result, error = bridge._dispatch("execute", {"command": "touch made"})
            assert error is None and (tmp_path / "workspace" / "made").exists()
        finally:
            bridge._driver.close()

    def test_workstation_that_runs_only_web_refuses_any_other_command_even_approved(
        self, tmp_path, caplog, monkeypatch
    ):
        pytest.importorskip("hai_drivers.code_sandbox.local.allowlist")
        from hai_agents_local import workstation

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(workstation, "missing_macos_input_permissions", lambda **_: pytest.fail("screen"))
        monkeypatch.setattr(workstation, "_host_cua", lambda environment: pytest.fail("cua daemon"))
        bridge = WorkstationBridge(
            api_key="k",
            workspace=str(tmp_path / "project"),
            sandbox=str(tmp_path / "sandbox.json"),
            require_sandbox=True,
            only=("web",),
        )
        assert bridge.workspace == tmp_path / "hai" / bridge.session_id and not bridge.drives_desktop
        bridge.preflight()
        bridge._driver = bridge.create_driver()
        try:
            assert bridge._dispatch("execute", {"command": "web --help >/dev/null; web daemon stop"})[1] is None
            with caplog.at_level(logging.WARNING):
                for command in ("touch made", "web --help && touch made", "/usr/bin/web"):
                    assert "approves no command" in bridge._dispatch("approve_command", {"command": command})[1]
                    result, error = bridge._dispatch("execute", {"command": command})
                    assert error is None and result["exit_code"] == 126 and "runs only `web`" in result["stderr"]
                    submitted = {"request_id": "r", "command": command}
                    result, error = bridge._dispatch("submit_command", submitted)
                    assert result is None and "runs only `web`" in error
            assert not (bridge.workspace / "made").exists()
            assert "raised" not in caplog.text
        finally:
            bridge._driver.close()

    @pytest.mark.skipif(os.name == "nt", reason="the stand-in CLIs are shell scripts")
    def test_workstation_ends_its_cua_session_and_removes_its_images_but_leaves_the_shared_daemons(
        self, tmp_path, monkeypatch
    ):
        pytest.importorskip("hai_drivers.code_sandbox.local.driver")
        from hai_agents_local import workstation

        tools, calls, workspace = (tmp_path / name for name in ("bin", "calls", "workspace"))
        for folder in (tools, calls):
            folder.mkdir(mode=0o700)
        (tools / "desk").write_text('#!/bin/sh\necho "$(basename "$0") $*" >> "$CALLS/log"\n')
        (tools / "desk").chmod(0o755)
        for name in ("cua", "web"):
            shutil.copy2(tools / "desk", tools / name)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setenv("CALLS", str(calls))
        monkeypatch.setattr(workstation.sysconfig, "get_path", lambda name: str(tools))
        bridge = WorkstationBridge(api_key="k", workspace=str(workspace), sandbox=False)
        bridge._driver = bridge.create_driver()
        shots = Path(bridge._shots.name)
        scratch = workstation._cua({"HOLO_SESSION_ID": bridge.session_id}).state()
        try:
            command = f"mkdir -p {shots}/web && echo new > {shots}/web/0002.png; echo done > report.txt"
            assert bridge._dispatch("execute", {"command": command})[1] is None
        finally:
            bridge._driver.close()
        scratch.mkdir(parents=True, exist_ok=True)
        (scratch / "probe.png").write_text("probe")
        written = workstation._settings_folders({"HOLO_SESSION_ID": bridge.session_id})
        for folder in written:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "config.toml").write_text("")
        settings = (calls / "log").read_text().split("\n")[:-1]
        (calls / "log").unlink()
        bridge.teardown()

        width = f"coordinates=0-1000 max_image_width=1920 shots_root={shots.resolve()}"
        assert settings == [
            f"cua session set {width}/cua socket=",
            f"web session set {width}/web",
            f"desk session set {width}/desk",
        ]
        assert (calls / "log").read_text().split("\n")[:-1] == ["cua end"]
        assert not scratch.exists() and not shots.exists() and (workspace / "report.txt").exists()
        assert not any(folder.exists() for folder in written)

    @pytest.mark.parametrize("tool", ["desk", "web", "holotab"])
    def test_teardown_removes_its_session_images_and_leaves_another_sessions_images(self, tmp_path, monkeypatch, tool):
        pytest.importorskip("hai_drivers.code_sandbox.local.driver")
        from hai_drivers.web.holotab import commands

        from hai_agents_local import workstation

        monkeypatch.setattr(commands, "holotab_dir", lambda: tmp_path / "holotab")
        monkeypatch.setattr(workstation, "_write_cli_settings", lambda *args: None)
        folders: dict[str, Path] = {}

        def image(session):
            folder = folders.get(session) or commands.ShotFolder(session).path
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            shot = folder / "0001.png"
            shot.write_bytes(PNG)
            return shot

        bridge = WorkstationBridge(api_key="k", workspace=str(tmp_path / "workspace"), sandbox=False)
        bridge._driver = bridge.create_driver()
        bridge._helpers.cua = None
        if tool != "holotab":
            folders[bridge.session_id] = Path(bridge._shots.name) / tool / bridge.session_id
            folders["another-session"] = tmp_path / tool / "another-session"
        own, other = image(bridge.session_id), image("another-session")
        try:
            result, error = bridge._dispatch(
                "submit_command", {"request_id": "images", "command": f"echo '@@attach {own}'; echo '@@attach {other}'"}
            )
            assert error is None
            assert str(own) in result["attachments"]
        finally:
            bridge._driver.close()
            bridge.teardown()
        assert not own.exists()
        assert other.exists()

    def test_workstation_starts_a_missing_allowlist_with_cua_and_keeps_an_existing_one(self, tmp_path):
        pytest.importorskip("hai_drivers.code_sandbox.local.allowlist")
        from hai_drivers.code_sandbox.local.allowlist import Allowlist

        allowed = tmp_path / "config" / "allowed"
        bridge = WorkstationBridge(api_key="k", workspace=str(tmp_path / "workspace"), policy=str(allowed))
        bridge.create_driver().close()
        assert Allowlist(allowed).hold("cua shot && cua click 3") is None
        assert Allowlist(allowed).hold("echo hi")

        allowed.write_text("echo\n")
        bridge.create_driver().close()
        assert allowed.read_text() == "echo\n"

        unwritten = tmp_path / "workspace" / "allowed"
        inside = WorkstationBridge(api_key="k", workspace=str(tmp_path / "workspace"), policy=str(unwritten))
        with pytest.raises(ValueError, match="inside the workspace"):
            inside.create_driver()
        assert not unwritten.exists()

    @pytest.mark.skipif(os.name == "nt", reason="the stand-in srt is a shell script")
    def test_workstation_applies_what_the_agent_asks_and_what_the_machine_set_itself_wins(
        self, tmp_path, monkeypatch, caplog
    ):
        pytest.importorskip("hai_drivers.code_sandbox.local.sandbox_runtime")
        from hai_agents_local import workstation

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setattr(workstation, "shell_sandbox", shell_sandbox)
        monkeypatch.setattr(workstation, "_host_cua", lambda environment: {})
        srt = tmp_path / "bin" / "srt"
        srt.parent.mkdir()
        srt.write_text('#!/bin/sh\nSRT_SETTINGS="$2" exec bash -c "$4"\n')
        srt.chmod(0o755)
        monkeypatch.setenv("PATH", os.pathsep.join([str(srt.parent), os.defpath]))
        config, folder = tmp_path / ".config" / "hai", str(tmp_path / "app")
        asks = {
            "require_approval": True,
            "allowed_commands": ["echo"],
            "require_sandbox": True,
            "allowed_domains": ["app.example.com"],
            "writable_folders": [folder],
        }

        def served(**machine) -> tuple[list[str], dict, str | None]:
            bridge = WorkstationBridge(api_key="k", workspace=str(tmp_path / "workspace"), **asks, **machine)
            bridge.preflight()
            bridge._driver = bridge.create_driver()
            try:
                result, error = bridge._dispatch("execute", {"command": 'echo "$SRT_SETTINGS"'})
                rules = json.loads(Path(result["stdout"].strip()).read_text()) if error is None else {}
                return bridge._driver.guards(), rules, error
            finally:
                bridge._driver.close()

        monkeypatch.setattr(workstation, "missing_macos_input_permissions", lambda **_: [])
        with caplog.at_level(logging.WARNING):
            guards, rules, _ = served()
        assert guards == ["command_approval", "sandbox"]
        assert (config / "allowed-commands").read_text() == workstation.STARTER_ALLOWLIST
        assert rules["network"]["allowedDomains"] == [*workstation.STARTER_DOMAINS, "app.example.com"]
        assert folder in rules["filesystem"]["allowWrite"] and str(config) in rules["filesystem"]["denyWrite"]
        assert f"may reach app.example.com and write {folder} as the agent asks" in caplog.text

        own_list, own_rules = tmp_path / "own-allowed", config / "sandbox.json"
        own_list.write_text("true\n")
        own_rules.write_text(json.dumps(workstation._starter_sandbox(tmp_path, {})))
        assert "allowlist" in served(policy=str(own_list))[2]
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            rules = served()[1]
        assert (
            "app.example.com" not in rules["network"]["allowedDomains"]
            and folder not in rules["filesystem"]["allowWrite"]
        )
        assert "decide alone" in caplog.text

        with pytest.raises(RuntimeError, match="requires the sandbox"):
            served(sandbox=False)

    def test_cua_runs_outside_the_sandbox_where_the_sandbox_cannot_open_its_daemon_alone(self, monkeypatch):
        from hai_agents_local import workstation

        monkeypatch.setattr(sys, "platform", "linux")
        environment: dict[str, str] = {}
        assert workstation._host_cua(environment) == {"outside": ["cua"]} and not environment

    def test_a_sandbox_on_macos_reaches_the_cua_daemon_by_its_resolved_socket(self, tmp_path, monkeypatch):
        from hai_agents_local import workstation

        (tmp_path / "private").mkdir()
        (tmp_path / "tmp").symlink_to(tmp_path / "private")
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 0))
        monkeypatch.setattr(
            workstation,
            "_cua",
            lambda environment: types.SimpleNamespace(
                socket=tmp_path / "tmp" / "cua.sock", state=lambda: tmp_path / "state", shots=lambda: tmp_path / "shots"
            ),
        )
        environment = {"HOLO_SESSION_ID": "s"}
        assert workstation._host_cua(environment)["sockets"] == [tmp_path.resolve() / "private" / "cua.sock"]

    @pytest.mark.parametrize(
        "name", ["HAI_AUTO_BRIDGE", "HAI_SHELL_POLICY", "HAI_SHELL_SANDBOX", "HAI_SHELL_WORKSPACE"]
    )
    def test_a_machine_set_up_with_a_variable_the_shell_does_not_read_serves_no_session(self, monkeypatch, name):
        monkeypatch.setenv(name, "1")
        with pytest.raises(ValueError, match=f"{name} is not read"):
            WorkstationBridge(api_key="k")

    @pytest.mark.skipif(os.name == "nt", reason="the stand-in srt is a shell script")
    def test_a_checkout_of_code_the_session_runs_stays_writable_with_a_warning(self, tmp_path, monkeypatch, caplog):
        pytest.importorskip("hai_drivers.code_sandbox.local.sandbox_runtime")
        from hai_agents_local import workstation

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setattr(workstation, "_host_cua", lambda environment: {})
        srt = tmp_path / "bin" / "srt"
        srt.parent.mkdir()
        srt.write_text('#!/bin/sh\nSRT_SETTINGS="$2" exec bash -c "$4"\n')
        srt.chmod(0o755)
        monkeypatch.setenv("PATH", os.pathsep.join([str(srt.parent), os.defpath]))
        checkout, installed = tmp_path / "checkout", tmp_path / "installed"
        for folder in (checkout / "src", installed):
            folder.mkdir(parents=True)
        monkeypatch.setattr(sys, "path", [*sys.path, str(checkout / "src"), str(installed)])
        bridge = WorkstationBridge(api_key="k", workspace=str(checkout), sandbox=str(tmp_path / "none.json"))
        with caplog.at_level(logging.WARNING), bridge.create_driver() as driver:
            rules = json.loads(Path(driver.execute('echo "$SRT_SETTINGS"').stdout.strip()).read_text())
        assert f"{checkout} holds code that runs outside the sandbox; commands can change it" in caplog.text
        assert str(checkout.resolve()) in rules["filesystem"]["allowWrite"]
        assert str(installed) in rules["filesystem"]["denyWrite"]
        assert str(checkout / "src") not in rules["filesystem"]["denyWrite"]

    @pytest.mark.skipif(os.name == "nt", reason="a link needs a privilege there")
    def test_a_workspace_that_holds_the_sandbox_is_refused_before_anything_runs(self, tmp_path, monkeypatch):
        from hai_agents_local import workstation

        monkeypatch.setattr(subprocess, "run", lambda *_, **__: pytest.fail("ran a program the agent could rewrite"))
        monkeypatch.setattr(workstation, "_pinned_sandbox_runtime", lambda: pytest.fail("downloaded srt first"))
        monkeypatch.setenv("PATH", os.defpath)
        refused = pytest.raises(ValueError, match="runs this session and is in")
        sandbox = str(tmp_path / "none.json")
        srt = tmp_path / "project" / "node_modules" / ".bin" / "srt"
        srt.parent.mkdir(parents=True)
        srt.write_text("#!/bin/sh\n")
        srt.chmod(0o755)
        (tmp_path / "bin").mkdir()
        (tmp_path / "bin" / "srt").symlink_to(srt)
        for folder in (srt.parent, tmp_path / "bin"):
            monkeypatch.setenv("PATH", os.pathsep.join([str(folder), os.defpath]))
            with refused:
                WorkstationBridge(api_key="k", workspace=str(tmp_path / "project"), sandbox=sandbox).preflight()

    def test_a_workspace_that_holds_the_bash_windows_would_run_commands_in_is_refused(self, tmp_path, monkeypatch):
        engine = pytest.importorskip("hai_drivers.code_sandbox.server.engine")
        for planted in (tmp_path / "git.exe", tmp_path / "bin" / "bash.exe"):
            planted.parent.mkdir(exist_ok=True)
            planted.write_text("")
        # Windows names a file it finds in the current folder by a path from there.
        git, which = os.path.join(os.curdir, "git.exe"), shutil.which
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(engine, "WINDOWS", True)
        monkeypatch.setattr(shutil, "which", lambda name, *a, **k: git if name == "git" else which(name, *a, **k))
        monkeypatch.setattr(subprocess, "run", lambda *_, **__: pytest.fail("ran a program the agent could rewrite"))
        engine.bash.cache_clear()
        try:
            with pytest.raises(ValueError, match="bash.exe runs this session and is in"):
                WorkstationBridge(api_key="k", workspace=str(tmp_path)).create_driver()
        finally:
            engine.bash.cache_clear()

    @pytest.mark.skipif(os.name == "nt", reason="a link needs a privilege there")
    def test_a_session_looks_no_program_up_in_a_folder_the_agent_writes(self, tmp_path, monkeypatch):
        venv = tmp_path / "project" / ".venv" / "bin"
        venv.mkdir(parents=True)
        (tmp_path / "linked").symlink_to(venv, target_is_directory=True)
        safe = [folder for folder in os.defpath.split(os.pathsep) if os.path.isabs(folder)]
        monkeypatch.setenv("PATH", os.pathsep.join([str(venv), "", ".", "bin", str(tmp_path / "linked"), *safe]))
        driver = WorkstationBridge(api_key="k", workspace=str(tmp_path / "project")).create_driver()
        try:
            assert os.environ["PATH"].split(os.pathsep) == safe
            assert driver.execute("echo $PATH").stdout.strip().split(os.pathsep)[1:] == safe
        finally:
            driver.close()
        monkeypatch.setenv("PATH", os.pathsep.join([str(venv), "."]))
        with pytest.raises(ValueError, match="PATH holds only folders the agent could write"):
            WorkstationBridge(api_key="k", workspace=str(tmp_path / "project")).create_driver()

    @pytest.mark.skipif(os.name == "nt", reason="the stand-in srt is a shell script")
    def test_workstation_confines_commands_with_srt_unless_the_machine_turns_it_off(
        self, tmp_path, monkeypatch, caplog, request
    ):
        pytest.importorskip("hai_drivers.code_sandbox.local.sandbox_runtime")
        from hai_agents_local import workstation

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setattr(workstation, "shell_sandbox", shell_sandbox)
        monkeypatch.setattr(workstation, "_host_cua", lambda environment: {"sockets": ["/tmp/cua.sock"]})
        settings = tmp_path / ".config" / "hai" / "sandbox.json"
        assert WorkstationBridge(api_key="k", sandbox=False).sandbox is None
        passed = {"PASSED_TOKEN": "p"}
        default = WorkstationBridge(api_key="k", workspace=str(tmp_path / "workspace"))
        assert default.sandbox == str(settings)
        bridge = WorkstationBridge(
            api_key="k", workspace=str(tmp_path / "workspace"), environment_variables=passed, require_sandbox=True
        )

        published = tmp_path / "cdn" / "9.9.9" / f"srt-{platform_key()}.zip"
        published.parent.mkdir(parents=True)
        with zipfile.ZipFile(published, "w") as archive:
            archive.writestr("srt", '#!/bin/sh\nSRT_SETTINGS="$2" exec bash -c "$4"\n')
        cdn = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(tmp_path / "cdn")))
        threading.Thread(target=cdn.serve_forever, daemon=True).start()
        request.addfinalizer(cdn.shutdown)
        srt = tmp_path / ".hai" / "sandbox-runtime" / "9.9.9" / "srt"
        monkeypatch.setenv("PATH", os.defpath)
        monkeypatch.setenv("SOME_API_KEY", "s")
        monkeypatch.setenv("PASSED_TOKEN", "h")
        monkeypatch.setattr(workstation, "SRT_HOME", srt.parents[1])
        monkeypatch.setattr(workstation, "SRT_VERSION", "9.9.9")
        monkeypatch.setattr(workstation, "SRT_CDN", f"http://127.0.0.1:{cdn.server_port}")
        monkeypatch.setattr(workstation, "SRT_SHA256", {platform_key(): "0" * 64})
        with pytest.raises(RuntimeError, match="sandbox-runtime"):
            bridge.preflight()
        with caplog.at_level(logging.WARNING), default.create_driver() as unconfined:
            assert unconfined.execute(f"touch {tmp_path}/outside").success and (tmp_path / "outside").exists()
        assert "failed sha256 verification" in caplog.text and not srt.exists()
        assert "run unconfined, as you. Anthropic's sandbox-runtime" in caplog.text

        digest = hashlib.sha256(published.read_bytes()).hexdigest()
        monkeypatch.setattr(workstation, "SRT_SHA256", {platform_key(): digest})

        def applied() -> dict:
            bridge._driver = bridge.create_driver()
            try:
                result, error = bridge._dispatch("execute", {"command": 'echo "$SRT_SETTINGS"'})
                assert error is None
                assert "outside the workspace" in bridge._dispatch("read_file", {"path": str(settings)})[1]
                return json.loads(Path(result["stdout"].strip()).read_text())
            finally:
                bridge._driver.close()

        built_in = applied()
        assert srt.exists() and str(srt.parents[1]) in built_in["filesystem"]["denyWrite"]
        assert not settings.exists()
        assert str((tmp_path / "workspace").resolve()) in built_in["filesystem"]["allowWrite"]
        assert {"~/Library/Keychains", "~/.npmrc", str(settings.parent)} < set(built_in["filesystem"]["denyRead"])
        assert not built_in["filesystem"]["allowGitConfig"]
        assert built_in["network"]["allowedDomains"] == workstation.STARTER_DOMAINS
        sockets = [str(Path("/tmp/cua.sock").resolve())]
        if importlib.util.find_spec("hai_drivers.code_sandbox.approval") is not None:
            # Drivers with in-command approvals also allow their own listener directory.
            sockets.append(str((tmp_path / ".hai" / "approvals").resolve()))
        assert built_in["network"]["allowUnixSockets"] == sockets
        unset = {variable["name"] for variable in built_in["credentials"]["envVars"]}
        assert "SOME_API_KEY" in unset and not unset & {"PASSED_TOKEN", "PATH", "HOME"}

        own = {"network": {"allowedDomains": ["example.com"], "deniedDomains": []}}
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({**own, "filesystem": {"denyRead": [], "allowWrite": [], "denyWrite": []}}))
        theirs = applied()
        assert theirs["network"]["allowedDomains"] == ["example.com"] and "credentials" not in theirs

    @pytest.mark.skipif(os.name == "nt", reason="the stand-in srt is a shell script")
    def test_workstation_in_the_temporary_folder_keeps_its_built_in_rules_out_of_it(self, tmp_path, monkeypatch):
        pytest.importorskip("hai_drivers.code_sandbox.local.sandbox_runtime")
        from hai_agents_local import workstation

        srt, workspace = tmp_path / "bin" / "srt", tmp_path / "tmp"
        for folder in (srt.parent, workspace):
            folder.mkdir()
        srt.write_text('#!/bin/sh\nSRT_SETTINGS="$2" exec bash -c "$4"\n')
        srt.chmod(0o755)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setenv("PATH", os.pathsep.join([str(srt.parent), os.defpath]))
        monkeypatch.setattr(workstation, "shell_sandbox", shell_sandbox)
        monkeypatch.setattr(workstation, "_host_cua", lambda environment: {})
        monkeypatch.setattr(tempfile, "tempdir", str(workspace))
        bridge = WorkstationBridge(api_key="k", workspace=str(workspace))
        with bridge.create_driver() as driver:
            rules = Path(driver.execute('echo "$SRT_SETTINGS"').stdout.strip())
        assert str(tmp_path / ".config" / "hai") in json.loads(rules.read_text())["filesystem"]["denyWrite"]

    @pytest.mark.skipif(os.name == "nt", reason="the stand-in srt is a shell script")
    def test_workstation_runs_a_command_made_only_of_web_desk_or_holotab_outside_the_sandbox(
        self, tmp_path, monkeypatch
    ):
        pytest.importorskip("hai_drivers.code_sandbox.local.sandbox_runtime")
        from hai_agents_local import workstation

        srt, confined = tmp_path / "bin" / "srt", tmp_path / "confined"
        srt.parent.mkdir()
        srt.write_text(f'#!/bin/sh\ncat "$SANDBOX_COMMAND_FILE" >> {confined} 2> /dev/null\nexec bash -c "$4"\n')
        srt.chmod(0o755)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setenv("PATH", os.pathsep.join([str(srt.parent), os.defpath]))
        monkeypatch.setattr(workstation, "shell_sandbox", shell_sandbox)
        monkeypatch.setattr(workstation, "_host_cua", lambda environment: {})
        bridge = WorkstationBridge(api_key="k", workspace=str(tmp_path / "workspace"))
        with bridge.create_driver() as driver:
            assert driver.execute("web --version && web --help").success
            assert driver.execute("web --version | cat").success
            assert driver.execute("desk --help").success
            assert driver.execute("click --help").stdout.startswith("usage: desk click")
            assert driver.execute("holotab help").success
        ran = confined.read_text()
        assert "web --version | cat" in ran
        assert not any(outside in ran for outside in ("web --help", "desk --help", "click --help", "holotab help"))

    @pytest.mark.skipif(os.name == "nt", reason="the stand-in srt is a shell script")
    def test_workstation_starts_its_sandbox_without_holotab(self, tmp_path, monkeypatch):
        pytest.importorskip("hai_drivers.code_sandbox.local.sandbox_runtime")
        from hai_agents_local import workstation

        srt = tmp_path / "bin" / "srt"
        srt.parent.mkdir()
        srt.write_text('#!/bin/sh\nexec bash -c "$4"\n')
        srt.chmod(0o755)
        which = shutil.which
        monkeypatch.setattr(shutil, "which", lambda name, **kw: None if name == "holotab" else which(name, **kw))
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setenv("PATH", os.pathsep.join([str(srt.parent), os.defpath]))
        monkeypatch.setattr(workstation, "shell_sandbox", shell_sandbox)
        monkeypatch.setattr(workstation, "_host_cua", lambda environment: {})
        bridge = WorkstationBridge(api_key="k", workspace=str(tmp_path / "workspace"))
        with bridge.create_driver() as driver:
            assert driver.execute("desk --help").success

    @pytest.mark.skipif(os.name == "nt", reason="the stand-in srt is a shell script")
    def test_a_screenshot_cua_desk_web_or_holotab_saves_reaches_the_agent(self, tmp_path, monkeypatch):
        pytest.importorskip("hai_drivers.code_sandbox.local.sandbox_runtime")
        from hai_drivers.web.holotab.commands import ShotFolder

        from hai_agents_local import workstation

        srt = tmp_path / "bin" / "srt"
        srt.parent.mkdir()
        srt.write_text('#!/bin/sh\nexec bash -c "$4"\n')
        srt.chmod(0o755)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setenv("PATH", os.pathsep.join([str(srt.parent), os.defpath]))
        monkeypatch.setattr(workstation, "shell_sandbox", shell_sandbox)
        monkeypatch.setattr(workstation, "_host_cua", lambda environment: {})
        monkeypatch.setattr(workstation, "_write_cli_settings", lambda *args: None)
        bridge = WorkstationBridge(api_key="k", workspace=str(tmp_path / "workspace"))
        with bridge.create_driver() as driver:
            own = Path(bridge._shots.name)
            cua = workstation._cua({"HOLO_SESSION_ID": bridge.session_id}).state()
            shots = [
                folder / "0001.png" for folder in (cua, own / "cua", own / "web", ShotFolder(bridge.session_id).path)
            ]
            for shot in shots:
                shot.parent.mkdir(parents=True, exist_ok=True)
                shot.write_bytes(PNG)
            attached = [
                [*driver.submit_command(request_id=str(index), command=f"echo '@@attach {shot}'").attachments]
                for index, shot in enumerate(shots)
            ]
        assert attached == [[str(shot)] for shot in shots]

    @pytest.mark.skipif(
        shutil.which("srt") is None, reason="needs Anthropic's sandbox-runtime on PATH, and the network"
    )
    def test_workstation_built_in_rules_let_dev_work_through_and_keep_secrets_and_their_own_rules_out_of_reach(
        self, tmp_path, monkeypatch
    ):
        pytest.importorskip("hai_drivers.code_sandbox.local.sandbox_runtime")
        from hai_agents_local import workstation

        monkeypatch.setenv("SOME_API_KEY", "s")
        monkeypatch.setattr(workstation, "_host_cua", lambda environment: {})
        desktop, documents = tmp_path / "Desktop", tmp_path / "Documents"
        monkeypatch.setattr(workstation, "_sessions", lambda: desktop / "hai")
        monkeypatch.setattr(workstation, "STARTER_WRITABLE", [str(desktop), str(documents)])
        repos = [desktop / "repo", documents / "repo"]
        for repo in repos:
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (documents / "plain").mkdir()
        temp = Path(tempfile.gettempdir()).resolve()
        served = (
            "import socket; server = socket.create_server(('127.0.0.1', 0)); "
            "socket.create_connection(server.getsockname())"
        )
        commands = {
            "pip": "python3 -m venv v && v/bin/pip install -q idna && v/bin/python -c 'import idna'",
            "npm": "npm init -y > /dev/null && npm install --silent is-number && node -e 'require(\"is-number\")'",
            "git": "git init -q fresh && git clone -q --depth 1 https://github.com/octocat/Hello-World.git hello",
            "localhost": f'python3 -c "{served}"',
            "token": 'test -z "$SOME_API_KEY"',
            "secrets": "! ls ~/.ssh && ! head -c 1 ~/Library/Keychains/login.keychain-db",
            "elsewhere": "! mkdir ~/hai-sandbox-escaped && ! curl -sf -m 10 https://example.com",
            "projects": " && ".join(
                f"! git -C {repo} config core.fsmonitor x && ! mv {repo}/.git {repo}/g" for repo in repos
            )
            + f" && ! touch {documents}/plain/.git && ! touch {desktop}/hai/.git",
            "host files": f"! touch /tmp/desk.hai-escaped && ! touch {temp}/hai-escaped",
        }
        if sys.platform == "darwin":
            commands["documents"] = f"echo saved > {documents}/plain/notes.txt"
        bridge = WorkstationBridge(
            api_key="k",
            workspace=str(desktop / "hai" / "s"),
            sandbox=str(tmp_path / "none.json"),
            connections=[],
            max_image_width=1920,
        )
        bridge._driver = bridge.create_driver()
        commands["own rules"] = f"! touch {Path(bridge._starter.name) / 'sandbox.json'} && ! touch {sys.prefix}/escaped"
        try:
            failed = {
                name: result or error
                for name, command in commands.items()
                for result, error in [bridge._dispatch("execute", {"command": command})]
                if error or result["exit_code"]
            }
        finally:
            bridge._driver.close()
        assert not failed

    @pytest.mark.skipif(
        sys.platform != "darwin" or shutil.which("srt") is None, reason="needs macOS and Anthropic's sandbox-runtime"
    )
    @pytest.mark.parametrize("layout", ["desktop", "default", "bare", "separate"])
    def test_workstation_built_in_rules_let_git_work_in_a_linked_worktree_and_keep_its_repository_settings_shut(
        self, tmp_path, monkeypatch, layout
    ):
        pytest.importorskip("hai_drivers.code_sandbox.local.sandbox_runtime")
        from hai_agents_local import workstation

        monkeypatch.setattr(workstation, "_host_cua", lambda environment: {})
        desktop = tmp_path / "Desktop"
        monkeypatch.setattr(workstation, "STARTER_WRITABLE", [str(desktop)])
        # The temporary folders are open on macOS: a repository off the desktop goes in the home folder.
        with tempfile.TemporaryDirectory(dir=Path.home(), prefix=".hai-test-") as elsewhere:
            repo = (desktop if layout == "desktop" else Path(elsewhere)) / "repo"
            shared = Path(elsewhere) / "metadata" if layout in ("bare", "separate") else repo / ".git"
            worktree = desktop / "worktrees" / "feature"
            git = ["git", "-c", "user.name=a", "-c", "user.email=a@b.c", "-C", str(repo)]
            options = [f"--separate-git-dir={shared}"] if layout == "separate" else []
            subprocess.run(["git", "init", "-q", *options, str(repo)], check=True)
            subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "first"], check=True)
            if layout == "bare":
                subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(shared)], check=True)
                git = ["git", "-C", str(shared)]
            subprocess.run([*git, "worktree", "add", "-q", str(worktree)], check=True)
            module = shared / "modules" / "lib"
            module.mkdir(parents=True)
            (module / "config").write_text("")
            commands = {
                "commit": "touch a && git add a && git -c user.name=a -c user.email=a@b.c commit -qm second",
                "settings": f"! git config core.fsmonitor x && ! touch {shared}/hooks/pre-commit && ! touch {module}/config",
                "pointer": f"! (echo x >> .git) && ! (echo x >> {shared}/worktrees/feature/commondir)",
            }
            if layout in ("bare", "separate"):
                commands["unrelated"] = f"! touch {shared}/unrelated"
            bridge = WorkstationBridge(
                api_key="k", workspace=str(worktree), sandbox=str(tmp_path / "none.json"), connections=[]
            )
            with bridge.create_driver() as driver:
                failed = {name: result for name, command in commands.items() if driver.execute(command).exit_code}
        assert not failed


class ServingBridge(FakeBridge):
    def __init__(self, environment_id: str | None = None, **kwargs: Any) -> None:
        super().__init__(environment_id, **kwargs)
        self._serving = None

    async def run(self) -> None:
        self._serving = asyncio.Event()
        self.ready.set()
        await self._serving.wait()

    def request_stop(self) -> None:
        if self._serving is not None:
            self._serving.set()


class WorkstationServingBridge(ServingBridge):
    environment_kind = "workstation"


class DesktopDrivingBridge(FakeBridge):
    drives_desktop = True


class WorkstationDrivingBridge(DesktopDrivingBridge):
    environment_kind = "workstation"


_HOLD_DESKTOP = """
import asyncio, pathlib, sys, time
from hai_agents_local import desktop_lock
desktop_lock.LOCK_PATH = pathlib.Path(sys.argv[1])
assert asyncio.run(desktop_lock.DesktopClaim().acquire(asyncio.Event()))
print("held", flush=True)
time.sleep(60)
"""

_SERVE_WORKSTATION = """
import asyncio, json, pathlib, queue, sys, threading, uuid
from hai_agents_local import bridge, desktop_lock, workstation
from hai_agents_local.transport import Command
from hai_agents_local.workstation import WorkstationBridge

desktop_lock.LOCK_PATH = pathlib.Path(sys.argv[1])
desktop_lock.CLAIM_GRACE_S = 0.5
workstation.CLAIM_IDLE_S = 2.0
lines = queue.Queue()
threading.Thread(target=lambda: [lines.put(line.strip()) for line in sys.stdin], daemon=True).start()


class Exchange:
    def __init__(self, client, base_url):
        pass

    async def ensure_channel(self, session_id):
        pass

    async def fetch_commands(self, session_id, **kwargs):
        try:
            line = lines.get_nowait()
        except queue.Empty:
            await asyncio.sleep(0.01)
            return None
        uid = str(uuid.uuid4())
        return [Command(id=uid, command_uid=uid, name="execute", args={"command": line})]

    async def post_result(self, command_id, *, command_uid, result, error, timeout):
        print(json.dumps([result["exit_code"], result["stdout"] + result["stderr"]] if result else [None, error]), flush=True)


bridge.CommandExchange = Exchange
asyncio.run(WorkstationBridge(api_key="k", workspace=sys.argv[2], sandbox=False, connections=[]).run())
"""


class IdleExchange:
    def __init__(self, client: Any, base_url: str) -> None:
        pass

    async def ensure_channel(self, session_id: str) -> None:
        pass

    async def fetch_commands(self, session_id: str, **kwargs: Any) -> None:
        await asyncio.sleep(0.01)
        return None


class TestManager:
    @pytest.fixture
    def manager(self):
        manager = BridgeManager()
        yield manager
        manager.stop_all()

    @pytest.mark.parametrize("cleanup_fails", [False, True])
    def test_startup_failure_surfaces_to_caller_without_firing_on_crash(self, manager, monkeypatch, cleanup_fails):
        crashed = threading.Event()

        class FailingBridge(ServingBridge):
            async def run(self):
                raise AuthError("bad key")

        if cleanup_fails:
            from hai_agents_local.manager import _Runner

            original_stop = _Runner.stop

            def failed_cleanup(runner):
                original_stop(runner)
                raise TimeoutError("cleanup also failed")

            monkeypatch.setattr(_Runner, "stop", failed_cleanup)
        bridge = FailingBridge(api_key="k")
        bridge.on_crash = crashed.set
        with pytest.raises(RuntimeError) as exc_info:
            manager.ensure([bridge])
        assert isinstance(exc_info.value.__cause__, AuthError)
        assert not crashed.is_set()

    def test_stop_during_setup_surfaces_as_startup_failure(self, manager):
        class StoppedDuringSetupBridge(ServingBridge):
            async def run(self):
                self.request_stop()

        with pytest.raises(RuntimeError, match="failed to start"):
            manager.ensure([StoppedDuringSetupBridge(api_key="k")])
        assert manager._runners == {}

    def test_readiness_timeout_raises(self, manager, monkeypatch):
        class NeverReadyBridge(ServingBridge):
            async def run(self):
                self._serving = asyncio.Event()
                await self._serving.wait()

        import hai_agents_local.manager as manager_module

        monkeypatch.setattr(manager_module, "READY_TIMEOUT_S", 0.05)
        with pytest.raises(RuntimeError, match="not ready"):
            manager.ensure([NeverReadyBridge(api_key="k")])
        assert manager._runners == {}

    @pytest.mark.parametrize("stop_times_out", [False, True])
    def test_newer_session_takes_over_the_kind_and_notifies_the_displaced(self, manager, monkeypatch, stop_times_out):
        first = ServingBridge(api_key="k")
        second = ServingBridge(api_key="k")
        other_kind = WorkstationServingBridge(api_key="k")
        first_lost, second_lost = threading.Event(), threading.Event()
        first.on_crash = first_lost.set
        second.on_crash = second_lost.set
        manager.ensure([first, other_kind])
        first_runner = manager._runners[first.session_id]
        if stop_times_out:
            original_stop = first_runner.stop

            def timed_out_stop():
                original_stop()
                raise TimeoutError("displaced bridge timeout")

            monkeypatch.setattr(first_runner, "stop", timed_out_stop)
        manager.ensure([second])
        assert first.session_id not in manager._runners
        assert not first_runner.thread.is_alive()
        assert first_lost.is_set()
        assert not second_lost.is_set()
        assert manager._runners[second.session_id].thread.is_alive()
        assert manager._runners[other_kind.session_id].thread.is_alive()

    def test_ensure_reports_new_bridges_and_stop_is_targeted(self, manager):
        bridge = ServingBridge(api_key="k")
        ids = manager.ensure([bridge])
        assert ids == [bridge.session_id]
        assert manager.ensure([bridge]) == []
        manager.stop(ids)
        assert manager._runners == {}

    def test_two_same_kind_bridges_in_one_batch_raise(self, manager):
        with pytest.raises(RuntimeError, match="two local desktop"):
            manager.ensure(
                [
                    WorkstationServingBridge(api_key="k"),
                    ServingBridge(api_key="k"),
                    ServingBridge(api_key="k"),
                ]
            )
        assert manager._runners == {}

    def test_one_process_drives_the_desktop(self, manager, monkeypatch):
        import subprocess
        import sys

        import hai_agents_local.bridge as bridge_module
        from hai_agents_local import desktop_lock

        monkeypatch.setattr(bridge_module, "CommandExchange", IdleExchange)
        monkeypatch.setattr(desktop_lock, "CLAIM_GRACE_S", 0.5)
        holder = subprocess.Popen(
            [sys.executable, "-c", _HOLD_DESKTOP, str(desktop_lock.LOCK_PATH)], stdout=subprocess.PIPE, text=True
        )
        try:
            assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
            with pytest.raises(RuntimeError, match="another agent is driving this desktop"):
                manager.ensure([DesktopDrivingBridge(api_key="k")])
        finally:
            holder.kill()
            holder.wait()
        desktop, workstation = DesktopDrivingBridge(api_key="k"), WorkstationDrivingBridge(api_key="k")
        assert manager.ensure([desktop, workstation]) == [desktop.session_id, workstation.session_id]

    def test_workstations_share_the_machine_until_one_moves_its_mouse(self, tmp_path):
        import json
        import subprocess
        import sys
        import time

        pytest.importorskip("hai_drivers.code_sandbox.local.driver")
        from hai_agents_local import desktop_lock

        def serve(name: str) -> subprocess.Popen[str]:
            command = [sys.executable, "-c", _SERVE_WORKSTATION, str(desktop_lock.LOCK_PATH), str(tmp_path / name)]
            return subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

        def run(bridge: subprocess.Popen[str], command: str) -> tuple[int | None, str]:
            assert bridge.stdin is not None and bridge.stdout is not None
            bridge.stdin.write(command + "\n")
            bridge.stdin.flush()
            return tuple(json.loads(bridge.stdout.readline()))

        first, second = serve("first"), serve("second")
        try:
            assert run(first, "echo first") == (0, "first\n")
            assert run(second, "echo second") == (0, "second\n")
            assert run(first, "desk click --help >/dev/null")[0] == 0
            code, refusal = run(second, "desk click --help")
            assert code == 126 and "another agent is using this machine's mouse and keyboard" in refusal
            assert run(second, "desk screenshot --help >/dev/null && cua --help >/dev/null")[0] == 0
            time.sleep(2.5)
            assert run(second, "desk click --help >/dev/null")[0] == 0
            assert run(first, "desk click --help")[0] == 126
            second.kill()
            second.wait()
            assert run(first, "desk click --help >/dev/null")[0] == 0
        finally:
            for bridge in (first, second):
                bridge.kill()
                bridge.wait()

    @pytest.mark.parametrize(
        "command, moves",
        [
            ("desk click 1 2", True),
            ("cd app && click 1 2 > /dev/null", True),
            ("bash -lc 'echo hi; text hello'", True),
            ("cua --foreground key cmd+s", True),
            ("cua -q --foreground key cmd+s", True),
            ("cua session set mode=foreground; cua click 1 2", True),
            ("timeout 5 nice -n 5 command /usr/bin/env desk click 1 2", True),
            ("stdbuf -oL caffeinate -i text hi", True),
            ('echo "$(click 1 2)" "`text hi`"', True),
            ("eval 'click 1 2'", True),
            ("desk screenshot && desk --version", False),
            ("cua click 1 2 && web open https://example.com", False),
            ("command -v desk cua click", False),
            ("git commit -m 'click the text'", False),
            ("cat > a.py <<'EOF'\ntext = 1\nclick(text)\nEOF\npython a.py", False),
            ("echo '<<EOF'\nclick 1 2", True),
            ('grep "<<" file\nclick 1 2\nfile', True),
            ("# cat <<EOF\nclick 1 2", True),
        ],
    )
    def test_only_desk_and_cua_in_front_move_the_real_input(self, command, moves):
        from hai_agents_local.workstation import _moves_input

        assert _moves_input(command, {"click", "text"}, foreground=False) is moves

    def test_restarted_bridge_serves_again_on_a_fresh_loop(self, manager, monkeypatch):
        import hai_agents_local.bridge as bridge_module

        monkeypatch.setattr(bridge_module, "CommandExchange", IdleExchange)
        bridge = FakeBridge(api_key="k")
        crashed = threading.Event()
        bridge.on_crash = crashed.set
        assert manager.ensure([bridge]) == [bridge.session_id]
        manager.stop([bridge.session_id])
        assert manager.ensure([bridge]) == [bridge.session_id]
        assert not crashed.wait(0.5)
        assert manager._runners[bridge.session_id].thread.is_alive()
        manager.stop([bridge.session_id])

    @pytest.mark.parametrize("closed_on", ["/commands", "/result"])
    def test_closed_channel_is_a_clean_stop(self, manager, monkeypatch, caplog, closed_on):
        original = httpx.AsyncClient
        command = {"id": "c1", "command_uid": "u1", "name": "noop", "args": {}}

        def respond(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith(closed_on):
                return httpx.Response(410, json={})
            return httpx.Response(200, json=[command] if path.endswith("/commands") else {})

        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs)
        )
        bridge = FakeBridge(api_key="k", base_url="http://runtime.test")
        crashed = threading.Event()
        bridge.on_crash = crashed.set
        manager.ensure([bridge])
        runner = manager._runners[bridge.session_id]
        runner.thread.join(5.0)
        assert not runner.thread.is_alive() and runner.error is None
        assert not crashed.is_set()
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]

    def test_crash_after_ready_fires_on_crash(self, manager):
        crashed = threading.Event()

        class CrashingBridge(ServingBridge):
            async def run(self):
                self.ready.set()
                await asyncio.sleep(0.2)
                raise RuntimeError("boom mid-session")

        bridge = CrashingBridge(api_key="k")
        bridge.on_crash = crashed.set
        manager.ensure([bridge])
        assert crashed.wait(5.0)


class TestKillSwitch:
    def test_double_tap_fires_only_within_the_window_then_resets(self):
        from hai_agents_local.killswitch import MultiTapDetector

        detector = MultiTapDetector(taps=2, window_s=0.5)
        assert not detector.record(1.0)
        assert not detector.record(2.0)
        assert detector.record(2.3)
        assert not detector.record(2.4)

    def test_double_esc_files_a_stop_off_macos(self, monkeypatch, tmp_path):
        from hai_agents_local import killswitch

        listeners: list[Any] = []

        class FakeListener:
            running = False

            def __init__(self, on_press: Any) -> None:
                self.on_press = on_press
                listeners.append(self)

            def start(self) -> None:
                self.running = True

            def wait(self) -> None:
                pass

            def stop(self) -> None:
                self.running = False

        keyboard = types.SimpleNamespace(Key=types.SimpleNamespace(esc="esc"), Listener=FakeListener)
        monkeypatch.setitem(sys.modules, "pynput", types.SimpleNamespace(keyboard=keyboard))
        monkeypatch.setattr(killswitch, "STOP_PATH", tmp_path / "stop")
        monkeypatch.setattr(sys, "platform", "win32")

        listener = killswitch.arm_esc_listener()
        assert listener is not None
        (fake,) = listeners
        fake.on_press("esc")
        assert not (tmp_path / "esc").exists()
        fake.on_press("esc")
        assert (tmp_path / "esc").exists()
        listener.stop()
        assert not fake.running

        # pynput stops a listener whose callback raises; an unwritable stop file must not disarm it.
        monkeypatch.setattr(killswitch, "STOP_PATH", tmp_path / "stop" / "unwritable")
        fake.on_press("esc")
        fake.on_press("esc")

        never_ready = threading.Event()
        monkeypatch.setattr(FakeListener, "wait", lambda self: never_ready.wait())
        monkeypatch.setattr(killswitch, "TAP_START_TIMEOUT_S", 0.2)
        assert killswitch.arm_esc_listener() is None
        assert not listeners[-1].running
        never_ready.set()

    def test_only_stops_filed_after_start_count(self, monkeypatch, tmp_path):
        from hai_agents_local import killswitch

        monkeypatch.setattr(killswitch, "STOP_PATH", tmp_path / "stop")
        sentinel = killswitch.StopSentinel(started_at=200.0)
        assert not sentinel.stop_requested()
        killswitch.request_stop(100.0)
        assert not sentinel.stop_requested()
        killswitch.request_stop(300.0)
        assert sentinel.stop_requested()

    def test_double_esc_stops_only_a_process_moving_the_mouse(self, monkeypatch, tmp_path):
        import time

        from hai_agents_local import killswitch

        monkeypatch.setattr(killswitch, "STOP_PATH", tmp_path / "stop")
        monkeypatch.setattr(killswitch, "STOP_POLL_S", 0.01)
        monkeypatch.setattr(killswitch, "_esc_obeyed_at", 0.0)
        driving, stopped = threading.Event(), threading.Event()
        started = time.time()
        watcher = killswitch.StopWatcher(stopped.set, driving=driving.is_set)
        try:
            killswitch._stop_on_double_esc()
            assert not stopped.wait(0.1)
            driving.set()
            assert not stopped.wait(0.1)
            killswitch._stop_on_double_esc()
            assert stopped.wait(2)
            assert killswitch.StopSentinel(started).stop_requested()
        finally:
            watcher.stop()


class TestDoctor:
    def test_missing_login_fails_with_fix_and_skips_the_platform_check(self, monkeypatch):
        from hai_agents_cli import doctor

        monkeypatch.setattr(doctor.credentials, "current_api_key", lambda explicit=None: None)
        results = doctor.run_checks(api_key=None, base_url=None)
        by_name = {result.name: result for result in results}
        assert not by_name["login"].ok and by_name["login"].fix is not None
        assert "platform" not in by_name
        assert "desktop" in by_name


async def test_stopping_workstation_interrupts_running_command_answers_it_with_an_error_and_skips_queue(tmp_path):
    import asyncio

    from hai_drivers.code_sandbox.local.driver import LocalCodeSandbox

    from hai_agents_local.bridge import INTERRUPTED_ERROR

    bridge = WorkstationBridge(api_key="test", workspace=str(tmp_path))
    bridge._driver = LocalCodeSandbox(str(tmp_path))
    posted: list[tuple[str, Any, str | None]] = []

    class Exchange:
        async def post_result(self, command_id, *, command_uid, result, error, timeout):
            posted.append((command_id, result, error))

    commands = [
        Command(id="one", command_uid="one", name="execute", args={"command": "echo $$ > pid; sleep 60"}),
        Command(id="two", command_uid="two", name="execute", args={"command": "touch queued"}),
    ]
    dispatch = asyncio.create_task(bridge._process_commands(Exchange(), commands))
    try:
        async with asyncio.timeout(5):
            while not (tmp_path / "pid").exists():
                await asyncio.sleep(0.01)
        bridge.request_stop()
        await asyncio.wait_for(dispatch, 5)
        assert not (tmp_path / "queued").exists()
        assert posted == [("one", None, INTERRUPTED_ERROR)], "the platform waits for an answer before a cancel lands"
    finally:
        await asyncio.to_thread(bridge._driver.close)
        await dispatch


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_cancel_reaches_api_when_local_stop_cannot_be_confirmed(monkeypatch, asynchronous):
    from hai_agents import AsyncClient
    from hai_agents.sessions.client import AsyncSessionsClient

    cancelled = []

    def refuse_stop(ids):
        raise TimeoutError("local command still running")

    def cancel(self, session_id, **kwargs):
        cancelled.append(session_id)

    async def async_cancel(self, session_id, **kwargs):
        cancel(self, session_id, **kwargs)

    monkeypatch.setattr("hai_agents_local.sessions.stop_bridges", refuse_stop)
    monkeypatch.setattr(SessionsClient, "cancel_session", cancel)
    monkeypatch.setattr(AsyncSessionsClient, "cancel_session", async_cancel)
    client = (AsyncClient if asynchronous else Client)(api_key=API_KEY)
    sessions = client.sessions
    sessions._owned_bridges = {"run": ["device"]}
    with pytest.raises(TimeoutError, match="still running"):
        if asynchronous:
            await sessions.cancel_session("run")
        else:
            sessions.cancel_session("run")
    assert cancelled == ["run"]
    assert sessions._owned_bridges == {"run": ["device"]}, "An unconfirmed stop must remain retryable"


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_terminal_status_read_stops_the_session_bridges(monkeypatch, asynchronous):
    from hai_agents import AsyncClient
    from hai_agents.sessions.client import AsyncSessionsClient
    from hai_agents.types.session_status import SessionStatus

    stopped: list[str] = []
    statuses = iter(["running", "completed"])

    def get_status(self, id, **kwargs):
        return SessionStatus(status=next(statuses))

    async def async_get_status(self, id, **kwargs):
        return get_status(self, id)

    monkeypatch.setattr("hai_agents_local.sessions.stop_bridges", stopped.extend)
    monkeypatch.setattr(SessionsClient, "get_session_status", get_status)
    monkeypatch.setattr(AsyncSessionsClient, "get_session_status", async_get_status)
    sessions = (AsyncClient if asynchronous else Client)(api_key=API_KEY).sessions
    sessions._owned_bridges = {"run": ["device"]}

    async def read_status() -> None:
        reply = sessions.get_session_status("run")
        if asynchronous:
            await reply

    await read_status()
    assert stopped == []
    await read_status()
    assert stopped == ["device"]
    assert sessions._owned_bridges == {}


def test_manager_reports_unconfirmed_stop_and_allows_retry(monkeypatch):
    import hai_agents_local.manager as manager_module

    class StubbornBridge(ServingBridge):
        def request_stop(self):
            pass

    monkeypatch.setattr(manager_module, "STOP_JOIN_TIMEOUT_S", 0.01)
    manager = BridgeManager()
    bridge = StubbornBridge(api_key=API_KEY)
    manager.ensure([bridge])
    try:
        with pytest.raises(TimeoutError, match="confirm stop"):
            manager.stop([bridge.session_id])
    finally:
        bridge.request_stop = lambda: ServingBridge.request_stop(bridge)
        manager.stop([bridge.session_id])
    assert not manager._runners


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    ("error", "retried_at_exit"),
    [(RuntimeError("remote cancel unavailable"), ["run"]), (ApiError(status_code=409, body="ended"), [])],
)
async def test_exit_retry_outlives_only_an_unconfirmed_cancel(monkeypatch, asynchronous, error, retried_at_exit):
    from hai_agents import AsyncClient
    from hai_agents.sessions.client import AsyncSessionsClient
    from hai_agents_local import sessions as module

    retried = []
    monkeypatch.setattr(module, "_exit_cancels", {"run": lambda: retried.append("run")})

    def cancel(*args, **kwargs):
        raise error

    async def async_cancel(*args, **kwargs):
        cancel()

    monkeypatch.setattr(SessionsClient, "cancel_session", cancel)
    monkeypatch.setattr(AsyncSessionsClient, "cancel_session", async_cancel)
    client = (AsyncClient if asynchronous else Client)(api_key=API_KEY)
    try:
        with pytest.raises(type(error)):
            if asynchronous:
                await client.sessions.cancel_session("run")
            else:
                client.sessions.cancel_session("run")
        module._cancel_sessions_at_exit()
        assert retried == retried_at_exit
    finally:
        if asynchronous:
            await client.aclose()
        else:
            client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_close_cancels_only_sessions_still_served(monkeypatch, asynchronous):
    from hai_agents import AsyncClient
    from hai_agents_local import sessions as module

    cancelled = []
    monkeypatch.setattr(module, "_exit_cancels", {"ended": lambda: cancelled.append("ended at exit")})

    def respond(request: httpx.Request) -> httpx.Response:
        session_id = request.url.path.rsplit("/", 1)[1]
        cancelled.append(session_id)
        return httpx.Response(404 if session_id == "evicted" else 204)

    monkeypatch.setattr("hai_agents_local.sessions.stop_bridges", lambda ids: None)
    monkeypatch.setattr(
        "hai_agents_local.sessions.serving_bridges", lambda ids: [i for i in ids if i != "ended-bridge"]
    )
    transport = httpx.MockTransport(respond)
    http = httpx.AsyncClient(transport=transport) if asynchronous else httpx.Client(transport=transport)
    client = (AsyncClient if asynchronous else Client)(api_key=API_KEY, base_url="http://api.test", httpx_client=http)
    sessions = client.sessions
    sessions._owned_bridges = {"live": ["live-bridge"], "ended": ["ended-bridge"], "evicted": ["evicted-bridge"]}
    if asynchronous:
        await sessions.cancel_session(id="unbridged")
        await sessions.aclose()
    else:
        sessions.cancel_session(id="unbridged")
        sessions.close()
    module._cancel_sessions_at_exit()
    assert cancelled == ["unbridged", "live", "evicted"]
    assert sessions._owned_bridges == {}
