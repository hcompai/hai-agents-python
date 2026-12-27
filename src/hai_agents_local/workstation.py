"""Shell desktop bridge: the agent's shell runs here and drives this machine with the desk, cua, web and holotab CLIs."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from itertools import dropwhile, pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from hai_agents.client import credentials_path

from .bridge import LocalBridge, TokenSource
from .config import machine_allowlist, refuse_unread_settings, shell_sandbox
from .connections import Connection, connections_path, load_connections
from .desktop import DEFAULT_MAX_WIDTH, macos_grant_hint, missing_macos_input_permissions
from .mcporter import shell_tools
from .resolver import Resolver
from .runtime.install import install_pinned
from .sandbox import SandboxProfile
from .transport import Json, serialize_result

if TYPE_CHECKING:
    from cua_cli.config import Config
    from hai_drivers.code_sandbox.interface import CommandPolicy, ManagedCodeSandboxInterface

logger = logging.getLogger(__name__)

INSTALL_HINT = "A desktop with a shell requires extra deps. Install with: pip install 'hai-agents[shell]'"
SESSION_VAR = "HOLO_SESSION_ID"
"""The session `cua`, `web` and `desk` read their session settings and folders by."""
HOLOTAB_SESSION_VAR = "CUA_SESSION"
"""The session `holotab` keeps its screenshots by."""
COORDINATES = "0-1000"
COMMAND_REFUSED = "command_refused"
DESKTOP_BUSY = (
    "another agent is using this machine's mouse and keyboard: drive apps with `cua` in the background, "
    "or retry once that agent is done"
)
CLAIM_IDLE_S = 60.0
"""How long a session keeps the mouse and keyboard after its last command that moves them."""
SANDBOX_HINT = (
    "Anthropic's sandbox-runtime confines shell commands to the workspace. macOS downloads it on the first session; "
    "elsewhere: npm install -g --omit=optional @anthropic-ai/sandbox-runtime (needs Node 22.12 or later), "
    "then on Windows, once and as an administrator: srt windows-install"
)
# Standalone builds of sandbox-runtime, which need no Node: hai's publish_sandbox_runtime.sh makes and uploads them.
SRT_CDN = "https://assets.hcompanyprod.fr/sandbox-runtime"
SRT_VERSION = "0.0.82"
SRT_SHA256 = {
    "darwin-arm64": "51e9de47563827184a1b50d91edbd3077c2a8ac79ffe7e7d82b7c0efa9280dca",
    "darwin-x86_64": "09d1654458ffb79d7ffcfcf1c066257cd6a3d842afed923797f40aa8a2f4e75b",
}
SRT_HOME = Path.home() / ".hai" / "sandbox-runtime"
STARTER_ALLOWLIST = """\
# Commands the agent runs on this machine without asking, one prefix a line. Any other waits for your approval.
# `cua` sees and drives this screen: its clicks and keys do whatever you can do here, outside any sandbox.
cua
# `mcporter list` names the MCP servers in mcp.json, beside this file, and their tools: it reads, and changes nothing.
mcporter list
"""
STARTER_DOMAINS = [
    "github.com",
    "*.github.com",
    "*.githubusercontent.com",
    "*.github.io",
    "ghcr.io",
    "gitlab.com",
    "*.gitlab.com",
    "bitbucket.org",
    "pypi.org",
    "files.pythonhosted.org",
    "conda.anaconda.org",
    "repo.anaconda.com",
    "huggingface.co",
    "*.huggingface.co",
    "*.hf.co",
    "registry.npmjs.org",
    "registry.yarnpkg.com",
    "repo.yarnpkg.com",
    "nodejs.org",
    "crates.io",
    "*.crates.io",
    "static.rust-lang.org",
    "sh.rustup.rs",
    "proxy.golang.org",
    "sum.golang.org",
    "go.dev",
    "*.go.dev",
    "rubygems.org",
    "*.rubygems.org",
    "repo.maven.apache.org",
    "repo1.maven.org",
    "*.gradle.org",
    "packagist.org",
    "repo.packagist.org",
    "api.nuget.org",
    "formulae.brew.sh",
    "docker.io",
    "*.docker.io",
    "*.docker.com",
    "*.python.org",
    "docs.rs",
    "*.readthedocs.io",
    "developer.mozilla.org",
    "developer.apple.com",
    "learn.microsoft.com",
    "stackoverflow.com",
    "*.stackexchange.com",
    "*.wikipedia.org",
    "arxiv.org",
]
# Only macOS opens these: its sandbox alone reads the patterns that keep the projects in them from rewriting their own
# git and editor settings.
STARTER_WRITABLE = ["Downloads", "Desktop", "Documents"]
STARTER_SECRETS = [
    "~/.ssh",
    "~/.aws",
    "~/.azure",
    "~/.gnupg",
    "~/.netrc",
    "~/.kube",
    "~/.config/gcloud",
    "~/.config/gh",
    "~/.git-credentials",
    "~/.docker/config.json",
    "~/.npmrc",
    "~/.yarnrc",
    "~/.yarnrc.yml",
    "~/.pypirc",
    "~/.pip",
    "~/.config/pip",
    "~/.local/share/uv/credentials",
    "~/.config/pypoetry/auth.toml",
    "~/Library/Application Support/pypoetry/auth.toml",
    "~/.cache/huggingface/token",
    "~/.cache/huggingface/stored_tokens",
    "~/.huggingface/token",
    "~/.cargo/credentials",
    "~/.cargo/credentials.toml",
    "~/.gem/credentials",
    "~/.bundle/config",
    "~/.local/share/gem/credentials",
    "~/.m2/settings.xml",
    "~/.m2/settings-security.xml",
    "~/.gradle/gradle.properties",
    "~/.nuget/NuGet/NuGet.Config",
    "~/.config/NuGet/NuGet.Config",
    "~/.composer/auth.json",
    "~/.config/composer/auth.json",
    "~/.config/glab-cli",
    "~/.config/hub",
    "~/.codex",
    "~/.claude.json",
    "~/.cursor/mcp.json",
    "~/.mcporter",
    "~/Library/Application Support/Claude",
    "~/.bash_history",
    "~/.zsh_history",
    "~/Library/Keychains",
    "~/Library/Cookies",
    "~/Library/Application Support/Google/Chrome",
]
_SECRET_NAME = re.compile(r"API_?KEY|ACCESS_KEY|PRIVATE_KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL", re.IGNORECASE)
_SECRET_URL = re.compile(r"://[^/\s:@]+:[^/\s@]+@")
# Every folder a session keeps in the temporary one starts so, and no command writes any of them.
_OWN = "hai-"
# What `desk`, `web` and the `cua` daemon write in /tmp, as the user and outside the sandbox: a link planted there would
# have them write elsewhere.
_HOST_TEMP = ["screenshots", "desk.*", "desk-*", "web.*", "web-*", "cua-cli-*/*.*", "cua-cli-*-sessions"]
# Fits in a stop's join (manager.STOP_JOIN_TIMEOUT_S) beside the interrupted command's answer.
HELPER_TIMEOUT_S = 5.0
_ATTACHED = re.compile(r"^@@attach[ \t]+(.+?)[ \t]*$", re.MULTILINE)
_TYPED = {"execute": "command", "submit_command": "command", "send_execution_input": "data"}
"""The commands that hand the shell text to run, by the argument that holds it."""
_FOREGROUND = re.compile(r"\bmode=['\"]?foreground\b")
_ASSIGNMENT = re.compile(r"\w+=")
_NUMBER = re.compile(r"\d+(\.\d+)?[smhd]?")
_BACKTICKS = re.compile(r"`([^`]*)`")
_OPERATORS = ";&|()<>\n"
_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
_BEFORE_PROGRAM = frozenset(
    "! { if then elif else do while until env exec nohup time xargs sudo command nice timeout stdbuf caffeinate".split()
)
_READS_THE_SCREEN = frozenset({"screenshot", "settle", "zoom", "show", "windows", "pointer"})


def _workspace(session_id: str) -> Path:
    """The current folder; a new one under ~/hai when that is the home folder or above it."""
    here = Path.cwd().resolve()
    above = here == Path(here.anchor) or Path.home().resolve().is_relative_to(here)
    return _sessions() / session_id if above else here


def _sessions() -> Path:
    """Where each session that starts in the home folder, or above it, gets a workspace of its own."""
    return Path.home() / "hai"


class WorkstationBridge(LocalBridge["ManagedCodeSandboxInterface"]):
    """Serves shell-mode desktops with a shell in the workspace, running as the current user."""

    environment_kind = "workstation"
    environment = {"kind": "desktop", "mode": {"type": "shell"}}
    drives_desktop = True
    claims_desktop_on_input = True

    def __init__(
        self,
        environment_id: str | None = None,
        *,
        workspace: str | None = None,
        api_key: TokenSource,
        base_url: str | None = None,
        session_id: str | None = None,
        environment_variables: Mapping[str, str] | None = None,
        policy: str | None = None,
        sandbox: str | Literal[False] | None = None,
        require_approval: bool = False,
        allowed_commands: Sequence[str] = (),
        require_sandbox: bool = False,
        allowed_domains: Sequence[str] = (),
        writable_folders: Sequence[str] = (),
        only: Sequence[str] = (),
        connections: Sequence[Connection] | None = None,
        max_image_width: int | None = DEFAULT_MAX_WIDTH,
        sandbox_profile: SandboxProfile | None = None,
    ) -> None:
        """Build the bridge.

        The last five are the agent's, from its desktop's shell mode. What the machine sets itself wins: an
        allowlist passed here decides alone which commands wait, its own settings file what the sandbox lets
        through, and it serves no agent that requires a sandbox it turned off.

        Args:
            workspace: The folder the shell starts in and the file tools act in; defaults to the current one,
                and from the home folder or above it to ``~/hai/<session_id>``. With ``only``, always the latter.
            policy: This machine's allowlist file, one command prefix a line. With one, the shell runs the
                commands it covers and holds any other until the session's client approves it, whatever the agent
                asks. Without one, commands wait only for an agent that requires approval. A file that does not
                exist yet starts with ``cua`` allowed.
            sandbox: This machine's sandbox-runtime settings file; defaults to ``sandbox.json`` beside the stored
                credentials. Every command runs under ``srt`` by its rules: it writes in the workspace and reaches
                the ``cua`` daemon, which this bridge starts outside the sandbox. Where that file does not exist,
                the rules are the built-in ones: code hosts, package registries and docs sites reachable, on macOS
                Downloads, Desktop, Documents, the temporary folders and local ports open, git config writable in a
                workspace of the session's own, the usual credential files unreadable, the environment's tokens
                unset. ``False`` runs commands unconfined. A Mac without ``srt`` downloads it under ``~/.hai`` on its
                first session. Where there is none and none to download, the default sandbox gives way with a
                warning and commands run unconfined; one asked for here, by the agent or by a settings file of the
                machine's own fails the session.
            require_approval: Hold commands for approval by the allowlist beside the stored credentials, which
                ``always allow`` adds to.
            allowed_commands: Prefixes that run without approval besides that file's.
            require_sandbox: Serve no session whose commands would run unconfined.
            allowed_domains: Hosts the built-in rules let commands reach besides their own.
            writable_folders: Folders the built-in rules let commands write besides their own.
            only: Programs the shell runs, refusing every other command with no approval to wait for; the
                allowlists and the sandbox then do not apply, and the bridge leaves the screen to other agents.
            connections: The MCP servers the shell reaches with ``mcporter``; defaults to ``mcp.json`` beside the
                stored credentials, and to none with ``only``. An app with its own servers passes ``[]``.
            max_image_width: The widest screenshot `cua`, `web` and `desk` attach. Defaults to 1920. Pass None to keep each CLI's default.
            sandbox_profile: Machine-owned path rules added to the existing sandbox. Requires confinement,
                including where the default sandbox would otherwise be unavailable.

        File tools stay within the workspace unless the host explicitly grants file roots.
        """
        super().__init__(environment_id, api_key=api_key, base_url=base_url, session_id=session_id)
        self.only = tuple(only)
        if sandbox_profile is not None and (sandbox is False or self.only):
            raise ValueError("sandbox_profile requires the workstation sandbox, without only= or sandbox=False")
        self.sandbox_profile = sandbox_profile
        self.drives_desktop = not self.only
        if self.only:
            # `web` reaches Chrome over its debugging socket, outside any sandbox and without the screen.
            sandbox, require_sandbox = False, False
        if self.only:
            self.workspace = _sessions() / self.session_id
        elif workspace:
            self.workspace = Path(workspace).expanduser().absolute()
        else:
            self.workspace = _workspace(self.session_id)
        self.environment_variables = dict(environment_variables or {})
        self.max_image_width = max_image_width
        refuse_unread_settings()
        self.policy = policy
        self.allowed_commands: list[str] = []
        if require_approval and not policy:
            self.policy, self.allowed_commands = machine_allowlist(), list(allowed_commands)
        self.sandbox = None if sandbox is False else sandbox or shell_sandbox()
        self.require_sandbox = require_sandbox or sandbox_profile is not None
        self._sandbox_asked = bool(sandbox or self.require_sandbox)
        self.allowed_domains, self.writable_folders = list(allowed_domains), list(writable_folders)
        self._starter: tempfile.TemporaryDirectory[str] | None = None
        self._tools: tempfile.TemporaryDirectory[str] | None = None
        self._shots: tempfile.TemporaryDirectory[str] | None = None
        self._mcporter: tempfile.TemporaryDirectory[str] | None = None
        self._resolver: Resolver | None = None
        self._srt: str | None = None
        self._grants_checked = False
        self._helpers: _Helpers | None = None
        self.connections = list(connections) if connections is not None else [] if self.only else load_connections()
        """This machine's MCP servers, served to the shell and named in the session request."""

    def preflight(self) -> None:
        _keep_off_path(self.workspace, ["srt"] if self.sandbox else [])
        # Before `srt` downloads, so that a session this refuses does not wait for it first.
        _refuse_what_runs_the_session(self.workspace, [])
        self._sandbox_runtime()
        if (
            sys.platform == "darwin"
            and not self.only
            and not self._grants_checked
            and not (self.sandbox_profile and self.sandbox_profile.confine_tools)
        ):
            missing = missing_macos_input_permissions(prompt=True, install_hint=INSTALL_HINT)
            self._grants_checked = True
            if missing:
                logger.warning(
                    "macOS blocks `cua` from seeing and driving this screen; shell commands still run. %s",
                    macos_grant_hint(missing),
                )

    def create_driver(self) -> ManagedCodeSandboxInterface:
        try:
            from hai_drivers.code_sandbox.local.driver import LocalCodeSandbox
            from hai_drivers.code_sandbox.server.engine import bash
        except ImportError as exc:
            raise ImportError(INSTALL_HINT) from exc
        _keep_off_path(self.workspace, ["srt"] if self.sandbox else [])
        path = os.environ.get("PATH", os.defpath)
        desk = shutil.which("desk", path=os.pathsep.join([sysconfig.get_path("scripts"), path]))
        if desk is None:
            raise ImportError(INSTALL_HINT)
        beside = os.pathsep.join([os.path.dirname(desk), path])
        cua, web, rg, holotab = (shutil.which(cli, path=beside) for cli in ("cua", "web", "rg", "holotab"))
        # A file on Windows only: the bash beside `git`, which is looked up there in the current folder first.
        shell = [bash()] if os.path.dirname(bash()) else []
        programs = [desk, cua, web, holotab, *shell]
        _refuse_what_runs_the_session(self.workspace, shell)
        tools = self._shell_programs(desk=desk, cua=cua, web=web, rg=rg, holotab=holotab)
        logger.info("workstation workspace: %s", self.workspace)
        environment = {
            # The agent has no terminal: an editor or a pager would wait for it until the command times out.
            "GIT_EDITOR": "true",
            "GIT_SEQUENCE_EDITOR": "true",
            "GIT_PAGER": "cat",
            "PAGER": "cat",
            **self.environment_variables,
            SESSION_VAR: self.session_id,
            HOLOTAB_SESSION_VAR: self.session_id,
            "PATH": os.pathsep.join([str(tools), path]),
        }
        self.configure_environment(environment)
        host = {**os.environ, **environment}
        profile = self.sandbox_profile
        confined_tools = profile is not None and profile.confine_tools
        # Confined tools need to write this session's images. The starter denies hai-* in the temp folder.
        prefix = "session-shots-" if confined_tools else f"{_OWN}shots-"
        self._shots = tempfile.TemporaryDirectory(prefix=prefix, dir=_private_temp(self.workspace))
        shots = Path(self._shots.name).resolve()
        _write_cli_settings({"cua": cua, "web": web, "desk": desk}, host, self.max_image_width, shots)
        # Its real path, read before any command runs: teardown runs it unconfined.
        ends = os.path.realpath(cua) if cua and (not self.only or "cua" in self.only) else None
        scratch, holotab_shots = _cua(host).state(), _holotab_shots(host)
        self._helpers = _Helpers(ends, host, [scratch, *_settings_folders(host)], [holotab_shots])
        resolver = self._serve_connections(environment)
        policy: CommandPolicy | None = None
        allowed: Path | None = None
        sandbox = None
        if self.only:
            policy = _Only(self.only)
            logger.info("the shell runs only %s", ", ".join(self.only))
        elif self.policy:
            from hai_drivers.code_sandbox.local.allowlist import Allowlist

            allowed = Path(self.policy).expanduser()
            _refuse_a_guard_in(self.workspace, allowed)
            _starting_with(allowed, STARTER_ALLOWLIST)
            policy = Allowlist(allowed, also=self.allowed_commands)
            logger.info("commands outside %s wait for approval", allowed)
        srt = self._sandbox_runtime()
        if resolver and not srt:
            raise RuntimeError(
                f"MCP servers need the sandbox, so their keys stay out of the agent's shell. {SANDBOX_HINT}"
            )
        if srt:
            from hai_drivers.code_sandbox.local.sandbox_runtime import SandboxRuntime, launch

            settings, config = Path(self.sandbox).expanduser(), credentials_path().parent
            running = _what_runs_the_session([*programs, *launch(srt)])
            worked_on = [path for path in running if _holds(self.workspace, path) or _holds(path, self.workspace)]
            if worked_on:
                logger.warning("%s holds code that runs outside the sandbox; commands can change it", self.workspace)
            protected = [
                config,
                tools,
                _machine_settings(),
                *filter(Path.exists, [SRT_HOME]),
                *([allowed] if allowed else []),
                *(path for path in running if path not in worked_on),
            ]
            for guard in protected:
                _refuse_a_guard_in(self.workspace, guard)
            projects = profile._working_directories() if profile else ()
            options: dict[str, Any] = {}
            if confined_tools:
                # The host starts and authorizes its own daemons. No preflight or shell command may start one outside.
                options["writable"] = [scratch, shots]
            else:
                options.update(_host_cua(environment))
                options["outside"] = [
                    *options.get("outside", []),
                    "web",
                    "desk",
                    *_desk_aliases(),
                    *(["holotab"] if holotab else []),
                ]
            if profile:
                if profile.unix_sockets and sys.platform != "darwin":
                    raise ValueError("per-path Unix socket grants require macOS")
                options.update(
                    working_directories=projects,
                    file_roots=profile.file_roots,
                    persistent_terminals=profile.persistent_terminals,
                    sockets=[*options.get("sockets", []), *profile.unix_sockets],
                )
            asked = [
                f"{does} {', '.join(what)}"
                for does, what in (("reach", self.allowed_domains), ("write", self.writable_folders))
                if what
            ]
            if settings.exists():
                rules = f"the rules in {settings}"
                rules += f", which decide alone: the agent's asks to {' and '.join(asked)} are not added" * bool(asked)
                if resolver or self.sandbox_profile is not None:
                    if resolver:
                        rules += f", and reach this machine's MCP servers at {resolver.host}"
                    _refuse_a_guard_in(self.workspace, settings)
                    owned = json.loads(settings.read_text(encoding="utf-8"))
                    configured = (
                        _with_resolver(owned, resolver, passed=self.environment_variables) if resolver else owned
                    )
                    settings = self._starter_settings(
                        config,
                        self.sandbox_profile.apply(configured) if self.sandbox_profile is not None else configured,
                    )
            else:
                rules = "the built-in rules" + f", and may {' and '.join(asked)} as the agent asks" * bool(asked)
                rules += f"; a {settings} replaces them"
                built_in = _starter_sandbox(self.workspace, environment, self.allowed_domains, profile)
                settings = self._starter_settings(
                    config,
                    (
                        _with_resolver(
                            built_in,
                            resolver,
                            passed=self.environment_variables,
                        )
                        if resolver
                        else built_in
                    ),
                )
                if self.sandbox_profile is None or self.sandbox_profile.write_roots is None:
                    options["writable"] = [*options.get("writable", []), *map(Path, self.writable_folders)]
            _refuse_a_guard_in(self.workspace, settings)
            sandbox = SandboxRuntime(settings, protected=protected, program=srt, **options)
            # A warning, so that it shows where nothing sets logging up: `holo`, `holo mcp`, a script.
            logger.warning("shell commands are confined to %s by %s", self.workspace, rules)
        elif self.sandbox:
            logger.warning("shell commands run unconfined, as you. %s", SANDBOX_HINT)
        elif not self.only:
            logger.warning("commands run unconfined, as you: no sandbox is on")
        driver = LocalCodeSandbox(
            str(self.workspace),
            environment_variables=environment,
            policy=policy,
            sandbox=sandbox,
            folders=[scratch, shots, holotab_shots],
        )
        try:
            return self.wrap_driver(driver)
        except BaseException:
            driver.close()
            raise

    def configure_environment(self, environment: dict[str, str]) -> None:
        """Configure this session's shell before helper setup and confinement.

        Override in a trusted host application to add shims or settings. The SDK still
        owns program checks, sandbox construction, helper startup and teardown.
        """

    def wrap_driver(self, driver: ManagedCodeSandboxInterface) -> ManagedCodeSandboxInterface:
        """Wrap the prepared driver, for example to gate commands. The wrapper must
        forward lifecycle methods, including ``close``, to the supplied driver.
        """
        return driver

    def teardown(self) -> None:
        helpers, self._helpers = self._helpers, None
        try:
            if helpers is not None:
                helpers.stop()
        finally:
            self._stop_connections()
            for folder in (self._tools, self._starter, self._shots):
                if folder is not None:
                    folder.cleanup()
            self._tools = self._starter = self._shots = None
        if self.workspace == Path.home() / "hai" / self.session_id and any(self.workspace.glob("*")):
            # A warning, so that it shows where nothing sets logging up: `holo`, `holo mcp`, a script.
            logger.warning("the agent's files stay in %s", self.workspace)

    def _serve_connections(self, environment: dict[str, str]) -> Resolver | None:
        """Serve this machine's MCP servers to the shell's `mcporter`; None where it has none."""
        if not self.connections:
            return None
        self._resolver = Resolver(self.connections)
        self._resolver.start()
        folder = _private_temp(self.workspace)
        self._mcporter = tempfile.TemporaryDirectory(prefix=f"{_OWN}mcp-", dir=folder)
        variables, tools = shell_tools(Path(self._mcporter.name), self._resolver)
        environment.update(variables)
        environment["PATH"] = os.pathsep.join([str(tools), environment["PATH"]])
        return self._resolver

    def _stop_connections(self) -> None:
        resolver, self._resolver = self._resolver, None
        if resolver is not None:
            resolver.stop()
        folder, self._mcporter = self._mcporter, None
        if folder is not None:
            folder.cleanup()

    def _shell_programs(self, desk: str, **programs: str | None) -> Path:
        """The folder of what this session adds to the shell's PATH: `desk`, its aliases, and the found `programs`."""
        self._tools = tempfile.TemporaryDirectory(prefix=f"{_OWN}bin-", dir=_private_temp(self.workspace))
        folder = Path(self._tools.name).resolve()
        for name, program in {"desk": desk, **programs}.items():
            if program is None:
                continue
            link = folder / (name + Path(program).suffix)
            if sys.platform == "win32":
                # A link needs a privilege there; a console script is a launcher that runs from any folder.
                shutil.copy2(program, link)
            else:
                link.symlink_to(program)
        # Copies: `desk` reads its command from its file's name, and the sandbox runs a program outside by the file a
        # link leads to.
        for alias in _desk_aliases():
            shutil.copy2(desk, folder / (alias + Path(desk).suffix))
        return folder

    def _starter_settings(self, config: Path, rules: Mapping[str, Any]) -> Path:
        self._starter = tempfile.TemporaryDirectory(prefix=f"{_OWN}sandbox-", dir=_private_temp(self.workspace))
        settings = Path(self._starter.name) / "sandbox.json"
        settings.write_text(json.dumps(rules), encoding="utf-8")
        return settings

    def _sandbox_runtime(self) -> str | None:
        """This machine's `srt`; None where commands run unconfined."""
        if not self.sandbox:
            if self.require_sandbox:
                raise RuntimeError("The agent requires the sandbox, and this session turns it off.")
            return None
        try:
            if self._srt is None:
                path = self.sandbox_profile.runtime_path if self.sandbox_profile else None
                self._srt = _sandbox_runtime(self.workspace, path) if path else _sandbox_runtime(self.workspace)
            return self._srt
        except RuntimeError:
            if self._sandbox_asked or Path(self.sandbox).expanduser().exists():
                raise
            return None

    async def interrupt_driver(self) -> None:
        # This bridge creates one sandbox per run; close owns only that run's children.
        if self._driver is not None:
            await asyncio.to_thread(self._driver.close)

    def driver_interface(self) -> type:
        from hai_drivers.code_sandbox.interface import ManagedCodeSandboxInterface

        return ManagedCodeSandboxInterface

    def _dispatch(self, name: str, args: dict[str, Any]) -> tuple[Json, str | None]:
        if self.only and name == "approve_command":
            return None, f"this machine approves no command: it runs only {_named(self.only)}"
        if self.only and name == "execute" and (refused := _Only(self.only).refusal(args.get("command", ""))):
            return _cannot_run(refused)
        moves = self._moves_input(name, args)
        if moves and not self._desktop.try_acquire():
            logger.info("refused a command that moves the mouse and keyboard: another process drives them")
            return _cannot_run(DESKTOP_BUSY) if name == "execute" else (None, DESKTOP_BUSY)
        try:
            result, error = super()._dispatch(name, args)
        finally:
            if moves:
                self._desktop.release_after(CLAIM_IDLE_S)
        if (helpers := self._helpers) is not None:
            helpers.saw(result)
        return result, error

    def _moves_input(self, name: str, args: Mapping[str, Any]) -> bool:
        """Whether the shell text the command hands over may move this machine's real mouse or keyboard."""
        if not self.drives_desktop or name not in _TYPED:
            return False
        # Read the current mode from the same settings files as this session's CLI.
        helpers = self._helpers
        env = helpers.environment if helpers is not None else {**os.environ, SESSION_VAR: self.session_id}
        return _moves_input(str(args.get(_TYPED[name]) or ""), self._desk_actions, _cua(env).delivery == "foreground")

    @functools.cached_property
    def _desk_actions(self) -> frozenset[str]:
        """The `desk` commands that move the mouse or keyboard, each also on the shell's PATH by its own name."""
        return frozenset(_desk_aliases()) - _READS_THE_SCREEN

    def _is_expected(self, exc: Exception) -> bool:
        from hai_drivers.code_sandbox.interface import CodeSandboxRequestError
        from hai_drivers.common.exceptions import CommandApprovalRequired

        refused = isinstance(exc, CodeSandboxRequestError) and exc.code == COMMAND_REFUSED
        return refused or isinstance(exc, CommandApprovalRequired)


