"""Configuration persistence (atomic JSON, no transcripts or glossary)."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_DIR = Path(
    os.environ.get("PERSIAN_DICTATION_CONFIG_DIR", Path.home() / ".config" / "persian-dictation")
)
DEFAULT_CACHE_DIR = Path(
    os.environ.get("PERSIAN_DICTATION_CACHE_DIR", Path.home() / ".cache" / "persian-dictation")
)
DEFAULT_SERVICE_URL = "http://127.0.0.1:18765/v1"
DEFAULT_HOTKEY = "<Alt>x"
DEFAULT_HOTKEY_LABEL = "Alt+X"
DEFAULT_TRIGGER_MODE = "hold"
DEFAULT_TYPING_MODE = "incremental"
VALID_TRIGGER_MODES = ("hold", "toggle")
VALID_TYPING_MODES = ("incremental", "paste")
CURRENT_CONFIG_VERSION = 2

DEFAULT_CONFIG: dict[str, Any] = {
    "config_version": CURRENT_CONFIG_VERSION,
    "service_url": DEFAULT_SERVICE_URL,
    "model": "tinyasr",
    "language": "fa",
    "extra_languages": [],
    "auto_english": True,
    "restore_clipboard": True,
    "partial_interval_sec": 0.8,
    "partial_timeout_sec": 15.0,
    "final_timeout_sec": 60.0,
    "min_partial_audio_sec": 0.35,
    "partial_chunk_sec": 2.0,
    "partial_overlap_sec": 0.6,
    "show_hud": False,
    "hotkey": DEFAULT_HOTKEY,
    "hotkey_label": DEFAULT_HOTKEY_LABEL,
    "trigger_mode": DEFAULT_TRIGGER_MODE,
    "shortcut_enabled": True,
    "typing_mode": DEFAULT_TYPING_MODE,
    "microphone": "",
    "autostart": True,
    "sound_feedback": False,
    "notifications": False,
}

OBSOLETE_KEYS = {"convert_english"}


def config_dir() -> Path:
    return Path(os.environ.get("PERSIAN_DICTATION_CONFIG_DIR", str(DEFAULT_CONFIG_DIR)))


def cache_dir() -> Path:
    return Path(os.environ.get("PERSIAN_DICTATION_CACHE_DIR", str(DEFAULT_CACHE_DIR)))


def runtime_dir() -> Path:
    base = Path(os.environ.get("XDG_RUNTIME_DIR", f"/tmp/persian-dictation-{os.getuid()}"))
    return base / "persian-dictation"


def socket_path() -> Path:
    override = os.environ.get("PERSIAN_DICTATION_SOCKET")
    if override:
        return Path(override)
    return runtime_dir() / "daemon.sock"


def state_path() -> Path:
    """Small runtime state file (no transcripts) for top-bar helpers/status."""
    override = os.environ.get("PERSIAN_DICTATION_STATE")
    if override:
        return Path(override)
    return runtime_dir() / "state.json"


def atomic_write_json(path: Path, data: Any) -> None:
    """Write JSON atomically: temp file in the same directory, fsync, rename."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def _read_json(path: Path) -> Any | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return None


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"1", "true", "on", "yes"}:
            return True
        if low in {"0", "false", "off", "no"}:
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_extra_languages(value: Any) -> list[str]:
    if isinstance(value, str):
        items = [p.strip() for p in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = [str(p).strip() for p in value]
    else:
        items = []
    out: list[str] = []
    for item in items:
        token = item.lower().replace("_", "-")
        if token and token not in out:
            out.append(token)
    return out


def normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Merge persisted values with defaults and migrate obsolete settings."""
    raw = raw if isinstance(raw, dict) else {}
    cfg = dict(DEFAULT_CONFIG)
    for key, value in raw.items():
        if key in DEFAULT_CONFIG and key not in OBSOLETE_KEYS:
            cfg[key] = value
    # Version 2 relaxed partial interval/overlap defaults from 1.2/0.2 to
    # 0.8/0.6.  Migrate only the unversioned exact legacy default pair; any
    # custom tuning is preserved, and explicit values in a v2 config are kept.
    try:
        raw_version = float(raw.get("config_version", 1))
    except (TypeError, ValueError):
        raw_version = 1
    if raw_version < CURRENT_CONFIG_VERSION:
        try:
            legacy_interval = float(raw.get("partial_interval_sec", 1.2)) == 1.2
            legacy_overlap = float(raw.get("partial_overlap_sec", 0.2)) == 0.2
        except (TypeError, ValueError):
            legacy_interval = legacy_overlap = False
        if (
            "partial_interval_sec" in raw
            and "partial_overlap_sec" in raw
            and legacy_interval
            and legacy_overlap
        ):
            cfg["partial_interval_sec"] = DEFAULT_CONFIG["partial_interval_sec"]
            cfg["partial_overlap_sec"] = DEFAULT_CONFIG["partial_overlap_sec"]
    cfg["config_version"] = CURRENT_CONFIG_VERSION
    # Old releases shipped a placeholder shortcut; move to the owner-requested Alt+X.
    if cfg.get("hotkey") == "<Control><Alt>d" and raw.get("hotkey_label", "Ctrl+Alt+D") in {
        None,
        "",
        "Ctrl+Alt+D",
    }:
        cfg["hotkey"] = DEFAULT_HOTKEY
        cfg["hotkey_label"] = DEFAULT_HOTKEY_LABEL
    cfg.pop("convert_english", None)
    for key in ("auto_english", "restore_clipboard", "shortcut_enabled", "autostart",
                "sound_feedback", "notifications", "show_hud"):
        cfg[key] = _as_bool(cfg.get(key), bool(DEFAULT_CONFIG[key]))
    cfg["extra_languages"] = _as_extra_languages(cfg.get("extra_languages"))
    cfg["language"] = str(cfg.get("language") or "fa").strip().lower() or "fa"
    cfg["microphone"] = str(cfg.get("microphone") or "").strip()
    if cfg.get("trigger_mode") not in VALID_TRIGGER_MODES:
        cfg["trigger_mode"] = DEFAULT_TRIGGER_MODE
    if cfg.get("typing_mode") not in VALID_TYPING_MODES:
        cfg["typing_mode"] = DEFAULT_TYPING_MODE
    if not cfg.get("hotkey"):
        cfg["hotkey"] = DEFAULT_HOTKEY
    if not cfg.get("hotkey_label"):
        cfg["hotkey_label"] = DEFAULT_HOTKEY_LABEL
    for key, default, low, high in (
        ("partial_interval_sec", DEFAULT_CONFIG["partial_interval_sec"], 0.2, 30.0),
        ("partial_timeout_sec", 15.0, 1.0, 120.0),
        ("final_timeout_sec", 60.0, 2.0, 300.0),
        ("min_partial_audio_sec", 0.35, 0.05, 10.0),
        ("partial_chunk_sec", 2.0, 0.4, 10.0),
        ("partial_overlap_sec", DEFAULT_CONFIG["partial_overlap_sec"], 0.0, 1.0),
    ):
        try:
            val = float(cfg.get(key, default))
        except (TypeError, ValueError):
            val = default
        if val < low:
            val = low
        if val > high:
            val = high
        cfg[key] = val
    return cfg


class ConfigStore:
    def __init__(self, base_dir: Path | str | None = None):
        self.base_dir = Path(base_dir) if base_dir is not None else config_dir()
        self.config_path = self.base_dir / "config.json"

    def load_config(self) -> dict[str, Any]:
        raw = _read_json(self.config_path)
        if not isinstance(raw, dict):
            return normalize_config({})
        cfg = normalize_config(raw)
        try:
            raw_version = int(raw.get("config_version", 0))
        except (TypeError, ValueError):
            raw_version = 0
        if raw_version < CURRENT_CONFIG_VERSION:
            # Persist migrated defaults/version atomically.  Failure to write
            # (for example a read-only directory) must not prevent startup.
            try:
                self.save_config(cfg)
            except OSError:
                pass
        return cfg

    def save_config(self, cfg: dict[str, Any]) -> None:
        atomic_write_json(self.config_path, normalize_config(cfg))

    def update_config(self, **changes: Any) -> dict[str, Any]:
        cfg = self.load_config()
        cfg.update(changes)
        self.save_config(cfg)
        return self.load_config()

    def seed_if_missing(self) -> None:
        """Create the config file only when it does not exist yet."""
        if not self.config_path.exists():
            self.save_config(dict(DEFAULT_CONFIG))
