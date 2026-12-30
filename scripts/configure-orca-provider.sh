#!/usr/bin/env bash
# Write Orca's local OpenAI-compatible speech provider config (dummy key "local").
# Refuses to overwrite an existing provider file unless --force is given; never prints its contents.
set -euo pipefail

TARGET="${ORCA_PROVIDER_FILE:-$HOME/.orca/openai-compatible-speech-provider.enc}"
FORCE=0
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    -h|--help)
      cat <<EOF
Usage: $0 [--force]
Writes: $TARGET
Env overrides: TINYASR_BASE_URL (default http://127.0.0.1:18765/v1),
               TINYASR_MODEL_ID (default tinyasr), TINYASR_API_KEY (default local),
               ORCA_PROVIDER_FILE (target path).
EOF
      exit 0
      ;;
    *) echo "error: unknown argument $arg (try --help)" >&2; exit 2 ;;
  esac
done

TARGET="$TARGET" \
BASE_URL="${TINYASR_BASE_URL:-http://127.0.0.1:18765/v1}" \
MODEL_ID="${TINYASR_MODEL_ID:-tinyasr}" \
API_KEY="${TINYASR_API_KEY:-local}" \
FORCE="$FORCE" \
python3 - <<'PY'
import base64
import json
import os
import tempfile
from pathlib import Path

target = Path(os.environ["TARGET"]).expanduser()
payload = {
    "baseUrl": os.environ["BASE_URL"],
    "model": os.environ["MODEL_ID"],
    "apiKey": os.environ["API_KEY"],
}
encoded = "orca-openai-compatible-speech:v1:plaintext:" + base64.b64encode(
    json.dumps(payload).encode("utf-8")
).decode("ascii")

existing = target.read_text(encoding="utf-8") if target.exists() else None
if existing is not None and existing.strip() == encoded:
    print(f"already configured: {target}")
    raise SystemExit(0)
if existing is not None and os.environ["FORCE"] != "1":
    print(
        f"refusing to overwrite existing {target}; pass --force to replace it "
        "(existing contents were not read out or printed)",
        flush=True,
    )
    raise SystemExit(3)

target.parent.mkdir(parents=True, exist_ok=True)
fd, tmp = tempfile.mkstemp(prefix=".provider-", dir=str(target.parent))
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(encoded)
    os.replace(tmp, target)
finally:
    if os.path.exists(tmp):
        os.unlink(tmp)
os.chmod(target, 0o600)
print(f"wrote {target} (mode 600); restart Orca to pick up the provider config")
PY
