"""HTTP client for the local TinyASR OpenAI-compatible transcription API."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import uuid
from urllib.parse import quote, urlsplit

from .wav import build_wav


class TranscriptionError(RuntimeError):
    """Raised when the transcription service fails or returns invalid data."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class Aborted(TranscriptionError):
    """Raised when an in-flight request is cancelled."""


class Skipped(TranscriptionError):
    """Raised when the server ignored a stale partial request."""


def build_endpoint(base_url: str) -> tuple[str, int, str]:
    """Resolve a configurable base URL to (host, port, path).

    Accepts ``http://host:port``, ``http://host:port/v1`` or the full
    ``.../v1/audio/transcriptions`` endpoint.
    """
    url = (base_url or "").strip()
    if not url:
        raise ValueError("empty service URL")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("service URL must start with http:// or https://")
    if not parsed.hostname:
        raise ValueError("service URL is missing a host")
    if parsed.scheme != "http":
        raise ValueError("only http:// service URLs are supported (local service)")
    host = parsed.hostname
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("service URL must use a loopback host (127.0.0.1 or localhost)")
    try:
        port = parsed.port or 80
    except ValueError as exc:
        raise ValueError("invalid port in service URL") from exc
    path = parsed.path.rstrip("/")
    if path.endswith("/audio/transcriptions"):
        endpoint = path
    elif path.endswith("/v1"):
        endpoint = path + "/audio/transcriptions"
    else:
        endpoint = path + "/v1/audio/transcriptions"
    return host, port, endpoint


def _encode_multipart(fields: list[tuple[str, str]], file_field: str, filename: str, payload: bytes, content_type: str):
    boundary = "----persian-dictation-" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields:
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(str(value).encode("utf-8"))
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}\r\n".encode())
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'.encode()
    )
    chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode())
    chunks.append(payload)
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    body = b"".join(chunks)
    return boundary, body


