#!/usr/bin/env python3
"""Growing-buffer prefix reuse tests for headerless Orca requests.

Orca IDE's own dictation client sends the whole accumulated WAV on every
partial request and gives no session/sequence headers.  These tests exercise
the server-side prefix transcript cache, incremental tail merge, latest-wins
cancellation, and cache isolation using a fake manager and synthetic PCM WAVs.
"""
from __future__ import annotations

import array
import asyncio
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import server  # noqa: E402


BLOCK_SAMPLES = 8000  # 0.5 s at 16 kHz mono s16le


def block_pcm(blocks: int, *, offset_after: int | None = None, offset: int = 100) -> bytes:
    """Build deterministic PCM whose first sample identifies each 0.5 s block."""
    samples = array.array("h")
    for index in range(blocks):
        tag = index
        if offset_after is not None and index >= offset_after:
            tag += offset
        samples.extend([tag * 100] * BLOCK_SAMPLES)
    return samples.tobytes()


def wav_bytes(pcm: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(pcm)
    return buffer.getvalue()


class FakeUpload:
    def __init__(self, data: bytes, filename: str = "dictation.wav"):
        self.data = data
        self.filename = filename

    async def read(self) -> bytes:
        return self.data


class FakeRequest:
    def __init__(self, headers=None, host="127.0.0.1"):
        self.headers = {str(key).lower(): value for key, value in (headers or {}).items()}
        self.client = SimpleNamespace(host=host)


class GrowingManager:
    """Fake TinyASR manager that derives word timestamps from encoded PCM blocks."""

    def __init__(self) -> None:
        self.mixed_calls: list[float] = []
        self.native_calls: list[float] = []
        self.blocked_entered = threading.Event()
        self.blocked_release = threading.Event()
        self.block_first_call = False

    def loaded(self):
        return ["fa", "en-fa"]

    def _duration(self, path) -> float:
        with wave.open(str(path), "rb") as wav:
            assert wav.getframerate() == 16000
            assert wav.getnchannels() == 1
            assert wav.getsampwidth() == 2
            return wav.getnframes() / 16000.0

    def _payload(self, path: str) -> dict:
        with wave.open(path, "rb") as wav:
            frames = wav.getnframes()
            raw = wav.readframes(frames)
        samples = array.array("h")
        samples.frombytes(raw)
        total_blocks = max(0, (len(samples) + BLOCK_SAMPLES - 1) // BLOCK_SAMPLES)
        words = []
        for local_block in range(total_blocks):
            sample_index = local_block * BLOCK_SAMPLES
            absolute_block = int(samples[sample_index] / 100) if sample_index < len(samples) else 0
            start = local_block * 0.5
            words.append(
                {
                    "word": f"w{absolute_block}",
                    "start": round(start, 3),
                    "end": round(start + 0.35, 3),
                    "join": False,
                    "source": "baseline",
                }
            )
        text = " ".join(word["word"] for word in words)
        return {
            "text": text,
            "words": words,
            "packs": ["fa", "en-fa"],
            "baseline": "fa",
            "passes": {"base_chars": len(text), "english_words": 0},
            "gaps": [],
            "replacements": [],
            "warnings": [],
            "elapsed_sec": 0.01,
        }

    def _maybe_block(self) -> None:
        if self.block_first_call and not self.blocked_entered.is_set():
            self.blocked_entered.set()
            if not self.blocked_release.wait(5.0):
                raise RuntimeError("test manager release timeout")

    def transcribe_mixed(
        self, path, work_dir, base_pack, base_language, en_pack, extra_languages=None, include_english=True
    ):
        self._duration(path)
        self.mixed_calls.append(self._duration(path))
        self._maybe_block()
        return self._payload(str(path))

    def transcribe_result(self, pack_id, path, language):
        self._duration(path)
        self.native_calls.append(self._duration(path))
        self._maybe_block()
        payload = self._payload(str(path))
        return {"text": payload["text"], "words": payload["words"]}

    def transcribe(self, pack_id, path, language):
        return self.transcribe_result(pack_id, path, language)["text"]


class GrowingServerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._root = Path(self._tmp.name)
        self._saved = (
            server.manager,
            server.CAPTURE_TMP_DIR,
            server.prefix_cache,
            server.growing_tracker,
            server.inference_scheduler,
        )
        server.CAPTURE_TMP_DIR = self._root / "capture"
        self.manager = GrowingManager()
        server.manager = self.manager
        server.prefix_cache = server.PrefixTranscriptCache(max_streams=4, max_bytes=64 * 1024 * 1024)
        server.growing_tracker = server.GrowingRequestTracker()
        server.inference_scheduler = server.InferenceScheduler()

    def tearDown(self):
        (
            server.manager,
            server.CAPTURE_TMP_DIR,
            server.prefix_cache,
            server.growing_tracker,
            server.inference_scheduler,
        ) = self._saved
        self._tmp.cleanup()

    def call(self, data, *, headers=None, language="fa+en", mix_english="", response_format="json", host="127.0.0.1"):
        request = FakeRequest(headers or {}, host=host)
        return asyncio.run(
            server.transcribe(
                file=FakeUpload(data),
                model="tinyasr",
                language=language,
                response_format=response_format,
                mix_english=mix_english,
                prompt=None,
                temperature=None,
                request=request,
            )
        )

    def capture_empty(self):
        capture = server.CAPTURE_TMP_DIR
        return not capture.exists() or not any(capture.iterdir())

    # REQ-1 growing Orca buffers reuse prefixes; each incremental request is bounded
    def test_growing_stream_prefix_reuse_and_final_cache_hit(self):
        full_pcm = block_pcm(24)  # 12 s
        durations = [index * 0.5 for index in range(1, 25)]
        expected_text = None
        for duration in durations:
            data = wav_bytes(full_pcm[: int(duration * 16000) * 2])
            response = self.call(
                data,
                headers={"X-Orca-Transcription-Phase": "partial"},
                response_format="verbose_json",
            )
            self.assertIsInstance(response, dict)
            expected_words = [f"w{index}" for index in range(int(duration / 0.5))]
            self.assertEqual([word["word"] for word in response["words"]], expected_words)
            self.assertEqual(response["text"], " ".join(expected_words))
            self.assertTrue(self.capture_empty(), f"temp capture left after {duration}s")
            expected_text = response["text"]

        # First 3 s of audio are full requests; after that every tail is 2.5 s.
        durations_seen = self.manager.mixed_calls
        self.assertEqual(durations_seen[:6], [0.5, 1.0, 1.5, 2.0, 2.5, 3.0])
        for tail_duration in durations_seen[6:]:
            self.assertLessEqual(tail_duration, 2.5 + 1e-6)
        self.assertLess(sum(durations_seen), sum(durations) * 0.5)
        self.assertGreaterEqual(server.prefix_cache.stats()["entries"], 1)

        calls_before_final = len(self.manager.mixed_calls)
        final_verbose = self.call(
            wav_bytes(full_pcm),
            response_format="verbose_json",
        )
        self.assertEqual(final_verbose["text"], expected_text)
        self.assertEqual(
            [word["word"] for word in final_verbose["words"]],
            [f"w{index}" for index in range(24)],
        )
        # Exact final replay is a cache hit: no new inference and still formatted.
        self.assertEqual(len(self.manager.mixed_calls), calls_before_final)
        final_json = self.call(wav_bytes(full_pcm))
        self.assertEqual(final_json, {"text": expected_text})
        self.assertEqual(len(self.manager.mixed_calls), calls_before_final)
        final_text = self.call(wav_bytes(full_pcm), response_format="text")
        self.assertIsInstance(final_text, server.PlainTextResponse)
        self.assertEqual(final_text.body, expected_text.encode("utf-8"))
        self.assertEqual(len(self.manager.mixed_calls), calls_before_final)
        self.assertTrue(self.capture_empty())

    # REQ-1 prefix cache is isolated by resolved language/mix config
    def test_cache_config_key_isolation(self):
        pcm = block_pcm(16)  # 8 s
        data = wav_bytes(pcm)
        first = self.call(data, language="fa+en")
        self.assertEqual(first["text"], " ".join(f"w{i}" for i in range(16)))
        mixed_calls = len(self.manager.mixed_calls)
        native_calls = len(self.manager.native_calls)
        # Same PCM under a different mixed base language must infer again.
        self.call(data, language="ar+en")
        self.assertEqual(len(self.manager.mixed_calls), mixed_calls + 1)
        # Same PCM under native fa-only must infer again on the native path.
        native = self.call(data, language="fa", mix_english="0")
        self.assertEqual(native["text"], " ".join(f"w{i}" for i in range(16)))
        self.assertEqual(len(self.manager.native_calls), native_calls + 1)
        # Repeating the first config is still cached and does not cross-hit.
        self.call(data, language="fa+en")
        self.assertEqual(len(self.manager.mixed_calls), mixed_calls + 1)
        self.assertEqual(len(self.manager.native_calls), native_calls + 1)

    # REQ-1 native path also reuses prefixes and keeps words for incremental tails
    def test_native_growing_prefix_reuse(self):
        pcm = block_pcm(16)  # 8 s
        for duration in (4.0, 6.0, 8.0):
            response = self.call(
                wav_bytes(pcm[: int(duration * 16000) * 2]),
                language="fa",
                mix_english="0",
                response_format="json",
            )
            self.assertEqual(
                response["text"],
                " ".join(f"w{i}" for i in range(int(duration / 0.5))),
            )
        self.assertEqual(self.manager.native_calls[:3], [4.0, 4.0, 4.0])
        calls = len(self.manager.native_calls)
        cached = self.call(
            wav_bytes(pcm),
            language="fa",
            mix_english="0",
        )
        self.assertEqual(len(self.manager.native_calls), calls)
        self.assertEqual(cached["text"], " ".join(f"w{i}" for i in range(16)))

    # REQ-1 changed or truncated PCM never returns a stale or partial cached transcript
    def test_changed_and_truncated_audio_retranscribes(self):
        original = block_pcm(8)  # 4 s
        base = self.call(wav_bytes(original), response_format="verbose_json")
        self.assertEqual([w["word"] for w in base["words"]], [f"w{i}" for i in range(8)])
        calls = len(self.manager.mixed_calls)

        truncated = self.call(
            wav_bytes(original[: 2 * 16000 * 2]), response_format="verbose_json"
        )
        self.assertEqual([w["word"] for w in truncated["words"]], [f"w{i}" for i in range(4)])
        self.assertEqual(len(self.manager.mixed_calls), calls + 1)

        changed_pcm = block_pcm(8, offset_after=4, offset=100)
        changed = self.call(wav_bytes(changed_pcm), response_format="verbose_json")
        self.assertEqual(
            [w["word"] for w in changed["words"]],
            [f"w{i}" for i in range(4)] + [f"w{i + 100}" for i in range(4, 8)],
        )
        self.assertEqual(len(self.manager.mixed_calls), calls + 2)
        # Repeating the original still finds its own exact cache entry.
        again = self.call(wav_bytes(original), response_format="verbose_json")
        self.assertEqual([w["word"] for w in again["words"]], [f"w{i}" for i in range(8)])
        self.assertEqual(len(self.manager.mixed_calls), calls + 2)
        self.assertTrue(self.capture_empty())

    # REQ-2 latest-wins: running older partial is skipped, queued partial skipped,
    # and the final request still succeeds using the cache left by the older partial
    def test_latest_wins_stale_partials_and_protected_final(self):
        full_pcm = block_pcm(20)  # 10 s
        results = {}
        errors = {}
        self.manager.block_first_call = True

        def worker(label, duration, phase):
            try:
                wrapper = FakeUpload(wav_bytes(full_pcm[: int(duration * 16000) * 2]))
                results[label] = asyncio.run(
                    server.transcribe(
                        file=wrapper,
                        model="tinyasr",
                        language="fa+en",
                        response_format="json",
                        mix_english="",
                        prompt=None,
                        temperature=None,
                        request=FakeRequest({"X-Orca-Transcription-Phase": phase}),
                    )
                )
            except BaseException as exc:  # noqa: BLE001
                errors[label] = repr(exc)

        first = threading.Thread(target=worker, args=("A", 5.0, "partial"))
        first.start()
        self.assertTrue(self.manager.blocked_entered.wait(2.0))
        second = threading.Thread(target=worker, args=("B", 6.0, "partial"))
        third = threading.Thread(target=worker, args=("C", 7.0, "final"))
        second.start()
        # Register B before C so the test deterministically exercises the
        # normal Orca order (partial first, then a longer final). An
        # out-of-order partial arriving after a longer final is covered by
        # test_growing_request_tracker_rules.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if server.growing_tracker.active_count() == 2:
                break
            time.sleep(0.01)
        self.assertEqual(server.growing_tracker.active_count(), 2)
        third.start()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if server.growing_tracker.active_count() == 3:
                break
            time.sleep(0.01)
        self.assertEqual(server.growing_tracker.active_count(), 3)
        self.manager.blocked_release.set()
        for thread in (first, second, third):
            thread.join(5.0)
            self.assertFalse(thread.is_alive())

        self.assertEqual(errors, {})
        self.assertEqual(results["A"], {"text": "", "skipped": True})
        self.assertEqual(results["B"], {"text": "", "skipped": True})
        expected = " ".join(f"w{i}" for i in range(14))
        self.assertEqual(results["C"], {"text": expected})
        # A ran full 5 s, C reused its cached prefix with a 4 s tail, B never ran.
        self.assertEqual(self.manager.mixed_calls, [5.0, 4.0])
        self.assertEqual(server.growing_tracker.active_count(), 0)
        self.assertTrue(self.capture_empty())

    # REQ-2 dictation sessions stay isolated from the headerless growing tracker
    def test_dictation_headers_bypass_growing_tracker(self):
        pcm = block_pcm(8)
        session = f"grow-test-{time.time_ns()}"
        headers = {
            "x-dictation-session": session,
            "x-dictation-seq": "2",
            "x-orca-transcription-phase": "partial",
        }
        first = self.call(wav_bytes(pcm), headers=headers)
        self.assertEqual(first["text"], " ".join(f"w{i}" for i in range(8)))
        self.assertEqual(server.growing_tracker.active_count(), 0)
        stale_headers = dict(headers, **{"x-dictation-seq": "1"})
        stale = self.call(wav_bytes(pcm), headers=stale_headers)
        self.assertEqual(stale, {"text": "", "skipped": True})
        final_headers = dict(headers, **{"x-orca-transcription-phase": "final", "x-dictation-seq": "3"})
        final = self.call(wav_bytes(pcm), headers=final_headers)
        self.assertEqual(final["text"], " ".join(f"w{i}" for i in range(8)))
        self.assertEqual(server.growing_tracker.active_count(), 0)
        # One-off dictation chunks must not consume prefix-cache streams.
        self.assertEqual(server.prefix_cache.stats()["entries"], 0)

    # REQ-1 malformed or non-PCM WAVs fall back cleanly and temp files are cleaned
    def test_pcm_decode_validation_and_temp_cleanup(self):
        self.assertIsNone(server._decode_pcm_wav(b"not a wav"))
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            wav.setnchannels(2)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(b"\x00\x00" * 100)
        self.assertIsNone(server._decode_pcm_wav(buffer.getvalue()))
        response = self.call(wav_bytes(block_pcm(8)))
        self.assertIsInstance(response, dict)
        self.assertTrue(self.capture_empty())


class StartupPreloadTests(unittest.TestCase):
    def test_preload_default_pack_ids_include_english_merger(self):
        self.assertEqual(server.preload_pack_ids(), ["fa", "en-fa"])

    def test_preload_loads_once_and_skips_failures(self):
        manager = server.ModelManager()
        calls: list[str] = []

        def fake_load(pack_id: str):
            calls.append(pack_id)
            if pack_id == "en-fa":
                raise RuntimeError("missing pack")
            return object()

        manager._load_model = fake_load
        self.assertEqual(manager.preload(["fa", "en-fa", "fa", "zz-unknown"]), ["fa"])
        self.assertEqual(calls, ["fa", "en-fa"])
        self.assertEqual(manager.loaded(), ["fa"])


class MergeAndCacheUnitTests(unittest.TestCase):
    def word(self, text, start, end, join=False):
        return {
            "word": text,
            "start": start,
            "end": end,
            "join": join,
            "source": "baseline",
        }

    # REQ-1 tail merge removes the overlap exactly once and keeps metadata bounded
    def test_merge_incremental_payload_overlap_and_metadata(self):
        cached = {
            "text": "w0 w1 w2 w3 w4 w5",
            "words": [
                self.word("w0", 0.0, 0.35),
                self.word("w1", 0.5, 0.85),
                self.word("w2", 1.0, 1.35),
                self.word("w3", 1.5, 1.85),
                self.word("w4", 2.0, 2.35),
                self.word("w5", 2.5, 2.85),
            ],
            "packs": ["fa", "en-fa"],
            "baseline": "fa",
            "passes": {"base_chars": 12, "english_words": 0},
            "gaps": [{"start": 0.1, "end": 0.2, "text": "g0"}],
            "replacements": [{"start": 2.6, "end": 2.8, "word": "old"}],
            "warnings": ["same", "old"],
            "elapsed_sec": 1.0,
        }
        tail = {
            "text": "w1 w2 w3 w4 w5 w6",
            "words": [
                self.word("w1", 0.5, 0.85),
                self.word("w2", 1.0, 1.35),
                self.word("w3", 1.5, 1.85),
                self.word("w4", 2.0, 2.35),
                self.word("w5", 2.5, 2.85),
                self.word("w6", 3.0, 3.35),
            ],
            "packs": ["fa", "en-fa"],
            "baseline": "fa",
            "passes": {"base_chars": 12, "english_words": 1},
            "gaps": [{"start": 2.1, "end": 2.2, "text": "g1"}],
            "replacements": [{"start": 2.7, "end": 2.8, "word": "new"}],
            "warnings": ["same", "new"],
            "elapsed_sec": 0.25,
        }
        merged = server._merge_incremental_payload(cached, tail, safe_time=1.85)
        self.assertEqual(
            [w["word"] for w in merged["words"]],
            ["w0", "w1", "w2", "w3", "w4", "w5", "w6"],
        )
        self.assertEqual(merged["text"], "w0 w1 w2 w3 w4 w5 w6")
        self.assertEqual(merged["passes"]["base_chars"], 24)
        self.assertEqual(merged["passes"]["english_words"], 1)
        self.assertEqual(merged["passes"]["incremental_chunks"], 2)
        self.assertEqual(merged["warnings"], ["same", "old", "new"])
        self.assertEqual(merged["elapsed_sec"], 1.25)
        self.assertEqual(merged["baseline"], "fa")
        self.assertEqual(merged["packs"], ["fa", "en-fa"])
        self.assertEqual(merged["replacements"][0]["word"], "new")
        self.assertEqual([gap["text"] for gap in merged["gaps"]], ["g0", "g1"])

    # REQ-1 merge without a text match keeps only new words past the safe boundary
    def test_merge_fallback_dedupe_and_join_text(self):
        cached = {
            "text": "a b",
            "words": [self.word("a", 0.0, 0.4), self.word("b", 0.5, 1.0)],
            "passes": {},
        }
        tail = {
            "text": "x y",
            "words": [
                self.word("x", 0.2, 0.6),
                self.word("y", 1.1, 1.5),
            ],
            "passes": {},
        }
        merged = server._merge_incremental_payload(cached, tail, safe_time=0.8)
        self.assertEqual(
            [w["word"] for w in merged["words"]],
            ["a", "y"],
        )
        joined = {
            "text": "hello world",
            "words": [
                self.word("hel", 0.0, 0.2),
                self.word("lo", 0.2, 0.4, join=True),
                self.word("world", 0.5, 0.9),
            ],
            "passes": {},
        }
        self.assertEqual(server._words_text(joined["words"]), "hello world")
        shifted = server._normalize_payload(
            {"text": "x", "words": [self.word("x", 0.1, 0.2)], "gaps": [{"start": 0.1, "end": 0.2}]},
            offset=3.0,
        )
        self.assertEqual(shifted["words"][0]["start"], 3.1)
        self.assertEqual(shifted["words"][0]["end"], 3.2)
        self.assertEqual(shifted["gaps"][0]["start"], 3.1)
        self.assertEqual(shifted["gaps"][0]["end"], 3.2)

    # REQ-1 prefix cache is a bounded in-memory LRU with longest-prefix lookup
    def test_prefix_cache_lru_bounds_and_lookup(self):
        cache = server.PrefixTranscriptCache(max_streams=2, max_bytes=10_000)
        p1 = b"a" * 100
        p2 = b"b" * 100
        p3 = b"c" * 100
        e1 = cache.store(p1, "k", {"text": "1", "words": []})
        e2 = cache.store(p2, "k", {"text": "2", "words": []})
        self.assertIsNotNone(e1)
        self.assertIsNotNone(e2)
        self.assertEqual(cache.find(p1, "k")[0].payload["text"], "1")  # touch e1
        cache.store(p3, "k", {"text": "3", "words": []})
        self.assertIsNone(cache.find(p2, "k")[0])
        self.assertEqual(cache.find(p1, "k")[0].payload["text"], "1")
        self.assertEqual(cache.find(p3, "k")[0].payload["text"], "3")
        self.assertEqual(cache.stats()["entries"], 2)
        # Longest prefix and exact flag; config mismatch returns no entry.
        cache.clear()
        cache.store(b"A" * 100, "k", {"text": "short", "words": []})
        cache.store(b"A" * 200, "k", {"text": "long", "words": []})
        entry, exact = cache.find(b"A" * 150, "k")
        self.assertEqual(entry.payload["text"], "short")
        self.assertFalse(exact)
        entry, exact = cache.find(b"A" * 200, "k")
        self.assertEqual(entry.payload["text"], "long")
        self.assertTrue(exact)
        self.assertEqual(cache.find(b"A" * 200, "other")[0], None)
        self.assertEqual(cache.stats()["hits"], 1)
        # Byte budget evicts LRU entries; oversize entries are rejected.
        small = server.PrefixTranscriptCache(max_streams=10, max_bytes=850)
        small.store(b"x" * 100, "k", {"text": "x" * 50, "words": []})
        small.store(b"y" * 100, "k", {"text": "y" * 50, "words": []})
        small.store(b"z" * 100, "k", {"text": "z" * 50, "words": []})
        stats = small.stats()
        self.assertLessEqual(stats["bytes"], 850)
        self.assertEqual(stats["entries"], 2)
        self.assertIsNone(small.find(b"x" * 100, "k")[0])
        self.assertIsNone(small.store(b"w" * 100, "k", {"text": "w" * 2000, "words": []}))

    # REQ-2 latest-wins tracker rules and cleanup
    def test_growing_request_tracker_rules(self):
        tracker = server.GrowingRequestTracker()
        a = tracker.register("client", "cfg", b"abc", is_final=False)
        b = tracker.register("client", "cfg", b"abcdef", is_final=False)
        self.assertTrue(tracker.is_stale(a))
        self.assertFalse(tracker.is_stale(b))
        # Different client or config never supersedes.
        other_client = tracker.register("other", "cfg", b"abcdefgh", is_final=False)
        other_cfg = tracker.register("client", "cfg2", b"abcdefgh", is_final=False)
        self.assertFalse(tracker.is_stale(b))
        self.assertFalse(tracker.is_stale(other_client))
        self.assertFalse(tracker.is_stale(other_cfg))
        # Non-prefix audio does not supersede.
        divergent = tracker.register("client", "cfg", b"zzz", is_final=False)
        self.assertFalse(tracker.is_stale(b))
        final = tracker.register("client", "cfg", b"abcdefghij", is_final=True)
        self.assertTrue(tracker.is_stale(b))
        self.assertFalse(tracker.is_stale(final))
        # A later partial does not cancel a final request.
        later = tracker.register("client", "cfg", b"abcdefghijkl", is_final=False)
        self.assertFalse(tracker.is_stale(final))
        self.assertFalse(tracker.is_stale(later))
        # An out-of-order partial already covered by a longer final is stale.
        backfill = tracker.register("client", "cfg", b"abcdefgh", is_final=False)
        self.assertTrue(tracker.is_stale(backfill))
        self.assertFalse(tracker.is_stale(final))
        self.assertEqual(tracker.active_count(), 8)
        tracker.finish(a)
        tracker.finish(final)
        self.assertFalse(tracker.is_stale(final))
        self.assertEqual(tracker.active_count(), 6)
        tracker.clear()
        self.assertEqual(tracker.active_count(), 0)

if __name__ == "__main__":
    unittest.main(verbosity=2)
