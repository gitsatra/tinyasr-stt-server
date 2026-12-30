"""REQ-11: CLI, Unix socket IPC, shortcut/config/languages/autostart commands."""

import contextlib
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from persian_dictation import cli
from persian_dictation.config import ConfigStore


class FakeDaemon:
    """Minimal Unix-socket daemon answering JSON-line commands."""

    def __init__(self, path, state="idle"):
        self.path = str(path)
        self.state = state
        self.received = []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        self.sock.listen(4)
        self.sock.settimeout(0.2)
        self._stop = False
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def _serve(self):
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                data = conn.recv(4096).decode("utf-8")
                for line in data.splitlines():
                    if not line.strip():
                        continue
                    msg = json.loads(line)
                    self.received.append(msg)
                    cmd = msg.get("cmd")
                    if cmd == "ping":
                        reply = {"ok": True, "app": "persian-dictation"}
                    elif cmd == "status":
                        reply = {"ok": True, "state": self.state, "can_cancel": False, "error": ""}
                    elif cmd == "toggle":
                        self.state = "listening" if self.state == "idle" else "processing"
                        reply = {"ok": True, "state": self.state}
                    elif cmd == "stop":
                        self.state = "done"
                        reply = {"ok": True, "state": "done"}
                    elif cmd == "shortcut":
                        event = msg.get("event")
                        if event == "press" and self.state == "idle":
                            self.state = "listening"
                        elif event == "release" and self.state == "listening":
                            self.state = "processing"
                        reply = {
                            "ok": True,
                            "state": self.state,
                            "action": "start" if event == "press" else "stop",
                        }
                    else:
                        reply = {"ok": True, "state": self.state, "cmd": cmd}
                    conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass
        try:
            os.unlink(self.path)
        except OSError:
            pass


