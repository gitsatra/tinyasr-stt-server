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
import io
import itertools
import json
import hashlib
import os
import re
import sys
import tempfile
import threading
import time
import urllib.request
import wave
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
PREFIX_CACHE_MAX_STREAMS = max(
    1, min(32, int(os.environ.get("TINYASR_PREFIX_CACHE_STREAMS", "4")))
)
PREFIX_CACHE_MAX_MB = max(
    1, min(1024, int(os.environ.get("TINYASR_PREFIX_CACHE_MB", "64")))
)
PREFIX_CACHE_MAX_BYTES = PREFIX_CACHE_MAX_MB * 1024 * 1024
PREFIX_SAFE_SUFFIX_SEC = 1.0
PREFIX_CONTEXT_SEC = 1.0
PREFIX_MIN_PREV_SEC = 3.0
SAMPLE_RATE = 16000
BYTES_PER_SECOND = SAMPLE_RATE * 2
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
PRELOAD_ENABLED = os.environ.get("TINYASR_PRELOAD", "1").strip().lower() not in {
    "0",
    "false",
    "off",
    "no",
}

# Uvicorn's default idle keep-alive timeout is 5 s. Dictation clients reuse an
# HTTP/1.1 connection after a pause or a slow shared-host request, so a 5 s
# close shows up as a broken pipe/reset on the next request.
KEEP_ALIVE_TIMEOUT_SEC = 75.0


def preload_pack_ids() -> list[str]:
    """Packs loaded at startup: default base pack plus its English merger pack."""
    raw = os.environ.get("TINYASR_PRELOAD_PACKS", "").strip()
    if raw:
        candidates = [item.strip() for item in raw.replace(";", ",").split(",") if item.strip()]
    else:
        base_pack = resolve_language(REQUESTED_DEFAULT) or DEFAULT_PACK
        candidates = [base_pack]
        en_pack = _english_pack_for(base_pack)
        if en_pack and en_pack != base_pack:
            candidates.append(en_pack)
    out: list[str] = []
    for pack_id in candidates:
        if pack_id in CATALOG and pack_id not in out:
            out.append(pack_id)
    return out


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

    def preload(self, pack_ids: list[str] | None = None) -> list[str]:
        """Load the requested packs eagerly; failures are logged, not fatal."""
        ids = list(preload_pack_ids() if pack_ids is None else pack_ids)
        ready: list[str] = []
        for pack_id in dict.fromkeys(ids):
            if pack_id not in CATALOG:
                sys.stderr.write(f"[tinyasr] preload skipped unknown pack={pack_id}\n")
                sys.stderr.flush()
                continue
            started = time.monotonic()
            try:
                with self._infer_lock:
                    self._get_locked(pack_id)
            except Exception as exc:  # noqa: BLE001 - keep server serving other packs
                sys.stderr.write(
                    f"[tinyasr] preload skipped pack={pack_id}: {exc!r}\n"
                )
                sys.stderr.flush()
                continue
            ready.append(pack_id)
            sys.stderr.write(
                f"[tinyasr] preload pack={pack_id} in {time.monotonic() - started:.2f}s\n"
            )
            sys.stderr.flush()
        return ready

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

    def transcribe_result(
        self, pack_id: str, path: str, language: str | None
    ) -> dict[str, Any]:
        """Transcribe one file and keep word timestamps for prefix reuse."""
        with self._infer_lock:
            model = self._get_locked(pack_id)
            languages = model.languages
            restrict: list[str] | None = None
            if language and language in languages:
                restrict = [language]
            result = model.transcribe(path, language=restrict)
            text = (getattr(result, "text", "") or "").strip()
            words: list[dict[str, Any]] = []
            for raw in getattr(result, "words", ()) or ():
                piece = getattr(raw, "text", None)
                if piece is None:
                    piece = getattr(raw, "word", "")
                words.append(
                    {
                        "word": str(piece or ""),
                        "start": round(float(getattr(raw, "start", 0.0) or 0.0), 3),
                        "end": round(float(getattr(raw, "end", 0.0) or 0.0), 3),
                        "join": bool(getattr(raw, "join", False)),
                        "source": "baseline",
                    }
                )
            return {"text": text, "words": words}

    def transcribe(self, pack_id: str, path: str, language: str | None) -> str:
        return self.transcribe_result(pack_id, path, language)["text"]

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


