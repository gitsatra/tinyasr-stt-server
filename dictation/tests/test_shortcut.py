"""REQ-8: pure Alt+X hold/toggle shortcut state machine."""

import unittest

from persian_dictation.shortcut import HOLD, TOGGLE, VALID_MODES, ShortcutStateMachine


class ShortcutStateMachineTests(unittest.TestCase):
    def setUp(self):
        self.m = ShortcutStateMachine(mode=HOLD, enabled=True, debounce_sec=0.35)

    # REQ-8 hold mode: press starts, auto-repeat ignored, release stops
    def test_hold_press_release(self):
        self.assertEqual(self.m.press(now=1.0), "start")
        self.assertTrue(self.m.active)
        self.assertIsNone(self.m.press(now=1.5))
        self.assertTrue(self.m.active)
        self.assertEqual(self.m.release(now=2.0), "stop")
        self.assertFalse(self.m.active)
        # duplicate release is harmless
        self.assertIsNone(self.m.release(now=2.1))

    # REQ-8 debounce ignores two press sources within the debounce window
    def test_debounce_duplicate_press(self):
        self.assertEqual(self.m.press(now=1.0), "start")
        self.assertEqual(self.m.release(now=1.1), "stop")
        self.assertFalse(self.m.active)
        # GNOME shortcut fires immediately after key-listener release: suppressed
        self.assertIsNone(self.m.press(now=1.15))
        self.assertFalse(self.m.active)
        self.assertEqual(self.m.press(now=1.5), "start")
        self.assertEqual(self.m.release(now=1.6), "stop")

    # REQ-8 release before press suppresses the immediately stale press
    def test_release_without_press_suppresses_stale_press(self):
        self.assertIsNone(self.m.release(now=5.0))
        self.assertIsNone(self.m.press(now=5.2))
        self.assertFalse(self.m.active)
        self.assertEqual(self.m.press(now=5.5), "start")

    # REQ-8 toggle mode flips on press only and ignores releases
    def test_toggle_mode(self):
        m = ShortcutStateMachine(mode=TOGGLE, debounce_sec=0.1)
        self.assertEqual(m.press(now=1.0), "start")
        self.assertIsNone(m.release(now=1.05))
        self.assertTrue(m.active)
        self.assertIsNone(m.press(now=1.02))
        self.assertEqual(m.press(now=1.2), "stop")
        self.assertFalse(m.active)
        self.assertIsNone(m.release(now=1.3))
        self.assertEqual(m.press(now=1.5), "start")

    # REQ-8 disabled shortcut produces no actions
    def test_disabled(self):
        self.m.set_enabled(False)
        self.assertIsNone(self.m.press(now=1.0))
        self.assertIsNone(self.m.release(now=1.1))
        self.m.set_enabled(True)
        self.assertEqual(self.m.press(now=3.0), "start")
        self.m.set_enabled(False)
        self.assertFalse(self.m.active)
        self.assertIsNone(self.m.release(now=3.1))

    # REQ-8 switching mode resets active hold state
    def test_mode_switch_resets_state(self):
        m = ShortcutStateMachine(mode=HOLD)
        self.assertEqual(m.press(now=1.0), "start")
        m.set_mode(TOGGLE)
        self.assertFalse(m.active)
        self.assertEqual(m.press(now=2.0), "start")
        self.assertEqual(m.press(now=2.5), "stop")
        # invalid mode falls back to hold without changing valid modes
        m.set_mode("bogus")
        self.assertEqual(m.mode, HOLD)
        self.assertEqual(VALID_MODES, (HOLD, TOGGLE))

    # REQ-8 reset synchronizes with external controller start/stop/cancel
    def test_reset_sync(self):
        self.m.reset(active=True)
        self.assertTrue(self.m.active)
        self.assertIsNone(self.m.press(now=1.0))
        self.assertEqual(self.m.release(now=1.1), "stop")
        self.m.reset(active=False)
        self.assertFalse(self.m.active)
        self.assertEqual(self.m.press(now=3.0), "start")
        # invalid mode falls back to HOLD
        self.assertEqual(ShortcutStateMachine(mode="bad").mode, HOLD)


if __name__ == "__main__":
    unittest.main()
