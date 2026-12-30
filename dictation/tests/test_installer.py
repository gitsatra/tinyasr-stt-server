"""REQ-10: Alt+X GNOME keybinding helpers, backup outside repo, autostart + legacy cleanup."""

import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from persian_dictation import installer
from persian_dictation.installer import (
    BINDING_NAME,
    BINDING_PATH,
    DEFAULT_COMMAND,
    HOTKEY,
    append_binding,
    binding_display,
    collect_used_bindings,
    find_free_hotkey,
    parse_gsettings_strv,
    remove_binding,
)


class InstallerTests(unittest.TestCase):
    # REQ-10 GVariant list parsing
    def test_parse_gsettings_strv(self):
        self.assertEqual(parse_gsettings_strv("@as []"), [])
        self.assertEqual(parse_gsettings_strv("[]"), [])
        self.assertEqual(parse_gsettings_strv("['/org/a/', '/org/b/']"), ["/org/a/", "/org/b/"])
        self.assertEqual(parse_gsettings_strv("['/org/a/']"), ["/org/a/"])

    # REQ-10 append preserves existing entries and is idempotent
    def test_append_and_remove_preserve_existing(self):
        current = ["/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/"]
        new = append_binding(current)
        self.assertEqual(new[0], current[0])
        self.assertEqual(new[-1], BINDING_PATH)
        self.assertEqual(append_binding(new), new)
        self.assertEqual(remove_binding(new), current)
        self.assertEqual(remove_binding(current), current)

    # REQ-10 binding labels and Alt+X candidate priority
    def test_binding_display_and_hotkey_priority(self):
        self.assertEqual(binding_display("<Alt>x"), "Alt+X")
        self.assertEqual(binding_display("<Control><Alt>d"), "Ctrl+Alt+D")
        self.assertEqual(binding_display("<Super><Alt>x"), "Super+Alt+X")
        self.assertEqual(installer.HOTKEY, "<Alt>x")
        self.assertEqual(installer.HOTKEY_LABEL, "Alt+X")
        self.assertEqual(BINDING_NAME, "Persian Dictation")
        self.assertTrue(DEFAULT_COMMAND.endswith("/persian-dictation shortcut"))
        self.assertNotIn("/Work/projects/", DEFAULT_COMMAND)
        self.assertEqual(find_free_hotkey([]), "<Alt>x")
        self.assertEqual(find_free_hotkey(["<Alt>x"]), "<Control><Alt>d")
        self.assertEqual(
            find_free_hotkey(["<alt>x", "<Control><Alt>d", "<Super><Alt>x"]),
            "<Control><Alt>k",
        )
        with self.assertRaises(RuntimeError):
            find_free_hotkey(["<Alt>x", "<Control><Alt>d", "<Super><Alt>x", "<Control><Alt>k"])

    # REQ-10 conflict collection skips our own entry so Alt+X stays ours
    def test_collect_used_bindings_excludes_our_path(self):
        responses = {
            (installer.MEDIA_KEYS_SCHEMA, "custom-keybindings"): "['/org/custom0/', '/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/persian-dictation/']",
            (installer.CUSTOM_SCHEMA + ":/org/custom0/", "binding"): "'<Super><Alt>d'",
            (
                installer.CUSTOM_SCHEMA
                + ":/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/persian-dictation/",
                "binding",
            ): "'<Alt>x'",
            (installer.MEDIA_KEYS_SCHEMA, "terminal"): "'<Control><Alt>t'",
            (installer.MEDIA_KEYS_SCHEMA, "screenshots"): "['<Shift>Print', '<Super>Print']",
            ("org.gnome.desktop.wm.keybindings", "close"): "['<Alt>F4']",
        }

        def runner(args, **kwargs):
            key = (args[2], args[3])
            return subprocess.CompletedProcess(args, 0, responses.get(key, "@as []") + "\n", "")

        used = collect_used_bindings(runner=runner)
        self.assertIn("<Super><Alt>d", used)
        self.assertIn("<Control><Alt>t", used)
        self.assertIn("<Shift>Print", used)
        self.assertIn("<Super>Print", used)
        self.assertIn("<Alt>F4", used)
        self.assertNotIn("<Alt>x", used)
        self.assertNotIn("['<Shift>Print', '<Super>Print']", used)
        with_ours = collect_used_bindings(runner=runner, exclude_path=None)
        self.assertIn("<Alt>x", with_ours)

    # REQ-10 dry-run install uses Alt+X, English name, shortcut command, backs up outside repo
    def test_install_dry_run_alt_x_and_backup(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(list(args))
            if args[:3] == ["gsettings", "get", installer.MEDIA_KEYS_SCHEMA]:
                if args[3] == "custom-keybindings":
                    return subprocess.CompletedProcess(args, 0, "['/org/existing/']\n", "")
                if args[3] == "terminal":
                    return subprocess.CompletedProcess(args, 0, "'<Control><Alt>d'\n", "")
                return subprocess.CompletedProcess(args, 0, "@as []\n", "")
            if len(args) > 3 and args[2].startswith(installer.CUSTOM_SCHEMA):
                return subprocess.CompletedProcess(args, 0, "'<Super><Alt>x'\n", "")
            return subprocess.CompletedProcess(args, 0, "@as []\n", "")

        with TemporaryDirectory() as tmp:
            backup = Path(tmp) / "backup.json"
            state = Path(tmp) / "state.json"
            with mock.patch.object(installer.subprocess, "run", side_effect=fake_run):
                result = installer.install_gnome_keybinding(
                    backup_path=backup,
                    state_path=state,
                    dry_run=True,
                )
            self.assertTrue(backup.exists())
            self.assertTrue(state.exists())
            self.assertEqual(result["previous"], ["/org/existing/"])
            self.assertIn("/org/existing/", result["new"])
            self.assertIn(BINDING_PATH, result["new"])
            self.assertEqual(result["name"], "Persian Dictation")
            self.assertEqual(result["binding"], "<Alt>x")
            self.assertEqual(result["label"], "Alt+X")
            self.assertEqual(result["command"], DEFAULT_COMMAND)
            self.assertTrue(result["command"].endswith("persian-dictation shortcut"))
            self.assertEqual(result["backup_path"], str(backup))
            saved_backup = json.loads(backup.read_text(encoding="utf-8"))
            self.assertEqual(saved_backup["value"], ["/org/existing/"])
            saved_state = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(saved_state["binding"], "<Alt>x")
            self.assertEqual(saved_state["name"], "Persian Dictation")
            self.assertEqual(saved_state["command"], DEFAULT_COMMAND)
            self.assertTrue(saved_state["enabled"])
            self.assertFalse(
                any(c[:2] == ["gsettings", "set"] for c in calls),
                "dry_run must not change gsettings",
            )

    # REQ-10 default backup/state live in the config dir, never the repo
    def test_default_backup_outside_repo(self):
        def fake_run(args, **kwargs):
            if args[:3] == ["gsettings", "get", installer.MEDIA_KEYS_SCHEMA]:
                return subprocess.CompletedProcess(args, 0, "['/org/existing/']\n" if args[3] == "custom-keybindings" else "@as []\n", "")
            return subprocess.CompletedProcess(args, 0, "@as []\n", "")

        with TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config"
            with mock.patch.dict(os.environ, {"PERSIAN_DICTATION_CONFIG_DIR": str(cfg)}):
                result = installer.install_gnome_keybinding(dry_run=True, runner=fake_run)
            backup = cfg / "gnome-custom-keybindings.backup.json"
            state = cfg / "keybinding.json"
            self.assertTrue(backup.is_file())
            self.assertTrue(state.is_file())
            self.assertEqual(result["backup_path"], str(backup))
            repo_root = Path(__file__).resolve().parent.parent.resolve()
            self.assertNotIn(str(repo_root), str(backup.resolve()))

    # REQ-10 disabling only our shortcut sets our binding empty; enabling restores it
    def test_disable_enable_only_our_shortcut(self):
        calls = []

        def runner(args, **kwargs):
            calls.append(list(args))
            if args[:2] == ["gsettings", "get"]:
                schema, key = args[2], args[3]
                if key == "custom-keybindings":
                    return subprocess.CompletedProcess(
                        args, 0, f"['/org/keep/', '{BINDING_PATH}']\n", ""
                    )
                if schema.startswith(installer.CUSTOM_SCHEMA):
                    return subprocess.CompletedProcess(args, 0, "'<Alt>x'\n", "")
                return subprocess.CompletedProcess(args, 0, "@as []\n", "")
            return subprocess.CompletedProcess(args, 0, "", "")

        with TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            res = installer.set_gnome_shortcut_enabled(
                False, binding="<Alt>x", command=DEFAULT_COMMAND, state_path=state, runner=runner
            )
            self.assertFalse(res["enabled"])
            self.assertEqual(res["binding"], "")
            self.assertEqual(res["label"], "")
            sets = [c for c in calls if c[:2] == ["gsettings", "set"]]
            reloc = installer.CUSTOM_SCHEMA + ":" + BINDING_PATH
            binding_sets = [c for c in sets if c[2] == reloc and c[3] == "binding"]
            self.assertTrue(binding_sets)
            self.assertEqual(binding_sets[-1][-1], "")
            # Existing custom binding path remains listed untouched.
            list_sets = [c for c in sets if c[3] == "custom-keybindings"]
            self.assertIn("/org/keep/", list_sets[-1][-1])
            self.assertIn(BINDING_PATH, list_sets[-1][-1])
            saved = json.loads(state.read_text(encoding="utf-8"))
            self.assertFalse(saved["enabled"])
            self.assertEqual(saved["binding"], "<Alt>x")

            calls.clear()
            res_on = installer.set_gnome_shortcut_enabled(
                True, binding="<Alt>x", command=DEFAULT_COMMAND, state_path=state, runner=runner
            )
            self.assertTrue(res_on["enabled"])
            self.assertEqual(res_on["binding"], "<Alt>x")
            self.assertEqual(res_on["label"], "Alt+X")
            sets = [c for c in calls if c[:2] == ["gsettings", "set"]]
            binding_sets = [c for c in sets if c[3] == "binding"]
            self.assertEqual(binding_sets[-1][-1], "<Alt>x")
            saved = json.loads(state.read_text(encoding="utf-8"))
            self.assertTrue(saved["enabled"])

    # REQ-10 remove only our keybinding entry
    def test_remove_gnome_keybinding(self):
        calls = []

        def runner(args, **kwargs):
            calls.append(list(args))
            if args[:2] == ["gsettings", "get"]:
                return subprocess.CompletedProcess(
                    args, 0, f"['/org/keep/', '{BINDING_PATH}']\n", ""
                )
            return subprocess.CompletedProcess(args, 0, "", "")

        res = installer.remove_gnome_keybinding(runner=runner)
        self.assertTrue(res["changed"])
        self.assertEqual(res["new"], ["/org/keep/"])
        sets = [c for c in calls if c[:2] == ["gsettings", "set"]]
        self.assertTrue(any("'/org/keep/'" in c[-1] and BINDING_PATH not in c[-1] for c in sets))

    # REQ-10 autostart desktop file toggle
    def test_autostart_enable_disable(self):
        with TemporaryDirectory() as tmp:
            desktop = Path(tmp) / "persian-dictation.desktop"
            desktop.write_text(
                "[Desktop Entry]\nType=Application\nName=Persian Dictation\n"
                "Exec=systemctl --user start persian-dictation.service\n"
                "Hidden=false\nX-GNOME-Autostart-enabled=true\n",
                encoding="utf-8",
            )
            res = installer.set_autostart_enabled(False, path=desktop)
            self.assertTrue(res["changed"])
            self.assertFalse(res["enabled"])
            text = desktop.read_text(encoding="utf-8")
            self.assertIn("Hidden=true", text)
            self.assertIn("X-GNOME-Autostart-enabled=false", text)
            again = installer.set_autostart_enabled(False, path=desktop)
            self.assertFalse(again["changed"])
            on = installer.set_autostart_enabled(True, path=desktop)
            self.assertTrue(on["changed"])
            text = desktop.read_text(encoding="utf-8")
            self.assertIn("Hidden=false", text)
            self.assertIn("X-GNOME-Autostart-enabled=true", text)
            missing = installer.set_autostart_enabled(True, path=Path(tmp) / "missing.desktop")
            self.assertFalse(missing["changed"])
            self.assertEqual(missing["reason"], "missing")

    # REQ-10 legacy top-bar extension removal preserves other extensions and files
    def test_remove_legacy_extension_removes_own_files_and_uuid(self):
        calls = []
        state = ["other@example", installer.EXTENSION_UUID]

        def fake_run(args, **kwargs):
            calls.append(list(args))
            if args[:2] == ["gsettings", "get"]:
                return subprocess.CompletedProcess(args, 0, repr(state) + "\n", "")
            if args[:2] == ["gsettings", "set"]:
                import ast

                state[:] = ast.literal_eval(args[-1])
                return subprocess.CompletedProcess(args, 0, "", "")
            return subprocess.CompletedProcess(args, 0, "", "")

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "extensions"
            dest = root / installer.EXTENSION_UUID
            dest.mkdir(parents=True)
            (dest / "metadata.json").write_text("{}\n", encoding="utf-8")
            (dest / "extension.js").write_text("// legacy\n", encoding="utf-8")
            other = root / "other@example"
            other.mkdir()
            (other / "keep.txt").write_text("keep\n", encoding="utf-8")
            with mock.patch.object(
                installer.shutil, "which", side_effect=lambda cmd: f"/usr/bin/{cmd}"
            ):
                res = installer.remove_gnome_extension(target_root=root, runner=fake_run)
            self.assertTrue(res["removed"])
            self.assertTrue(res["enabled_updated"])
            self.assertFalse(dest.exists())
            self.assertTrue((other / "keep.txt").is_file())
            self.assertEqual(state, ["other@example"])
            self.assertIn(["gnome-extensions", "disable", installer.EXTENSION_UUID], calls)
            sets = [c for c in calls if c[:2] == ["gsettings", "set"]]
            self.assertEqual(len(sets), 1)
            self.assertNotIn(installer.EXTENSION_UUID, sets[-1][-1])
            self.assertIn("other@example", sets[-1][-1])

    # REQ-10 legacy cleanup still clears enabled UUID when files are already gone
    def test_remove_legacy_extension_clears_setting_without_files(self):
        calls = []
        state = [installer.EXTENSION_UUID]

        def fake_run(args, **kwargs):
            calls.append(list(args))
            if args[:2] == ["gsettings", "get"]:
                return subprocess.CompletedProcess(args, 0, repr(state) + "\n", "")
            if args[:2] == ["gsettings", "set"]:
                import ast

                state[:] = ast.literal_eval(args[-1])
                return subprocess.CompletedProcess(args, 0, "", "")
            return subprocess.CompletedProcess(args, 0, "", "")

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "extensions"
            with mock.patch.object(
                installer.shutil, "which", side_effect=lambda cmd: f"/usr/bin/{cmd}"
            ):
                res = installer.remove_gnome_extension(target_root=root, runner=fake_run)
            self.assertFalse(res["removed"])
            self.assertTrue(res["enabled_updated"])
            self.assertEqual(state, [])

    # REQ-10 legacy cleanup is a safe no-op with missing files and commands
    def test_remove_legacy_extension_handles_missing_everything(self):
        called = []

        def fake_run(args, **kwargs):
            called.append(list(args))
            return subprocess.CompletedProcess(args, 0, "", "")

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "extensions"
            root.mkdir()
            with mock.patch.object(installer.shutil, "which", return_value=None):
                res = installer.remove_gnome_extension(target_root=root, runner=fake_run)
            self.assertFalse(res["removed"])
            self.assertFalse(res["enabled_updated"])
            self.assertEqual(called, [])
            self.assertEqual(list(root.iterdir()), [])

    # REQ-10 extension installer is gone: only the right-side tray button remains
    def test_extension_install_helper_removed(self):
        self.assertFalse(hasattr(installer, "install_gnome_extension"))


if __name__ == "__main__":
    unittest.main()
