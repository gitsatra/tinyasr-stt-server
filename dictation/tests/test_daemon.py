"""REQ-12: daemon shortcut/settings wiring, socket commands and lifecycle logs."""

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from persian_dictation import daemon
from persian_dictation.config import ConfigStore, DEFAULT_CONFIG
from persian_dictation.controller import DONE, IDLE, LISTENING, PROCESSING
from persian_dictation.daemon import Daemon, language_chip, shortcut_event_action
from persian_dictation.shortcut import ShortcutStateMachine


class FakeController:
    def __init__(self, state=IDLE):
        self.state = state
        self.start_calls = 0
        self.stop_calls = 0
        self.cancel_calls = 0
        self.toggle_calls = 0
        self.typing_modes = []
        self.partial_interval = 0.0
        self.min_partial_audio_sec = 0.0

    def start(self):
        self.start_calls += 1
        if self.state == IDLE:
            self.state = LISTENING
            return True
        return False

    def stop(self):
        self.stop_calls += 1
        if self.state == LISTENING:
            self.state = PROCESSING
            return True
        return False

    def cancel(self):
        self.cancel_calls += 1
        self.state = IDLE
        return True

    def toggle(self):
        self.toggle_calls += 1
        if self.state == LISTENING:
            self.state = PROCESSING
        else:
            self.state = LISTENING
        return True

    def status(self):
        return {
            "state": self.state,
            "can_cancel": self.state in (LISTENING, PROCESSING),
            "error": "",
            "has_draft": False,
        }

    def set_typing_mode(self, mode):
        self.typing_modes.append(mode)


class FakeClient:
    def __init__(self):
        self.configured = []
        self.partial_timeout = 0.0
        self.final_timeout = 0.0

    def configure(self, **kwargs):
        self.configured.append(kwargs)


class FakeInserter:
    restore_clipboard_enabled = False


class FakeHud:
    def __init__(self):
        self.calls = []

    def set_shortcut(self, value):
        self.calls.append(("shortcut", value))

    def set_trigger_mode(self, value):
        self.calls.append(("trigger_mode", value))

    def set_language_chip(self, value):
        self.calls.append(("language_chip", value))

    def set_auto_english(self, value):
        self.calls.append(("auto_english", value))

    def update(self, payload):
        self.calls.append(("update", dict(payload)))


class FakeStore:
    def __init__(self, cfg):
        self.cfg = dict(cfg)

    def load_config(self):
        return dict(self.cfg)


def make_daemon():
    d = Daemon.__new__(Daemon)
    d.controller = FakeController()
    d.shortcut = ShortcutStateMachine(mode="hold", enabled=True, debounce_sec=0.0)
    d.clients = {}
    d.subscribers = set()
    d._shutting_down = False
    d._last_state = IDLE
    d.reset_source = None
    d.cfg = {}
    d.store = FakeStore(dict(DEFAULT_CONFIG))
    d.client = FakeClient()
    d.inserter = FakeInserter()
    d.hud = FakeHud()
    return d


class HelperTests(unittest.TestCase):
    # REQ-12 display language chip combinations
    def test_language_chip(self):
        self.assertEqual(language_chip({"language": "fa"}), "fa+en")
        self.assertEqual(language_chip({"language": "fa", "auto_english": False}), "fa")
        self.assertEqual(
            language_chip({"language": "fa", "extra_languages": ["ar"]}), "fa+ar+en"
        )
        self.assertEqual(
            language_chip({"language": "ru", "extra_languages": ["ar"], "auto_english": True}),
            "ru+ar+en",
        )
        self.assertEqual(language_chip({"language": "en", "auto_english": True}), "en")
        self.assertEqual(
            language_chip({"language": "en", "extra_languages": ["fa"], "auto_english": True}),
            "en+fa",
        )
        self.assertEqual(
            language_chip({"language": " FA ", "extra_languages": ["EN", "ar", "ar"]}),
            "fa+ar+en",
        )
        self.assertEqual(language_chip({}), "fa+en")

    # REQ-12 bridge from socket event names to shortcut state machine
    def test_shortcut_event_action(self):
        machine = ShortcutStateMachine(mode="hold", debounce_sec=0.0)
        self.assertIsNone(shortcut_event_action(machine, "bogus"))
        self.assertEqual(shortcut_event_action(machine, "press"), "start")
        self.assertIsNone(shortcut_event_action(machine, "down"))
        self.assertEqual(shortcut_event_action(machine, "release"), "stop")
        self.assertIsNone(shortcut_event_action(machine, "up"))
        self.assertEqual(shortcut_event_action(machine, "down"), "start")
        self.assertEqual(shortcut_event_action(machine, "up"), "stop")
        machine.set_mode("toggle")
        self.assertEqual(shortcut_event_action(machine, "press"), "start")
        self.assertIsNone(shortcut_event_action(machine, "release"))
        self.assertEqual(shortcut_event_action(machine, "press"), "stop")

    # REQ-12 lifecycle-only logging helper
    def test_lifecycle_logging(self):
        buf = io.StringIO()
        with mock.patch("sys.stderr", buf):
            daemon.log("started pid=1 language=fa+en mode=hold")
        self.assertIn("[persian-dictation] started pid=1", buf.getvalue())
        src = Path(daemon.__file__).read_text(encoding="utf-8")
        self.assertIn("Lifecycle logging only", src)
        # Logging calls never interpolate transcript/audio payload variables.
        for line in src.splitlines():
            if "log(" in line and "def log" not in line:
                for forbidden in ("final_text", "payload.get(\"text", "transcript", "pcm"):
                    self.assertNotIn(forbidden, line)


