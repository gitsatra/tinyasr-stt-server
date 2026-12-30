#!/usr/bin/env python3
"""REQ-19: static + runtime privacy checks (no retained audio/transcripts, loopback only)."""
from __future__ import annotations

import ast
import io
import os
import re
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "persian_dictation"
AUDIO_EXT = (".wav", ".flac", ".ogg", ".opus", ".mp3", ".m4a", ".pcm", ".raw")
FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f" :: {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


def main() -> int:
    # 1. No source file persists audio or transcript payloads.  JSON config,
    #    keybinding state and lifecycle logs are the only expected writes.
    for path in sorted(SRC.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        bad_audio = re.search(
            r"wave\.open|soundfile|audioop|write_bytes\(|open\([^)]*(?:wav|pcm|raw|ogg|flac|opus|mp3|m4a)[^)]*['\"]w",
            text,
        )
        check(f"no-audio-file-io:{path.name}", not bad_audio)
    for name in ("client", "recorder", "controller", "keylistener", "shortcut"):
        text = (SRC / f"{name}.py").read_text(encoding="utf-8")
        no_disk = "tempfile" not in text and not re.search(r"open\([^)]*['\"][wab]", text)
        check(f"in-memory-only:{name}", no_disk)

    # 2. Client service URL defaults to loopback and no external HTTP libs.
    cfg = (SRC / "config.py").read_text(encoding="utf-8")
    check("default-service-loopback", "http://127.0.0.1:18765/v1" in cfg)
    external = []
    for path in sorted(SRC.glob("*.py")):
        try:
            toks = list(tokenize.generate_tokens(io.StringIO(path.read_text(encoding="utf-8")).readline))
        except (tokenize.TokenError, IndentationError):
            toks = []
        for tok in toks:
            if tok.type != tokenize.STRING:
                continue
            try:
                val = eval(tok.string, {"__builtins__": {}}, {})  # noqa: S307 - literal tokens only
            except Exception:
                continue
            if not isinstance(val, str):
                continue
            m = re.match(r"^https?://([^/\s]+)", val.strip())
            if not m:
                continue
            host = m.group(1)
            # The About dialog links to the public project page; never used
            # for service requests.  All service endpoints must be loopback.
            if host == "github.com" and path.name == "settings_ui.py":
                continue
            if host not in ("127.0.0.1", "localhost", "127.0.0.1:18765"):
                external.append(f"{path.name}:{val[:60]}")
    check("no-external-service-hosts", not external, ", ".join(external))
    for name in ("client", "daemon", "settings_ui", "tray", "keylistener", "hud"):
        text = (SRC / f"{name}.py").read_text(encoding="utf-8")
        bad_lib = re.search(r"\b(?:urllib\.request|requests\.|httpx|aiohttp)\b", text)
        check(f"no-external-http-lib:{name}", not bad_lib)

    # 3. Lifecycle logging only: daemon log(...) calls never reference text or audio.
    daemon = (SRC / "daemon.py").read_text(encoding="utf-8")
    tree = ast.parse(daemon)
    forbidden_log_names = {"text", "transcript", "raw", "pcm", "audio", "final_text", "buffer"}
    bad_logs = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "log":
            for arg in list(node.args) + [kw.value for kw in node.keywords]:
                for sub in ast.walk(arg):
                    if isinstance(sub, ast.Name) and sub.id in forbidden_log_names:
                        bad_logs.append(f"line {node.lineno}: {sub.id}")
    check("daemon-log-no-payload-vars", not bad_logs, ", ".join(bad_logs))
    check("no-print-in-controller", "print(" not in (SRC / "controller.py").read_text(encoding="utf-8"))
    check("no-print-in-daemon", "print(" not in daemon)

    # 4. Runtime state dirs contain no audio files; cache has no leftover wav.
    cache = Path(os.environ.get("PERSIAN_DICTATION_CACHE_DIR", Path.home() / ".cache" / "persian-dictation"))
    config = Path(os.environ.get("PERSIAN_DICTATION_CONFIG_DIR", Path.home() / ".config" / "persian-dictation"))
    audio_files = []
    for base in (cache, config):
        if base.exists():
            for p in base.rglob("*"):
                if p.is_file() and p.suffix.lower() in AUDIO_EXT:
                    audio_files.append(str(p))
    check("no-retained-audio-files", not audio_files, ", ".join(audio_files))

    log = cache / "daemon.log"
    if log.exists():
        content = log.read_text(encoding="utf-8", errors="replace")
        allowed = (
            "started", "stopped", "settings applied", "tick failed", "hud update failed",
            "tray spawn failed", "about failed", "another daemon", "startup failed",
            "shortcut toggle failed", "autostart toggle failed", "state file write failed",
        )
        bad_lines = []
        for line in content.splitlines():
            if not line.startswith("[persian-dictation]"):
                continue
            if not any(word in line for word in allowed):
                bad_lines.append(line[:120])
        check("daemon-log-lifecycle-only", not bad_lines, "; ".join(bad_lines))
    else:
        print("SKIP daemon-log-lifecycle-only :: log not present yet")

    # 5. Config dir contains only expected files.
    if config.exists():
        names = sorted(p.name for p in config.iterdir() if p.is_file())
        allowed_files = {
            "config.json", "keybinding.json", "gnome-custom-keybindings.backup.json",
        }
        unexpected = [n for n in names if n not in allowed_files]
        check("config-dir-clean", not unexpected, ", ".join(unexpected))

    if FAILURES:
        print(f"\n{len(FAILURES)} privacy check(s) failed: {', '.join(FAILURES)}")
        return 1
    print("\nAll privacy checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
