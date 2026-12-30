#!/usr/bin/env python3
"""REQ-1: pure unit tests for the generic base+English merger (stdlib only)."""
from __future__ import annotations

import wave
import tempfile
import threading
import time
import unittest
from pathlib import Path

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import dual_language as dl  # noqa: E402


def W(text: str, start: float, end: float, join: bool = False, source: str = "test") -> dl.DualWord:
    return dl.DualWord(text=text, start=start, end=end, join=join, source=source)


class PhoneticsAndPunctuationTests(unittest.TestCase):
    def test_similarity_separates_english_from_persian_homophones(self):
        self.assertGreaterEqual(dl.similarity("سوپرمارکت", "Supermarket"), 0.85)
        self.assertGreaterEqual(dl.similarity("اینسپشن", "Inception"), 0.80)
        self.assertLess(dl.similarity("هماهنگ", "hang"), 0.80)
        self.assertLess(dl.similarity("زمینه", "jeanine"), 0.50)

    def test_inception_tion_rule(self):
        self.assertEqual(dl.english_phone("Inception"), "insepshn")

    def test_lexicon_penalty_flags_garbage_and_accepts_english_words(self):
        if not dl._dictionary():
            self.skipTest("no system word list installed")
        self.assertEqual(dl.lexicon_penalty("Supermarket"), 0.0)
        self.assertEqual(dl.lexicon_penalty("Inception"), 0.0)
        self.assertGreater(dl.lexicon_penalty("Manception"), 0.0)
        self.assertGreater(dl.lexicon_penalty("Ironi missed"), 0.0)
        # CamelCase / acronyms / short tokens are not punished.
        self.assertEqual(dl.lexicon_penalty("GitHub Next.js API"), 0.0)

    def test_punctuation_preserved_only_when_original_had_it(self):
        self.assertEqual(dl._apply_punct("Supermarket.", "سوپرمارکت"), "Supermarket")
        self.assertEqual(dl._apply_punct("Inception.", "اینسپشن."), "Inception.")
        self.assertEqual(dl._apply_punct("complete", "کامپلیت."), "complete.")
        self.assertEqual(dl._apply_punct("What's up?", "واتساپ؟"), "What's up?")
        self.assertEqual(dl._apply_punct("Pull request", "ریکوست"), "Pull request")

    def test_thresholds(self):
        d = dl.DualTranscriber()
        self.assertGreaterEqual(d.threshold, 0.80)
        self.assertGreaterEqual(d.pair_threshold, 0.58)

    # REQ-1 script-aware transliteration matches non-Latin words to English
    def test_script_aware_similarity_other_scripts(self):
        cases = [
            ("привет", "privet", 0.95),
            ("مرحبا", "marhaba", 0.90),
            ("τηλεφωνο", "telefono", 0.90),
            ("שלום", "shalom", 0.80),
            ("कम्प्यूटर", "computer", 0.80),
        ]
        for base_word, english, floor in cases:
            with self.subTest(base_word=base_word):
                self.assertTrue(dl.has_base_script(base_word))
                self.assertTrue(dl.base_phone(base_word))
                self.assertGreaterEqual(dl.similarity(base_word, english), floor)
        self.assertLess(dl.similarity("привет", "hello"), 0.5)
        self.assertFalse(dl.has_base_script("hello"))
        self.assertEqual(dl.base_phone("hello"), dl.english_phone("hello"))
        self.assertGreaterEqual(dl.similarity("супермаркет", "supermarket"), 0.85)
        self.assertGreaterEqual(dl.similarity("מרקט", "market"), 0.65)


