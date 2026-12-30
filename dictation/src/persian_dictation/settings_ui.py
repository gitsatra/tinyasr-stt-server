"""Settings and about windows (GTK4 + libadwaita).

The UI is English-first, uses instant-save rows for every setting, and lists
all TinyASR language packs with download state/progress.  Pure helper
functions at the top are importable without a display for unit tests.
"""

from __future__ import annotations

import subprocess
import threading
import time
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from . import APP_NAME, __version__  # noqa: E402
from .client import TranscriptionClient, build_endpoint  # noqa: E402
from .config import ConfigStore  # noqa: E402
from .installer import binding_display  # noqa: E402

PACK_NAMES: dict[str, str] = {
    "am": "Amharic",
    "ar": "Arabic",
    "be": "Belarusian",
    "bg-sr-hr-bs-sl-mk": "South Slavic",
    "bn": "Bengali",
    "el": "Greek",
    "en-es-it-pt": "English / Romance",
    "en-fa": "English + Persian",
    "en-km": "English + Khmer",
    "en-ru-uk": "English + Russian/Ukrainian",
    "fa": "Persian",
    "fr-de": "French + German",
    "gu-bn-pa-si-or-as": "Indic (west/east)",
    "he": "Hebrew",
    "hi-mr-ur": "Hindi / Marathi / Urdu",
    "hu-fi-et": "Hungarian / Finnish / Estonian",
    "id-ms": "Indonesian / Malay",
    "ja": "Japanese",
    "ka-hy": "Georgian / Armenian",
    "kk-ky": "Kazakh / Kyrgyz",
    "ko": "Korean",
    "ku": "Kurdish",
    "lt-lv": "Lithuanian / Latvian",
    "mn": "Mongolian",
    "my": "Burmese",
    "nl-sv-no-da-is-af": "North Germanic",
    "pl-cs-sk": "Polish / Czech / Slovak",
    "ro-sq": "Romanian / Albanian",
    "ta-te-kn-ml": "South Indian",
    "tg": "Tajik",
    "th-lo": "Thai / Lao",
    "tk": "Turkmen",
    "tr-az": "Turkish / Azerbaijani",
    "tt-ba": "Tatar / Bashkir",
    "uz": "Uzbek",
    "vi": "Vietnamese",
    "yue": "Cantonese",
    "zh": "Chinese",
}

FALLBACK_LANGUAGE_CODES = [
    "fa", "en", "ar", "ru", "uk", "tr", "az", "de", "fr", "es", "it", "pt",
    "zh", "ja", "ko", "hi", "ur", "he", "el", "id", "ms", "vi", "th", "nl",
]

TRIGGER_MODES = [("hold", "Hold to talk (Alt+X)"), ("toggle", "Toggle (Alt+X)")]
TYPING_MODES = [
    ("incremental", "Incremental live draft"),
    ("paste", "Paste at end"),
]


def format_size_mb(size: Any) -> str:
    try:
        value = float(size or 0)
    except (TypeError, ValueError):
        return "—"
    if value <= 0:
        return "—"
    return f"{value / (1024 * 1024):.1f} MB"


def pack_display_name(pack_id: str) -> str:
    name = PACK_NAMES.get(pack_id)
    return f"{name} ({pack_id})" if name else pack_id


def download_percent(entry: dict) -> int:
    raw = entry.get("progress")
    if raw is None and isinstance(entry.get("download"), dict):
        raw = entry["download"].get("progress")
    try:
        value = float(raw or 0.0)
    except (TypeError, ValueError):
        value = 0.0
    if 0.0 < value <= 1.0:
        value *= 100.0
    return max(0, min(100, int(round(value))))


def language_row_summary(entry: dict) -> str:
    parts = [format_size_mb(entry.get("size"))]
    if entry.get("installed"):
        parts.append("Installed")
    if entry.get("loaded"):
        parts.append("Loaded")
    status = str(entry.get("download_status") or "idle")
    if status == "downloading":
        parts.append(language_progress_label(entry))
    elif status == "error":
        parts.append("Download failed")
    elif status == "done" and not entry.get("installed"):
        parts.append("Installed")
    elif not entry.get("installed"):
        parts.append("Not installed")
    return " · ".join(parts)