class _Only:
    """Runs a command made only of calls to ``programs``, and refuses any other."""

    def __init__(self, programs: Sequence[str]) -> None:
        self.programs = frozenset(programs)

    def refusal(self, command: str) -> str | None:
        from hai_drivers.code_sandbox.local.allowlist import only_runs

        if only_runs(command, self.programs):
            return None
        return f"this machine runs only {_named(self.programs)} for this agent, each called by its bare name"

    def hold(self, command: str) -> str | None:
        from hai_drivers.code_sandbox.interface import CodeSandboxRequestError

        if refused := self.refusal(command):
            raise CodeSandboxRequestError(COMMAND_REFUSED, {"message": refused})
        return None


def _named(programs: Iterable[str]) -> str:
    return " and ".join(f"`{program}`" for program in sorted(programs))


def _cannot_run(message: str) -> tuple[Json, str | None]:
    from hai_drivers.code_sandbox.interface import ShellResult

    # Exit 126 as a shell answers a program it cannot run: an error would end the session's startup probe.
    return serialize_result(ShellResult(stderr=message, exit_code=126, execution_time=0.0)), None


def _moves_input(command: str, desk: Collection[str], foreground: bool) -> bool:
    """Whether `command` calls one of the `desk` commands in `desk`, alone or after `desk`, or `cua` in front."""
    foreground = foreground or bool(_FOREGROUND.search(command))
    for words in _calls(command):
        program = Path(words[0]).name.removesuffix(".exe")
        if program == "desk":
            program = words[1] if len(words) > 1 else ""
        if program in desk or (program == "cua" and (foreground or "--foreground" in words[1:])):
            return True
    return False


