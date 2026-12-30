"""Single-instance daemon: tray, socket IPC and dictation controller.

The floating preview overlay is optional (``show_hud``, default false); by
default no HUD window is created or mapped at all.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib  # noqa: E402

from . import __version__  # noqa: E402
from .client import TranscriptionClient  # noqa: E402
from .config import (  # noqa: E402
    ConfigStore,
    atomic_write_json,
    cache_dir,
    runtime_dir,
    socket_path,
    state_path,
)
from .controller import DONE, ERROR, IDLE, LISTENING, PROCESSING, DictationController  # noqa: E402
from .hud import Hud, rtl_default  # noqa: E402
from .inserter import Inserter  # noqa: E402
from .installer import set_autostart_enabled, set_gnome_shortcut_enabled  # noqa: E402
from .recorder import Recorder  # noqa: E402
from .settings_ui import SettingsDialog, show_about  # noqa: E402
from .shortcut import ShortcutStateMachine  # noqa: E402

HUD_DONE_MS = 1800
HUD_ERROR_MS = 3200
TICK_MS = 120


def log(message: str) -> None:
    """Lifecycle logging only — never transcript text or audio."""
    try:
        sys.stderr.write(f"[persian-dictation] {message}\n")
        sys.stderr.flush()
    except Exception:
        pass


def language_chip(cfg: dict) -> str:
    """Display label for the active language combination, e.g. ``fa+en``."""
    base = str(cfg.get("language") or "fa").strip().lower() or "fa"
    parts = [base]
    for item in cfg.get("extra_languages") or []:
        token = str(item).strip().lower()
        if token and token not in parts and token != "en":
            parts.append(token)
    if bool(cfg.get("auto_english", True)) and base != "en" and not base.startswith("en-") and "en" not in parts:
        parts.append("en")
    return "+".join(parts)


def shortcut_event_action(machine: ShortcutStateMachine, event: str, now: float | None = None):
    """Pure bridge from a shortcut event name to the state machine."""
    name = str(event or "").strip().lower()
    if name in ("press", "down"):
        return machine.press(now=now)
    if name in ("release", "up"):
        return machine.release(now=now)
    return None


def _lock_path() -> Path:
    runtime_dir().mkdir(parents=True, exist_ok=True)
    return runtime_dir() / "daemon.lock"


def acquire_lock() -> int | None:
    path = _lock_path()
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
    except OSError:
        pass
    return fd


class Daemon:
    def __init__(self, app: Adw.Application) -> None:
        self.app = app
        self.lock_fd: int | None = None
        self.server_sock: socket.socket | None = None
        self.clients: dict[int, dict] = {}
        self.subscribers: set[int] = set()
        self.tray_proc: subprocess.Popen | None = None
        self.reset_source: int | None = None
        self.hud: Hud | None = None
        self.settings: SettingsDialog | None = None
        self.about: object | None = None
        self.store = ConfigStore()
        self.cfg: dict = {}
        self.client: TranscriptionClient | None = None
        self.inserter: Inserter | None = None
        self.controller: DictationController | None = None
        self.shortcut = ShortcutStateMachine()
        self._shutting_down = False
        self._app_held = False
        self._last_state: str = IDLE

    # -- startup ----------------------------------------------------------
    def activate(self) -> None:
        self.lock_fd = acquire_lock()
        if self.lock_fd is None:
            log("another daemon instance is already running; exiting")
            self.app.quit()
            return
        # With the optional HUD disabled there are no windows; hold the Gtk
        # application so the tray/socket/tick lifecycle keeps running.
        try:
            self.app.hold()
            self._app_held = True
        except Exception:
            pass
        try:
            self.store.seed_if_missing()
            self.cfg = self.store.load_config()
            self.client = TranscriptionClient(
                base_url=self.cfg.get("service_url", "http://127.0.0.1:18765/v1"),
                model=self.cfg.get("model", "tinyasr"),
                language=self.cfg.get("language", "fa"),
                extra_languages=list(self.cfg.get("extra_languages") or []),
                partial_timeout=float(self.cfg.get("partial_timeout_sec", 15.0)),
                final_timeout=float(self.cfg.get("final_timeout_sec", 60.0)),
                auto_english=bool(self.cfg.get("auto_english", True)),
            )
            self.inserter = Inserter(restore_clipboard=bool(self.cfg.get("restore_clipboard", True)))
            self.controller = DictationController(
                recorder_factory=lambda: Recorder(device=str(self.cfg.get("microphone") or "")),
                client=self.client,
                inserter=self.inserter,
                converter=None,
                on_update=self._on_controller_update,
                typing_mode=str(self.cfg.get("typing_mode", "incremental")),
                partial_interval=float(self.cfg.get("partial_interval_sec", 1.2)),
                min_partial_audio_sec=float(self.cfg.get("min_partial_audio_sec", 0.35)),
                max_chunk_sec=float(self.cfg.get("partial_chunk_sec", 2.0)),
                overlap_sec=float(self.cfg.get("partial_overlap_sec", 0.2)),
            )
            self.shortcut = ShortcutStateMachine(
                mode=str(self.cfg.get("trigger_mode", "hold")),
                enabled=bool(self.cfg.get("shortcut_enabled", True)),
            )
            self.hud = None
            if bool(self.cfg.get("show_hud", False)):
                rtl_default()
                self.hud = Hud(self.app, shortcut=str(self.cfg.get("hotkey_label", "Alt+X")))
                self.hud.set_trigger_mode(str(self.cfg.get("trigger_mode", "hold")))
                self.hud.set_language_chip(language_chip(self.cfg))
                self.hud.set_auto_english(bool(self.cfg.get("auto_english", True)))
            self._write_state_file({"state": IDLE, "can_cancel": False, "error": ""})
            self._start_server()
            GLib.timeout_add(TICK_MS, self._tick)
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self._signal_quit)
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self._signal_quit)
            self._spawn_tray()
            log(
                f"started pid={os.getpid()} socket={socket_path()} "
                f"language={language_chip(self.cfg)} mode={self.cfg.get('trigger_mode', 'hold')} "
                f"hud={'on' if self.hud is not None else 'off'}"
            )
        except Exception as exc:
            log(f"startup failed: {exc.__class__.__name__}: {exc}")
            self._shutdown()
            self.app.quit()

    def _signal_quit(self) -> bool:
        self._shutdown()
        self.app.quit()
        return False

    # -- tray -------------------------------------------------------------
    def _spawn_tray(self) -> None:
        env = dict(os.environ)
        package_parent = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = package_parent + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["PERSIAN_DICTATION_SOCKET"] = str(socket_path())
        log_path = cache_dir() / "daemon.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_file = open(log_path, "ab", buffering=0)
            try:
                self.tray_proc = subprocess.Popen(
                    [sys.executable, "-m", "persian_dictation.tray"],
                    stdin=subprocess.DEVNULL,
                    stdout=log_file,
                    stderr=log_file,
                    env=env,
                    close_fds=True,
                )
            finally:
                log_file.close()
        except OSError as exc:
            log(f"tray spawn failed: {exc.__class__.__name__}")

    # -- socket server ----------------------------------------------------
    def _start_server(self) -> None:
        path = socket_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(path))
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        sock.listen(16)
        sock.setblocking(False)
        self.server_sock = sock
        GLib.io_add_watch(sock.fileno(), GLib.IO_IN, self._on_accept)

    def _on_accept(self, _fd, _condition) -> bool:
        if self.server_sock is None:
            return False
        while True:
            try:
                conn, _addr = self.server_sock.accept()
            except BlockingIOError:
                break
            except OSError:
                break
            fd = conn.fileno()
            self.clients[fd] = {"sock": conn, "buffer": b""}
            GLib.io_add_watch(fd, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self._on_client_io)
        return True

    def _on_client_io(self, fd, condition) -> bool:
        info = self.clients.get(fd)
        if info is None:
            return False
        if condition & (GLib.IO_HUP | GLib.IO_ERR):
            self._drop_client(fd)
            return False
        try:
            data = info["sock"].recv(65536)
        except BlockingIOError:
            return True
        except OSError:
            self._drop_client(fd)
            return False
        if not data:
            self._drop_client(fd)
            return False
        info["buffer"] += data
        while b"\n" in info["buffer"]:
            line, info["buffer"] = info["buffer"].split(b"\n", 1)
            if not line.strip():
                continue
            try:
                message = json.loads(line.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(message, dict):
                self._handle_message(fd, message)
                if fd not in self.clients:
                    return False
        return True

    def _drop_client(self, fd: int) -> None:
        info = self.clients.pop(fd, None)
        self.subscribers.discard(fd)
        if info is not None:
            try:
                info["sock"].close()
            except OSError:
                pass

    def _send(self, fd: int, payload: dict) -> None:
        info = self.clients.get(fd)
        if info is None:
            return
        try:
            info["sock"].sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        except OSError:
            self._drop_client(fd)

    def _handle_shortcut(self, message: dict) -> dict:
        assert self.controller is not None
        event = str(message.get("event") or message.get("action") or "press")
        action = shortcut_event_action(self.shortcut, event)
        if action == "start":
            ok = self.controller.start()
        elif action == "stop":
            if self.controller.state == LISTENING:
                ok = self.controller.stop()
            else:
                ok = False
        else:
            ok = True
        return {"ok": ok, **self.controller.status(), "action": action}

    def _sync_shortcut(self) -> None:
        if self.controller is not None:
            self.shortcut.reset(active=self.controller.state == LISTENING)

    def _handle_message(self, fd: int, message: dict) -> None:
        cmd = str(message.get("cmd", ""))
        assert self.controller is not None
        if cmd == "ping":
            self._send(fd, {"ok": True, "app": "persian-dictation", "version": __version__})
        elif cmd == "status":
            self._send(fd, {"ok": True, **self.controller.status()})
        elif cmd == "subscribe":
            self.subscribers.add(fd)
            self._send(fd, self._push_payload(self.controller.status()))
        elif cmd == "shortcut":
            reply = self._handle_shortcut(message)
            self._send(fd, reply)
        elif cmd == "toggle":
            ok = self.controller.toggle()
            self._sync_shortcut()
            reply = {"ok": ok, **self.controller.status()}
            self._send(fd, reply)
        elif cmd in ("start", "stop", "cancel"):
            ok = getattr(self.controller, cmd)()
            self._sync_shortcut()
            self._send(fd, {"ok": ok, **self.controller.status()})
        elif cmd == "settings":
            self.open_settings()
            self._send(fd, {"ok": True, "state": self.controller.state})
        elif cmd == "about":
            self.open_about()
            self._send(fd, {"ok": True, "state": self.controller.state})
        elif cmd == "quit":
            self._send(fd, {"ok": True})
            GLib.idle_add(self._quit_async)
        else:
            self._send(fd, {"ok": False, "error": "unknown command"})

    def _push_payload(self, status: dict) -> dict:
        return {
            "event": "state",
            "state": status.get("state", IDLE),
            "can_cancel": bool(status.get("can_cancel", False)),
            "error": status.get("error", ""),
        }

    def _push_state(self, status: dict) -> None:
        payload = self._push_payload(status)
        for fd in list(self.subscribers):
            self._send(fd, payload)

    # -- controller -> UI -------------------------------------------------
    def _on_controller_update(self, payload: dict) -> None:
        GLib.idle_add(self._apply_update, payload)

    def _apply_update(self, payload: dict) -> bool:
        if self._shutting_down:
            return False
        state = payload.get("state", IDLE)
        if state != LISTENING and self.shortcut.active:
            self.shortcut.reset(active=False)
        if self.hud is not None:
            try:
                self.hud.update(payload)
            except Exception as exc:
                log(f"hud update failed: {exc.__class__.__name__}")
        if state != self._last_state:
            if state == LISTENING:
                self._feedback("start")
            elif state == DONE:
                self._feedback("done")
            elif state == ERROR:
                self._feedback("error")
            self._last_state = state
        status = {
            "state": state,
            "can_cancel": bool(payload.get("can_cancel", False)),
            "error": payload.get("error", ""),
        }
        self._write_state_file(status)
        self._push_state(status)
        if self.reset_source is not None:
            try:
                GLib.source_remove(self.reset_source)
            except Exception:
                pass
            self.reset_source = None
        if state in (DONE, ERROR):
            delay = HUD_DONE_MS if state == DONE else HUD_ERROR_MS
            self.reset_source = GLib.timeout_add(delay, self._reset_display)
        return False

    def _feedback(self, event: str) -> None:
        if self.cfg.get("sound_feedback"):
            sound = {"start": "audio-recording-start", "done": "complete", "error": "dialog-error"}.get(event)
            if sound:
                try:
                    subprocess.Popen(
                        ["canberra-gtk-play", "-i", sound],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except OSError:
                    pass
        if self.cfg.get("notifications"):
            title = "Persian Dictation"
            body = {"start": "Listening", "done": "Text inserted", "error": "Dictation failed"}.get(event, "")
            if body:
                try:
                    subprocess.Popen(
                        ["notify-send", "-a", "Persian Dictation", title, body],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except OSError:
                    pass

    def _reset_display(self) -> bool:
        self.reset_source = None
        if self.controller is not None:
            self.controller.reset_display()
        return False

    def _write_state_file(self, status: dict) -> None:
        """Publish non-sensitive runtime status for top-bar helpers/status."""
        try:
            runtime_dir().mkdir(parents=True, exist_ok=True)
            payload = {
                "state": status.get("state", IDLE),
                "can_cancel": bool(status.get("can_cancel", False)),
                "error": str(status.get("error", "") or "")[:200],
                "auto_english": bool(self.cfg.get("auto_english", True)),
                "hotkey_label": str(self.cfg.get("hotkey_label", "Alt+X")),
                "trigger_mode": str(self.cfg.get("trigger_mode", "hold")),
                "language_chip": language_chip(self.cfg),
                "pid": os.getpid(),
            }
            atomic_write_json(state_path(), payload)
        except Exception as exc:
            log(f"state file write failed: {exc.__class__.__name__}")

    def _tick(self) -> bool:
        if self._shutting_down or self.controller is None:
            return False
        try:
            self.controller.tick()
        except Exception as exc:
            log(f"tick failed: {exc.__class__.__name__}")
        return True

    # -- settings ---------------------------------------------------------
    def open_settings(self) -> None:
        if self.settings is None:
            self.settings = SettingsDialog(
                self.app,
                self.store,
                self._apply_settings,
                health_check=self._health_check,
                hotkey_label=str(self.cfg.get("hotkey_label", "Alt+X")),
                client=self.client,
            )
        else:
            self.settings.hotkey_label = str(self.cfg.get("hotkey_label", "Alt+X"))
            if hasattr(self.settings, "refresh_config"):
                self.settings.refresh_config()
        self.settings.present()

    def open_about(self) -> None:
        try:
            self.about = show_about(self.app, str(self.cfg.get("hotkey_label", "Alt+X")))
        except Exception as exc:
            log(f"about failed: {exc.__class__.__name__}")

    def _health_check(self):
        assert self.client is not None
        return self.client.health(timeout=3.0)

    def _apply_settings(self) -> None:
        previous = dict(self.cfg)
        self.cfg = self.store.load_config()
        if self.client is not None:
            self.client.configure(
                base_url=self.cfg.get("service_url", "http://127.0.0.1:18765/v1"),
                model=self.cfg.get("model", "tinyasr"),
                language=self.cfg.get("language", "fa"),
                extra_languages=list(self.cfg.get("extra_languages") or []),
                auto_english=bool(self.cfg.get("auto_english", True)),
            )
            self.client.partial_timeout = float(self.cfg.get("partial_timeout_sec", 15.0))
            self.client.final_timeout = float(self.cfg.get("final_timeout_sec", 60.0))
        if self.inserter is not None:
            self.inserter.restore_clipboard_enabled = bool(self.cfg.get("restore_clipboard", True))
        if self.controller is not None:
            self.controller.set_typing_mode(str(self.cfg.get("typing_mode", "incremental")))
            self.controller.partial_interval = float(self.cfg.get("partial_interval_sec", 1.2))
            self.controller.min_partial_audio_sec = float(self.cfg.get("min_partial_audio_sec", 0.35))
            self.controller.max_chunk_sec = max(0.4, float(self.cfg.get("partial_chunk_sec", 2.0)))
            self.controller.overlap_sec = max(
                0.0, min(float(self.cfg.get("partial_overlap_sec", 0.2)), self.controller.max_chunk_sec / 2)
            )
        self.shortcut.set_mode(str(self.cfg.get("trigger_mode", "hold")))
        self.shortcut.set_enabled(bool(self.cfg.get("shortcut_enabled", True)))
        if (
            previous.get("shortcut_enabled") != self.cfg.get("shortcut_enabled")
            or previous.get("hotkey") != self.cfg.get("hotkey")
        ):
            try:
                set_gnome_shortcut_enabled(
                    bool(self.cfg.get("shortcut_enabled", True)),
                    binding=str(self.cfg.get("hotkey", "<Alt>x")),
                )
            except Exception as exc:
                log(f"shortcut toggle failed: {exc.__class__.__name__}")
        if previous.get("autostart") != self.cfg.get("autostart"):
            try:
                set_autostart_enabled(bool(self.cfg.get("autostart", True)))
            except Exception as exc:
                log(f"autostart toggle failed: {exc.__class__.__name__}")
        if self.hud is not None:
            self.hud.set_shortcut(str(self.cfg.get("hotkey_label", "Alt+X")))
            self.hud.set_trigger_mode(str(self.cfg.get("trigger_mode", "hold")))
            self.hud.set_language_chip(language_chip(self.cfg))
            self.hud.set_auto_english(bool(self.cfg.get("auto_english", True)))
            try:
                self.hud.update(self.controller.status() if self.controller is not None else {})
            except Exception:
                pass
        if self.controller is not None:
            self._write_state_file(self.controller.status())
        log("settings applied")

    # -- shutdown ---------------------------------------------------------
    def _quit_async(self) -> bool:
        self._shutdown()
        self.app.quit()
        return False

    def _shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        if self.controller is not None:
            try:
                if self.controller.state in (LISTENING, PROCESSING):
                    self.controller.cancel()
            except Exception:
                pass
        if self.tray_proc is not None:
            try:
                self.tray_proc.terminate()
                self.tray_proc.wait(timeout=1.5)
            except Exception:
                try:
                    self.tray_proc.kill()
                except Exception:
                    pass
            self.tray_proc = None
        for fd in list(self.clients):
            self._drop_client(fd)
        if self.server_sock is not None:
            try:
                self.server_sock.close()
            except OSError:
                pass
            self.server_sock = None
        try:
            path = socket_path()
            if path.exists():
                path.unlink()
        except OSError:
            pass
        try:
            spath = state_path()
            if spath.exists():
                spath.unlink()
        except OSError:
            pass
        if self.lock_fd is not None:
            try:
                os.close(self.lock_fd)
            except OSError:
                pass
            self.lock_fd = None
        if self._app_held:
            self._app_held = False
            try:
                self.app.release()
            except Exception:
                pass
        log("stopped")


def run_daemon() -> int:
    app = Adw.Application(
        application_id="ir.gitsatra.PersianDictationDaemon",
        flags=Gio.ApplicationFlags.NON_UNIQUE,
    )
    daemon = Daemon(app)

    def on_activate(_app):
        daemon.activate()

    app.connect("activate", on_activate)
    return app.run([])


if __name__ == "__main__":
    raise SystemExit(run_daemon())
