# Persian Dictation

Persian/English live dictation for GNOME Wayland (Ubuntu), backed by the
local TinyASR service at `http://127.0.0.1:18765/v1`. Audio is sent only to
that loopback service, transcribed in memory, and typed into the focused
application.

## Features

- **Alt+X global shortcut** with two modes: **Hold to talk** (hold to record,
  release to finalize; real release detected through a passive read-only key
  listener on Wayland, no key grabs) and **Toggle** (press to start, press
  again to stop). If Alt+X is already taken, install only uses fallbacks
  `Ctrl+Alt+D`, `Super+Alt+X`, `Ctrl+Alt+K` when needed.
- **Automatic mixed English** (default ON): speak Persian and English
  naturally; English words come back in Latin script. No user-maintained
  glossary or manual word list; built-in stopword/function-word guards and an
  optional system dictionary reduce false swaps. Disable with the settings
  toggle **"Detect English words while speaking another language"**.
- **All 38 TinyASR language packs** listed in Settings with installed/loaded
  state, download buttons, progress percentage, Retry on failure, and a
  Refresh button. Choose a base language and an optional additional language;
  English can be combined automatically.
- **Tray-only default; optional focus-safe preview overlay**: by default
  `show_hud=false` and no HUD window is created or mapped — the tray icon
  shows status. Enabling **Show preview overlay (optional)** in Settings maps
  the display-only HUD (Persian labels, English `fa+en`/`Alt+X` chips, animated
  waveform, red recording indicator and timer, live transcript preview,
  mode-aware shortcut hint, processing/done/error states, light/dark themes).
  It has no editable/focusable text widgets and never takes keyboard focus
  from the target app.
- **Right-side top-bar tray (Ayatana AppIndicator)** with English labels:
  Start/Stop Dictation, Cancel, Settings, About, Quit; tooltip
  `Persian Dictation — local speech to text`. It is the sole app top-bar
  button; no GNOME Shell extension is installed. While listening, the tray
  icon animates four red recording frames (350 ms each).
- **Incremental streaming for long dictations**: partial requests send only
  uncommitted audio in bounded chunks (default `partial_chunk_sec=2.0` with
  `partial_interval_sec=0.8` and `partial_overlap_sec=0.6` across a cut that
  was not on a quiet frame, driven by a 60 ms UI tick), and the final request
  sends only the unprocessed tail — committed audio is never re-sent. Stale
  partials are skipped by the server, and dictation-session chunks bypass the
  server's Orca prefix cache. Tray-only default means no extra window steals
  space or focus.
- **Live typing modes**: incremental live draft updates the focused field as
  you speak, or paste-at-end inserts once when finished. Clipboard contents are
  restored; Cancel removes the draft.
- **Settings**: English-first instant-save rows for the mixed-English toggle,
  global shortcut enable/disable, shortcut mode, base language, additional
  language, active language combination, live typing mode, microphone,
  autostart, sound feedback, desktop notifications, **Show preview overlay
  (optional)** (off by default), service URL/health check, all 38 language
  packs, usage/privacy notes, and About.
- **Autostart at login** via `~/.config/autostart/persian-dictation.desktop`
  and systemd user service.
- **Privacy**: no audio or transcript is written to disk; logs contain only
  lifecycle events and never transcript/audio payloads; the service URL must
  be loopback. The settings and config directory contain no `glossary.json`.

## Requirements

- Ubuntu with GNOME Wayland (tested on Ubuntu 26.04 LTS / GNOME 50), Python
  >= 3.12, and a running shared TinyASR service on `127.0.0.1:18765` (install
  the server from the repository root first; see `../README.md`).
- Preinstalled GUI libraries: `python3-gi`, `gir1.2-gtk-4.0`,
  `gir1.2-adw-1`, `gir1.2-ayatanaappindicator3-0.1`, and GTK 3.
- Passwordless `sudo -n` (the installer needs root for `ydotoold` and the
  passive key listener service, and installs only missing packages from:
  `ydotool`, `wl-clipboard`, `pulseaudio-utils`, `fonts-vazirmatn`).
- `parec`/`pactl` (PulseAudio/PipeWire), `/dev/uinput`, and `/dev/input`
  readable by the root key listener.

There are no pip dependencies for the dictation app (`requirements.txt` only
documents the system packages).

## Install

From a clone of `https://github.com/gitsatra/tinyasr-stt-server`:

```sh
bash dictation/scripts/install.sh
```

The installer is idempotent and:

1. Installs missing system tools/fonts if needed (`ydotool`,
   `wl-clipboard`, `pulseaudio-utils`, `fonts-vazirmatn`).
