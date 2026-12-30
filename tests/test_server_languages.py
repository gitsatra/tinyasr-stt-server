#!/usr/bin/env python3
"""REQ-3: language pack resolution, catalog API, safe downloads and LRU cache."""
from __future__ import annotations

import contextlib
import hashlib
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import dual_language  # noqa: E402
import server  # noqa: E402


def fake_asset(data: bytes, *, digest: str | None = None, size: int | None = None,
               url: str = "https://models.example.invalid/zz-test.tzf.gz") -> dict:
    return {
        "format": "tzf",
        "size": len(data) if size is None else size,
        "sha256": digest or hashlib.sha256(data).hexdigest(),
        "url": url,
    }


class FakeDownloadResponse:
    def __init__(self, chunks, observer=None):
        self.chunks = list(chunks)
        self.observer = observer
        self.reads = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size: int = -1) -> bytes:
        self.reads += 1
        if self.observer is not None:
            self.observer(self.reads)
        return self.chunks.pop(0) if self.chunks else b""


class ResolveTests(unittest.TestCase):
    # REQ-3 base + English combinations resolve to correct packs
    def test_resolve_plan_combinations(self):
        cases = [
            (
                ("tinyasr", "fa", ""),
                {
                    "mode": "mixed",
                    "base_pack": "fa",
                    "base_language": "fa",
                    "en_pack": "en-fa",
                    "extra_languages": [],
                    "mix_english": True,
                    "language_label": "fa+en",
                },
            ),
            (
                ("tinyasr", "fa", "1"),
                {
                    "mode": "mixed",
                    "base_pack": "fa",
                    "base_language": "fa",
                    "en_pack": "en-fa",
                    "extra_languages": [],
                    "mix_english": True,
                    "language_label": "fa+en",
                },
            ),
            (
                ("tinyasr", "fa", "0"),
                {"mode": "native", "pack": "fa", "restriction": "fa", "language_label": "fa"},
            ),
            (
                ("tinyasr", "fa", "false"),
                {"mode": "native", "pack": "fa", "restriction": "fa", "language_label": "fa"},
            ),
            (
                ("tinyasr", "fa-en", ""),
                {
                    "mode": "mixed",
                    "base_pack": "fa",
                    "base_language": "fa",
                    "en_pack": "en-fa",
                    "extra_languages": [],
                    "mix_english": True,
                    "language_label": "fa-en",
                },
            ),
            (
                ("tinyasr", "ru+en", ""),
                {
                    "mode": "mixed",
                    "base_pack": "en-ru-uk",
                    "base_language": "ru",
                    "en_pack": "en-ru-uk",
                    "extra_languages": [],
                    "mix_english": True,
                    "language_label": "ru+en",
                },
            ),
            (
                ("tinyasr", "ar+en", ""),
                {
                    "mode": "mixed",
                    "base_pack": "ar",
                    "base_language": "ar",
                    "en_pack": "en-fa",
                    "extra_languages": [],
                    "mix_english": True,
                    "language_label": "ar+en",
                },
            ),
            (
                ("tinyasr", "fa+ar+en", ""),
                {
                    "mode": "mixed",
                    "base_pack": "fa",
                    "base_language": "fa",
                    "en_pack": "en-fa",
                    "extra_languages": ["ar"],
                    "mix_english": True,
                    "language_label": "fa+ar+en",
                },
            ),
            (
                ("tinyasr", "en", ""),
                {"mode": "native", "pack": "en-fa", "restriction": "en", "language_label": "en"},
            ),
            (
                ("tinyasr", "", ""),
                {
                    "mode": "mixed",
                    "base_pack": "fa",
                    "base_language": "fa",
                    "en_pack": "en-fa",
                    "extra_languages": [],
                    "mix_english": True,
                    "language_label": "fa+en",
                },
            ),
            (
                ("fa", "", ""),
                {"mode": "native", "pack": "fa", "restriction": None, "language_label": "fa"},
            ),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                plan, error = server.resolve_plan(*args)
                self.assertIsNone(error)
                self.assertEqual(plan, expected)

    # REQ-3 invalid language and mix_english values are rejected cleanly
    def test_resolve_plan_invalid(self):
        plan, error = server.resolve_plan("tinyasr", "xx-unknown", "")
        self.assertIsNone(plan)
        self.assertIn("unsupported language", error)
        plan, error = server.resolve_plan("tinyasr", "fa", "maybe")
        self.assertIsNone(plan)
        self.assertIn("invalid mix_english", error)
        plan, error = server.resolve_plan("tinyasr", "fa+xx", "")
        self.assertIsNone(plan)
        self.assertIn("unsupported language", error)

    # REQ-3 mix_english form parser accepts documented truthy/falsy values
    def test_parse_mix_english(self):
        for value in (None, "", "1", "true", "on", "yes", "TRUE", " 1 "):
            with self.subTest(value=value):
                self.assertEqual(server.parse_mix_english(value), (True, None))
        for value in ("0", "false", "off", "no", "FALSE"):
            with self.subTest(value=value):
                self.assertEqual(server.parse_mix_english(value), (False, None))
        parsed, error = server.parse_mix_english("maybe")
        self.assertIsNone(parsed)
        self.assertIn("invalid mix_english", error)
        self.assertEqual(server.parse_mix_english(None, default=False), (False, None))

    # REQ-3 language code resolution maps to packs deterministically
    def test_resolve_language(self):
        expected = {
            "fa": "fa",
            "fa-IR": "fa",
            "en": "en-fa",
            "en-US": "en-fa",
            "ru": "en-ru-uk",
            "uk": "en-ru-uk",
            "ar": "ar",
            "de": "fr-de",
            "sr": "bg-sr-hr-bs-sl-mk",
            "bg-sr-hr-bs-sl-mk": "bg-sr-hr-bs-sl-mk",
            "zh": "zh",
        }
        for code, pack in expected.items():
            with self.subTest(code=code):
                self.assertEqual(server.resolve_language(code), pack)
        self.assertIsNone(server.resolve_language("xx"))
        self.assertIsNone(server.resolve_language(""))
        self.assertEqual(len(server.PACK_IDS), 38)
        self.assertEqual(len(set(server.PACK_IDS)), 38)


class CatalogAndDownloadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.models = self.root / "models"
        self.cache = self.root / "cache"
        self.models.mkdir(mode=0o700)
        self.cache.mkdir(mode=0o700)
        self._downloads_patch = mock.patch.object(server, "_downloads", {})
        self._threads_patch = mock.patch.object(server, "_download_threads", {})
        self._downloads_patch.start()
        self._threads_patch.start()

    def tearDown(self):
        self._threads_patch.stop()
        self._downloads_patch.stop()
        self._tmp.cleanup()

    @contextlib.contextmanager
    def model_env(self, asset: dict | None = None):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(server, "MODELS_DIR", self.models))
            stack.enter_context(mock.patch.object(server, "MODEL_CACHE_DIR", self.cache))
            if asset is not None:
                stack.enter_context(mock.patch.dict(server.CATALOG, {"zz-test": asset}))
            yield

    def test_valid_installed_file_size_checks(self):
        path = self.root / "file.bin"
        path.write_bytes(b"1234")
        digest = hashlib.sha256(b"1234").hexdigest()
        self.assertTrue(server._valid_installed_file(path, {"size": 4}))
        self.assertTrue(server._valid_installed_file(path, {"size": 4, "sha256": digest}))
        self.assertFalse(
            server._valid_installed_file(path, {"size": 4, "sha256": "0" * 64})
        )
        self.assertFalse(server._valid_installed_file(path, {"size": 5}))
        self.assertFalse(server._valid_installed_file(self.root / "missing", {"size": 4}))
        self.assertTrue(server._valid_installed_file(path, {"size": 0}))
        empty = self.root / "empty.bin"
        empty.write_bytes(b"")
        self.assertFalse(server._valid_installed_file(empty, {"size": 0}))

    # REQ-3 pack installed detection checks local model or cache digest
    def test_pack_installed_local_and_cached(self):
        data = b"1234"
        asset = fake_asset(data)
        with self.model_env(asset):
            self.assertFalse(server._pack_installed("zz-test"))
            local = self.models / "zz-test.tzf.gz"
            local.write_bytes(data)
            self.assertTrue(server._pack_installed("zz-test"))
            local.unlink()
            self.assertFalse(server._pack_installed("zz-test"))
            cached = self.cache / f"{asset['sha256']}.gz"
            cached.write_bytes(data)
            self.assertTrue(server._pack_installed("zz-test"))
            cached.write_bytes(b"4321")  # same size, wrong SHA-256
            self.assertFalse(server._pack_installed("zz-test"))
            cached.write_bytes(b"bad")
            self.assertFalse(server._pack_installed("zz-test"))

    # REQ-3 catalog lists all 38 packs with complete status/progress fields
    def test_list_languages_catalog(self):
        fake_manager = SimpleNamespace(loaded=lambda: ["fa"])
        installed = {"fa", "en-fa"}
        with mock.patch.object(server, "manager", fake_manager), mock.patch.object(
            server, "_pack_installed", side_effect=lambda pack: pack in installed
        ):
            payload = server.list_languages()
        self.assertEqual(payload["object"], "list")
        self.assertEqual(payload["total"], 38)
        self.assertEqual(len(payload["data"]), 38)
        self.assertEqual(payload["loaded"], ["fa"])
        self.assertEqual(payload["max_loaded_models"], server.MAX_LOADED_MODELS)
        self.assertEqual(payload["english_pack"], "en-fa")
        self.assertIs(payload["offline"], server.OFFLINE)
        ids = [entry["id"] for entry in payload["data"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(ids), set(server.PACK_IDS))
        required = {
            "id", "languages", "format", "size", "installed", "loaded",
            "download_status", "progress", "received", "total", "error", "download",
        }
        for entry in payload["data"]:
            with self.subTest(pack=entry["id"]):
                self.assertTrue(required.issubset(entry))
                self.assertEqual(entry["languages"], entry["id"].split("-"))
                self.assertIsInstance(entry["installed"], bool)
                self.assertIsInstance(entry["loaded"], bool)
                self.assertIsInstance(entry["download"], dict)
                self.assertNotIn("url", entry)
                self.assertNotIn("sha256", entry)
        by_id = {entry["id"]: entry for entry in payload["data"]}
        fa = by_id["fa"]
        self.assertTrue(fa["installed"])
        self.assertEqual(fa["download_status"], "installed")
        self.assertEqual(fa["progress"], 1.0)
        self.assertEqual(fa["received"], fa["total"])
        self.assertTrue(fa["loaded"])
        ar = by_id["ar"]
        self.assertFalse(ar["installed"])
        self.assertEqual(ar["download_status"], "idle")
        self.assertEqual(ar["progress"], 0.0)
        self.assertEqual(ar["received"], 0)
        self.assertFalse(ar["loaded"])
        self.assertIsNone(ar["error"])

    def test_get_language_known_and_unknown(self):
        with mock.patch.object(server, "_pack_installed", side_effect=lambda pack: pack == "fa"):
            entry = server.get_language("fa")
        self.assertIsInstance(entry, dict)
        self.assertEqual(entry["id"], "fa")
        self.assertTrue(entry["installed"])
        response = server.get_language("not-a-pack")
        self.assertIsInstance(response, server.JSONResponse)
        self.assertEqual(response.status_code, 404)
        payload = json.loads(response.body)
        self.assertEqual(payload["error"]["type"], "not_found")

    # REQ-3 unknown pack download is 404 and offline mode is 409
    def test_download_unknown_and_offline(self):
        response = server.download_language("not-a-pack")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.body)["error"]["type"], "not_found")
        asset = fake_asset(b"model")
        with self.model_env(asset), mock.patch.object(server, "OFFLINE", True), mock.patch.object(
            server, "_pack_installed", return_value=False
        ):
            response = server.download_language("zz-test")
        self.assertEqual(response.status_code, 409)
        payload = json.loads(response.body)
        self.assertEqual(payload["error"]["type"], "offline")
        self.assertIn("offline", payload["error"]["message"])
        # Offline precedence is checked before the installed state.
        with mock.patch.object(server, "OFFLINE", True), mock.patch.object(
            server, "_pack_installed", return_value=True
        ):
            result = server.download_language("fa")
            self.assertEqual(result.status_code, 409)
            self.assertEqual(json.loads(result.body)["error"]["type"], "offline")
        self.assertEqual(server._downloads, {})
        self.assertEqual(server._download_threads, {})

    # REQ-3 already-installed pack returns installed without starting a thread
    def test_download_installed_is_idempotent(self):
        with mock.patch.object(server, "_pack_installed", return_value=True):
            result = server.download_language("fa")
        self.assertIsInstance(result, dict)
        self.assertEqual(result["id"], "fa")
        self.assertEqual(result["status"], "installed")
        self.assertIs(result["installed"], True)
        self.assertEqual(result["download"]["status"], "installed")
        self.assertEqual(result["download"]["progress"], 1.0)
        self.assertEqual(server._download_threads, {})

    # REQ-3 download endpoint returns 202 and starts a single worker thread
    def test_download_endpoint_starts_single_worker(self):
        data = b"fake-model-data"
        asset = fake_asset(data)
        created = []

        class FakeThread:
            def __init__(self, *args, **kwargs):
                self.args = args
                self.kwargs = kwargs
                self.started = False
                created.append(self)

            def start(self):
                self.started = True

        fake_threading = SimpleNamespace(Thread=FakeThread)
        with self.model_env(asset), mock.patch.object(
            server, "threading", fake_threading
        ), mock.patch.object(server, "_pack_installed", return_value=False):
            first = server.download_language("zz-test")
            second = server.download_language("zz-test")
        self.assertIsInstance(first, server.JSONResponse)
        self.assertEqual(first.status_code, 202)
        payload = json.loads(first.body)
        self.assertEqual(payload["id"], "zz-test")
        self.assertEqual(payload["status"], "downloading")
        self.assertIs(payload["installed"], False)
        self.assertEqual(payload["download"]["status"], "downloading")
        self.assertEqual(payload["download"]["total"], len(data))
        self.assertEqual(second.status_code, 202)
        self.assertEqual(len(created), 1)
        thread = created[0]
        self.assertTrue(thread.started)
        self.assertEqual(thread.kwargs["target"], server._download_pack_worker)
        self.assertEqual(thread.kwargs["args"], ("zz-test",))
        self.assertTrue(thread.kwargs["daemon"])
        self.assertEqual(server._download_threads["zz-test"], thread)
        self.assertEqual(server._downloads["zz-test"]["status"], "downloading")

    # REQ-3 worker streams HTTPS data, reports progress and verifies SHA-256 atomically
    def test_download_worker_success_progress_and_atomic(self):
        data = b"model-bytes-for-download-test"
        asset = fake_asset(data)
        observed = {}

        def observe(reads):
            if reads == 2:
                observed["mid"] = dict(server._downloads["zz-test"])

        response = FakeDownloadResponse([data[:7], data[7:]], observe)
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append((request, timeout))
            return response

        with self.model_env(asset), mock.patch.object(
            server.urllib.request, "urlopen", side_effect=fake_urlopen
        ):
            server._download_pack_worker("zz-test")
            self.assertTrue(server._pack_installed("zz-test"))
            target = self.cache / f"{asset['sha256']}.gz"
            self.assertTrue(target.is_file())
            self.assertEqual(target.read_bytes(), data)
            self.assertEqual(sorted(p.name for p in self.cache.iterdir()), [target.name])
        self.assertEqual(len(requests), 1)
        request, timeout = requests[0]
        self.assertEqual(request.full_url, asset["url"])
        self.assertEqual(timeout, 60)
        self.assertEqual(observed["mid"]["status"], "downloading")
        self.assertEqual(observed["mid"]["received"], 7)
        self.assertEqual(observed["mid"]["total"], len(data))
        self.assertEqual(observed["mid"]["progress"], round(7 / len(data), 4))
        state = server._downloads["zz-test"]
        self.assertEqual(state["status"], "installed")
        self.assertEqual(state["received"], len(data))
        self.assertEqual(state["total"], len(data))
        self.assertEqual(state["progress"], 1.0)
        self.assertIsNone(state["error"])

    # REQ-3 SHA-256 mismatch is rejected and temp file removed
    def test_download_worker_sha256_mismatch(self):
        data = b"tampered-model-bytes"
        asset = fake_asset(data, digest="0" * 64)
        response = FakeDownloadResponse([data])
        with self.model_env(asset), mock.patch.object(
            server.urllib.request, "urlopen", return_value=response
        ):
            server._download_pack_worker("zz-test")
            self.assertEqual(list(self.cache.iterdir()), [])
        state = server._downloads["zz-test"]
        self.assertEqual(state["status"], "error")
        self.assertIn("SHA-256 verification failed", state["error"])
        self.assertEqual(state["progress"], 0.0)
        self.assertEqual(state["received"], 0)

    # REQ-3 size mismatch and oversized streams are rejected
    def test_download_worker_size_validation(self):
        data = b"12345"
        for label, size, message in (
            ("short", len(data) + 1, "size mismatch"),
            ("long", len(data) - 1, "download exceeds catalog size"),
        ):
            with self.subTest(label=label):
                asset = fake_asset(data, size=size)
                if self.cache.exists():
                    for item in self.cache.iterdir():
                        item.unlink()
                response = FakeDownloadResponse([data])
                with self.model_env(asset), mock.patch.object(
                    server.urllib.request, "urlopen", return_value=response
                ):
                    server._download_pack_worker("zz-test")
                    self.assertEqual(list(self.cache.iterdir()), [])
                state = server._downloads["zz-test"]
                self.assertEqual(state["status"], "error")
                self.assertIn(message, state["error"])

    # REQ-3 non-HTTPS model URLs are refused before any network call
    def test_download_worker_requires_https(self):
        asset = fake_asset(b"data", url="http://models.example.invalid/zz-test.tzf.gz")
        with self.model_env(asset), mock.patch.object(
            server.urllib.request, "urlopen", side_effect=AssertionError("must not fetch")
        ):
            server._download_pack_worker("zz-test")
            self.assertEqual(list(self.cache.iterdir()), [])
        state = server._downloads["zz-test"]
        self.assertEqual(state["status"], "error")
        self.assertIn("must use HTTPS", state["error"])