def _calls(command: str) -> Iterator[list[str]]:
    """Each simple command `command` runs, as its words from the program on, reading into `$(...)`, eval and sh -c."""
    command = _BACKTICKS.sub(r"$(\1)", _without_heredocs(command))
    lexer = shlex.shlex(command, posix=True, punctuation_chars=_OPERATORS)
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t", True, ""
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = command.split()
    words: list[str] = []
    redirected = False
    for token in [*tokens, "\n"]:
        if redirected:
            redirected = False
        elif not token or token.strip(_OPERATORS):
            words.append(token)
            if "$(" in token and token != command:
                yield from _calls(token)
        elif "<" in token or ">" in token:
            redirected = True
        else:
            if call := _program(words):
                yield call
                program = Path(call[0]).name
                flag = next((i for i, word in enumerate(call[1:-1], 1) if re.fullmatch(r"-\w*c", word)), None)
                if program in _SHELLS and flag is not None:
                    yield from _calls(call[flag + 1])
                elif program == "eval":
                    yield from _calls(" ".join(call[1:]))
            words = []


def _program(words: list[str]) -> list[str]:
    """`words` from the program on, past the keywords, assignments and wrappers that run it."""
    call = list(dropwhile(_before_program, words))
    if any(word == "command" and option in ("-v", "-V") for word, option in pairwise(words[: len(words) - len(call)])):
        return []
    return call


