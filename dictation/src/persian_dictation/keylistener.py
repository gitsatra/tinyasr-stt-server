#!/usr/bin/env python3
"""Passive root key listener for Alt+X press/release detection.

It opens Linux evdev input devices read-only and never issues an input grab or
synthetic input; key presses still go to the focused app and GNOME.  Only the
Alt+X chord is translated into daemon shortcut events; no other key is logged
or stored.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import selectors
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Iterable

EV_KEY = 1
KEY_LEFTALT = 56
KEY_RIGHTALT = 100
KEY_X = 45
ALT_CODES = (KEY_LEFTALT, KEY_RIGHTALT)
INPUT_EVENT = struct.Struct("@llHHi")
EVENT_SIZE = INPUT_EVENT.size
DEFAULT_SOCKET = str(Path(os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000")) / "persian-dictation" / "daemon.sock")
DEFAULT_LAUNCHER = str(Path.home() / ".local" / "bin" / "persian-dictation")


def parse_events(data: bytes) -> tuple[list[tuple[int, int, int]], bytes]:
    """Decode complete 24-byte input_event records, returning leftover bytes."""
    events: list[tuple[int, int, int]] = []
    usable = len(data) - (len(data) % EVENT_SIZE)
    for offset in range(0, usable, EVENT_SIZE):
        _sec, _usec, ev_type, code, value = INPUT_EVENT.unpack_from(data, offset)
        events.append((int(ev_type), int(code), int(value)))
    return events, data[usable:]


class AltXDetector:
    """Per-keyboard detector that emits 'press'/'release' for Alt+X."""

    def __init__(self, key_x: int = KEY_X, alt_codes: Iterable[int] = ALT_CODES) -> None:
        self.key_x = key_x
        self.alt_codes = set(alt_codes)
        self._alt_held = False
        self._chord_down = False

    def feed(self, ev_type: int, code: int, value: int) -> str | None:
        if ev_type != EV_KEY:
            return None
        # Ignore autorepeat (value 2).
        if code in self.alt_codes:
            if value == 1:
                self._alt_held = True
            elif value == 0:
                self._alt_held = False
                if self._chord_down:
                    self._chord_down = False
                    return "release"
            return None
        if code == self.key_x:
            if value == 1 and self._alt_held and not self._chord_down:
                self._chord_down = True
                return "press"
            if value == 0 and self._chord_down:
                self._chord_down = False
                return "release"
        return None


def send_shortcut(
    event: str,
    *,
    socket_path: str | Path = DEFAULT_SOCKET,
    launcher: str | Path = DEFAULT_LAUNCHER,
    timeout: float = 2.0,
    use_launcher: bool = True,
) -> bool:
    """Send a shortcut event directly to the daemon, falling back to launcher."""
    payload = (json.dumps({"cmd": "shortcut", "event": event}) + "\n").encode("utf-8")
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(timeout)
        client.connect(str(socket_path))
        client.sendall(payload)
        client.recv(1024)
        client.close()
        return True
    except OSError:
        pass
    if use_launcher and Path(launcher).exists():
        try:
            subprocess.run(
                [str(launcher), "shortcut", event],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
            return True
        except (OSError, subprocess.SubprocessError):
            return False
    return False


def _device_paths(pattern: str | None = None) -> list[str]:
    if pattern:
        return [p for p in glob.glob(pattern) if os.path.exists(p)]
    return sorted(glob.glob("/dev/input/event*"))


def run_listener(
    *,
    socket_path: str = DEFAULT_SOCKET,
    launcher: str = DEFAULT_LAUNCHER,
    device_pattern: str | None = None,
    emit: Callable[[str], object] | None = None,
    once: bool = False,
    use_launcher: bool = True,
) -> int:
    emitter = emit or (
        lambda ev: send_shortcut(
            ev, socket_path=socket_path, launcher=launcher, use_launcher=use_launcher
        )
    )
    selector = selectors.DefaultSelector()
    detectors: dict[str, AltXDetector] = {}
    buffers: dict[str, bytes] = {}
    fd_paths: dict[int, str] = {}

    def log(msg: str) -> None:
        sys.stderr.write(f"[persian-dictation-keylistener] {msg}\n")
        sys.stderr.flush()

    def close_fd(fd: int) -> None:
        path = fd_paths.pop(fd, None)
        if path:
            detectors.pop(path, None)
            buffers.pop(path, None)
        try:
            selector.unregister(fd)
        except Exception:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def scan() -> None:
        for path in _device_paths(device_pattern):
            if path in detectors:
                continue
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                continue
            detectors[path] = AltXDetector()
            buffers[path] = b""
            fd_paths[fd] = path
            selector.register(fd, selectors.EVENT_READ)
        if detectors:
            log(f"watching {len(detectors)} input device(s) passively")

    try:
        scan()
        if not detectors:
            log("no readable /dev/input/event* devices (run as root)")
            return 1
        while True:
            for key, _mask in selector.select(timeout=2.0):
                fd = key.fd
                path = fd_paths.get(fd)
                if path is None:
                    continue
                try:
                    data = os.read(fd, EVENT_SIZE * 64)
                except BlockingIOError:
                    continue
                except OSError:
                    close_fd(fd)
                    continue
                if not data:
                    close_fd(fd)
                    continue
                events, remainder = parse_events(buffers.get(path, b"") + data)
                buffers[path] = remainder
                detector = detectors.get(path)
                if detector is None:
                    continue
                for ev_type, code, value in events:
                    event = detector.feed(ev_type, code, value)
                    if event:
                        emitter(event)
                        if once:
                            return 0
            if once:
                # Wait briefly for events when called in one-shot mode.
                time.sleep(0.05)
                continue
            time.sleep(0.0)
    except KeyboardInterrupt:
        return 0
    finally:
        for fd in list(fd_paths):
            close_fd(fd)
        selector.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Passive Alt+X key listener")
    parser.add_argument("--socket", default=DEFAULT_SOCKET)
    parser.add_argument("--launcher", default=DEFAULT_LAUNCHER)
    parser.add_argument("--devices", default=None, help="glob pattern (default /dev/input/event*)")
    parser.add_argument(
        "--no-launcher-fallback",
        action="store_true",
        help="never spawn the launcher when the daemon socket is absent (root service safety)",
    )
    parser.add_argument("--check", action="store_true", help="only verify readable devices")
    args = parser.parse_args(argv)
    if args.check:
        paths = _device_paths(args.devices)
        readable = 0
        for path in paths:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                os.close(fd)
                readable += 1
            except OSError:
                continue
        print(json.dumps({"devices": len(paths), "readable": readable}))
        return 0 if readable else 1
    return run_listener(
        socket_path=args.socket,
        launcher=args.launcher,
        device_pattern=args.devices,
        use_launcher=not args.no_launcher_fallback,
    )


if __name__ == "__main__":
    raise SystemExit(main())
