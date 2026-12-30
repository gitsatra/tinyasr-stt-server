"""REQ-9: passive Alt+X key-listener parsing, detection and event transport.

All tests use synthetic 24-byte input_event records; the suite never opens
real /dev/input devices.
"""

import json
import os
import socket
import struct
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from persian_dictation import keylistener as kl

EV_SYN = 0
EV_KEY = 1
EV_REL = 2
KEY_X = 45
KEY_LEFTALT = 56
KEY_RIGHTALT = 100
INPUT_EVENT = struct.Struct("@llHHi")


def pack_events(events):
    return b"".join(INPUT_EVENT.pack(0, 0, ev_type, code, value) for ev_type, code, value in events)


class ParsingAndDetectorTests(unittest.TestCase):
    # REQ-9 decode complete 24-byte records and preserve partial remainder
    def test_parse_events_and_partial_remainder(self):
        raw = pack_events([(EV_KEY, KEY_LEFTALT, 1), (EV_KEY, KEY_X, 1)])
        self.assertEqual(INPUT_EVENT.size, 24)
        events, remainder = kl.parse_events(raw)
        self.assertEqual(events, [(EV_KEY, KEY_LEFTALT, 1), (EV_KEY, KEY_X, 1)])
        self.assertEqual(remainder, b"")
        events, remainder = kl.parse_events(raw + b"\x01\x02\x03\x04\x05")
        self.assertEqual(len(events), 2)
        self.assertEqual(remainder, b"\x01\x02\x03\x04\x05")
        # Repeated chunks accumulate remainder cleanly.
        combined = remainder + raw[:5]
        events, remainder = kl.parse_events(combined)
        self.assertEqual(events, [])
        self.assertEqual(remainder, combined)

    # REQ-9 Alt+X press/release detection with left or right Alt
    def test_detector_alt_x_press_release(self):
        det = kl.AltXDetector()
        self.assertIsNone(det.feed(EV_KEY, KEY_LEFTALT, 1))
        self.assertEqual(det.feed(EV_KEY, KEY_X, 1), "press")
        # auto-repeat while chord is held is ignored
        self.assertIsNone(det.feed(EV_KEY, KEY_X, 2))
        self.assertIsNone(det.feed(EV_KEY, KEY_LEFTALT, 2))
        self.assertEqual(det.feed(EV_KEY, KEY_X, 0), "release")
        self.assertIsNone(det.feed(EV_KEY, KEY_X, 0))
        self.assertIsNone(det.feed(EV_KEY, KEY_LEFTALT, 0))

        right = kl.AltXDetector()
        self.assertIsNone(right.feed(EV_KEY, KEY_RIGHTALT, 1))
        self.assertEqual(right.feed(EV_KEY, KEY_X, 1), "press")
        # Releasing Alt before X still emits release once.
        self.assertEqual(right.feed(EV_KEY, KEY_RIGHTALT, 0), "release")
        self.assertIsNone(right.feed(EV_KEY, KEY_X, 0))

    # REQ-9 detector ignores plain X, other keys and non-key events
    def test_detector_ignores_non_chords(self):
        det = kl.AltXDetector()
        self.assertIsNone(det.feed(EV_KEY, KEY_X, 1))
        self.assertIsNone(det.feed(EV_KEY, KEY_X, 0))
        self.assertIsNone(det.feed(EV_KEY, KEY_LEFTALT, 1))
        self.assertIsNone(det.feed(EV_KEY, 30, 1))
        self.assertIsNone(det.feed(EV_KEY, 30, 0))
        self.assertIsNone(det.feed(EV_REL, KEY_X, 1))
        self.assertIsNone(det.feed(EV_SYN, 0, 0))
        self.assertIsNone(det.feed(EV_KEY, KEY_LEFTALT, 0))
        self.assertIsNone(det.feed(EV_KEY, KEY_X, 0))

    # REQ-9 concatenated stream parses across chunk boundaries
    def test_detector_across_byte_boundaries(self):
        det = kl.AltXDetector()
        raw = pack_events(
            [
                (EV_KEY, KEY_LEFTALT, 1),
                (EV_KEY, KEY_X, 1),
                (EV_KEY, KEY_X, 0),
                (EV_KEY, KEY_LEFTALT, 0),
            ]
        )
        emitted = []
        buf = b""
        for pos in range(0, len(raw), 7):
            buf += raw[pos : pos + 7]
            events, buf = kl.parse_events(buf)
            for ev_type, code, value in events:
                event = det.feed(ev_type, code, value)
                if event:
                    emitted.append(event)
        self.assertEqual(emitted, ["press", "release"])
        self.assertEqual(buf, b"")


