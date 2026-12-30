"""REQ-7: clipboard preservation and minimal-diff draft replacement commands."""

import subprocess
import unittest

from persian_dictation.inserter import (
    Inserter,
    build_backspace_args,
    build_paste_args,
    build_wl_clear_args,
    build_wl_copy_args,
    build_wl_paste_args,
    replacement_plan,
    sanitize_for_insert,
)


class FakeRunner:
    def __init__(self, clipboard="ORIGINAL"):
        self.clipboard = clipboard
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((list(args), kwargs))
        cmd = args[0]
        if cmd == "wl-paste":
            if self.clipboard is None:
                return subprocess.CompletedProcess(args, 1, b"", b"")
            return subprocess.CompletedProcess(args, 0, self.clipboard.encode("utf-8"), b"")
        if cmd == "wl-copy":
            if "--clear" in args:
                self.clipboard = None
            else:
                data = kwargs.get("input")
                if isinstance(data, bytes):
                    self.clipboard = data.decode("utf-8")
                elif data is not None:
                    self.clipboard = str(data)
            return subprocess.CompletedProcess(args, 0, b"", b"")
        return subprocess.CompletedProcess(args, 0, b"", b"")


class InserterTests(unittest.TestCase):
    def setUp(self):
        self.runner = FakeRunner("ORIGINAL")
        self.inserter = Inserter(runner=self.runner, sleeper=lambda _s: None)

    # REQ-7 command builders
    def test_command_builders(self):
        paste = build_paste_args()
        self.assertEqual(paste[0], "ydotool")
        self.assertEqual(paste[-4:], ["29:1", "47:1", "47:0", "29:0"])
        self.assertEqual(build_backspace_args(0), ["ydotool", "key", "--key-delay", "1"])
        args = build_backspace_args(3)
        self.assertEqual(args.count("14:1"), 3)
        self.assertEqual(args.count("14:0"), 3)
        self.assertEqual(build_wl_copy_args()[0], "wl-copy")
        self.assertEqual(build_wl_paste_args()[0], "wl-paste")
        self.assertEqual(build_wl_clear_args(), ["wl-copy", "--clear"])

    # REQ-7 sanitize collapses whitespace/newlines
    def test_sanitize(self):
        self.assertEqual(sanitize_for_insert("  سلام\n دنیا  "), "سلام دنیا")
        self.assertEqual(sanitize_for_insert(None), "")

    # REQ-7 replacement plan only touches changed tail
    def test_replacement_plan_edge_cases(self):
        self.assertEqual(replacement_plan("سلام", "سلام دنیا"), (0, " دنیا"))
        self.assertEqual(replacement_plan("سلام دنیا", "سلام"), (5, ""))
        self.assertEqual(replacement_plan("ab", "ac"), (1, "c"))
        self.assertEqual(replacement_plan("سلام", "سلام"), (0, ""))
        self.assertEqual(replacement_plan("", "سلام"), (0, "سلام"))
        self.assertEqual(replacement_plan("سلام", ""), (4, ""))

    # REQ-7 grow draft appends suffix only (no backspace, no deletes)
    def test_replace_growth_uses_append_only(self):
        self.inserter.replace("سلام", "سلام دنیا")
        cmds = [c[0][0] for c in self.runner.calls]
        self.assertEqual(cmds, ["wl-paste", "wl-copy", "ydotool"])
        copy_cmd, copy_kw = self.runner.calls[1]
        self.assertEqual(copy_cmd, build_wl_copy_args())
        self.assertEqual(copy_kw["input"], " دنیا".encode("utf-8"))
        paste_cmd, _ = self.runner.calls[2]
        self.assertEqual(paste_cmd, build_paste_args())

    # REQ-7 shrink draft sends only backspaces for removed tail
    def test_replace_shrink_backspaces_only(self):
        self.inserter.replace("سلام دنیا", "سلام")
        cmds = [c[0][0] for c in self.runner.calls]
        self.assertEqual(cmds, ["wl-paste", "ydotool"])
        backspace_cmd, _ = self.runner.calls[1]
        self.assertEqual(backspace_cmd.count("14:1"), len(" دنیا"))
        self.assertEqual(self.runner.clipboard, "ORIGINAL")

    # REQ-7 replace: save clipboard, backspace changed tail, paste suffix, keep new
    def test_replace_sequence(self):
        self.inserter.replace("ری‌اکت", "React")
        cmds = [c[0][0] for c in self.runner.calls]
        self.assertEqual(cmds, ["wl-paste", "ydotool", "wl-copy", "ydotool"])
        backspace_cmd, backspace_kw = self.runner.calls[1]
        ydotool_env = backspace_kw["env"]["YDOTOOL_SOCKET"]
        self.assertTrue(ydotool_env)
        # "ری‌اکت" is 6 code points (including ZWNJ) => 6 backspaces; no common prefix.
        self.assertEqual(backspace_cmd.count("14:1"), len("ری‌اکت"))
        paste_cmd, _paste_kw = self.runner.calls[3]
        self.assertEqual(paste_cmd, build_paste_args())
        copy_cmd, copy_kw = self.runner.calls[2]
        self.assertEqual(copy_cmd, build_wl_copy_args())
        self.assertEqual(copy_kw["input"], b"React")
        self.assertEqual(self.runner.clipboard, "React")

    # REQ-7 restore previous clipboard text
    def test_restore_previous(self):
        self.inserter.replace("a", "b")
        self.inserter.restore()
        self.assertEqual(self.runner.clipboard, "ORIGINAL")
        cmds = [c[0] for c in self.runner.calls]
        self.assertEqual(cmds[-1], build_wl_copy_args())
        self.assertEqual(self.runner.calls[-1][1]["input"], b"ORIGINAL")
        # restore() is idempotent
        n = len(self.runner.calls)
        self.inserter.restore()
        self.assertEqual(len(self.runner.calls), n)

    # REQ-7 empty previous clipboard => clear on restore
    def test_restore_empty_clipboard_clears(self):
        runner = FakeRunner(clipboard=None)
        ins = Inserter(runner=runner, sleeper=lambda _s: None)
        ins.replace("", "سلام")
        ins.restore()
        self.assertIsNone(runner.clipboard)
        self.assertEqual(runner.calls[-1][0], build_wl_clear_args())

    # REQ-7 empty final text removes draft without pasting
    def test_remove_draft_no_paste(self):
        self.inserter.remove("متن قبلی")
        self.assertEqual(len(self.runner.calls), 1)
        cmd = self.runner.calls[0][0]
        self.assertEqual(cmd.count("14:1"), len("متن قبلی"))
        self.assertNotIn("47:1", cmd)
        self.inserter.restore()

    # REQ-7 equal text is a no-op
    def test_replace_same_noop(self):
        self.inserter.replace("سلام", "سلام")
        self.assertEqual(self.runner.calls, [])

    # REQ-7 restore can be disabled by setting
    def test_restore_disabled(self):
        ins = Inserter(runner=self.runner, sleeper=lambda _s: None, restore_clipboard=False)
        ins.replace("a", "b")
        ins.restore()
        self.assertEqual(self.runner.clipboard, "b")

    # REQ-7 ydotool failure propagates
    def test_paste_failure_raises(self):
        def runner(args, **kwargs):
            if args[0] == "ydotool":
                return subprocess.CompletedProcess(args, 1, b"", b"")
            return subprocess.CompletedProcess(args, 0, b"", b"")

        ins = Inserter(runner=runner, sleeper=lambda _s: None)
        with self.assertRaises(RuntimeError):
            ins.replace("", "x")


if __name__ == "__main__":
    unittest.main()