def _before_program(word: str) -> bool:
    return (
        Path(word).name in _BEFORE_PROGRAM
        or word.startswith("-")
        or bool(_ASSIGNMENT.match(word) or _NUMBER.fullmatch(word))
    )


def _without_heredocs(command: str) -> str:
    """`command` without the bodies of its here-documents, which are data and not commands."""
    kept: list[str] = []
    ends: list[str] = []
    for line in command.split("\n"):
        if ends:
            if line.strip() == ends[0]:
                ends.pop(0)
            continue
        kept.append(line)
        ends = _heredoc_ends(line)
    return "\n".join(kept)


def _heredoc_ends(line: str) -> list[str]:
    """The delimiters of the here-documents `line` opens outside its quotes and comments."""
    lexer = shlex.shlex(line, posix=False, punctuation_chars=_OPERATORS)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return []
    return [word.removeprefix("-").strip("'\"") for operator, word in pairwise(tokens) if operator == "<<"]


def _refuse_what_runs_the_session(workspace: Path, programs: Sequence[str]) -> None:
    """A workspace holds neither the sandbox nor the shell commands run in: a command there could rewrite them."""
    for program in programs:
        if _holds(workspace, Path(program)):
            raise ValueError(
                f"{program} runs this session and is inside the workspace {workspace}, where the agent writes: "
                "work in a folder that does not hold it"
            )