class ModelCacheTests(unittest.TestCase):
    class FakeModel:
        def __init__(self, pack_id):
            self.pack_id = pack_id
            self.languages = [pack_id]
            self.calls = []

        def transcribe(self, path, language=None):
            self.calls.append((str(path), language))
            return SimpleNamespace(text=" ok ")

    # REQ-3 max-2 LRU keeps the cache bounded and refreshes used packs
    def test_max_two_lru_cache(self):
        manager = server.ModelManager()
        loads = []

        def load(pack_id):
            loads.append(pack_id)
            return self.FakeModel(pack_id)

        manager._load_model = load
        with mock.patch.object(server, "MAX_LOADED_MODELS", 2):
            self.assertEqual(manager.transcribe("fa", "a.wav", None), "ok")
            self.assertEqual(manager.loaded(), ["fa"])
            self.assertEqual(manager.transcribe("de", "b.wav", None), "ok")
            self.assertEqual(manager.loaded(), ["fa", "de"])
            # Third pack evicts the least recently used one.
            self.assertEqual(manager.transcribe("ar", "c.wav", None), "ok")
            self.assertEqual(manager.loaded(), ["de", "ar"])
            self.assertEqual(loads, ["fa", "de", "ar"])
            # Touching de refreshes it, so ar is evicted next.
            self.assertEqual(manager.transcribe("de", "d.wav", None), "ok")
            self.assertEqual(manager.loaded(), ["ar", "de"])
            self.assertEqual(loads, ["fa", "de", "ar"])
            self.assertEqual(manager.transcribe("fa", "e.wav", None), "ok")
            self.assertEqual(manager.loaded(), ["de", "fa"])
            self.assertEqual(loads, ["fa", "de", "ar", "fa"])
            self.assertEqual(len(manager.loaded()), 2)
        self.assertEqual(server.MAX_LOADED_MODELS, 2)

    # REQ-3 model loading uses verified cache files and skips corrupt ones
    def test_load_model_uses_verified_cache_file(self):
        data = b"cached-model-bytes"
        asset = fake_asset(data)
        seen = []

        class FakeModel:
            def __init__(self, source, vad=None, offline=False, threads=1):
                seen.append((str(source), vad, offline, threads))
                self.languages = ("zz",)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            server.CATALOG, {"zz-test": asset}
        ), mock.patch.object(server, "MODELS_DIR", Path(tmp) / "models"), mock.patch.object(
            server, "MODEL_CACHE_DIR", Path(tmp) / "cache"
        ), mock.patch.object(server, "find_vad_path", return_value=None):
            (Path(tmp) / "cache").mkdir()
            cached = Path(tmp) / "cache" / f"{asset['sha256']}.gz"
            cached.write_bytes(data)
            with mock.patch.object(server, "Model", FakeModel):
                loaded = server.ModelManager()._load_model("zz-test")
            self.assertIsInstance(loaded, FakeModel)
            self.assertEqual(
                seen,
                [(str(cached), None, server.OFFLINE, server.INFER_THREADS)],
            )

            # A corrupt cache file with the right size is skipped and the
            # verified fallback path is attempted instead.
            cached.write_bytes(b"x" * len(data))
            seen.clear()

            class OnlyFallback(FakeModel):
                def __init__(self, source, vad=None, offline=False, threads=1):
                    if str(source) != "zz-test":
                        raise AssertionError(f"unverified cache was loaded: {source}")
                    super().__init__(source, vad=vad, offline=offline, threads=threads)

            with mock.patch.object(server, "Model", OnlyFallback):
                fallback = server.ModelManager()._load_model("zz-test")
            self.assertIsInstance(fallback, OnlyFallback)
            self.assertEqual(
                seen,
                [("zz-test", None, server.OFFLINE, server.INFER_THREADS)],
            )

    # REQ-3 transcribe_mixed resolves base, English and extra packs through the manager
    def test_transcribe_mixed_pack_wiring(self):
        created = {}

        class StubDual:
            def __init__(self, **kwargs):
                created["init"] = kwargs
                self.fa_pack = kwargs["fa_pack"]
                self.en_pack = kwargs["en_pack"]

            def transcribe(self, path, *, fa_model, enfa_model, work_dir, extra_models=None, debug=False):
                created["call"] = {
                    "path": str(path),
                    "fa": fa_model.pack_id,
                    "en": getattr(enfa_model, "pack_id", None),
                    "work_dir": str(work_dir),
                    "extra": [(lang, model.pack_id) for lang, model in (extra_models or [])],
                    "debug": debug,
                }
                return {
                    "text": "ok",
                    "packs": [self.fa_pack] + ([self.en_pack] if self.en_pack != self.fa_pack else []),
                    "baseline": self.fa_pack,
                    "passes": {"base_chars": 2, "english_words": 1},
                    "words": [],
                    "gaps": [],
                    "replacements": [],
                    "warnings": [],
                }

        manager = server.ModelManager()
        loads = []

        def load(pack_id):
            loads.append(pack_id)
            return self.FakeModel(pack_id)

        manager._load_model = load
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            server, "MAX_LOADED_MODELS", 2
        ), mock.patch.object(dual_language, "DualTranscriber", StubDual):
            out = manager.transcribe_mixed(
                "audio.wav", Path(tmp), "fa", "fa", "en-fa", ["ar"], True
            )
        self.assertEqual(out["text"], "ok")
        self.assertEqual(
            created["init"],
            {"fa_pack": "fa", "en_pack": "en-fa", "base_language": "fa", "base_pack": "fa"},
        )
        self.assertEqual(created["call"]["path"], "audio.wav")
        self.assertEqual(created["call"]["fa"], "fa")
        self.assertEqual(created["call"]["en"], "en-fa")
        self.assertEqual(created["call"]["extra"], [("ar", "ar")])
        self.assertEqual(created["call"]["debug"], False)
        self.assertEqual(loads, ["fa", "en-fa", "ar"])
        self.assertEqual(len(manager.loaded()), 2)
        self.assertEqual(manager.loaded(), ["en-fa", "ar"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