class DaemonHandlerTests(unittest.TestCase):
    def setUp(self):
        self.d = make_daemon()

    # REQ-12 hold mode press starts, release stops via shortcut command
    def test_handle_shortcut_hold(self):
        self.d.shortcut = ShortcutStateMachine(mode="hold", debounce_sec=0.0)
        press = self.d._handle_shortcut({"event": "press"})
        self.assertEqual(press["action"], "start")
        self.assertTrue(press["ok"])
        self.assertEqual(self.d.controller.start_calls, 1)
        self.assertEqual(self.d.controller.state, LISTENING)
        # duplicate press does not start again
        dup = self.d._handle_shortcut({"event": "press"})
        self.assertIsNone(dup["action"])
        self.assertEqual(self.d.controller.start_calls, 1)
        release = self.d._handle_shortcut({"event": "release"})
        self.assertEqual(release["action"], "stop")
        self.assertEqual(self.d.controller.stop_calls, 1)
        self.assertEqual(self.d.controller.state, PROCESSING)
        # release without an active chord is a harmless no-op
        self.d.controller.state = DONE
        idle_release = self.d._handle_shortcut({"event": "release"})
        self.assertIsNone(idle_release["action"])
        self.assertTrue(idle_release["ok"])
        self.assertEqual(self.d.controller.stop_calls, 1)
        # A stale chord stop when the controller is not listening reports not-ok.
        self.d.shortcut.reset(active=True)
        stale = self.d._handle_shortcut({"event": "release"})
        self.assertEqual(stale["action"], "stop")
        self.assertFalse(stale["ok"])
        self.assertEqual(self.d.controller.stop_calls, 1)

    # REQ-12 toggle mode starts/stops on presses; release is ignored
    def test_handle_shortcut_toggle(self):
        self.d.shortcut = ShortcutStateMachine(mode="toggle", debounce_sec=0.0)
        first = self.d._handle_shortcut({"event": "press"})
        self.assertEqual(first["action"], "start")
        self.assertEqual(self.d.controller.state, LISTENING)
        ignored = self.d._handle_shortcut({"event": "release"})
        self.assertIsNone(ignored["action"])
        self.assertTrue(ignored["ok"])
        self.assertEqual(self.d.controller.stop_calls, 0)
        second = self.d._handle_shortcut({"event": "press"})
        self.assertEqual(second["action"], "stop")
        self.assertEqual(self.d.controller.stop_calls, 1)

    # REQ-12 socket commands remain compatible and shortcut command is wired
    def test_handle_message_commands(self):
        sent = []
        self.d._send = lambda fd, payload: sent.append((fd, payload))
        self.d._send(1, {}) if False else None
        self.d._handle_message(7, {"cmd": "ping"})
        self.assertEqual(sent[-1][0], 7)
        self.assertEqual(sent[-1][1]["app"], "persian-dictation")
        self.assertIn("version", sent[-1][1])

        self.d._handle_message(7, {"cmd": "status"})
        self.assertEqual(sent[-1][1]["state"], IDLE)

        self.d._handle_message(7, {"cmd": "subscribe"})
        self.assertIn(7, self.d.subscribers)
        self.assertEqual(sent[-1][1]["event"], "state")

        self.d._handle_message(7, {"cmd": "shortcut", "event": "press"})
        self.assertEqual(sent[-1][1]["action"], "start")
        self.assertEqual(self.d.controller.start_calls, 1)
        self.assertEqual(self.d.controller.state, LISTENING)

        self.d._handle_message(7, {"cmd": "stop"})
        self.assertEqual(self.d.controller.state, PROCESSING)
        self.assertEqual(self.d.controller.stop_calls, 1)

        self.d._handle_message(7, {"cmd": "cancel"})
        self.assertEqual(self.d.controller.state, IDLE)
        self.assertEqual(self.d.controller.cancel_calls, 1)

        self.d._handle_message(7, {"cmd": "toggle"})
        self.assertEqual(self.d.controller.toggle_calls, 1)
        self.assertEqual(self.d.controller.state, LISTENING)

        opened = []
        self.d.open_settings = lambda: opened.append("settings")
        self.d.open_about = lambda: opened.append("about")
        self.d._handle_message(7, {"cmd": "settings"})
        self.d._handle_message(7, {"cmd": "about"})
        self.assertEqual(opened, ["settings", "about"])

        self.d._handle_message(7, {"cmd": "nonsense"})
        self.assertEqual(sent[-1][1], {"ok": False, "error": "unknown command"})

        scheduled = []
        with mock.patch.object(daemon.GLib, "idle_add", side_effect=lambda cb, *a: scheduled.append(cb)):
            self.d._handle_message(7, {"cmd": "quit"})
        self.assertEqual(sent[-1][1], {"ok": True})
        self.assertEqual(len(scheduled), 1)

    # REQ-12 settings changes applied to client/controller/hud/shortcut and state file
    def test_apply_settings(self):
        self.d.shortcut = ShortcutStateMachine(mode="hold", enabled=True, debounce_sec=0.0)
        new_cfg = dict(DEFAULT_CONFIG)
        new_cfg.update(
            {
                "service_url": "http://127.0.0.1:18765/v1",
                "model": "tinyasr",
                "language": "ru",
                "extra_languages": ["ar"],
                "auto_english": True,
                "trigger_mode": "toggle",
                "shortcut_enabled": False,
                "typing_mode": "paste",
                "autostart": False,
                "restore_clipboard": False,
                "hotkey": "<Alt>x",
                "hotkey_label": "Alt+X",
                "sound_feedback": True,
                "notifications": True,
                "microphone": "alsa_input.usb-mic",
            }
        )
        self.d.cfg = dict(DEFAULT_CONFIG)
        self.d.store = FakeStore(new_cfg)
        self.d._write_state_file = lambda status: None
        with mock.patch.object(daemon, "set_gnome_shortcut_enabled") as shortcut_enabled, \
                mock.patch.object(daemon, "set_autostart_enabled") as autostart:
            self.d._apply_settings()
        self.assertEqual(self.d.cfg["language"], "ru")
        self.assertEqual(self.d.cfg["microphone"], "alsa_input.usb-mic")
        self.assertEqual(self.d.cfg["sound_feedback"], True)
        self.assertEqual(self.d.cfg["notifications"], True)
        self.assertEqual(
            self.d.client.configured[-1],
            {
                "base_url": "http://127.0.0.1:18765/v1",
                "model": "tinyasr",
                "language": "ru",
                "extra_languages": ["ar"],
                "auto_english": True,
            },
        )
        self.assertEqual(self.d.controller.typing_modes, ["paste"])
        self.assertEqual(self.d.shortcut.mode, "toggle")
        self.assertFalse(self.d.shortcut.enabled)
        self.assertFalse(self.d.inserter.restore_clipboard_enabled)
        shortcut_enabled.assert_called_once_with(False, binding="<Alt>x")
        autostart.assert_called_once_with(False)
        calls = dict(self.d.hud.calls)
        self.assertEqual(calls["shortcut"], "Alt+X")
        self.assertEqual(calls["trigger_mode"], "toggle")
        self.assertEqual(calls["language_chip"], "ru+ar+en")
        self.assertEqual(calls["auto_english"], True)

    # REQ-12 settings writes runtime state file with non-sensitive fields
    def test_apply_settings_writes_state_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            d = make_daemon()
            cfg = dict(DEFAULT_CONFIG)
            cfg.update({"trigger_mode": "toggle", "language": "fa", "extra_languages": ["ar"], "auto_english": True})
            d.cfg = dict(DEFAULT_CONFIG)
            d.store = FakeStore(cfg)
            d.controller.state = LISTENING
            with mock.patch.dict(os.environ, {"PERSIAN_DICTATION_STATE": str(state_file)}):
                d._apply_settings()
            payload = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(payload["state"], LISTENING)
            self.assertEqual(payload["trigger_mode"], "toggle")
            self.assertEqual(payload["language_chip"], "fa+ar+en")
            self.assertEqual(payload["hotkey_label"], "Alt+X")
            self.assertTrue(payload["auto_english"])
            self.assertNotIn("text", payload)
            self.assertNotIn("transcript", payload)

    # REQ-12 short/long lifecycle state does not log transcript content
    def test_apply_update_resets_shortcut_and_state(self):
        self.d.shortcut = ShortcutStateMachine(mode="hold", debounce_sec=0.0)
        self.d.shortcut.press(now=1.0)
        self.assertTrue(self.d.shortcut.active)
        written = []
        self.d._write_state_file = lambda status: written.append(status)
        self.d._push_state = lambda status: None
        self.d._feedback = lambda event: None
        self.d._apply_update({"state": DONE, "text": "secret transcript", "can_cancel": False, "error": ""})
        self.assertFalse(self.d.shortcut.active)
        self.assertEqual(written[-1]["state"], DONE)
        self.assertNotIn("text", written[-1])

    # REQ-12 daemon creates no converter/glossary and wires lifecycle-only logging
    def test_source_has_no_glossary_and_no_live_automation(self):
        src = Path(daemon.__file__).read_text(encoding="utf-8")
        self.assertIn("converter=None", src)
        self.assertNotIn("glossary", src.lower())
        self.assertNotIn("GlossaryConverter", src)
        self.assertIn("set_gnome_shortcut_enabled", src)
        self.assertIn("set_autostart_enabled", src)
        self.assertIn("language_chip", src)
        self.assertIn("state_path()", src)

    # REQ-12 floating HUD/window is not created or mapped unless show_hud=True
    def test_activate_hud_opt_in_default_off(self):
        def run(show):
            cfg = dict(DEFAULT_CONFIG)
            cfg["show_hud"] = show
            app = mock.Mock()
            d = Daemon(app)
            store = mock.Mock()
            store.load_config.return_value = dict(cfg)
            d.store = store
            lock_fd = os.open(os.devnull, os.O_RDONLY)
            with mock.patch.object(daemon, "acquire_lock", return_value=lock_fd), \
                    mock.patch.object(daemon, "TranscriptionClient"), \
                    mock.patch.object(daemon, "Inserter"), \
                    mock.patch.object(daemon, "DictationController"), \
                    mock.patch.object(daemon, "ShortcutStateMachine"), \
                    mock.patch.object(daemon, "Recorder"), \
                    mock.patch.object(daemon, "Hud") as hud_cls, \
                    mock.patch.object(daemon, "rtl_default") as rtl, \
                    mock.patch.object(d, "_start_server"), \
                    mock.patch.object(d, "_write_state_file"), \
                    mock.patch.object(d, "_spawn_tray"), \
                    mock.patch.object(daemon.GLib, "timeout_add"), \
                    mock.patch.object(daemon.GLib, "unix_signal_add"):
                d.activate()
            return d, hud_cls, rtl

        # Isolate the runtime paths so _shutdown never unlinks a live daemon socket.
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "PERSIAN_DICTATION_SOCKET": str(Path(tmp) / "daemon.sock"),
                "PERSIAN_DICTATION_STATE": str(Path(tmp) / "state.json"),
            }
            with mock.patch.dict(os.environ, env):
                d, hud_cls, rtl = run(False)
                self.assertIsNone(d.hud)
                hud_cls.assert_not_called()
                rtl.assert_not_called()
                # HUD off means no Gtk window; the app hold keeps tray/socket alive.
                self.assertTrue(d._app_held)
                d.app.hold.assert_called_once()
                d._shutdown()
                d.app.release.assert_called_once()
                d, hud_cls, rtl = run(True)
                self.assertIsNotNone(d.hud)
                hud_cls.assert_called_once()
                rtl.assert_called_once()
                d._shutdown()


if __name__ == "__main__":
    unittest.main()
