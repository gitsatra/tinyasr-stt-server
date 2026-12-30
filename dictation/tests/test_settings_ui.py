"""REQ-13: settings helpers, 38-language list and English UI requirements."""

import re
import unittest
from pathlib import Path

from persian_dictation import settings_ui
from persian_dictation.settings_ui import (
    PACK_NAMES,
    combo_preview,
    download_percent,
    format_size_mb,
    language_codes_from_entries,
    language_progress_label,
    language_row_summary,
    mic_options_from_text,
    pack_display_name,
    parse_pactl_sources,
)

PACTL = """\
1\talsa_output.pci.analog-stereo.monitor\tPipeWire\ts16le 2ch 48000Hz\tSUSPENDED
2\talsa_input.pci.analog-stereo\tPipeWire\ts16le 2ch 48000Hz\tRUNNING
3\talsa_input.usb-mic\tPipeWire\ts16le 1ch 48000Hz\tSUSPENDED
"""


class SettingsHelperTests(unittest.TestCase):
    # REQ-13 numeric display helpers
    def test_size_and_progress_helpers(self):
        self.assertEqual(format_size_mb(1024 * 1024 * 35.8), "35.8 MB")
        self.assertEqual(format_size_mb(0), "—")
        self.assertEqual(format_size_mb("bad"), "—")
        self.assertEqual(download_percent({"progress": 0.42}), 42)
        self.assertEqual(download_percent({"progress": 42}), 42)
        self.assertEqual(download_percent({"progress": 0}), 0)
        self.assertEqual(download_percent({"progress": 1}), 100)
        self.assertEqual(download_percent({"download": {"progress": 0.25}}), 25)
        self.assertEqual(download_percent({}), 0)
        self.assertEqual(language_progress_label({"download_status": "downloading", "progress": 0.5}), "Downloading… 50%")
        self.assertEqual(language_progress_label({"download_status": "error", "error": "net"}), "net")
        self.assertEqual(language_progress_label({"download_status": "done"}), "Downloaded")
        self.assertEqual(language_progress_label({"download_status": "idle"}), "")

    # REQ-13 row summaries cover installed/loaded/downloading/error/missing
    def test_row_summaries(self):
        size = 10 * 1024 * 1024
        self.assertEqual(
            language_row_summary({"size": size, "installed": True, "loaded": True, "download_status": None}),
            "10.0 MB · Installed · Loaded",
        )
        self.assertEqual(
            language_row_summary({"size": size, "installed": False, "download_status": None}),
            "10.0 MB · Not installed",
        )
        self.assertEqual(
            language_row_summary({"size": size, "installed": False, "download_status": "downloading", "progress": 0.42}),
            "10.0 MB · Downloading… 42%",
        )
        self.assertEqual(
            language_row_summary({"size": size, "installed": False, "download_status": "error"}),
            "10.0 MB · Download failed",
        )
        self.assertEqual(
            language_row_summary({"size": size, "installed": False, "download_status": "done"}),
            "10.0 MB · Installed",
        )

    # REQ-13 display names and 38-pack catalog
    def test_pack_names(self):
        self.assertEqual(len(PACK_NAMES), 38)
        self.assertEqual(pack_display_name("fa"), "Persian (fa)")
        self.assertEqual(pack_display_name("en-fa"), "English + Persian (en-fa)")
        self.assertEqual(pack_display_name("xx"), "xx")
        # Combo labels for the server catalog are unique and English.
        labels = [pack_display_name(code) for code in PACK_NAMES]
        self.assertEqual(len(set(labels)), len(labels))
        for label in labels:
            self.assertIsNone(re.search(r"[\u0600-\u06FF]", label), label)

    # REQ-13 active language combination preview
    def test_combo_preview(self):
        self.assertEqual(combo_preview({"language": "fa", "extra_languages": [], "auto_english": True}), "fa+en")
        self.assertEqual(combo_preview({"language": "fa", "extra_languages": [], "auto_english": False}), "fa")
        self.assertEqual(
            combo_preview({"language": "fa", "extra_languages": ["ar"], "auto_english": True}), "fa+ar+en"
        )
        self.assertEqual(combo_preview({"language": "ru", "extra_languages": ["ar"], "auto_english": True}), "ru+ar+en")
        self.assertEqual(combo_preview({"language": "en", "extra_languages": [], "auto_english": True}), "en")
        self.assertEqual(combo_preview({"language": "en", "extra_languages": ["fa"], "auto_english": True}), "en+fa")
        self.assertEqual(combo_preview({"language": "en-fa", "extra_languages": [], "auto_english": True}), "en-fa")
        # English is never duplicated in the component chips.
        self.assertEqual(
            combo_preview({"language": "fa", "extra_languages": ["en", "fa", "ar"], "auto_english": True}),
            "fa+ar+en",
        )

    # REQ-13 base-language codes derived from downloaded language packs
    def test_language_codes(self):
        entries = [
            {"languages": ["ru", "uk", "en"]},
            {"languages": ["fa"]},
        ]
        codes = language_codes_from_entries(entries)
        self.assertEqual(codes, sorted(codes))
        for expected in ("fa", "en", "ar", "ru", "uk"):
            self.assertIn(expected, codes)
        codes2 = language_codes_from_entries([])
        self.assertEqual(codes2, sorted({"fa", "en", "ar", "ru"}))

    # REQ-13 microphone source parsing skips monitors and handles unavailable current
    def test_mic_parsing(self):
        sources = parse_pactl_sources(PACTL)
        self.assertEqual(len(sources), 3)
        self.assertEqual(sources[0]["id"], "1")
        self.assertTrue(sources[0]["name"].endswith(".monitor"))
        options = mic_options_from_text(PACTL)
        self.assertEqual(options[0], ("", "System default microphone"))
        names = [device for device, _label in options]
        self.assertIn("alsa_input.pci.analog-stereo", names)
        self.assertIn("alsa_input.usb-mic", names)
        self.assertFalse(any(n.endswith(".monitor") for n in names))
        self.assertEqual(len(names), len(set(names)))
        with_current = mic_options_from_text(PACTL, "alsa_input.usb-mic")
        self.assertEqual([n for n, _ in with_current].count("alsa_input.usb-mic"), 1)
        missing = mic_options_from_text(PACTL, "usb-gone")
        self.assertEqual(missing[-1], ("usb-gone", "usb-gone (unavailable)"))
        # Simple space-separated output is accepted too.
        self.assertEqual(
            mic_options_from_text("0\talsa_input.x\tPipeWire\n"),
            [("", "System default microphone"), ("alsa_input.x", "alsa_input.x")],
        )
        self.assertEqual(mic_options_from_text("not pactl output"), [("", "System default microphone")])


