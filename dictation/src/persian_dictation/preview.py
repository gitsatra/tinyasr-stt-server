"""Standalone HUD preview used for visual QA and screenshot artifacts."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib  # noqa: E402

from .hud import Hud, rtl_default  # noqa: E402

PREVIEW_PAYLOADS = {
    "listening": {
        "state": "listening",
        "text": "امروز با React و Next.js و Docker کار کردم و یه Pull Request تو GitHub باز کردم",
        "error": "",
        "notice": "",
    },
    "listening_empty": {"state": "listening", "text": "", "error": "", "notice": ""},
    "processing": {
        "state": "processing",
        "text": "امروز با React و Next.js و Docker کار کردم",
        "error": "",
        "notice": "",
    },
    "done": {
        "state": "done",
        "text": "امروز با React و Next.js و Docker کار کردم",
        "error": "",
        "notice": "",
    },
    "error": {
        "state": "error",
        "text": "",
        "error": "سرویس تبدیل گفتار در دسترس نیست",
        "notice": "",
    },
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="HUD preview")
    parser.add_argument("--state", default="listening", choices=sorted(PREVIEW_PAYLOADS))
    parser.add_argument("--text", default=None)
    parser.add_argument("--screenshot", default=None)
    parser.add_argument("--delay-ms", type=int, default=900)
    parser.add_argument("--shortcut", default="Alt+X")
    parser.add_argument("--mode", default="hold", choices=("hold", "toggle"))
    parser.add_argument("--language-chip", default="fa+en")
    args = parser.parse_args(argv)

    payload = dict(PREVIEW_PAYLOADS[args.state])
    if args.text is not None:
        payload["text"] = args.text

    class PreviewApp(Adw.Application):
        def __init__(self):
            super().__init__(application_id="ir.gitsatra.PersianDictationPreview", flags=0)
            self.hud: Hud | None = None
            self.connect("activate", self.on_activate)

        def on_activate(self, app):
            rtl_default()
            self.hud = Hud(app, shortcut=args.shortcut, preview=True, trigger_mode=args.mode, language_chip=args.language_chip)
            self.hud.update(payload)
            if args.screenshot:
                title = "PersianDictationPreview"
                out = args.screenshot
                GLib.timeout_add(args.delay_ms, self._shoot, title, out)

        def _shoot(self, title, out):
            from .screenshot import capture_window

            try:
                width, height = capture_window(title, out)
                print(f"saved {out} ({width}x{height})", flush=True)
            except Exception as exc:  # pragma: no cover - CLI feedback
                print(f"screenshot failed: {exc}", file=sys.stderr, flush=True)
                self.quit()
                return False
            if os.environ.get("PERSIAN_DICTATION_PREVIEW_HOLD"):
                return False
            self.quit()
            return False

    app = PreviewApp()
    return app.run([])


if __name__ == "__main__":
    raise SystemExit(main())
