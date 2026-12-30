"""Pure shortcut state machine for Alt+X hold-to-talk and toggle modes.

Both the GNOME custom shortcut (press only) and the passive root key listener
(press + release) report key events.  This state machine deduplicates the two
press sources, ignores stale releases, and returns an action for the daemon:
``"start"``, ``"stop"`` or ``None``.
"""

from __future__ import annotations

import time
from typing import Callable

HOLD = "hold"
TOGGLE = "toggle"
VALID_MODES = (HOLD, TOGGLE)


class ShortcutStateMachine:
    def __init__(
        self,
        mode: str = HOLD,
        enabled: bool = True,
        debounce_sec: float = 0.35,
        now: Callable[[], float] | None = None,
    ) -> None:
        self.mode = mode if mode in VALID_MODES else HOLD
        self.enabled = bool(enabled)
        self.debounce_sec = max(0.0, float(debounce_sec))
        self._now = now or time.monotonic
        self._active = False
        self._last_press_at: float | None = None
        self._suppress_until = 0.0

    @property
    def active(self) -> bool:
        return self._active

    def set_mode(self, mode: str) -> None:
        normalized = mode if mode in VALID_MODES else HOLD
        if normalized != self.mode:
            self.mode = normalized
            self._active = False
            self._suppress_until = 0.0

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        if not self.enabled:
            self._active = False
            self._suppress_until = 0.0

    def reset(self, active: bool | None = None) -> None:
        """Synchronize with external controller stops/cancels."""
        self._active = bool(active) if active is not None else False
        if not self._active:
            self._suppress_until = 0.0

    def press(self, now: float | None = None, *, listening: bool | None = None) -> str | None:
        if not self.enabled:
            return None
        ts = self._now() if now is None else float(now)
        if listening is not None:
            self._active = bool(listening)
        if ts < self._suppress_until:
            return None
        if self._last_press_at is not None and ts - self._last_press_at < self.debounce_sec:
            return None
        self._last_press_at = ts
        if self.mode == HOLD:
            if self._active:
                return None
            self._active = True
            return "start"
        # Toggle: each accepted press flips recording state.
        if self._active:
            self._active = False
            return "stop"
        self._active = True
        return "start"

    def release(self, now: float | None = None) -> str | None:
        if not self.enabled:
            return None
        ts = self._now() if now is None else float(now)
        if self.mode == TOGGLE:
            return None
        if not self._active:
            # A release before/without a press must never leave a recording
            # running; suppress an immediately following stale press too.
            self._suppress_until = max(self._suppress_until, ts + self.debounce_sec)
            return None
        self._active = False
        return "stop"
