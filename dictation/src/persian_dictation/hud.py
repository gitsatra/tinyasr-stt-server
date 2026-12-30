"""GTK4 live dictation HUD."""

from __future__ import annotations

import math
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "card_bg": "rgba(26, 27, 31, 0.96)",
        "border": "rgba(255, 255, 255, 0.11)",
        "fg": "#f6f5f4",
        "muted": "#b7b3ad",
        "placeholder": "#8b8883",
        "subtle": "rgba(255, 255, 255, 0.07)",
        "accent": "#78aeff",
        "accent_soft": "rgba(120, 174, 255, 0.18)",
        "warn": "#f7c26b",
        "success": "#63d6a4",
        "danger": "#ff7d74",
        "danger_soft": "rgba(255, 125, 116, 0.14)",
        "shadow": "rgba(0, 0, 0, 0.50)",
        "shadow_soft": "rgba(0, 0, 0, 0.30)",
        "preview_bg1": "#1f2937",
        "preview_bg2": "#374151",
    },
    "light": {
        "card_bg": "rgba(255, 255, 255, 0.97)",
        "border": "rgba(0, 0, 0, 0.09)",
        "fg": "#1e1e20",
        "muted": "#66645f",
        "placeholder": "#8a8781",
        "subtle": "rgba(0, 0, 0, 0.045)",
        "accent": "#1c6fd6",
        "accent_soft": "rgba(28, 111, 214, 0.12)",
        "warn": "#a86f00",
        "success": "#1a7f5a",
        "danger": "#c01c28",
        "danger_soft": "rgba(192, 28, 40, 0.08)",
        "shadow": "rgba(20, 30, 50, 0.22)",
        "shadow_soft": "rgba(20, 30, 50, 0.10)",
        "preview_bg1": "#e8eef7",
        "preview_bg2": "#cfd9e8",
    },
}

_CSS_PATH = Path(__file__).resolve().parent / "styles" / "hud.css"


def hud_title(state: str, text: str = "") -> str:
    if state == "listening":
        return "در حال ضبط…"
    if state == "processing":
        return "در حال پردازش…"
    if state == "done":
        return "در برنامه مقصد درج شد" if text else "چیزی شنیده نشد"
    if state == "error":
        return "خطا در دیکته"
    return ""


def shortcut_hint(mode: str, shortcut: str) -> str:
    """Listening hint for hold-to-talk vs toggle shortcut modes."""
    key = shortcut or "Alt+X"
    if mode == "toggle":
        return f"برای شروع/پایان: {key}"
    return f"برای ضبط نگه دارید، برای پایان رها کنید: {key}"


def hud_hint(state: str, mode: str, shortcut: str, notice: str = "", error: str = "") -> str:
    if state == "listening":
        base = f"{shortcut_hint(mode, shortcut)} · فقط پیش‌نمایش"
        return f"{notice} · {base}" if notice else base
    if state == "processing":
        return "در حال آماده‌سازی متن نهایی… (فقط پیش‌نمایش)"
    if state == "done":
        return f"این پنجره فقط پیش‌نمایش است · شروع دوباره: {shortcut or 'Alt+X'}"
    if state == "error":
        return error or "سرویس تبدیل گفتار در دسترس نیست"
    return ""


def palette_key_for(state: str) -> str:
    """Waveform/dot palette key; listening is always the red danger palette."""
    if state == "listening":
        return "danger"
    if state == "processing":
        return "warn"
    if state == "done":
        return "success"
    if state == "error":
        return "danger"
    return "muted"


def rtl_default() -> None:
    try:
        Gtk.Widget.set_default_direction(Gtk.TextDirection.RTL)
    except Exception:
        pass


def _css_for(theme_name: str) -> str:
    template = _CSS_PATH.read_text(encoding="utf-8")
    theme = THEMES.get(theme_name, THEMES["dark"])
    css = template
    for key, value in theme.items():
        css = css.replace("{{" + key + "}}", value)
    return css