def language_progress_label(entry: dict) -> str:
    status = str(entry.get("download_status") or "")
    if status == "downloading":
        return f"Downloading… {download_percent(entry)}%"
    if status == "error":
        return str(entry.get("error") or "Download failed")
    if status == "done":
        return "Downloaded"
    return ""


def language_codes_from_entries(entries: list[dict]) -> list[str]:
    codes: set[str] = set()
    for entry in entries:
        for code in entry.get("languages") or []:
            if code and code != "en":
                codes.add(str(code))
    for code in ("fa", "en", "ar", "ru"):
        codes.add(code)
    return sorted(codes)


def combo_preview(cfg: dict) -> str:
    base = str(cfg.get("language") or "fa").strip().lower() or "fa"
    parts = [base]
    for item in cfg.get("extra_languages") or []:
        token = str(item).strip().lower()
        if token and token not in parts and token != "en":
            parts.append(token)
    if bool(cfg.get("auto_english", True)) and base != "en" and not base.startswith("en-") and "en" not in parts:
        parts.append("en")
    return "+".join(parts)


def parse_pactl_sources(text: str) -> list[dict[str, str]]:
    """Parse ``pactl list short sources`` lines into id/name/driver dicts."""
    out: list[dict[str, str]] = []
    for line in (text or "").splitlines():
        parts = line.strip().split("\t")
        if len(parts) < 2:
            parts = line.strip().split(None, 2)
        if len(parts) < 2:
            continue
        source_id = parts[0].strip()
        if not source_id.isdigit():
            continue
        rest = parts[1].strip()
        driver = parts[2].strip() if len(parts) > 2 else ""
        out.append({"id": source_id, "name": rest, "driver": driver})
    return out


def mic_options_from_text(text: str, current: str = "") -> list[tuple[str, str]]:
    """Return (device_id, label) pairs for the microphone ComboRow."""
    options: list[tuple[str, str]] = [("", "System default microphone")]
    seen: set[str] = set()
    for item in parse_pactl_sources(text):
        name = item["name"]
        if not name or name in seen or name.endswith(".monitor"):
            continue
        seen.add(name)
        label = name
        options.append((name, label))
    current = (current or "").strip()
    if current and current not in seen:
        options.append((current, f"{current} (unavailable)"))
    return options


def read_mic_options(current: str = "") -> list[tuple[str, str]]:
    try:
        res = subprocess.run(
            ["pactl", "list", "short", "sources"],
            capture_output=True, text=True, timeout=3,
        )
        text = res.stdout if res.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        text = ""
    return mic_options_from_text(text, current)


def _set_combo_options(row: Adw.ComboRow, labels: list[str], selected: int) -> None:
    row.set_model(Gtk.StringList.new(labels))
    if labels:
        row.set_selected(max(0, min(selected, len(labels) - 1)))