class CandidateSelectionTests(unittest.TestCase):
    def setUp(self):
        self.d = dl.DualTranscriber()

    def test_crop_candidate_replaces_latin_word_without_trailing_dot(self):
        cands = [W("Supermarket.", 0.96, 1.32)]
        best = self.d._pick_candidate("سوپرمارکت", 1.0, 1.56, cands, 0.0, 0.0)
        self.assertIsNotNone(best)
        text, score, _seq = best
        self.assertEqual(text, "Supermarket.")
        self.assertGreaterEqual(score, 0.85)

    def test_crop_candidate_rejects_non_english_garbage(self):
        cands = [W("Manception", 1.0, 1.32)]
        best = self.d._pick_candidate("انسپشن", 1.0, 1.56, cands, 0.0, 0.0)
        self.assertIsNotNone(best)
        _text, score, _seq = best
        self.assertLess(score, 0.80)

    def test_crop_candidate_rejects_persian_only_crop(self):
        cands = [W("سلام", 1.0, 1.32)]
        self.assertIsNone(self.d._pick_candidate("سوپرمارکت", 1.0, 1.56, cands, 0.0, 0.0))

    def test_pair_pass_accepts_pull_request(self):
        cands = [W("Pull", 1.0, 1.24), W("request", 1.24, 1.60)]
        best = self.d._pick_pair("پر", "ریکوست", 1.0, 1.60, cands, 0.0, 0.0)
        self.assertIsNotNone(best)
        text, score, _seq = best
        self.assertEqual(text, "Pull request")
        self.assertGreaterEqual(score, self.d.pair_threshold)

    def test_pair_pass_rejects_about_stop(self):
        cands = [W("About", 1.0, 1.24), W("Stop", 1.24, 1.60)]
        self.assertIsNone(self.d._pick_pair("بعد", "ستپ", 1.0, 1.60, cands, 0.0, 0.0))

    def test_pair_pass_rejects_garbage_first_word(self):
        cands = [W("Ironi", 1.0, 1.24), W("missed", 1.24, 1.60)]
        self.assertIsNone(self.d._pick_pair("ایرانی", "مثل", 1.0, 1.60, cands, 0.0, 0.0))


class GapTests(unittest.TestCase):
    def setUp(self):
        self.d = dl.DualTranscriber()

    def test_gap_fallback_does_not_duplicate_baseline_word(self):
        baseline = [W("امروز", 2.76, 2.80, source="baseline")]
        fa_words = [W("امروز", 2.64, 2.68, source="fa")]
        self.assertEqual(
            self.d._gap_words(2.40, 2.76, [], fa_words, "en-fa:fa", baseline),
            [],
        )

    def test_gap_fallback_keeps_missing_word_far_inside_gap(self):
        baseline = [W("امروز", 0.20, 0.24, source="baseline"), W("بعد", 3.00, 3.04, source="baseline")]
        fa_words = [W("از", 1.20, 1.40, source="fa")]
        got = self.d._gap_words(0.24, 3.00, [], fa_words, "en-fa:fa", baseline)
        self.assertEqual([w.text for w in got], ["از"])
        self.assertEqual(got[0].source, "gap-fa-fallback")

    def test_gap_en_inserts_multiword_english_phrase(self):
        en = [W("I", 0.40, 0.44), W("need", 0.44, 0.60)]
        got = self.d._gap_words(0.30, 0.90, en, [], "en-fa:fa", [])
        self.assertEqual([w.text for w in got], ["I", "need"])
        self.assertTrue(all(w.source == "gap-en" for w in got))

    def test_words_to_text_respects_join_flag(self):
        words = [W("سلام", 0, 1), W("دنیا", 1, 2, join=True)]
        self.assertEqual(dl._words_to_text(words), "سلامدنیا")


class FakeModel:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def transcribe(self, path, language=None):
        self.calls.append((str(path), language))
        return self.result


class FakeResult:
    def __init__(self, text, words):
        self.text = text
        self.words = words


class FakeWord:
    def __init__(self, text, start, end, join=False):
        self.text = text
        self.start = start
        self.end = end
        self.join = join


class FakePiece:
    def __init__(self, language, words):
        self.language = language
        self.words = words


