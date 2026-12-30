"""Top-bar tray helper (GTK3 + AyatanaAppIndicator3).

Runs as a small child process of the daemon because libayatana-appindicator
uses GTK3 while the HUD/settings use GTK4.  It subscribes to daemon state
updates over the Unix socket and sends menu commands back.

All user-visible labels are English.  While listening the icon alternates
between the bundled red recording frames; the pure helpers below make the
state/icon mapping testable without a display.
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path

from .config import socket_path

# GI namespaces are loaded lazily so pure state helpers can be imported and
# tested in the same Python process that already loaded GTK4 for the HUD.
Gtk = None
GLib = None
AppIndicator = None


def _load_gtk() -> None:
    global Gtk, GLib, AppIndicator
    if Gtk is not None:
        return
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("AyatanaAppIndicator3", "0.1")
    from gi.repository import AyatanaAppIndicator3 as _AppIndicator
    from gi.repository import GLib as _GLib
    from gi.repository import Gtk as _Gtk

    AppIndicator = _AppIndicator
    GLib = _GLib
    Gtk = _Gtk

APP_TITLE = "Persian Dictation"
TOOLTIP = "Persian Dictation — local speech to text"
ANIMATION_MS = 350
RECORDING_FRAME_COUNT = 4

RECORDING_FRAMES = tuple(
    f"persian-dictation-recording-{index}" for index in range(RECORDING_FRAME_COUNT)
)
ICON_STATES = {
    "idle": "persian-dictation-idle",
    "done": "persian-dictation-idle",
    "listening": RECORDING_FRAMES[0],
    "processing": "persian-dictation-processing",
    "error": "persian-dictation-error",
}

MENU_LABELS = {
    "start": "Start Dictation",
    "stop": "Stop Dictation",
    "processing": "Processing…",
    "cancel": "Cancel",
    "settings": "Settings",
    "about": "About",
    "quit": "Quit",
}


def icon_for_state(state: str, frame: int = 0) -> str:
    """Return the icon name for a daemon state; listening cycles frames."""
    if state == "listening":
        return RECORDING_FRAMES[frame % len(RECORDING_FRAMES)]
    return ICON_STATES.get(state, ICON_STATES["idle"])


def recording_frame_sequence(frame: int, count: int = RECORDING_FRAME_COUNT) -> tuple[int, int]:
    """Advance an animation frame counter within the available frames."""
    count = max(1, count)
    current = frame % count
    return current, (current + 1) % count


def menu_state(state: str) -> dict:
    """Pure menu label/sensitivity state for a daemon state."""
    if state == "listening":
        toggle_label = MENU_LABELS["stop"]
        toggle_sensitive = True
    elif state == "processing":
        toggle_label = MENU_LABELS["processing"]
        toggle_sensitive = False
    else:
        toggle_label = MENU_LABELS["start"]
        toggle_sensitive = True
    return {
        "toggle_label": toggle_label,
        "toggle_sensitive": toggle_sensitive,
        "cancel_sensitive": state in ("listening", "processing"),
        "icon": icon_for_state(state),
        "tooltip": TOOLTIP,
    }


def icons_dir() -> Path:
    env = os.environ.get("PERSIAN_DICTATION_ICONS")
    if env and Path(env).is_dir():
        return Path(env)
    here = Path(__file__).resolve().parent
    candidates = [
        here.parent / "icons",
        here.parent.parent / "icons",
        Path.home() / ".local" / "share" / "persian-dictation" / "icons",
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0]


class Tray:
    def __init__(self) -> None:
        _load_gtk()
        self.sock: socket.socket | None = None
        self.buffer = b""
        self.state = "idle"
        self.last_state = None
        self.frame = 0
        self.indicator = AppIndicator.Indicator.new(
            "persian-dictation",
            ICON_STATES["idle"],
            AppIndicator.IndicatorCategory.APPLICATION_STATUS,
        )
        self.indicator.set_icon_theme_path(str(icons_dir()))
        self.indicator.set_title(APP_TITLE)
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)

        self.menu = Gtk.Menu()
        self.item_toggle = Gtk.MenuItem(label=MENU_LABELS["start"])
        self.item_toggle.connect("activate", self._send, "toggle")
        self.item_cancel = Gtk.MenuItem(label=MENU_LABELS["cancel"])
        self.item_cancel.set_sensitive(False)
        self.item_cancel.connect("activate", self._send, "cancel")
        sep1 = Gtk.SeparatorMenuItem()
        self.item_settings = Gtk.MenuItem(label=MENU_LABELS["settings"])
        self.item_settings.connect("activate", self._send, "settings")
        self.item_about = Gtk.MenuItem(label=MENU_LABELS["about"])
        self.item_about.connect("activate", self._send, "about")
        sep2 = Gtk.SeparatorMenuItem()
        self.item_quit = Gtk.MenuItem(label=MENU_LABELS["quit"])
        self.item_quit.connect("activate", self._send, "quit")
        for item in (
            self.item_toggle,
            self.item_cancel,
            sep1,
            self.item_settings,
            self.item_about,
            sep2,
            self.item_quit,
        ):
            self.menu.append(item)
        self.menu.show_all()
        self.indicator.set_menu(self.menu)
        self._apply_state("idle", False, "")
        GLib.timeout_add(ANIMATION_MS, self._animate)
        self._connect()

    def _connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(str(socket_path()))
        except OSError:
            sock.close()
            GLib.timeout_add(400, self._retry_connect)
            return
        sock.setblocking(False)
        self.sock = sock
        GLib.io_add_watch(sock.fileno(), GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self._on_io)
        self._write({"cmd": "subscribe"})
        self._write({"cmd": "status"})

    def _retry_connect(self) -> bool:
        self._connect()
        return self.sock is None

    def _write(self, message: dict) -> None:
        if self.sock is None:
            return
        try:
            self.sock.sendall((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        except OSError:
            pass

    def _send(self, _item, cmd: str) -> None:
        self._write({"cmd": cmd})

    def _on_io(self, _fd, condition) -> bool:
        if self.sock is None:
            return False
        if condition & (GLib.IO_HUP | GLib.IO_ERR):
            return False
        try:
            data = self.sock.recv(65536)
        except BlockingIOError:
            return True
        except OSError:
            return False
        if not data:
            return False
        self.buffer += data
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            if not line.strip():
                continue
            try:
                message = json.loads(line.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(message, dict) and ("event" in message or "state" in message):
                self._apply_state(
                    str(message.get("state", "idle")),
                    bool(message.get("can_cancel", False)),
                    str(message.get("error", "")),
                )
        return True

    def _apply_state(self, state: str, can_cancel: bool, error: str) -> None:
        self.state = state
        if state != "listening":
            self.frame = 0
        icon = icon_for_state(state, self.frame)
        self.indicator.set_icon_full(icon, TOOLTIP)
        labels = menu_state(state)
        self.item_toggle.set_label(labels["toggle_label"])
        self.item_toggle.set_sensitive(labels["toggle_sensitive"])
        self.item_cancel.set_sensitive(bool(can_cancel) and labels["cancel_sensitive"])
        self.last_state = (state, can_cancel, error)

    def _animate(self) -> bool:
        if self.state == "listening":
            self.frame, next_frame = recording_frame_sequence(self.frame)
            self.indicator.set_icon_full(icon_for_state("listening", self.frame), TOOLTIP)
            self.frame = next_frame
        return True


def main() -> int:
    _load_gtk()
    try:
        Gtk.Widget.set_default_direction(Gtk.TextDirection.LTR)
    except Exception:
        pass
    Tray()
    Gtk.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
