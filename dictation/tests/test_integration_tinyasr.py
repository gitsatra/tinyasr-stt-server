"""REQ-16: integration against the deployed local TinyASR service (loopback only).

Real Persian speech recognition accuracy is UNVERIFIED here: the audio is a
synthetic sine tone generated in memory.  This test proves the real service
accepts our multipart request (file + model + language + mix_english), accepts
the partial phase header, lists the 38 language packs, and returns valid JSON
text.  No audio is sent off the machine and nothing is written to disk.

The test is opt-in so the default suite never sends synthetic tones to the
owner's live service on port 18765: set TINYASR_INTEGRATION_URL to an isolated
loopback server (for example http://127.0.0.1:18767/v1) to run it.
"""

import math
import os
import struct
import unittest

from persian_dictation.client import TranscriptionClient

BASE_URL = os.environ.get("TINYASR_INTEGRATION_URL", "").strip().rstrip("/")


def tone_pcm(seconds=1.0, freq=440.0, rate=16000, amplitude=0.4):
    total = int(seconds * rate)
    return b"".join(
        struct.pack("<h", int(32767 * amplitude * math.sin(2 * math.pi * freq * i / rate)))
        for i in range(total)
    )


@unittest.skipUnless(
    BASE_URL,
    "set TINYASR_INTEGRATION_URL to an isolated loopback TinyASR server to run",
)
class TinyAsrIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.client = TranscriptionClient(
            base_url=BASE_URL,
            model="tinyasr",
            language="fa",
            auto_english=True,
            partial_timeout=20.0,
            final_timeout=40.0,
        )

    # REQ-16 real service health and language catalog
    def test_health(self):
        health = self.client.health(timeout=5.0)
        self.assertEqual(health.get("status"), "ok")
        self.assertEqual(health.get("model"), "fa")
        self.assertEqual(health.get("packs"), 38)
        self.assertIn("languages_endpoint", health)

    # REQ-16 language catalog lists 38 packs and the installed fa/en-fa packs
    def test_languages_catalog(self):
        payload = self.client.list_languages(timeout=5.0)
        entries = payload.get("data", [])
        self.assertEqual(len(entries), 38)
        self.assertEqual(payload.get("total"), 38)
        installed = {entry["id"] for entry in entries if entry.get("installed")}
        self.assertIn("fa", installed)
        self.assertIn("en-fa", installed)
        self.assertEqual(payload.get("english_pack"), "en-fa")

    # REQ-16 mixed fa+en transcription request with synthetic WAV (final phase)
    def test_transcribe_synthetic_final(self):
        pcm = tone_pcm(1.0)
        text = self.client.transcribe(pcm, phase="final", timeout=40.0)
        self.assertIsInstance(text, str)
        self.assertEqual(self.client.request_language(), "fa+en")
        self.assertEqual(self.client.request_mix_english(), "1")
        print(f"\n[integration] mixed fa+en synthetic tone -> {text!r}", flush=True)

    # REQ-16 native fa request with auto-English disabled (mix_english=0)
    def test_transcribe_native_fa(self):
        native = TranscriptionClient(
            base_url=BASE_URL,
            model="tinyasr",
            language="fa",
            auto_english=False,
            final_timeout=40.0,
        )
        self.assertEqual(native.request_language(), "fa")
        self.assertEqual(native.request_mix_english(), "0")
        text = native.transcribe(tone_pcm(0.8), phase="final", timeout=40.0)
        self.assertIsInstance(text, str)

    # REQ-16 partial phase header accepted by real service
    def test_transcribe_synthetic_partial(self):
        pcm = tone_pcm(0.6)
        text = self.client.transcribe(pcm, phase="partial", timeout=20.0)
        self.assertIsInstance(text, str)
        print(f"[integration] partial synthetic tone -> {text!r}", flush=True)


if __name__ == "__main__":
    unittest.main()
