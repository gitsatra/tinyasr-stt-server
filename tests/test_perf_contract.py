#!/usr/bin/env python3
"""REQ-24/25: fast structural guards for dictation/one-shot latency fixes.

These tests do not load TinyASR model weights. They pin the startup/preload
defaults, dictation streaming defaults, the native-PCM fast path and its
1024-sample framing (which must stay transcript-identical to TinyASR's PyAV
decoder), and the auto-crop gating regression that made long Persian audio
slow. The model-backed latency/accuracy gate lives in ``scripts/perf_gate.py``.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import dual_language as dl  # noqa: E402


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _write_silence(path: Path, seconds: float = 1.0) -> None:
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(dl.SAMPLE_RATE)
        handle.writeframes(b"\x00\x00" * int(dl.SAMPLE_RATE * seconds))


class FakeWord:
    def __init__(self, text, start, end, join=False):
        self.text = text
        self.start = start
        self.end = end
        self.join = join


class FakeResult:
    def __init__(self, text, words):
        self.text = text
        self.words = words


class FakePublicModel:
    """A legacy/test-double model without TinyASR's private native entry point."""

    def __init__(self, result):
        self.result = result
        self.calls = []

    def transcribe(self, path, language=None):
        self.calls.append((str(path), language))
        return self.result


class FakeNativeModel:
    """Minimal native-capable model double with the same shape as tinyasr.Model."""

    def __init__(self, raw_pieces, *, fail_native=False):
        self.raw_pieces = raw_pieces
        self.fail_native = fail_native
        self.native_calls = []
        self.public_calls = []
        self.languages = ("fa", "en")
        self._native = SimpleNamespace(transcribe=self._native_transcribe)

    def _languages(self, language):
        if language is None:
            return ["fa", "en"]
        return list(language) if isinstance(language, (list, tuple)) else [language]

    def _native_transcribe(self, chunks, languages):
        if self.fail_native:
            raise RuntimeError("native failed")
        chunk_sizes = [len(chunk) for chunk in chunks]
        self.native_calls.append({"chunks": chunk_sizes, "languages": list(languages)})
        return self.raw_pieces

    def transcribe(self, path, language=None):
        self.public_calls.append((str(path), language))
        words = [
            FakeWord(text, start, end, join)
            for _code, piece_words in self.raw_pieces
            for text, start, end, join in piece_words
        ]
        return FakeResult(" ".join(w.text for w in words), words)


class StartupAndStreamingDefaultsTests(unittest.TestCase):
    def test_server_preload_thread_and_default_language_contract(self):
        env = dict(os.environ)
        for key in list(env):
            if key.startswith("TINYASR_"):
                env.pop(key, None)
        env["PYTHONPATH"] = str(ROOT)
        code = (
            "import json, server; print('PERF_DEFAULTS=' + json.dumps({"
            "'preload': server.PRELOAD_ENABLED, "
            "'preload_ids': server.preload_pack_ids(), "
            "'threads': server.INFER_THREADS, "
            "'max_loaded': server.MAX_LOADED_MODELS, "
            "'port': server.PORT, "
            "'default_pack': server.DEFAULT_PACK, "
            "'keep_alive': server.KEEP_ALIVE_TIMEOUT_SEC"
            "}))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        line = next(
            (row for row in proc.stdout.splitlines() if row.startswith("PERF_DEFAULTS=")),
            None,
        )
        self.assertIsNotNone(line, proc.stdout + proc.stderr)
        defaults = json.loads(line.split("=", 1)[1])
        self.assertTrue(defaults["preload"], "server startup preload must stay enabled")
        self.assertEqual(defaults["preload_ids"], ["fa", "en-fa"])
        self.assertEqual(defaults["threads"], 4)
        self.assertEqual(defaults["max_loaded"], 2)
        self.assertEqual(defaults["port"], 18765)
        self.assertEqual(defaults["default_pack"], "fa")
        self.assertGreaterEqual(
            defaults["keep_alive"], 60.0, "HTTP keep-alive must outlast client pauses"
        )

    def test_dictation_streaming_defaults_remain_current(self):
        cfg = _load_module(
            "_perf_config_probe",
            ROOT / "dictation" / "src" / "persian_dictation" / "config.py",
        )
        defaults = cfg.DEFAULT_CONFIG
        self.assertEqual(cfg.CURRENT_CONFIG_VERSION, 2)
        self.assertEqual(defaults["service_url"], "http://127.0.0.1:18765/v1")
        self.assertEqual(defaults["model"], "tinyasr")
        self.assertEqual(defaults["language"], "fa")
        self.assertTrue(defaults["auto_english"])
        self.assertEqual(defaults["typing_mode"], "incremental")
        self.assertEqual(defaults["partial_interval_sec"], 0.8)
        self.assertEqual(defaults["partial_overlap_sec"], 0.6)
        self.assertEqual(defaults["partial_chunk_sec"], 2.0)
        self.assertEqual(defaults["min_partial_audio_sec"], 0.35)
        self.assertEqual(defaults["final_timeout_sec"], 60.0)
        self.assertNotIn("glossary", defaults)
        self.assertNotIn("transcript", defaults)