class SettingsUiSourceTests(unittest.TestCase):
    def setUp(self):
        self.src = Path(settings_ui.__file__).read_text(encoding="utf-8")

    # REQ-13 exact mixed-English toggle title (default ON) and no glossary UI
    def test_english_ui_and_no_glossary(self):
        src = self.src
        self.assertIn('title="Detect English words while speaking another language"', src)
        self.assertIn("self.switch_auto", src)
        self.assertIn('self._save("auto_english"', src)
        self.assertNotRegex(src, re.compile(r"glossary", re.IGNORECASE))
        self.assertNotIn("convert_english", src)
        self.assertNotIn("GlossaryConverter", src)
        # Regression: constructor argument must be read from self.hotkey_label.
        self.assertIn("Gtk.Label(label=self.hotkey_label)", src)
        self.assertTrue(hasattr(settings_ui, "SettingsDialog"))
        self.assertTrue(hasattr(settings_ui, "AboutWindow"))

    # REQ-13 all required settings/controls are exposed
    def test_required_controls(self):
        src = self.src
        for text in (
            'title="Persian Dictation Settings"',
            'developer_name="gitsatra"',
            "Shortcut mode",
            "Base language",
            "Additional language",
            "Active language combination",
            "Live typing",
            "Microphone",
            "Start automatically at login",
            "Sound feedback",
            "Desktop notifications",
            "Show preview overlay (optional)",
            "Service URL",
            "Languages",
            "packs",
            'label="Check"',
            "download_language",
            "list_languages",
            "Installed",
            "Download",
            "Retry",
            "health",
            "Privacy",
            "/health",
            "Hold to talk",
            "Paste at end",
        ):
            self.assertIn(text, src, text)

    # REQ-13 language list updates progress and installs rows dynamically
    def test_language_download_and_progress(self):
        src = self.src
        self.assertIn("def _refresh_languages_async", src)
        self.assertIn("def _apply_languages", src)
        self.assertIn("def _download_language", src)
        self.assertIn("Downloading…", src)
        self.assertIn("Download failed", src)
        self.assertIn("GLib.idle_add", src)
        self.assertIn("threading.Thread", src)
        # Mixed recognition description mentions default ON and no word list.
        self.assertIn("default ON", src)
        self.assertIn("no word list needed", src)
        self.assertIn("self.switch_hud", src)
        self.assertIn('self._save("show_hud"', src)


if __name__ == "__main__":
    unittest.main()
