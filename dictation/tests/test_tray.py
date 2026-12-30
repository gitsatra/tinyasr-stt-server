"""REQ-14: tray English labels, red recording icon animation and state helpers."""

import re
import unittest
from pathlib import Path

from persian_dictation import tray
from persian_dictation.tray import (
    ANIMATION_MS,
    APP_TITLE,
    ICON_STATES,
    MENU_LABELS,
    RECORDING_FRAMES,
    RECORDING_FRAME_COUNT,
    TOOLTIP,
    icon_for_state,
    menu_state,
    recording_frame_sequence,
)

PERSIAN_RE = re.compile(r"[\u0600-\u06FF]")


class TrayHelperTests(unittest.TestCase):
    # REQ-14 English menu labels, title and tooltip (no Persian characters)
    def test_english_labels(self):
        self.assertEqual(APP_TITLE, "Persian Dictation")
        self.assertNotRegex(APP_TITLE, PERSIAN_RE)
        self.assertNotRegex(TOOLTIP, PERSIAN_RE)
        self.assertEqual(MENU_LABELS["start"], "Start Dictation")
        self.assertEqual(MENU_LABELS["stop"], "Stop Dictation")
        self.assertEqual(MENU_LABELS["cancel"], "Cancel")
        self.assertEqual(MENU_LABELS["settings"], "Settings")
        self.assertEqual(MENU_LABELS["about"], "About")
        self.assertEqual(MENU_LABELS["quit"], "Quit")
        self.assertIn("Processing", MENU_LABELS["processing"])
        for key, value in MENU_LABELS.items():
            self.assertNotRegex(value, PERSIAN_RE, key)

    # REQ-14 icon mapping and animated red recording frames
    def test_icon_for_state_and_frames(self):
        self.assertEqual(RECORDING_FRAME_COUNT, 4)
        self.assertEqual(len(RECORDING_FRAMES), 4)
        self.assertEqual(
            RECORDING_FRAMES,
            (
                "persian-dictation-recording-0",
                "persian-dictation-recording-1",
                "persian-dictation-recording-2",
                "persian-dictation-recording-3",
            ),
        )
        for frame in range(RECORDING_FRAME_COUNT):
            name = icon_for_state("listening", frame)
            self.assertEqual(name, RECORDING_FRAMES[frame])
            self.assertEqual(icon_for_state("listening", frame + 4), RECORDING_FRAMES[frame])
        self.assertEqual(icon_for_state("idle"), "persian-dictation-idle")
        self.assertEqual(icon_for_state("done"), "persian-dictation-idle")
        self.assertEqual(icon_for_state("processing"), "persian-dictation-processing")
        self.assertEqual(icon_for_state("error"), "persian-dictation-error")
        self.assertEqual(icon_for_state("unknown"), "persian-dictation-idle")
        self.assertEqual(icon_for_state("listening"), RECORDING_FRAMES[0])
        self.assertEqual(icon_for_state("listening", -1), RECORDING_FRAMES[-1])
        self.assertEqual(ICON_STATES["listening"], RECORDING_FRAMES[0])
        self.assertEqual(recording_frame_sequence(0), (0, 1))
        self.assertEqual(recording_frame_sequence(1), (1, 2))
        self.assertEqual(recording_frame_sequence(3), (3, 0))
        self.assertEqual(recording_frame_sequence(0, count=1), (0, 0))
        self.assertEqual(ANIMATION_MS, 350)

    # REQ-14 pure menu state for each daemon state
    def test_menu_state(self):
        idle = menu_state("idle")
        self.assertEqual(idle["toggle_label"], "Start Dictation")
        self.assertTrue(idle["toggle_sensitive"])
        self.assertFalse(idle["cancel_sensitive"])
        self.assertEqual(idle["icon"], "persian-dictation-idle")
        self.assertEqual(idle["tooltip"], TOOLTIP)

        listening = menu_state("listening")
        self.assertEqual(listening["toggle_label"], "Stop Dictation")
        self.assertTrue(listening["toggle_sensitive"])
        self.assertTrue(listening["cancel_sensitive"])
        self.assertEqual(listening["icon"], RECORDING_FRAMES[0])

        processing = menu_state("processing")
        self.assertEqual(processing["toggle_label"], MENU_LABELS["processing"])
        self.assertFalse(processing["toggle_sensitive"])
        self.assertTrue(processing["cancel_sensitive"])
        self.assertEqual(processing["icon"], "persian-dictation-processing")

        error = menu_state("error")
        self.assertEqual(error["toggle_label"], "Start Dictation")
        self.assertTrue(error["toggle_sensitive"])
        self.assertFalse(error["cancel_sensitive"])
        self.assertEqual(error["icon"], "persian-dictation-error")

    # REQ-14 bundled red recording frames exist as SVG + PNG
    def test_recording_icon_assets(self):
        icons = Path(tray.__file__).resolve().parent.parent.parent / "icons"
        self.assertTrue(icons.is_dir(), icons)
        for name in RECORDING_FRAMES:
            svg = icons / f"{name}.svg"
            png = icons / f"{name}.png"
            self.assertTrue(svg.is_file(), name)
            self.assertTrue(png.is_file(), name)
            svg_text = svg.read_text(encoding="utf-8")
            self.assertRegex(svg_text, r"#E01B24|#FF5A5F")

    # REQ-14 tray source is English-only and polls animation at 350 ms
    def test_tray_source(self):
        src = Path(tray.__file__).read_text(encoding="utf-8")
        # No Persian UI strings remain in the tray module.
        self.assertIsNone(PERSIAN_RE.search(src))
        self.assertNotIn("glossary", src.lower())
        self.assertIn("ANIMATION_MS = 350", src)
        self.assertIn("set_icon_full", src)
        self.assertIn("recording_frame_sequence", src)
        self.assertIn("Gtk.TextDirection.LTR", src)
        self.assertIn("set_title(APP_TITLE)", src)


if __name__ == "__main__":
    unittest.main()
