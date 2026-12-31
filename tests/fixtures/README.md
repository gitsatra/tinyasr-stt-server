# Synthetic speech fixtures for the performance/accuracy gate

These three short WAV files are owner-free synthetic speech generated for
this repository's tests (espeak TTS from fixed, non-private phrases). They
contain no owner, user, or customer recordings. Keep them short; the
performance gate builds longer streams in memory instead of committing long
audio files.

All fixtures are 16 kHz, mono, signed 16-bit little-endian PCM WAV:

| File | Duration | Content | Golden transcript (fa + en mixed mode) |
| --- | --- | --- | --- |
| `perf_fa.wav` | 4.76 s | Persian sentence | `سلام آقای سومی تو نه، امروز نه ماهی دو مرد` |
| `perf_en.wav` | 4.02 s | English sentence | `Version 4.1 is ready in 2026.` |
| `perf_mixed.wav` | 9.57 s | Persian + English + Persian | `امروز پارک رفتم Version 4.1 is rented توenty picks.` |

The golden transcripts are asserted by `scripts/perf_gate.py` against the
TinyASR `fa` + `en-fa` models. Use `tests/test_perf_contract.py` for the
model-free structural checks. Do not replace these files with recordings of
real people or private audio.