2. Installs and enables the root service
   `/etc/systemd/system/persian-dictation-ydotoold.service` (uinput socket
   `/run/persian-dictation-ydotoold.sock` owned by your user).
3. Copies the app to `~/.local/share/persian-dictation`, icons to
   `~/.local/share/icons/hicolor/64x64/apps`, and writes the launcher
   `~/.local/bin/persian-dictation`.
4. Seeds `~/.config/persian-dictation/config.json` with defaults (`language:
   fa`, `auto_english: true`, `hotkey: <Alt>x`, `trigger_mode: hold`,
   `typing_mode: incremental`, `partial_chunk_sec: 2.0`,
   `partial_interval_sec: 0.8`, `partial_overlap_sec: 0.6`,
   `autostart: true`) only on first install;
   existing values are preserved on reinstall (the hotkey/label are refreshed
   to match the registered GNOME shortcut), and any legacy `glossary.json` is
   **deleted**. Loading a pre-`config_version: 2` config migrates only the old
   exact default pair (`partial_interval_sec: 1.2`,
   `partial_overlap_sec: 0.2`) to `0.8`/`0.6`; custom interval/overlap values
   are preserved.
5. Writes `~/.config/systemd/user/persian-dictation.service` and
   `~/.config/autostart/persian-dictation.desktop`, respecting the existing
   `autostart` setting.
6. Registers only our GNOME custom shortcut: name `Persian Dictation`,
   binding `<Alt>x` (Alt+X) when free, command
   `~/.local/bin/persian-dictation shortcut`.
   Existing custom shortcuts are preserved. The pre-install custom-keybindings
   list is backed up once to
   `~/.config/persian-dictation/gnome-custom-keybindings.backup.json`, and the
   active entry is recorded in
   `~/.config/persian-dictation/keybinding.json`.
7. Removes any legacy `persian-dictation@local` top-bar extension from earlier
   versions (only that UUID; all other GNOME extensions are preserved). The
   right-side tray icon is the only app top-bar button.
8. Installs the root passive key listener service
   `/etc/systemd/system/persian-dictation-keylistener.service`, which opens
   `/dev/input` read-only to detect Alt+X press/release and never grabs or
   injects input.
9. Restarts the user daemon and waits for its socket.

Verify after install:

```sh
persian-dictation status --json
gsettings get org.gnome.settings-daemon.plugins.media-keys custom-keybindings
gsettings get \
  org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/persian-dictation/ \
  binding
curl -fsS http://127.0.0.1:18765/health
```

The GNOME shortcut uses the path
`/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/persian-dictation/`
with name `Persian Dictation` and command
`~/.local/bin/persian-dictation shortcut`.

## Usage

1. Put the cursor in the target app (editor, browser, terminal, chat).
2. Hold **Alt+X** while speaking, then release to finalize and insert. In
   **Toggle** mode press Alt+X once to start and again to stop.
3. Status defaults to the tray icon (listening animates red; no extra window
   appears). If you enable **Show preview overlay (optional)** in Settings, the
   focus-safe HUD also shows the recording indicator, live preview, `fa+en`
   language chip, and mode-aware hint.
4. Use the right-side tray menu (English labels) to start/stop, cancel, open
   Settings/About, or Quit.

### Shortcut modes

Choose **Settings → Shortcut mode**:

- **Hold to talk (Alt+X)** — default; hold records and real key release
  finalizes.
- **Toggle (Alt+X)** — press to start, press again to stop.

Disable **Enable global shortcut** to release only our GNOME shortcut without
uninstalling.

### CLI

```sh
~/.local/bin/persian-dictation start
~/.local/bin/persian-dictation stop
~/.local/bin/persian-dictation toggle
~/.local/bin/persian-dictation cancel
~/.local/bin/persian-dictation status
~/.local/bin/persian-dictation status --json
~/.local/bin/persian-dictation shortcut press
~/.local/bin/persian-dictation shortcut release
~/.local/bin/persian-dictation settings
~/.local/bin/persian-dictation about
~/.local/bin/persian-dictation quit

~/.local/bin/persian-dictation languages list [--json]
~/.local/bin/persian-dictation languages download <pack-id>
~/.local/bin/persian-dictation languages set-base fa --extra ar
~/.local/bin/persian-dictation config list
~/.local/bin/persian-dictation config get auto_english
~/.local/bin/persian-dictation config set auto_english false
~/.local/bin/persian-dictation autostart on|off|status
```

### Settings window

Open from the tray **Settings** item or `persian-dictation settings`. Rows
save immediately:

