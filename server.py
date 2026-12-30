#!/usr/bin/env python3
"""Local multilingual OpenAI-compatible speech-to-text server backed by TinyASR.

The active model pack is chosen per request from the installed pinned TinyASR
catalog (tinyasr/models.json), loaded lazily, and kept in a small LRU cache.
"""
from __future__ import annotations

import gc
import asyncio
import concurrent.futures
import heapq
import itertools
import json
import hashlib
import os
import sys
import tempfile
import threading
import time
import urllib.request
from collections import OrderedDict
from importlib.resources import files
from pathlib import Path
from typing import Any

import uvicorn
from platformdirs import user_cache_path
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from tinyasr import Model

CAPTURE_TMP_DIR = Path(
    os.environ.get("TINYASR_TMP_DIR")
    or (Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "tinyasr-tmp")
)

VAD_ID = "silero_vad"


def _load_catalog() -> dict[str, dict[str, Any]]:
    raw = json.loads(files("tinyasr").joinpath("models.json").read_text(encoding="utf-8"))
    return {name: asset for name, asset in raw.items() if name != VAD_ID}


CATALOG: dict[str, dict[str, Any]] = _load_catalog()
PACK_IDS: tuple[str, ...] = tuple(CATALOG)
PACK_ORDER: dict[str, int] = {pack: index for index, pack in enumerate(PACK_IDS)}

HOME = Path.home()
MODELS_DIR = Path(
    os.environ.get("TINYASR_MODELS_DIR") or (HOME / ".local/share/tinyasr/models")
).expanduser()
MODEL_CACHE_DIR = Path(
    os.environ.get("TINYASR_CACHE_DIR") or user_cache_path("tinyasr")
).expanduser()
HOST = os.environ.get("TINYASR_HOST", "127.0.0.1")
PORT = int(os.environ.get("TINYASR_PORT", "18765"))
MAX_LOADED_MODELS = max(1, int(os.environ.get("TINYASR_MAX_LOADED_MODELS", "2")))
INFER_THREADS = max(1, min(64, int(os.environ.get("TINYASR_THREADS", "4"))))
OFFLINE = os.environ.get("TINYASR_OFFLINE", "").strip().lower() in {"1", "true", "yes", "on"}
MODEL_ALIASES = {"", "tinyasr", "default", "auto", "whisper-1"}
AUTO_LANGUAGE = {"", "auto", "detect"}
# Requesting language=fa-en runs the dual-pack Persian/English merger
# (fa + en-fa) for code-switched speech.  This is synthetic, not a catalog
# pack; the real bilingual pack remains available as en-fa.
DUAL_LANGUAGE_CODES = {"fa-en", "fa+en", "fa-en-mixed", "mixed"}
MIX_FALSE = {"0", "false", "off", "no"}
MIX_TRUE = {"1", "true", "on", "yes"}


def _split_language_spec(language: str | None) -> list[str]:
    """Expand a language request into component language codes."""
    raw = (language or "").strip().lower().replace("_", "-")
    if not raw or raw in AUTO_LANGUAGE:
        return []
    if raw in DUAL_LANGUAGE_CODES:
        return ["fa", "en"]
    tokens: list[str] = []
    for part in raw.replace(",", "+").split("+"):
        part = part.strip()
        if not part:
            continue
        if part in DUAL_LANGUAGE_CODES:
            tokens.extend(["fa", "en"])
        else:
            tokens.append(part)
    return tokens


def parse_mix_english(value: str | bool | None, default: bool = True) -> tuple[bool | None, str | None]:
    if value is None:
        return default, None
    if isinstance(value, bool):
        return value, None
    token = str(value).strip().lower()
    if token == "":
        return default, None
    if token in MIX_FALSE:
        return False, None
    if token in MIX_TRUE:
        return True, None
    return None, f"invalid mix_english {value!r}; use 1/0 (true/false/on/off)"


def _english_pack_for(base_pack: str) -> str | None:
    """Prefer the base pack itself when it already contains English."""
    if "en" in base_pack.split("-"):
        return base_pack
    if "en-fa" in CATALOG:
        return "en-fa"
    for pack in PACK_IDS:
        if "en" in pack.split("-"):
            return pack
    return None