def _what_runs_the_session(programs: Sequence[str | None]) -> list[Path]:
    """This Python, what it imports from and `programs`, by every name they go by."""
    # An empty or relative entry imports from the current folder.
    imported = [os.path.abspath(entry) for entry in sys.path if os.path.exists(entry or os.curdir)]
    paths = [
        Path(path)
        for path in filter(None, [sys.prefix, sys.base_prefix, os.path.dirname(__file__), *imported, *programs])
    ]
    return list(dict.fromkeys([*paths, *(path.resolve() for path in paths)]))


def _refuse_a_guard_in(workspace: Path, guard: Path) -> None:
    if _holds(workspace, guard):
        raise ValueError(f"{guard} is inside the workspace, where the agent writes: work in another folder")


def _keep_off_path(workspace: Path, needed: Sequence[str]) -> None:
    """Take off this process's PATH each folder that is relative or in the workspace: the agent could write there."""
    folders = os.environ.get("PATH", os.defpath).split(os.pathsep)
    kept = [folder for folder in folders if os.path.isabs(folder) and not _holds(workspace, Path(folder))]
    if not kept:
        # An empty PATH is the current folder, which is the workspace.
        raise ValueError(f"PATH holds only folders the agent could write: {os.pathsep.join(folders)!r}")
    for program in needed:
        found = shutil.which(program)
        if found and found != shutil.which(program, path=os.pathsep.join(kept)):
            raise ValueError(
                f"{found} runs this session and is in a folder the agent could write: install it outside the "
                "workspace, or take its folder off PATH"
            )
    if kept != folders:
        os.environ["PATH"] = os.pathsep.join(kept)
    if named := [folder for folder in folders if folder and folder not in kept]:
        # A warning, so that it shows where nothing sets logging up: `holo`, `holo mcp`, a script.
        logger.warning("programs are no longer looked up in %s, where the agent could write one", ", ".join(named))