class PieceResult:
    """Result with language-tagged pieces, mirroring tinyasr.Result."""

    def __init__(self, pieces):
        self.pieces = pieces
        self.words = [w for p in pieces for w in p.words]
        self.text = " ".join(w.text for w in self.words)


def _write_silence_wav(path, seconds=4.0):
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(dl.SAMPLE_RATE)
        handle.writeframes(b"\x00\x00" * int(dl.SAMPLE_RATE * seconds))


def _wav_seconds(path):
    with wave.open(str(path), "rb") as handle:
        return handle.getnframes() / float(handle.getframerate())


class AccuracyGatingTests(unittest.TestCase):
    """General dual-pass/auto-crop gating regressions (no domain term lists)."""

    def _run(self, fa_result, en_model, *, wav_seconds=4.0):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "audio.wav"
            _write_silence_wav(audio, wav_seconds)
            out = dl.DualTranscriber().transcribe(
                audio,
                fa_model=FakeModel(fa_result),
                enfa_model=en_model,
                work_dir=root / "work",
            )
        return out

    class _EnModel:
        """Forced full pass + auto-language crop verification; distinct results."""

        def __init__(self, full_result, auto_result):
            self.full_result = full_result
            self.auto_result = auto_result
            self.forced_calls = 0
            self.auto_calls = 0

        def transcribe(self, path, language=None):
            if language == ["en"]:
                self.forced_calls += 1
                return self.full_result
            self.auto_calls += 1
            return self.auto_result

    def test_crop_replacement_requires_full_pass_token_support(self):
        fa = FakeResult("سوپرمارکت", [FakeWord("سوپرمارکت", 1.0, 1.4)])
        crop = PieceResult([FakePiece("en", [FakeWord("Supermarket", 0.05, 0.45)])])
        # Full English pass hears different English speech at the same time:
        # the crop match must not replace the Persian word on phonics alone.
        en_model = self._EnModel(
            FakeResult("hello there", [FakeWord("hello", 1.0, 1.2), FakeWord("there", 1.2, 1.4)]),
            crop,
        )
        out = self._run(fa, en_model)
        self.assertEqual(out["text"], "سوپرمارکت")
        self.assertEqual(out["replacements"], [])

    def test_crop_replacement_accepts_full_pass_supported_english(self):
        fa = FakeResult("سوپرمارکت", [FakeWord("سوپرمارکت", 1.0, 1.4)])
        crop = PieceResult([FakePiece("en", [FakeWord("Supermarket", 0.05, 0.45)])])
        en_model = self._EnModel(
            FakeResult("Supermarket", [FakeWord("Supermarket", 1.0, 1.4)]), crop
        )
        out = self._run(fa, en_model)
        self.assertIn("Supermarket", out["text"])
        self.assertEqual(len(out["replacements"]), 1)

    def test_auto_crop_persian_piece_is_not_an_english_candidate(self):
        fa = FakeResult("سوپرمارکت", [FakeWord("سوپرمارکت", 1.0, 1.4)])
        crop = PieceResult([FakePiece("fa", [FakeWord("سوپرمارکت", 0.05, 0.45)])])
        en_model = self._EnModel(
            FakeResult("Supermarket", [FakeWord("Supermarket", 1.0, 1.4)]), crop
        )
        out = self._run(fa, en_model)
        self.assertEqual(out["text"], "سوپرمارکت")
        self.assertEqual(out["replacements"], [])

    def test_gap_candidate_is_rejected_when_auto_crop_disagrees(self):
        fa = FakeResult("سلام دنیا", [FakeWord("سلام", 0.1, 0.3), FakeWord("دنیا", 2.5, 2.8)])
        # A lone ordinary lowercase word in a gap is not corroborated by the
        # auto-language crop (which hears Persian), so it must be dropped.
        crop = PieceResult([FakePiece("fa", [FakeWord("سلام", 0.15, 0.35)])])
        en_model = self._EnModel(
            FakeResult("hello", [FakeWord("hello", 1.0, 1.2)]), crop
        )
        out = self._run(fa, en_model)
        self.assertEqual(out["text"], "سلام دنیا")
        self.assertEqual(out["gaps"], [])

    def test_gap_technical_token_is_inserted_when_auto_crop_agrees(self):
        fa = FakeResult("ما استفاده", [FakeWord("ما", 0.2, 0.4), FakeWord("استفاده", 2.6, 2.8)])
        crop = PieceResult([FakePiece("en", [FakeWord("ADS", 0.15, 0.35)])])
        en_model = self._EnModel(
            FakeResult("ADS", [FakeWord("ADS", 1.0, 1.2)]), crop
        )
        out = self._run(fa, en_model)
        self.assertIn("ADS", out["text"])
        self.assertEqual([g["text"] for g in out["gaps"]], ["ADS"])

    def test_baseline_fallback_rejects_lone_ordinary_lowercase_word(self):
        fa = FakeResult("", [])
        en_model = self._EnModel(
            FakeResult("hello", [FakeWord("hello", 0.4, 0.7)]),
            PieceResult([FakePiece("en", [FakeWord("hello", 0.15, 0.45)])]),
        )
        out = self._run(fa, en_model)
        self.assertEqual(out["text"], "")
        self.assertEqual(out["baseline"], "base:en")
        self.assertEqual(en_model.auto_calls, 0)

    def test_baseline_fallback_keeps_technical_and_multiword_english(self):
        fa = FakeResult("", [])
        words = [
            FakeWord("DeepSeek", 0.4, 0.55),
            FakeWord("4.1", 0.6, 0.75),
            FakeWord("Flash", 0.8, 0.95),
        ]
        auto = PieceResult(
            [
                FakePiece(
                    "en",
                    [
                        FakeWord("DeepSeek", 0.15, 0.30),
                        FakeWord("4.1", 0.35, 0.50),
                        FakeWord("Flash", 0.55, 0.70),
                    ],
                )
            ]
        )
        en_model = self._EnModel(FakeResult("DeepSeek 4.1 Flash", words), auto)
        out = self._run(fa, en_model)
        self.assertEqual(out["text"], "DeepSeek 4.1 Flash")
        self.assertEqual(out["baseline"], "base:en")

    def test_baseline_fallback_allows_one_word_asr_variation(self):
        fa = FakeResult("", [])
        words = [
            FakeWord("Version", 0.4, 0.6),
            FakeWord("4.1", 0.65, 0.85),
            FakeWord("is", 0.9, 0.95),
            FakeWord("read", 1.0, 1.15),
            FakeWord("in", 1.2, 1.25),
            FakeWord("2026.", 1.3, 1.8),
        ]
        auto = PieceResult(
            [
                FakePiece(
                    "en",
                    [
                        FakeWord("Version", 0.05, 0.25),
                        FakeWord("4.1", 0.30, 0.50),
                        FakeWord("is", 0.55, 0.60),
                        FakeWord("ready", 0.65, 0.85),
                        FakeWord("in", 0.90, 0.95),
                        FakeWord("2026.", 1.00, 1.50),
                    ],
                )
            ]
        )
        en_model = self._EnModel(FakeResult("Version 4.1 is read in 2026.", words), auto)
        out = self._run(fa, en_model, wav_seconds=2.0)
        self.assertEqual(out["text"], "Version 4.1 is read in 2026.")
        self.assertEqual(out["baseline"], "base:en")

    def test_gap_phrase_allows_one_word_asr_variation(self):
        fa = FakeResult("ما استفاده", [FakeWord("ما", 0.2, 0.4), FakeWord("استفاده", 3.4, 3.6)])
        en_words = [
            FakeWord("Version", 1.0, 1.2),
            FakeWord("4.1", 1.25, 1.45),
            FakeWord("is", 1.5, 1.55),
            FakeWord("read", 1.6, 1.75),
            FakeWord("in", 1.8, 1.85),
            FakeWord("2026.", 1.9, 2.4),
        ]
        auto = PieceResult(
            [
                FakePiece(
                    "en",
                    [
                        FakeWord("Version", 0.1, 0.3),
                        FakeWord("4.1", 0.35, 0.55),
                        FakeWord("is", 0.6, 0.65),
                        FakeWord("ready", 0.7, 0.9),
                        FakeWord("in", 0.95, 1.0),
                        FakeWord("2026.", 1.05, 1.55),
                    ],
                )
            ]
        )
        en_model = self._EnModel(FakeResult("Version 4.1 is read in 2026.", en_words), auto)
        out = self._run(fa, en_model, wav_seconds=4.0)
        self.assertIn("Version 4.1 is read in 2026.", out["text"])
        self.assertEqual(
            " ".join(g["text"] for g in out["gaps"]),
            "Version 4.1 is read in 2026.",
        )

    def test_baseline_fallback_requires_auto_crop_agreement(self):
        fa = FakeResult("", [])
        en_words = [
            FakeWord("And", 0.4, 0.45),
            FakeWord("so", 0.55, 0.60),
            FakeWord("my", 0.70, 0.75),
            FakeWord("fellow", 0.85, 1.0),
            FakeWord("Americans", 1.1, 1.4),
        ]
        # Full English pass hears English, but the auto crop hears Persian.
        auto = PieceResult([FakePiece("fa", [FakeWord("سلام", 0.2, 0.8)])])
        en_model = self._EnModel(
            FakeResult("And so my fellow Americans", en_words), auto
        )
        out = self._run(fa, en_model, wav_seconds=2.0)
        self.assertEqual(out["text"], "")
        self.assertEqual(out["baseline"], "base:en")


