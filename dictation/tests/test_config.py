"""REQ-4: atomic config persistence, Alt+X defaults and no glossary management."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from persian_dictation.config import (
    CURRENT_CONFIG_VERSION,
    DEFAULT_CONFIG,
    DEFAULT_HOTKEY,
    DEFAULT_HOTKEY_LABEL,
    DEFAULT_SERVICE_URL,
    ConfigStore,
    atomic_write_json,
    cache_dir,
    config_dir,
    normalize_config,
    runtime_dir,
    socket_path,
    state_path,
)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = ConfigStore(self.dir)

    def tearDown(self):
        self.tmp.cleanup()

    # REQ-4 defaults and seed
    def test_seed_and_defaults(self):
        self.assertFalse(self.store.config_path.exists())
        self.store.seed_if_missing()
        self.assertTrue(self.store.config_path.exists())
        cfg = self.store.load_config()
        self.assertEqual(cfg["service_url"], DEFAULT_SERVICE_URL)
        self.assertEqual(cfg["hotkey"], DEFAULT_HOTKEY)
        self.assertEqual(cfg["hotkey"], "<Alt>x")
        self.assertEqual(cfg["hotkey_label"], "Alt+X")
        self.assertEqual(cfg["trigger_mode"], "hold")
        self.assertEqual(cfg["typing_mode"], "incremental")
        self.assertEqual(cfg["model"], "tinyasr")
        self.assertEqual(cfg["language"], "fa")
        self.assertEqual(cfg["extra_languages"], [])
        self.assertTrue(cfg["auto_english"])
        self.assertTrue(cfg["autostart"])
        self.assertEqual(cfg["microphone"], "")
        self.assertFalse(cfg["sound_feedback"])
        self.assertFalse(cfg["notifications"])
        self.assertFalse(cfg["show_hud"])
        self.assertEqual(cfg["partial_chunk_sec"], 2.0)
        self.assertEqual(cfg["partial_interval_sec"], 0.8)
        self.assertEqual(cfg["partial_overlap_sec"], 0.6)
        # No glossary file or API exists anymore.
        self.assertFalse((self.dir / "glossary.json").exists())
        self.assertFalse(hasattr(self.store, "glossary_path"))
        self.assertFalse(hasattr(self.store, "load_glossary"))
        self.assertFalse(hasattr(self.store, "save_glossary"))

    # REQ-4 seed_if_missing must not overwrite existing config
    def test_seed_does_not_overwrite_existing(self):
        self.store.seed_if_missing()
        self.store.update_config(auto_english=False)
        self.store.seed_if_missing()
        self.assertFalse(self.store.load_config()["auto_english"])

    # REQ-4 legacy Ctrl+Alt+D config migrates to Alt+X and convert_english is removed
    def test_migration_and_normalization(self):
        legacy = {
            "hotkey": "<Control><Alt>d",
            "hotkey_label": "Ctrl+Alt+D",
            "convert_english": True,
            "trigger_mode": "bogus",
            "typing_mode": "bogus",
            "extra_languages": ["AR", "ar", "tr"],
            "partial_interval_sec": 999,
            "min_partial_audio_sec": 0.01,
            "auto_english": "false",
        }
        cfg = normalize_config(legacy)
        self.assertEqual(cfg["hotkey"], "<Alt>x")
        self.assertEqual(cfg["hotkey_label"], "Alt+X")
        self.assertNotIn("convert_english", cfg)
        self.assertEqual(cfg["trigger_mode"], "hold")
        self.assertEqual(cfg["typing_mode"], "incremental")
        self.assertEqual(cfg["extra_languages"], ["ar", "tr"])
        self.assertEqual(cfg["partial_interval_sec"], 30.0)
        self.assertEqual(cfg["min_partial_audio_sec"], 0.05)
        self.assertFalse(cfg["show_hud"])
        self.assertFalse(cfg["auto_english"])
        # Saving strips obsolete keys and writes normalized values.
        self.store.save_config(legacy)
        self.store.seed_if_missing()
        raw = json.loads(self.store.config_path.read_text(encoding="utf-8"))
        self.assertNotIn("convert_english", raw)
        self.assertNotIn("glossary", raw)
        self.assertEqual(raw["hotkey"], DEFAULT_HOTKEY)

    # REQ-4 legacy 1.2/0.2 defaults migrate atomically to 0.8/0.6 (version 2)
    def test_v2_migration_rewrites_legacy_pair_and_keeps_other_keys(self):
        legacy = {
            "service_url": "http://127.0.0.1:18765/v1",
            "model": "tinyasr",
            "language": "fa",
            "auto_english": True,
            "partial_interval_sec": 1.2,
            "partial_overlap_sec": 0.2,
            "partial_chunk_sec": 2.0,
            "show_hud": False,
            "hotkey": "<Alt>x",
            "microphone": "alsa_input.test",
        }
        self.store.config_path.write_text(json.dumps(legacy), encoding="utf-8")
        cfg = self.store.load_config()
        self.assertEqual(cfg["config_version"], CURRENT_CONFIG_VERSION)
        self.assertEqual(cfg["partial_interval_sec"], 0.8)
        self.assertEqual(cfg["partial_overlap_sec"], 0.6)
        self.assertEqual(cfg["microphone"], "alsa_input.test")
        raw = json.loads(self.store.config_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["config_version"], CURRENT_CONFIG_VERSION)
        self.assertEqual(raw["partial_interval_sec"], 0.8)
        self.assertEqual(raw["partial_overlap_sec"], 0.6)
        self.assertEqual(raw["microphone"], "alsa_input.test")
        self.assertEqual(
            sorted(p.name for p in self.dir.iterdir()),
            ["config.json"],
        )

    # REQ-4 custom interval/overlap is preserved and only the version is added
    def test_v2_migration_preserves_custom_partial_tuning(self):
        for interval, overlap in ((1.5, 0.2), (1.2, 0.45), (2.5, 0.7)):
            with tempfile.TemporaryDirectory() as tmp:
                store = ConfigStore(Path(tmp))
                store.config_path.write_text(
                    json.dumps({
                        "partial_interval_sec": interval,
                        "partial_overlap_sec": overlap,
                    }),
                    encoding="utf-8",
                )
                cfg = store.load_config()
                self.assertEqual(cfg["partial_interval_sec"], interval)
                self.assertEqual(cfg["partial_overlap_sec"], overlap)
                self.assertEqual(cfg["config_version"], CURRENT_CONFIG_VERSION)
                raw = json.loads(store.config_path.read_text(encoding="utf-8"))
                self.assertEqual(raw["config_version"], CURRENT_CONFIG_VERSION)
                self.assertEqual(raw["partial_interval_sec"], interval)
                self.assertEqual(raw["partial_overlap_sec"], overlap)

    # REQ-4 explicit v2 values (even equal to old defaults) are never rewritten
    def test_v2_explicit_legacy_values_are_not_migrated(self):
        stored = {
            "config_version": CURRENT_CONFIG_VERSION,
            "partial_interval_sec": 1.2,
            "partial_overlap_sec": 0.2,
        }
        before = json.dumps(stored, indent=2, sort_keys=True) + "\n"
        self.store.config_path.write_text(before, encoding="utf-8")
        cfg = self.store.load_config()
        self.assertEqual(cfg["partial_interval_sec"], 1.2)
        self.assertEqual(cfg["partial_overlap_sec"], 0.2)
        self.assertEqual(self.store.config_path.read_text(encoding="utf-8"), before)

    # REQ-4 corrupt config falls back to defaults without touching other files
    def test_corrupt_config_returns_defaults(self):
        self.store.config_path.write_text("{not json", encoding="utf-8")
        cfg = self.store.load_config()
        self.assertEqual(cfg, normalize_config(dict(DEFAULT_CONFIG)))
        self.assertFalse((self.dir / "glossary.json").exists())

    # REQ-4 HUD is opt-in and chunk bounds clamp safely
    def test_hud_opt_in_and_chunk_clamp(self):
        cfg = normalize_config(
            {"show_hud": "true", "partial_chunk_sec": 999, "partial_overlap_sec": -3}
        )
        self.assertTrue(cfg["show_hud"])
        self.assertEqual(cfg["partial_chunk_sec"], 10.0)
        self.assertEqual(cfg["partial_overlap_sec"], 0.0)

    # REQ-4 update_config persists and returns normalized dict
    def test_update_config(self):
        self.store.update_config(auto_english=False, extra_languages="ar, tr")
        cfg = self.store.load_config()
        self.assertFalse(cfg["auto_english"])
        self.assertEqual(cfg["extra_languages"], ["ar", "tr"])
        self.assertEqual(self.store.config_path, self.dir / "config.json")
        # no temporary files left behind
        self.assertEqual(
            sorted(p.name for p in self.dir.iterdir()),
            ["config.json"],
        )

    # REQ-4 atomic write helper produces valid JSON and leaves no temp files
    def test_atomic_write_json(self):
        target = self.dir / "nested" / "x.json"
        target.parent.mkdir(parents=True)
        atomic_write_json(target, {"ok": True, "fa": "سلام"})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True, "fa": "سلام"})
        self.assertEqual([p.name for p in target.parent.iterdir()], ["x.json"])

    # REQ-4 environment overrides drive config/cache/runtime paths
    def test_env_overrides(self):
        with mock.patch.dict(
            os.environ,
            {
                "PERSIAN_DICTATION_CONFIG_DIR": "/tmp/pd-cfg",
                "PERSIAN_DICTATION_CACHE_DIR": "/tmp/pd-cache",
                "XDG_RUNTIME_DIR": "/tmp/pd-run",
                "PERSIAN_DICTATION_SOCKET": "/tmp/pd-sock",
                "PERSIAN_DICTATION_STATE": "/tmp/pd-state.json",
            },
            clear=False,
        ):
            self.assertEqual(config_dir(), Path("/tmp/pd-cfg"))
            self.assertEqual(cache_dir(), Path("/tmp/pd-cache"))
            self.assertEqual(runtime_dir(), Path("/tmp/pd-run/persian-dictation"))
            self.assertEqual(socket_path(), Path("/tmp/pd-sock"))
            self.assertEqual(state_path(), Path("/tmp/pd-state.json"))
        with mock.patch.dict(
            os.environ,
            {"XDG_RUNTIME_DIR": "/tmp/pd-run2", "PERSIAN_DICTATION_SOCKET": "", "PERSIAN_DICTATION_STATE": ""},
            clear=False,
        ):
            # Empty overrides are treated as unset only if code checks truthiness;
            # explicitly verify default runtime layout with keys removed.
            env = {k: v for k, v in os.environ.items() if k not in ("PERSIAN_DICTATION_SOCKET", "PERSIAN_DICTATION_STATE")}
            env["XDG_RUNTIME_DIR"] = "/tmp/pd-run3"
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(socket_path(), Path("/tmp/pd-run3/persian-dictation/daemon.sock"))
                self.assertEqual(state_path(), Path("/tmp/pd-run3/persian-dictation/state.json"))


if __name__ == "__main__":
    unittest.main()
