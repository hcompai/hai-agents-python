"""A host extends the SDK's driver without replacing its safety and lifecycle setup."""

import json
import os
from pathlib import Path

import pytest

from hai_agents_local import SandboxProfile, WorkstationBridge, workstation


@pytest.mark.parametrize("owned", [False, True])
@pytest.mark.skipif(os.name == "nt", reason="the stand-in srt is a shell script")
def test_extensions_reach_the_driver_without_replacing_protections(tmp_path, monkeypatch, owned):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(workstation, "_host_cua", lambda environment: {})
    srt = tmp_path / "srt"
    srt.write_text('#!/bin/sh\nSRT_SETTINGS="$2" exec bash -c "$4"\n')
    srt.chmod(0o755)
    monkeypatch.setattr(WorkstationBridge, "_sandbox_runtime", lambda self: str(srt))
    settings = tmp_path / "machine.json"
    baseline = workstation._starter_sandbox(tmp_path / "workspace", {})
    if owned:
        settings.write_text(json.dumps(baseline))

    class Host(WorkstationBridge):
        prepared = None

        def configure_environment(self, environment):
            environment["HOST_MARKER"] = "configured"

        def wrap_driver(self, driver):
            self.prepared = driver
            return driver

    bridge = Host(
        api_key="k",
        connections=[],
        workspace=str(tmp_path / "workspace"),
        sandbox=str(settings),
        writable_folders=[str(tmp_path / "agent-requested")],
        sandbox_profile=SandboxProfile(
            read_paths=(str(tmp_path / "read"),),
            write_paths=(str(tmp_path / "write"),),
            deny_read_paths=(str(tmp_path / "secret"),),
            deny_write_paths=(str(tmp_path / "protected"),),
            write_roots=(),
        ),
    )
    driver = bridge.create_driver()
    try:
        assert bridge.prepared is driver
        result = driver.execute('printf "%s\\n%s" "$HOST_MARKER" "$SRT_SETTINGS"')
        marker, path = result.stdout.splitlines()
        assert marker == "configured"
        rules = json.loads(Path(path).read_text())
        filesystem = rules["filesystem"]
        assert str(tmp_path / "read") in filesystem["allowRead"]
        assert str(tmp_path / "write") in filesystem["allowWrite"]
        assert str(tmp_path / "agent-requested") not in filesystem["allowWrite"]
        assert str(tmp_path / "secret") in filesystem["denyRead"]
        assert str(tmp_path / "protected") in filesystem["denyWrite"]
        assert set(baseline["filesystem"]["denyRead"]) <= set(filesystem["denyRead"])
        assert set(baseline["filesystem"]["denyWrite"]) <= set(filesystem["denyWrite"])
        assert rules["network"]["allowedDomains"] == baseline["network"]["allowedDomains"]
        assert str(Path(bridge._tools.name).resolve()) in filesystem["denyWrite"]
        assert str(bridge.workspace) in filesystem["allowWrite"]
        if owned:
            assert json.loads(settings.read_text()) == baseline
    finally:
        driver.close()
        bridge.teardown()


def test_profile_preserves_baseline_and_does_not_mutate_shared_rules():
    baseline = {"filesystem": {"allowWrite": ["old"], "denyWrite": ["git"]}, "network": {"allowedDomains": []}}
    added = SandboxProfile(write_paths=("new",), deny_write_paths=("protected",)).apply(baseline)
    assert added["filesystem"]["allowWrite"] == ["old", "new"]
    assert added["filesystem"]["denyWrite"] == ["git", "protected"]
    assert baseline["filesystem"] == {"allowWrite": ["old"], "denyWrite": ["git"]}


@pytest.mark.parametrize("options", [{"sandbox": False}, {"only": ["web"]}])
def test_profile_cannot_silently_run_unconfined(options):
    with pytest.raises(ValueError, match="requires the workstation sandbox"):
        WorkstationBridge(api_key="k", connections=[], sandbox_profile=SandboxProfile(), **options)


def test_profile_requires_confinement_when_srt_is_missing(tmp_path, monkeypatch):
    def missing(_workspace):
        raise RuntimeError("no srt")

    monkeypatch.setattr(workstation, "_sandbox_runtime", missing)
    bridge = WorkstationBridge(
        api_key="k",
        connections=[],
        workspace=str(tmp_path / "workspace"),
        sandbox=str(tmp_path / "missing.json"),
        sandbox_profile=SandboxProfile(),
    )
    with pytest.raises(RuntimeError, match="no srt"):
        bridge.preflight()