def _holds(folder: Path, path: Path) -> bool:
    """Whether `path`, or the file it links to, is in `folder`, under any name the disk opens that folder by."""
    names = {folder.absolute(), folder.resolve()}
    ends = {path.absolute(), path.resolve()}
    on_the_way = {place for end in ends for place in (end, *end.parents)}
    there = os.path.exists(folder)
    return any(
        place in names or (there and os.path.exists(place) and os.path.samefile(place, folder)) for place in on_the_way
    )


def _starting_with(rules: Path, starter: str) -> None:
    """Write the machine's rules file with `starter` when it does not exist yet."""
    if not rules.exists():
        rules.parent.mkdir(parents=True, exist_ok=True)
        rules.write_text(starter, encoding="utf-8")
        logger.info("wrote starter rules: %s", rules)


def _sandbox_runtime(workspace: Path, runtime_path: str | None = None) -> str:
    """This machine's `srt`: its own on PATH, else the pinned build, downloaded on its first use."""
    srt = runtime_path or shutil.which("srt") or _pinned_sandbox_runtime()
    if srt is None:
        raise RuntimeError(f"The sandbox this session requires is not installed. {SANDBOX_HINT}")
    try:
        from hai_drivers.code_sandbox.local.sandbox_runtime import launch
    except ImportError as exc:
        raise ImportError(INSTALL_HINT) from exc
    command = launch(srt)
    _refuse_what_runs_the_session(workspace, command)
    started = subprocess.run([*command, "--version"], capture_output=True, text=True)
    if started.returncode:
        raise RuntimeError(f"{srt} did not start: {started.stderr.strip()[-300:]} {SANDBOX_HINT}")
    return str(srt)


def _pinned_sandbox_runtime() -> Path | None:
    return install_pinned(
        "srt", SRT_HOME / SRT_VERSION, SRT_SHA256, lambda platform: f"{SRT_CDN}/{SRT_VERSION}/srt-{platform}.zip"
    )


def _private_temp(workspace: Path) -> Path | None:
    """Where a session's own temporary files go: the system's folder, else under ``~/.hai/tmp``.

    A folder, as Windows opens a temporary file a second time for nobody while it is open. Not beside the stored
    credentials: that tree is deny-read, and ``mcporter`` must read its own config from here."""
    if not _holds(workspace, Path(tempfile.gettempdir())):
        return None
    folder = Path.home() / ".hai" / "tmp"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return folder