class FakeLanguageClient:
    def __init__(self, fail_download=False):
        self.fail_download = fail_download
        self.downloaded = []

    def list_languages(self):
        return {
            "object": "list",
            "data": [
                {
                    "id": "fa",
                    "installed": True,
                    "loaded": True,
                    "size": 1024 * 1024,
                    "download_status": "idle",
                    "languages": ["fa"],
                },
                {
                    "id": "ar",
                    "installed": False,
                    "loaded": False,
                    "size": 25 * 1024 * 1024,
                    "download_status": "downloading",
                    "progress": 0.4,
                    "languages": ["ar"],
                },
            ],
            "total": 2,
        }

    def download_language(self, pack):
        self.downloaded.append(pack)
        if self.fail_download:
            raise RuntimeError("download unavailable")
        return {"id": pack, "status": "downloading"}


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.sock_path = self.dir / "daemon.sock"
        self.env_backup = dict(os.environ)
        os.environ["PERSIAN_DICTATION_SOCKET"] = str(self.sock_path)
        os.environ["PERSIAN_DICTATION_CONFIG_DIR"] = str(self.dir / "config")
        self.config_dir = self.dir / "config"
        self.daemon = FakeDaemon(self.sock_path).start()

    def tearDown(self):
        self.daemon.close()
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    def run_main(self, argv, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, **kwargs)
        return code, out.getvalue(), err.getvalue()

    # REQ-11 toggle mapping
    def test_resolve_toggle_action(self):
        self.assertEqual(cli.resolve_toggle_action("listening"), "stop")
        self.assertEqual(cli.resolve_toggle_action("processing"), "ignore")
        self.assertEqual(cli.resolve_toggle_action("idle"), "start")
        self.assertEqual(cli.resolve_toggle_action("done"), "start")
        self.assertEqual(cli.resolve_toggle_action("error"), "start")

    # REQ-11 send_command over Unix socket
    def test_send_command_status(self):
        reply = cli.send_command("status", timeout=2.0)
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["state"], "idle")
        self.assertEqual(self.daemon.received[-1]["cmd"], "status")

    # REQ-11 daemon_running
    def test_daemon_running(self):
        self.assertTrue(cli.daemon_running())
        self.assertFalse(cli.daemon_running(self.dir / "missing.sock"))

    # REQ-11 main: status --json and human output
    def test_main_status(self):
        code, out, _err = self.run_main(["status", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.strip())["state"], "idle")
        code, out, _err = self.run_main(["status"])
        self.assertEqual(code, 0)
        self.assertIn("Idle", out)
        self.assertIn("(idle)", out)

    # REQ-11 main: toggle start/stop sends commands
    def test_main_toggle_start_stop(self):
        self.config_dir.mkdir(parents=True, exist_ok=True)
        ConfigStore(self.config_dir).seed_if_missing()
        self.assertEqual(self.run_main(["toggle"])[0], 0)
        self.assertEqual(self.run_main(["toggle"])[0], 0)
        cmds = [m["cmd"] for m in self.daemon.received if m["cmd"] == "toggle"]
        self.assertEqual(len(cmds), 2)
        self.assertEqual(self.daemon.state, "processing")

    # REQ-11 main: toggle ensures daemon (spawner called when not running)
    def test_main_toggle_starts_daemon(self):
        self.daemon.close()
        spawned = []

        def spawner(path=None):
            spawned.append(path)
            self.daemon = FakeDaemon(self.sock_path, state="idle").start()
            return mock.Mock()

        code, _out, _err = self.run_main(
            ["toggle"], spawner=spawner, sleeper=lambda _s: time.sleep(0.01)
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(spawned), 1)
        self.assertEqual(self.daemon.state, "listening")

    # REQ-11 ensure_daemon: spawner failure returns False
    def test_ensure_daemon_spawn_failure(self):
        os.environ["PERSIAN_DICTATION_SOCKET"] = str(self.dir / "none.sock")

        def bad_spawner(path=None):
            raise OSError("cannot spawn")

        self.assertFalse(cli.ensure_daemon(spawner=bad_spawner, sleep=lambda _s: None))

    # REQ-11 ensure_daemon: timeout when daemon never responds
    def test_ensure_daemon_timeout(self):
        os.environ["PERSIAN_DICTATION_SOCKET"] = str(self.dir / "none.sock")
        called = []
        ok = cli.ensure_daemon(
            spawner=lambda path=None: called.append(1),
            wait_timeout=0.05,
            sleep=lambda _s: None,
        )
        self.assertFalse(ok)
        self.assertEqual(called, [1])

    # REQ-11 main: stop without daemon returns 0 gracefully
    def test_main_stop_without_daemon(self):
        self.daemon.close()
        code, out, _err = self.run_main(["stop"])
        self.assertEqual(code, 0)
        self.assertIn("not active", out)

    # REQ-11 shortcut press/release sends event over Unix socket
    def test_shortcut_press_and_release(self):
        code, _out, _err = self.run_main(["shortcut", "press"])
        self.assertEqual(code, 0)
        self.assertEqual(
            self.daemon.received[-1], {"cmd": "shortcut", "event": "press"}
        )
        self.assertEqual(self.daemon.state, "listening")
        code, _out, _err = self.run_main(["shortcut", "release"])
        self.assertEqual(code, 0)
        self.assertEqual(
            self.daemon.received[-1], {"cmd": "shortcut", "event": "release"}
        )
        self.assertEqual(self.daemon.state, "processing")

    # REQ-11 shortcut press starts daemon via spawner when needed
    def test_shortcut_press_starts_daemon(self):
        self.daemon.close()
        spawned = []

        def spawner(path=None):
            spawned.append(path)
            self.daemon = FakeDaemon(self.sock_path, state="idle").start()
            return mock.Mock()

        code, _out, _err = self.run_main(
            ["shortcut", "press"], spawner=spawner, sleeper=lambda _s: time.sleep(0.01)
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(spawned), 1)
        self.assertEqual(self.daemon.received[-1]["event"], "press")

    # REQ-11 shortcut release without daemon is a no-op and never spawns
    def test_shortcut_release_without_daemon(self):
        self.daemon.close()
        spawner = mock.Mock()
        code, _out, err = self.run_main(["shortcut", "release"], spawner=spawner)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        spawner.assert_not_called()

    # REQ-11 glossary command is gone from the CLI
    def test_no_glossary_command(self):
        with self.assertRaises(SystemExit) as ctx:
            self.run_main(["glossary", "list"])
        self.assertEqual(ctx.exception.code, 2)
        src = Path(cli.__file__).read_text(encoding="utf-8")
        self.assertNotIn("glossary", src.lower())

    # REQ-11 config get/set/list commands
    def test_config_cli(self):
        code, out, _err = self.run_main(["config", "set", "auto_english", "false"])
        self.assertEqual(code, 0)
        self.assertIn("auto_english = false", out)
        code, out, _err = self.run_main(["config", "get", "auto_english"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "false")
        code, out, _err = self.run_main(["config", "set", "extra_languages", "ar,tr"])
        self.assertEqual(code, 0)
        self.assertEqual(ConfigStore(self.config_dir).load_config()["extra_languages"], ["ar", "tr"])
        code, out, _err = self.run_main(["config", "set", "partial_interval_sec", "2.5"])
        self.assertEqual(code, 0)
        self.assertEqual(ConfigStore(self.config_dir).load_config()["partial_interval_sec"], 2.5)
        code, out, _err = self.run_main(["config", "set", "trigger_mode", "toggle"])
        self.assertEqual(code, 0)
        code, out, _err = self.run_main(["config", "get", "hotkey"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "<Alt>x")
        code, out, _err = self.run_main(["config", "list"])
        self.assertEqual(code, 0)
        parsed = json.loads(out)
        self.assertEqual(parsed["trigger_mode"], "toggle")
        self.assertNotIn("convert_english", parsed)
        code, _out, err = self.run_main(["config", "get", "unknown_key"])
        self.assertEqual(code, 2)
        self.assertIn("unknown key", err)
        code, _out, err = self.run_main(["config", "set", "auto_english", "maybe"])
        self.assertEqual(code, 2)
        self.assertIn("true/false", err)
        code, _out, err = self.run_main(["config", "set", "partial_interval_sec", "notnum"])
        self.assertEqual(code, 2)

    # REQ-11 languages list/download/set-base with mocked service client
    def test_languages_cli(self):
        fake = FakeLanguageClient()
        with mock.patch.object(cli, "_language_client", return_value=fake):
            code, out, _err = self.run_main(["languages", "list", "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["total"], 2)
            code, out, _err = self.run_main(["languages", "list"])
            self.assertEqual(code, 0)
            self.assertIn("installed", out)
            self.assertIn("downloading", out)
            self.assertIn("1.0 MB", out)
            code, out, _err = self.run_main(["languages", "download", "ar"])
            self.assertEqual(code, 0)
            self.assertEqual(fake.downloaded, ["ar"])
            self.assertIn("downloading", out)
        failing = FakeLanguageClient(fail_download=True)
        with mock.patch.object(cli, "_language_client", return_value=failing):
            code, _out, err = self.run_main(["languages", "download", "ar"])
        self.assertEqual(code, 1)
        self.assertIn("download unavailable", err)
        code, out, _err = self.run_main(["languages", "set-base", "ru", "--extra", "ar,tr"])
        self.assertEqual(code, 0)
        cfg = ConfigStore(self.config_dir).load_config()
        self.assertEqual(cfg["language"], "ru")
        self.assertEqual(cfg["extra_languages"], ["ar", "tr"])
        self.assertIn("ru", out)
        code, _out, _err = self.run_main(["languages", "set-base", "fa"])
        self.assertEqual(code, 0)
        cfg = ConfigStore(self.config_dir).load_config()
        self.assertEqual(cfg["language"], "fa")
        self.assertEqual(cfg["extra_languages"], ["ar", "tr"])

    # REQ-11 autostart command toggles desktop file and config
    def test_autostart_cli(self):
        desktop = self.dir / "persian-dictation.desktop"
        desktop.write_text("[Desktop Entry]\nHidden=false\nX-GNOME-Autostart-enabled=true\n", encoding="utf-8")
        from persian_dictation import installer

        real_set = installer.set_autostart_enabled

        def fake_set(enabled, path=None):
            return real_set(enabled, path=desktop)

        with mock.patch("persian_dictation.installer.set_autostart_enabled", side_effect=fake_set):
            code, out, _err = self.run_main(["autostart", "off"])
            self.assertEqual(code, 0)
            self.assertIn("off", out)
            self.assertIn("Hidden=true", desktop.read_text(encoding="utf-8"))
            self.assertFalse(ConfigStore(self.config_dir).load_config()["autostart"])
            code, out, _err = self.run_main(["autostart"])
            self.assertEqual(out.strip(), "off")
            code, out, _err = self.run_main(["autostart", "on"])
            self.assertEqual(code, 0)
            self.assertIn("Hidden=false", desktop.read_text(encoding="utf-8"))
            self.assertTrue(ConfigStore(self.config_dir).load_config()["autostart"])
            code, out, _err = self.run_main(["autostart", "status"])
            self.assertEqual(out.strip(), "on")
        with mock.patch(
            "persian_dictation.installer.set_autostart_enabled",
            return_value={"changed": False, "reason": "missing", "enabled": False},
        ):
            code, _out, err = self.run_main(["autostart", "on"])
        self.assertEqual(code, 1)
        self.assertIn("not installed", err)

    # REQ-11 version flag
    def test_version(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            cli.main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("persian-dictation 1.1.0", out.getvalue())


if __name__ == "__main__":
    unittest.main()
