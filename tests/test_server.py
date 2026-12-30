#!/usr/bin/env python3
"""REQ-2: shared TinyASR server compatibility, default mixed English and endpoints.

These tests run in-process against the FastAPI handlers with a fake model
manager, so they never load model weights, touch /dev/input, or require a live
service on port 18765.
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import server  # noqa: E402

try:
    from starlette.responses import PlainTextResponse
except Exception:  # pragma: no cover - starlette is a server dependency
    PlainTextResponse = None


class FakeUpload:
    def __init__(self, data: bytes = b"RIFFfake-audio", filename: str = "audio.wav"):
        self.data = data
        self.filename = filename
        self.reads = 0

    async def read(self) -> bytes:
        self.reads += 1
        return self.data


class FakeRequest:
    def __init__(self, headers):
        self.headers = headers


class RecordingManager:
    def __init__(self, *, text="سلام", mixed_text="سلام hello", error=None, mixed_error=None):
        self.text = text
        self.mixed_text = mixed_text
        self.error = error
        self.mixed_error = mixed_error
        self.loaded_models = ["fa"]
        self.transcribe_calls = []
        self.mixed_calls = []

    def loaded(self):
        return list(self.loaded_models)

    def transcribe(self, pack_id, path, language):
        self.transcribe_calls.append((pack_id, str(path), language))
        self._check_capture(path)
        if self.error is not None:
            raise self.error
        return self.text

    def transcribe_mixed(
        self,
        path,
        work_dir,
        base_pack,
        base_language,
        en_pack,
        extra_languages=None,
        include_english=True,
    ):
        self.mixed_calls.append(
            {
                "path": str(path),
                "work_dir": str(work_dir),
                "base_pack": base_pack,
                "base_language": base_language,
                "en_pack": en_pack,
                "extra_languages": extra_languages,
                "include_english": include_english,
            }
        )
        self._check_capture(path)
        if self.mixed_error is not None:
            raise self.mixed_error
        return {
            "text": self.mixed_text,
            "words": [
                {"word": "سلام", "start": 0.0, "end": 0.4, "join": False, "source": "baseline"},
                {"word": "hello", "start": 0.4, "end": 0.8, "join": False, "source": "crop-en"},
            ],
            "packs": ["fa", "en-fa"],
            "baseline": "fa",
            "language_label": "fa+en",
            "passes": {"base_chars": 4, "english_words": 1},
            "gaps": [],
            "replacements": [],
            "warnings": [],
            "elapsed_sec": 0.12,
        }

    def _check_capture(self, path):
        p = Path(path)
        assert p.is_file(), f"captured audio missing during transcription: {p}"
        assert p.parent == server.CAPTURE_TMP_DIR, (p.parent, server.CAPTURE_TMP_DIR)
        assert p.read_bytes().startswith(b"RIFF")


class ServerEndpointTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._root = Path(self._tmp.name)
        self._orig_manager = server.manager
        self._orig_capture = server.CAPTURE_TMP_DIR
        server.CAPTURE_TMP_DIR = self._root / "capture"
        self.manager = RecordingManager()
        server.manager = self.manager

    def tearDown(self):
        server.manager = self._orig_manager
        server.CAPTURE_TMP_DIR = self._orig_capture
        self._tmp.cleanup()

    def call(self, **overrides):
        kwargs = {
            "file": FakeUpload(),
            "model": "tinyasr",
            "language": "fa",
            "response_format": "json",
            "mix_english": "",
            "prompt": None,
            "temperature": None,
        }
        kwargs.update(overrides)
        return asyncio.run(server.transcribe(**kwargs))

    def error_of(self, response):
        self.assertIsInstance(response, server.JSONResponse)
        payload = json.loads(response.body)
        return response.status_code, payload["error"]["type"], payload["error"]["message"]

    # REQ-2 health keeps existing keys and advertises the language catalog
    def test_health(self):
        data = server.health()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["model"], server.DEFAULT_PACK)
        self.assertEqual(data["default_language"], server.DEFAULT_PACK)
        self.assertEqual(data["packs"], 38)
        self.assertEqual(data["loaded"], ["fa"])
        self.assertEqual(data["max_loaded_models"], server.MAX_LOADED_MODELS)
        self.assertEqual(data["infer_threads"], server.INFER_THREADS)
        self.assertIs(data["offline"], server.OFFLINE)
        self.assertEqual(data["dual_language"], "fa-en")
        self.assertEqual(data["dual_packs"], ["fa", "en-fa"])
        self.assertEqual(data["languages_endpoint"], "/v1/languages")

    # REQ-2 stale partials are skipped before inference/temp capture
    def test_stale_partial_skipped_without_inference(self):
        session = f"test-stale-{time.time_ns()}"
        headers = {
            "x-orca-transcription-phase": "partial",
            "x-dictation-session": session,
            "x-dictation-seq": "2",
        }
        first = self.call(language="fa-en", request=FakeRequest(headers))
        self.assertEqual(first["text"], "سلام hello")
        self.assertEqual(len(self.manager.mixed_calls), 1)
        stale_headers = dict(headers)
        stale_headers["x-dictation-seq"] = "1"
        stale = self.call(language="fa-en", request=FakeRequest(stale_headers))
        self.assertEqual(stale, {"text": "", "skipped": True})
        self.assertEqual(len(self.manager.mixed_calls), 1)
        # A final request marks the session closed for older partial sequence numbers.
        final_headers = dict(headers)
        final_headers["x-orca-transcription-phase"] = "final"
        final_headers["x-dictation-seq"] = "3"
        final = self.call(language="fa-en", request=FakeRequest(final_headers))
        self.assertEqual(final["text"], "سلام hello")
        self.assertEqual(len(self.manager.mixed_calls), 2)
        # No partial for a session is accepted after its final request.
        late_partial = dict(final_headers)
        late_partial["x-orca-transcription-phase"] = "partial"
        late_partial["x-dictation-seq"] = "4"
        late = self.call(language="fa-en", request=FakeRequest(late_partial))
        self.assertEqual(late, {"text": "", "skipped": True})
        self.assertEqual(len(self.manager.mixed_calls), 2)

    # REQ-2 final requests outrank queued partials in the single-inference scheduler
    def test_scheduler_prioritizes_final_and_skips_stale(self):
        sched = server.InferenceScheduler()
        started = threading.Event()
        release = threading.Event()
        order = []

        def blocker():
            started.set()
            release.wait(2.0)
            order.append("running")
            return "running"

        running = sched.submit(blocker, priority=0)
        self.assertTrue(started.wait(2.0))
        partial = sched.submit(lambda: order.append("partial") or "partial", priority=1)
        final = sched.submit(lambda: order.append("final") or "final", priority=0)
        stale = sched.submit(
            lambda: order.append("stale") or "stale", priority=1, stale_check=lambda: True
        )
        release.set()
        self.assertEqual(running.result(2.0), "running")
        self.assertEqual(final.result(2.0), "final")
        self.assertEqual(partial.result(2.0), "partial")
        with self.assertRaises(server.StaleRequest):
            stale.result(2.0)
        self.assertEqual(order, ["running", "final", "partial"])

    # REQ-2 models list keeps aliases and exposes catalog packs
    def test_models_list(self):
        payload = server.list_models()
        self.assertEqual(payload["object"], "list")
        entries = {entry["id"]: entry for entry in payload["data"]}
        self.assertEqual(payload["data"][0]["id"], "tinyasr")
        self.assertEqual(payload["data"][1]["id"], "fa-en")
        self.assertEqual(len(payload["data"]), 40)
        self.assertEqual(entries["tinyasr"]["default_pack"], server.DEFAULT_PACK)
        self.assertEqual(entries["tinyasr"]["object"], "model")
        self.assertTrue(entries["tinyasr"]["loaded"])
        self.assertEqual(entries["fa-en"]["languages"], ["fa", "en"])
        self.assertIn("dual-pack", entries["fa-en"]["synthetic"])
        self.assertEqual(entries["fa"]["languages"], ["fa"])
        self.assertIn("format", entries["fa"])
        self.assertIn("size", entries["fa"])
        self.assertTrue(entries["fa"]["default"] == (server.DEFAULT_PACK == "fa"))
        self.assertFalse(entries["en-fa"]["loaded"])

    # REQ-2 route aliases and CORS middleware remain registered
    def test_routes_and_cors_registered(self):
        paths = {getattr(route, "path", "") for route in server.app.routes}
        for expected in (
            "/health",
            "/v1/models",
            "/models",
            "/v1/languages",
            "/v1/models/languages",
            "/languages",
            "/v1/languages/{pack_id}",
            "/v1/languages/{pack_id}/download",
            "/v1/audio/transcriptions",
            "/audio/transcriptions",
        ):
            self.assertIn(expected, paths)
        from fastapi.middleware.cors import CORSMiddleware

        self.assertTrue(any(m.cls is CORSMiddleware for m in server.app.user_middleware))

    # REQ-2 default tinyasr+fa request uses mixed fa + English
    def test_default_mixed_transcription(self):
        response = self.call()
        self.assertEqual(response, {"text": "سلام hello"})
        self.assertEqual(self.manager.transcribe_calls, [])
        self.assertEqual(len(self.manager.mixed_calls), 1)
        call = self.manager.mixed_calls[0]
        self.assertEqual(call["base_pack"], "fa")
        self.assertEqual(call["base_language"], "fa")
        self.assertEqual(call["en_pack"], "en-fa")
        self.assertEqual(call["extra_languages"], [])
        self.assertIs(call["include_english"], True)
        self.assertEqual(Path(call["work_dir"]), server.CAPTURE_TMP_DIR)
        self.assertTrue(Path(call["path"]).name.startswith("tinyasr-"))
        self.assertEqual(list(server.CAPTURE_TMP_DIR.iterdir()), [])

    # REQ-2 mix_english=0 restores native fa-only transcription
    def test_mix_english_zero_disables_mixing(self):
        response = self.call(mix_english="0")
        self.assertEqual(response, {"text": "سلام"})
        self.assertEqual(self.manager.mixed_calls, [])
        self.assertEqual(len(self.manager.transcribe_calls), 1)
        pack, path, restriction = self.manager.transcribe_calls[0]
        self.assertEqual(pack, "fa")
        self.assertEqual(restriction, "fa")
        self.assertTrue(Path(path).name.startswith("tinyasr-"))
        self.assertEqual(list(server.CAPTURE_TMP_DIR.iterdir()), [])

    # REQ-2 explicit catalog model stays native (single-language compatibility)
    def test_explicit_model_pack_native(self):
        response = self.call(model="fa", language="")
        self.assertEqual(response, {"text": "سلام"})
        self.assertEqual(self.manager.mixed_calls, [])
        self.assertEqual(len(self.manager.transcribe_calls), 1)
        self.assertEqual(self.manager.transcribe_calls[0][0], "fa")
        self.assertIsNone(self.manager.transcribe_calls[0][2])

    # REQ-2 explicit non-English language with mix_english=0 uses its pack
    def test_explicit_language_without_mix(self):
        response = self.call(model="tinyasr", language="de", mix_english="0")
        self.assertEqual(response, {"text": "سلام"})
        pack, _path, restriction = self.manager.transcribe_calls[0]
        self.assertEqual(pack, "fr-de")
        self.assertEqual(restriction, "de")

    # REQ-2 language=fa-en legacy dual label stays accepted
    def test_fa_en_legacy_language(self):
        response = self.call(language="fa-en")
        self.assertEqual(response, {"text": "سلام hello"})
        self.assertEqual(self.manager.mixed_calls[0]["base_pack"], "fa")
        self.assertEqual(self.manager.mixed_calls[0]["en_pack"], "en-fa")

    # REQ-2 non-Persian base language combines with English helper pack
    def test_generic_base_language_mixed_plan(self):
        response = self.call(language="ar+en")
        self.assertEqual(response, {"text": "سلام hello"})
        call = self.manager.mixed_calls[0]
        self.assertEqual(call["base_pack"], "ar")
        self.assertEqual(call["base_language"], "ar")
        self.assertEqual(call["en_pack"], "en-fa")

    # REQ-2 verbose_json includes mixed metadata and timing fields
    def test_mixed_verbose_json(self):
        response = self.call(response_format="verbose_json")
        self.assertIsInstance(response, dict)
        self.assertEqual(response["task"], "transcribe")
        self.assertEqual(response["language"], "fa+en")
        self.assertAlmostEqual(response["duration"], 0.8)
        self.assertEqual(response["text"], "سلام hello")
        self.assertEqual(response["packs"], ["fa", "en-fa"])
        self.assertEqual(response["baseline"], "fa")
        self.assertEqual(response["passes"], {"base_chars": 4, "english_words": 1})
        self.assertEqual([w["word"] for w in response["words"]], ["سلام", "hello"])
        self.assertEqual(response["gaps"], [])
        self.assertEqual(response["replacements"], [])
        self.assertEqual(response["warnings"], [])
        self.assertEqual(response["elapsed_sec"], 0.12)

    # REQ-2 native response_format=text remains plain text
    def test_native_text_response(self):
        response = self.call(mix_english="0", response_format="text")
        self.assertIsInstance(response, server.PlainTextResponse)
        self.assertEqual(response.body, "سلام".encode("utf-8"))

    # REQ-2 missing/empty uploads return 400 without invoking models
    def test_missing_and_empty_file(self):
        code, kind, message = self.error_of(self.call(file=None))
        self.assertEqual(code, 400)
        self.assertEqual(kind, "invalid_request_error")
        self.assertIn("missing file", message)
        code, kind, message = self.error_of(self.call(file=FakeUpload(data=b"")))
        self.assertEqual(code, 400)
        self.assertIn("empty audio file", message)
        self.assertEqual(self.manager.transcribe_calls, [])
        self.assertEqual(self.manager.mixed_calls, [])
        self.assertFalse(server.CAPTURE_TMP_DIR.exists())

    # REQ-2 invalid language and mix_english values return 400
    def test_invalid_language_and_mix_english(self):
        code, _kind, message = self.error_of(self.call(language="xx-unknown"))
        self.assertEqual(code, 400)
        self.assertIn("unsupported language", message)
        code, _kind, message = self.error_of(self.call(mix_english="maybe"))
        self.assertEqual(code, 400)
        self.assertIn("invalid mix_english", message)
        self.assertEqual(self.manager.transcribe_calls, [])
        self.assertEqual(self.manager.mixed_calls, [])
        self.assertFalse(server.CAPTURE_TMP_DIR.exists())

    # REQ-2 upload filename extension is sanitized
    def test_upload_extension_sanitized(self):
        response = self.call(file=FakeUpload(filename="recording.$$$"), mix_english="0")
        self.assertEqual(response, {"text": "سلام"})
        path = Path(self.manager.transcribe_calls[0][1])
        self.assertEqual(path.suffix, ".wav")
        self.assertEqual(list(server.CAPTURE_TMP_DIR.iterdir()), [])

    # REQ-2 model load failure returns 503 and still removes captured audio
    def test_model_unavailable_and_cleanup(self):
        self.manager.mixed_error = server.ModelLoadError("pack missing")
        code, kind, message = self.error_of(self.call())
        self.assertEqual(code, 503)
        self.assertEqual(kind, "model_unavailable")
        self.assertIn("pack missing", message)
        self.assertEqual(list(server.CAPTURE_TMP_DIR.iterdir()), [])

        self.manager.mixed_error = RuntimeError("boom")
        code, kind, message = self.error_of(self.call())
        self.assertEqual(code, 500)
        self.assertEqual(kind, "server_error")
        self.assertIn("transcription failed", message)
        self.assertEqual(list(server.CAPTURE_TMP_DIR.iterdir()), [])

    # REQ-2 decoder-side reference cycles are collected after each request
    def test_transcription_collects_decoder_thread_cycles(self):
        with mock.patch.object(server.gc, "collect", wraps=server.gc.collect) as collect:
            self.assertEqual(self.call(), {"text": "سلام hello"})
            self.assertGreaterEqual(collect.call_count, 1)
        with mock.patch.object(server.gc, "collect", wraps=server.gc.collect) as collect:
            self.manager.mixed_error = RuntimeError("boom")
            self.error_of(self.call())
            self.assertGreaterEqual(collect.call_count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
