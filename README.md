# tinyasr-stt-server

A local, loopback-only speech-to-text server with an OpenAI-compatible API,
plus **Persian Dictation**, a GNOME desktop dictation app in
[`dictation/`](dictation/README.md). Both are backed by the separately
installed [`tinyasr`](https://github.com/dkaraush/tinyasr) `0.2.0` package and
the 38 recognizer packs in its pinned catalog.

- **Shared TinyASR service** on `http://127.0.0.1:18765/v1`: existing
  OpenAI-compatible clients (including Orca) keep using `model=tinyasr` and
  `language=fa`.
- **Automatic mixed base + English**: by default
  `model=tinyasr&language=fa` runs Persian and English recognition and
  returns Persian text with English words in Latin script. No user-maintained
  glossary or manual word list is needed; built-in stopword/function-word
  guards and an optional system dictionary reduce false swaps. Send
  `mix_english=0` to get native single-language behavior. Explicit
  combinations such as `fa+en`, `fa-en`, `ru+en`, `ar+en`, `de+en`, or any
  other base + `en` work the same way.
- **All 38 language packs** are listed by `GET /v1/languages` and in the
  dictation settings window, with installed/loaded state and progress, and
  can be downloaded through `POST /v1/languages/{pack}/download`.
- **Incremental streaming for long dictations**: the dictation app sends only
  newly captured audio in bounded chunks (default max 2.0 s, with 0.6 s overlap
  only across cuts that did not land on a quiet frame) and the final request
  carries only the small unprocessed tail. Already-committed audio is never
  re-sent. On the server, one dedicated inference worker runs final requests
  before partials, drops superseded partials without inference, and reads
  16 kHz mono WAV uploads with the stdlib `wave` module instead of starting a
  PyAV/FFmpeg thread pool.
- **Headerless growing-buffer clients (Orca IDE)**: clients that re-upload the
  whole accumulated WAV on every preview are supported too. The server keeps
  a bounded in-memory prefix transcript cache (default 4 streams / 64 MiB,
  keyed by the resolved language/mix plan), transcribes only the new tail
  plus a short overlap, and skips older queued partials from the same client
  that a newer growing buffer has superseded. An identical replay (for
  example Orca's final request after its last preview) is served from the
  cached transcript.
- **Privacy**: the server binds loopback only, sends no telemetry, and deletes
  each temporary upload after its request. The dictation app keeps audio and
  transcripts in memory only. No model binaries are stored in this repository;
  they are downloaded on demand into the TinyASR cache
  (`~/.cache/tinyasr/<sha256>.gz` by default, or `TINYASR_CACHE_DIR`) or
  supplied locally.

## Repository layout

| Path | Purpose |
|---|---|
| `server.py` | FastAPI OpenAI-compatible STT server, 38-pack catalog, language download API |
| `dual_language.py` | Generic base + English merger (script-aware phonetic matching, gap insertion, crop refinement) |
| `tests/` | Server unit tests (`test_server.py`, `test_server_languages.py`, `test_server_growing.py`, `test_dual_language.py`) |
| `dictation/` | GNOME dictation app, installer/uninstaller, tests, icons, screenshots |
| `scripts/install.sh` | Idempotent server installer (venv, pinned deps, unit, health check) |
| `scripts/download-models.py` | Prefetch model packs for offline use |
| `scripts/configure-orca-provider.sh` | Write Orca's local OpenAI-compatible speech provider config (dummy key only) |
| `tinyasr-speech.service` | systemd user unit template |
| `requirements.txt` | Pinned Python dependencies for the server venv |
| `NOTICE.md`, `LICENSE` | Third-party attribution and MIT license for this repo's code |

## Requirements

Server:

- Linux with a systemd **user** session, Python **>= 3.12** with `venv`, and
  `curl`. Tested with Python 3.14.
- Network access the first time a language pack is used or downloaded
  (~30–39 MB per pack, SHA-256 verified); after that it works offline.
- No `sudo` is needed by `scripts/install.sh`.

Dictation app (in addition to the running server):

- Ubuntu GNOME Wayland with PyGObject, GTK 4, libadwaita, GTK 3, and Ayatana
  AppIndicator3. On Ubuntu these are usually present; otherwise install
  `python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-ayatanaappindicator3-0.1`.
- Passwordless `sudo -n` for the system pieces: optional missing packages
  (`ydotool`, `wl-clipboard`, `pulseaudio-utils`, `fonts-vazirmatn`), the
  `ydotoold` uinput service, and the passive read-only key listener service.
- PulseAudio/PipeWire (`parec`, `pactl`) and `/dev/uinput`.

## Install the shared server

```sh
git clone https://github.com/gitsatra/tinyasr-stt-server.git
cd tinyasr-stt-server
./scripts/install.sh
```

The installer is idempotent. It checks Python >= 3.12 and `systemctl`,
creates `~/.local/share/tinyasr/venv`, installs the pinned `requirements.txt`,
copies `server.py` and `dual_language.py` into
`~/.local/share/tinyasr/` (saving timestamped `.bak-<timestamp>` backups of
any existing copies first), renders
`~/.config/systemd/user/tinyasr-speech.service` from the template, reloads
systemd, enables and restarts the service, and waits for `GET /health`.
Existing model files in `~/.local/share/tinyasr/models/` and the TinyASR
cache are left in place.

Installer environment overrides: `TINYASR_APP_DIR`, `TINYASR_PORT` (baked into
the unit's `Environment=TINYASR_PORT=...`), and `PYTHON_BIN`. For example,
`TINYASR_PORT=19444 ./scripts/install.sh` installs on port 19444.

Verify the deployment:

```sh
curl -fsS http://127.0.0.1:18765/health
curl -fsS http://127.0.0.1:18765/v1/languages
systemctl --user status tinyasr-speech.service
```

### Configure Orca

In Orca's speech-to-text provider settings choose **OpenAI-compatible**:

- Base URL: `http://127.0.0.1:18765/v1`
- Model: `tinyasr`
- API key: `local` (any non-empty dummy value; the server ignores it)
- Dictation language: `fa` (or any supported code or pack ID)

Alternatively run `./scripts/configure-orca-provider.sh`, then restart Orca.
It writes `~/.orca/openai-compatible-speech-provider.enc` (mode 600) with a
dummy key, never prints existing contents, and refuses to overwrite a
different existing file unless `--force` is passed. Do not commit that file.

## Quick transcription examples

```sh
# Health, models, and the 38-language catalog
curl -s http://127.0.0.1:18765/health
curl -s http://127.0.0.1:18765/v1/models
curl -s http://127.0.0.1:18765/v1/languages

# Default for model=tinyasr + language=fa: mixed Persian/English (English words in Latin script)
curl -s -X POST http://127.0.0.1:18765/v1/audio/transcriptions \
  -F 'file=@/path/to/mixed-fa-en.wav' \
  -F 'model=tinyasr' -F 'language=fa'

# Disable mixed English for this request -> native Persian pack only
curl -s -X POST http://127.0.0.1:18765/v1/audio/transcriptions \
  -F 'file=@/path/to/persian.wav' \
  -F 'model=tinyasr' -F 'language=fa' -F 'mix_english=0'

# Explicit combinations
curl -s -X POST http://127.0.0.1:18765/v1/audio/transcriptions \
  -F 'file=@/path/to/mixed-fa-en.wav' -F 'model=tinyasr' -F 'language=fa+en'
curl -s -X POST http://127.0.0.1:18765/v1/audio/transcriptions \
  -F 'file=@/path/to/mixed-ru-en.wav' -F 'model=tinyasr' -F 'language=ru+en'
curl -s -X POST http://127.0.0.1:18765/v1/audio/transcriptions \
  -F 'file=@/path/to/mixed-ar-en.wav' -F 'model=tinyasr' -F 'language=ar+en'

# Dual-pass diagnostics (verbose_json adds the merge details for mixed requests)
curl -s -X POST http://127.0.0.1:18765/v1/audio/transcriptions \
  -F 'file=@/path/to/mixed-fa-en.wav' -F 'model=tinyasr' -F 'language=fa' \
  -F 'response_format=verbose_json'

# Plain text response
curl -s -X POST http://127.0.0.1:18765/v1/audio/transcriptions \
  -F 'file=@/path/to/persian.wav' -F 'model=tinyasr' -F 'language=fa' \
  -F 'response_format=text'

# Language pack download (202 while downloading; poll GET /v1/languages/{pack})
curl -s -X POST http://127.0.0.1:18765/v1/languages/fr-de/download
curl -s http://127.0.0.1:18765/v1/languages/fr-de
```

## API reference

All endpoints are served on loopback (`TINYASR_HOST=127.0.0.1`,
`TINYASR_PORT=18765` by default). CORS is open for local browser-style
clients (`Access-Control-Allow-Origin: *`, credentials disabled).

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Service health and metadata |
| `GET` | `/v1/models` (alias `/models`) | Model alias, synthetic dual model, and all 38 packs |
| `GET` | `/v1/languages` (aliases `/v1/models/languages`, `/languages`) | All 38 packs with installed/loaded/download state |
| `GET` | `/v1/languages/{pack_id}` | One pack entry; `404` for unknown packs |
| `POST` | `/v1/languages/{pack_id}/download` | Download a pack (`200` if installed, `202` if started, `409` offline) |
| `POST` | `/v1/audio/transcriptions` (alias `/audio/transcriptions`) | Multipart transcription (OpenAI-compatible) |

### `GET /health`

Returns `status`, `model`, `default_language`, `loaded`, `packs` (`38`),
`max_loaded_models`, `offline`, `dual_language` (`fa-en`), `dual_packs`
(`["fa","en-fa"]`), and `languages_endpoint` (`/v1/languages`).

### `GET /v1/models`

Returns `{"object":"list","data":[...]}` with 40 entries: the generic
`tinyasr` alias (showing `default_pack`), a synthetic `fa-en` dual model, and
the 38 catalog packs with `languages`, `format`, `size`, `default`, and
`loaded`.

Language resolution (derived from the installed catalog keys):

1. A direct pack ID wins (`fa`, `ar`, `zh`, `bg-sr-hr-bs-sl-mk`, ...).
2. Otherwise the code must match a hyphen-separated language token in a pack
   ID; when several match, the smallest pack (fewest languages, catalog order
   on ties) is chosen (`en` → `en-fa`, `sr` → `bg-sr-hr-bs-sl-mk`,
   `de` → `fr-de`, `ru` → `en-ru-uk`).
3. Locale/region suffixes fall back to the primary subtag
   (`fa-IR` → `fa`, `en-US` → `en` → `en-fa`, `zh-CN` → `zh`).

### `GET /v1/languages`

Returns:

```json
{
  "object": "list",
  "data": [
    {
      "id": "fa",
      "languages": ["fa"],
      "format": "TZF7",
      "size": 35815700,
      "installed": true,
      "loaded": false,
      "download_status": "installed",
      "progress": 1.0,
      "received": 35815700,
      "total": 35815700,
      "error": null,
      "download": {"status": "installed", "received": 35815700, "total": 35815700, "progress": 1.0, "error": null}
    }
  ],
  "total": 38,
  "loaded": ["fa"],
  "max_loaded_models": 2,
  "english_pack": "en-fa",
  "offline": false
}
```

`installed` is true when a valid local file `<pack>.tzf.gz` exists in
`TINYASR_MODELS_DIR` or a verified `<sha256>.gz` exists in
`TINYASR_CACHE_DIR`. Validation checks both the catalog size and SHA-256.

### `POST /v1/languages/{pack_id}/download`

- Unknown pack → `404` `not_found`.
- Offline mode (`TINYASR_OFFLINE=1`) → `409` `offline` (checked before the
  installed check, so it returns `409` even for an installed pack).
- Already installed → `200` with `{"id": ..., "status": "installed", "installed": true, "download": {...}}`.
- Otherwise starts one background download per pack and returns `202` with
  `status: "downloading"`; poll `GET /v1/languages` or
  `GET /v1/languages/{pack_id}` for `progress`, `received`, `total`,
  `download_status`, and `error`.
- The download worker requires an `https://` catalog URL, writes chunks to a
  `.part` temp file in `TINYASR_CACHE_DIR`, rejects oversized/undersized
  files and SHA-256 mismatches, and atomically renames the verified file into
  place. Download state is kept in memory.

### `POST /v1/audio/transcriptions`

Multipart form fields:

| Field | Description |
|---|---|
| `file` | Required audio upload. Missing → `400`, empty → `400`. Temporary copy lives in `TINYASR_TMP_DIR` (mode `0700`) and is deleted after the request. |
| `model` | `tinyasr`/`default`/`auto`/`whisper-1`/empty use `language`; an explicit pack ID (e.g. `fa`, `ar`, `en-fa`) runs that pack natively and takes precedence over `language`; a language code (e.g. `ru`) selects the matching pack; `fa-en` is a legacy alias for the mixed plan. Unknown model names fall back to the default pack. |
| `language` | Language code or combination. Empty/`auto` uses the default pack. `en` runs English. `base+en` (or comma-separated) mixes base and English; `fa-en` is an alias for `fa+en`. `base+other+en` adds extra base passes. Requires a TinyASR pack or code; unknown → `400`. |
| `mix_english` | Defaults to ON for generic `model=tinyasr` requests. Use `0`/`false`/`off`/`no` to get native single-language behavior; `1`/`true`/`on`/`yes` explicitly enables it. Any other value → `400`. An explicit `+en` token always mixes. |
| `response_format` | `json` (default, `{"text":"..."}`), `text` (plain text), or `verbose_json` (for mixed requests adds `task`, `language`, `duration`, `words`, `packs`, `baseline`, `passes`, `gaps`, `replacements`, `warnings`, `elapsed_sec`). |
| `prompt`, `temperature` | Accepted for OpenAI compatibility and ignored. |

Client streaming behavior:

- `X-Orca-Transcription-Phase`: `partial` or `final` (anything else is treated
  as final). Final requests have scheduler priority over partials.
- `X-Dictation-Session` and `X-Dictation-Seq`: a per-session, strictly
  increasing request sequence. A partial whose sequence is not newer than the
  last accepted partial, or any partial arriving after that session's final,
  returns HTTP 200 `{"text":"","skipped":true}` immediately without reading or
  transcribing the audio. Queued partials that become stale before they run
  are also skipped without inference. Requests carrying both
  `X-Dictation-Session` and `X-Dictation-Seq` bypass the headerless
  growing-buffer prefix cache, so bounded dictation chunks neither pollute nor
  evict Orca's growing-stream cache entries.
- Headerless growing-buffer clients such as **Orca IDE's own microphone**
  send the whole accumulated PCM WAV on every preview (about every 1.5 s,
  growing by about 1.5 s of audio), with only
  `X-Orca-Transcription-Phase: partial` and no session/sequence headers.
  Orca's preview timeout is 8 s; its final request sends the same full buffer
  once without the phase header (30 s audio → 34.7 s timeout, 60 s → 45.4 s,
  120 s → 60.7 s, 240 s → 91.4 s, 600 s → 183.6 s). The server treats such
  requests as one growing stream per client/config: it reuses the cached
  transcript prefix for the audio already decoded, runs only the valid tail
  (previous duration minus a 1 s safe suffix, plus a 1 s context overlap),
  merges words on overlap boundaries, and returns HTTP 200
  `{"text":"","skipped":true}` for queued older partials superseded by a
  newer growing buffer, and for an out-of-order partial already fully covered
  by a longer final. Final requests are never cancelled by partials. An
  exact replay of a cached buffer returns the cached text immediately; a
  changed or truncated buffer is re-transcribed rather than reusing
  incompatible audio.

Mixed recognition runs the base pack and an English pass, then merges them:
the English pass inserts or replaces English words in internal/edge gaps and
corrects misrecognized base words using script-aware phonetic similarity
(Latin, Persian/Arabic, Cyrillic, Greek, Hebrew, Devanagari). It is
automatic and uses no user-maintained glossary or manual word list: built-in
stopword/function-word guards and an optional system English dictionary
penalty (for example `/usr/share/dict/words` or hunspell, when installed)
reduce false replacements. When the base pack already contains English (e.g.
`en-ru-uk` for `ru+en`), that pack is used for both passes; otherwise `en-fa`
is used for the English pass. Mixed requests use `verbose_json` fields for
diagnostics; native single-pack requests return the same `{"text":...}` shape
as before.

Accuracy is gated by independent acoustic evidence, still with no domain
term list. An all-English fallback when the base pass heard no words requires
substantive content (multiple content tokens or one technical/acronym/numeric
token) and agreement with an auto-language crop of the bilingual pack. Gap
insertions and crop replacements must be supported by both the full `en` pass
and an auto-language crop; a Persian-only auto-language crop is never used as
an English candidate, and lone lowercase/function words are rejected.

Error responses use `{"error":{"message":"...","type":"..."}}`:
`400` validation/unsupported language or `mix_english`, `404` unknown
language pack, `409` download attempted offline, `503` model unavailable
(e.g. offline with no installed/cached pack), `500` transcription failure.

## Models, cache, and environment variables

- At startup the server preloads the default base pack plus its English
  merger pack (default `fa` and `en-fa`, about 0.9 s) when `TINYASR_PRELOAD`
  is enabled, so the first dictation/Orca request does not pay model-load
  latency. Remaining packs load lazily on first request and are bounded by a
  max-2 LRU cache by default; eviction drops the loaded model object.
  Transcriptions run through a single dedicated inference worker: final
  requests are served first, and superseded partials are skipped before
  inference.
- 16 kHz mono 16-bit PCM WAV uploads (the dictation client's format) are read
  with the stdlib `wave` module; other formats/rates go through PyAV.
- Local model files `<pack>.tzf.gz` in `TINYASR_MODELS_DIR` are preferred when
  their size and SHA-256 match the catalog. Otherwise the server verifies and
  loads `TINYASR_CACHE_DIR/<sha256>.gz` directly (the same directory the
  download API writes to). Only if neither is valid does it fall back to
  TinyASR's own built-in cache/download path under TinyASR's default cache
  (`$XDG_CACHE_HOME/tinyasr`, usually `~/.cache/tinyasr`). The Silero VAD file
  is resolved from `TINYASR_VAD_PATH`, then
  `TINYASR_MODELS_DIR/silero_vad.onnx.gz`, then TinyASR's own default cache.
- Uploaded audio is written to `TINYASR_TMP_DIR` (default
  `$XDG_CACHE_HOME/tinyasr-tmp` or `~/.cache/tinyasr-tmp`, mode `0700`),
  removed after each request, and never retained.
- For headerless growing-buffer requests, decoded 16 kHz mono PCM and the
  normalized transcript are also kept in a bounded in-memory LRU prefix cache
  (default 4 streams / 64 MiB, total, never written to disk). Entries are
  evicted by LRU when either bound is exceeded; unchanged entries can serve
  exact repeats and prefix reuse, and temporary tail WAVs are deleted after
  each request like uploaded audio.

| Variable | Default | Purpose |
|---|---|---|
| `TINYASR_DEFAULT_LANGUAGE` | `fa` | Pack used when neither `model` nor `language` selects one |
| `TINYASR_MODEL` | unset | Legacy fallback for `TINYASR_DEFAULT_LANGUAGE` |
| `TINYASR_HOST` | `127.0.0.1` | Bind address |
| `TINYASR_PORT` | `18765` | Bind port |
| `TINYASR_MODELS_DIR` | `~/.local/share/tinyasr/models` | Local `<pack>.tzf.gz` and `silero_vad.onnx.gz` directory |
| `TINYASR_CACHE_DIR` | `~/.cache/tinyasr` | Verified `<sha256>.gz` pack cache (size + SHA-256 checked) and download API target; does not change TinyASR's own VAD download cache |
| `TINYASR_VAD_PATH` | unset | Explicit Silero VAD file; otherwise `TINYASR_MODELS_DIR/silero_vad.onnx.gz`, else TinyASR's own default cache |
| `TINYASR_MAX_LOADED_MODELS` | `2` | Maximum packs kept loaded (LRU) |
| `TINYASR_THREADS` | `4` | TinyASR native inference threads per loaded pack (clamped 1–64); dual packs run their passes concurrently |
| `TINYASR_PRELOAD` | `1` | Preload startup packs before accepting requests; `0`/`false`/`off`/`no` disables |
| `TINYASR_PRELOAD_PACKS` | unset | Comma- or semicolon-separated catalog pack IDs to preload; default is the default base pack plus its English merger pack (`fa,en-fa`) |
| `TINYASR_TMP_DIR` | `~/.cache/tinyasr-tmp` | Temporary upload directory (deleted after each request) |
| `TINYASR_PREFIX_CACHE_STREAMS` | `4` | Maximum in-memory growing-buffer prefix streams (clamped 1–32) |
| `TINYASR_PREFIX_CACHE_MB` | `64` | Maximum total in-memory prefix cache size in MiB (clamped 1–1024) |
| `TINYASR_OFFLINE` | `false` | `1`/`true`/`yes`/`on` forbids downloads (`POST .../download` returns `409` before the installed check) and network fetch; only local/cached packs work |

Installer overrides: `TINYASR_APP_DIR`, `TINYASR_PORT`, `PYTHON_BIN`.
Provider script overrides: `ORCA_PROVIDER_FILE`, `TINYASR_BASE_URL`,
`TINYASR_MODEL_ID`, `TINYASR_API_KEY`.

### Prefetch for offline use

```sh
~/.local/share/tinyasr/venv/bin/python scripts/download-models.py --list
~/.local/share/tinyasr/venv/bin/python scripts/download-models.py --languages fa,en,ar
~/.local/share/tinyasr/venv/bin/python scripts/download-models.py --all   # all 38 packs (~1.3 GB)
```

The prefetch script writes into TinyASR's default cache
(`~/.cache/tinyasr`). If `TINYASR_CACHE_DIR` is overridden, use the server's
`POST /v1/languages/{pack}/download` endpoint instead. Set `TINYASR_OFFLINE=1`
in the unit's environment after prefetching to forbid network downloads.

## systemd service

`tinyasr-speech.service` is a template: `scripts/install.sh` replaces
`@APP_DIR@` and `@PORT@` and installs it as
`~/.config/systemd/user/tinyasr-speech.service`, running
`venv/bin/python server.py` with loopback host/port and `Restart=on-failure`.

```sh
systemctl --user status tinyasr-speech.service
systemctl --user restart tinyasr-speech.service
journalctl --user -u tinyasr-speech.service -f
```

## Dictation app

Install and use **Persian Dictation** (GNOME right-side top-bar tray via
Ayatana AppIndicator, optional focus-safe preview overlay disabled by default,
Alt+X hold/toggle, automatic mixed English, 38-language settings list, live
typing/paste) using the full guide in
[`dictation/README.md`](dictation/README.md):

```sh
bash dictation/scripts/install.sh
```

Defaults: shortcut **Alt+X** (hold-to-talk; toggle mode selectable in
settings), base language `fa` with automatic mixed English **ON**, typing mode
incremental, streaming chunk cap `partial_chunk_sec=2.0` with
`partial_interval_sec=0.8`, `partial_overlap_sec=0.6` and a 60 ms controller
tick, preview overlay **`show_hud=false`** (tray status
only; no HUD window is created or mapped), GNOME shortcut name
`Persian Dictation`, settings toggle **"Detect English words while speaking
another language"**. The manual glossary UI and file are removed; existing
`glossary.json` is deleted on install.

## Tests and verification

Server tests are offline (fake model manager, no network, no live port
required; 93 tests including the performance/accuracy structural contracts):

```sh
~/.local/share/tinyasr/venv/bin/python -m unittest \
  tests.test_dual_language tests.test_server tests.test_server_languages \
  tests.test_server_growing tests.test_perf_contract -v
```

The model-backed performance/accuracy gate starts its own isolated server on
a free loopback port (never the live `18765` service), uses the committed
synthetic fixtures in `tests/fixtures/`, and checks latency budgets, golden
transcripts, RSS/threads and no retained temp audio:

```sh
~/.local/share/tinyasr/venv/bin/python scripts/perf_gate.py --require-models
```

Without `--require-models` it prints a clean `SKIP` (exit 0) when the TinyASR
model files are absent; with the flag it exits 2. The gate needs the TinyASR
virtualenv Python because it launches `server.py` with those dependencies.

Dictation unit tests (153 tests, 5 opt-in integration tests skipped;
no network, never contacts the live port 18765):

```sh
cd dictation
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 scripts/privacy_check.py
```

The 5 loopback integration tests are opt-in and skipped by default so
synthetic tones never hit the owner's live service. Start an isolated
`tinyasr-stt-server` on another loopback port (for example 18767) and point
`TINYASR_INTEGRATION_URL` at it; integration audio is an in-memory synthetic
tone, not real speech:

```sh
cd dictation
TINYASR_INTEGRATION_URL=http://127.0.0.1:18767/v1 \
  PYTHONPATH=src python3 -m unittest tests.test_integration_tinyasr -v
```

Live service checks:

```sh
curl -fsS http://127.0.0.1:18765/health
curl -fsS http://127.0.0.1:18765/v1/languages
```

### Streaming benchmark (synthetic audio)

Measured on 2026-12-30 with isolated, owner-free harnesses (never on the live
desktop): a deterministic controller simulation using a fake clock and a fake
client recorded request payloads for a synthetic speech-like signal, and a
separate isolated server on `127.0.0.1:18767` with the real `fa` + `en-fa`
packs transcribed synthetic `espeak-ng` speech. The live service on `18765` was
not benchmarked. The old baseline is the pre-change controller/server code.

| Recording | Old total uploaded | New total uploaded | Old final request | New final tail | Old max request | New max request |
|---|---|---|---|---|---|---|
| 10 s | 1.60 MB | 0.32 MB | 312.5 KB | 17.5 KB | 300.0 KB | 48.1 KB |
| 30 s | 12.13 MB | 0.98 MB | 937.5 KB | 19.4 KB | 918.8 KB | 48.1 KB |
| 60 s | 44.64 MB | 1.97 MB | 1875.0 KB | 21.3 KB | 1860.0 KB | 51.9 KB |
| 120 s | 184.52 MB | 3.92 MB | 3750.0 KB | 10.0 KB | 3746.2 KB | 51.9 KB |
| 240 s | 738.96 MB | 7.85 MB | 7500.0 KB | 10.0 KB | 7496.2 KB | 51.9 KB |

The new upload total stays close to the recorded audio (7.32 MB for 240 s)
instead of growing quadratically; partials stay bounded at 2.0 s plus the
at most 0.6 s overlap. Request counts in the simulation were the same (8/24/47/97/197
partials plus one final), so the saving is payload, not skipped updates.

Isolated single-request server timings on the same synthetic speech:

| Audio in one request | Old server | New server |
|---|---|---|
| 10 s (320,044-byte WAV) | 0.75 s | 0.55 s |
| 30 s (960,044-byte WAV) | 2.45 s | 1.86 s |
| 60 s (1,920,044-byte WAV) | 4.84 s | 4.02 s |

The old client sent a full-recording request for every partial and for the
final; the new client sends at most a bounded chunk and a 10–21 KB final tail.
Measured steady-state 1.2 s partial chunks on the isolated server took
0.11–0.12 s each, and 0.2–0.6 s tail-sized requests took 0.08–0.18 s. For
context, extrapolating the measured 60 s full-recording request linearly to
120 s/240 s gives about 10 s/19 s for the old final request, versus a tiny-tail
final request for the new client. These longer values are extrapolations, not
measured long-request timings.

WAV decode alone (`dual_language._load_pcm`, 240 s synthetic WAV): old
PyAV decode 31.5 ms with a peak of 17 threads (16 still alive afterwards);
new stdlib `wave` fast path 2.6 ms with a peak of 2 threads (1 afterwards).
The deployed server held 3 threads while serving the loopback integration
suite, versus ~4776 threads observed under the old server's accumulating
whole-buffer workload.

Later on 2026-12-30, a separate isolated `127.0.0.1:18767` server (never the
live port) transcribed a 78.1 s (2.50 MB) mixed `fa`+`en` synthetic
`espeak-ng` WAV. The previous server (sequential `fa` + `en-fa` passes,
TinyASR default 1 thread) took 4.95–5.68 s wall time; the new server
(`TINYASR_THREADS=4`, independent passes run concurrently) took 2.38–2.42 s
(2.1–2.4x faster) and returned byte-identical transcript text on every run.
Real microphone speech was not benchmarked on the live service, so the
relative speedup is the supported claim, not an exact live-audio latency.

### Orca headerless growing-buffer benchmark (synthetic audio)

Measured on 2026-12-30 on isolated loopback servers `18767` (new) and `18768`
(baseline commit `449adc0` extracted with `git archive`), never the live
service on `18765`. Audio was the 530 s synthetic `espeak-ng` corpus used
above; clips started at different utterance boundaries so benchmark clips
did not share prefixes. Models were warmed with an unrelated 2 s clip before
the monolithic runs. Threads stayed at 9 and no live traffic was sent.

Monolithic first request (one full-buffer request per clip, `verbose_json`;
includes normal inference; transcript characters matched between old and new):

| Audio in one request | Old wall | New wall | Old max RSS | New max RSS |
|---|---|---|---|---|
| 30 s | 0.888 s | 0.876 s | 266.9 MB | 265.7 MB |
| 60 s | 2.797 s | 1.991 s | 264.9 MB | 270.2 MB |
| 120 s | 4.099 s | 3.496 s | 272.1 MB | 317.9 MB |
| 180 s | 7.914 s | 7.192 s | 399.5 MB | 368.4 MB |
| 240 s | 5.711 s | 5.806 s | 400.0 MB | 377.4 MB |

Sequential Orca-style growing stream: one request in flight at a time, a
partial every 1.5 s of audio (same headerless growing WAV shape as Orca
IDE's microphone), then one final request replaying the full buffer. No
extra 1.5 s timer sleep was added, so these walls are lower bounds for a
real-time client; each new server process was restarted per clip (the first
request includes model load).

| Audio | Server | Requests | Total wall | Median partial | Max partial | Final replay | RSS / threads |
|---|---|---|---|---|---|---|---|
| 30 s | old | 20 | 15.897 s | 0.654 s | 1.633 s | 1.628 s | 403.0 MB / 9 |
| 30 s | new | 20 | 5.264 s | 0.180 s | 1.004 s | 0.029 s | 200.4 MB / 9 |
| 60 s | old | 40 | 52.724 s | 1.408 s | 2.905 s | 2.402 s | 404.8 MB / 9 |
| 60 s | new | 40 | 10.176 s | 0.192 s | 1.366 s | 0.032 s | 204.6 MB / 9 |
| 120 s | new | 80 | 27.799 s | 0.215 s | 1.303 s | 0.042 s | 210.0 MB / 9 |

The old server re-ran full inference for every growing partial; the new
server reused its cached prefix, so a 60 s growing stream spent 10.2 s total
instead of 52.7 s and each post-first partial stayed far below Orca's 8 s
preview timeout. The 120 s stream's final identical buffer replay took
42 ms from the cache instead of another full inference. A separate
three-request race (30 s partial, 33 s partial, 36 s final) skipped the
queued stale partial, skipped the running stale partial's response after
its inference left a useful cached prefix, and returned the final result in
1.50 s. Real microphone speech and Orca's actual UI timeout path still need
the owner's manual check on the live service.

### Startup preload and dictation-speed follow-up (synthetic audio)

Measured later on 2026-12-30 with isolated source processes on
`127.0.0.1:18767` (`TINYASR_OFFLINE=1`, `TINYASR_THREADS=4`, real `fa` and
`en-fa` packs, mixed Persian/English fixture audio); the live `18765` service
was not benchmarked and received no synthetic traffic.

- Startup preload: process start to healthy with `loaded:["fa","en-fa"]` took
  1.25 s; the first 2 s dictation chunk took 0.088 s. With
  `TINYASR_PRELOAD=0`, health was ready in 0.36 s with `loaded:[]` and the
  first identical request took 0.943 s (model load included). Preload trades
  about 0.9 s of startup time for an order-of-magnitude faster first request.
- Chunk latency on unique 2 s speech slices (cache bypass via dictation
  headers): median 0.105 s, range 0.083–0.428 s; 1 s chunks median 0.091 s;
  a 2 s final chunk median 0.124 s (max 0.126 s).
- Monolithic full-transcription requests: 60 s = 2.01 s, 120 s = 5.27 s,
  240 s = 9.78 s (360/767/1241 transcript characters).
- Headerless Orca-style growing streams at 1.5 s steps (40/80/160 requests):
  60 s total 7.99 s (median 0.144 s, final replay 0.166 s), 120 s total
  18.96 s (median 0.178 s, final 0.111 s), 240 s total 35.63 s (median
  0.174 s, final 0.152 s); RSS 380–402 MB and 9 threads.
- Thread sweep (same environment, 2 s chunk and full 22 s clip): 2/4/6/8/12
  threads gave full-clip medians 0.334/0.335/0.371/0.318/0.314 s with RSS
  235/273/332/352/389 MB; default `TINYASR_THREADS=4` remains the balance of
  speed and memory.
- Dictation controller realtime simulation (real local server; Persian
  5.06 s and English 11 s clips), old defaults (interval 1.2 s, overlap
  0.2 s, tick 120 ms) versus new defaults (0.8 s, 0.6 s, 60 ms): partial
  previews increased from 4 to 6 on Persian and 9 to 13 on English, with
  per-request medians around 0.03–0.07 s and final request latency 0.03–0.26 s
  across runs. Exact transcript text/similarity varied between simulation
  runs because TinyASR often returns empty or fragmented text on short
  arbitrary fixture slices (a pre-existing model behavior); therefore the
  owner's real-mic Alt+X test on the live service is the authoritative
  quality and speed check.

#### Final gating, thread-sweep and headless dictation rerun

Rerun after the accuracy-gating fix on the same isolated harnesses (source
tree `dual_language.py`, never the live `127.0.0.1:18765` service, no synthetic
traffic sent there):

Server thread sweep (`TINYASR_PRELOAD=1`, `TINYASR_OFFLINE=1`, fresh-session
dictation headers, 8 samples per chunk size; long mixed `fa1`/`jfk` fixture
loops):

| Threads | 1.0 s partial p50/p95 | 1.5 s partial p50/p95 | 2.0 s partial p50/p95 | 60 s long | 120 s long | RSS after long / host threads |
|---|---|---|---|---|---|---|
| 4 | 59.8 / 65.8 ms | 71.2 / 87.0 ms | 86.5 / 101.6 ms | 3.351 s | 7.515 s | 388 MB / 9 |
| 6 | 64.0 / 76.7 ms | 81.1 / 96.1 ms | 120.7 / 130.6 ms | 3.054 s | 5.901 s | 461 MB / 13 |
| 8 | 60.9 / 77.4 ms | 79.5 / 90.6 ms | 102.0 / 119.0 ms | 3.190 s | 6.569 s | 451 MB / 17 |

`TINYASR_THREADS=4` stays the default: it had the lowest 1.0–2.0 s chunk
latencies and lowest RSS; 6 threads won the two long mixed loops in this run
but used more memory and threads. The 60 s and 120 s loops returned 360 and
767 transcript characters (the pre-fix over-strict gating had dropped them to
0 and 143).

Headless dictation end-to-end run through the real `TranscriptionClient` and
`DictationController` against the isolated server: 10.411 s real Persian
fixture (`fa1` + 0.30 s silence + `fa1`), default background executor, real
wall clock, fake inserter asserting every live/final update matched the
controller text, 3 trials per preset. Legacy preset = interval 1.2 s, overlap
0.2 s, 120 ms tick; current defaults = 0.8 s, 0.6 s, 60 ms tick:

| Metric | Legacy 1.2/0.2 | Current 0.8/0.6 |
|---|---|---|
| Partial requests per trial | 8 | 12 |
| Live updates per trial | 3 | 4 |
| First text from start (median) | 1.165 s | 0.917 s |
| Partial request latency (median / p95) | 63.1 / 86.1 ms | 69.2 / 101.0 ms |
| Live chunk-end → insert (median / p95) | 126.6 / 205.7 ms | 165.7 / 376.6 ms |
| Stop → final insert (median / p95) | 93.3 / 123.0 ms | 25.8 / 26.4 ms |
| Final request (median / p95) | 93.1 / 122.7 ms | 25.6 / 26.2 ms |
| Final chars per trial | 30 / 30 / 30 | 27 / 27 / 27 |

The current preset shows text about 0.25 s sooner and finalizes about 3.6×
faster; its chunk-end→insert metric is higher because shorter intervals send
earlier chunks ending at earlier quiet dips and then wait for the next tick.
All final app text matched the controller's final transcript across all 6
runs.

### Orca 1.4.328 one-shot client and native-PCM speed fix (synthetic audio)

Measured on 2026-12-31 on isolated loopback servers (`TINYASR_OFFLINE=1`,
`TINYASR_PRELOAD=1`, `TINYASR_THREADS=4`, real `fa` + `en-fa` models, synthetic
owner-free `espeak` speech). The live `127.0.0.1:18765` service was never
benchmarked and received no synthetic traffic.

Two separate causes were found for the owner-visible slowdown:

1. **Orca 1.4.328 buffers the whole recording in the client.** The new
   OpenAI-compatible dictation client keeps the recording (max 600 s),
   converts it to 16 kHz mono WAV at stop, and sends one multipart
   `POST /audio/transcriptions` with `model`, `language=fa` and
   `dictation.wav`. It sends no `X-Orca-Transcription-Phase` or
   `X-Dictation-Session/Seq` headers and no `mix_english` field. The server
   therefore handles it correctly as a single headerless final request:
   there is **no live preview** and inference happens only at stop. This is
   client-side behavior; changing Orca is out of scope for this repository.
   The pre-fix live journal showed only such one-shot requests (0.23–3.10 s
   for 6.5–76.4 s recordings), never growing partials from the new client.
2. **Server-side redundant decode/crop work.** `dual_language.py` now converts
   the recording's 16-bit PCM to float32 once and calls TinyASR's native
   `_native.transcribe` entry point with the exact same 1024-sample frames
   produced by the public PyAV path. This skips repeated FFmpeg/PyAV decodes
   for the base, English, extra-language and verification-crop passes and
   avoids temporary crop WAV files for native models. Non-native/test models
   keep the public `transcribe(path)` fallback. Native output matched the
   public path exactly on 81 piece/word comparisons across 27 fixtures
   (`fa`, forced `en`, auto language): 0 differences.

Isolated before/after benchmark (`dual_language.py` at base commit `43863d1`
versus this change; same host, alternating runs):

| Measurement | Before (`43863d1`) | After |
|---|---|---|
| Startup ready (preload `fa`+`en-fa`) | 1.302 s | 1.092 s |
| 2 s dictation chunk, median / p95 (fresh sessions) | 105.5 / 136.0 ms | 77.6 / 101.8 ms |
| Full one-shot 20 s mixed (`fa`+`en`) | 1.048 s | 0.743 s |
| Full one-shot 20 s pure Persian | 0.925 s | 0.700 s |
| Full one-shot 60 s pure Persian | 2.399 s | 1.665 s (variants 1.665–2.366 s) |
| Full one-shot 60 s mixed | 2.612 s | 2.681 s (noise; mixed 60 s is inference-bound) |
| Full one-shot 120 s mixed / pure | 4.453 / 4.623 s | 4.604 / 4.545 s (noise) |
| Accuracy fixtures compared against `43863d1` | — | 19 fixtures, 0 transcript/gap/replacement differences |

The old `0796aab` baseline had a separate crop-explosion problem on long
Persian audio (for example 238 forced-English crop calls on a synthetic
50-word case, versus one full English pass after gating). The new structural
test in `tests/test_perf_contract.py` pins the auto-crop gating and the
native-PCM contract without loading model weights.

`scripts/perf_gate.py` is the durable model-backed guard (21 checks). It checks:

- startup preload (`fa`+`en-fa`, 4 threads) and that `/health` is ready;
- first 2 s chunk and 8 fresh-session 2 s dictation chunks (median ≤ 0.18 s,
  p95 ≤ 0.35 s; measured 0.0824 / 0.1071 s on the verified run);
- full one-shot 10 s mixed/pure (fresh sessions, best of 3 ≤ 1.00 / 0.90 s;
  measured 0.476 / 0.341 s), 20 s mixed/pure (≤ 1.05 s each; measured
  0.761 / 0.707 s), 30 s mixed/pure (≤ 2.10 s each; measured 1.065 / 0.890 s)
  and 60 s mixed/pure (≤ 3.60 / 3.40 s; measured 2.189 / 2.481 s) — best-of-3
  absorbs shared-host transient noise while still catching regressions;
- two concurrent 10 s requests (mixed + pure) both return correct text and
  finish within 2.80 s total (measured 0.916 s total);
- a second, non-preloaded server starts healthy in ≤ 6.00 s (measured
  0.312 s) and its first 10 s mixed request including lazy model load takes
  ≤ 4.00 s (measured 1.301 s), while the following preloaded request takes
  ≤ 1.00 s (measured 0.527 s);
- exact golden transcripts for `tests/fixtures/perf_fa.wav` (Persian),
  `perf_en.wav` (English) and `perf_mixed.wav` (Persian+English, ≥4 gaps);
- RSS ≤ 900 MB, threads ≤ 32, and an empty server temp directory after the
  run (measured 446 MB and 9 threads; no retained audio); the temp
  directories are removed on exit.

All fixture audio is short, owner-free synthetic speech; long gate streams
are built in memory and never written into the repository.

### Voice plugin capture and server keep-alive fixes (2026-12-31)

Owner-visible failures were fixed in the OpenCode voice plugin
(`~/.config/opencode/voice-plugin/opencode-voice-persian/`, outside this
repository; pre-edit backups end in `.bak-20261231-092657`) and in this server:

1. **Recording startup/wait**: the PulseAudio path spawned `sox`, whose
   PulseAudio backend took 2.5–3 s to produce its first bytes (a 0–44 byte WAV
   on quick presses). `lib/stt.js` now records with `parec` into memory
   (16 kHz mono s16le, 20 ms latency), builds the WAV header on stop, and
   unlinks the temporary WAV in the pipeline/cancel `finally`. A quick press
   now has usable audio immediately (44,800 bytes in 1.5 s headless), and no
   audio remains in `/tmp`.
2. **Cut-off/overlapping recordings**: a broad
   `pkill -9 -f 'sox.*opencode-stt'` could kill unrelated captures. It was
   removed; stop/cancel only signals the tracked child PID and discards its
   PCM. Server-side VAD handles silence, so capture-side silence trimming is
   off by default.
3. **Hanging normalization**: LLM normalization had no request timeout and
   retried on timeout; with the configured remote endpoint whose
   `OPENCODE_API_KEY` is unset, every dictation waited or warned. The client
   now fails fast (5 s timeout, 1 retry, no retry on timeout/abort), skips
   normalization silently when the endpoint/key is unavailable, and falls back
   to the raw transcript on error. Warnings/errors append to
   `~/.local/state/opencode-voice/debug.log` without transcript or audio.
4. **Server disconnects**: uvicorn closed idle HTTP keep-alive connections
   after its default 5 s. A live probe reproduced a `BrokenPipeError` on the
   next request after 6.2 s idle. `server.py` now sets
   `KEEP_ALIVE_TIMEOUT_SEC = 75.0` and passes `timeout_keep_alive` to
   `uvicorn.run`; the same 6.2 s idle probe returns HTTP 200 on the second
   request, and `tests/test_perf_contract.py` pins the timeout at ≥ 60 s.

Plugin verification: `node --check` passes; a deterministic harness with a
fake `parec` streaming the committed Persian fixture through the real plugin
and live server delivered `سلام، حال شما که تو نه، امروز نه ماه` with
`complete.available() == false`, no normalization attempt, and no leftover
WAV. Real microphone capture in the OpenCode host and the host's GUI plugin
loading remain owner/parallel-worker checks; a host restart was not performed
in this worker.

### Accuracy gating validation (owner-free fixtures)

The final `dual_language.py` was compared with the previous commit on the 8
owner-free pure-Persian fixtures, the mixed/English fixtures, 6 concatenated
Persian+English combinations, and deterministic model-double scenarios:

- 8 pure-Persian fixtures: 0 false Latin tokens and 0 replacements/gaps in
  both versions; the gating did not regress clean Persian input.
- Mixed/English fixtures: `mixed-fa-jfk.wav`, the 11 s clipped mixed fixture,
  `en_deepseek` (`Deep Seek 4.1 …`) and `en_numbers` (`Version 4.1 … 2026.`)
  produced identical output before/after; all 6 concatenated `fa1`+English
  combinations were identical.
- Deterministic model-double gating scenarios: 3/3 deliberate false positives
  were rejected after the change (unsupported crop replacement, Persian-crop
  gap, lone lowercase baseline fallback) versus 0/3 before; 3/3 genuine
  English cases were preserved, including a gap technical token (`ADS`) that
  the earlier code missed.

### Visual QA screenshots

`dictation/artifacts/screenshots/` contains fresh renders produced on an
isolated `Xvfb` display (never the live desktop):

- `hud-*.png` — dark and light HUD states from `persian_dictation.preview`:
  listening (hold), listening (toggle), listening-light, listening empty,
  processing, processing-light, done, done-light, error, error-light. Red
  recording dot/waveform, `fa+en` language chip, mode-aware Alt+X hint, and
  Persian HUD labels with English chips are visible.
- `settings-top.png` — actual `SettingsDialog` with the English mixed-English
  toggle default ON, shortcut mode, base/additional language, typing,
  microphone, autostart, feedback, service check, and Alt+X.
- `settings-languages.png` — actual `SettingsDialog` loaded against the live
  loopback `GET /v1/languages`: all 38 packs with installed/loaded state and
  Download / Installed buttons.
- `settings-languages-states-demo.png` — the same settings window with
  deterministic demo entries to exercise downloading percentage and failed
  download / Retry states. This is a UI-state demo, not live download state;
  `settings-languages.png` is the live catalog render.
- `tray-states.png` — isolated `Xvfb` tray QA sheet using the actual
  `tray.py` labels/tooltip and bundled PNGs: four red recording frames,
  idle/done, processing, error icons, and the English menu states. A bare
  Xvfb session has no GNOME Shell panel/AppIndicator host, so this sheet
  verifies assets and labels rather than a live panel grab.

### Manual owner checks (not automated)

The automated tests and isolated Xvfb renders do not exercise the live
desktop. Please verify on the real GNOME Wayland session:

- [ ] Physical **Alt+X** press-and-hold records; releasing the key stops and
  finalizes real-time (not a simulated timeout). No keys are grabbed.
- [ ] Toggle mode (Settings → Shortcut mode → Toggle): first Alt+X starts,
  second Alt+X stops, in a real focused app.
- [ ] A real microphone voice recording produces Persian text; mixed Persian +
  English speech returns English words in Latin script; switching
  "Detect English words while speaking another language" off returns native
  Persian behavior.
- [ ] Live typing (incremental) and paste-at-end modes insert into a real
  focused editor without stealing focus, and Cancel restores the clipboard.
- [ ] A long dictation (30 s+) finalizes promptly; no growing whole-buffer
  uploads or thread growth appear while listening.
- [ ] Orca 1.4.328 sends a mixed Persian/English request to `127.0.0.1:18765`
  and gets usable text; verify real-speech stop-to-text latency and accuracy.
  Note: the current Orca client buffers the whole recording and sends one
  final request, so no live preview is expected from the server; no
  audio/transcript files are retained on disk.
- [ ] Right-side tray menu appears correctly in the real GNOME panel and no
  extra window appears by default; enabling **Show preview overlay (optional)**
  in Settings shows the focus-safe overlay and disabling it hides it again.
- [ ] A fresh public clone installs and its tests pass on a clean machine.

## Uninstall and rollback

### Dictation

```sh
bash dictation/scripts/uninstall.sh            # keeps ~/.config and ~/.cache
bash dictation/scripts/uninstall.sh --purge    # also removes config/cache
```

It stops the daemon/keylistener, removes only our GNOME custom shortcut entry
and any legacy top-bar extension, removes the user unit, autostart entry,
launcher, app files, icons, keylistener unit, and `ydotoold` unit/socket.
Other custom shortcuts remain untouched. The initial GNOME custom-keybindings
list is backed up at
`~/.config/persian-dictation/gnome-custom-keybindings.backup.json`; see
`dictation/README.md` for restoring it.

### Server

Each run of `scripts/install.sh` copies any existing installed
`server.py` and `dual_language.py` to
`<file>.bak-<timestamp>` before overwriting them. To roll back a server update,
restore the newest pair made by the same timestamp and restart:

```sh
STAMP="$(for f in ~/.local/share/tinyasr/server.py.bak-*; do
  s="${f##*.bak-}"
  test -f ~/.local/share/tinyasr/dual_language.py.bak-"$s" && printf '%s\n' "$s"
done | sort | tail -n 1)"
test -n "$STAMP"
cp -p ~/.local/share/tinyasr/server.py.bak-"$STAMP" ~/.local/share/tinyasr/server.py
cp -p ~/.local/share/tinyasr/dual_language.py.bak-"$STAMP" ~/.local/share/tinyasr/dual_language.py
systemctl --user restart tinyasr-speech.service
curl -fsS http://127.0.0.1:18765/health
```

Alternatively, if your clone has a previous commit or tag (this public repo
has no tags yet, so use an earlier commit hash), check it out and re-run
`./scripts/install.sh`. To remove the server entirely:

```sh
systemctl --user disable --now tinyasr-speech.service
rm -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/tinyasr-speech.service"
systemctl --user daemon-reload
# Only if the installer enabled linger for this service:
loginctl disable-linger "$USER"
# Installed code and venv (model cache is separate; remove only if desired):
rm -rf "${TINYASR_APP_DIR:-$HOME/.local/share/tinyasr}"
# Optional model cache cleanup:
# rm -rf "${XDG_CACHE_HOME:-$HOME/.cache}/tinyasr" "${XDG_CACHE_HOME:-$HOME/.cache}/tinyasr-tmp"
```

## License and attribution

This repository's wrapper code and dictation app are released under the MIT
License (see [LICENSE](LICENSE)). The separately installed `tinyasr` package
and its models are **GPL-3.0-or-later**; Silero VAD is MIT. See
[NOTICE.md](NOTICE.md) for the verified third-party summary. No model files,
`tinyasr` binaries, or private audio are committed to this repository.
