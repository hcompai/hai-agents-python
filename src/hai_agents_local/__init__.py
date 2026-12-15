"""Local control: serve agent commands on this machine's desktop or workstation via hai-drivers."""

from .bridge import LocalBridge
from .desktop import PyautoguiDesktopBridge
from .manager import BridgeManager, ensure_bridges, stop_bridges
from .sandbox import SandboxProfile
from .workstation import WorkstationBridge

__all__ = [
    "BridgeManager",
    "LocalBridge",
    "PyautoguiDesktopBridge",
    "SandboxProfile",
    "WorkstationBridge",
    "ensure_bridges",
    "stop_bridges",
]