- **Detect English words while speaking another language** — default ON;
  automatic mixed recognition with no user-maintained word list.
- Enable global shortcut; shortcut mode; base language; additional language;
  active language combination (`fa+en`); live typing mode; microphone;
  autostart; sound feedback; desktop notifications; **Show preview overlay
  (optional)** (default OFF); global shortcut key.
- **Service**: editable URL (loopback only) and **Check** button querying
  `/health`.
- **Languages**: `38 packs · N installed · loaded: ...`, Refresh, and all 38
  packs with size, state, and Download / progress `%` / Retry / Installed
  buttons. Downloads use the server's verified download API.
- **How to use and privacy**: usage notes, privacy statement, version.

### Change the shortcut binding

Edit the GNOME custom shortcut in GNOME Settings → Keyboard → Custom
Shortcuts → **Persian Dictation**, or via `gsettings`:

```sh
gsettings set \
  org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/persian-dictation/ \
  binding '<Control><Alt>d'
```

Then update `hotkey_label` in the settings/config so status/HUD show the new
label, and restart the daemon (`systemctl --user restart
persian-dictation.service`). The key listener currently watches Alt+X
specifically; keep Alt+X for hold/toggle operation.

## Privacy

- Audio is captured in memory and sent as multipart to the loopback TinyASR
  service; no audio file is written to disk and no external host is contacted.
- Transcripts stay in memory and are inserted into the focused app; they are
  not logged or persisted. Logs contain lifecycle events only.
- Clipboard contents are saved/restored where applicable; Cancel removes the
  draft.
- `glossary.json` is not created, and installs remove any legacy file.
- Automated check:

```sh
PYTHONPATH=src python3 scripts/privacy_check.py
```

It checks source for audio file I/O, transcript/audio logging, loopback-only
service URLs, no external HTTP libraries, and a clean config directory.

## Tests

