from __future__ import annotations

import asyncio
import sys
import threading
from typing import TYPE_CHECKING, Literal

from .bridge import LocalBridge, TokenSource

if TYPE_CHECKING:
    from hai_drivers.desktop.interface import DesktopDriverInterface

ACCESSIBILITY_SETTINGS_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
SCREEN_RECORDING_SETTINGS_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"

ImageFormat = Literal["png", "jpeg", "webp"]

DEFAULT_MAX_WIDTH = 1920
DEFAULT_IMAGE_FORMAT: ImageFormat = "jpeg"
DEFAULT_QUALITY = 85

INSTALL_HINT = "Local desktop control requires hai-drivers>=0.1.2. Install with: pip install 'hai-agents[desktop]'"


def missing_macos_input_permissions(prompt: bool = True, install_hint: str = INSTALL_HINT) -> list[str]:
    """The grants macOS withholds from this process to drive the desktop; prompts show on the main thread only."""
    try:
        from ApplicationServices import AXIsProcessTrustedWithOptions, kAXTrustedCheckOptionPrompt
        from Quartz import CGPreflightScreenCaptureAccess, CGRequestScreenCaptureAccess
    except ImportError as exc:
        raise ImportError(install_hint) from exc

    prompt = prompt and threading.current_thread() is threading.main_thread()
    missing = []
    if not AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: prompt}):
        missing.append("Accessibility (moves the mouse and types)")
    if not (CGPreflightScreenCaptureAccess() or (prompt and CGRequestScreenCaptureAccess())):
        missing.append("Screen Recording (reads the screen)")
    return missing


def macos_grant_hint(missing: list[str]) -> str:
    """How to give this process the `missing` grants."""
    return (
        f"Missing permissions: {'; '.join(missing)}. Grant them to the app that runs Python (your terminal) in "
        "System Settings > Privacy & Security > Accessibility and Screen Recording, then restart that app; "
        "grants only apply to a fresh process. "
        f"Open the panes directly: {ACCESSIBILITY_SETTINGS_URL} and {SCREEN_RECORDING_SETTINGS_URL}"
    )


def ensure_macos_input_permissions(prompt: bool = True) -> None:
    """Fail fast when macOS would silently drop synthesized input, triggering the native grant prompts."""
    if missing := missing_macos_input_permissions(prompt):
        raise PermissionError(
            f"macOS blocks this Python process from controlling the desktop. {macos_grant_hint(missing)}"
        )


class PyautoguiDesktopBridge(LocalBridge["DesktopDriverInterface"]):
    """Serves desktop environments (mouse, keyboard, screen, files, shell) on this machine via pyautogui.

    Screenshots are downscaled and encoded here, before they cross the network; set every
    knob to None to serve raw native-resolution captures.
    """

    environment_kind = "desktop"
    environment = {"kind": "desktop"}
    drives_desktop = True

    def __init__(
        self,
        environment_id: str | None = None,
        *,
        api_key: TokenSource,
        base_url: str | None = None,
        session_id: str | None = None,
        max_width: int | None = DEFAULT_MAX_WIDTH,
        max_height: int | None = None,
        image_format: ImageFormat | None = DEFAULT_IMAGE_FORMAT,
        quality: int = DEFAULT_QUALITY,
    ) -> None:
        super().__init__(environment_id, api_key=api_key, base_url=base_url, session_id=session_id)
        self.max_width = max_width
        self.max_height = max_height
        self.image_format = image_format
        self.quality = quality

    def preflight(self) -> None:
        if sys.platform == "darwin":
            ensure_macos_input_permissions(prompt=True)

    def create_driver(self) -> DesktopDriverInterface:
        # Runtime import: hai-drivers is absent unless installed with hai-agents[desktop].
        try:
            from hai_drivers.desktop.local import LocalDesktopDriver
            from hai_drivers.desktop.scaled import ScaledDesktopDriver
        except ImportError as exc:
            raise ImportError(INSTALL_HINT) from exc
        if sys.platform == "darwin":
            # create_driver runs on a bridge worker thread, where TCC prompts cannot appear;
            # preflight() prompted earlier on the caller's thread, so only re-check here.
            ensure_macos_input_permissions(prompt=False)
        driver = LocalDesktopDriver()
        if self.max_width is None and self.max_height is None and self.image_format is None:
            return driver
        return ScaledDesktopDriver(
            driver,
            max_width=self.max_width,
            max_height=self.max_height,
            image_format=self.image_format,
            quality=self.quality,
        )

    async def interrupt_driver(self) -> None:
        if self._driver is not None:
            await asyncio.to_thread(self._driver.close)

    def driver_interface(self) -> type:
        # Runtime import: hai-drivers is absent unless installed with hai-agents[desktop].
        from hai_drivers.desktop.interface import DesktopDriverInterface

        return DesktopDriverInterface
