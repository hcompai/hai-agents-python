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
    _, denied, _ = workstation._macos_folders(tmp_path / "workspace", {}, [project])
    for name in (".git", ".idea", ".vscode"):
        assert str(project / "**" / name) in denied


@pytest.mark.skipif(os.name == "nt", reason="the stand-in srt is a shell script")
@pytest.mark.parametrize("owned", [False, True])
def test_host_managed_tools_stay_confined_without_starting_a_desktop_daemon(tmp_path, monkeypatch, owned):
    from hai_drivers.code_sandbox.interface import RequestId, TerminalId

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(workstation, "_host_cua", lambda *_: pytest.fail("unexpected daemon startup"))
    monkeypatch.setattr(workstation, "missing_macos_input_permissions", lambda **_: pytest.fail("unexpected prompt"))
    monkeypatch.setattr(workstation, "_pinned_sandbox_runtime", lambda: pytest.fail("unexpected download"))
    runtime = tmp_path / "embedded runtime"
    runtime.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then exit 0; fi\nSRT_SETTINGS="$2" exec bash -c "$4"\n')
    runtime.chmod(0o755)
    settings = tmp_path / "machine.json"
    if owned:
        settings.write_text(json.dumps(workstation._starter_sandbox(tmp_path / "workspace", {})))
    project = tmp_path / "project"
    project.mkdir()
    sockets = (str(tmp_path / "host.sock"),) if workstation.sys.platform == "darwin" else ()
    bridge = WorkstationBridge(
        api_key="k",
        workspace=str(tmp_path / "workspace"),
        connections=[],
        sandbox=str(settings),
        sandbox_profile=SandboxProfile(
            runtime_path=str(runtime),
            confine_tools=True,
            write_roots=(str(project),),
            file_roots=(str(project),),
            persistent_terminals=True,
            unix_sockets=sockets,
        ),
    )
    try:
        bridge.preflight()
        with bridge.create_driver() as driver:
            applied = json.loads(Path(driver.execute('echo "$SRT_SETTINGS"').stdout.strip()).read_text())
            for socket in sockets:
                assert str(Path(socket).resolve()) in applied["network"]["allowUnixSockets"]
            assert not driver._sandbox.outside
            assert driver._sandbox.file_roots == (project.resolve(),)
            terminal = TerminalId("dev")
            for idx, command in enumerate(["answer=42", "echo $answer"]):
                result = driver.submit_command(request_id=RequestId(str(idx)), terminal_id=terminal, command=command)
                assert result.exit_code == 0
            assert result.output.strip() == "42"
    finally:
        bridge.teardown()


def test_host_paths_are_absolute():
    with pytest.raises(ValueError, match="runtime_path"):
        SandboxProfile(runtime_path="srt")
    with pytest.raises(ValueError, match="unix_sockets"):
        SandboxProfile(unix_sockets=("app.sock",))


@pytest.mark.skipif(workstation.sys.platform != "darwin", reason="macOS starter folder rules")
@pytest.mark.parametrize("separate", [False, True])
def test_linked_project_metadata_is_explicit_and_requires_a_valid_backlink(tmp_path, separate):
    import subprocess

    repo, project = tmp_path / "repo", tmp_path / "linked"
    shared = (tmp_path / "metadata" if separate else repo / ".git").resolve()
    options = [f"--separate-git-dir={shared}"] if separate else []
    subprocess.run(["git", "init", "-q", *options, str(repo)], check=True)
    git = ["git", "-C", str(repo), "-c", "user.name=a", "-c", "user.email=a@b.c"]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "first"], check=True)
    subprocess.run([*git, "worktree", "add", "-q", str(project)], check=True)
    grant = str(shared / "objects" if separate else shared)

    def rules(enabled):
        profile = SandboxProfile(write_roots=(str(project),), git_worktrees=enabled)
        return workstation._starter_sandbox(tmp_path / "workspace", {}, profile=profile)["filesystem"]

    assert grant not in rules(False)["allowWrite"]
    configured = rules(True)
    assert grant in configured["allowWrite"]
    if separate:
        assert str(shared) not in configured["allowWrite"]
    own = shared / "worktrees/linked"
    for path in (shared / "config", shared / "hooks", own / "gitdir", own / "commondir", project / ".git"):
        assert str(path.resolve()) in configured["denyWrite"]
    (own / "gitdir").write_text(str(tmp_path / "other/.git"))
    assert grant not in rules(True)["allowWrite"]
    (project / ".git").write_bytes(b"\xff")
    assert grant not in rules(True)["allowWrite"]


