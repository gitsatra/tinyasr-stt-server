"""Side-effect helpers used by install/uninstall: GNOME shortcut and legacy cleanup."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Callable

from .config import config_dir

MEDIA_KEYS_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys"
CUSTOM_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding"
BINDING_PATH = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/persian-dictation/"
BINDING_NAME = "Persian Dictation"
HOTKEY = "<Alt>x"
HOTKEY_LABEL = "Alt+X"
# Alt+X is the owner-requested shortcut; the rest are only conflict fallbacks.
HOTKEY_CANDIDATES = [HOTKEY, "<Control><Alt>d", "<Super><Alt>x", "<Control><Alt>k"]
DEFAULT_LAUNCHER = str(Path.home() / ".local" / "bin" / "persian-dictation")
DEFAULT_COMMAND = f"{DEFAULT_LAUNCHER} shortcut"
AUTOSTART_FILENAME = "persian-dictation.desktop"


def binding_display(binding: str) -> str:
    """Human label for a GTK accelerator such as '<Alt>x'."""
    label = binding or ""
    for token, repl in (
        ("<Control>", "Ctrl+"),
        ("<Primary>", "Ctrl+"),
        ("<Alt>", "Alt+"),
        ("<Super>", "Super+"),
        ("<Shift>", "Shift+"),
    ):
        label = label.replace(token, repl)
    label = re.sub(r"\+([a-z])$", lambda m: "+" + m.group(1).upper(), label)
    return label


def parse_gsettings_strv(output: str) -> list[str]:
    """Parse ``gsettings get ...`` output (GVariant array or plain string)."""
    text = (output or "").strip()
    if not text or text in ("@as []", "[]"):
        return []
    try:
        import ast

        value = ast.literal_eval(text)
        if isinstance(value, list):
            return [str(item) for item in value if isinstance(item, str)]
        if isinstance(value, str):
            return [value]
    except (SyntaxError, ValueError):
        pass
    return re.findall(r"'((?:\\.|[^'])*)'", text)


def append_binding(current: list[str], path: str = BINDING_PATH) -> list[str]:
    """Append our binding path once, preserving every existing entry."""
    result = [p for p in current]
    if path not in result:
        result.append(path)
    return result


def remove_binding(current: list[str], path: str = BINDING_PATH) -> list[str]:
    return [p for p in current if p != path]


def find_free_hotkey(
    existing_bindings: list[str],
    candidates: list[str] | None = None,
) -> str:
    used = {b.strip().lower() for b in existing_bindings if b}
    for candidate in candidates or HOTKEY_CANDIDATES:
        if candidate.lower() not in used:
            return candidate
    raise RuntimeError("no free hotkey candidate available")


def collect_used_bindings(
    runner: Callable = subprocess.run,
    exclude_path: str | None = BINDING_PATH,
) -> list[str]:
    """Read existing custom and built-in keybindings to avoid conflicts."""
    bindings: list[str] = []

    def gsettings_get(schema: str, key: str) -> str:
        args = ["gsettings", "get", schema, key]
        try:
            res = runner(args, capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return ""
        return res.stdout.strip() if getattr(res, "returncode", 1) == 0 else ""

    def add_accelerators(raw: str) -> None:
        if not raw:
            return
        found = re.findall(r"<[^<>]+>(?:<[^<>]+>)*[A-Za-z0-9]+", raw)
        for item in found:
            if item not in bindings:
                bindings.append(item)

    raw_custom = gsettings_get(MEDIA_KEYS_SCHEMA, "custom-keybindings")
    for path in parse_gsettings_strv(raw_custom):
        if exclude_path and path == exclude_path:
            continue
        binding = gsettings_get(CUSTOM_SCHEMA + ":" + path, "binding")
        if binding:
            add_accelerators(binding.strip("'\""))
    for schema, keys in (
        (
            MEDIA_KEYS_SCHEMA,
            ["terminal", "screenshots", "home", "search", "volume-up", "volume-down",
             "mute", "play", "calculator", "email", "help", "logout", "lock-screen",
             "show-screensaver", "toggle-contrast"],
        ),
        (
            "org.gnome.desktop.wm.keybindings",
            ["close", "minimize", "maximize", "move-to-workspace-1",
             "switch-to-workspace-1", "activate-window-menu", "panel-run-dialog",
             "show-desktop", "switch-applications", "switch-windows"],
        ),
    ):
        for key in keys:
            out = gsettings_get(schema, key)
            if out:
                add_accelerators(out)
    return bindings


def _gvariant_list(paths: list[str]) -> str:
    return "[" + ", ".join("'" + p.replace("'", "\\'") + "'" for p in paths) + "]"


def _gsettings_get(runner: Callable, schema: str, key: str) -> str:
    res = runner(
        ["gsettings", "get", schema, key],
        capture_output=True, text=True, timeout=5, check=True,
    )
    return (res.stdout or "").strip()


def _gsettings_set(runner: Callable, *args: str) -> None:
    runner(["gsettings", "set", *args], capture_output=True, text=True, timeout=5, check=True)


def default_backup_path() -> Path:
    return config_dir() / "gnome-custom-keybindings.backup.json"


def default_state_path() -> Path:
    return config_dir() / "keybinding.json"


def _write_state(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def install_gnome_keybinding(
    command: str | None = None,
    backup_path: Path | None = None,
    state_path: Path | None = None,
    dry_run: bool = False,
    runner: Callable | None = None,
) -> dict:
    """Create/update only our GNOME custom shortcut with Alt+X + English name."""
    run = runner or subprocess.run
    command = command or DEFAULT_COMMAND
    backup_path = Path(backup_path) if backup_path is not None else default_backup_path()
    state_path = Path(state_path) if state_path is not None else default_state_path()
    try:
        current = parse_gsettings_strv(_gsettings_get(run, MEDIA_KEYS_SCHEMA, "custom-keybindings"))
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("gsettings is not available") from exc
    used = collect_used_bindings(run, exclude_path=BINDING_PATH)
    binding = find_free_hotkey(used)
    new_list = append_binding(current)
    result = {
        "path": BINDING_PATH,
        "name": BINDING_NAME,
        "binding": binding,
        "label": binding_display(binding),
        "command": command,
        "backup_path": str(backup_path),
        "previous": current,
        "new": new_list,
    }
    if not backup_path.exists():
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        backup_path.write_text(
            json.dumps(
                {"schema": MEDIA_KEYS_SCHEMA, "key": "custom-keybindings", "value": current},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    _write_state(
        state_path,
        {
            "path": BINDING_PATH,
            "binding": binding,
            "label": binding_display(binding),
            "name": BINDING_NAME,
            "command": command,
            "enabled": True,
        },
    )
    if dry_run:
        return result
    _gsettings_set(run, MEDIA_KEYS_SCHEMA, "custom-keybindings", _gvariant_list(new_list))
    reloc = CUSTOM_SCHEMA + ":" + BINDING_PATH
    for key, value in (("name", BINDING_NAME), ("command", command), ("binding", binding)):
        _gsettings_set(run, reloc, key, value)
    return result


def set_gnome_shortcut_enabled(
    enabled: bool,
    *,
    binding: str | None = None,
    command: str | None = None,
    state_path: Path | None = None,
    dry_run: bool = False,
    runner: Callable | None = None,
) -> dict:
    """Enable/disable only our own custom shortcut entry."""
    run = runner or subprocess.run
    state_path = Path(state_path) if state_path is not None else default_state_path()
    reloc = CUSTOM_SCHEMA + ":" + BINDING_PATH
    try:
        current = parse_gsettings_strv(_gsettings_get(run, MEDIA_KEYS_SCHEMA, "custom-keybindings"))
    except (OSError, subprocess.SubprocessError) as exc:
        return {"changed": False, "error": str(exc), "enabled": bool(enabled)}
    target = binding
    if not target:
        try:
            target = _gsettings_get(run, reloc, "binding").strip("'\"")
        except (OSError, subprocess.SubprocessError):
            target = ""
    if not target:
        target = HOTKEY
    command = command or DEFAULT_COMMAND
    new_list = append_binding(current)
    effective = target if enabled else ""
    result = {
        "path": BINDING_PATH,
        "enabled": bool(enabled),
        "binding": effective,
        "label": binding_display(effective) if effective else "",
        "command": command,
        "changed": new_list != current,
        "new": new_list,
    }
    _write_state(
        state_path,
        {
            "path": BINDING_PATH,
            "binding": target,
            "label": binding_display(target),
            "name": BINDING_NAME,
            "command": command,
            "enabled": bool(enabled),
        },
    )
    if dry_run:
        return result
    _gsettings_set(run, MEDIA_KEYS_SCHEMA, "custom-keybindings", _gvariant_list(new_list))
    for key, value in (("name", BINDING_NAME), ("command", command), ("binding", effective)):
        _gsettings_set(run, reloc, key, value)
    result["changed"] = True
    return result


def remove_gnome_keybinding(backup_path: Path | None = None, runner: Callable | None = None) -> dict:
    """Remove only our custom keybinding."""
    run = runner or subprocess.run
    try:
        current = parse_gsettings_strv(_gsettings_get(run, MEDIA_KEYS_SCHEMA, "custom-keybindings"))
    except (OSError, subprocess.SubprocessError):
        return {"changed": False, "reason": "gsettings unavailable"}
    new_list = remove_binding(current)
    if new_list != current:
        _gsettings_set(run, MEDIA_KEYS_SCHEMA, "custom-keybindings", _gvariant_list(new_list))
    reloc = CUSTOM_SCHEMA + ":" + BINDING_PATH
    try:
        for key in ("name", "command", "binding"):
            run(["gsettings", "reset", reloc, key], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass
    return {"changed": new_list != current, "previous": current, "new": new_list}


def autostart_path() -> Path:
    return Path.home() / ".config" / "autostart" / AUTOSTART_FILENAME


def set_autostart_enabled(enabled: bool, path: Path | None = None) -> dict:
    """Toggle the XDG autostart entry for the dictation daemon."""
    target = Path(path) if path is not None else autostart_path()
    if not target.is_file():
        return {"changed": False, "path": str(target), "enabled": False, "reason": "missing"}
    text = target.read_text(encoding="utf-8")
    lines = text.splitlines()
    wanted = {
        "Hidden": "false" if enabled else "true",
        "X-GNOME-Autostart-enabled": "true" if enabled else "false",
    }
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key in wanted:
            out.append(f"{key}={wanted[key]}")
            seen.add(key)
        else:
            out.append(line)
    for key, value in wanted.items():
        if key not in seen:
            out.append(f"{key}={value}")
    new_text = "\n".join(out) + "\n"
    if new_text != text:
        target.write_text(new_text, encoding="utf-8")
    return {"changed": new_text != text, "path": str(target), "enabled": bool(enabled)}


# ---------------------------------------------------------------------------
# Legacy GNOME Shell top-bar extension cleanup. The app now uses only the
# right-side Ayatana AppIndicator tray icon; older versions installed a
# left/top-bar extension that reinstall/uninstall must remove safely.
# ---------------------------------------------------------------------------
EXTENSION_UUID = "persian-dictation@local"
EXTENSIONS_ENABLED_SCHEMA = "org.gnome.shell"
EXTENSIONS_ENABLED_KEY = "enabled-extensions"


def default_extensions_dir() -> Path:
    return Path.home() / ".local/share/gnome-shell/extensions"


def _remove_extension_from_enabled_setting(runner: Callable) -> bool:
    """Remove only our UUID from org.gnome.shell enabled-extensions."""
    try:
        res = runner(
            ["gsettings", "get", EXTENSIONS_ENABLED_SCHEMA, EXTENSIONS_ENABLED_KEY],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if getattr(res, "returncode", 1) != 0:
        return False
    current = parse_gsettings_strv(getattr(res, "stdout", "") or "")
    if EXTENSION_UUID not in current:
        return False
    current = [item for item in current if item != EXTENSION_UUID]
    try:
        res = runner(
            ["gsettings", "set", EXTENSIONS_ENABLED_SCHEMA, EXTENSIONS_ENABLED_KEY, repr(current)],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return getattr(res, "returncode", 1) == 0


def remove_gnome_extension(
    target_root: Path | str | None = None,
    runner: Callable = subprocess.run,
) -> dict:
    """Disable and remove any legacy top-bar extension, preserving others."""
    root = Path(target_root) if target_root is not None else default_extensions_dir()
    dest = root / EXTENSION_UUID
    enabled_updated = False
    if shutil.which("gnome-extensions"):
        try:
            runner(
                ["gnome-extensions", "disable", EXTENSION_UUID],
                capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    if shutil.which("gsettings"):
        enabled_updated = _remove_extension_from_enabled_setting(runner)
    removed = False
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
        removed = not dest.exists()
    return {"removed": removed, "enabled_updated": enabled_updated, "path": str(dest)}