def _with_resolver(
    rules: Mapping[str, Any],
    resolver: Resolver,
    *,
    passed: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """`rules` that also let commands reach `resolver`, and never read the keys of the servers it serves.

    Always applies the built-in secret-env scrub, even when the user owns ``sandbox.json``.
    """
    passed = dict(passed or ())
    network, filesystem = dict(rules.get("network") or {}), dict(rules.get("filesystem") or {})
    credentials = dict(rules.get("credentials") or {})
    network["allowedDomains"] = [*network.get("allowedDomains", []), resolver.host]
    denied = [str(connections_path()), str(credentials_path())]
    filesystem["denyRead"] = [*filesystem.get("denyRead", []), *denied]
    keys = sorted({name for connection in resolver.connections.values() for name in connection.variables})
    tokens = sorted(
        name
        for name, value in os.environ.items()
        if name not in passed and (_SECRET_NAME.search(name) or _SECRET_URL.search(value))
    )
    scrub = [*({"name": name, "mode": "deny"} for name in dict.fromkeys([*keys, *tokens]))]
    credentials["envVars"] = [*credentials.get("envVars", []), *scrub]
    return {**rules, "network": network, "filesystem": filesystem, "credentials": credentials}


def _starter_sandbox(
    workspace: Path, passed: Mapping[str, str], domains: Sequence[str] = (), profile: SandboxProfile | None = None
) -> dict[str, object]:
    """Sandbox-runtime settings for a machine with none of its own; `passed` are the variables the host gives the agent."""
    secrets = [*STARTER_SECRETS, str(credentials_path().parent)]
    tokens = sorted(
        name
        for name, value in os.environ.items()
        if name not in passed and (_SECRET_NAME.search(name) or _SECRET_URL.search(value))
    )
    network: dict[str, object] = {"allowedDomains": [*STARTER_DOMAINS, *domains], "deniedDomains": []}
    filesystem: dict[str, object] = {
        "denyRead": secrets,
        "allowWrite": [],
        "denyWrite": [],
        # Git runs what a repository's settings say, as the user: only a workspace of the session's own holds none of
        # their repositories.
        "allowGitConfig": _holds(_sessions(), workspace),
    }
    rules: dict[str, object] = {
        "network": network,
        "filesystem": filesystem,
        "credentials": {"envVars": [{"name": name, "mode": "deny"} for name in tokens]},
    }
    metadata: list[str] = []
    if sys.platform == "darwin":
        projects = profile._working_directories() if profile else ()
        writable, denied, metadata = _macos_folders(
            workspace, passed, projects, git_worktrees=bool(profile and profile.git_worktrees)
        )
        if profile and profile.private_workspace and profile.write_roots is None:
            # Treat a dedicated host workspace like ~/hai/<session>. Never grant this to a checkout.
            root = workspace.resolve()
            if not any((folder / ".git").exists() for folder in (root, *root.parents)):
                filesystem["allowGitConfig"] = True
        if profile and profile.confine_tools:
            # Host-managed CLIs only need their session paths and the driver's private scratch.
            shared = {str(Path("/tmp").resolve()), str(Path(tempfile.gettempdir()).resolve())}
            writable = [path for path in writable if path not in shared]
        filesystem["allowWrite"], filesystem["denyWrite"] = writable, denied
        # `pgrep` lists processes through sysmond.
        network.update(allowLocalBinding=True, allowMachLookup=["com.apple.sysmond"])
        rules.update(allowPty=True, enableWeakerNetworkIsolation=True)
    configured: dict[str, Any] = profile.apply(rules) if profile else rules
    if sys.platform == "darwin" and profile and profile.confine_tools:
        _confined_session_settings(configured, workspace, passed)
    # Resolve each worktree only once. Reuse exactly the metadata paths we protected above.
    if metadata:
        configured["filesystem"]["allowWrite"].extend(metadata)
    return configured


def _confined_session_settings(rules: dict[str, Any], workspace: Path, passed: Mapping[str, str]) -> None:
    """Confined web and desk update their own session settings, never the host CUA daemon's.

    The default deny patterns cover *every* session. Only replace them when /tmp stays closed
    and no earlier write grant touches either CLI's state. Keep machine-owned settings intact.
    """
    filesystem = rules["filesystem"]
    if not passed.get(SESSION_VAR):
        return
    tmp = Path("/tmp").resolve()
    patterns = {str(tmp / "web-*"), str(tmp / "desk-*")}
    for path in [workspace, *map(Path, filesystem["allowWrite"])]:
        if not path.is_absolute():
            return
        # An atomic-save pattern in an app folder is fine. A pattern that could cover /tmp is not.
        fixed = path.parts
        for index, part in enumerate(path.parts):
            if any(ch in part for ch in "*?["):
                fixed = fixed[:index]
                break
        resolved = Path(*fixed).resolve()
        if tmp.is_relative_to(resolved) or any(
            ancestor.match(pattern) for ancestor in (resolved, *resolved.parents) for pattern in patterns
        ):
            return
    # Remove only the starter's two entries. A duplicate supplied by the host is still a denial.
    _, web, desk = _settings_folders(passed)
    for pattern in patterns:
        filesystem["denyWrite"].remove(pattern)
    filesystem["allowWrite"].extend((str(web.resolve()), str(desk.resolve())))
    _web_session_paths(rules, passed[SESSION_VAR])


def _web_session_paths(rules: dict[str, Any], session_id: str) -> None:
    """Only the named browser session can create its daemon socket and save state under the shared CLI folder."""
    from web_cli.common import Session, load_settings

    session = Session(session_id, load_settings(session_id))
    if not session.named:
        return
    sockets = rules["network"].setdefault("allowUnixSockets", [])
    writable = rules["filesystem"]["allowWrite"]
    base = session.base.resolve()
    files = (
        session.start_lock,
        session.tabs,
        session.chrome_log,
        base / f"web-{session.own}.chrome.lock",
        session.socket,
        session.state,
        session.daemon_log,
    )
    # Names belong to this run. Never expand an existing symlink to a file outside the CLI directory.
    sockets.append(str(base / session.socket.name))
    writable.extend(str(base / path.name) for path in files)
    writable.append(str(base / f".{session.state.name}.*"))


def _macos_folders(
    workspace: Path,
    passed: Mapping[str, str],
    projects: Sequence[Path] = (),
    *,
    git_worktrees: bool = False,
) -> tuple[list[str], list[str], list[str]]:
    """The folders the built-in rules let commands write on macOS, and the parts of them they keep shut."""
    home, tmp, temp = Path.home(), Path("/tmp").resolve(), Path(tempfile.gettempdir()).resolve()
    folders = [(home / name).resolve() for name in STARTER_WRITABLE if (home / name).is_dir()]
    shut = [str(temp / f"{_OWN}*"), *(str(tmp / name) for name in _HOST_TEMP)]
    # A path, unlike a pattern, also keeps the folders on the way to it from being moved aside: here the cua daemon's.
    shut.append(str(_cua({**os.environ, **passed}).log_path.resolve()))
    workspace = workspace.resolve()
    places, opened, metadata = [workspace], [], []
    for project in dict.fromkeys([workspace, *projects]):
        if (project == workspace or git_worktrees) and (linked := _linked_worktree(project)):
            # Git keeps a linked worktree's index, refs and objects with the repository's own.
            root, shared, own = linked
            grants = metadata if git_worktrees and project in projects else opened
            shut += [str(root / ".git"), *_git_rules(shared)]
            if shared.name == ".git":
                grants.append(str(shared))
                if shared.parent not in places and shared.parent not in workspace.parents:
                    places.append(shared.parent)
            else:
                # A bare or separate Git directory can have any name. Keep unrelated files there closed.
                grants.append(str(own))
                for name in ("objects", "refs", "logs", "reftable", "packed-refs", "packed-refs.lock"):
                    if not (shared / name).is_symlink():
                        grants.append(str(shared / name))
        if project in projects and (project / ".git").is_dir() and not (project / ".git").is_symlink():
            shut += _git_rules(project / ".git")
            if project not in places:
                places.append(project)
    if projects:
        shut += [str(workspace / "**/.vscode"), str(workspace / "**/.idea")]
        if not (workspace / ".git").is_dir():
            shut.append(str(workspace / "**/.git"))
        else:
            shut += _git_rules(workspace / ".git")
    for folder in dict.fromkeys([*folders, *projects]):
        # Editors run what a project's settings say, as the user.
        shut += [str(folder / "**/.vscode"), str(folder / "**/.idea"), *_git_settings(folder, places)]
    return [*map(str, folders), str(tmp), str(temp), *opened], shut, list(dict.fromkeys(metadata))


def _linked_worktree(workspace: Path) -> tuple[Path, Path, Path] | None:
    """Return the root, common Git directory and per-worktree metadata directory of a linked worktree."""
    root = next((place for place in (workspace, *workspace.parents) if (place / ".git").exists()), None)
    if root is None:
        return None
    try:
        pointer = root / ".git"
        if pointer.is_symlink() or not pointer.is_file():
            return None
        text = pointer.read_text().strip()
        if not text.startswith("gitdir: "):
            return None
        own = (root / text.removeprefix("gitdir: ")).resolve()
        # These are literal grants, never sandbox patterns.
        if own.parent.name != "worktrees" or any(char in str(own) for char in "*?["):
            return None
        if (own / "gitdir").is_symlink() or (own / "commondir").is_symlink():
            return None
        shared = (own / (own / "commondir").read_text().strip()).resolve()
        if own.parent.parent != shared:
            return None
        if not (shared / "HEAD").is_file() or not (shared / "objects").is_dir():
            return None
        # A project-controlled pointer alone must never open an unrelated repository for writes.
        if (own / (own / "gitdir").read_text().strip()).resolve() != pointer:
            return None
        return root, shared, own
    except (OSError, UnicodeError, ValueError, RuntimeError):
        return None


def _git_rules(git: Path) -> list[str]:
    """What in a `.git`, its submodules' included, makes git run commands as the user or sends worktrees elsewhere."""
    worktrees = sorted(path for path in (git / "worktrees").glob("*") if path.is_dir())
    modules = sorted({path.parent for path in (git / "modules").rglob("config") if path.is_file()})
    return [
        *(
            str(folder / name)
            for folder in (git, *modules)
            for name in ("config", "config.worktree", "hooks", "commondir")
        ),
        *(str(worktree / name) for worktree in worktrees for name in ("commondir", "config.worktree", "gitdir")),
    ]


def _git_settings(folder: Path, places: Sequence[Path]) -> list[str]:
    """What keeps the repositories in `folder` from changing what git runs as the user, around the `places` git works in."""
    chain = {above for place in places for above in (place, *place.parents)}
    if folder not in chain:
        # The whole of `.git`: a renamed one would take its settings past a narrower pattern.
        return [] if _holds(places[0], folder) else [str(folder / "**/.git")]
    shut = [str(place / "*/**/.git") for place in places[1:] if _holds(folder, place)]
    for above in sorted(chain - set(places)):
        if not _holds(folder, above):
            continue
        # A repository a place is in still commits: its settings are shut by paths, which keep its `.git` from being
        # moved aside too.
        git = above / ".git"
        shut += _git_rules(git) if git.is_dir() else [str(git)]
        try:
            others = {entry.resolve() for entry in above.iterdir() if entry.is_dir() and entry != git}
        except FileNotFoundError:
            others = set()
        except OSError:
            shut += [str(above / "**/.git/**/config*"), str(above / "**/.git/**/hooks")]
        else:
            shut += [str(other / "**/.git") for other in sorted(others - chain)]
    return shut


def _cua(environment: Mapping[str, str]) -> Config:
    try:
        from cua_cli.config import load
    except ImportError as exc:
        raise ImportError(INSTALL_HINT) from exc
    return load(environment)


def _desk_aliases() -> list[str]:
    """The `desk` commands the shell also runs by their own name, as `click`."""
    from desktop_cli.cli.main import COMMANDS, DESK_ONLY

    return sorted(COMMANDS.keys() - DESK_ONLY)


def _holotab_shots(environment: Mapping[str, str]) -> Path:
    """Where this session's `holotab` saves its images."""
    from hai_drivers.web.holotab.commands import ShotFolder

    return ShotFolder(environment.get(HOLOTAB_SESSION_VAR, "default")).path


def _settings_folders(environment: Mapping[str, str]) -> list[Path]:
    """The folders of this session's `cua`, `web` and `desk` settings files, which outlive the session."""
    from desktop_cli.config import session_file as desk_settings
    from web_cli.common import session_file as web_settings

    session = environment.get(SESSION_VAR) or "default"
    return [_cua(environment).session_file().parent, web_settings(session).parent, desk_settings(session).parent]


def _write_cli_settings(
    programs: Mapping[str, str | None], environment: Mapping[str, str], width: int | None, shots: Path
) -> None:
    """Set each CLI's coordinates, screenshot width and screenshot folder for the session, with `<cli> session set`.

    Every key is set, as a session's settings file outlives it. `cua` without its daemon, which macOS stops without
    screen permission, gets a warning: the shell runs anyway.

    Raises:
        RuntimeError: `web` or `desk` refused the settings.
    """
    shared = {"coordinates": COORDINATES, "max_image_width": "" if width is None else str(width)}
    for name, program in programs.items():
        if program is None:
            continue
        keys = {**shared, "shots_root": str(shots / name), **({"socket": ""} if name == "cua" else {})}
        command = [program, "session", "set", *(f"{key}={value}" for key, value in keys.items())]
        done = subprocess.run(
            command, env=dict(environment), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60
        )
        if done.returncode == 0:
            continue
        message = f"`{shlex.join([name, *command[1:]])}` failed: {(done.stderr or done.stdout).strip()}"
        if name != "cua":
            raise RuntimeError(message)
        logger.warning("%s; cua runs on its defaults", message)


class _Helpers:
    """What a session leaves on this machine beside its workspace, removed at its end: its `cua` session, its CLI
    settings and its images.

    The `cua`, `desk` and `web` daemons serve every session of this user, so they stay; `desk` and `web` exit when idle.
    """

    def __init__(
        self, cua: str | None, environment: Mapping[str, str], scratch: Iterable[Path], folders: Iterable[Path]
    ) -> None:
        self.cua, self.environment, self.scratch = cua, dict(environment), list(scratch)
        self.folders = {folder.resolve() for folder in folders}
        self.shots: set[Path] = set()

    def saw(self, result: Json) -> None:
        """Note the images ``result`` attaches from this session's folders."""
        for text in _texts(result):
            for printed in _ATTACHED.findall(text):
                path = Path(printed)
                if path.is_absolute() and path.parent.resolve() in self.folders:
                    self.shots.add(path)

    def stop(self) -> None:
        if self.cua is not None:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    [self.cua, "end"],
                    env=self.environment,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=HELPER_TIMEOUT_S,
                )
        for folder in self.scratch:
            shutil.rmtree(folder, ignore_errors=True)
        for shot in self.shots:
            shot.unlink(missing_ok=True)