class TranscribeFlowTests(unittest.TestCase):
    def test_independent_packs_run_concurrently(self):
        barrier = threading.Barrier(2, timeout=2.0)

        class SyncModel:
            def __init__(self, result):
                self.result = result

            def transcribe(self, path, language=None):
                barrier.wait()
                return self.result

        fa = SyncModel(FakeResult("", []))
        en = SyncModel(FakeResult("", []))
        with tempfile.TemporaryDirectory() as tmp:
            out = dl.DualTranscriber().transcribe(
                "/nonexistent/audio.wav", fa_model=fa, enfa_model=en, work_dir=tmp
            )
        self.assertEqual(out["text"], "")
        self.assertEqual(out["warnings"], [])

    def test_same_model_instance_falls_back_to_sequential(self):
        state = {"active": 0, "max_active": 0}
        lock = threading.Lock()

        class SharedModel:
            languages = ("fa", "en")

            def transcribe(self, path, language=None):
                with lock:
                    state["active"] += 1
                    state["max_active"] = max(state["max_active"], state["active"])
                try:
                    time.sleep(0.03)
                    return FakeResult("", [])
                finally:
                    with lock:
                        state["active"] -= 1

        shared = SharedModel()
        with tempfile.TemporaryDirectory() as tmp:
            out = dl.DualTranscriber().transcribe(
                "/nonexistent/audio.wav",
                fa_model=shared,
                enfa_model=shared,
                work_dir=tmp,
            )
        self.assertEqual(out["text"], "")
        self.assertEqual(state["max_active"], 1)

    def test_transcribe_without_bilingual_pack_uses_fa_baseline(self):
        fa = FakeModel(FakeResult("سلام دنیا", [FakeWord("سلام", 0.1, 0.4), FakeWord("دنیا", 0.5, 0.9)]))
        with tempfile.TemporaryDirectory() as tmp:
            out = dl.DualTranscriber().transcribe(
                "/nonexistent/audio.wav", fa_model=fa, enfa_model=None, work_dir=tmp
            )
            self.assertEqual(out["text"], "سلام دنیا")
            self.assertEqual(out["packs"], ["fa"])
            self.assertEqual(out["baseline"], "fa")
            self.assertEqual(out["warnings"], [])
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_enfa_failure_degrades_to_fa_with_warning(self):
        class Broken:
            def transcribe(self, path, language=None):
                raise RuntimeError("en-fa unavailable")

        fa = FakeModel(FakeResult("سلام", [FakeWord("سلام", 0.1, 0.4)]))
        with tempfile.TemporaryDirectory() as tmp:
            out = dl.DualTranscriber().transcribe(
                "/nonexistent/audio.wav", fa_model=fa, enfa_model=Broken(), work_dir=tmp
            )
            self.assertEqual(out["text"], "سلام")
            self.assertEqual(len(out["warnings"]), 1)
            self.assertIn("en-fa pass failed", out["warnings"][0])

    def test_temp_wav_is_removed_even_on_error(self):
        class FakeDual(dl.DualTranscriber):
            def _transcribe_inner(self, path, *, started, fa_model, enfa_model, work_dir, tmp_path, debug):
                tmp_path.write_bytes(b"RIFFfake")
                raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError):
                FakeDual().transcribe(
                    "/nonexistent/audio.wav", fa_model=FakeModel(None), enfa_model=None, work_dir=tmp
                )
            self.assertEqual(list(Path(tmp).iterdir()), [])

    # REQ-1 generic base_language + extra_models flow (Cyrillic base + Arabic extra)
    def test_generic_base_and_extra_models_flow(self):
        class LanguageModel:
            def __init__(self, languages, result):
                self.languages = languages
                self.result = result
                self.calls = []

            def transcribe(self, path, language=None):
                self.calls.append((str(path), language))
                return self.result

        ru = LanguageModel(
            ["ru"],
            FakeResult(
                "привет мир",
                [FakeWord("привет", 0.1, 0.4), FakeWord("мир", 1.3, 1.7)],
            ),
        )
        en = LanguageModel(
            ["ru", "en"],
            FakeResult(
                "hello test",
                [FakeWord("hello", 0.1, 0.4), FakeWord("test", 1.3, 1.7)],
            ),
        )
        ar = LanguageModel(
            ["ar"],
            FakeResult("مرحبا", [FakeWord("مرحبا", 0.7, 0.95)]),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "audio.wav"
            with wave.open(str(audio), "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(dl.SAMPLE_RATE)
                handle.writeframes(b"\x00\x00" * dl.SAMPLE_RATE * 2)
            work = root / "work"
            transcriber = dl.DualTranscriber(
                fa_pack="en-ru-uk",
                en_pack="en-ru-uk",
                base_language="ru",
                base_pack="en-ru-uk",
            )
            out = transcriber.transcribe(
                audio,
                fa_model=ru,
                enfa_model=en,
                work_dir=work,
                extra_models=[("ar", ar)],
            )
            self.assertEqual(list(work.iterdir()), [])
        self.assertEqual(ru.calls[0][1], ["ru"])
        self.assertTrue(any(lang == ["en"] for _path, lang in en.calls))
        self.assertEqual(ar.calls, [(str(audio), ["ar"])])
        self.assertIn("привет", out["text"])
        self.assertIn("мир", out["text"])
        self.assertIn("مرحبا", out["text"])
        self.assertEqual(out["base_language"], "ru")
        self.assertEqual(out["baseline"], "en-ru-uk:ru")
        self.assertEqual(out["packs"], ["en-ru-uk"])
        self.assertEqual(out["warnings"], [])
        self.assertEqual(out["passes"]["base_chars"], len("привет мир"))
        self.assertEqual(out["passes"]["fa_chars"], out["passes"]["base_chars"])
        self.assertEqual(out["passes"]["english_words"], 2)
        self.assertEqual(out["passes"]["enfa_en_words"], 2)
        self.assertTrue(any(gap.get("text") == "مرحبا" for gap in out["gaps"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