HIDDEN_OPACITY = 0.012  # keep surface mapped but invisible; 0.0 unmaps and remaps focus


class Hud:
    """Focus-less floating card that mirrors the controller state.

    GNOME Wayland focuses newly mapped toplevels even with ``focusable=False``.
    To avoid stealing keyboard focus from the target app, the HUD surface is
    mapped once at daemon startup (transparent) and shown/hidden by changing
    its opacity; an already-mapped surface is never re-activated.
    """

    def __init__(
        self,
        app: Gtk.Application,
        shortcut: str = "Alt+X",
        preview: bool = False,
        trigger_mode: str = "hold",
        language_chip: str = "fa+en",
    ):
        self.app = app
        self.shortcut = shortcut
        self.trigger_mode = trigger_mode if trigger_mode in ("hold", "toggle") else "hold"
        self._language_chip = language_chip or "fa+en"
        self._auto_english = True
        self.preview = preview
        self._state = "idle"
        self._text = ""
        self._started_at: float | None = None
        self._animations_enabled = True
        try:
            settings = Gtk.Settings.get_default()
            if settings is not None:
                self._animations_enabled = bool(settings.get_property("gtk-enable-animations"))
        except Exception:
            self._animations_enabled = True

        self.win = Gtk.Window(
            application=app,
            title="PersianDictationPreview" if preview else "Persian Dictation",
            default_width=640 if preview else 600,
        )
        self.win.set_decorated(False)
        self.win.set_resizable(False)
        self.win.set_focusable(False)
        self.win.set_focus_on_click(False)
        self.win.add_css_class("hud-window")
        if preview:
            self.win.add_css_class("preview")
            self.win.set_default_size(640, 360)

        self.root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.root.add_css_class("hud-root")
        if preview:
            self.root.add_css_class("preview-root")

        self.card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.card.add_css_class("hud-card")
        self.card.set_size_request(560, -1)
        self.root.append(self.card)

        # header
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=9)
        header.add_css_class("hud-header")
        self.dot = Gtk.Box()
        self.dot.add_css_class("dot")
        self.dot.set_size_request(10, 10)
        self.dot.set_valign(Gtk.Align.CENTER)
        self.dot.set_halign(Gtk.Align.CENTER)
        self.title = Gtk.Label(label="در حال ضبط…")
        self.title.add_css_class("hud-title")
        self.title.set_xalign(0.0)
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        self.chip_lang = Gtk.Label(label=self._language_chip)
        self.chip_lang.set_direction(Gtk.TextDirection.LTR)
        self.chip_lang.add_css_class("chip")
        self.chip_lang.add_css_class("chip-accent")
        self.chip_key = Gtk.Label(label=shortcut)
        self.chip_key.add_css_class("chip")
        self.chip_key.add_css_class("chip-key")
        self.chip_key.set_direction(Gtk.TextDirection.LTR)
        header.append(self.dot)
        header.append(self.title)
        header.append(spacer)
        header.append(self.chip_lang)
        header.append(self.chip_key)
        self.card.append(header)

        # waveform
        self.wave = Gtk.DrawingArea()
        self.wave.set_content_height(38)
        self.wave.set_hexpand(True)
        self.wave.add_css_class("hud-wave")
        self.wave.set_draw_func(self._draw_wave)
        self.card.append(self.wave)

        # transcript
        self.overlay = Gtk.Overlay()
        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scrolled.set_min_content_height(76)
        self.scrolled.set_max_content_height(168)
        self.scrolled.set_propagate_natural_height(True)
        self.scrolled.add_css_class("hud-scroll")
        self.textview = Gtk.TextView()
        self.textview.set_editable(False)
        self.textview.set_cursor_visible(False)
        self.textview.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.textview.set_focusable(False)
        self.textview.set_can_target(False)
        self.textview.set_cursor_visible(False)
        self.textview.set_direction(Gtk.TextDirection.RTL)
        self.textview.set_top_margin(2)
        self.textview.set_bottom_margin(2)
        self.textview.set_left_margin(2)
        self.textview.set_right_margin(2)
        self.textview.add_css_class("hud-text")
        self.buffer = self.textview.get_buffer()
        self.body_tag = Gtk.TextTag.new("hud-body")
        self.body_tag.set_property("family", "Vazirmatn")
        self.body_tag.set_property("size-points", 14.0)
        self.body_tag.set_property("pixels-below-lines", 3)
        self.buffer.get_tag_table().add(self.body_tag)
        self.scrolled.set_child(self.textview)
        self.overlay.set_child(self.scrolled)
        self.placeholder = Gtk.Label(label="شروع به صحبت کنید…")
        self.placeholder.add_css_class("hud-placeholder")
        self.placeholder.set_halign(Gtk.Align.START)
        self.placeholder.set_valign(Gtk.Align.START)
        self.placeholder.set_hexpand(True)
        self.placeholder.set_xalign(0.0)
        self.placeholder.set_wrap(True)
        self.overlay.add_overlay(self.placeholder)
        self.card.append(self.overlay)

        # footer
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        footer.add_css_class("hud-footer")
        self.hint = Gtk.Label(label="")
        self.hint.add_css_class("hud-hint")
        self.hint.set_hexpand(True)
        self.hint.set_xalign(0.0)
        self.hint.set_halign(Gtk.Align.FILL)
        self.hint.set_wrap(True)
        self.hint.set_natural_wrap_mode(Gtk.NaturalWrapMode.WORD)
        self.timer = Gtk.Label(label="00:00")
        self.timer.add_css_class("hud-timer")
        self.timer.set_direction(Gtk.TextDirection.LTR)
        self.timer.set_valign(Gtk.Align.START)
        footer.append(self.hint)
        footer.append(self.timer)
        self.card.append(footer)

        self.win.set_child(self.root)

        self.provider: Gtk.CssProvider | None = None
        self._apply_theme()
        try:
            self.style_manager = Adw.StyleManager.get_default()
            self.style_manager.connect("notify::dark", self._on_theme_changed)
            self._on_theme_changed(self.style_manager)
        except Exception:
            self.style_manager = None

        self.wave.add_tick_callback(self._on_tick)
        GLib.timeout_add(250, self._update_timer)
        self.win.set_visible(False)
        if preview:
            self.win.present()
        else:
            self.win.set_opacity(HIDDEN_OPACITY)
            self.win.present()

    # -- theming ----------------------------------------------------------
    def _theme_name(self) -> str:
        if self.preview:
            import os

            env_theme = os.environ.get("PERSIAN_DICTATION_PREVIEW_THEME")
            if env_theme in ("dark", "light"):
                return env_theme
        try:
            if self.style_manager is not None:
                return "dark" if self.style_manager.get_dark() else "light"
        except Exception:
            pass
        return "dark"

    def _apply_theme(self) -> None:
        css = _css_for(self._theme_name())
        provider = Gtk.CssProvider()
        try:
            provider.load_from_data(css, -1)
        except TypeError:
            provider.load_from_data(css.encode("utf-8"))
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
            )
        self.provider = provider

    def _on_theme_changed(self, *_args) -> None:
        import warnings

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                self._apply_theme()
            except Exception:
                pass

    # -- public API -------------------------------------------------------
    def show(self) -> None:
        if self.preview:
            if not self.win.get_visible():
                self.win.present()
        else:
            self.win.set_opacity(1.0)

    def hide(self) -> None:
        if self.preview:
            if self.win.get_visible():
                self.win.set_visible(False)
        else:
            self.win.set_opacity(HIDDEN_OPACITY)

    def update(self, payload: dict) -> None:
        state = payload.get("state", "idle")
        text = payload.get("text", "") or ""
        error = payload.get("error", "") or ""
        notice = payload.get("notice", "") or ""
        if state == "idle":
            self._state = "idle"
            self._text = ""
            self.hide()
            return
        prev_state = self._state
        self._state = state
        self._set_title_and_hint(state, text, error, notice)
        self._set_text(text, state, error)
        self._set_dot(state)
        if state == "listening" and prev_state != "listening":
            self._started_at = time.monotonic()
        if state != "listening":
            self._started_at = None
        self.scrolled.set_visible(True)
        self.textview.set_visible(True)
        self.show()
        self.wave.queue_draw()

    def _set_dot(self, state: str) -> None:
        for cls in ("listening", "processing", "done", "error"):
            self.dot.remove_css_class(cls)
        if state in ("listening", "processing", "done", "error"):
            self.dot.add_css_class(state)

    def _set_title_and_hint(self, state: str, text: str, error: str, notice: str) -> None:
        for cls in ("success", "error", "listening"):
            self.title.remove_css_class(cls)
            self.hint.remove_css_class(cls)
        self.hint.remove_css_class("warn")
        timer_visible = state == "listening"
        self.timer.set_visible(timer_visible)
        self.title.set_text(hud_title(state, text))
        self.hint.set_text(hud_hint(state, self.trigger_mode, self.shortcut, notice, error))
        if state == "listening":
            if notice:
                self.hint.add_css_class("warn")
            self.title.add_css_class("listening")
        elif state == "done":
            self.title.add_css_class("success")
        elif state == "error":
            self.title.add_css_class("error")
            self.hint.add_css_class("error")

    def _set_text(self, text: str, state: str, error: str) -> None:
        if state == "error":
            self.scrolled.add_css_class("error")
        else:
            self.scrolled.remove_css_class("error")
        if text != self._text:
            self._text = text
            self.buffer.set_text(text, -1)
            if text:
                self.buffer.apply_tag(self.body_tag, self.buffer.get_start_iter(), self.buffer.get_end_iter())
            GLib.idle_add(self._scroll_to_end)
        empty = not text
        self.placeholder.set_visible(empty)
        if empty:
            if state == "listening":
                self.placeholder.set_text("شروع به صحبت کنید…")
                self.placeholder.remove_css_class("error")
            elif state == "processing":
                self.placeholder.set_text("در حال پردازش گفتار…")
                self.placeholder.remove_css_class("error")
            elif state == "done":
                self.placeholder.set_text("چیزی شنیده نشد")
                self.placeholder.remove_css_class("error")
            else:
                self.placeholder.set_text("متنی دریافت نشد")
                self.placeholder.add_css_class("error")

    def set_auto_english(self, enabled: bool) -> None:
        self._auto_english = bool(enabled)

    def set_language_chip(self, text: str) -> None:
        self._language_chip = str(text or "fa")
        if hasattr(self, "chip_lang"):
            self.chip_lang.set_text(self._language_chip)

    def set_shortcut(self, label: str) -> None:
        self.shortcut = str(label or "Alt+X")
        if hasattr(self, "chip_key"):
            self.chip_key.set_text(self.shortcut)
        if self._state in ("listening", "processing", "done", "error"):
            self.hint.set_text(
                hud_hint(self._state, self.trigger_mode, self.shortcut, "", "")
            )

    def set_trigger_mode(self, mode: str) -> None:
        self.trigger_mode = mode if mode in ("hold", "toggle") else "hold"
        if self._state in ("listening", "processing", "done", "error"):
            self.hint.set_text(
                hud_hint(self._state, self.trigger_mode, self.shortcut, "", "")
            )

    def is_display_only(self) -> bool:
        """Return True when the HUD contains no editable/focusable text widget.

        The HUD is strictly a read-only preview; dictated text is inserted into
        the externally focused application, never into this window.
        """
        try:
            if self.win.get_focusable():
                return False
            if self.textview.get_editable():
                return False
            if self.textview.get_cursor_visible():
                return False
            if self.textview.get_focusable():
                return False
            if self.textview.get_can_target():
                return False
        except Exception:
            return False

        def walk(widget):
            yield widget
            child = widget.get_first_child() if hasattr(widget, "get_first_child") else None
            while child is not None:
                yield from walk(child)
                child = child.get_next_sibling()

        for widget in walk(self.win):
            if isinstance(widget, (Gtk.Entry, Gtk.Text, Gtk.SearchEntry, Gtk.PasswordEntry)):
                return False
        return True

    def _scroll_to_end(self) -> bool:
        adj = self.scrolled.get_vadjustment()
        if adj is not None:
            adj.set_value(max(0.0, adj.get_upper() - adj.get_page_size()))
        return False

    def _update_timer(self) -> bool:
        if self._state == "listening" and self._started_at is not None:
            elapsed = max(0, int(time.monotonic() - self._started_at))
            self.timer.set_text(f"{elapsed // 60:02d}:{elapsed % 60:02d}")
        return True

    # -- waveform ---------------------------------------------------------
    def _palette_key(self) -> str:
        return palette_key_for(self._state)

    def _draw_wave(self, area: Gtk.DrawingArea, cr, width: int, height: int) -> None:
        theme = THEMES[self._theme_name()]
        color = theme.get(self._palette_key(), theme["accent"])
        rgb = _hex_to_rgb(color)
        alpha = 0.95 if self._state in ("listening", "processing") else 0.75
        bars = 37
        gap = 3.0
        bar_w = 3.0
        total_w = bars * bar_w + (bars - 1) * (gap + bar_w)
        total_w = min(total_w, max(40.0, width - 8.0))
        step = total_w / bars
        mid = height / 2.0
        t = time.monotonic()
        cr.set_line_cap(1)  # cairo.LINE_CAP_ROUND
        cr.set_line_width(bar_w)
        cr.set_source_rgba(rgb[0], rgb[1], rgb[2], alpha)
        for i in range(bars):
            x = (width - total_w) / 2.0 + step * (i + 0.5)
            envelope = 0.35 + 0.65 * math.sin(math.pi * (i + 0.5) / bars)
            if self._state == "listening":
                phase = t * 6.0 - i * 0.55
                amp = 0.5 + 0.5 * math.sin(phase)
                amp2 = 0.5 + 0.5 * math.sin(phase * 0.63 + 1.7)
                h = (3.0 + 26.0 * envelope * (0.55 * amp + 0.45 * amp2))
            elif self._state == "processing":
                amp = 0.35 + 0.35 * math.sin(t * 2.4 - i * 0.35)
                h = 4.0 + 15.0 * envelope * amp
            elif self._state == "done":
                h = 3.0 + 5.0 * envelope
            elif self._state == "error":
                h = 3.0
            else:
                h = 3.0
            h = max(3.0, min(height - 6.0, h))
            cr.move_to(x, mid - h / 2.0)
            cr.line_to(x, mid + h / 2.0)
            cr.stroke()

    def _on_tick(self, widget: Gtk.DrawingArea, clock) -> bool:
        if self._state == "listening":
            if self._animations_enabled:
                pulse = 0.55 + 0.45 * (0.5 + 0.5 * math.sin(time.monotonic() * 6.0))
                self.dot.set_opacity(pulse)
                widget.queue_draw()
            else:
                self.dot.set_opacity(1.0)
        elif self._state == "processing" and self._animations_enabled:
            self.dot.set_opacity(1.0)
            widget.queue_draw()
        return True


def _hex_to_rgb(color: str) -> tuple[float, float, float]:
    color = color.strip()
    if color.startswith("#") and len(color) == 7:
        return (
            int(color[1:3], 16) / 255.0,
            int(color[3:5], 16) / 255.0,
            int(color[5:7], 16) / 255.0,
        )
    return (0.45, 0.65, 1.0)