def _machine_settings() -> Path:
    """The settings files of `cua`, `web` and `desk` for every session: one naming a program or a socket would have
    them, outside the sandbox, run or reach it."""
    home = Path(os.environ["APPDATA"]) if sys.platform == "win32" else Path.home() / ".config"
    return home / "hai-drivers"


def _texts(value: Json) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)


def _host_cua(environment: dict[str, str]) -> dict[str, Sequence[str | Path]]:
    """What lets a confined shell drive the screen: `cua` outside the sandbox, or on macOS its daemon's socket."""
    if sys.platform != "darwin":
        # Only macOS opens one socket by its path: a Linux sandbox opens every socket or none, a Windows one no pipe.
        return {"outside": ["cua"]}
    host = {**os.environ, **environment}
    started = subprocess.run(["cua", "windows"], env=host, capture_output=True, text=True)
    if started.returncode:
        raise RuntimeError(f"the cua daemon did not start: {(started.stderr or started.stdout).strip()}")
    cua = _cua(host)
    # With `socket` set, a cua command never starts a daemon: one started inside the sandbox cannot see the screen.
    pinned = subprocess.run(["cua", "session", "set", f"socket={cua.socket}"], env=host, capture_output=True, text=True)
    if pinned.returncode:
        raise RuntimeError(f"cua did not take its daemon's socket: {(pinned.stderr or pinned.stdout).strip()}")
    # macOS's sandbox reaches a socket by its resolved path only, and /tmp is a link to /private/tmp.
    return {"writable": [cua.state(), cua.shots()], "sockets": [cua.socket.resolve()]}
