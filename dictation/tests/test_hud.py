"""REQ-15: HUD pure state helpers, red recording palette and display-only safety."""

import re
import types
import unittest
from pathlib import Path

from persian_dictation import hud
from persian_dictation.hud import (
    HIDDEN_OPACITY,
    THEMES,
    _css_for,
    hud_hint,
    hud_title,
    palette_key_for,
    shortcut_hint,
)


class HudHelperTests(unittest.TestCase):
    # REQ-15 state titles
    def test_hud_titles(self):
        self.assertIn("در حال ضبط", hud_title("listening"))
        self.assertIn("پردازش", hud_title("processing"))
        self.assertEqual(hud_title("done", "سلام"), "در برنامه مقصد درج شد")
        self.assertEqual(hud_title("done", ""), "چیزی شنیده نشد")
        self.assertIn("خطا", hud_title("error"))
        self.assertEqual(hud_title("idle"), "")

    # REQ-15 mode-aware shortcut hint uses Alt+X by default
    def test_shortcut_hint_modes(self):
        hold = shortcut_hint("hold", "Alt+X")
        toggle = shortcut_hint("toggle", "Alt+X")
        self.assertIn("Alt+X", hold)
        self.assertIn("نگه دارید", hold)
        self.assertIn("رها کنید", hold)
        self.assertIn("Alt+X", toggle)
        self.assertIn("شروع/پایان", toggle)
        self.assertNotEqual(hold, toggle)
        # Empty shortcut falls back to Alt+X.
        self.assertIn("Alt+X", shortcut_hint("hold", ""))

    # REQ-15 footer hints for every state, including notice/error overrides
    def test_hud_hints(self):
        listening = hud_hint("listening", "hold", "Alt+X")
        self.assertIn("Alt+X", listening)
        self.assertIn("پیش‌نمایش", listening)
        with_notice = hud_hint("listening", "hold", "Alt+X", notice="اتصال قطع شد")
        self.assertIn("اتصال قطع شد", with_notice)
        self.assertIn("Alt+X", hud_hint("listening", "toggle", "Alt+X"))
        self.assertIn("آماده‌سازی", hud_hint("processing", "hold", "Alt+X"))
        self.assertIn("پیش‌نمایش", hud_hint("processing", "hold", "Alt+X"))
        self.assertIn("Alt+X", hud_hint("done", "hold", "Alt+X"))
        self.assertEqual(hud_hint("error", "hold", "Alt+X", error="boom"), "boom")
        self.assertTrue(hud_hint("error", "hold", "Alt+X"))
        self.assertEqual(hud_hint("idle", "hold", "Alt+X"), "")

    # REQ-15 listening uses the red danger palette; other states keep semantic keys
    def test_palette_keys(self):
        self.assertEqual(palette_key_for("listening"), "danger")
        self.assertEqual(palette_key_for("processing"), "warn")
        self.assertEqual(palette_key_for("done"), "success")
        self.assertEqual(palette_key_for("error"), "danger")
        self.assertEqual(palette_key_for("idle"), "muted")

    # REQ-15 dark/light themes exist with red danger colors
    def test_themes_and_css(self):
        self.assertIn("dark", THEMES)
        self.assertIn("light", THEMES)
        for theme in ("dark", "light"):
            danger = THEMES[theme]["danger"]
            match = re.fullmatch(r"#([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})", danger)
            self.assertIsNotNone(match, danger)
            r, g, b = (int(match.group(i), 16) for i in (1, 2, 3))
            self.assertGreater(r, g * 1.5)
            self.assertGreater(r, b * 1.5)
            css = _css_for(theme)
            self.assertNotIn("{{", css)
            self.assertIn(".dot.listening", css)
            self.assertIn(".hud-title.listening", css)
            self.assertIn(f"background-color: {danger}", css)
        # Recording dot is red, not the idle accent color.
        dark = _css_for("dark")
        block = re.search(r"\.dot\.listening\s*\{([^}]*)\}", dark)
        self.assertIsNotNone(block)
        self.assertIn(THEMES["dark"]["danger"], block.group(1))
        self.assertNotIn("preview", block.group(1))


class HudSourceSafetyTests(unittest.TestCase):
    def setUp(self):
        self.src = Path(hud.__file__).read_text(encoding="utf-8")

    # REQ-15 display-only/focus-safe window and text view
    def test_display_only_source(self):
        src = self.src
        self.assertIn("set_focusable(False)", src)
        self.assertIn("set_focus_on_click(False)", src)
        self.assertIn("set_decorated(False)", src)
        self.assertIn("textview.set_editable(False)", src)
        self.assertIn("textview.set_cursor_visible(False)", src)
        self.assertIn("textview.set_focusable(False)", src)
        self.assertIn("textview.set_can_target(False)", src)
        self.assertIn("def is_display_only", src)
        fake_win = types.SimpleNamespace(get_focusable=lambda: False, get_first_child=lambda: None)
        fake_text = types.SimpleNamespace(
            get_editable=lambda: False,
            get_cursor_visible=lambda: False,
            get_focusable=lambda: False,
            get_can_target=lambda: False,
        )
        stub = types.SimpleNamespace(win=fake_win, textview=fake_text)
        self.assertTrue(hud.Hud.is_display_only(stub))
        editable = types.SimpleNamespace(
            get_editable=lambda: True,
            get_cursor_visible=lambda: False,
            get_focusable=lambda: False,
            get_can_target=lambda: False,
        )
        self.assertFalse(hud.Hud.is_display_only(types.SimpleNamespace(win=fake_win, textview=editable)))
        # HUD never inserts text itself; insertion lives in inserter/controller.
        self.assertNotIn("ydotool", src)
        self.assertNotIn("wl-copy", src)
        self.assertNotIn("glossary", src.lower())

    # REQ-15 language chip + shortcut/mode API and pulsing listening indicator
    def test_language_chip_shortcut_and_pulse(self):
        src = self.src
        for method in (
            "def set_shortcut",
            "def set_trigger_mode",
            "def set_language_chip",
            "def set_auto_english",
            "def update",
            "def _on_tick",
        ):
            self.assertIn(method, src)
        self.assertIn("self.chip_lang", src)
        self.assertIn("set_direction(Gtk.TextDirection.LTR)", src)
        self.assertIn("self.dot", src)
        self.assertIn("opacity", src)
        self.assertIn("GLib.timeout_add", src)
        self.assertIn("preview", src)
        self.assertGreater(HIDDEN_OPACITY, 0.0)
        self.assertLess(HIDDEN_OPACITY, 0.05)


if __name__ == "__main__":
    unittest.main()
