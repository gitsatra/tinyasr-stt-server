# Third-party notices

`tinyasr-stt-server` and its `dictation/` app are MIT-licensed wrapper code
(see [LICENSE](LICENSE)). They depend on the separately installed
`tinyasr==0.2.0` package and on model files downloaded at runtime. No TinyASR
package binaries, recognizer models, or Silero VAD files are committed to this
repository.

## TinyASR (installed Python dependency)

- `tinyasr==0.2.0` (Python package and native extension), upstream:
  <https://github.com/yshalsager/tinyasr-python> and
  <https://github.com/dkaraush/tinyasr>.
  Installed distribution metadata reports `License-Expression:
  GPL-3.0-or-later` and includes `LICENSE`, `NOTICE.md`,
  `LICENSE-SILERO`, and `THIRD_PARTY_LICENSES` under
  `<venv>/lib/pythonX.Y/site-packages/tinyasr-0.2.0.dist-info/licenses/`.
- TinyASR recognizer models in the installed `tinyasr/models.json` are pinned
  to `dkaraush/tinyasr` commit `b96f6cd1c8d98f86b74098f58cad70a89b64b7c6` and
  are licensed upstream under **GPL-3.0-or-later**. The upstream notice
  attributes their training data primarily to ESPnet YODAS v3 (CC BY 3.0; see
  the dataset card for per-source attribution).
- Silero VAD v6.3 (`63d4a2a7bfce8cd9bb39ed8fa0afcb5236d73e01`): **MIT**,
  Copyright (c) 2020-present Silero Team. Full text is in the installed
  package's `licenses/LICENSE-SILERO`.
- Rust dependencies inside the native extension (PyO3 / `pyo3-ffi`, `libc`,
  `once_cell`): **MIT** notices are in the installed package's
  `licenses/THIRD_PARTY_LICENSES`.

Because `tinyasr` is a GPL-3.0-or-later dependency that is installed
separately (not vendored or linked into this repository's source tree), the
MIT license above applies only to this repository's own wrapper, desktop app,
scripts, tests, and documentation. Redistributing a bundle that includes the
`tinyasr` package or its models requires complying with GPL-3.0-or-later and
the applicable model/VAD notices.

## Server runtime dependencies

Installed separately from the pinned `requirements.txt`:

- `fastapi` — MIT
- `uvicorn` — BSD-3-Clause
- `python-multipart` — Apache-2.0
- `platformdirs` — MIT
- `av` (PyAV) — BSD-3-Clause; its binary wheels bundle FFmpeg libraries under
  their own licenses. Not part of this repository.

The full license texts for these packages live alongside them in the
installed virtualenv (`dist-info/licenses/` or package metadata).

## Dictation system dependencies

The dictation app uses, but does not redistribute, PyGObject, GTK 4,
libadwaita, GTK 3, Ayatana AppIndicator3, `ydotool`, `wl-clipboard`,
PulseAudio/PipeWire utilities (`parec`, `pactl`), and the Vazirmatn font.
Their licenses are provided by the corresponding system packages.