def test_failed_wrapper_closes_the_created_driver(tmp_path, monkeypatch):
    from hai_drivers.code_sandbox.local import driver as local

    made = []

    class Driver:
        closed = False

        def __init__(self, *args, **kwargs):
            made.append(self)

        def close(self):
            self.closed = True

    class Host(WorkstationBridge):
        def wrap_driver(self, driver):
            raise RuntimeError("cannot install host gate")

    monkeypatch.setattr(local, "LocalCodeSandbox", Driver)
    bridge = Host(api_key="k", connections=[], workspace=str(tmp_path / "workspace"), sandbox=False)
    try:
        with pytest.raises(RuntimeError, match="cannot install host gate"):
            bridge.create_driver()
        assert len(made) == 1 and made[0].closed
    finally:
        bridge.teardown()


@pytest.mark.skipif(os.name == "nt", reason="Windows reads machine settings from APPDATA")
def test_input_lock_follows_the_configured_session_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    session_home = tmp_path / "session"
    settings = session_home / ".config" / "hai-drivers" / "cua.toml"
    settings.parent.mkdir(parents=True)
    settings.write_text('mode = "foreground"\n')

    class Host(WorkstationBridge):
        def configure_environment(self, environment):
            environment["HOME"] = str(session_home)

    bridge = Host(api_key="k", connections=[], workspace=str(tmp_path / "work"), sandbox=False)
    driver = bridge.create_driver()
    try:
        args = {"command": "cua click 10 20"}
        assert bridge._moves_input("submit_command", args)
        settings.write_text('mode = "background"\n')
        assert not bridge._moves_input("submit_command", args)
    finally:
        driver.close()
        bridge.teardown()


@pytest.mark.skipif(os.name == "nt", reason="the stand-in srt is a shell script")
@pytest.mark.parametrize("owned", [True, False])
def test_project_folders_are_working_directories_but_file_exceptions_are_not(tmp_path, monkeypatch, owned):
    from hai_drivers.code_sandbox.interface import CodeSandboxRequestError

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(workstation, "_host_cua", lambda environment: {})
    srt = tmp_path / "srt"
    srt.write_text('#!/bin/sh\nSRT_SETTINGS="$2" exec bash -c "$4"\n')
    srt.chmod(0o755)
    monkeypatch.setattr(WorkstationBridge, "_sandbox_runtime", lambda self: str(srt))
    settings = tmp_path / "machine.json"
    if owned:
        settings.write_text(json.dumps(workstation._starter_sandbox(tmp_path / "workspace", {})))
    project, extra = tmp_path / "project", tmp_path / "extra"
    project.mkdir()
    extra.mkdir()
    bridge = WorkstationBridge(
        api_key="k",
        connections=[],
        workspace=str(tmp_path / "workspace"),
        sandbox=str(settings),
        sandbox_profile=SandboxProfile(write_roots=(str(project),), write_paths=(str(extra),)),
    )
    try:
        with bridge.create_driver() as driver:
            result = driver.execute("pwd", cwd=str(project))
            assert result.exit_code == 0 and Path(result.stdout.strip()).samefile(project)
            with pytest.raises(CodeSandboxRequestError):
                driver.execute("pwd", cwd=str(extra))
    finally:
        bridge.teardown()


def test_profile_limits_working_directories_to_existing_literal_roots(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    exception = tmp_path / "scratch"
    exception.mkdir()
    profile = SandboxProfile(
        write_roots=(str(project), str(tmp_path / "missing"), str(tmp_path / "*"), "."),
        write_paths=(str(exception),),
    )
    assert profile._working_directories() == (project.resolve(),)
    assert SandboxProfile(write_roots=())._working_directories() == ()


def test_mac_starter_protects_project_settings_outside_the_default_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    project = tmp_path / "project"
    project.mkdir()
    _, denied = workstation._macos_folders(tmp_path / "workspace", {}, [project])
    for name in (".git", ".idea", ".vscode"):
        assert str(project / "**" / name) in denied