def resolve_plan(
    model: str | None,
    language: str | None,
    mix_english: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve a request into a native pack or a mixed base+English plan."""
    m = (model or "").strip().lower().replace("_", "-")
    l_raw = (language or "").strip().lower().replace("_", "-")
    requested_language = l_raw
    mix, mix_error = parse_mix_english(mix_english, default=True)
    if mix_error:
        return None, mix_error
    assert mix is not None

    def restriction(pack: str, code: str | None) -> str | None:
        if not code:
            return None
        if code in pack.split("-"):
            return code
        primary = code.split("-", 1)[0]
        return primary if primary in pack.split("-") else None

    # Explicit catalog pack IDs keep their historical native behavior.
    if m in CATALOG:
        return {
            "mode": "native",
            "pack": m,
            "restriction": restriction(m, l_raw if l_raw not in AUTO_LANGUAGE else None),
            "language_label": l_raw if l_raw not in AUTO_LANGUAGE else m,
        }, None

    # Legacy model alias such as model=fa-en selects the mixed plan.
    model_alias_dual = m in DUAL_LANGUAGE_CODES
    if model_alias_dual:
        m = "tinyasr"
        if l_raw in AUTO_LANGUAGE:
            l_raw = "fa+en"

    # Model fields that name a language (not a generic alias) select that base.
    model_language: str | None = None
    if m and m not in MODEL_ALIASES:
        resolved = resolve_language(m)
        if resolved is not None:
            model_language = m
            if l_raw in AUTO_LANGUAGE:
                l_raw = m

    tokens = _split_language_spec(l_raw)
    en_requested = any(tok == "en" or tok.startswith("en-") for tok in tokens)

    if not tokens:
        base_pack = DEFAULT_PACK
        base_lang = base_pack.split("-")[0]
        if "en" in base_pack.split("-") and model_alias_dual:
            base_lang = "fa"
            base_pack = resolve_language("fa") or "fa"
        tokens = [base_lang]
        en_requested = model_alias_dual
    else:
        base_codes = []
        for tok in tokens:
            if tok == "en" or tok.startswith("en-"):
                # Keep an explicit bilingual pack token only when it is a
                # direct pack request like language=en-fa; otherwise treat
                # "en" as the English pass.
                if tok in CATALOG and tok != "en":
                    continue
                continue
            base_codes.append(tok)
        if not base_codes:
            pack = "en-fa" if "en-fa" in CATALOG else resolve_language("en")
            if pack is None:
                return None, _unsupported_message(language, "language")
            return {
                "mode": "native",
                "pack": pack,
                "restriction": "en",
                "language_label": "en",
            }, None
        tokens = base_codes

    base_language = tokens[0]
    base_pack = resolve_language(base_language)
    if base_pack is None:
        return None, _unsupported_message(base_language, "language")
    extra_languages: list[str] = []
    for tok in tokens[1:]:
        if resolve_language(tok) is None:
            return None, _unsupported_message(tok, "language")
        if tok not in extra_languages and tok != base_language:
            extra_languages.append(tok)

    # Explicit en token always mixes; otherwise mix_english controls it.
    should_mix = en_requested or mix
    base_is_english = base_language == "en" or base_language.startswith("en-")
    if base_is_english:
        pack = base_pack
        return {
            "mode": "native",
            "pack": pack,
            "restriction": restriction(pack, "en"),
            "language_label": "en",
        }, None
    en_pack = _english_pack_for(base_pack)
    if not should_mix or en_pack is None:
        # Extra non-English languages still need the mixed pass even when
        # English is disabled.
        if extra_languages:
            return {
                "mode": "mixed",
                "base_pack": base_pack,
                "base_language": base_language,
                "en_pack": en_pack if en_pack in CATALOG else None,
                "extra_languages": extra_languages,
                "mix_english": False,
                "language_label": "+".join([base_language] + extra_languages),
            }, None
        return {
            "mode": "native",
            "pack": base_pack,
            "restriction": restriction(base_pack, base_language),
            "language_label": base_language,
        }, None

    label_parts = [base_language] + extra_languages
    if should_mix:
        label_parts.append("en")
    label = "+".join(label_parts)
    if requested_language in DUAL_LANGUAGE_CODES:
        label = requested_language
    elif model_alias_dual and requested_language in AUTO_LANGUAGE:
        label = "fa-en"
    return {
        "mode": "mixed",
        "base_pack": base_pack,
        "base_language": base_language,
        "en_pack": en_pack,
        "extra_languages": extra_languages,
        "mix_english": bool(should_mix),
        "language_label": label,
    }, None


def resolve_language(code: str | None) -> str | None:
    """Map a language code or pack ID to a TinyASR pack ID, or return None.

    Rules, derived from the actual catalog keys:
    1. A direct pack ID wins (``fa``, ``bg-sr-hr-bs-sl-mk``, ...).
    2. Otherwise the code must equal one of the hyphen-separated tokens in a
       pack ID (``sr`` -> ``bg-sr-hr-bs-sl-mk``). When several packs match,
       the smallest pack (fewest languages, catalog order on ties) wins, so
       ``en`` -> ``en-fa`` rather than a larger multi-language pack.
    3. Region/locale suffixes fall back to the primary subtag
       (``en-US`` -> ``en`` -> ``en-fa``, ``fa-IR`` -> ``fa``).
    """
    key = (code or "").strip().lower().replace("_", "-")
    if not key:
        return None
    if key in CATALOG:
        return key
    candidates = [pack for pack in PACK_IDS if key in pack.split("-")]
    if not candidates and "-" in key:
        primary = key.split("-", 1)[0]
        if primary in CATALOG:
            return primary
        candidates = [pack for pack in PACK_IDS if primary in pack.split("-")]
    if not candidates:
        return None
    return min(candidates, key=lambda pack: (len(pack.split("-")), PACK_ORDER[pack]))


REQUESTED_DEFAULT = (
    os.environ.get("TINYASR_DEFAULT_LANGUAGE")
    or os.environ.get("TINYASR_MODEL")
    or "fa"
)
DEFAULT_PACK = resolve_language(REQUESTED_DEFAULT)
if DEFAULT_PACK is None:
    fallback = "fa" if "fa" in CATALOG else PACK_IDS[0]
    sys.stderr.write(
        f"[tinyasr] warning: unknown default language {REQUESTED_DEFAULT!r}; using {fallback!r}\n"
    )
    sys.stderr.flush()
    DEFAULT_PACK = fallback


def _unsupported_message(value: str | None, field: str) -> str:
    return (
        f"unsupported {field} {value!r}; use a TinyASR pack ID or a language code. "
        f"Call GET /v1/models (or run `tinyasr models`) for all {len(PACK_IDS)} packs; "
        "examples: fa, en, ar, zh, tr-az, bg-sr-hr-bs-sl-mk."
    )


def resolve_pack(model: str | None, language: str | None) -> tuple[str | None, str | None, str | None]:
    """Return ``(pack_id, language_restriction, error_message)`` for a request."""
    m = (model or "").strip().lower().replace("_", "-")
    l = (language or "").strip().lower().replace("_", "-")

    def restriction(pack: str, code: str | None) -> str | None:
        if not code:
            return None
        if code in pack.split("-"):
            return code
        primary = code.split("-", 1)[0]
        return primary if primary in pack.split("-") else None

    # An explicit model pack ID wins over the language field.
    if m in CATALOG:
        return m, restriction(m, l if l not in AUTO_LANGUAGE else None), None
    # Explicit language code -> pack containing that language.
    if l not in AUTO_LANGUAGE:
        pack = resolve_language(l)
        if pack is None:
            return None, None, _unsupported_message(language, "language")
        return pack, restriction(pack, l), None
    # Model field may be a language code (e.g. model=en) or a generic alias.
    if m not in MODEL_ALIASES:
        pack = resolve_language(m)
        if pack is not None:
            return pack, restriction(pack, m), None
        # Unknown model names (e.g. third-party app defaults) fall back to the
        # configured default pack instead of failing or switching language.
    return DEFAULT_PACK, None, None


def find_vad_path() -> Path | None:
    """Return the local Silero VAD file if present, else None (tinyasr cache/download)."""
    explicit = os.environ.get("TINYASR_VAD_PATH")
    if explicit:
        candidate = Path(explicit).expanduser()
        if candidate.is_file():
            return candidate
    candidate = MODELS_DIR / "silero_vad.onnx.gz"
    return candidate if candidate.is_file() else None


class ModelLoadError(RuntimeError):
    """Raised when a TinyASR pack cannot be loaded from local files or cache."""


class ModelManager:
    """Lazy, thread-safe, LRU-bounded loader for TinyASR packs."""

    def __init__(self) -> None:
        self._infer_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._models: OrderedDict[str, Model] = OrderedDict()

    def loaded(self) -> list[str]:
        with self._cache_lock:
            return list(self._models)

    def _load_model(self, pack_id: str) -> Model:
        local = MODELS_DIR / f"{pack_id}.tzf.gz"
        cached = _pack_paths(pack_id)[1]
        asset = CATALOG.get(pack_id, {})
        vad = find_vad_path()
        attempts: list[tuple[Any, Path | None]] = []
        for candidate in (local, cached):
            if _valid_installed_file(candidate, asset):
                attempts.append((candidate, vad))
        attempts.append((pack_id, vad))
        if vad is not None:
            attempts.append((pack_id, None))

        seen: set[tuple[str, str]] = set()
        last_error: Exception | None = None
        for source, vad_file in attempts:
            marker = (str(source), str(vad_file))
            if marker in seen:
                continue
            seen.add(marker)
            started = time.time()
            try:
                loaded = Model(source, vad=vad_file, offline=OFFLINE, threads=INFER_THREADS)
            except Exception as exc:  # corrupt local file, failed download, unreadable audio, ...
                last_error = exc
                sys.stderr.write(
                    f"[tinyasr] load failed pack={pack_id} source={source} vad={vad_file}: {exc}\n"
                )
                sys.stderr.flush()
                continue
            sys.stderr.write(
                f"[tinyasr] loaded pack={pack_id} source={source} vad={vad_file} "
                f"languages={','.join(loaded.languages)} threads={INFER_THREADS} "
                f"in {time.time() - started:.2f}s\n"
            )
            sys.stderr.flush()
            return loaded
        raise ModelLoadError(f"could not load TinyASR pack {pack_id!r}: {last_error}")

    def _get_locked(self, pack_id: str) -> Model:
        """Return the loaded pack, loading/evicting as needed. Caller holds _infer_lock."""
        with self._cache_lock:
            cached = self._models.get(pack_id)
            if cached is not None:
                self._models.move_to_end(pack_id)
                return cached
        loaded = self._load_model(pack_id)
        with self._cache_lock:
            self._models[pack_id] = loaded
            self._models.move_to_end(pack_id)
            while len(self._models) > MAX_LOADED_MODELS:
                evicted, _ = self._models.popitem(last=False)
                sys.stderr.write(
                    f"[tinyasr] evicted pack={evicted} (max {MAX_LOADED_MODELS} loaded)\n"
                )
                sys.stderr.flush()
        return loaded

    def transcribe(self, pack_id: str, path: str, language: str | None) -> str:
        with self._infer_lock:
            model = self._get_locked(pack_id)
            languages = model.languages
            restrict: list[str] | None = None
            if language and language in languages:
                restrict = [language]
            result = model.transcribe(path, language=restrict)
            return (result.text or "").strip()

    def transcribe_mixed(
        self,
        path: str,
        work_dir: Path,
        base_pack: str,
        base_language: str,
        en_pack: str | None,
        extra_languages: list[str] | None = None,
        include_english: bool = True,
    ) -> dict[str, Any]:
        """Run the generic base + English (+ extra) merger on one audio file."""
        with self._infer_lock:
            try:
                from dual_language import DualTranscriber
            except Exception as exc:  # noqa: BLE001
                raise ModelLoadError(f"dual_language module unavailable: {exc}") from exc
            base_model = self._get_locked(base_pack)
            warnings: list[str] = []
            en_model: Any | None = None
            if include_english and en_pack:
                if en_pack == base_pack:
                    en_model = base_model
                elif en_pack in CATALOG:
                    try:
                        en_model = self._get_locked(en_pack)
                    except Exception as exc:  # noqa: BLE001 - degrade to base only
                        warnings.append(f"{en_pack} unavailable: {exc}")
                        sys.stderr.write(f"[tinyasr] dual fallback: {warnings[-1]}\n")
                        sys.stderr.flush()
                else:
                    warnings.append(f"{en_pack} missing from catalog")
            extra_models: list[tuple[str, Any]] = []
            for lang in extra_languages or []:
                if not lang or lang == base_language or lang == "en":
                    continue
                pack = resolve_language(lang)
                try:
                    if pack == base_pack:
                        model = base_model
                    elif pack and en_model is not None and pack == en_pack:
                        model = en_model
                    elif pack:
                        model = self._get_locked(pack)
                    else:
                        continue
                    extra_models.append((lang, model))
                except Exception as exc:  # noqa: BLE001 - optional extra language
                    warnings.append(f"{lang} extra pack unavailable: {exc}")
            merger = DualTranscriber(
                fa_pack=base_pack,
                en_pack=en_pack or "",
                base_language=base_language,
                base_pack=base_pack,
            )
            payload = merger.transcribe(
                path,
                fa_model=base_model,
                enfa_model=en_model,
                work_dir=work_dir,
                extra_models=extra_models,
            )
            for warning in warnings:
                payload.setdefault("warnings", []).append(warning)
            return payload

    def transcribe_dual(self, path: str, work_dir: Path) -> dict[str, Any]:
        """Backward-compatible fa + en-fa merger entry point."""
        fa_pack = resolve_language("fa") or DEFAULT_PACK
        en_pack = _english_pack_for(fa_pack)
        return self.transcribe_mixed(path, work_dir, fa_pack, "fa", en_pack, [], True)


def _valid_installed_file(path: Path, asset: dict[str, Any]) -> bool:
    try:
        if not path.is_file():
            return False
        size = path.stat().st_size
        expected = int(asset.get("size") or 0)
        if size <= 0:
            return False
        if expected > 0 and size != expected:
            return False
        digest = str(asset.get("sha256") or "").strip().lower()
        if digest:
            with path.open("rb") as handle:
                actual = hashlib.file_digest(handle, "sha256").hexdigest().lower()
            if actual != digest:
                return False
        return True
    except OSError:
        return False


def _pack_paths(pack_id: str) -> tuple[Path, Path]:
    asset = CATALOG[pack_id]
    digest = str(asset.get("sha256") or "")
    return MODELS_DIR / f"{pack_id}.tzf.gz", MODEL_CACHE_DIR / f"{digest}.gz"


def _pack_installed(pack_id: str) -> bool:
    asset = CATALOG[pack_id]
    local, cached = _pack_paths(pack_id)
    return _valid_installed_file(local, asset) or _valid_installed_file(cached, asset)


_downloads_lock = threading.Lock()
_downloads: dict[str, dict[str, Any]] = {}
_download_threads: dict[str, threading.Thread] = {}


def _download_state(pack_id: str) -> dict[str, Any]:
    installed = _pack_installed(pack_id)
    with _downloads_lock:
        state = _downloads.get(pack_id)
        snapshot = dict(state) if state else None
    if snapshot and snapshot.get("status") == "downloading":
        return snapshot
    if installed:
        size = CATALOG[pack_id].get("size", 0)
        return {"status": "installed", "received": size, "total": size,
                "progress": 1.0, "error": None}
    if snapshot and snapshot.get("status") == "error":
        return snapshot
    size = int(CATALOG[pack_id].get("size") or 0)
    return {"status": "idle", "received": 0, "total": size, "progress": 0.0, "error": None}


def _language_entry(pack_id: str) -> dict[str, Any]:
    asset = CATALOG[pack_id]
    installed = _pack_installed(pack_id)
    download = _download_state(pack_id)
    return {
        "id": pack_id,
        "languages": pack_id.split("-"),
        "format": asset.get("format"),
        "size": asset.get("size"),
        "installed": installed,
        "loaded": pack_id in manager.loaded(),
        "download_status": download.get("status"),
        "progress": download.get("progress", 0.0),
        "received": download.get("received", 0),
        "total": download.get("total", asset.get("size")),
        "error": download.get("error"),
        "download": download,
    }


def _download_pack_worker(pack_id: str) -> None:
    asset = CATALOG[pack_id]
    digest = str(asset.get("sha256") or "").strip().lower()
    expected_size = int(asset.get("size") or 0)
    url = str(asset.get("url") or "").strip()
    temp_path: Path | None = None
    try:
        if not url.lower().startswith("https://"):
            raise ValueError("model URL must use HTTPS")
        MODEL_CACHE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = MODEL_CACHE_DIR / f"{digest}.gz"
        temp_path = MODEL_CACHE_DIR / f".{digest}.{os.getpid()}.{threading.get_ident()}.part"
        request = urllib.request.Request(url, headers={"User-Agent": "tinyasr-local-server"})
        hasher = hashlib.sha256()
        received = 0
        with urllib.request.urlopen(request, timeout=60) as response, temp_path.open("wb") as out:
            while True:
                chunk = response.read(1024 * 128)
                if not chunk:
                    break
                out.write(chunk)
                hasher.update(chunk)
                received += len(chunk)
                if expected_size and received > expected_size:
                    raise ValueError("download exceeds catalog size")
                progress = (received / expected_size) if expected_size else 0.0
                with _downloads_lock:
                    _downloads[pack_id] = {
                        "status": "downloading",
                        "received": received,
                        "total": expected_size,
                        "progress": round(min(progress, 1.0), 4),
                        "error": None,
                    }
        if expected_size and received != expected_size:
            raise ValueError(f"size mismatch: got {received}, expected {expected_size}")
        actual = hasher.hexdigest().lower()
        if digest and actual != digest:
            raise ValueError("SHA-256 verification failed")
        os.replace(temp_path, target)
        temp_path = None
        with _downloads_lock:
            _downloads[pack_id] = {
                "status": "installed",
                "received": received,
                "total": expected_size,
                "progress": 1.0,
                "error": None,
            }
        sys.stderr.write(f"[tinyasr] language downloaded pack={pack_id} bytes={received}\n")
        sys.stderr.flush()
    except Exception as exc:  # noqa: BLE001 - report safe error to API caller
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass
        message = f"{type(exc).__name__}: {exc}"[:300]
        with _downloads_lock:
            _downloads[pack_id] = {
                "status": "error",
                "received": 0,
                "total": expected_size,
                "progress": 0.0,
                "error": message,
            }
        sys.stderr.write(f"[tinyasr] language download failed pack={pack_id}: {message}\n")
        sys.stderr.flush()


app = FastAPI(title="TinyASR STT server", version="1.0.0")
# Local desktop clients (Orca, OpenCode, Hermes) call this loopback server
# directly from their renderer; allow browser-style cross-origin requests.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
manager = ModelManager()


class StaleRequest(Exception):
    """Raised when a queued partial request is superseded before it runs."""


class TranscriptTracker:
    """Track per-session request sequence numbers to drop stale partials."""

    def __init__(self, max_sessions: int = 256) -> None:
        self._lock = threading.Lock()
        self._partials: OrderedDict[str, int] = OrderedDict()
        self._finals: OrderedDict[str, int] = OrderedDict()
        self._max = max_sessions

    @staticmethod
    def _prune(table: OrderedDict[str, int], max_sessions: int) -> None:
        while len(table) > max_sessions:
            table.popitem(last=False)

    def accept_partial(self, session: str, seq: int) -> bool:
        """Record a partial request; False means it is already stale."""
        if not session:
            return True
        with self._lock:
            last_partial = self._partials.get(session)
            last_final = self._finals.get(session)
            if last_partial is not None and seq <= last_partial:
                return False
            if last_final is not None:
                return False
            self._partials[session] = seq
            self._partials.move_to_end(session)
            self._prune(self._partials, self._max)
            return True

    def accept_final(self, session: str, seq: int) -> None:
        if not session:
            return
        with self._lock:
            prev = self._finals.get(session)
            if prev is None or seq > prev:
                self._finals[session] = seq
                self._finals.move_to_end(session)
                self._prune(self._finals, self._max)

    def is_partial_stale(self, session: str, seq: int) -> bool:
        if not session:
            return False
        with self._lock:
            last_partial = self._partials.get(session)
            last_final = self._finals.get(session)
            if last_partial is not None and seq < last_partial:
                return True
            return last_final is not None


class InferenceScheduler:
    """Single-inference scheduler: finals jump ahead of queued partials."""

    def __init__(self) -> None:
        self._cv = threading.Condition()
        self._heap: list[tuple[int, int, concurrent.futures.Future, Any, Any]] = []
        self._counter = itertools.count()
        self._worker: threading.Thread | None = None

    def _ensure_worker(self) -> None:
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(
                target=self._run, name="tinyasr-inference", daemon=True
            )
            self._worker.start()

    def submit(self, fn: Any, *, priority: int = 0, stale_check: Any = None) -> concurrent.futures.Future:
        future: concurrent.futures.Future = concurrent.futures.Future()
        with self._cv:
            heapq.heappush(self._heap, (priority, next(self._counter), future, fn, stale_check))
            self._ensure_worker()
            self._cv.notify()
        return future

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._heap:
                    self._cv.wait()
                _priority, _ticket, future, fn, stale_check = heapq.heappop(self._heap)
            if future.cancelled():
                continue
            if stale_check is not None:
                try:
                    stale = bool(stale_check())
                except Exception:
                    stale = False
                if stale:
                    future.set_exception(StaleRequest("stale partial"))
                    continue
            try:
                result = fn()
            except BaseException as exc:  # noqa: BLE001 - propagate to request
                future.set_exception(exc)
            else:
                future.set_result(result)


tracker = TranscriptTracker()
inference_scheduler = InferenceScheduler()


def _error(status: int, message: str, kind: str = "invalid_request_error") -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"message": message, "type": kind}})


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    return _error(
        400,
        "invalid request: send multipart form data with audio in field 'file' "
        "(optional fields: model, language, response_format, mix_english)",
    )


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "model": DEFAULT_PACK,
        "default_language": DEFAULT_PACK,
        "loaded": manager.loaded(),
        "packs": len(PACK_IDS),
        "max_loaded_models": MAX_LOADED_MODELS,
        "infer_threads": INFER_THREADS,
        "offline": OFFLINE,
        "dual_language": "fa-en",
        "dual_packs": ["fa", "en-fa"],
        "languages_endpoint": "/v1/languages",
    }


@app.get("/v1/models")
@app.get("/models")
def list_models() -> dict[str, Any]:
    loaded = set(manager.loaded())
    data: list[dict[str, Any]] = [
        {
            "id": "tinyasr",
            "object": "model",
            "owned_by": "tinyasr",
            "task": "automatic-speech-recognition",
            "languages": list(DEFAULT_PACK.split("-")),
            "default_pack": DEFAULT_PACK,
            "alias_of": DEFAULT_PACK,
            "loaded": DEFAULT_PACK in loaded,
        }
    ]
    data.append(
        {
            "id": "fa-en",
            "object": "model",
            "owned_by": "tinyasr",
            "task": "automatic-speech-recognition",
            "languages": ["fa", "en"],
            "synthetic": "dual-pack merge (fa + en-fa); request language=fa-en or model=fa-en",
            "loaded": {"fa", "en-fa"}.issubset(loaded),
        }
    )
    for pack_id, asset in CATALOG.items():
        data.append(
            {
                "id": pack_id,
                "object": "model",
                "owned_by": "tinyasr",
                "task": "automatic-speech-recognition",
                "languages": pack_id.split("-"),
                "format": asset.get("format"),
                "size": asset.get("size"),
                "default": pack_id == DEFAULT_PACK,
                "loaded": pack_id in loaded,
            }
        )
    return {"object": "list", "data": data}


@app.get("/v1/languages")
@app.get("/v1/models/languages")
@app.get("/languages")
def list_languages() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [_language_entry(pack_id) for pack_id in PACK_IDS],
        "total": len(PACK_IDS),
        "loaded": manager.loaded(),
        "max_loaded_models": MAX_LOADED_MODELS,
        "english_pack": "en-fa" if "en-fa" in CATALOG else _english_pack_for(""),
        "offline": OFFLINE,
    }


@app.get("/v1/languages/{pack_id}")
def get_language(pack_id: str) -> Any:
    key = (pack_id or "").strip()
    if key not in CATALOG:
        return _error(404, f"unknown language pack {pack_id!r}", "not_found")
    return _language_entry(key)


@app.post("/v1/languages/{pack_id}/download")
def download_language(pack_id: str) -> Any:
    key = (pack_id or "").strip()
    if key not in CATALOG:
        return _error(404, f"unknown language pack {pack_id!r}", "not_found")
    if OFFLINE:
        return _error(409, "server is in offline mode; downloads are disabled", "offline")
    if _pack_installed(key):
        return {
            "id": key,
            "status": "installed",
            "installed": True,
            "download": _download_state(key),
        }
    with _downloads_lock:
        current = _downloads.get(key)
        running = current is not None and current.get("status") == "downloading"
        if not running:
            _downloads[key] = {
                "status": "downloading",
                "received": 0,
                "total": int(CATALOG[key].get("size") or 0),
                "progress": 0.0,
                "error": None,
            }
            thread = threading.Thread(
                target=_download_pack_worker,
                args=(key,),
                name=f"tinyasr-download-{key}",
                daemon=True,
            )
            _download_threads[key] = thread
            thread.start()
    return JSONResponse(
        status_code=202,
        content={
            "id": key,
            "status": "downloading",
            "installed": False,
            "download": _download_state(key),
        },
    )


@app.post("/v1/audio/transcriptions")
@app.post("/audio/transcriptions")
async def transcribe(
    file: UploadFile | None = File(None),
    model: str = Form(""),
    language: str = Form(""),
    response_format: str = Form("json"),
    mix_english: str = Form(""),
    prompt: str | None = Form(None),
    temperature: str | None = Form(None),
    request: Request = None,  # type: ignore[assignment]
):
    headers = request.headers if request is not None else {}
    phase = "partial" if str(headers.get("x-orca-transcription-phase", "")).strip().lower() == "partial" else "final"
    session = str(headers.get("x-dictation-session", "") or "").strip()[:64]
    raw_seq = str(headers.get("x-dictation-seq", "") or "").strip()
    seq: int | None = None
    if raw_seq:
        try:
            seq = int(raw_seq)
        except ValueError:
            seq = None
    if phase == "partial" and session and seq is not None:
        if not tracker.accept_partial(session, seq):
            return {"text": "", "skipped": True}
    elif phase == "final" and session and seq is not None:
        tracker.accept_final(session, seq)
    if file is None:
        return _error(400, "missing file: send multipart form field 'file' with audio data")
    data = await file.read()
    if not data:
        return _error(400, "empty audio file")
    plan, plan_error = resolve_plan(model, language, mix_english or None)
    if plan is None:
        return _error(400, plan_error or "invalid language")
    use_dual = plan.get("mode") == "mixed"
    pack_id = plan.get("pack")
    restrict_language = plan.get("restriction")
    language_label = str(plan.get("language_label") or "")
    if (
        phase == "partial"
        and session
        and seq is not None
        and tracker.is_partial_stale(session, seq)
    ):
        return {"text": "", "skipped": True}

    suffix = os.path.splitext(file.filename or "audio.wav")[1].lower()
    if not (suffix.startswith(".") and suffix[1:].isalnum() and len(suffix) <= 10):
        suffix = ".wav"
    CAPTURE_TMP_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, path = tempfile.mkstemp(suffix=suffix, prefix="tinyasr-", dir=str(CAPTURE_TMP_DIR))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        started = time.time()
        dual_payload: dict[str, Any] | None = None
        def _infer() -> Any:
            if use_dual:
                return manager.transcribe_mixed(
                    path,
                    CAPTURE_TMP_DIR,
                    plan["base_pack"],
                    plan["base_language"],
                    plan.get("en_pack"),
                    plan.get("extra_languages", []),
                    plan.get("mix_english", True),
                )
            return manager.transcribe(pack_id, path, restrict_language)

        def _stale() -> bool:
            return bool(
                phase == "partial"
                and session
                and seq is not None
                and tracker.is_partial_stale(session, seq)
            )

        try:
            future = inference_scheduler.submit(
                _infer,
                priority=1 if phase == "partial" else 0,
                stale_check=_stale if phase == "partial" else None,
            )
            try:
                result = await asyncio.wrap_future(future, loop=asyncio.get_running_loop())
            except StaleRequest:
                sys.stderr.write(f"[tinyasr] skipped stale partial session={session} seq={seq}\n")
                sys.stderr.flush()
                return {"text": "", "skipped": True}
            if use_dual:
                dual_payload = result
                text = str(dual_payload.get("text", "") or "").strip()
            else:
                text = result
            if phase == "partial" and _stale():
                return {"text": "", "skipped": True}
        except ModelLoadError as exc:
            label = "dual" if use_dual else pack_id
            sys.stderr.write(f"[tinyasr] unavailable pack={label}: {exc}\n")
            sys.stderr.flush()
            return _error(503, str(exc), "model_unavailable")
        except Exception as exc:
            label = "dual" if use_dual else pack_id
            sys.stderr.write(f"[tinyasr] error pack={label}: {exc!r}\n")
            sys.stderr.flush()
            return _error(500, f"transcription failed: {exc}", "server_error")
        if use_dual and dual_payload is not None:
            passes = dual_payload.get("passes", {})
            packs_label = "+".join(dual_payload.get("packs", []))
            sys.stderr.write(
                f"[tinyasr] pack=dual packs={packs_label} lang={language_label} bytes={len(data)} "
                f"base={dual_payload.get('baseline')} "
                f"passes={passes.get('base_chars', passes.get('fa_chars'))}/{passes.get('english_words', passes.get('enfa_en_words'))} "
                f"replacements={len(dual_payload.get('replacements', []))} "
                f"gaps={len(dual_payload.get('gaps', []))} "
                f"warnings={len(dual_payload.get('warnings', []))} "
                f"-> {len(text)} chars in {time.time() - started:.2f}s\n"
            )
        else:
            sys.stderr.write(
                f"[tinyasr] pack={pack_id} lang={restrict_language or 'auto'} bytes={len(data)} "
                f"-> {len(text)} chars in {time.time() - started:.2f}s\n"
            )
        sys.stderr.flush()
        fmt = (response_format or "json").strip().lower()
        if fmt == "text":
            return PlainTextResponse(text)
        if use_dual and fmt == "verbose_json" and dual_payload is not None:
            words = dual_payload.get("words", [])
            duration = round(max((float(w.get("end", 0.0)) for w in words), default=0.0), 3)
            return {
                "task": "transcribe",
                "language": language_label or "mixed",
                "duration": duration,
                "text": text,
                "words": words,
                "packs": dual_payload.get("packs", []),
                "baseline": dual_payload.get("baseline"),
                "passes": dual_payload.get("passes", {}),
                "gaps": dual_payload.get("gaps", []),
                "replacements": dual_payload.get("replacements", []),
                "warnings": dual_payload.get("warnings", []),
                "elapsed_sec": dual_payload.get("elapsed_sec"),
            }
        return {"text": text}
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
        # PyAV audio frames/resamplers form reference cycles that keep FFmpeg
        # decoder thread pools alive until a collection runs; a long-lived
        # server would otherwise accumulate ~15 native threads per decode.
        gc.collect()


if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