def _decode_pcm_wav(data: bytes) -> bytes | None:
    """Return 16 kHz mono s16le PCM for a PCM WAV upload, else None.

    Orca IDE and the dictation app both upload standard 44-byte-header PCM
    WAVs.  Decoding those in memory avoids touching the temp capture path for
    cache hits and lets the server compare streaming prefixes byte-for-byte.
    Other containers/rates fall back to the normal temp-file decode path.
    """
    if len(data) < 44:
        return None
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            if (
                wav.getnchannels() != 1
                or wav.getsampwidth() != 2
                or wav.getframerate() != SAMPLE_RATE
            ):
                return None
            frames = wav.getnframes()
            if frames <= 0:
                return None
            pcm = wav.readframes(frames)
    except (wave.Error, EOFError, OSError, ValueError):
        return None
    return pcm if len(pcm) >= 2 else None


def _pcm_wav_bytes(pcm: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    return buffer.getvalue()


def _write_temp_wav(pcm: bytes) -> str:
    fd, path = tempfile.mkstemp(
        suffix=".wav", prefix="tinyasr-tail-", dir=str(CAPTURE_TMP_DIR)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(_pcm_wav_bytes(pcm))
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def _word_key(word: dict[str, Any]) -> str:
    text = str(word.get("word", "") or "").strip().lower()
    return re.sub(r"[\W_]+", "", text, flags=re.UNICODE)


def _normalize_word(raw: Any, offset: float = 0.0, default_source: str = "baseline") -> dict[str, Any]:
    if isinstance(raw, dict):
        word = raw.get("word", raw.get("text", ""))
        start = float(raw.get("start", 0.0) or 0.0)
        end = float(raw.get("end", start) or start)
        join = bool(raw.get("join", False))
        source = str(raw.get("source") or default_source)
    else:
        word = getattr(raw, "text", None)
        if word is None:
            word = getattr(raw, "word", "")
        start = float(getattr(raw, "start", 0.0) or 0.0)
        end = float(getattr(raw, "end", start) or start)
        join = bool(getattr(raw, "join", False))
        source = str(getattr(raw, "source", None) or default_source)
    return {
        "word": str(word or ""),
        "start": round(start + offset, 3),
        "end": round(end + offset, 3),
        "join": join,
        "source": source,
    }


def _payload_words(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    raw = payload.get("words", None)
    if raw is None or not isinstance(raw, list):
        return None
    return [_normalize_word(item) for item in raw]


def _normalize_payload(payload: dict[str, Any], offset: float = 0.0) -> dict[str, Any]:
    out = dict(payload)
    raw_words = payload.get("words", None)
    out["words"] = (
        None
        if raw_words is None
        else [_normalize_word(item, offset=offset) for item in raw_words]
    )
    for key in ("gaps", "replacements"):
        items = payload.get(key)
        if not isinstance(items, list):
            continue
        shifted: list[Any] = []
        for item in items:
            if not isinstance(item, dict):
                shifted.append(item)
                continue
            entry = dict(item)
            for field in ("start", "end"):
                value = entry.get(field)
                if value is not None:
                    try:
                        entry[field] = round(float(value) + offset, 3)
                    except (TypeError, ValueError):
                        pass
            shifted.append(entry)
        out[key] = shifted
    out["text"] = str(payload.get("text", "") or "").strip()
    return out


def _words_text(words: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for index, word in enumerate(words):
        if index and not word.get("join"):
            parts.append(" ")
        parts.append(str(word.get("word", "") or ""))
    return re.sub(r"[ \t]+", " ", "".join(parts)).strip()


def _merge_incremental_payload(
    cached: dict[str, Any], tail: dict[str, Any], safe_time: float
) -> dict[str, Any]:
    """Merge cached prefix words with a shifted trailing transcription."""
    cached_words = _payload_words(cached) or []
    tail_words = _payload_words(tail) or []
    keep = [w for w in cached_words if float(w["end"]) <= safe_time + 1e-6]

    drop_until = -1
    if keep and tail_words:
        max_overlap = min(len(keep), len(tail_words), 6)
        for size in range(max_overlap, 0, -1):
            needle = [_word_key(w) for w in keep[-size:]]
            if any(not key for key in needle):
                continue
            candidates: list[tuple[float, int]] = []
            for start in range(0, len(tail_words) - size + 1):
                window = tail_words[start : start + size]
                if [_word_key(w) for w in window] != needle:
                    continue
                delta = abs(
                    float(window[-1]["start"]) - float(keep[-1]["start"])
                )
                if delta <= 2.0:
                    candidates.append((delta, start))
            if candidates:
                _, start = min(candidates)
                drop_until = start + size
                break

    if drop_until >= 0:
        tail_keep = tail_words[drop_until:]
    else:
        tail_keep = [
            w for w in tail_words if float(w["end"]) > safe_time + 1e-6
        ]
        if keep and tail_keep:
            last_key = _word_key(keep[-1])
            first_key = _word_key(tail_keep[0])
            if (
                last_key
                and last_key == first_key
                and float(tail_keep[0]["start"]) <= float(keep[-1]["end"]) + 0.35
            ):
                tail_keep = tail_keep[1:]

    merged_words = keep + tail_keep
    merged = dict(cached)
    merged["words"] = merged_words
    merged["text"] = _words_text(merged_words)

    passes = dict(cached.get("passes") or {})
    for key, value in (tail.get("passes") or {}).items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            passes[key] = passes.get(key, 0) + value
        else:
            passes[key] = value
    passes["incremental_chunks"] = int(passes.get("incremental_chunks", 1)) + 1
    merged["passes"] = passes

    for key in ("gaps", "replacements"):
        old_items = cached.get(key) or []
        new_items = tail.get(key) or []
        kept: list[Any] = []
        for item in old_items:
            if not isinstance(item, dict) or item.get("end") is None:
                kept.append(item)
            elif float(item["end"]) <= safe_time + 1e-6:
                kept.append(item)
        for item in new_items:
            if not isinstance(item, dict) or item.get("end") is None:
                kept.append(item)
            elif float(item["end"]) > safe_time + 1e-6:
                kept.append(item)
        merged[key] = kept

    warnings: list[str] = []
    for source in (cached.get("warnings") or [], tail.get("warnings") or []):
        for warning in source:
            if warning not in warnings:
                warnings.append(warning)
    merged["warnings"] = warnings
    merged["packs"] = list(
        dict.fromkeys(list(cached.get("packs") or []) + list(tail.get("packs") or []))
    )
    merged["baseline"] = tail.get("baseline") or cached.get("baseline")
    try:
        elapsed = float(cached.get("elapsed_sec") or 0.0) + float(
            tail.get("elapsed_sec") or 0.0
        )
        merged["elapsed_sec"] = round(elapsed, 3)
    except (TypeError, ValueError):
        pass
    return merged


class PrefixCacheEntry:
    __slots__ = ("id", "pcm", "config_key", "payload", "duration", "size")

    def __init__(
        self,
        entry_id: int,
        pcm: bytes,
        config_key: str,
        payload: dict[str, Any],
        size: int,
    ) -> None:
        self.id = entry_id
        self.pcm = pcm
        self.config_key = config_key
        self.payload = payload
        self.duration = len(pcm) / BYTES_PER_SECOND
        self.size = size


class PrefixTranscriptCache:
    """Bounded in-memory LRU of recent decoded audio prefixes and transcripts."""

    def __init__(
        self,
        max_streams: int | None = None,
        max_bytes: int | None = None,
    ) -> None:
        self._max_streams = max(
            1, int(max_streams if max_streams is not None else PREFIX_CACHE_MAX_STREAMS)
        )
        self._max_bytes = max(
            1, int(max_bytes if max_bytes is not None else PREFIX_CACHE_MAX_BYTES)
        )
        self._lock = threading.RLock()
        self._entries: OrderedDict[int, PrefixCacheEntry] = OrderedDict()
        self._next_id = itertools.count(1)
        self._bytes = 0
        self._hits = 0
        self._incremental = 0

    @staticmethod
    def _payload_size(pcm: bytes, payload: dict[str, Any]) -> int:
        text = str(payload.get("text", "") or "")
        words = payload.get("words")
        word_count = len(words) if isinstance(words, list) else 0
        return len(pcm) + len(text.encode("utf-8")) + word_count * 96 + 256

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0
            self._hits = 0
            self._incremental = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._entries),
                "bytes": self._bytes,
                "max_bytes": self._max_bytes,
                "max_streams": self._max_streams,
                "hits": self._hits,
                "incremental": self._incremental,
            }

    def find(
        self, pcm: bytes, config_key: str
    ) -> tuple[PrefixCacheEntry | None, bool]:
        with self._lock:
            best: PrefixCacheEntry | None = None
            exact = False
            for entry in reversed(self._entries.values()):
                if entry.config_key != config_key:
                    continue
                if len(entry.pcm) > len(pcm) or not pcm.startswith(entry.pcm):
                    continue
                if best is None or len(entry.pcm) > len(best.pcm):
                    best = entry
                    exact = len(entry.pcm) == len(pcm)
                    if exact:
                        break
            if best is not None:
                self._entries.move_to_end(best.id)
                if exact:
                    self._hits += 1
            return best, exact

    def store(
        self,
        pcm: bytes,
        config_key: str,
        payload: dict[str, Any],
        *,
        replace_id: int | None = None,
    ) -> PrefixCacheEntry | None:
        size = self._payload_size(pcm, payload)
        if size > self._max_bytes:
            return None
        with self._lock:
            if replace_id is not None and replace_id in self._entries:
                removed = self._entries.pop(replace_id)
                self._bytes -= removed.size
                self._incremental += 1
            entry = PrefixCacheEntry(
                next(self._next_id), pcm, config_key, payload, size
            )
            self._entries[entry.id] = entry
            self._bytes += size
            while self._entries and (
                len(self._entries) > self._max_streams
                or self._bytes > self._max_bytes
            ):
                _old_id, old = self._entries.popitem(last=False)
                self._bytes -= old.size
                if old is entry:
                    return None
            return entry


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


class _PendingGrowingRequest:
    __slots__ = ("client", "config_key", "pcm", "is_final", "stale")

    def __init__(
        self, client: str, config_key: str, pcm: bytes, is_final: bool
    ) -> None:
        self.client = client
        self.config_key = config_key
        self.pcm = pcm
        self.is_final = is_final
        self.stale = False


class GrowingRequestTracker:
    """Latest-wins bookkeeping for headerless growing-buffer requests.

    Orca's own microphone sends the whole accumulated WAV every preview.  A
    newer request whose PCM extends (or repeats) an older pending partial from
    the same client/config supersedes the older request.  Dictation sessions
    use explicit X-Dictation-Session/Seq headers and never enter this tracker.
    Final requests are never cancelled by partials or by other finals so their
    callers always get a real result.
    """

    def __init__(self, max_active: int = 64) -> None:
        self._lock = threading.Lock()
        self._records: OrderedDict[int, _PendingGrowingRequest] = OrderedDict()
        self._next_id = itertools.count(1)
        self._max_active = max(1, max_active)

    def register(
        self,
        client: str,
        config_key: str,
        pcm: bytes,
        *,
        is_final: bool,
    ) -> int:
        token = next(self._next_id)
        stale_new = False
        with self._lock:
            for old in self._records.values():
                if old.client != client or old.config_key != config_key:
                    continue
                if old.is_final:
                    # An out-of-order partial whose audio is already fully
                    # covered by a longer final must not run. A longer partial
                    # after a final may be a new utterance and is kept.
                    if (
                        not is_final
                        and len(old.pcm) >= len(pcm)
                        and old.pcm.startswith(pcm)
                    ):
                        stale_new = True
                    continue
                if len(old.pcm) > len(pcm) or not pcm.startswith(old.pcm):
                    continue
                old.stale = True
            record = _PendingGrowingRequest(client, config_key, pcm, is_final)
            record.stale = stale_new
            self._records[token] = record
            if len(self._records) > self._max_active:
                for old_token, old in list(self._records.items()):
                    if old_token == token:
                        continue
                    old.stale = True
                    break
        return token

    def is_stale(self, token: int) -> bool:
        with self._lock:
            record = self._records.get(token)
            return bool(record is not None and record.stale)

    def finish(self, token: int) -> None:
        with self._lock:
            self._records.pop(token, None)

    def active_count(self) -> int:
        with self._lock:
            return len(self._records)

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


def _cache_config_key(plan: dict[str, Any], language_label: str) -> str:
    return json.dumps(
        {"plan": plan, "language_label": language_label},
        sort_keys=True,
        default=str,
    )


def _format_transcription_response(
    payload: dict[str, Any],
    response_format: str | None,
    use_dual: bool,
    language_label: str,
) -> Any:
    text = str(payload.get("text", "") or "").strip()
    fmt = (response_format or "json").strip().lower()
    if fmt == "text":
        return PlainTextResponse(text)
    if use_dual and fmt == "verbose_json":
        words = payload.get("words", [])
        duration = round(
            max((float(w.get("end", 0.0)) for w in words), default=0.0), 3
        )
        return {
            "task": "transcribe",
            "language": language_label or "mixed",
            "duration": duration,
            "text": text,
            "words": words,
            "packs": payload.get("packs", []),
            "baseline": payload.get("baseline"),
            "passes": payload.get("passes", {}),
            "gaps": payload.get("gaps", []),
            "replacements": payload.get("replacements", []),
            "warnings": payload.get("warnings", []),
            "elapsed_sec": payload.get("elapsed_sec"),
        }
    return {"text": text}


tracker = TranscriptTracker()
growing_tracker = GrowingRequestTracker()
inference_scheduler = InferenceScheduler()
prefix_cache = PrefixTranscriptCache()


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
    growing_token: int | None = None
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        started = time.time()
        dual_payload: dict[str, Any] | None = None
        cache_key = _cache_config_key(plan, language_label)
        decoded_pcm = _decode_pcm_wav(data)
        # Dictation chunk requests (session/seq headers) carry one-off audio;
        # keep the bounded prefix cache dedicated to growing-buffer clients.
        use_prefix_cache = decoded_pcm is not None and not session and not raw_seq
        if decoded_pcm is not None and not session and not raw_seq:
            client = getattr(request, "client", None) if request is not None else None
            client_host = str(getattr(client, "host", "") or "")
            growing_token = growing_tracker.register(
                client_host,
                cache_key,
                decoded_pcm,
                is_final=(phase == "final"),
            )
            if growing_tracker.is_stale(growing_token):
                sys.stderr.write(
                    f"[tinyasr] skipped stale growing request bytes={len(data)}\n"
                )
                sys.stderr.flush()
                return {"text": "", "skipped": True}
        cache_meta: dict[str, Any] = {"mode": "miss"}

        def _infer_raw(infer_path: str) -> dict[str, Any]:
            if use_dual:
                return manager.transcribe_mixed(
                    infer_path,
                    CAPTURE_TMP_DIR,
                    plan["base_pack"],
                    plan["base_language"],
                    plan.get("en_pack"),
                    plan.get("extra_languages", []),
                    plan.get("mix_english", True),
                )
            if hasattr(manager, "transcribe_result"):
                raw = manager.transcribe_result(pack_id, infer_path, restrict_language)
                return raw if isinstance(raw, dict) else {"text": str(raw), "words": None}
            return {
                "text": manager.transcribe(pack_id, infer_path, restrict_language),
                "words": None,
            }

        def _infer() -> dict[str, Any]:
            request_started = time.time()
            if use_prefix_cache:
                entry, exact = prefix_cache.find(decoded_pcm, cache_key)
                if exact and entry is not None:
                    cache_meta.clear()
                    cache_meta.update(
                        {"mode": "hit", "elapsed": time.time() - request_started}
                    )
                    return entry.payload
                if entry is not None and len(decoded_pcm) > len(entry.pcm):
                    prev_duration = len(entry.pcm) / BYTES_PER_SECOND
                    safe_time = prev_duration - PREFIX_SAFE_SUFFIX_SEC
                    cached_words = _payload_words(entry.payload)
                    if (
                        cached_words is not None
                        and prev_duration >= PREFIX_MIN_PREV_SEC
                        and safe_time >= 0.25
                    ):
                        tail_start_sec = max(0.0, safe_time - PREFIX_CONTEXT_SEC)
                        start_byte = int(round(tail_start_sec * BYTES_PER_SECOND))
                        if 0 <= start_byte < len(decoded_pcm):
                            actual_tail_start = start_byte / BYTES_PER_SECOND
                            tail_path: str | None = None
                            try:
                                tail_path = _write_temp_wav(decoded_pcm[start_byte:])
                                tail_raw = _infer_raw(tail_path)
                                tail_payload = _normalize_payload(
                                    tail_raw, offset=actual_tail_start
                                )
                                if _payload_words(tail_payload) is not None:
                                    merged = _merge_incremental_payload(
                                        entry.payload, tail_payload, safe_time
                                    )
                                    prefix_cache.store(
                                        decoded_pcm,
                                        cache_key,
                                        merged,
                                        replace_id=entry.id,
                                    )
                                    cache_meta.clear()
                                    cache_meta.update(
                                        {
                                            "mode": "incremental",
                                            "tail_start": actual_tail_start,
                                            "safe_time": safe_time,
                                            "elapsed": time.time() - request_started,
                                        }
                                    )
                                    return merged
                            except ModelLoadError:
                                raise
                            except Exception as exc:  # noqa: BLE001 - fall back to full
                                sys.stderr.write(
                                    f"[tinyasr] incremental fallback bytes={len(data)}: {exc!r}\n"
                                )
                                sys.stderr.flush()
                            finally:
                                if tail_path is not None:
                                    try:
                                        os.unlink(tail_path)
                                    except OSError:
                                        pass
            raw = _infer_raw(path)
            payload = _normalize_payload(raw)
            if use_prefix_cache:
                prefix_cache.store(decoded_pcm, cache_key, payload)
            cache_meta.clear()
            cache_meta.update(
                {"mode": "miss", "elapsed": time.time() - request_started}
            )
            return payload

        def _log_result(
            payload: dict[str, Any],
            text: str,
            elapsed: float,
            meta: dict[str, Any],
        ) -> None:
            mode = str(meta.get("mode", "miss"))
            cache_info = f" cache={mode}"
            if "tail_start" in meta:
                cache_info += f" tail_start={float(meta['tail_start']):.2f}"
            if use_dual:
                passes = payload.get("passes", {})
                packs_label = "+".join(payload.get("packs", []))
                sys.stderr.write(
                    f"[tinyasr] pack=dual packs={packs_label} lang={language_label} "
                    f"bytes={len(data)}{cache_info} base={payload.get('baseline')} "
                    f"passes={passes.get('base_chars', passes.get('fa_chars'))}/{passes.get('english_words', passes.get('enfa_en_words'))} "
                    f"replacements={len(payload.get('replacements', []))} "
                    f"gaps={len(payload.get('gaps', []))} "
                    f"warnings={len(payload.get('warnings', []))} "
                    f"-> {len(text)} chars in {elapsed:.2f}s\n"
                )
            else:
                sys.stderr.write(
                    f"[tinyasr] pack={pack_id} lang={restrict_language or 'auto'} "
                    f"bytes={len(data)}{cache_info} -> {len(text)} chars in {elapsed:.2f}s\n"
                )
            sys.stderr.flush()

        if use_prefix_cache:
            hit_entry, hit_exact = prefix_cache.find(decoded_pcm, cache_key)
            if hit_exact and hit_entry is not None:
                cache_meta.clear()
                cache_meta.update({"mode": "hit", "elapsed": 0.0})
                payload = hit_entry.payload
                text = str(payload.get("text", "") or "").strip()
                _log_result(payload, text, time.time() - started, cache_meta)
                return _format_transcription_response(
                    payload, response_format, use_dual, language_label
                )

        def _stale() -> bool:
            if growing_token is not None and growing_tracker.is_stale(growing_token):
                return True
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
                stale_check=(
                    _stale
                    if (phase == "partial" or growing_token is not None)
                    else None
                ),
            )
            try:
                payload = await asyncio.wrap_future(
                    future, loop=asyncio.get_running_loop()
                )
            except StaleRequest:
                if growing_token is not None and growing_tracker.is_stale(growing_token):
                    sys.stderr.write(
                        f"[tinyasr] skipped stale growing request bytes={len(data)}\n"
                    )
                else:
                    sys.stderr.write(
                        f"[tinyasr] skipped stale partial session={session} seq={seq}\n"
                    )
                sys.stderr.flush()
                return {"text": "", "skipped": True}
            if growing_token is not None and growing_tracker.is_stale(growing_token):
                sys.stderr.write(
                    f"[tinyasr] skipped stale growing result bytes={len(data)} "
                    f"cache={cache_meta.get('mode')}\n"
                )
                sys.stderr.flush()
                return {"text": "", "skipped": True}
            dual_payload = payload if use_dual else None
            text = str(payload.get("text", "") or "").strip()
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
        _log_result(payload, text, time.time() - started, cache_meta)
        return _format_transcription_response(
            payload, response_format, use_dual, language_label
        )
    finally:
        if growing_token is not None:
            growing_tracker.finish(growing_token)
        try:
            os.unlink(path)
        except OSError:
            pass
        # PyAV audio frames/resamplers form reference cycles that keep FFmpeg
        # decoder thread pools alive until a collection runs; a long-lived
        # server would otherwise accumulate ~15 native threads per decode.
        gc.collect()


if __name__ == "__main__":
    if PRELOAD_ENABLED:
        _preload_started = time.monotonic()
        _preload_ready = manager.preload()
        sys.stderr.write(
            f"[tinyasr] preload complete packs={','.join(_preload_ready)} "
            f"in {time.monotonic() - _preload_started:.2f}s\n"
        )
        sys.stderr.flush()
    uvicorn.run(
        app,
        host=HOST,
        port=PORT,
        log_level="warning",
        timeout_keep_alive=KEEP_ALIVE_TIMEOUT_SEC,
    )