class NativePcmFastPathTests(unittest.TestCase):
    def test_pcm_s16le_scaling_and_endianness(self):
        pcm = struct.pack("<4h", -32768, 0, 16384, 32767)
        floats = struct.unpack("<4f", dl._pcm_s16le_to_f32(pcm))
        self.assertAlmostEqual(floats[0], -1.0, places=6)
        self.assertAlmostEqual(floats[1], 0.0, places=6)
        self.assertAlmostEqual(floats[2], 0.5, places=6)
        self.assertAlmostEqual(floats[3], 32767 / 32768.0, places=6)

    def test_native_transcribe_matches_tinyasr_1024_sample_framing(self):
        # 0.5 s = 8000 samples -> seven full 1024-sample frames + 832 remainder.
        pcm = b"\x00\x00" * 8000
        model = FakeNativeModel(
            [("fa", [("سلام", 0.1, 0.4, False), ("دنیا", 0.5, 0.8, True)])]
        )
        result = dl._native_transcribe(model, dl._pcm_s16le_to_f32(pcm), None)
        sizes = model.native_calls[0]["chunks"]
        self.assertEqual(sizes, [4096] * 7 + [3328])
        self.assertEqual(model.native_calls[0]["languages"], ["fa", "en"])
        self.assertEqual([piece.language for piece in result.pieces], ["fa"])
        self.assertEqual(
            [(w.text, w.start, w.end, w.join) for w in result.words],
            [("سلام", 0.1, 0.4, False), ("دنیا", 0.5, 0.8, True)],
        )
        self.assertEqual(model.public_calls, [])

    def test_transcribe_pcm_uses_native_without_writing_a_temp_wav(self):
        model = FakeNativeModel([("en", [("hello", 0.1, 0.3, False)])])
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "crop.wav"
            result = dl._transcribe_pcm(model, target, b"\x00\x00" * 1600, None)
            self.assertFalse(target.exists())
            self.assertEqual(result.words[0].text, "hello")
            self.assertEqual(len(model.native_calls), 1)
            self.assertEqual(model.public_calls, [])

    def test_transcribe_pcm_falls_back_to_public_wav_path(self):
        model = FakeNativeModel(
            [("en", [("hello", 0.1, 0.3, False)])], fail_native=True
        )
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "crop.wav"
            result = dl._transcribe_pcm(model, target, b"\x00\x00" * 1600, ["en"])
            self.assertTrue(target.is_file())
            with wave.open(str(target), "rb") as handle:
                self.assertEqual(handle.getframerate(), dl.SAMPLE_RATE)
                self.assertEqual(handle.getnframes(), 1600)
            self.assertEqual(len(model.public_calls), 1)
            self.assertEqual(result.words[0].text, "hello")

    def test_dual_flow_stays_native_and_leaves_no_work_files(self):
        fa = FakeNativeModel(
            [
                (
                    "fa",
                    [
                        ("سلام", 0.1, 0.3, False),
                        ("دنیا", 0.5, 0.8, False),
                    ],
                )
            ]
        )
        en = FakeNativeModel([("en", [("hello", 0.1, 0.3, False)])])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "audio.wav"
            _write_silence(audio, 1.0)
            work = root / "work"
            out = dl.DualTranscriber().transcribe(
                audio, fa_model=fa, enfa_model=en, work_dir=work
            )
            self.assertEqual(list(work.iterdir()), [])
        self.assertIn("سلام", out["text"])
        self.assertEqual(fa.public_calls, [])
        self.assertEqual(en.public_calls, [])
        self.assertGreaterEqual(len(fa.native_calls), 1)
        self.assertGreaterEqual(len(en.native_calls), 1)
        self.assertTrue(all(call["languages"] for call in fa.native_calls + en.native_calls))

    def test_dual_flow_keeps_public_fallback_for_non_native_models(self):
        fa = FakePublicModel(
            FakeResult("سلام دنیا", [FakeWord("سلام", 0.1, 0.3), FakeWord("دنیا", 0.5, 0.8)])
        )
        en = FakePublicModel(FakeResult("", []))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "audio.wav"
            _write_silence(audio, 1.0)
            work = root / "work"
            out = dl.DualTranscriber().transcribe(
                audio, fa_model=fa, enfa_model=en, work_dir=work
            )
            self.assertEqual(list(work.iterdir()), [])
        self.assertEqual(out["text"], "سلام دنیا")
        self.assertEqual(len(fa.calls), 1)
        self.assertEqual(en.calls[0][1], ["en"])


