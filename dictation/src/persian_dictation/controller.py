"""Dictation session state machine with incremental chunk streaming.

States: idle -> listening -> processing -> done/error -> idle.

The controller is UI-agnostic: the daemon calls ``tick()`` from the GLib main
loop, while network requests run on worker threads (or a synchronous executor
in tests).  Audio stays in memory; partial requests carry only the new
uncommitted chunk (plus a small overlap only when a previous cut was not at a
safe silence boundary), and the final request carries only the remaining
uncommitted tail.  Committed audio is never re-sent.
"""

from __future__ import annotations

import array
import math
import re
import sys
import threading
import time as _time
from typing import Any, Callable

from .client import Aborted, Skipped, TranscriptionError
from .inserter import sanitize_for_insert
from .wav import BYTES_PER_SECOND

IDLE = "idle"
LISTENING = "listening"
PROCESSING = "processing"
DONE = "done"
ERROR = "error"

ERROR_MIC = "دسترسی به میکروفون ممکن نشد"
ERROR_SERVICE = "سرویس تبدیل گفتار در دسترس نیست"
ERROR_BAD_RESPONSE = "پاسخ نامعتبر از سرویس تبدیل گفتار"
NOTICE_CONNECTION = "اتصال به سرویس برقرار نیست؛ تلاش مجدد…"

DEFAULT_CHUNK_SEC = 2.0
DEFAULT_OVERLAP_SEC = 0.6
SILENCE_SEARCH_SEC = 0.35
SILENCE_FRAME_BYTES = 640  # 20 ms of 16 kHz mono s16le
NORM_RE = re.compile(r"[^\w]+", re.UNICODE)


def friendly_error(exc: Exception) -> str:
    if isinstance(exc, TranscriptionError):
        if exc.status is not None:
            return f"سرویس تبدیل گفتار خطا داد (HTTP {exc.status})"
        message = str(exc)
        if "invalid JSON" in message or "missing text" in message:
            return ERROR_BAD_RESPONSE
        return ERROR_SERVICE
    return ERROR_SERVICE


def _default_executor(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name="dictation-io", daemon=True).start()


def _norm_token(token: str) -> str:
    return NORM_RE.sub("", token).casefold()


def merge_chunk_text(base: str, addition: str, *, overlap: bool = False) -> str:
    """Append ``addition`` to committed ``base``, dropping an overlapped prefix.

    When a partial chunk starts a little before the previous committed offset
    (because the previous cut was not at a quiet boundary), the recogniser can
    repeat the last few words.  Normalised token comparison removes the
    longest repeated suffix/prefix, avoiding duplicate words at the boundary
    while leaving non-overlap chunks untouched.
    """
    base = (base or "").strip()
    addition = (addition or "").strip()
    if not base:
        return addition
    if not addition:
        return base
    if not overlap:
        return base + " " + addition
    base_tokens = base.split()
    add_tokens = addition.split()
    max_k = min(len(base_tokens), len(add_tokens), 16)
    for k in range(max_k, 0, -1):
        left = [_norm_token(t) for t in base_tokens[-k:]]
        right = [_norm_token(t) for t in add_tokens[:k]]
        if any(left) and left == right:
            add_tokens = add_tokens[k:]
            break
    if not add_tokens:
        return base
    return base + " " + " ".join(add_tokens)


def _frame_energy(pcm: bytes) -> float:
    samples = array.array("h")
    samples.frombytes(pcm)
    if sys.byteorder == "big":
        samples.byteswap()
    if not samples:
        return 0.0
    return sum(abs(s) for s in samples) / len(samples)


