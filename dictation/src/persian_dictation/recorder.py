"""Microphone capture via parec into memory (16 kHz mono s16le)."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from typing import Callable

from .wav import BYTES_PER_SECOND, CHANNELS, SAMPLE_RATE


class RecorderError(RuntimeError):
    pass


def default_command(device: str = "") -> list[str]:
    """Build the parec command (default source, 16 kHz mono s16le to stdout)."""
    binary = shutil.which("parec") or "parec"
    cmd = [
        binary,
        "--format=s16le",
        "--rate=16000",
        "--channels=1",
        "--latency-msec=40",
        "--client-name=persian-dictation",
        "--stream-name=dictation",
    ]
    device = (device or "").strip()
    if device:
        cmd.append(f"--device={device}")
    return cmd


class Recorder:
    """Continuously reads raw PCM from parec into an in-memory buffer."""

    def __init__(
        self,
        command_factory: Callable[[], list[str]] | None = None,
        device: str = "",
    ):
        self.device = (device or "").strip()
        self._command_factory = command_factory or (lambda: default_command(self.device))
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self._stopped = False
        self._eof = False
        self._error: str | None = None

    def start(self) -> None:
        if self._proc is not None:
            return
        cmd = self._command_factory()
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                bufsize=0,
            )
        except OSError as exc:
            raise RecorderError("microphone capture tool is not available") from exc
        self._stopped = False
        self._thread = threading.Thread(target=self._reader, name="recorder-reader", daemon=True)
        self._thread.start()
        # Fail fast when parec immediately exits (missing source/pipewire).
        time.sleep(0.12)
        if self._proc is not None and self._proc.poll() is not None:
            err = self._drain_stderr()
            self._error = err or "microphone capture failed to start"
            self._proc = None
            raise RecorderError(self._error)

    def _reader(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                with self._lock:
                    if not self._stopped:
                        self._buffer.extend(chunk)
        except (OSError, ValueError):
            pass
        finally:
            self._eof = True

    def _drain_stderr(self) -> str:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return ""
        try:
            data = proc.stderr.read(2048)
            return data.decode("utf-8", "replace").strip().splitlines()[-1][:160] if data else ""
        except OSError:
            return ""

    def snapshot(self) -> bytes:
        with self._lock:
            return bytes(self._buffer)

    def available_bytes(self) -> int:
        """Length of captured PCM without copying the whole buffer."""
        with self._lock:
            return len(self._buffer)

    def read_range(self, start: int, end: int | None = None) -> bytes:
        """Copy only the requested PCM slice (bounded streaming reads)."""
        with self._lock:
            return bytes(self._buffer[start:end])

    def read_from(self, offset: int) -> bytes:
        with self._lock:
            return bytes(self._buffer[max(0, offset):])

    @property
    def bytes_per_second(self) -> int:
        return BYTES_PER_SECOND

    @property
    def sample_rate(self) -> int:
        return SAMPLE_RATE

    @property
    def channels(self) -> int:
        return CHANNELS

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and not self._eof

    def stop(self) -> bytes:
        """Stop capture and return the final in-memory PCM snapshot."""
        self._stopped = True
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()
            except OSError:
                pass
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)
        self._thread = None
        with self._lock:
            return bytes(self._buffer)