@pytest.mark.skipif(workstation.sys.platform != "darwin", reason="macOS starter folder rules")
def test_only_current_session_settings_are_granted_under_narrow_roots(tmp_path, monkeypatch):
    cua, web, desk = (tmp_path / name for name in ("cua", "web", "desk"))
    monkeypatch.setattr(workstation, "_settings_folders", lambda _: [cua, web, desk])
    monkeypatch.setattr(workstation, "_web_session_paths", lambda *_: None)
    tmp = Path("/tmp").resolve()
    patterns = {str(tmp / "web-*"), str(tmp / "desk-*")}

    def rules(*paths):
        profile = SandboxProfile(confine_tools=True, write_roots=(), write_paths=paths)
        return workstation._starter_sandbox(tmp_path / "work", {workstation.SESSION_VAR: "example"}, profile=profile)[
            "filesystem"
        ]

    narrow = rules(str(tmp_path / ".memory.*"))
    assert str(web.resolve()) in narrow["allowWrite"] and str(desk.resolve()) in narrow["allowWrite"]
    assert str(cua.resolve()) not in narrow["allowWrite"]
    assert str(tmp) not in narrow["allowWrite"]
    for broad in ("/tmp", "/private/tmp/*", "/tmp/web-other", "/tmp/desk-sessions-123"):
        assert patterns <= set(rules(broad)["denyWrite"])


@pytest.mark.skipif(workstation.sys.platform != "darwin", reason="macOS starter folder rules")
def test_only_a_private_workspace_without_project_grants_can_initialize_git(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    work = tmp_path / "work"
    work.mkdir()
    profile = SandboxProfile(private_workspace=True, confine_tools=True)
    rules = workstation._starter_sandbox(work, {}, profile=profile)["filesystem"]
    assert rules["allowGitConfig"]
    assert str(Path("/tmp").resolve()) not in rules["allowWrite"]
    assert not workstation._starter_sandbox(work, {})["filesystem"]["allowGitConfig"]
    limited = SandboxProfile(private_workspace=True, write_roots=(str(tmp_path),))
    assert not workstation._starter_sandbox(work, {}, profile=limited)["filesystem"]["allowGitConfig"]
    (work / ".git").mkdir()
    assert not workstation._starter_sandbox(work, {}, profile=profile)["filesystem"]["allowGitConfig"]


def test_web_daemon_grants_exclude_other_sessions_and_symlink_destinations(tmp_path, monkeypatch):
    from web_cli import common

    monkeypatch.setattr(common, "load_settings", lambda _: common.given())
    own = common.Session("first", base=tmp_path)
    other = common.Session("second", base=tmp_path)
    monkeypatch.setattr(common, "Session", lambda *_: own)
    if os.name != "nt":
        own.state.symlink_to(tmp_path / "elsewhere")
    rules = {"filesystem": {"allowWrite": []}, "network": {}}
    workstation._web_session_paths(rules, "first")
    writable = set(rules["filesystem"]["allowWrite"])
    assert {str(own.state), str(own.socket), str(own.start_lock)} <= writable
    assert str(tmp_path / "elsewhere") not in writable
    assert str(other.state) not in writable and str(other.socket) not in writable
    assert str(own.base) not in writable
    assert rules["network"]["allowUnixSockets"] == [str(own.socket)]
