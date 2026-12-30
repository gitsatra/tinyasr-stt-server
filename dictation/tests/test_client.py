"""REQ-5: HTTP client against a local loopback server (no external network)."""

import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from persian_dictation.client import (
    Aborted,
    Skipped,
    TranscriptionClient,
    TranscriptionError,
    build_endpoint,
)


class Handler(BaseHTTPRequestHandler):
    mode = "ok"
    requests = []

    def log_message(self, *args):
        pass

    def _json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"status": "ok", "model": "fa"})
            return
        if self.path == "/v1/languages":
            if Handler.mode == "languages_error":
                self._json(500, {"detail": "catalog unavailable"})
                return
            self._json(
                200,
                {
                    "languages": [
                        {"id": "fa", "installed": True, "download_status": None},
                        {"id": "ar", "installed": False, "download_status": "downloading", "progress": 0.25},
                    ],
                    "count": 2,
                },
            )
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        Handler.requests.append((self.path, dict(self.headers), raw))
        if self.path.endswith("/download"):
            pack = self.path.split("/")[-2]
            if Handler.mode == "download_error":
                self._json(404, {"detail": "unknown language pack"})
            elif Handler.mode == "download_offline":
                self._json(409, {"detail": "offline"})
            elif Handler.mode == "download_pending":
                self._json(202, {"id": pack, "installed": False, "download_status": "downloading", "progress": 0.0})
            else:
                self._json(200, {"id": pack, "installed": True, "download_status": "done", "progress": 1.0})
            return
        if Handler.mode == "slow":
            time.sleep(3)
        if Handler.mode == "error":
            self._json(500, {"detail": "boom"})
            return
        if Handler.mode == "badjson":
            body = b"not json"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if Handler.mode == "notext":
            self._json(200, {"ok": True})
        elif Handler.mode == "skipped":
            self._json(200, {"text": "", "skipped": True})
        else:
            self._json(200, {"text": "سلام دنیا"})


class ClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}/v1"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        Handler.mode = "ok"
        Handler.requests = []
        self.client = TranscriptionClient(
            base_url=self.base, model="tinyasr", language="fa", partial_timeout=2.0, final_timeout=5.0
        )

    # REQ-5 endpoint resolution variants and loopback-only guard
    def test_build_endpoint(self):
        self.assertEqual(build_endpoint("http://127.0.0.1:18765"), ("127.0.0.1", 18765, "/v1/audio/transcriptions"))
        self.assertEqual(build_endpoint("http://127.0.0.1:18765/v1"), ("127.0.0.1", 18765, "/v1/audio/transcriptions"))
        self.assertEqual(
            build_endpoint("http://127.0.0.1:18765/v1/audio/transcriptions"),
            ("127.0.0.1", 18765, "/v1/audio/transcriptions"),
        )
        for bad in ("", "ftp://x", "http://", "https://example.com/v1", "http://192.168.1.10:18765/v1"):
            with self.assertRaises(ValueError):
                build_endpoint(bad)
        remote = TranscriptionClient(base_url="https://example.com/v1", auto_english=True)
        with self.assertRaises(ValueError):
            remote.transcribe(b"\x00\x00" * 100, phase="final")
        with self.assertRaises(ValueError):
            remote.list_languages()

    # REQ-5 final request: multipart language+mix_english fields and phase/session headers
    def test_final_request_multipart(self):
        text = self.client.transcribe(b"\x01\x02" * 16000, phase="final")
        self.assertEqual(text, "سلام دنیا")
        self.assertEqual(len(Handler.requests), 1)
        path, headers, raw = Handler.requests[0]
        self.assertEqual(path, "/v1/audio/transcriptions")
        lowered = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(lowered.get("x-orca-transcription-phase"), "final")
        self.assertEqual(lowered.get("x-dictation-session"), self.client.session_id)
        self.assertEqual(lowered.get("x-dictation-seq"), "1")
        self.assertIn(b'name="file"; filename="audio.wav"', raw)
        self.assertIn(b"RIFF", raw)
        self.assertIn(b'name="language"', raw)
        self.assertIn(b"\r\n\r\nfa\r\n", raw)
        self.assertIn(b'name="mix_english"', raw)
        self.assertIn(b"\r\n\r\n0\r\n", raw)
        self.assertIn(b'name="model"', raw)
        self.assertIn(b"\r\n\r\ntinyasr\r\n", raw)

    # REQ-5 language combination and explicit mix_english toggle
    def test_language_combination_and_mix_field(self):
        self.assertEqual(self.client.request_language(), "fa")
        self.assertEqual(self.client.request_mix_english(), "0")
        self.client.configure(auto_english=True)
        self.assertEqual(self.client.request_language(), "fa+en")
        self.assertEqual(self.client.request_mix_english(), "1")
        self.client.transcribe(b"\x00\x00" * 100, phase="final")
        raw = Handler.requests[-1][2]
        self.assertIn(b"\r\n\r\nfa+en\r\n", raw)
        self.assertIn(b'name="mix_english"', raw)
        self.assertIn(b"\r\n\r\n1\r\n", raw)

        self.client.configure(language="ru", extra_languages=["ar", "tr"], auto_english=True)
        self.assertEqual(self.client.request_language(), "ru+ar+tr+en")
        self.assertEqual(self.client.request_mix_english(), "1")
        self.client.configure(language="fa", extra_languages=["ar"], auto_english=False)
        self.assertEqual(self.client.request_language(), "fa+ar")
        self.assertEqual(self.client.request_mix_english(), "0")
        # Base English does not append a duplicate English component.
        self.client.configure(language="en", extra_languages=["fa"], auto_english=True)
        self.assertEqual(self.client.request_language(), "en+fa")
        self.assertEqual(self.client.request_mix_english(), "0")
        self.client.configure(language="fa", extra_languages=[], auto_english=True)
        direct = TranscriptionClient(base_url=self.base, auto_english=True)
        self.assertEqual(direct.request_language(), "fa+en")

    # REQ-5 partial request carries phase header
    def test_partial_header(self):
        self.client.transcribe(b"\x00\x00" * 8000, phase="partial")
        path, headers, _raw = Handler.requests[0]
        lowered = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(lowered.get("x-orca-transcription-phase"), "partial")
        self.assertEqual(lowered.get("x-dictation-session"), self.client.session_id)
        self.assertEqual(lowered.get("x-dictation-seq"), "1")
        self.client.transcribe(b"\x00\x00" * 8000, phase="final")
        lowered2 = {k.lower(): v for k, v in Handler.requests[1][1].items()}
        self.assertEqual(lowered2.get("x-dictation-seq"), "2")
        self.assertEqual(lowered2.get("x-dictation-session"), self.client.session_id)

    # REQ-5 stale partial response surfaces as Skipped (not a hard error)
    def test_skipped_partial(self):
        Handler.mode = "skipped"
        with self.assertRaises(Skipped):
            self.client.transcribe(b"\x00\x00" * 100, phase="partial")

    # REQ-5 HTTP error becomes TranscriptionError with status and detail
    def test_http_error(self):
        Handler.mode = "error"
        with self.assertRaises(TranscriptionError) as ctx:
            self.client.transcribe(b"\x00\x00" * 100, phase="final")
        self.assertEqual(ctx.exception.status, 500)
        self.assertIn("boom", str(ctx.exception))

    # REQ-5 invalid JSON / missing text
    def test_bad_json(self):
        Handler.mode = "badjson"
        with self.assertRaises(TranscriptionError):
            self.client.transcribe(b"\x00\x00" * 100, phase="final")
        Handler.mode = "notext"
        with self.assertRaises(TranscriptionError):
            self.client.transcribe(b"\x00\x00" * 100, phase="final")

    # REQ-5 timeout
    def test_timeout(self):
        Handler.mode = "slow"
        client = TranscriptionClient(base_url=self.base, partial_timeout=0.3, final_timeout=0.3)
        with self.assertRaises(TranscriptionError):
            client.transcribe(b"\x00\x00" * 100, phase="partial")
        self.assertIsInstance(TranscriptionError("x"), TranscriptionError)

    # REQ-5 abort in-flight partial request
    def test_abort_all(self):
        Handler.mode = "slow"
        result = {}

        def target():
            try:
                self.client.transcribe(b"\x00\x00" * 100, phase="partial", timeout=5.0)
            except Exception as exc:  # noqa: BLE001
                result["exc"] = exc

        t = threading.Thread(target=target)
        t.start()
        time.sleep(0.35)
        started = time.monotonic()
        self.client.abort_all()
        t.join(timeout=2.0)
        self.assertFalse(t.is_alive(), "abort should stop the in-flight request")
        self.assertIsInstance(result.get("exc"), Aborted)
        self.assertLess(time.monotonic() - started, 1.5)

    # REQ-5 health check
    def test_health(self):
        health = self.client.health(timeout=2.0)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["model"], "fa")

    # REQ-5 languages list and pack download endpoints
    def test_list_and_download_languages(self):
        payload = self.client.list_languages(timeout=2.0)
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["languages"][0]["id"], "fa")
        Handler.mode = "download_pending"
        data = self.client.download_language("fa", timeout=2.0)
        self.assertEqual(data["download_status"], "downloading")
        path, headers, raw = Handler.requests[-1]
        self.assertEqual(path, "/v1/languages/fa/download")
        self.assertEqual(raw, b"")
        Handler.mode = "ok"
        done = self.client.download_language("en-fa", timeout=2.0)
        self.assertTrue(done["installed"])
        self.assertEqual(Handler.requests[-1][0], "/v1/languages/en-fa/download")
        with self.assertRaises(ValueError):
            self.client.download_language("  ")
        Handler.mode = "download_error"
        with self.assertRaises(TranscriptionError) as ctx:
            self.client.download_language("xx", timeout=2.0)
        self.assertEqual(ctx.exception.status, 404)
        self.assertIn("unknown language pack", str(ctx.exception))
        Handler.mode = "download_offline"
        with self.assertRaises(TranscriptionError) as ctx:
            self.client.download_language("ar", timeout=2.0)
        self.assertEqual(ctx.exception.status, 409)
        Handler.mode = "languages_error"
        with self.assertRaises(TranscriptionError) as ctx:
            self.client.list_languages(timeout=2.0)
        self.assertEqual(ctx.exception.status, 500)

    # REQ-5 connection refused is TranscriptionError (service down)
    def test_service_down(self):
        client = TranscriptionClient(base_url="http://127.0.0.1:1/v1", partial_timeout=1.0)
        with self.assertRaises(TranscriptionError):
            client.transcribe(b"\x00\x00" * 100, phase="final")
        with self.assertRaises(TranscriptionError):
            client.health(timeout=1.0)
        with self.assertRaises(TranscriptionError):
            client.list_languages(timeout=1.0)


if __name__ == "__main__":
    unittest.main()