class TransportTests(unittest.TestCase):
    # REQ-9 sends JSON shortcut event to a Unix socket
    def test_send_shortcut_unix_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "daemon.sock"
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(sock_path))
            server.listen(1)
            received = {}

            def serve():
                conn, _addr = server.accept()
                with conn:
                    data = conn.recv(4096)
                    received["message"] = json.loads(data.decode("utf-8").splitlines()[0])
                    conn.sendall(b'{"ok": true}\n')

            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            ok = kl.send_shortcut(
                "press",
                socket_path=sock_path,
                launcher=Path(tmp) / "missing-launcher",
                timeout=2.0,
            )
            thread.join(timeout=2.0)
            server.close()
            self.assertTrue(ok)
            self.assertEqual(received["message"], {"cmd": "shortcut", "event": "press"})
            ok = kl.send_shortcut("release", socket_path=sock_path, launcher=Path(tmp) / "nope")
            # Server is closed now; launcher missing => False.
            self.assertFalse(ok)

    # REQ-9 falls back to the launcher only when allowed
    def test_launcher_fallback_and_no_fallback_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            launcher = Path(tmp) / "persian-dictation"
            launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            launcher.chmod(0o755)
            missing = Path(tmp) / "no.sock"
            completed = subprocess.CompletedProcess([], 0)
            with mock.patch.object(kl.subprocess, "run", return_value=completed) as run:
                self.assertTrue(
                    kl.send_shortcut("press", socket_path=missing, launcher=launcher, timeout=1.0)
                )
                run.assert_called_once()
                args = run.call_args.args[0]
                self.assertEqual(args, [str(launcher), "shortcut", "press"])
            with mock.patch.object(kl.subprocess, "run", return_value=completed) as run:
                self.assertFalse(
                    kl.send_shortcut(
                        "press", socket_path=missing, launcher=launcher, use_launcher=False
                    )
                )
                run.assert_not_called()
            with mock.patch.object(kl.subprocess, "run", return_value=completed) as run:
                self.assertFalse(
                    kl.send_shortcut("press", socket_path=missing, launcher=Path(tmp) / "absent")
                )
                run.assert_not_called()

    # REQ-9 --check reports readable devices without grabbing them
    def test_check_device_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = Path(tmp) / "event-test"
            device.write_bytes(b"")
            with mock.patch("sys.stdout") as stdout:
                stdout.write = lambda s: None
                code = kl.main(["--check", "--devices", str(device)])
            self.assertEqual(code, 0)
            with mock.patch("builtins.print") as printed:
                code = kl.main(["--check", "--devices", str(device)])
            self.assertEqual(code, 0)
            self.assertEqual(printed.call_args.args[0], json.dumps({"devices": 1, "readable": 1}))
            with mock.patch("builtins.print"):
                code = kl.main(["--check", "--devices", str(Path(tmp) / "absent-*")])
            self.assertEqual(code, 1)

    # REQ-9 no devices found is a clean failure, never touches real /dev/input
    def test_run_listener_missing_pattern(self):
        with tempfile.TemporaryDirectory() as tmp:
            code = kl.run_listener(device_pattern=str(Path(tmp) / "absent-*"), once=True)
        self.assertEqual(code, 1)

    # REQ-9 passive read-only listener: no EVIOCGRAB, no writes, no synthetic uinput
    def test_source_is_passive_read_only(self):
        src = Path(kl.__file__).read_text(encoding="utf-8")
        self.assertNotIn("EVIOCGRAB", src)
        self.assertNotIn("ioctl", src)
        self.assertNotIn("uinput", src)
        self.assertNotIn("O_RDWR", src)
        self.assertNotIn("O_WRONLY", src)
        self.assertIn("os.O_RDONLY", src)
        self.assertIn("--no-launcher-fallback", src)
        self.assertIn("never issues an input grab", src)


if __name__ == "__main__":
    unittest.main()
