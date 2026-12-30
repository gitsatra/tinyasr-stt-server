#!/usr/bin/env bash
# Idempotent fresh-machine installer for the local TinyASR STT server.
# Never requires sudo. Uses a systemd user service and loopback 127.0.0.1.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_DIR="${TINYASR_APP_DIR:-$HOME/.local/share/tinyasr}"
VENV_DIR="$APP_DIR/venv"
MODELS_DIR="$APP_DIR/models"
SERVER_DST="$APP_DIR/server.py"
DUAL_SRC="$REPO_DIR/dual_language.py"
DUAL_DST="$APP_DIR/dual_language.py"
UNIT_SRC="$REPO_DIR/tinyasr-speech.service"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT_DST="$UNIT_DIR/tinyasr-speech.service"
PORT="${TINYASR_PORT:-18765}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

log() { printf '[install] %s\n' "$*"; }
die() { printf '[install] error: %s\n' "$*" >&2; exit 1; }

command -v "$PYTHON_BIN" >/dev/null 2>&1 || die "$PYTHON_BIN not found; install Python >= 3.12 first"
"$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' \
  || die "Python >= 3.12 is required; found $("$PYTHON_BIN" --version 2>&1)"
command -v systemctl >/dev/null 2>&1 || die "systemctl not found (this installer targets Linux with systemd)"
command -v curl >/dev/null 2>&1 || die "curl not found (needed for the health check)"
[ -f "$REPO_DIR/server.py" ] || die "server.py not found next to scripts/ in $REPO_DIR"
[ -f "$DUAL_SRC" ] || die "dual_language.py not found in $REPO_DIR"
[ -f "$UNIT_SRC" ] || die "unit template not found: $UNIT_SRC"

mkdir -p "$APP_DIR" "$MODELS_DIR" "$UNIT_DIR"

if [ ! -x "$VENV_DIR/bin/python" ]; then
  log "creating virtualenv at $VENV_DIR"
  "$PYTHON_BIN" -m venv "$VENV_DIR" \
    || die "could not create venv (on Debian/Ubuntu install python3-venv and retry)"
fi
if ! "$VENV_DIR/bin/python" -m pip --version >/dev/null 2>&1; then
  "$VENV_DIR/bin/python" -m ensurepip --upgrade >/dev/null 2>&1 \
    || die "pip is missing from $VENV_DIR and ensurepip failed"
fi
log "installing pinned requirements into $VENV_DIR"
"$VENV_DIR/bin/python" -m pip install --disable-pip-version-check --quiet -r "$REPO_DIR/requirements.txt"

REPO_SERVER_REAL="$(readlink -f "$REPO_DIR/server.py")"
DST_SERVER_REAL="$(readlink -f "$SERVER_DST" 2>/dev/null || true)"
STAMP="$(date +%Y%m%d-%H%M%S)"
if [ -f "$SERVER_DST" ]; then
  SERVER_BACKUP="$SERVER_DST.bak-$STAMP"
  cp -p "$SERVER_DST" "$SERVER_BACKUP"
  log "backed up previous server.py to $SERVER_BACKUP"
fi
if [ -f "$DUAL_DST" ]; then
  DUAL_BACKUP="$DUAL_DST.bak-$STAMP"
  cp -p "$DUAL_DST" "$DUAL_BACKUP"
  log "backed up previous dual_language.py to $DUAL_BACKUP"
fi
if [ "$REPO_SERVER_REAL" != "$DST_SERVER_REAL" ]; then
  install -m 0644 "$REPO_DIR/server.py" "$SERVER_DST"
  log "installed $SERVER_DST"
else
  log "server.py already in place at $SERVER_DST"
fi
install -m 0644 "$DUAL_SRC" "$DUAL_DST"
log "installed $DUAL_DST"

# Render the unit template for the chosen app directory and port
# (defaults: ~/.local/share/tinyasr and 18765).
sed -e "s|@APP_DIR@|$APP_DIR|g" -e "s|@PORT@|$PORT|g" "$UNIT_SRC" > "$UNIT_DST.tmp"
chmod 0644 "$UNIT_DST.tmp"
mv "$UNIT_DST.tmp" "$UNIT_DST"
log "installed systemd user unit at $UNIT_DST"

if ! systemctl --user daemon-reload; then
  die "systemctl --user failed; is a systemd user session running for $USER?"
fi
if command -v loginctl >/dev/null 2>&1; then
  loginctl enable-linger "$USER" >/dev/null 2>&1 \
    || log "warning: could not enable linger (optional: lets the service start before login)"
else
  log "warning: loginctl not found; skipping enable-linger"
fi
systemctl --user enable tinyasr-speech.service >/dev/null
systemctl --user restart tinyasr-speech.service

log "waiting for http://127.0.0.1:$PORT/health"
healthy=0
for _ in $(seq 1 60); do
  if curl -fsS --max-time 2 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
    healthy=1
    break
  fi
  sleep 0.5
done
if [ "$healthy" != "1" ]; then
  systemctl --user --no-pager status tinyasr-speech.service >&2 || true
  die "service did not become healthy on 127.0.0.1:$PORT"
fi

log "healthy: $(curl -fsS "http://127.0.0.1:$PORT/health")"
cat <<EOF
[install] done.

Quick test (pack fa is the default; other packs download on first use):
  curl -s -X POST http://127.0.0.1:$PORT/v1/audio/transcriptions \\
    --form-string 'model=tinyasr' --form-string 'language=fa' \\
    -F 'file=@/path/to/audio.ogg'

List all supported packs and languages:
  curl -s http://127.0.0.1:$PORT/v1/models
  curl -s http://127.0.0.1:$PORT/v1/languages

Persian/English code-switching (dual fa + en-fa packs, automatic English):
  curl -s -X POST http://127.0.0.1:$PORT/v1/audio/transcriptions \\
    --form-string 'model=tinyasr' --form-string 'language=fa-en' \\
    -F 'file=@/path/to/mixed-audio.wav'

Optional offline prefetch:
  $VENV_DIR/bin/python $REPO_DIR/scripts/download-models.py --languages fa,en,ar
  # (en resolves to the bilingual en-fa pack; fa-en dual mode uses fa + en-fa)

Configure Orca's local OpenAI-compatible speech provider (then restart Orca):
  $REPO_DIR/scripts/configure-orca-provider.sh
  or in Orca settings: base URL http://127.0.0.1:$PORT/v1, model tinyasr, API key local.
EOF
