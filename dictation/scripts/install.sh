#!/usr/bin/env bash
# Install Persian Dictation at the user level, with systemd units, autostart,
# GNOME shortcut (Alt+X) and right-side tray indicator.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_DIR="$HOME/.local/share/persian-dictation"
LAUNCHER="$HOME/.local/bin/persian-dictation"
CONFIG_DIR="$HOME/.config/persian-dictation"
CACHE_DIR="$HOME/.cache/persian-dictation"
AUTOSTART_DIR="$HOME/.config/autostart"
AUTOSTART="$AUTOSTART_DIR/persian-dictation.desktop"
USER_UNIT_DIR="$HOME/.config/systemd/user"
USER_UNIT="$USER_UNIT_DIR/persian-dictation.service"
YDO_UNIT=/etc/systemd/system/persian-dictation-ydotoold.service
YDO_SOCK=/run/persian-dictation-ydotoold.sock
KEY_UNIT=/etc/systemd/system/persian-dictation-keylistener.service
UID_NUM="$(id -u)"
GID_NUM="$(id -g)"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$UID_NUM}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"
RUNTIME_DIR="$XDG_RUNTIME_DIR/persian-dictation"
DAEMON_SOCKET="$RUNTIME_DIR/daemon.sock"

say() { printf '==> %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }

# --- 1. system dependencies (ydotool, wl-clipboard, audio capture, font) ---
need_pkgs=()
command -v ydotool >/dev/null 2>&1 || need_pkgs+=(ydotool)
command -v wl-copy >/dev/null 2>&1 || need_pkgs+=(wl-clipboard)
command -v parec >/dev/null 2>&1 || need_pkgs+=(pulseaudio-utils)
fc-list 2>/dev/null | grep -qi Vazirmatn || need_pkgs+=(fonts-vazirmatn)
if ((${#need_pkgs[@]})); then
  say "Installing missing packages: ${need_pkgs[*]}"
  sudo -n apt-get update -qq
  sudo -n DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${need_pkgs[@]}"
fi

# --- 2. ydotoold root service (uinput socket owned by this user) -----------
if ! systemctl is-active --quiet persian-dictation-ydotoold.service 2>/dev/null || [[ ! -f "$YDO_UNIT" ]]; then
  say "Installing ydotoold system service"
  sudo -n tee "$YDO_UNIT" >/dev/null <<UNIT
[Unit]
Description=ydotoold for persian-dictation (uinput input injection)
After=systemd-udevd.service
ConditionPathExists=/dev/uinput

[Service]
Type=simple
ExecStart=/usr/bin/ydotoold --socket-path=$YDO_SOCK --socket-perm=0660 --socket-own=$UID_NUM:$GID_NUM
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
UNIT
  sudo -n systemctl daemon-reload
  sudo -n systemctl enable --now persian-dictation-ydotoold.service
fi
for _ in $(seq 1 20); do
  [[ -S "$YDO_SOCK" ]] && break
  sleep 0.25
done
[[ -S "$YDO_SOCK" ]] || warn "ydotoold socket $YDO_SOCK not found; text insertion may fail"
mkdir -p "$CONFIG_DIR" "$CACHE_DIR" "$HOME/.local/bin" "$APP_DIR" "$USER_UNIT_DIR"

# --- 3. copy app + icons + launcher ---------------------------------------
say "Installing application files to $APP_DIR"
rm -rf "$APP_DIR/persian_dictation" "$APP_DIR/icons" "$APP_DIR/gnome-extension"
cp -r "$ROOT/src/persian_dictation" "$APP_DIR/persian_dictation"
find "$APP_DIR/persian_dictation" -name '__pycache__' -type d -prune -exec rm -rf {} +
cp -r "$ROOT/icons" "$APP_DIR/icons"
HOME="$HOME" PYTHONPATH="$APP_DIR" python3 "$ROOT/scripts/build_icons.py" --install >/dev/null

cat > "$LAUNCHER" <<LAUNCH
#!/usr/bin/env bash
set -euo pipefail
APP_DIR="$APP_DIR"
export PYTHONPATH="\$APP_DIR\${PYTHONPATH:+:\$PYTHONPATH}"
exec python3 -m persian_dictation.cli "\$@"
LAUNCH
chmod 0755 "$LAUNCHER"

# --- 4. seed config only if missing; remove legacy manual glossary file ----
say "Seeding configuration if missing (existing settings preserved; manual glossary removed)"
PYTHONPATH="$APP_DIR" python3 - <<'PY'
from pathlib import Path
from persian_dictation.config import ConfigStore, DEFAULT_CONFIG
store = ConfigStore()
store.seed_if_missing()
legacy = store.base_dir / "glossary.json"
if legacy.exists():
    legacy.unlink()
PY

# --- 5. user systemd service + autostart entry -----------------------------
say "Writing user service and autostart entry"
cat > "$USER_UNIT" <<UNIT
[Unit]
Description=Persian Dictation daemon (tray, optional overlay, Alt+X hold/toggle)
After=graphical-session.target
PartOf=graphical-session.target

[Service]
Type=simple
ExecStart=$LAUNCHER daemon
Restart=on-failure
RestartSec=2
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
UNIT
# Login autostart is controlled by the desktop file (Settings toggle); the
# unit is intentionally not enabled globally.
systemctl --user daemon-reload
systemctl --user disable persian-dictation.service >/dev/null 2>&1 || true

mkdir -p "$AUTOSTART_DIR"
cat > "$AUTOSTART" <<AUTO
[Desktop Entry]
Type=Application
Name=Persian Dictation
Comment=Persian/English live dictation with a local TinyASR service
Exec=systemctl --user start persian-dictation.service
Icon=persian-dictation
Terminal=false
Hidden=false
NoDisplay=false
X-GNOME-Autostart-enabled=true
X-GNOME-Autostart-Delay=2
AUTO
chmod 0644 "$AUTOSTART"
PYTHONPATH="$APP_DIR" python3 - "$AUTOSTART" <<'PY'
import sys
from persian_dictation.config import ConfigStore
from persian_dictation.installer import set_autostart_enabled
cfg = ConfigStore().load_config()
set_autostart_enabled(bool(cfg.get("autostart", True)), path=sys.argv[1])
PY

# --- 6. GNOME custom keybinding (Alt+X, English name, ours only) -----------
say "Registering GNOME shortcut Alt+X (existing bindings untouched; backup in config dir)"
PYTHONPATH="$APP_DIR" python3 - "$LAUNCHER" <<'PY'
import json, sys
from persian_dictation.config import ConfigStore
from persian_dictation.installer import install_gnome_keybinding

launcher = sys.argv[1]
res = install_gnome_keybinding(command=f"{launcher} shortcut")
store = ConfigStore()
store.update_config(hotkey=res["binding"], hotkey_label=res["label"])
print(json.dumps({"binding": res["binding"], "label": res["label"], "name": res["name"],
                  "path": res["path"], "backup": str(res.get("backup_path", ""))}, ensure_ascii=False))
PY

# --- 6b. remove legacy GNOME Shell top-bar extension, if present -----------
say "Removing legacy GNOME top-bar extension (right-side tray icon stays the only top-bar button)"
PYTHONPATH="$ROOT/src" python3 - <<'PY'
import json
from persian_dictation.installer import remove_gnome_extension
res = remove_gnome_extension()
print(json.dumps(res, ensure_ascii=False))
PY

# --- 7. passive root key listener (real Alt release on Wayland, no grabs) ---
say "Installing passive Alt+X key listener service"
sudo -n tee "$KEY_UNIT" >/dev/null <<UNIT
[Unit]
Description=Persian Dictation passive Alt+X key listener (read-only /dev/input, no grabs)
After=local-fs.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 $APP_DIR/persian_dictation/keylistener.py --socket $DAEMON_SOCKET --launcher $LAUNCHER --no-launcher-fallback
Restart=always
RestartSec=1

[Install]
WantedBy=multi-user.target
UNIT
sudo -n systemctl daemon-reload
sudo -n systemctl enable persian-dictation-keylistener.service >/dev/null
sudo -n systemctl restart persian-dictation-keylistener.service

# --- 8. (re)start daemon under the user service ----------------------------
say "Restarting daemon"
"$LAUNCHER" quit >/dev/null 2>&1 || true
systemctl --user stop persian-dictation.service >/dev/null 2>&1 || true
sleep 0.8
mkdir -p "$CACHE_DIR"
systemctl --user reset-failed persian-dictation.service >/dev/null 2>&1 || true
systemctl --user restart persian-dictation.service
for _ in $(seq 1 40); do
  if "$LAUNCHER" status --quiet >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done

if "$LAUNCHER" status --quiet >/dev/null 2>&1; then
  say "Daemon is running under user systemd."
else
  warn "Daemon did not report ready; check: systemctl --user status persian-dictation.service"
fi

BINDING="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["label"])' "$CONFIG_DIR/keybinding.json" 2>/dev/null || echo 'Alt+X')"
cat <<EOF
Installed.
  App files   : $APP_DIR
  CLI         : $LAUNCHER
  Config      : $CONFIG_DIR
  Autostart   : $AUTOSTART
  User unit   : $USER_UNIT (systemctl --user restart persian-dictation.service)
  Key listener: $KEY_UNIT (passive read-only, no input grabs)
  Hotkey      : $BINDING (GNOME Settings > Keyboard > Custom Shortcuts, name: Persian Dictation)
  Tray        : right-side Ayatana AppIndicator, English menu (sole top-bar button)
  Uninstall   : $ROOT/scripts/uninstall.sh
EOF