Run from `dictation/` (153 tests: 148 unit tests plus 5 opt-in integration
tests skipped by default; offline, does not contact the live service on
`127.0.0.1:18765`):

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 scripts/privacy_check.py
```

The suite has 148 unit tests plus 5 opt-in loopback integration tests (153
total when the integration server is enabled).
Unit tests cover config defaults/atomic persistence/HUD opt-in and chunk
clamps, client request fields/phase-session-sequence headers/`Skipped`/error
mapping/loopback guard, controller committed-offset streaming/overlap
merge/stale-final handling/incremental and paste typing, recorder slice
helpers, daemon shortcut/settings wiring/HUD-default-off app hold, installer
shortcut append/remove/backup/conflict + autostart + legacy extension cleanup,
CLI, settings helpers and 38-pack UI copy, tray labels/state/animation helper,
HUD focus-safety/labels, keyboard parsing, and wave/inserter utilities.
- `test_integration_tinyasr.py` is skipped unless `TINYASR_INTEGRATION_URL`
  points at an isolated loopback server (never the live `:18765` service), so
  running the default suite sends no synthetic audio to the owner's service.
  With an isolated server it uses an in-memory synthetic tone (not real
  speech) and checks `/health`, 38-pack catalog via the client, mixed `fa+en`
  final/partial requests, and native `fa` with `mix_english=0`; it asserts
  request/response plumbing only, not transcription accuracy.
- Streaming/payload measurements and the isolated WAV-decode comparison are
  recorded in `../README.md` under **Streaming benchmark (synthetic audio)**.
- The Orca 1.4.328 one-shot client findings, native-PCM fast-path timings and
  the model-backed `scripts/perf_gate.py` budgets/golden-fixture checks are in
  `../README.md` under **Orca 1.4.328 one-shot client and native-PCM speed fix
  (synthetic audio)**. Model-free structural contracts live in
  `../tests/test_perf_contract.py`; run the model-backed gate with the TinyASR
  virtualenv Python:

  ```sh
  ~/.local/share/tinyasr/venv/bin/python scripts/perf_gate.py --require-models
  ```

  The gate uses its own free loopback port, never the live `18765` service.
- No test injects live keyboard/mouse input, reads real `/dev/input` to
  simulate key presses, or automates the desktop.

### Visual QA screenshots

Visual QA screenshots live in `artifacts/screenshots/`, rendered on an
isolated `Xvfb` display (never the live desktop) with the actual app code. The
settings screenshots predate the optional preview-overlay switch; the HUD
preview images remain valid for the optional overlay:

- `hud-listening.png`, `hud-listening-toggle.png`,
  `hud-listening-light.png`, `hud-listening_empty.png`,
  `hud-processing.png`, `hud-processing-light.png`, `hud-done.png`,
  `hud-done-light.png`, `hud-error.png`, `hud-error-light.png` — HUD preview
  states showing the red listening dot/waveform, `fa+en` chip, mode-aware
  Alt+X hints, Persian labels, and dark/light palettes.
- `settings-top.png` — actual settings window with the mixed-English toggle
  ON by default and the main controls visible (the scrolling window continues
  below).
- `settings-languages.png` — actual settings window populated from the live
  loopback `GET /v1/languages`, showing all 38 packs, sizes, Installed and
  Download buttons.
- `settings-languages-states-demo.png` — deterministic demo of downloading
  (`63%`) and failed download (`Retry`, SHA-256 error) row states; not a live
  download.
- `tray-states.png` — isolated Xvfb tray QA sheet built from the real
  `tray.py` labels/tooltip and bundled icon PNGs: four red recording frames,
  idle/done, processing, error, and English menu states. A bare Xvfb display
  has no GNOME Shell panel/AppIndicator host, so actual panel placement is a
  manual check.

### Remaining manual checks (owner)

Not verified by automation; please check on the real GNOME session:

- [ ] Physical Alt+X hold/release records and releases in real time (no fake
  hold, no key grab).
- [ ] Toggle mode starts on first Alt+X and stops on second Alt+X.
- [ ] Real microphone Persian speech is recognized; mixed English words come
  out Latin; turning the settings toggle off disables mixed English.
- [ ] Live typing and paste-at-end insert into a real focused app, Cancel
  restores clipboard; with the optional overlay enabled, it never steals focus.
- [ ] A long dictation (30 s+) finalizes promptly without growing uploads or
  thread count.
- [ ] Orca 1.4.328 mixed Persian/English request works via `127.0.0.1:18765`;
  verify real-speech stop-to-text latency/accuracy. The current Orca client
  buffers the entire recording and sends one final headerless request, so
  live preview is not provided by the server (this is client behavior, not a
  dictation-app regression).
- [ ] Tray icon/menu appears correctly in the live GNOME panel and no extra
  window appears by default; enabling **Show preview overlay (optional)**
  shows the overlay and disabling it hides it.
- [ ] No audio/transcript files appear in cache/config after real dictation.
- [ ] A fresh public clone installs and its tests pass on a clean machine.

## Uninstall and rollback

```sh
bash dictation/scripts/uninstall.sh            # remove app, services, shortcut; keep config/cache
bash dictation/scripts/uninstall.sh --purge    # also remove ~/.config and ~/.cache/persian-dictation
```

The uninstaller stops daemon/services, removes only our GNOME shortcut entry
and any legacy top-bar extension, removes
user/systemd/passive-keylistener files, app/launcher/icons, keybinding record,
and the `ydotoold` unit/socket. Other custom shortcuts and extensions are
untouched. System packages are not removed automatically.

Restore the original GNOME custom-keybindings list from the backup created at
install time (this replaces the current list, including shortcuts created
later):

```sh
gsettings set org.gnome.settings-daemon.plugins.media-keys custom-keybindings \
  "$(python3 -c 'import json; d=json.load(open("'"$HOME"'/.config/persian-dictation/gnome-custom-keybindings.backup.json")); print("[" + ", ".join(repr(p) for p in d["value"]) + "]")')"
```

If the old file was removed by `--purge`, the backup path is inside the config
directory; back it up before purging. To roll back an update without
uninstalling, check out a previous commit and re-run `bash
dictation/scripts/install.sh` (existing config is preserved; only the
shortcut key/label are refreshed to match the registered GNOME shortcut).

## Project structure

- `src/persian_dictation/`: `cli.py`, `daemon.py`, `controller.py`,
  `recorder.py`, `client.py`, `wav.py`, `inserter.py`, `installer.py`,
  `config.py`, `hud.py`, `settings_ui.py`, `tray.py`, `shortcut.py`,
  `keylistener.py`, `preview.py`, `screenshot.py`, and `styles/hud.css`.
- `scripts/`: `install.sh`, `uninstall.sh`, `build_icons.py`,
  `privacy_check.py`.
- `tests/`: unit tests and the loopback TinyASR integration test.
- `icons/`: bundled tray/application SVG/PNG icons (including four red
  recording frames).
- `artifacts/screenshots/`: visual QA screenshots rendered on isolated Xvfb.

## License

The dictation app is MIT-licensed as part of this repository (see
[`../LICENSE`](../LICENSE)). TinyASR is a separate GPL-3.0-or-later dependency;
see [`../NOTICE.md`](../NOTICE.md).
