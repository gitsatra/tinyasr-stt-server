"""REQ-6: dictation session controller state machine and insertion rules."""

import unittest

from persian_dictation.client import Aborted, Skipped, TranscriptionError
from persian_dictation.controller import (
    DONE,
    ERROR,
    ERROR_MIC,
    IDLE,
    LISTENING,
    NOTICE_CONNECTION,
    PROCESSING,
    DictationController,
    merge_chunk_text,
)

PB = 32000  # bytes per second of 16 kHz mono s16le


class FakeRecorder:
    def __init__(self, audio=b"\x01\x00" * (PB // 2), fail_start=False):
        self.audio = audio
        self.fail_start = fail_start
        self.started = False
        self.stopped = False

    def start(self):
        if self.fail_start:
            raise RuntimeError("no mic")
        self.started = True
        self.stopped = False

    def snapshot(self):
        return self.audio if self.started and not self.stopped else b""

    def available_bytes(self):
        return len(self.snapshot())

    def read_range(self, start, end=None):
        return self.snapshot()[start:end]

    def stop(self):
        self.stopped = True
        return self.audio


class FakeClient:
    def __init__(self):
        self.partial = []
        self.responses = []  # list of ("ok", text) or ("err", exc) for final
        self.aborted = 0
        self.partial_calls = 0
        self.final_calls = 0
        self.partial_pcms = []
        self.final_pcms = []

    def transcribe(self, pcm, phase="final"):
        if phase == "partial":
            self.partial_calls += 1
            self.partial_pcms.append(bytes(pcm))
            item = self.partial.pop(0) if self.partial else ("ok", "")
            if item[0] == "err":
                raise item[1]
            return item[1]
        self.final_calls += 1
        self.final_pcms.append(bytes(pcm))
        item = self.responses.pop(0) if self.responses else ("ok", "")
        if item[0] == "err":
            raise item[1]
        return item[1]

    def abort_all(self):
        self.aborted += 1


class FakeInserter:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail
        self.clipboard_saved = True

    def replace(self, prev, new):
        if self.fail:
            raise RuntimeError("paste failed")
        self.calls.append(("replace", prev, new))

    def remove(self, prev):
        if self.fail:
            raise RuntimeError("remove failed")
        self.calls.append(("remove", prev))

    def restore(self):
        self.calls.append(("restore",))


class IdentityConverter:
    def convert(self, text):
        return text


class Harness:
    def __init__(
        self,
        *,
        sync=True,
        audio=None,
        fail_start=False,
        converter=IdentityConverter(),
        auto_grow=True,
        max_chunk_sec=2.0,
        overlap_sec=0.2,
    ):
        self.queue = []
        self.updates = []
        self.clock = 100.0
        self.auto_grow = auto_grow
        self.recorder = FakeRecorder(
            audio=audio if audio is not None else b"\x01\x00" * (PB // 2), fail_start=fail_start
        )
        self.client = FakeClient()
        self.inserter = FakeInserter()
        self.executor = (lambda fn: fn()) if sync else self.queue.append
        self.ctrl = DictationController(
            recorder_factory=lambda: self.recorder,
            client=self.client,
            inserter=self.inserter,
            converter=converter,
            on_update=self.updates.append,
            partial_interval=1.0,
            min_partial_audio_sec=0.35,
            max_chunk_sec=max_chunk_sec,
            overlap_sec=overlap_sec,
            now=lambda: self.clock,
            executor=self.executor,
        )

    def advance(self, seconds):
        self.clock += seconds
        if self.auto_grow and self.recorder.started and not self.recorder.stopped:
            self.recorder.audio += b"\x01\x00" * int(seconds * PB / 2)

    def tick(self):
        return self.ctrl.tick()

    def drain(self):
        while self.queue:
            fn = self.queue.pop(0)
            fn()

    def inserted_text(self):
        """Reconstruct what the target app contains after replace/remove calls."""
        text = ""
        for call in self.inserter.calls:
            if call[0] == "replace":
                _tag, prev, new = call
                assert prev == text, f"replace previous {prev!r} != app text {text!r}"
                text = new
            elif call[0] == "remove":
                prev = call[1]
                assert prev == text, f"remove previous {prev!r} != app text {text!r}"
                text = ""
        return text


class ControllerTests(unittest.TestCase):
    # REQ-6 basic start/tick/stop flow with live replace then final replace
    def test_partial_then_final_replace(self):
        h = Harness()
        self.assertTrue(h.ctrl.start())
        self.assertEqual(h.ctrl.state, LISTENING)
        h.client.partial = [("ok", "سلام"), ("ok", "دنیا")]
        h.client.responses = [("ok", "پایان")]
        h.advance(1.1)
        self.assertTrue(h.tick())
        self.assertEqual(h.inserted_text(), "سلام")
        h.advance(1.1)
        self.assertTrue(h.tick())
        self.assertEqual(h.inserted_text(), "سلام دنیا")
        self.assertTrue(h.ctrl.stop())
        self.assertEqual(h.ctrl.state, DONE)
        self.assertEqual(h.inserted_text(), "سلام دنیا پایان")
        # incremental partials replace the draft; final only replaces once
        replaces = [c for c in h.inserter.calls if c[0] == "replace"]
        self.assertEqual(len(replaces), 3)
        self.assertEqual(replaces[-1], ("replace", "سلام دنیا", "سلام دنیا پایان"))
        self.assertEqual(h.inserter.calls[-1], ("restore",))
        self.assertFalse(h.ctrl.status()["has_draft"])

    # REQ-6 non-overlapping partial requests while one is in flight
    def test_non_overlap_partial(self):
        h = Harness(sync=False)
        h.ctrl.start()
        h.client.partial = [("ok", "الف")]
        h.advance(1.1)
        self.assertTrue(h.tick())
        self.assertEqual(len(h.queue), 1)
        # second tick while the partial worker is pending must not schedule another
        h.advance(5)
        self.assertFalse(h.tick())
        self.assertEqual(len(h.queue), 1)
        h.drain()
        self.assertEqual(h.client.partial_calls, 1)
        self.assertEqual(h.inserted_text(), "الف")

    # REQ-6 tick does nothing before interval / without enough audio
    def test_tick_thresholds(self):
        h = Harness(audio=b"\x01\x00" * 1000, auto_grow=False)
        h.ctrl.start()
        h.advance(0.5)
        self.assertFalse(h.tick())
        h.control_audio = None
        h.recorder.audio = b""
        h.advance(5)
        self.assertFalse(h.tick())

    # REQ-6 stop final differs from draft => replace once and keep draft ownership cleared
    def test_stop_replaces_draft_with_final(self):
        h = Harness()
        h.ctrl.start()
        h.client.partial = [("ok", "متن ناقص")]
        h.client.responses = [("ok", "نهایی")]
        h.advance(1.1)
        h.tick()
        h.ctrl.stop()
        self.assertEqual(h.inserted_text(), "متن ناقص نهایی")
        replaces = [c for c in h.inserter.calls if c[0] == "replace"]
        self.assertEqual(replaces[-1], ("replace", "متن ناقص", "متن ناقص نهایی"))
        self.assertEqual(h.ctrl.state, DONE)
        # calling stop again is a no-op
        self.assertFalse(h.ctrl.stop())
        self.assertEqual(h.client.final_calls, 1)

    # REQ-6 final empty => remove draft, never paste
    def test_empty_final_removes_draft_without_paste(self):
        h = Harness()
        h.ctrl.start()
        h.client.responses = [("ok", "   ")]
        h.ctrl.stop()
        self.assertEqual(h.ctrl.state, DONE)
        self.assertEqual(h.inserted_text(), "")
        replaces = [c for c in h.inserter.calls if c[0] == "replace"]
        self.assertEqual(replaces, [])

    # REQ-6 no draft + empty final => nothing pasted at all
    def test_empty_final_no_draft_no_insert(self):
        h = Harness()
        h.ctrl.start()
        h.client.responses = [("ok", "")]
        h.ctrl.stop()
        self.assertEqual(h.ctrl.state, DONE)
        self.assertEqual([c for c in h.inserter.calls if c[0] != "restore"], [])

    # REQ-6 cancel while listening removes draft and restores clipboard
    def test_cancel_listening(self):
        h = Harness()
        h.ctrl.start()
        h.client.partial = [("ok", "موقت")]
        h.advance(1.1)
        h.tick()
        self.assertEqual(h.inserted_text(), "موقت")
        self.assertTrue(h.ctrl.cancel())
        self.assertEqual(h.ctrl.state, IDLE)
        self.assertEqual(h.inserted_text(), "")
        self.assertIn(("restore",), h.inserter.calls)
        self.assertTrue(h.recorder.stopped)
        self.assertEqual(h.client.aborted, 1)

    # REQ-6 cancel while processing ignores late final result
    def test_cancel_processing_ignores_late_result(self):
        h = Harness()
        h.ctrl.start()
        h.client.partial = [("ok", "موقت")]
        h.advance(1.1)
        h.tick()
        # switch to async executor for the final step
        h.queue.clear()
        h.ctrl._executor = h.queue.append
        h.client.responses = [("ok", "نتیجه دیررس")]
        h.ctrl.stop()
        self.assertEqual(h.ctrl.state, PROCESSING)
        self.assertEqual(len(h.queue), 1)
        self.assertTrue(h.ctrl.cancel())
        self.assertEqual(h.ctrl.state, IDLE)
        self.assertEqual(h.inserted_text(), "")
        n_calls = len(h.inserter.calls)
        h.drain()
        self.assertEqual(h.ctrl.state, IDLE)
        self.assertEqual(len(h.inserter.calls), n_calls)

    # REQ-6 late partial result after cancel is ignored
    def test_late_partial_ignored(self):
        h = Harness(sync=False)
        h.ctrl.start()
        h.client.partial = [("ok", "دیررس")]
        h.advance(1.1)
        h.tick()
        self.assertEqual(len(h.queue), 1)
        h.ctrl.cancel()
        h.drain()
        self.assertEqual(h.ctrl.state, IDLE)
        self.assertEqual([c for c in h.inserter.calls if c[0] == "replace"], [])

    # REQ-6 final service error keeps draft removable, no paste, restores clipboard
    def test_error_final_keeps_draft_and_restores_clipboard(self):
        h = Harness()
        h.ctrl.start()
        h.client.partial = [("ok", "موقت")]
        h.client.responses = [("err", TranscriptionError("down"))]
        h.advance(1.1)
        h.tick()
        h.ctrl.stop()
        # The failing tail must not discard or re-transcribe committed text.
        self.assertEqual(h.ctrl.state, DONE)
        self.assertEqual(h.inserted_text(), "موقت")
        self.assertEqual(h.inserter.calls[-1], ("restore",))
        self.assertFalse(h.ctrl.status()["has_draft"])

    # REQ-6 final error with nothing committed still surfaces an error
    def test_error_final_without_committed_shows_error(self):
        h = Harness()
        h.ctrl.start()
        h.client.responses = [("err", TranscriptionError("down"))]
        h.ctrl.stop()
        self.assertEqual(h.ctrl.state, ERROR)
        self.assertEqual(h.ctrl.status()["error"], "سرویس تبدیل گفتار در دسترس نیست")
        self.assertEqual(h.inserted_text(), "")
        self.assertEqual(h.inserter.calls[-1], ("restore",))

    # REQ-6 partial connection errors show a notice after two failures
    def test_partial_error_notice(self):
        h = Harness()
        h.ctrl.start()
        h.client.partial = [("err", TranscriptionError("down")), ("err", TranscriptionError("down"))]
        h.advance(1.1)
        h.tick()
        self.assertEqual(h.ctrl.state, LISTENING)
        self.assertEqual(h.updates[-1].get("notice", ""), "")
        h.advance(1.1)
        h.tick()
        self.assertEqual(h.updates[-1].get("notice"), NOTICE_CONNECTION)

    # REQ-6 start after error removes leftover draft first
    def test_start_after_error_removes_leftover(self):
        h = Harness()
        h.ctrl.start()
        h.client.partial = [("ok", "موقت")]
        h.client.responses = [("ok", "نهایی")]
        h.advance(1.1)
        h.tick()
        h.inserter.fail = True
        h.ctrl.stop()
        self.assertEqual(h.ctrl.state, ERROR)
        self.assertEqual(h.inserted_text(), "موقت")
        h.ctrl.reset_display()
        h.inserter.fail = False
        h.recorder.started = False
        self.assertTrue(h.ctrl.start())
        self.assertEqual(h.inserted_text(), "")
        self.assertIn(("remove", "موقت"), h.inserter.calls)

    # REQ-6 toggle state machine mapping
    def test_toggle(self):
        h = Harness(sync=False)
        self.assertTrue(h.ctrl.toggle())
        self.assertEqual(h.ctrl.state, LISTENING)
        self.assertTrue(h.ctrl.toggle())
        self.assertEqual(h.ctrl.state, PROCESSING)
        self.assertFalse(h.ctrl.toggle())  # ignored during processing
        self.assertEqual(h.ctrl.state, PROCESSING)

    # REQ-6 microphone failure surfaces a Persian error and stays removable
    def test_mic_error(self):
        h = Harness(fail_start=True)
        self.assertFalse(h.ctrl.start())
        self.assertEqual(h.ctrl.state, ERROR)
        self.assertEqual(h.ctrl.status()["error"], ERROR_MIC)
        self.assertEqual(h.updates[-1]["state"], ERROR)

    # REQ-6 converter applied to both partial and final text
    def test_converter_applied(self):
        class Upper:
            def convert(self, text):
                return text.upper()

        h = Harness(converter=Upper())
        h.ctrl.start()
        h.client.partial = [("ok", "react")]
        h.client.responses = [("ok", "docker")]
        h.advance(1.1)
        h.tick()
        self.assertEqual(h.inserted_text(), "REACT")
        h.ctrl.stop()
        self.assertEqual(h.inserted_text(), "REACT DOCKER")

    # REQ-6 abort during final processing shows error (not silent drop)
    def test_final_aborted_when_still_processing(self):
        h = Harness(sync=False)
        h.ctrl.start()
        h.client.responses = [("err", Aborted("aborted"))]
        h.ctrl.stop()
        self.assertEqual(h.ctrl.state, PROCESSING)
        h.drain()
        self.assertEqual(h.ctrl.state, ERROR)

    # REQ-6 paste failure during final turns into error and keeps draft removable
    def test_paste_failure_on_final(self):
        h = Harness()
        h.ctrl.start()
        h.client.partial = [("ok", "موقت")]
        h.client.responses = [("ok", "نهایی")]
        h.advance(1.1)
        h.tick()
        h.inserter.fail = True
        h.ctrl.stop()
        self.assertEqual(h.ctrl.state, ERROR)
        self.assertTrue(h.ctrl.status()["has_draft"])

    # REQ-6 converter is optional: raw sanitized text works with no glossary module
    def test_no_converter_is_supported(self):
        h = Harness(converter=None)
        self.assertIsNone(h.ctrl.converter)
        h.ctrl.start()
        h.client.partial = [("ok", "  raw   text ")]
        h.client.responses = [("ok", "   ")]
        h.advance(1.1)
        h.tick()
        self.assertEqual(h.inserted_text(), "raw text")
        h.ctrl.stop()
        self.assertEqual(h.inserted_text(), "raw text")

    # REQ-6 converter exception falls back to raw sanitized text
    def test_converter_exception_falls_back(self):
        class Broken:
            def convert(self, text):
                raise RuntimeError("converter failed")

        h = Harness(converter=Broken())
        h.ctrl.start()
        h.client.responses = [("ok", "  fallback   text ")]
        h.ctrl.stop()
        self.assertEqual(h.inserted_text(), "fallback text")
        self.assertEqual(h.ctrl.state, DONE)

    # REQ-6 paste/final-only typing mode skips live insertion and inserts once
    def test_paste_mode_only_inserts_final_once(self):
        h = Harness()
        h.ctrl.set_typing_mode("paste")
        self.assertEqual(h.ctrl.typing_mode, "paste")
        h.ctrl.start()
        h.client.partial = [("ok", "سلام"), ("ok", "دنیا")]
        h.client.responses = [("ok", "پایان")]
        h.advance(1.1)
        h.tick()
        self.assertEqual(h.inserted_text(), "")
        self.assertEqual(h.updates[-1]["text"], "سلام")
        self.assertFalse(h.ctrl.status()["has_draft"])
        h.advance(1.1)
        h.tick()
        self.assertEqual(h.inserted_text(), "")
        h.ctrl.stop()
        self.assertEqual(h.inserted_text(), "سلام دنیا پایان")
        replaces = [c for c in h.inserter.calls if c[0] == "replace"]
        self.assertEqual(replaces, [("replace", "", "سلام دنیا پایان")])
        self.assertEqual(h.ctrl.state, DONE)
        self.assertFalse(h.ctrl.status()["has_draft"])

    # REQ-6 paste mode cancel/empty final never touches the target app
    def test_paste_mode_cancel_and_empty_final(self):
        h = Harness()
        h.ctrl.set_typing_mode("paste")
        h.ctrl.start()
        h.client.partial = [("ok", "موقت")]
        h.advance(1.1)
        h.tick()
        self.assertTrue(h.ctrl.cancel())
        self.assertEqual(h.inserted_text(), "")
        self.assertEqual([c for c in h.inserter.calls if c[0] != "restore"], [])
        h.ctrl.start()
        h.client.responses = [("ok", "   ")]
        h.ctrl.stop()
        self.assertEqual(h.inserted_text(), "")
        self.assertEqual(h.ctrl.state, DONE)

    # REQ-6 incremental stream: partials carry bounded new chunks, never the whole buffer
    def test_streaming_partials_do_not_resend_committed_bytes(self):
        h = Harness(auto_grow=False, max_chunk_sec=2.0, overlap_sec=0.2)
        h.recorder.audio = b"\x00\x00" * (PB // 2)
        h.client.partial = [("ok", "یک"), ("ok", "دو"), ("ok", "سه")]
        h.client.responses = [("ok", "چهار")]
        h.ctrl.start()
        for _ in range(3):
            h.advance(1.1)
            h.recorder.audio += b"\x00\x00" * int(1.1 * PB / 2)
            self.assertTrue(h.tick())
        total_audio = len(h.recorder.audio)
        self.assertGreater(total_audio, 3 * PB)
        for i, pcm in enumerate(h.client.partial_pcms):
            self.assertGreater(len(pcm), 0, i)
            self.assertLessEqual(len(pcm), int(2.0 * PB), f"partial {i} too large: {len(pcm)}")
            self.assertLess(len(pcm), total_audio // 2)
        # committed chunks are disjoint (safe cuts), so total sent <= captured audio
        self.assertLessEqual(sum(len(p) for p in h.client.partial_pcms), total_audio)
        self.assertEqual(h.inserted_text(), "یک دو سه")
        h.ctrl.stop()
        self.assertEqual(h.ctrl.state, DONE)
        self.assertEqual(h.client.final_calls, 1)
        # Final sends only the tiny uncommitted tail, not the recording.
        self.assertLessEqual(len(h.client.final_pcms[0]), int(0.05 * PB))
        self.assertEqual(h.inserted_text(), "یک دو سه چهار")

    # REQ-6 final with no uncommitted audio does not call the service at all
    def test_final_no_tail_reuses_committed_without_request(self):
        h = Harness(auto_grow=False)
        h.recorder.audio = b"\x00\x00" * (PB // 2)
        h.client.partial = [("ok", "سلام")]
        h.client.responses = [("err", TranscriptionError("should not be called"))]
        h.ctrl.start()
        h.advance(1.1)
        self.assertTrue(h.tick())
        h.recorder.audio = h.recorder.audio[: h.ctrl._committed_bytes]
        h.ctrl.stop()
        self.assertEqual(h.ctrl.state, DONE)
        self.assertEqual(h.client.final_calls, 0)
        self.assertEqual(h.inserted_text(), "سلام")
        self.assertEqual(h.inserter.calls[-1], ("restore",))
        self.assertFalse(h.ctrl.status()["has_draft"])

    # REQ-6 stop sends only the short uncommitted tail, never the full audio
    def test_final_tail_is_tiny_not_full(self):
        h = Harness(auto_grow=False)
        h.recorder.audio = b"\x00\x00" * (PB // 2)
        h.client.partial = [("ok", "یک")]
        h.client.responses = [("ok", "دو")]
        h.ctrl.start()
        h.advance(1.1)
        self.assertTrue(h.tick())
        committed = h.ctrl._committed_bytes
        h.recorder.audio += b"\x00\x00" * int(0.25 * PB / 2)
        h.ctrl.stop()
        tail_len = len(h.client.final_pcms[0])
        self.assertLessEqual(tail_len, int(0.30 * PB))
        self.assertLess(tail_len, len(h.recorder.audio) // 2)
        self.assertEqual(len(h.recorder.audio) - committed, tail_len)
        self.assertEqual(h.inserted_text(), "یک دو")
        self.assertEqual(h.ctrl.state, DONE)

    # REQ-6 unsafe cut adds a small overlap; boundary merge has no dup/missing words
    def test_overlap_merge_and_unsafe_cut(self):
        self.assertEqual(merge_chunk_text("سلام دنیا", "دنیا خوب", overlap=True), "سلام دنیا خوب")
        self.assertEqual(merge_chunk_text("a b c", "b c d", overlap=True), "a b c d")
        self.assertEqual(merge_chunk_text("سلام دنیا", "خوب", overlap=True), "سلام دنیا خوب")
        self.assertEqual(merge_chunk_text("سلام", "دنیا", overlap=False), "سلام دنیا")
        self.assertEqual(merge_chunk_text("", "سلام", overlap=True), "سلام")
        self.assertEqual(merge_chunk_text("سلام", "سلام", overlap=True), "سلام")
        tone = b"\xe8\x03" * (PB // 2)  # steady 1000 amplitude: no quiet frame
        h = Harness(auto_grow=False, max_chunk_sec=2.0, overlap_sec=0.2)
        h.recorder.audio = tone  # 1.0 s
        h.client.partial = [("ok", "یک دو"), ("ok", "دو سه")]
        h.ctrl.start()
        h.advance(1.1)
        self.assertTrue(h.tick())
        self.assertEqual(len(h.client.partial_pcms[0]), len(tone))
        h.recorder.audio += tone  # +1.0 s -> 2.0 s
        h.advance(1.1)
        self.assertTrue(h.tick())
        # previous cut was unsafe, so the next chunk overlaps 0.2 s before committed
        self.assertEqual(len(h.client.partial_pcms[1]), int(1.2 * PB))
        h.ctrl.stop()
        self.assertEqual(h.client.final_calls, 0)
        self.assertEqual(h.inserted_text(), "یک دو سه")
        self.assertEqual(h.ctrl.state, DONE)

    # REQ-6 stale partial result arriving after stop is ignored
    def test_stale_partial_after_stop_ignored(self):
        h = Harness(sync=False, auto_grow=False)
        h.recorder.audio = b"\x00\x00" * (PB // 2)
        h.ctrl.start()
        h.advance(1.1)
        self.assertTrue(h.tick())
        h.client.partial = [("ok", "کهنه")]
        h.client.responses = [("ok", "نهایی")]
        h.ctrl.stop()
        h.drain()
        self.assertEqual(h.ctrl.state, DONE)
        self.assertEqual(h.inserted_text(), "نهایی")
        self.assertNotIn("کهنه", h.inserted_text())

    # REQ-6 server-skipped stale partial is not counted as a connection failure
    def test_skipped_partial_not_a_failure(self):
        h = Harness(sync=False, auto_grow=False)
        h.recorder.audio = b"\x00\x00" * (PB // 2)
        h.ctrl.start()
        h.client.partial = [("err", Skipped("stale")), ("ok", "تازه")]
        h.advance(1.1)
        self.assertTrue(h.tick())
        h.drain()
        self.assertEqual(h.ctrl.state, LISTENING)
        self.assertEqual(h.updates[-1].get("notice", ""), "")
        self.assertEqual(h.inserted_text(), "")
        h.advance(1.1)
        h.recorder.audio += b"\x00\x00" * int(1.1 * PB / 2)
        self.assertTrue(h.tick())
        h.drain()
        self.assertEqual(h.inserted_text(), "تازه")

    # REQ-6 set_typing_mode rejects unknown values and keeps incremental default
    def test_typing_mode_validation(self):
        h = Harness()
        self.assertEqual(h.ctrl.typing_mode, "incremental")
        h.ctrl.set_typing_mode("nonsense")
        self.assertEqual(h.ctrl.typing_mode, "incremental")
        h.ctrl.set_typing_mode("paste")
        self.assertEqual(h.ctrl.typing_mode, "paste")
        h.ctrl.set_typing_mode("incremental")
        self.assertEqual(h.ctrl.typing_mode, "incremental")


if __name__ == "__main__":
    unittest.main()
