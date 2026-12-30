"""Command-line interface and daemon IPC client.

``persian-dictation shortcut press|release`` is invoked by the GNOME shortcut
and the passive key listener.  Other commands talk to the single-instance
daemon over a Unix socket and start it detached when needed.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .config import ConfigStore, cache_dir, socket_path

IDLE = "idle"
LISTENING = "listening"
PROCESSING = "processing"
DONE = "done"
ERROR = "error"

STATE_LABELS = {
    IDLE: "Idle",
    LISTENING: "Listening",
    PROCESSING: "Processing",
    DONE: "Done",
    ERROR: "Error",
}


def resolve_toggle_action(state: str) -> str:
    """Pure toggle state machine: what should happen for a toggle press?"""
    if state == LISTENING:
        return "stop"
    if state == PROCESSING:
        return "ignore"
    return "start"


def send_command(
    cmd: str,
    *,
    payload: dict | None = None,
    timeout: float = 3.0,
    path: Path | str | None = None,
) -> dict:
    sock_path = str(path if path is not None else socket_path())
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(sock_path)
        message: dict[str, Any] = {"cmd": cmd}
        if payload:
            message.update(payload)
        sock.sendall((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
        raw = b"".join(chunks).decode("utf-8", "replace").strip()
        if not raw:
            raise OSError("empty response from daemon")
        return json.loads(raw.splitlines()[0])
    finally:
        try:
            sock.close()
        except OSError:
            pass


def daemon_running(path: Path | str | None = None) -> bool:
    try:
        reply = send_command("ping", timeout=0.8, path=path)
        return bool(reply.get("ok"))
    except (OSError, ValueError):
        return False


def _launcher_command() -> list[str]:
    override = os.environ.get("PERSIAN_DICTATION_BIN")
    if override:
        return [override, "daemon"]
    local_bin = Path.home() / ".local" / "bin" / "persian-dictation"
    if local_bin.exists():
        return [str(local_bin), "daemon"]
    # Running from a source checkout: use the current interpreter.
    package_parent = str(Path(__file__).resolve().parent.parent)
    env_cmd = [sys.executable, "-m", "persian_dictation.cli", "daemon"]
    return env_cmd if package_parent in sys.path else [
        sys.executable,
        "-c",
        "from persian_dictation.cli import main; raise SystemExit(main())",
        "daemon",
    ]


def spawn_daemon(path: Path | str | None = None) -> subprocess.Popen:
    cmd = _launcher_command()
    env = dict(os.environ)
    package_parent = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = package_parent + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    if path is not None:
        env["PERSIAN_DICTATION_SOCKET"] = str(path)
    log_dir = cache_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "daemon.log"
    log_file = open(log_path, "ab", buffering=0)
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            start_new_session=True,
            env=env,
            close_fds=True,
        )
    finally:
        log_file.close()
    return proc


def ensure_daemon(
    path: Path | str | None = None,
    *,
    spawner=spawn_daemon,
    wait_timeout: float = 5.0,
    sleep=time.sleep,
) -> bool:
    if daemon_running(path):
        return True
    try:
        spawner(path)
    except OSError:
        return False
    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        if daemon_running(path):
            return True
        sleep(0.1)
    return False


def _print_status(reply: dict, as_json: bool) -> int:
    if as_json:
        print(json.dumps(reply, ensure_ascii=False))
    else:
        state = reply.get("state", "unknown")
        label = STATE_LABELS.get(state, state)
        print(f"State: {label} ({state})")
        if reply.get("error"):
            print(f"Error: {reply['error']}")
    return 0


def _language_client():
    from .client import TranscriptionClient

    cfg = ConfigStore().load_config()
    return TranscriptionClient(
        base_url=cfg.get("service_url", "http://127.0.0.1:18765/v1"),
        model=cfg.get("model", "tinyasr"),
        language=cfg.get("language", "fa"),
        auto_english=bool(cfg.get("auto_english", True)),
        extra_languages=list(cfg.get("extra_languages") or []),
    )


def _languages_command(args) -> int:
    try:
        client = _language_client()
        if args.languages_cmd == "list":
            data = client.list_languages()
            if args.json:
                print(json.dumps(data, ensure_ascii=False, indent=2))
            else:
                for entry in data.get("data", []):
                    flags = []
                    if entry.get("installed"):
                        flags.append("installed")
                    if entry.get("loaded"):
                        flags.append("loaded")
                    state = entry.get("download_status") or "idle"
                    size = f"{float(entry.get('size', 0)) / (1024 * 1024):.1f} MB"
                    print(
                        f"{entry.get('id', ''):24} {' '.join(flags) or '-':18} "
                        f"{state:11} {size:10} {', '.join(entry.get('languages', []))}"
                    )
            return 0
        if args.languages_cmd == "download":
            reply = client.download_language(args.pack)
            print(json.dumps(reply, ensure_ascii=False))
            return 0 if reply.get("ok", True) or reply.get("status") in ("downloaded", "downloading") else 1
        if args.languages_cmd == "set-base":
            store = ConfigStore()
            changes: dict[str, Any] = {"language": args.language}
            if args.extra is not None:
                changes["extra_languages"] = args.extra
            cfg = store.update_config(**changes)
            print(f"Base language: {cfg['language']}  extra: {cfg.get('extra_languages', [])}")
            return 0
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 2


def _config_command(args) -> int:
    store = ConfigStore()
    if args.config_cmd == "list":
        cfg = store.load_config()
        print(json.dumps(cfg, ensure_ascii=False, indent=2))
        return 0
    if args.config_cmd == "get":
        cfg = store.load_config()
        if args.key not in cfg:
            print(f"error: unknown key {args.key}", file=sys.stderr)
            return 2
        value = cfg[args.key]
        print(json.dumps(value) if isinstance(value, (bool, list, dict)) or value is None else value)
        return 0
    if args.config_cmd == "set":
        value: Any = args.value
        cfg = store.load_config()
        if args.key not in cfg:
            print(f"error: unknown key {args.key}", file=sys.stderr)
            return 2
        current = cfg[args.key]
        if isinstance(current, bool):
            low = str(value).strip().lower()
            if low in ("1", "true", "on", "yes"):
                value = True
            elif low in ("0", "false", "off", "no"):
                value = False
            else:
                print("error: expected true/false", file=sys.stderr)
                return 2
        elif isinstance(current, list):
            value = [p.strip() for p in str(value).split(",") if p.strip()]
        elif isinstance(current, (int, float)):
            try:
                value = float(value)
            except ValueError:
                print("error: expected a number", file=sys.stderr)
                return 2
        updated = store.update_config(**{args.key: value})
        print(f"{args.key} = {json.dumps(updated[args.key], ensure_ascii=False)}")
        return 0
    return 2


def _autostart_command(args) -> int:
    from .installer import set_autostart_enabled

    store = ConfigStore()
    if args.action in ("on", "off"):
        enabled = args.action == "on"
        res = set_autostart_enabled(enabled)
        if args.action == "on" and res.get("reason") == "missing":
            print("Autostart entry is not installed by this launcher path.", file=sys.stderr)
            return 1
        store.update_config(autostart=enabled)
    else:
        cfg = store.load_config()
        print("on" if cfg.get("autostart", True) else "off")
        return 0
    print(f"Autostart: {'on' if args.action == 'on' else 'off'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="persian-dictation",
        description="Persian/English live dictation with a local TinyASR service",
    )
    parser.add_argument("--version", action="version", version=f"persian-dictation {__version__}")
    sub = parser.add_subparsers(dest="command")

    for name, help_text in (
        ("toggle", "Start/stop dictation"),
        ("start", "Start dictation"),
        ("stop", "Finish and insert the final text"),
        ("cancel", "Cancel and remove the draft"),
        ("settings", "Open settings"),
        ("about", "About this app"),
        ("quit", "Quit the background daemon"),
        ("daemon", "Run the background daemon"),
    ):
        sub.add_parser(name, help=help_text)

    shortcut_p = sub.add_parser("shortcut", help="Send an Alt+X shortcut event (hold/toggle handled by daemon)")
    shortcut_p.add_argument("event", nargs="?", default="press", choices=("press", "release"))

    status_p = sub.add_parser("status", help="Show daemon status")
    status_p.add_argument("--json", action="store_true", help="JSON output")
    status_p.add_argument("--quiet", action="store_true")

    languages_p = sub.add_parser("languages", help="List/download TinyASR language packs")
    lsub = languages_p.add_subparsers(dest="languages_cmd", required=True)
    llist = lsub.add_parser("list", help="List all language packs")
    llist.add_argument("--json", action="store_true")
    ldown = lsub.add_parser("download", help="Download a language pack from the service")
    ldown.add_argument("pack")
    lset = lsub.add_parser("set-base", help="Set base language and optional extra languages")
    lset.add_argument("language")
    lset.add_argument("--extra", default=None, help="Comma-separated extra language codes (empty clears)")

    config_p = sub.add_parser("config", help="Read/write configuration")
    csub = config_p.add_subparsers(dest="config_cmd", required=True)
    csub.add_parser("list", help="Show all settings as JSON")
    cget = csub.add_parser("get", help="Get one setting")
    cget.add_argument("key")
    cset = csub.add_parser("set", help="Set one setting")
    cset.add_argument("key")
    cset.add_argument("value")

    autostart_p = sub.add_parser("autostart", help="Enable/disable launch at login")
    autostart_p.add_argument("action", nargs="?", default="status", choices=("on", "off", "status"))
    return parser


def main(argv: list[str] | None = None, *, spawner=spawn_daemon, sleeper=time.sleep) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command
    if cmd is None:
        parser.print_help()
        return 0
    if cmd == "daemon":
        from .daemon import run_daemon

        return run_daemon()
    if cmd == "languages":
        return _languages_command(args)
    if cmd == "config":
        return _config_command(args)
    if cmd == "autostart":
        return _autostart_command(args)
    if cmd == "status":
        try:
            reply = send_command("status", timeout=1.5)
        except (OSError, ValueError):
            if args.json:
                print(json.dumps({"ok": False, "state": "stopped"}, ensure_ascii=False))
            elif not args.quiet:
                print("Daemon is not running.")
            return 1
        reply.pop("ok", None)
        return _print_status(reply, args.json)
    if cmd == "quit":
        try:
            reply = send_command("quit", timeout=3.0)
            if not reply.get("ok", True):
                print("Quit failed.", file=sys.stderr)
                return 1
        except (OSError, ValueError):
            print("Daemon is not running.")
            return 0
        print("Daemon stopped.")
        return 0
    if cmd == "shortcut":
        event = args.event
        if event == "press":
            if not ensure_daemon(spawner=spawner, sleep=sleeper):
                print("Could not start the dictation daemon.", file=sys.stderr)
                return 1
        elif not daemon_running():
            return 0
        try:
            reply = send_command("shortcut", payload={"event": event}, timeout=3.0)
        except (OSError, ValueError) as exc:
            print(f"daemon communication failed: {exc}", file=sys.stderr)
            return 1
        return 0 if reply.get("ok", True) else 1
    if cmd in ("toggle", "start", "stop", "cancel"):
        if cmd in ("toggle", "start"):
            if not ensure_daemon(spawner=spawner, sleep=sleeper):
                print("Could not start the dictation daemon.", file=sys.stderr)
                return 1
        elif not daemon_running():
            print("Dictation is not active.")
            return 0
        try:
            reply = send_command(cmd, timeout=3.0 if cmd != "stop" else 10.0)
        except (OSError, ValueError) as exc:
            print(f"daemon communication failed: {exc}", file=sys.stderr)
            return 1
        if not reply.get("ok", True):
            if reply.get("state") == PROCESSING and cmd == "toggle":
                print("Still processing the previous text; try again shortly.")
                return 0
            print(f"error: {reply.get('error', 'command failed')}", file=sys.stderr)
            return 1
        state = reply.get("state", "")
        if cmd == "toggle":
            if state == LISTENING:
                print("Recording started; listening…")
            elif state == PROCESSING:
                print("Recording stopped; preparing text…")
            elif state == IDLE:
                print("Dictation stopped.")
        return 0
    if cmd in ("settings", "about"):
        if not ensure_daemon(spawner=spawner, sleep=sleeper):
            print("Could not start the dictation daemon.", file=sys.stderr)
            return 1
        try:
            reply = send_command(cmd, timeout=3.0)
        except (OSError, ValueError) as exc:
            print(f"daemon communication failed: {exc}", file=sys.stderr)
            return 1
        if not reply.get("ok", True):
            print(f"error: {reply.get('error', 'command failed')}", file=sys.stderr)
            return 1
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