class TranscriptionClient:
    """Thread-safe client with per-request timeouts and abort support."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:18765/v1",
        model: str = "tinyasr",
        language: str = "fa",
        partial_timeout: float = 15.0,
        final_timeout: float = 60.0,
        auto_english: bool = False,
        extra_languages: list[str] | None = None,
    ):
        self.base_url = base_url
        self.model = model
        self.language = language
        self.auto_english = bool(auto_english)
        self.extra_languages = list(extra_languages or [])
        self.partial_timeout = partial_timeout
        self.final_timeout = final_timeout
        self.session_id = uuid.uuid4().hex
        self._seq = 0
        self._lock = threading.Lock()
        self._active: set[http.client.HTTPConnection] = set()
        self._aborted: set[http.client.HTTPConnection] = set()

    def configure(
        self,
        base_url: str | None = None,
        model: str | None = None,
        language: str | None = None,
        auto_english: bool | None = None,
        extra_languages: list[str] | None = None,
    ) -> None:
        if base_url is not None:
            self.base_url = base_url
        if model is not None:
            self.model = model
        if language is not None:
            self.language = language
        if auto_english is not None:
            self.auto_english = bool(auto_english)
        if extra_languages is not None:
            self.extra_languages = list(extra_languages)

    def request_language(self) -> str:
        """Language/pack field sent to the STT server.

        Builds a component combination such as ``fa+en`` or ``ru+ar+en``.
        Explicit ``mix_english`` is sent alongside so an older server or
        base-only request can still honor the toggle.
        """
        base = (self.language or "fa").strip().lower().replace("_", "-") or "fa"
        parts = [base]
        for lang in self.extra_languages:
            token = str(lang).strip().lower().replace("_", "-")
            if token and token not in parts and token != "en":
                parts.append(token)
        if self.auto_english and base != "en" and not base.startswith("en-") and "en" not in parts:
            parts.append("en")
        return "+".join(parts)

    def request_mix_english(self) -> str:
        base = (self.language or "fa").strip().lower().replace("_", "-")
        effective = bool(self.auto_english) and base != "en" and not base.startswith("en-")
        return "1" if effective else "0"

    def abort_all(self) -> None:
        with self._lock:
            conns = list(self._active)
            self._aborted.update(conns)
        for conn in conns:
            try:
                if conn.sock is not None:
                    conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass

    def new_session(self) -> None:
        """Start a new logical dictation session for sequence tracking."""
        with self._lock:
            self.session_id = uuid.uuid4().hex
            self._seq = 0

    def health(self, timeout: float = 3.0) -> dict:
        host, port, _endpoint = build_endpoint(self.base_url)
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request("GET", "/health")
            resp = conn.getresponse()
            body = resp.read()
            if resp.status != 200:
                raise TranscriptionError(f"health check failed (HTTP {resp.status})", resp.status)
            try:
                return json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise TranscriptionError("invalid health response") from exc
        except (OSError, http.client.HTTPException, socket.timeout) as exc:
            raise TranscriptionError(f"service unreachable: {exc.__class__.__name__}") from exc
        finally:
            conn.close()

    def transcribe(self, pcm: bytes, phase: str = "final", timeout: float | None = None) -> str:
        """Send PCM (16 kHz mono s16le) to TinyASR and return recognized text.

        The WAV payload is built and sent from memory only; nothing is written
        to disk.  ``phase="partial"`` adds the preview phase header.
        """
        if phase not in ("partial", "final"):
            raise ValueError("phase must be 'partial' or 'final'")
        host, port, endpoint = build_endpoint(self.base_url)
        wav = build_wav(pcm)
        fields = [
            ("model", self.model),
            ("language", self.request_language()),
            ("mix_english", self.request_mix_english()),
            ("response_format", "json"),
        ]
        boundary, body = _encode_multipart(fields, "file", "audio.wav", wav, "audio/wav")
        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
            "Accept": "application/json",
            "X-Orca-Transcription-Phase": phase,
            "X-Dictation-Session": self.session_id,
            "X-Dictation-Seq": str(self._next_seq()),
        }
        request_timeout = timeout if timeout is not None else (
            self.partial_timeout if phase == "partial" else self.final_timeout
        )
        conn = http.client.HTTPConnection(host, port, timeout=request_timeout)
        with self._lock:
            self._active.add(conn)
            aborted = conn in self._aborted
        if aborted:
            self._discard(conn)
            raise Aborted("request aborted")
        try:
            conn.connect()
            conn.request("POST", endpoint, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
        except (OSError, http.client.HTTPException, socket.timeout) as exc:
            if self._was_aborted(conn):
                raise Aborted("request aborted") from exc
            raise TranscriptionError(f"request failed: {exc.__class__.__name__}") from exc
        try:
            if self._was_aborted(conn):
                raise Aborted("request aborted")
            if resp.status != 200:
                detail = ""
                try:
                    payload = json.loads(raw.decode("utf-8", "replace"))
                    if isinstance(payload, dict):
                        detail = str(payload.get("detail") or payload.get("error") or "")
                except ValueError:
                    detail = ""
                msg = f"HTTP {resp.status}"
                if detail:
                    msg += f": {detail[:120]}"
                raise TranscriptionError(msg, status=resp.status)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise TranscriptionError("invalid JSON response") from exc
            if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
                raise TranscriptionError("response missing text field")
            if payload.get("skipped") is True:
                raise Skipped("stale partial request skipped")
            return payload["text"].strip()
        finally:
            self._discard(conn)

    def _next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    # -- language pack management ----------------------------------------
    def _api_request(
        self,
        method: str,
        path: str,
        timeout: float,
        payload: dict | None = None,
    ) -> tuple[int, dict]:
        host, port, endpoint = build_endpoint(self.base_url)
        api_base = endpoint[: -len("/audio/transcriptions")] if endpoint.endswith("/audio/transcriptions") else "/v1"
        body = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request(method, api_base + path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        except (OSError, http.client.HTTPException, socket.timeout) as exc:
            raise TranscriptionError(f"request failed: {exc.__class__.__name__}") from exc
        finally:
            try:
                conn.close()
            except OSError:
                pass
        detail = ""
        try:
            data = json.loads(raw.decode("utf-8"))
            if isinstance(data, dict):
                err = data.get("detail") or data.get("error")
                if isinstance(err, dict):
                    detail = str(err.get("message") or "")
                elif err:
                    detail = str(err)
        except (ValueError, UnicodeDecodeError):
            data = None
        if status != 200 and status != 202:
            msg = f"HTTP {status}"
            if detail:
                msg += f": {detail[:160]}"
            raise TranscriptionError(msg, status=status)
        if not isinstance(data, dict):
            raise TranscriptionError("invalid JSON response")
        return status, data

    def list_languages(self, timeout: float = 5.0) -> dict:
        _status, data = self._api_request("GET", "/languages", timeout)
        return data

    def download_language(self, pack_id: str, timeout: float = 10.0) -> dict:
        pack = str(pack_id or "").strip()
        if not pack:
            raise ValueError("pack_id must not be empty")
        _status, data = self._api_request("POST", f"/languages/{quote(pack, safe='')}/download", timeout)
        return data

    def _was_aborted(self, conn: http.client.HTTPConnection) -> bool:
        with self._lock:
            return conn in self._aborted

    def _discard(self, conn: http.client.HTTPConnection) -> None:
        with self._lock:
            self._active.discard(conn)
            self._aborted.discard(conn)
        try:
            conn.close()
        except OSError:
            pass
