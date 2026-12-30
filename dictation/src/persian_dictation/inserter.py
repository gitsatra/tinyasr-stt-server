"""Wayland text insertion: clipboard paste + ydotool, with draft replacement.

The previously focused app keeps keyboard focus while the HUD is shown
(non-focusable window), so synthetic Ctrl+V at the end of a session lands in
the original app.  Live drafts are replaced with exact backspaces followed by
a paste of the new draft.  The owner's previous clipboard text is kept in
memory only and restored at the end of the session.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from typing import Callable, Sequence

YDOTOOL_SOCKET = os.environ.get(
    "PERSIAN_DICTATION_YDOTOOL_SOCKET", "/run/persian-dictation-ydotoold.sock"
)
# Linux evdev key codes
KEY_LEFTCTRL = 29
KEY_V = 47
KEY_BACKSPACE = 14

ClipboardRunner = Callable[..., subprocess.CompletedProcess]


def sanitize_for_insert(text: str) -> str:
    """Collapse whitespace/newlines so a single-line draft stays predictable."""
    return " ".join((text or "").split())


def replacement_plan(previous: str, new: str) -> tuple[int, str]:
    """Return ``(backspaces, suffix)`` for transforming previous into new.

    Only the changed tail is touched: a growing draft pastes just the new
    suffix, and a shrinking draft only sends backspaces.
    """
    previous = sanitize_for_insert(previous)
    new = sanitize_for_insert(new)
    if previous == new:
        return 0, ""
    limit = min(len(previous), len(new))
    prefix = 0
    while prefix < limit and previous[prefix] == new[prefix]:
        prefix += 1
    return len(previous) - prefix, new[prefix:]


def build_backspace_args(count: int) -> list[str]:
    """Command generating exactly ``count`` backspace key taps."""
    n = max(0, int(count))
    args = ["ydotool", "key", "--key-delay", "1"]
    for _ in range(n):
        args.extend([f"{KEY_BACKSPACE}:1", f"{KEY_BACKSPACE}:0"])
    return args


def build_paste_args() -> list[str]:
    """Command sending Ctrl+V via ydotool."""
    return [
        "ydotool",
        "key",
        "--key-delay",
        "10",
        f"{KEY_LEFTCTRL}:1",
        f"{KEY_V}:1",
        f"{KEY_V}:0",
        f"{KEY_LEFTCTRL}:0",
    ]


def build_wl_copy_args() -> list[str]:
    return ["wl-copy", "--type", "text/plain;charset=utf-8"]


def build_wl_paste_args() -> list[str]:
    return ["wl-paste", "--no-newline", "--type", "text/plain;charset=utf-8"]


def build_wl_clear_args() -> list[str]:
    return ["wl-copy", "--clear"]


class Inserter:
    """Pastes/replaces draft text in the focused app while preserving clipboard."""

    def __init__(
        self,
        ydotool_socket: str | None = None,
        paste_delay: float = 0.06,
        after_paste_delay: float = 0.12,
        runner: ClipboardRunner | None = None,
        sleeper: Callable[[float], None] | None = None,
        restore_clipboard: bool = True,
    ):
        self.ydotool_socket = ydotool_socket or YDOTOOL_SOCKET
        self.paste_delay = paste_delay
        self.after_paste_delay = after_paste_delay
        self._runner = runner or subprocess.run
        self._sleep = sleeper or time.sleep
        self.restore_clipboard_enabled = restore_clipboard
        self._clipboard_saved = False
        self._had_previous = False
        self._previous_text = ""

    # -- low level --------------------------------------------------------
    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["YDOTOOL_SOCKET"] = self.ydotool_socket
        return env

    def _run(
        self,
        args: Sequence[str],
        *,
        input_bytes: bytes | None = None,
        timeout: float = 5.0,
        capture: bool = True,
    ) -> subprocess.CompletedProcess:
        # wl-copy forks a clipboard owner that keeps inherited stdout/stderr
        # pipes open; capturing them would block until timeout.  Only wl-paste
        # needs captured output.
        if capture:
            return self._runner(
                list(args),
                input=input_bytes,
                capture_output=True,
                timeout=timeout,
                env=self._env(),
            )
        return self._runner(
            list(args),
            input=input_bytes,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            env=self._env(),
        )

    def _ydotool(self, args: Sequence[str]) -> None:
        if not shutil.which("ydotool"):
            raise RuntimeError("ydotool is not installed")
        result = self._run(args)
        if result.returncode != 0:
            raise RuntimeError("ydotool failed")

    def save_clipboard(self) -> None:
        if self._clipboard_saved:
            return
        self._clipboard_saved = True
        self._had_previous = False
        self._previous_text = ""
        try:
            result = self._run(build_wl_paste_args(), timeout=2.0)
        except (OSError, subprocess.SubprocessError):
            return
        if result.returncode == 0 and result.stdout is not None:
            try:
                text = result.stdout.decode("utf-8")
            except UnicodeDecodeError:
                text = result.stdout.decode("utf-8", "replace")
            if text:
                self._had_previous = True
                self._previous_text = text

    def set_clipboard(self, text: str) -> None:
        result = self._run(build_wl_copy_args(), input_bytes=text.encode("utf-8"), timeout=4.0, capture=False)
        if result.returncode != 0:
            raise RuntimeError("wl-copy failed")
        self._sleep(self.paste_delay)

    def paste_clipboard(self) -> None:
        self._ydotool(build_paste_args())
        self._sleep(self.after_paste_delay)

    def backspace(self, count: int) -> None:
        if count <= 0:
            return
        self._ydotool(build_backspace_args(count))

    def restore_previous_clipboard(self) -> None:
        """Restore the owner's clipboard text and clear saved state."""
        if not self._clipboard_saved:
            return
        had_previous = self._had_previous
        previous = self._previous_text
        self._clipboard_saved = False
        self._had_previous = False
        self._previous_text = ""
        if not self.restore_clipboard_enabled:
            return
        try:
            if had_previous:
                self._run(build_wl_copy_args(), input_bytes=previous.encode("utf-8"), timeout=4.0, capture=False)
            else:
                self._run(build_wl_clear_args(), timeout=4.0, capture=False)
        except (OSError, subprocess.SubprocessError):
            pass

    # -- high level -------------------------------------------------------
    def replace(self, previous: str, new: str) -> None:
        """Minimal-diff replace of draft text already in the target app."""
        previous = sanitize_for_insert(previous)
        new = sanitize_for_insert(new)
        if previous == new:
            return
        backspaces, suffix = replacement_plan(previous, new)
        if suffix or previous:
            self.save_clipboard()
        if backspaces:
            self.backspace(backspaces)
        if suffix:
            self.set_clipboard(suffix)
            self.paste_clipboard()

    def remove(self, previous: str) -> None:
        """Delete the draft from the target app without pasting anything."""
        previous = sanitize_for_insert(previous)
        if not previous:
            return
        self.backspace(len(previous))

    def restore(self) -> None:
        self.restore_previous_clipboard()
