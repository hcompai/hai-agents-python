"""Machine-owned additions to the workstation's sandbox-runtime rules."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping


@dataclass(frozen=True)
class SandboxProfile:
    """Extend the machine's rules without copying their credential and git protections.

    Paths use sandbox-runtime's path syntax. ``write_roots`` optionally restricts the
    baseline's writable folders; the driver still adds its workspace and scratch.
    Denials are retained, and extra grants follow sandbox-runtime's precedence.
    Supplying a profile requires a working sandbox; it never falls back to unconfined.
    """

    read_paths: tuple[str, ...] = ()
    write_paths: tuple[str, ...] = ()
    deny_read_paths: tuple[str, ...] = ()
    deny_write_paths: tuple[str, ...] = ()
    write_roots: tuple[str, ...] | None = None
    # File grants are separate from a shell's cwd and its writable paths. An empty tuple
    # asks for OS checks on workspace files alone. None retains the original file driver.
    file_roots: tuple[str, ...] | None = None
    persistent_terminals: bool = False
    confine_tools: bool = False
    unix_sockets: tuple[str, ...] = ()
    # The macOS starter may also grant writes to a selected worktree's verified shared Git metadata.
    git_worktrees: bool = False
    runtime_path: str | None = None
    # Trusted hosts may allocate their own per-session workspace instead of the one under ~/hai.
    private_workspace: bool = False

    def __post_init__(self) -> None:
        if self.runtime_path is not None and not Path(self.runtime_path).is_absolute():
            raise ValueError("runtime_path must be an absolute path")
        if isinstance(self.unix_sockets, str) or any(not Path(path).is_absolute() for path in self.unix_sockets):
            raise ValueError("unix_sockets must be a sequence of absolute paths")

    def _working_directories(self) -> tuple[Path, ...]:
        """Only literal, existing project roots qualify. File exceptions and patterns stay shell rules."""
        roots = (Path(path).expanduser() for path in self.write_roots or () if not any(c in path for c in "*?["))
        return tuple(root.resolve() for root in roots if root.is_absolute() and root.is_dir())

    def apply(self, rules: Mapping[str, Any]) -> dict[str, Any]:
        """Return a session copy; never change the user's settings file or shared rules."""
        configured = deepcopy(dict(rules))
        filesystem = configured.setdefault("filesystem", {})
        if self.write_roots is not None:
            filesystem["allowWrite"] = [str(Path(path).expanduser()) for path in self.write_roots]
        for key, paths in (
            ("allowRead", self.read_paths),
            ("allowWrite", self.write_paths),
            ("denyRead", self.deny_read_paths),
            ("denyWrite", self.deny_write_paths),
        ):
            if paths:
                filesystem[key] = [*filesystem.get(key, []), *(str(Path(path).expanduser()) for path in paths)]
        return configured