def find_safe_cut(pcm: bytes, *, search_bytes: int) -> int | None:
    """Return a byte offset inside a quiet frame near the end of ``pcm``.

    Cuts are aligned to whole 20 ms frames and placed in the middle of the
    quietest frame found in the last ``search_bytes``.  Returns ``None`` when
    no frame is clearly quieter than average (e.g. continuous speech/tone).
    """
    frame = SILENCE_FRAME_BYTES
    if len(pcm) < frame * 2:
        return None
    search_start = max(0, len(pcm) - max(frame, search_bytes))
    energies: list[tuple[float, int]] = []
    pos = search_start
    while pos + frame <= len(pcm):
        energies.append((_frame_energy(pcm[pos : pos + frame]), pos))
        pos += frame
    if len(energies) < 2:
        return None
    mean_energy = sum(e for e, _ in energies) / len(energies)
    min_energy, best_pos = min(energies, key=lambda item: (item[0], -item[1]))
    if min_energy > mean_energy * 0.2 + 8.0:
        return None
    cut = best_pos + frame // 2
    cut -= cut % 2
    return cut if 0 < cut < len(pcm) else None


class DictationController:
    def __init__(
        self,
        *,
        recorder_factory: Callable[[], Any],
        client: Any,
        inserter: Any,
        on_update: Callable[[dict], None],
        converter: Any | None = None,
        typing_mode: str = "incremental",
        partial_interval: float = 0.8,
        min_partial_audio_sec: float = 0.35,
        max_chunk_sec: float = DEFAULT_CHUNK_SEC,
        overlap_sec: float = DEFAULT_OVERLAP_SEC,
        now: Callable[[], float] | None = None,
        executor: Callable[[Callable[[], None]], None] | None = None,
    ):
        self.recorder_factory = recorder_factory
        self.client = client
        self.inserter = inserter
        self.converter = converter
        self.typing_mode = typing_mode if typing_mode in ("incremental", "paste") else "incremental"
        self.on_update = on_update
        self.partial_interval = float(partial_interval)
        self.min_partial_audio_sec = float(min_partial_audio_sec)
        self.max_chunk_sec = max(0.4, float(max_chunk_sec))
        self.overlap_sec = max(0.0, min(float(overlap_sec), self.max_chunk_sec / 2))
        self._now = now or _time.monotonic
        self._executor = executor or _default_executor
        self._lock = threading.RLock()
        self._io_lock = threading.RLock()
        self._state = IDLE
        self._generation = 0
        self._recorder: Any = None
        self._draft_text = ""
        self._live_text = ""
        self._final_text = ""
        self._error_message = ""
        self._notice = ""
        self._started_at = 0.0
        self._next_partial_at = 0.0
        self._committed_bytes = 0
        self._committed_text = ""
        self._prev_cut_safe = True
        self._partial_in_flight = False
        self._partial_id = 0
        self._partial_failures = 0

    def set_typing_mode(self, mode: str) -> None:
        with self._lock:
            self.typing_mode = mode if mode in ("incremental", "paste") else "incremental"

    def _convert(self, raw: str) -> str:
        text = raw or ""
        if self.converter is not None and hasattr(self.converter, "convert"):
            try:
                text = self.converter.convert(text)
            except Exception:
                pass
        return sanitize_for_insert(text)

    # -- public status ----------------------------------------------------
    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def status(self) -> dict[str, Any]:
        with self._lock:
            can_cancel = self._state in (LISTENING, PROCESSING) or bool(self._draft_text)
            return {
                "state": self._state,
                "can_cancel": can_cancel,
                "error": self._error_message,
                "has_draft": bool(self._draft_text),
            }

    def _emit(self) -> None:
        with self._lock:
            payload = {
                "state": self._state,
                "text": self._live_text,
                "error": self._error_message,
                "notice": self._notice,
                "can_cancel": self._state in (LISTENING, PROCESSING) or bool(self._draft_text),
                "final_text": self._final_text if self._state == DONE else "",
            }
        try:
            self.on_update(payload)
        except Exception:
            pass

    # -- commands ---------------------------------------------------------
    def toggle(self) -> bool:
        with self._lock:
            state = self._state
        if state == LISTENING:
            return self.stop()
        if state == PROCESSING:
            return False
        return self.start()

    def start(self) -> bool:
        with self._io_lock:
            with self._lock:
                if self._state in (LISTENING, PROCESSING):
                    return False
                old_draft = self._draft_text
                self._draft_text = ""
                self._generation += 1
                gen = self._generation
                self._error_message = ""
                self._notice = ""
                self._live_text = ""
                self._final_text = ""
                self._committed_bytes = 0
                self._committed_text = ""
                self._prev_cut_safe = True
                self._partial_in_flight = False
                self._partial_failures = 0
            if old_draft:
                try:
                    self.inserter.remove(old_draft)
                except Exception:
                    pass
                try:
                    self.inserter.restore()
                except Exception:
                    pass
        recorder = self.recorder_factory()
        new_session = getattr(self.client, "new_session", None)
        if callable(new_session):
            try:
                new_session()
            except Exception:
                pass
        try:
            recorder.start()
        except Exception:
            with self._lock:
                if self._generation == gen:
                    self._state = ERROR
                    self._error_message = ERROR_MIC
                    self._live_text = ""
            self._emit()
            return False
        with self._lock:
            if self._generation != gen:
                try:
                    recorder.stop()
                except Exception:
                    pass
                return False
            self._recorder = recorder
            self._state = LISTENING
            self._started_at = self._now()
            self._next_partial_at = self._started_at + min(self.partial_interval, 1.0)
            self._partial_in_flight = False
        self._emit()
        return True

    @staticmethod
    def _available_bytes(recorder: Any) -> int:
        fn = getattr(recorder, "available_bytes", None)
        if callable(fn):
            try:
                return max(0, int(fn()))
            except Exception:
                pass
        snapshot = getattr(recorder, "snapshot", None)
        if callable(snapshot):
            try:
                return len(snapshot() or b"")
            except Exception:
                return 0
        return 0

    @staticmethod
    def _read_range(recorder: Any, start: int, end: int) -> bytes:
        fn = getattr(recorder, "read_range", None)
        if callable(fn):
            try:
                data = fn(start, end)
                if data is not None:
                    return bytes(data)
            except Exception:
                pass
        snapshot = getattr(recorder, "snapshot", None)
        if callable(snapshot):
            try:
                return bytes((snapshot() or b"")[start:end])
            except Exception:
                return b""
        return b""

    def tick(self) -> bool:
        """Called periodically from the UI loop; may start one partial request."""
        with self._lock:
            if self._state != LISTENING or self._partial_in_flight:
                return False
            recorder = self._recorder
            if recorder is None:
                return False
            now = self._now()
            if now < self._next_partial_at:
                return False
            available = self._available_bytes(recorder)
            committed = self._committed_bytes
            min_bytes = int(self.min_partial_audio_sec * BYTES_PER_SECOND)
            if available - committed < min_bytes:
                self._next_partial_at = now + 0.2
                return False
            max_bytes = int(self.max_chunk_sec * BYTES_PER_SECOND)
            target_end = min(available, committed + max_bytes)
            candidate = self._read_range(recorder, committed, target_end)
            search_bytes = int(SILENCE_SEARCH_SEC * BYTES_PER_SECOND)
            cut_offset = find_safe_cut(candidate, search_bytes=search_bytes)
            if cut_offset is not None:
                end = committed + cut_offset
                cut_safe = True
            else:
                end = target_end
                cut_safe = False
            if end <= committed:
                self._next_partial_at = now + 0.2
                return False
            overlap_used = (not self._prev_cut_safe) and committed > 0 and self.overlap_sec > 0
            overlap_bytes = int(self.overlap_sec * BYTES_PER_SECOND) if overlap_used else 0
            start = max(0, committed - overlap_bytes)
            pcm = self._read_range(recorder, start, end)
            if not pcm:
                self._next_partial_at = now + 0.2
                return False
            self._partial_in_flight = True
            self._partial_id += 1
            pid = self._partial_id
            self._next_partial_at = now + self.partial_interval
            gen = self._generation
            meta = {
                "start": start,
                "end": end,
                "overlap": start < committed,
                "cut_safe": cut_safe,
            }
        self._executor(lambda: self._partial_worker(gen, pid, pcm, meta))
        return True

    def stop(self) -> bool:
        with self._io_lock:
            with self._lock:
                if self._state != LISTENING:
                    return False
                self._state = PROCESSING
                self._partial_in_flight = False
                self._partial_id += 1
                recorder = self._recorder
                self._recorder = None
                gen = self._generation
                self._error_message = ""
                self._notice = ""
                committed = self._committed_bytes
                base_raw = self._committed_text
                prev_safe = self._prev_cut_safe
        self._emit()
        full = b""
        if recorder is not None:
            try:
                full = recorder.stop() or b""
            except Exception:
                full = b""
        try:
            self.client.abort_all()
        except Exception:
            pass
        tail = full[committed:]
        overlap_used = False
        if tail and (not prev_safe) and committed > 0 and self.overlap_sec > 0:
            start = max(0, committed - int(self.overlap_sec * BYTES_PER_SECOND))
            tail = full[start:]
            overlap_used = True
        self._executor(lambda: self._final_worker(gen, base_raw, tail, overlap_used))
        return True

    def cancel(self) -> bool:
        with self._lock:
            active = self._state in (LISTENING, PROCESSING)
            self._generation += 1
            self._state = IDLE
            self._partial_in_flight = False
            self._partial_id += 1
            self._committed_bytes = 0
            self._committed_text = ""
            self._prev_cut_safe = True
            recorder = self._recorder
            self._recorder = None
            self._error_message = ""
            self._notice = ""
            self._live_text = ""
            self._final_text = ""
        if active:
            if recorder is not None:
                try:
                    recorder.stop()
                except Exception:
                    pass
            try:
                self.client.abort_all()
            except Exception:
                pass
        with self._io_lock:
            with self._lock:
                draft = self._draft_text
                self._draft_text = ""
            if draft:
                try:
                    self.inserter.remove(draft)
                except Exception:
                    pass
            try:
                self.inserter.restore()
            except Exception:
                pass
        self._emit()
        return True

    def reset_display(self) -> None:
        """Return to idle after the daemon auto-resets done/error states."""
        with self._lock:
            if self._state not in (DONE, ERROR):
                return
            self._state = IDLE
            self._error_message = ""
            self._notice = ""
            self._live_text = ""
            self._final_text = ""
            # Any leftover draft after an error stays owned so cancel() can remove it.
        self._emit()

    # -- workers ----------------------------------------------------------
    def _partial_worker(self, gen: int, pid: int, pcm: bytes, meta: dict[str, Any]) -> None:
        with self._lock:
            if gen != self._generation or self._state != LISTENING or self._partial_id != pid:
                if self._partial_id == pid:
                    self._partial_in_flight = False
                return
        try:
            raw = self.client.transcribe(pcm, phase="partial")
        except Aborted:
            with self._lock:
                if self._partial_id == pid:
                    self._partial_in_flight = False
            return
        except Skipped:
            with self._lock:
                if self._partial_id == pid:
                    self._partial_in_flight = False
            return
        except Exception:
            notice = ""
            with self._lock:
                if gen != self._generation or self._state != LISTENING or self._partial_id != pid:
                    return
                self._partial_in_flight = False
                self._partial_failures += 1
                if self._partial_failures >= 2:
                    self._notice = NOTICE_CONNECTION
                    notice = self._notice
            if notice:
                self._emit()
            return
        with self._io_lock:
            with self._lock:
                if gen != self._generation or self._state != LISTENING or self._partial_id != pid:
                    if self._partial_id == pid:
                        self._partial_in_flight = False
                    return
                prev = self._draft_text
                paste_mode = self.typing_mode == "paste"
                merged = merge_chunk_text(
                    self._committed_text, raw, overlap=bool(meta.get("overlap"))
                )
                converted = self._convert(merged)
            if paste_mode:
                with self._lock:
                    self._committed_text = merged
                    self._committed_bytes = int(meta["end"])
                    self._prev_cut_safe = bool(meta["cut_safe"])
                    self._partial_in_flight = False
                    self._partial_failures = 0
                    self._notice = ""
                    if converted:
                        self._live_text = converted
                self._emit()
                return
            inserted = False
            if converted and converted != prev:
                try:
                    self.inserter.replace(prev, converted)
                    inserted = True
                except Exception:
                    with self._lock:
                        self._partial_in_flight = False
                        self._partial_failures += 1
                        if self._partial_failures >= 2:
                            self._notice = NOTICE_CONNECTION
                    self._emit()
                    return
            with self._lock:
                cancelled = gen != self._generation or self._state != LISTENING or self._partial_id != pid
            if cancelled:
                if inserted:
                    try:
                        self.inserter.remove(converted)
                    except Exception:
                        pass
                with self._lock:
                    if self._partial_id == pid:
                        self._partial_in_flight = False
                return
            with self._lock:
                self._committed_text = merged
                self._committed_bytes = int(meta["end"])
                self._prev_cut_safe = bool(meta["cut_safe"])
                self._partial_in_flight = False
                self._partial_failures = 0
                self._notice = ""
                self._draft_text = converted if converted else prev
                self._live_text = converted or self._live_text
        self._emit()

    def _final_worker(self, gen: int, base_raw: str, tail: bytes, overlap: bool) -> None:
        with self._lock:
            if gen != self._generation or self._state != PROCESSING:
                return
        raw_final = base_raw
        if tail:
            try:
                tail_raw = self.client.transcribe(tail, phase="final")
                raw_final = merge_chunk_text(base_raw, tail_raw, overlap=overlap)
            except Aborted:
                with self._lock:
                    still = gen == self._generation and self._state == PROCESSING
                if still:
                    self._fail(gen, ERROR_SERVICE)
                return
            except Exception as exc:
                with self._lock:
                    still = gen == self._generation and self._state == PROCESSING
                    has_committed = bool((base_raw or "").strip())
                    has_live = bool(self._live_text.strip())
                if not still:
                    return
                # Keep already committed/live text rather than retranscribing
                # the whole buffer when only the short tail failed.
                if not (has_committed or has_live):
                    self._fail(gen, friendly_error(exc))
                    return
                raw_final = base_raw if has_committed else self._live_text
        final_text = self._convert(raw_final)
        with self._io_lock:
            with self._lock:
                if gen != self._generation or self._state != PROCESSING:
                    return
                prev = self._draft_text
                if self.typing_mode == "paste":
                    prev = ""
            inserted = False
            replaced = False
            try:
                if final_text and final_text != prev:
                    self.inserter.replace(prev, final_text)
                    inserted = True
                elif not final_text and prev:
                    self.inserter.remove(prev)
                    replaced = True
            except Exception:
                with self._lock:
                    if gen == self._generation and self._state == PROCESSING:
                        self._state = ERROR
                        self._error_message = ERROR_SERVICE
                        self._notice = ""
                try:
                    self.inserter.restore()
                except Exception:
                    pass
                self._emit()
                return
            with self._lock:
                cancelled = gen != self._generation
            if cancelled:
                if inserted:
                    try:
                        self.inserter.remove(final_text)
                    except Exception:
                        pass
                elif prev:
                    try:
                        self.inserter.remove(prev)
                    except Exception:
                        pass
                with self._lock:
                    self._draft_text = ""
                try:
                    self.inserter.restore()
                except Exception:
                    pass
                return
            try:
                self.inserter.restore()
            except Exception:
                pass
            with self._lock:
                self._draft_text = ""  # finalized text now belongs to the user
                self._live_text = final_text
                self._final_text = final_text
                self._state = DONE
                self._error_message = ""
                self._notice = ""
        self._emit()

    def _fail(self, gen: int, message: str) -> None:
        with self._lock:
            if gen != self._generation or self._state != PROCESSING:
                return
            self._state = ERROR
            self._error_message = message
            self._notice = ""
        try:
            self.client.abort_all()
        except Exception:
            pass
        try:
            self.inserter.restore()
        except Exception:
            pass
        self._emit()
