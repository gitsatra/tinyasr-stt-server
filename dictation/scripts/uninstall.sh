#!/usr/bin/env bash
# Remove Persian Dictation user files, shortcut, daemon/keylistener services
# and ydotoold service. Usage: uninstall.sh [--purge]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_DIR="$HOME/.local/share/persian-dictation"
LAUNCHER="$HOME/.local/bin/persian-dictation"
CONFIG_DIR="$HOME/.config/persian-dictation"
CACHE_DIR="$HOME/.cache/persian-dictation"
AUTOSTART="$HOME/.config/autostart/persian-dictation.desktop"
USER_UNIT="$HOME/.config/systemd/user/persian-dictation.service"
YDO_UNIT=/etc/systemd/system/persian-dictation-ydotoold.service
YDO_SOCK=/run/persian-dictation-ydotoold.sock
KEY_UNIT=/etc/systemd/system/persian-dictation-keylistener.service
UID_NUM="$(id -u)"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$UID_NUM}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"
PURGE=0
[[ "${1:-}" == "--purge" ]] && PURGE=1

say() { printf '==> %s\n' "$*"; }

# --- 1. stop daemon/keylistener services -----------------------------------
say "Stopping daemon and services"
if [[ -x "$LAUNCHER" ]]; then
  "$LAUNCHER" quit >/dev/null 2>&1 || true
fi
systemctl --user stop persian-dictation.service >/dev/null 2>&1 || true
systemctl --user disable persian-dictation.service >/dev/null 2>&1 || true
sudo -n systemctl disable --now persian-dictation-keylistener.service >/dev/null 2>&1 || true
sleep 0.6
pkill -f "persian_dictation\.tray" 2>/dev/null || true

# --- 2. remove GNOME custom keybinding (ours only) -------------------------
if [[ -d "$APP_DIR/persian_dictation" ]] && python3 -c 'import importlib.util,sys; sys.exit(0 if importlib.util.find_spec("gi") else 1)' 2>/dev/null; then
  say "Removing Persian Dictation keybinding (other shortcuts are untouched)"
  PYTHONPATH="$APP_DIR" python3 - <<'PY' || true
from persian_dictation.installer import remove_gnome_keybinding
res = remove_gnome_keybinding()
print("keybinding removed" if res.get("changed") else "keybinding was not registered")
PY
fi

# --- 2b. remove GNOME top-bar extension -----------------------------------
if [[ -d "$APP_DIR/persian_dictation" ]]; then
  say "Removing GNOME top-bar extension (persian-dictation@local)"
  PYTHONPATH="$APP_DIR" python3 - <<'PY' || true
from persian_dictation.installer import remove_gnome_extension
res = remove_gnome_extension()
print("extension removed" if res.get("removed") else "extension was not installed")
PY
fi

# --- 3. remove unit files, autostart, launcher, app files, icons ----------
say "Removing unit files, autostart, launcher and installed files"
rm -f "$USER_UNIT" "$AUTOSTART" "$LAUNCHER"
systemctl --user daemon-reload >/dev/null 2>&1 || true
rm -rf "$APP_DIR"
rm -f "$HOME/.local/share/icons/hicolor/64x64/apps"/persian-dictation*.png
rm -f "$CONFIG_DIR/keybinding.json" "$CONFIG_DIR/glossary.json"
rm -rf "$XDG_RUNTIME_DIR/persian-dictation"
if [[ -f "$KEY_UNIT" ]]; then
  sudo -n rm -f "$KEY_UNIT"
  sudo -n systemctl daemon-reload
fi

# --- 4. remove ydotoold system service ------------------------------------
if [[ -f "$YDO_UNIT" ]]; then
  say "Removing ydotoold system service"
  sudo -n systemctl disable --now persian-dictation-ydotoold.service >/dev/null 2>&1 || true
  sudo -n rm -f "$YDO_UNIT"
  sudo -n systemctl daemon-reload
  sudo -n rm -f "$YDO_SOCK"
fi

# --- 5. optional purge of config/cache ------------------------------------
if ((PURGE)); then
  say "Purging $CONFIG_DIR and $CACHE_DIR"
  rm -rf "$CONFIG_DIR" "$CACHE_DIR"
else
  say "Keeping $CONFIG_DIR and $CACHE_DIR (use --purge to delete them)"
fi

say "Uninstall complete."
cat <<EOF
Optional cleanup of packages installed for this tool:
  sudo apt-get remove ydotool wl-clipboard fonts-vazirmatn
Backup of your previous GNOME custom-keybindings list:
  $CONFIG_DIR/gnome-custom-keybindings.backup.json
The project folder itself was not deleted: $ROOT
EOF