class SettingsDialog:
    def __init__(
        self,
        app: Gtk.Application,
        store: ConfigStore,
        on_saved,
        health_check=None,
        hotkey_label: str = "Alt+X",
        client: Any | None = None,
    ) -> None:
        self.app = app
        self.store = store
        self.on_saved = on_saved
        self.health_check = health_check
        self.hotkey_label = hotkey_label
        self.client = client
        self._loading = False
        self._languages: list[dict] = []
        self._language_rows: dict[str, dict[str, Any]] = {}
        self._base_codes: list[str] = list(FALLBACK_LANGUAGE_CODES)
        self._mic_options: list[tuple[str, str]] = [("", "System default microphone")]
        self._extra_options: list[tuple[str, str]] = [("", "None")]
        self._languages_status = "Loading language packs…"

        self.win = Adw.PreferencesWindow(
            application=app,
            title="Persian Dictation Settings",
            default_width=780,
            default_height=900,
        )
        self.win.set_modal(False)
        self.win.connect("close-request", self._on_close)
        self.win.connect("show", lambda *_: self.refresh())

        self.page = Adw.PreferencesPage()
        self.page.set_title("Dictation")
        self.page.set_icon_name("emblem-system-symbolic")
        self.win.add(self.page)

        self._build_dictation_group()
        self._build_service_group()
        self._build_languages_group()
        self._build_about_group()

    # -- UI construction --------------------------------------------------
    def _build_dictation_group(self) -> None:
        group = Adw.PreferencesGroup(
            title="Dictation",
            description="Live speech-to-text with automatic mixed English recognition.",
        )
        self.page.add(group)

        self.switch_auto = Adw.SwitchRow(
            title="Detect English words while speaking another language",
            subtitle="Automatic mixed recognition — default ON; no word list needed.",
        )
        self.switch_auto.connect("notify::active", lambda row, _pspec=None: self._save("auto_english", bool(row.get_active())))
        group.add(self.switch_auto)

        self.switch_shortcut = Adw.SwitchRow(
            title="Enable global shortcut",
            subtitle="Hold or toggle Alt+X while dictating; turning this off releases the shortcut.",
        )
        self.switch_shortcut.connect("notify::active", lambda row, _pspec=None: self._save("shortcut_enabled", bool(row.get_active())))
        group.add(self.switch_shortcut)

        self.row_trigger = Adw.ComboRow(title="Shortcut mode", subtitle="How Alt+X starts and stops dictation")
        _set_combo_options(self.row_trigger, [label for _, label in TRIGGER_MODES], 0)
        self.row_trigger.connect("notify::selected", self._on_trigger_changed)
        group.add(self.row_trigger)

        self.row_base = Adw.ComboRow(title="Base language", subtitle="Language you primarily speak")
        _set_combo_options(self.row_base, [pack_display_name(c) for c in self._base_codes], 0)
        self.row_base.connect("notify::selected", self._on_base_changed)
        group.add(self.row_base)

        self.row_extra = Adw.ComboRow(title="Additional language", subtitle="Optional second language to merge (besides English)")
        _set_combo_options(self.row_extra, ["None"], 0)
        self.row_extra.connect("notify::selected", self._on_extra_changed)
        group.add(self.row_extra)

        self.row_combo = Adw.ActionRow(
            title="Active language combination",
            subtitle="Sent to the local TinyASR service as model pack combination",
        )
        self.row_combo.set_icon_name("preferences-desktop-locale-symbolic")
        self.label_combo = Gtk.Label(label="fa+en")
        self.label_combo.add_css_class("dim-label")
        self.label_combo.set_direction(Gtk.TextDirection.LTR)
        self.label_combo.set_valign(Gtk.Align.CENTER)
        self.row_combo.add_suffix(self.label_combo)
        group.add(self.row_combo)

        self.row_typing = Adw.ComboRow(title="Live typing", subtitle="Incremental updates the focused field as you speak")
        _set_combo_options(self.row_typing, [label for _, label in TYPING_MODES], 0)
        self.row_typing.connect("notify::selected", self._on_typing_changed)
        group.add(self.row_typing)

        self.row_mic = Adw.ComboRow(title="Microphone", subtitle="Input source used for recording")
        _set_combo_options(self.row_mic, ["System default microphone"], 0)
        self.row_mic.connect("notify::selected", self._on_mic_changed)
        group.add(self.row_mic)

        self.switch_autostart = Adw.SwitchRow(
            title="Start automatically at login",
            subtitle="Keeps the dictation daemon ready in the background",
        )
        self.switch_autostart.connect("notify::active", lambda row, _pspec=None: self._save("autostart", bool(row.get_active())))
        group.add(self.switch_autostart)

        self.switch_sound = Adw.SwitchRow(
            title="Sound feedback",
            subtitle="Play a short sound when recording starts or finishes",
        )
        self.switch_sound.connect("notify::active", lambda row, _pspec=None: self._save("sound_feedback", bool(row.get_active())))
        group.add(self.switch_sound)

        self.switch_notify = Adw.SwitchRow(
            title="Desktop notifications",
            subtitle="Show a status notification (never the transcript text)",
        )
        self.switch_notify.connect("notify::active", lambda row, _pspec=None: self._save("notifications", bool(row.get_active())))
        group.add(self.switch_notify)

        self.switch_hud = Adw.SwitchRow(
            title="Show preview overlay (optional)",
            subtitle="Off by default; tray-only status is enough. Turning it on maps a focus-less preview window.",
        )
        self.switch_hud.connect("notify::active", lambda row, _pspec=None: self._save("show_hud", bool(row.get_active())))
        group.add(self.switch_hud)

        self.row_hotkey = Adw.ActionRow(
            title="Global shortcut key",
            subtitle="Edit the custom shortcut in GNOME Settings → Keyboard → Custom Shortcuts if needed",
        )
        self.row_hotkey.set_icon_name("input-keyboard-symbolic")
        self.chip_hotkey = Gtk.Label(label=self.hotkey_label)
        self.chip_hotkey.add_css_class("dim-label")
        self.chip_hotkey.set_direction(Gtk.TextDirection.LTR)
        self.chip_hotkey.set_valign(Gtk.Align.CENTER)
        self.row_hotkey.add_suffix(self.chip_hotkey)
        group.add(self.row_hotkey)

    def _build_service_group(self) -> None:
        group = Adw.PreferencesGroup(
            title="Service",
            description="Shared local TinyASR service on 127.0.0.1:18765.",
        )
        self.page.add(group)
        self.url_row = Adw.EntryRow(title="Service URL")
        self.url_row.set_show_apply_button(True)
        self.url_row.connect("apply", self._on_url_apply)
        self.url_row.connect("activate", self._on_url_apply)
        group.add(self.url_row)

        self.service_row = Adw.ActionRow(
            title="Service status",
            subtitle="Tap Check to query /health",
        )
        self.service_row.set_icon_name("network-server-symbolic")
        self.check_btn = Gtk.Button(label="Check")
        self.check_btn.set_valign(Gtk.Align.CENTER)
        self.check_btn.connect("clicked", self._on_check_service)
        self.service_row.add_suffix(self.check_btn)
        group.add(self.service_row)

    def _build_languages_group(self) -> None:
        group = Adw.PreferencesGroup(
            title="Languages",
            description="All 38 TinyASR packs. Downloads verify SHA-256 and stay local. At most 2 models stay loaded in memory.",
        )
        self.page.add(group)

        self.lang_status_row = Adw.ActionRow(
            title="Language packs",
            subtitle=self._languages_status,
        )
        self.lang_status_row.set_icon_name("folder-download-symbolic")
        self.refresh_btn = Gtk.Button(label="Refresh")
        self.refresh_btn.set_valign(Gtk.Align.CENTER)
        self.refresh_btn.connect("clicked", lambda *_: self._refresh_languages_async())
        self.lang_status_row.add_suffix(self.refresh_btn)
        group.add(self.lang_status_row)

        self.lang_list = Gtk.ListBox()
        self.lang_list.add_css_class("boxed-list")
        self.lang_list.set_selection_mode(Gtk.SelectionMode.NONE)
        group.add(self.lang_list)

    def _build_about_group(self) -> None:
        group = Adw.PreferencesGroup(title="How to use and privacy")
        self.page.add(group)
        howto = Adw.ActionRow(
            title="Dictating anywhere",
            subtitle=(
                "Hold Alt+X to record and release to finish (or switch to Toggle in Shortcut mode). "
                "The tray icon shows status by default with no extra window; the optional preview "
                "overlay is off unless enabled. Text is inserted only into the app that currently "
                "has focus. Cancel removes the draft."
            ),
        )
        howto.set_subtitle_lines(5)
        group.add(howto)
        privacy = Adw.ActionRow(
            title="Privacy",
            subtitle="No audio or transcript is stored on disk. Audio is sent only to the local loopback service.",
        )
        privacy.set_icon_name("channel-secure-symbolic")
        group.add(privacy)
        version_row = Adw.ActionRow(
            title=f"{APP_NAME} {__version__}",
            subtitle="Persian/English live dictation backed by TinyASR",
        )
        version_row.set_icon_name("audio-input-microphone-symbolic")
        group.add(version_row)

    # -- lifecycle --------------------------------------------------------
    def _on_close(self, *_args) -> bool:
        self.win.set_visible(False)
        return True

    def present(self, _parent=None) -> None:
        self.refresh()
        self.win.present()
        self._refresh_languages_async()

    def refresh_config(self) -> None:
        self.refresh()

    def refresh(self) -> None:
        self._loading = True
        try:
            cfg = self.store.load_config()
            self.switch_auto.set_active(bool(cfg.get("auto_english", True)))
            self.switch_shortcut.set_active(bool(cfg.get("shortcut_enabled", True)))
            mode_idx = 0 if cfg.get("trigger_mode", "hold") == "hold" else 1
            _set_combo_options(self.row_trigger, [label for _, label in TRIGGER_MODES], mode_idx)
            codes = list(self._base_codes)
            base = str(cfg.get("language") or "fa")
            if base not in codes:
                codes.insert(0, base)
            self._base_codes = codes
            _set_combo_options(self.row_base, [pack_display_name(c) for c in codes], codes.index(base))
            self._update_extra_options(base, cfg)
            self._update_mic_options(str(cfg.get("microphone") or ""))
            typing_idx = 0 if cfg.get("typing_mode", "incremental") == "incremental" else 1
            _set_combo_options(self.row_typing, [label for _, label in TYPING_MODES], typing_idx)
            self.switch_autostart.set_active(bool(cfg.get("autostart", True)))
            self.switch_sound.set_active(bool(cfg.get("sound_feedback", False)))
            self.switch_notify.set_active(bool(cfg.get("notifications", False)))
            self.switch_hud.set_active(bool(cfg.get("show_hud", False)))
            self.url_row.set_text(str(cfg.get("service_url", "")))
            self.label_combo.set_text(combo_preview(cfg))
            self.chip_hotkey.set_text(binding_display(str(cfg.get("hotkey_label") or "Alt+X")))
            self.hotkey_label = str(cfg.get("hotkey_label") or "Alt+X")
        finally:
            self._loading = False

    def _update_extra_options(self, base: str, cfg: dict) -> None:
        current = ""
        extras = [str(x) for x in (cfg.get("extra_languages") or []) if x]
        if extras:
            current = extras[0]
        options: list[tuple[str, str]] = [("", "None")]
        for code in self._base_codes:
            if code == base or code == "en":
                continue
            options.append((code, pack_display_name(code)))
        self._extra_options = options
        labels = [label for _, label in options]
        idx = next((i for i, (code, _) in enumerate(options) if code == current), 0)
        _set_combo_options(self.row_extra, labels, idx)

    def _update_mic_options(self, current: str) -> None:
        options = read_mic_options(current)
        self._mic_options = options
        labels = [label for _, label in options]
        idx = next((i for i, (device, _) in enumerate(options) if device == current), 0)
        _set_combo_options(self.row_mic, labels, idx)

    # -- saving -----------------------------------------------------------
    def _notify_saved(self) -> None:
        try:
            self.on_saved()
        except Exception:
            pass

    def _save(self, key: str, value: Any) -> None:
        if self._loading:
            return
        cfg = self.store.update_config(**{key: value})
        self.label_combo.set_text(combo_preview(cfg))
        self._notify_saved()

    # -- row handlers -----------------------------------------------------
    def _on_trigger_changed(self, row, _pspec=None) -> None:
        idx = int(row.get_selected())
        if idx < len(TRIGGER_MODES):
            self._save("trigger_mode", TRIGGER_MODES[idx][0])

    def _on_typing_changed(self, row, _pspec=None) -> None:
        idx = int(row.get_selected())
        if idx < len(TYPING_MODES):
            self._save("typing_mode", TYPING_MODES[idx][0])

    def _on_base_changed(self, row, _pspec=None) -> None:
        if self._loading:
            return
        idx = int(row.get_selected())
        if not (0 <= idx < len(self._base_codes)):
            return
        base = self._base_codes[idx]
        cfg = self.store.load_config()
        extras = [x for x in (cfg.get("extra_languages") or []) if x and x != base]
        updated = self.store.update_config(language=base, extra_languages=extras)
        self._loading = True
        try:
            self._update_extra_options(base, updated)
            self._update_mic_options(str(updated.get("microphone") or ""))
        finally:
            self._loading = False
        self.label_combo.set_text(combo_preview(updated))
        self._notify_saved()

    def _on_extra_changed(self, row, _pspec=None) -> None:
        if self._loading:
            return
        idx = int(row.get_selected())
        if not (0 <= idx < len(self._extra_options)):
            return
        code = self._extra_options[idx][0]
        cfg = self.store.load_config()
        extras = [code] if code else []
        updated = self.store.update_config(extra_languages=extras)
        self.label_combo.set_text(combo_preview(updated))
        self._notify_saved()

    def _on_mic_changed(self, row, _pspec=None) -> None:
        if self._loading:
            return
        idx = int(row.get_selected())
        if not (0 <= idx < len(self._mic_options)):
            return
        self._save("microphone", self._mic_options[idx][0])

    def _on_url_apply(self, *_args) -> None:
        if self._loading:
            return
        url = self.url_row.get_text().strip()
        try:
            build_endpoint(url)
        except ValueError as exc:
            self.service_row.set_title("Invalid service URL")
            self.service_row.set_subtitle(f"Must be an http:// URL ({exc})")
            return
        self.service_row.set_title("Service status")
        self._save("service_url", url)
        self._refresh_languages_async()

    # -- service check ----------------------------------------------------
    def _on_check_service(self, *_args) -> None:
        self.service_row.set_subtitle("Checking…")
        if self.health_check is None:
            def fallback():
                try:
                    client = self.client or TranscriptionClient(
                        base_url=self.store.load_config().get("service_url", "http://127.0.0.1:18765/v1")
                    )
                    return client.health(timeout=3.0)
                except Exception:
                    return None

            self.health_check = fallback

        def worker() -> None:
            try:
                health = self.health_check()
                ok = isinstance(health, dict) and health.get("status") == "ok"
                model = health.get("model", "fa") if isinstance(health, dict) else ""
                packs = health.get("packs", 0) if isinstance(health, dict) else 0
                msg = f"Service is healthy (model {model}, {packs} packs)" if ok else "Unexpected response from service"
            except Exception:
                msg = "Service is not reachable"

            def update() -> bool:
                self.service_row.set_subtitle(msg)
                return False

            GLib.idle_add(update)

        threading.Thread(target=worker, daemon=True).start()

    # -- languages --------------------------------------------------------
    def _language_client(self) -> TranscriptionClient:
        if self.client is not None:
            return self.client
        cfg = self.store.load_config()
        return TranscriptionClient(
            base_url=cfg.get("service_url", "http://127.0.0.1:18765/v1"),
            language=cfg.get("language", "fa"),
        )

    def _refresh_languages_async(self) -> None:
        self.lang_status_row.set_subtitle("Loading language packs…")

        def worker() -> None:
            try:
                data = self._language_client().list_languages()
                entries = data.get("data", []) if isinstance(data, dict) else []
                loaded = data.get("loaded", []) if isinstance(data, dict) else []
                error = ""
            except Exception as exc:  # noqa: BLE001 - shown in UI
                entries = []
                loaded = []
                error = str(exc)

            def update() -> bool:
                self._apply_languages(entries, error, loaded=loaded)
                return False

            GLib.idle_add(update)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_languages(self, entries: list[dict], error: str = "", *, loaded: Any = None) -> None:
        if error:
            self.lang_status_row.set_subtitle(f"Could not load languages from the local service: {error}")
            return
        self._languages = list(entries)
        codes = language_codes_from_entries(entries)
        if codes and codes != self._base_codes:
            self._base_codes = codes
            self._loading = True
            try:
                cfg = self.store.load_config()
                base = str(cfg.get("language") or "fa")
                if base not in codes:
                    codes = [base] + codes
                    self._base_codes = codes
                _set_combo_options(self.row_base, [pack_display_name(c) for c in codes], codes.index(base))
                self._update_extra_options(base, cfg)
            finally:
                self._loading = False
        installed = sum(1 for e in entries if e.get("installed"))
        downloading = any(e.get("download_status") == "downloading" for e in entries)
        if loaded is None:
            loaded = (
                entries[0].get("loaded")
                if entries and isinstance(entries[0].get("loaded"), list)
                else []
            )
        loaded_names = [str(x) for x in (loaded or []) if x]
        suffix = f" · loaded: {', '.join(loaded_names)}" if loaded_names else ""
        self.lang_status_row.set_subtitle(
            f"{len(entries)} packs · {installed} installed" + (" · download in progress…" if downloading else "") + suffix
        )
        child = self.lang_list.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.lang_list.remove(child)
            child = nxt
        self._language_rows = {}
        for entry in entries:
            self._append_language_row(entry)

    def _append_language_row(self, entry: dict) -> None:
        pack_id = str(entry.get("id") or "")
        row = Adw.ActionRow(title=pack_display_name(pack_id))
        row.set_subtitle(language_row_summary(entry))
        if entry.get("error"):
            row.set_subtitle(f"{language_row_summary(entry)} — {entry.get('error')}")
        button = Gtk.Button()
        button.set_valign(Gtk.Align.CENTER)
        status = entry.get("download_status")
        if entry.get("installed"):
            button.set_label("Installed")
            button.set_sensitive(False)
        elif status == "downloading":
            button.set_label(f"{download_percent(entry)}%")
            button.set_sensitive(False)
        else:
            button.set_label("Retry" if status == "error" else "Download")
            button.add_css_class("suggested-action")
            button.connect("clicked", lambda _btn, pid=pack_id: self._download_language(pid))
        row.add_suffix(button)
        self.lang_list.append(row)
        self._language_rows[pack_id] = {"row": row, "button": button}

    def _download_language(self, pack_id: str) -> None:
        row_info = self._language_rows.get(pack_id)
        if row_info:
            row_info["button"].set_label("Starting…")
            row_info["button"].set_sensitive(False)

        def worker() -> None:
            client = self._language_client()
            try:
                client.download_language(pack_id)
            except Exception as exc:  # noqa: BLE001
                def show_error() -> bool:
                    if pack_id in self._language_rows:
                        self._language_rows[pack_id]["row"].set_subtitle(f"Download failed: {exc}")
                    return False
                GLib.idle_add(show_error)
                return
            while True:
                try:
                    data = client.list_languages()
                    entries = data.get("data", []) if isinstance(data, dict) else []
                    loaded = data.get("loaded", []) if isinstance(data, dict) else []
                    error = ""
                except Exception as exc:  # noqa: BLE001
                    entries = []
                    loaded = []
                    error = str(exc)
                GLib.idle_add(
                    lambda entries=entries, error=error, loaded=loaded: (
                        self._apply_languages(entries, error, loaded=loaded),
                        False,
                    )[1]
                )
                entry = next((e for e in entries if e.get("id") == pack_id), None)
                if entry is None or entry.get("download_status") not in ("downloading",):
                    break
                time.sleep(0.5)

        threading.Thread(target=worker, daemon=True).start()


class AboutWindow:
    def __init__(self, app: Gtk.Application, hotkey_label: str = "Alt+X") -> None:
        self.win = Adw.AboutWindow(
            application=app,
            application_name=APP_NAME,
            application_icon="persian-dictation",
            developer_name="gitsatra",
            version=__version__,
            comments=(
                "Persian/English live dictation backed by a local TinyASR service.\n"
                f"Global shortcut: {hotkey_label}\n"
                "Service: http://127.0.0.1:18765/v1\n"
                "No audio or transcript is stored on disk."
            ),
            website="https://github.com/gitsatra/tinyasr-stt-server",
            license_type=Gtk.License.MIT_X11,
        )
        self.win.set_modal(False)

    def present(self) -> None:
        self.win.present()


def show_about(app: Gtk.Application, hotkey_label: str = "Alt+X") -> AboutWindow:
    win = AboutWindow(app, hotkey_label)
    win.present()
    return win