class AutoCropGatingRegressionTests(unittest.TestCase):
    """Guard against the old per-word forced-English crop explosion."""

    def _run(self, en_full_result, seconds=9.0):
        fa_words = [
            FakeWord("سلام", round(0.1 + i * 0.12, 3), round(0.18 + i * 0.12, 3))
            for i in range(40)
        ]
        fa = FakePublicModel(FakeResult(" ".join(w.text for w in fa_words), fa_words))

        class GateEn:
            def __init__(self):
                self.calls = []

            def transcribe(self, path, language=None):
                self.calls.append(language)
                if language == ["en"]:
                    return en_full_result
                return FakeResult("", [])

        en = GateEn()
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "audio.wav"
            _write_silence(audio, seconds)
            out = dl.DualTranscriber().transcribe(
                audio, fa_model=fa, enfa_model=en, work_dir=Path(tmp) / "work"
            )
        return out, en.calls

    def test_distant_lone_stopword_does_not_trigger_auto_crops(self):
        out, calls = self._run(
            FakeResult("the", [FakeWord("the", 8.0, 8.2)]),
        )
        self.assertEqual(calls, [["en"]])
        self.assertEqual(out["gaps"], [])
        self.assertEqual(out["replacements"], [])
        self.assertEqual(out["text"].count("سلام"), 40)

    def test_distant_english_word_triggers_at_most_one_gap_verification(self):
        out, calls = self._run(
            FakeResult("hello", [FakeWord("hello", 8.0, 8.2)]),
        )
        forced = [c for c in calls if c == ["en"]]
        auto = [c for c in calls if c is None]
        self.assertEqual(len(forced), 1)
        self.assertLessEqual(len(auto), 1, f"unexpected crop calls: {calls}")
        self.assertEqual(out["gaps"], [])
        self.assertEqual(out["replacements"], [])
        self.assertEqual(out["text"].count("سلام"), 40)


class PerfGateArtifactsTests(unittest.TestCase):
    def test_synthetic_fixtures_are_short_owner_free_wavs(self):
        fixtures = ROOT / "tests" / "fixtures"
        expected = {
            "perf_fa.wav": (4.76, 3.0, 6.0),
            "perf_en.wav": (4.02, 3.0, 6.0),
            "perf_mixed.wav": (9.57, 8.0, 11.0),
        }
        for name, (duration, low, high) in expected.items():
            path = fixtures / name
            self.assertTrue(path.is_file(), f"missing fixture {name}")
            self.assertLess(path.stat().st_size, 400_000)
            with wave.open(str(path), "rb") as handle:
                self.assertEqual(handle.getnchannels(), 1)
                self.assertEqual(handle.getsampwidth(), 2)
                self.assertEqual(handle.getframerate(), 16_000)
                actual = handle.getnframes() / float(handle.getframerate())
                self.assertAlmostEqual(actual, duration, delta=0.05)
                self.assertTrue(low <= actual <= high)
        readme = (fixtures / "README.md").read_text(encoding="utf-8")
        self.assertIn("synthetic", readme.lower())
        self.assertIn("no owner", readme.lower())

    def test_perf_gate_script_is_importable_and_never_targets_live_port(self):
        script = ROOT / "scripts" / "perf_gate.py"
        self.assertTrue(script.is_file())
        gate = _load_module("_perf_gate_probe", script)
        self.assertEqual(gate.LIVE_PORT, 18765)
        self.assertIn("2s_chunk_median_sec", gate.THRESHOLDS)
        self.assertIn("mixed_10s_best_sec", gate.THRESHOLDS)
        self.assertIn("pure_10s_best_sec", gate.THRESHOLDS)
        self.assertIn("mixed_20s_best_sec", gate.THRESHOLDS)
        self.assertIn("mixed_30s_best_sec", gate.THRESHOLDS)
        self.assertIn("pure_30s_best_sec", gate.THRESHOLDS)
        self.assertIn("mixed_60s_best_sec", gate.THRESHOLDS)
        self.assertIn("pure_60s_best_sec", gate.THRESHOLDS)
        self.assertIn("cold_10s_mixed_first_sec", gate.THRESHOLDS)
        self.assertIn("preloaded_10s_mixed_sec", gate.THRESHOLDS)
        self.assertIn("concurrent_pair_10s_max_sec", gate.THRESHOLDS)
        self.assertGreaterEqual(
            gate.THRESHOLDS["mixed_60s_best_sec"], 3.0
        )
        port = gate.pick_free_port()
        self.assertIsInstance(port, int)
        self.assertGreater(port, 0)
        self.assertNotEqual(port, 18765)
        self.assertAlmostEqual(gate._percentile([1, 2, 3, 4], 0.5), 2.5)
        self.assertAlmostEqual(gate._percentile([10, 20, 30, 40], 0.5), 25.0)
        self.assertAlmostEqual(gate._percentile([10, 20, 30, 40], 1.0), 40.0)
        proc = subprocess.run(
            [sys.executable, str(script), "--help"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--require-models", proc.stdout)


if __name__ == "__main__":
    unittest.main()
