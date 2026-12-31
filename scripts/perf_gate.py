#!/usr/bin/env python3
"""REQ-25: isolated performance + accuracy gate for TinyASR dictation/Orca.

Starts its own TinyASR server on a free loopback port (never the live 18765
service), sends synthetic owner-free WAVs over loopback, and checks the
latency budgets plus golden transcripts. Uses only the standard library and
the TinyASR virtualenv Python that owns the server dependencies and models.

Examples:
    <tinyasr-venv>/bin/python scripts/perf_gate.py
    <tinyasr-venv>/bin/python scripts/perf_gate.py --require-models
    <tinyasr-venv>/bin/python scripts/perf_gate.py --models-dir "$HOME/.local/share/tinyasr/models"

Exit codes: 0 = pass (or clean SKIP when models are absent and
``--require-models`` is not given), 1 = latency/accuracy gate failure,
2 = setup/runtime error (including missing models with ``--require-models``).
"""
from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
LIVE_PORT = 18765
MODEL_FILES = ("fa.tzf.gz", "en-fa.tzf.gz", "silero_vad.onnx.gz")

# User-visible budgets. Measured on the optimized native-PCM path, these leave
# room for shared-host noise while catching full-decode/crop regressions.
THRESHOLDS = {
    "startup_ready_sec": 6.0,
    "cold_startup_ready_sec": 6.0,
    "first_2s_chunk_sec": 0.80,
    "2s_chunk_median_sec": 0.18,
    "2s_chunk_p95_sec": 0.35,
    "cold_10s_mixed_first_sec": 4.00,
    "preloaded_10s_mixed_sec": 1.00,
    "mixed_10s_best_sec": 1.00,
    "pure_10s_best_sec": 0.90,
    "mixed_20s_best_sec": 1.05,
    "pure_20s_best_sec": 1.05,
    "mixed_30s_best_sec": 2.10,
    "pure_30s_best_sec": 2.10,
    "mixed_60s_best_sec": 3.60,
    "pure_60s_best_sec": 3.40,
    "concurrent_pair_10s_max_sec": 2.80,
    "end_rss_mb": 900.0,
    "end_threads": 32,
}

GOLDEN = {
    "perf_fa.wav": "سلام آقای سومی تو نه، امروز نه ماهی دو مرد",
    "perf_en.wav": "Version 4.1 is ready in 2026.",
    "perf_mixed.wav": "امروز پارک رفتم Version 4.1 is rented توenty picks.",
}
SPEECH_GAP = b"\x00\x00" * int(0.12 * 16_000)
# VAD/model start boundaries can drop the first fraction of an arbitrary slice;
# a short digital-silence guard keeps synthetic slices deterministic.
LEAD_SILENCE = b"\x00\x00" * int(0.30 * 16_000)


class GateError(RuntimeError):
    pass


def _percentile(values, q):
    vals = sorted(float(v) for v in values)
    if not vals:
        raise ValueError("percentile of empty values")
    if len(vals) == 1:
        return vals[0]
    pos = (len(vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return vals[lo]
    return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)


def pick_free_port() -> int:
    for _ in range(20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        if port != LIVE_PORT:
            return port
    raise GateError("could not allocate a non-live loopback port")


def _missing_models(models_dir: Path) -> list[str]:
    return [name for name in MODEL_FILES if not (models_dir / name).is_file()]


def _resolve_models_dir(explicit: str | None) -> Path:
    raw = explicit or os.environ.get("TINYASR_MODELS_DIR")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".local" / "share" / "tinyasr" / "models"


def _read_pcm(path: Path) -> bytes:
    with wave.open(str(path), "rb") as handle:
        if (
            handle.getnchannels() != 1
            or handle.getsampwidth() != 2
            or handle.getframerate() != 16_000
        ):
            raise GateError(f"{path} is not 16 kHz mono signed-16-bit PCM")
        return handle.readframes(handle.getnframes())


def _wav_bytes(pcm: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16_000)
        handle.writeframes(pcm)
    return buffer.getvalue()


def _cycle_pcm(clips: list[bytes], seconds: float, offset_sec: float = 0.0) -> bytes:
    """Build a deterministic long PCM stream in memory from short fixtures."""
    target = int(round(seconds * 16_000)) * 2
    cycle = b"".join(clip + SPEECH_GAP for clip in clips)
    offset = int(round(offset_sec * 32_000))
    offset -= offset % 2
    start = offset % len(cycle)
    end = start + target
    repeats = (end // len(cycle)) + 2
    data = cycle * repeats
    return data[start:end]


def _fixture_stream_pcm(
    clip: bytes,
    seconds: float,
    *,
    lead_silence: bool = True,
    extra_sec: float = 0.0,
) -> bytes:
    """Repeat one committed fixture continuously with an optional silence guard."""
    prefix = LEAD_SILENCE if lead_silence else b""
    target = int(round((seconds + extra_sec) * 16_000)) * 2
    body_len = max(0, target - len(prefix))
    cycle = clip + SPEECH_GAP
    repeats = (body_len // len(cycle)) + 2
    body = (cycle * repeats)[:body_len]
    pcm = prefix + body
    if len(pcm) < target:
        pcm += b"\x00\x00" * ((target - len(pcm)) // 2)
    return pcm[:target]


def _encode_multipart(fields: list[tuple[str, str]], wav: bytes) -> tuple[str, bytes]:
    boundary = "----tinyasr-perf-gate-" + uuid.uuid4().hex
    chunks = []
    for name, value in fields:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    chunks.append(
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="dictation.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8")
        + wav
        + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return boundary, b"".join(chunks)


def _get_json(url: str, timeout: float = 2.0):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _post_audio(
    base_url: str,
    wav: bytes,
    fields: list[tuple[str, str]],
    headers: dict[str, str] | None = None,
    timeout: float = 120.0,
):
    boundary, body = _encode_multipart(fields, wav)
    request_headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(len(body)),
    }
    request_headers.update(headers or {})
    request = urllib.request.Request(
        base_url + "/v1/audio/transcriptions",
        data=body,
        headers=request_headers,
        method="POST",
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:600]
        raise GateError(f"HTTP {exc.code} from {request.full_url}: {detail}") from exc
    elapsed = time.perf_counter() - started
    try:
        payload = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise GateError(f"non-JSON response: {raw[:300]!r}") from exc
    return elapsed, payload


def _proc_stats(pid: int) -> dict[str, float]:
    status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    rss_kb = None
    threads = None
    for line in status.splitlines():
        if line.startswith("VmRSS:"):
            rss_kb = int(line.split()[1])
        elif line.startswith("Threads:"):
            threads = int(line.split()[1])
    return {
        "rss_mb": round((rss_kb or 0) / 1024.0, 1),
        "threads": int(threads or 0),
    }


def _start_isolated_server(
    models_dir: Path, port: int, workdir: Path, *, preload: bool = True
) -> tuple[subprocess.Popen, Path, float, dict]:
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("TINYASR_"):
            env.pop(key, None)
    env.update(
        {
            "TINYASR_HOST": "127.0.0.1",
            "TINYASR_PORT": str(port),
            "TINYASR_MODELS_DIR": str(models_dir),
            "TINYASR_CACHE_DIR": str(workdir / "cache"),
            "TINYASR_TMP_DIR": str(workdir / "tmp"),
            "TINYASR_OFFLINE": "1",
            "TINYASR_PRELOAD": "1" if preload else "0",
            "TINYASR_PRELOAD_PACKS": "",
            "TINYASR_THREADS": "4",
            "TINYASR_MAX_LOADED_MODELS": "2",
            "TINYASR_DEFAULT_LANGUAGE": "fa",
            "PYTHONUNBUFFERED": "1",
        }
    )
    (workdir / "tmp").mkdir(parents=True, exist_ok=True, mode=0o700)
    log_path = workdir / "server.log"
    log_file = log_path.open("wb")
    started = time.perf_counter()
    proc = subprocess.Popen(
        [sys.executable, "-u", str(ROOT / "server.py")],
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    log_file.close()
    base_url = f"http://127.0.0.1:{port}"
    deadline = started + 30.0
    health = None
    last_error = ""
    while time.perf_counter() < deadline:
        if proc.poll() is not None:
            break
        try:
            health = _get_json(base_url + "/health", timeout=1.0)
            loaded = set(health.get("loaded") or [])
            if (
                health.get("status") == "ok"
                and (not preload or {"fa", "en-fa"}.issubset(loaded))
                and health.get("infer_threads") == 4
            ):
                ready = time.perf_counter() - started
                return proc, log_path, ready, health
        except (OSError, ValueError, urllib.error.URLError) as exc:
            last_error = str(exc)
        time.sleep(0.05)
    tail = ""
    try:
        tail = log_path.read_text(encoding="utf-8", errors="replace")[-2500:]
    except OSError:
        pass
    _stop_process(proc)
    raise GateError(
        f"isolated server did not become ready on {base_url} "
        f"(exit={proc.poll()}, last_error={last_error!r})\n{tail}"
    )


def _stop_process(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass
        except OSError:
            pass


def _check(checks: list, name: str, ok: bool, detail: str) -> None:
    checks.append({"name": name, "ok": bool(ok), "detail": detail})
    status = "PASS" if ok else "FAIL"
    print(f"  [{status}] {name}: {detail}")


def run_gate(args) -> int:
    if args.models_dir:
        models_dir = Path(args.models_dir).expanduser()
    else:
        models_dir = _resolve_models_dir(None)
    missing = _missing_models(models_dir)
    if missing:
        message = f"models missing in {models_dir}: {', '.join(missing)}"
        if args.require_models:
            print(f"ERROR: {message}", file=sys.stderr)
            return 2
        print(f"SKIP: {message}; pass --require-models to require this gate.")
        return 0

    fixture_pcm = {}
    for name in GOLDEN:
        path = FIXTURES / name
        if not path.is_file():
            print(f"ERROR: missing committed fixture {path}", file=sys.stderr)
            return 2
        fixture_pcm[name] = _read_pcm(path)

    port = pick_free_port()
    if port == LIVE_PORT:
        raise GateError("refusing to use live port")
    workdir = Path(tempfile.mkdtemp(prefix="tinyasr-perf-gate-"))
    os.chmod(workdir, 0o700)
    proc = None
    cold_proc = None
    cold_workdir = None
    checks: list[dict] = []
    try:
        print(
            f"TinyASR perf gate: isolated loopback http://127.0.0.1:{port} "
            f"(live {LIVE_PORT} untouched), models={models_dir}"
        )
        proc, log_path, ready_sec, health = _start_isolated_server(
            models_dir, port, workdir
        )
        base_url = f"http://127.0.0.1:{port}"
        loaded = sorted(health.get("loaded") or [])
        _check(
            checks,
            "startup_ready",
            ready_sec <= THRESHOLDS["startup_ready_sec"],
            f"ready={ready_sec:.3f}s limit={THRESHOLDS['startup_ready_sec']}s",
        )
        _check(
            checks,
            "health_preload",
            {"fa", "en-fa"}.issubset(set(loaded))
            and health.get("infer_threads") == 4
            and health.get("offline") is True,
            f"loaded={','.join(loaded)} threads={health.get('infer_threads')} "
            f"offline={health.get('offline')} packs={health.get('packs')}",
        )

        fa = fixture_pcm["perf_fa.wav"]
        en = fixture_pcm["perf_en.wav"]
        mixed = fixture_pcm["perf_mixed.wav"]

        # Accuracy runs first on the committed fixtures so prefix-cache state
        # from long latency streams cannot affect the golden transcripts.
        accuracy_rows = []
        accuracy_ok = True
        for name, expected in GOLDEN.items():
            wav = _wav_bytes(fixture_pcm[name])
            _elapsed, payload = _post_audio(
                base_url,
                wav,
                [
                    ("model", "tinyasr"),
                    ("language", "fa"),
                    ("response_format", "verbose_json"),
                ],
            )
            text = payload.get("text", "")
            gaps = payload.get("gaps") or []
            warnings = payload.get("warnings") or []
            good = (
                text == expected
                and not warnings
                and (len(gaps) >= 4 if name == "perf_mixed.wav" else not gaps)
            )
            if not good:
                accuracy_ok = False
                accuracy_rows.append(
                    f"{name}: got={text!r} expected={expected!r} "
                    f"gaps={len(gaps)} warnings={warnings}"
                )
            else:
                accuracy_rows.append(f"{name}=ok")
        _check(checks, "accuracy_golden", accuracy_ok, "; ".join(accuracy_rows))

        run_id = uuid.uuid4().hex[:8]

        def partial_chunk(wav_pcm: bytes, index: int, label: str):
            fields = [
                ("model", "tinyasr"),
                ("language", "fa"),
                ("mix_english", "1"),
                ("response_format", "verbose_json"),
            ]
            headers = {
                "X-Orca-Transcription-Phase": "partial",
                "X-Dictation-Session": f"perf-gate-{run_id}-{label}-{index}",
                "X-Dictation-Seq": "1",
            }
            elapsed, _payload = _post_audio(
                base_url, _wav_bytes(wav_pcm), fields, headers=headers
            )
            return elapsed

        stream = _cycle_pcm([fa, en, mixed, fa], 25.0, 0.0)
        chunk_bytes = int(2.0 * 16_000) * 2
        first_start = int(0.25 * 32_000)
        first_elapsed = partial_chunk(
            stream[first_start : first_start + chunk_bytes], 0, "first"
        )
        _check(
            checks,
            "first_2s_chunk",
            first_elapsed <= THRESHOLDS["first_2s_chunk_sec"],
            f"wall={first_elapsed:.3f}s limit={THRESHOLDS['first_2s_chunk_sec']}s",
        )
        # Warm code paths once, then measure 8 fresh session chunks at
        # distinct offsets (never served from a partial-response cache).
        partial_chunk(stream[int(0.8 * 32_000) : int(0.8 * 32_000) + chunk_bytes], 99, "warm")
        chunk_times = []
        for index in range(8):
            start = int((0.45 + index * 1.7) * 32_000)
            start = min(start, len(stream) - chunk_bytes)
            chunk_times.append(partial_chunk(stream[start : start + chunk_bytes], index, "chunk"))
        chunk_median = _percentile(chunk_times, 0.5)
        chunk_p95 = _percentile(chunk_times, 0.95)
        _check(
            checks,
            "2s_chunk_median",
            chunk_median <= THRESHOLDS["2s_chunk_median_sec"],
            f"n=8 median={chunk_median:.4f}s p95={chunk_p95:.4f}s "
            f"min={min(chunk_times):.4f}s max={max(chunk_times):.4f}s "
            f"limit={THRESHOLDS['2s_chunk_median_sec']}s",
        )
        _check(
            checks,
            "2s_chunk_p95",
            chunk_p95 <= THRESHOLDS["2s_chunk_p95_sec"],
            f"p95={chunk_p95:.4f}s limit={THRESHOLDS['2s_chunk_p95_sec']}s",
        )

        def one_shot(wav_pcm: bytes, session: str | None = None):
            fields = [
                ("model", "tinyasr"),
                ("language", "fa"),
                ("response_format", "verbose_json"),
            ]
            headers = {"X-Dictation-Session": session} if session else None
            return _post_audio(base_url, _wav_bytes(wav_pcm), fields, headers=headers)

        def measure_scenario(
            label,
            clips,
            seconds,
            offsets,
            *,
            expected_latin,
            expected_persian,
            lead_silence=False,
            unique_session=False,
        ):
            rows = []
            for offset in offsets:
                pcm = _cycle_pcm(clips, seconds, offset)
                if lead_silence:
                    pcm = LEAD_SILENCE + pcm
                session = (
                    f"perf-gate-{label}-{uuid.uuid4().hex[:8]}"
                    if unique_session
                    else None
                )
                elapsed, payload = one_shot(pcm, session)
                text = payload.get("text", "")
                latin = len(re.findall(r"[A-Za-z]", text))
                persian = len(re.findall(r"[\u0600-\u06ff]", text))
                rows.append(
                    {
                        "offset": offset,
                        "wall": elapsed,
                        "text_len": len(text),
                        "latin": latin,
                        "persian": persian,
                        "gaps": len(payload.get("gaps") or []),
                        "warnings": payload.get("warnings") or [],
                    }
                )
            times = [row["wall"] for row in rows]
            best = min(times)
            median = _percentile(times, 0.5)
            return {
                "label": label,
                "best": best,
                "median": median,
                "times": times,
                "ok_text": all(
                    row["text_len"] > 0
                    and row["latin"] >= expected_latin
                    and row["persian"] >= expected_persian
                    and not row["warnings"]
                    for row in rows
                ),
                "rows": rows,
            }

        def measure_fixture_stream(
            label,
            clip,
            seconds,
            extras,
            *,
            expected_latin,
            expected_persian,
        ):
            rows = []
            for extra in extras:
                pcm = _fixture_stream_pcm(clip, seconds, extra_sec=extra)
                session = f"perf-gate-{label}-{uuid.uuid4().hex[:8]}"
                elapsed, payload = one_shot(pcm, session)
                text = payload.get("text", "")
                latin = len(re.findall(r"[A-Za-z]", text))
                persian = len(re.findall(r"[\u0600-\u06ff]", text))
                rows.append(
                    {
                        "offset": extra,
                        "wall": elapsed,
                        "text_len": len(text),
                        "latin": latin,
                        "persian": persian,
                        "gaps": len(payload.get("gaps") or []),
                        "warnings": payload.get("warnings") or [],
                    }
                )
            times = [row["wall"] for row in rows]
            return {
                "label": label,
                "best": min(times),
                "median": _percentile(times, 0.5),
                "times": times,
                "ok_text": all(
                    row["text_len"] > 0
                    and row["latin"] >= expected_latin
                    and row["persian"] >= expected_persian
                    and not row["warnings"]
                    for row in rows
                ),
                "rows": rows,
            }

        mixed_10 = measure_fixture_stream(
            "mixed_10s",
            mixed,
            10.0,
            (0.0, 0.0, 0.0),
            expected_latin=3,
            expected_persian=10,
        )
        pure_10 = measure_scenario(
            "pure_10s",
            [fa],
            10.0,
            (0.05, 0.25, 0.45),
            expected_latin=0,
            expected_persian=20,
            lead_silence=True,
            unique_session=True,
        )
        mixed_20 = measure_scenario(
            "mixed_20s",
            [fa, fa, fa, en],
            20.0,
            (0.05, 0.55, 1.05),
            expected_latin=3,
            expected_persian=10,
        )
        pure_20 = measure_scenario(
            "pure_20s",
            [fa],
            20.0,
            (0.15, 0.65, 1.15),
            expected_latin=0,
            expected_persian=20,
        )
        mixed_30 = measure_scenario(
            "mixed_30s",
            [fa, fa, fa, en],
            30.0,
            (0.25, 0.25, 0.25),
            expected_latin=3,
            expected_persian=10,
            unique_session=True,
        )
        pure_30 = measure_scenario(
            "pure_30s",
            [fa],
            30.0,
            (0.35, 0.85, 1.35),
            expected_latin=0,
            expected_persian=20,
            lead_silence=True,
            unique_session=True,
        )
        mixed_60 = measure_scenario(
            "mixed_60s",
            [fa, fa, fa, en],
            60.0,
            (0.25, 0.75, 1.25),
            expected_latin=3,
            expected_persian=10,
        )
        pure_60 = measure_scenario(
            "pure_60s",
            [fa],
            60.0,
            (0.35, 0.85, 1.35),
            expected_latin=0,
            expected_persian=20,
        )
        for result, threshold_key in (
            (mixed_10, "mixed_10s_best_sec"),
            (pure_10, "pure_10s_best_sec"),
            (mixed_20, "mixed_20s_best_sec"),
            (pure_20, "pure_20s_best_sec"),
            (mixed_30, "mixed_30s_best_sec"),
            (pure_30, "pure_30s_best_sec"),
            (mixed_60, "mixed_60s_best_sec"),
            (pure_60, "pure_60s_best_sec"),
        ):
            limit = THRESHOLDS[threshold_key]
            _check(
                checks,
                threshold_key,
                result["best"] <= limit and result["ok_text"],
                f"best={result['best']:.3f}s median={result['median']:.3f}s "
                f"wall={[round(x, 3) for x in result['times']]} "
                f"limit={limit}s text_ok={result['ok_text']} gaps={[r['gaps'] for r in result['rows']]} "
                f"latin={[r['latin'] for r in result['rows']]} "
                f"persian={[r['persian'] for r in result['rows']]}",
            )

        # Two 10 s transcriptions in flight at once must both complete with
        # correct text and without deadlocking/serializing the shared server.
        run_id = uuid.uuid4().hex[:8]
        concurrent_results: list = [None, None]
        concurrent_pcms = [
            _fixture_stream_pcm(mixed, 10.0),
            LEAD_SILENCE + _cycle_pcm([fa], 10.0, 0.32),
        ]
        barrier = threading.Barrier(2)

        def _concurrent_worker(index: int) -> None:
            pcm = concurrent_pcms[index]
            fields = [
                ("model", "tinyasr"),
                ("language", "fa"),
                ("response_format", "verbose_json"),
            ]
            try:
                barrier.wait(timeout=5.0)
                concurrent_results[index] = _post_audio(
                    base_url,
                    _wav_bytes(pcm),
                    fields,
                    headers={
                        "X-Dictation-Session": f"perf-gate-concurrent-{run_id}-{index}"
                    },
                    timeout=30.0,
                )
            except Exception as exc:  # noqa: BLE001 - reported as a check failure
                concurrent_results[index] = exc

        workers = [
            threading.Thread(target=_concurrent_worker, args=(index,), daemon=True)
            for index in range(2)
        ]
        concurrent_started = time.perf_counter()
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=30.0)
        concurrent_total = time.perf_counter() - concurrent_started
        concurrent_ok = True
        concurrent_detail = []
        concurrent_walls = []
        for index, result in enumerate(concurrent_results):
            if isinstance(result, Exception) or result is None:
                concurrent_ok = False
                concurrent_detail.append(f"slot{index}_error={result!r}")
                continue
            elapsed, payload = result
            text = payload.get("text", "")
            latin = len(re.findall(r"[A-Za-z]", text))
            persian = len(re.findall(r"[\u0600-\u06ff]", text))
            warnings = payload.get("warnings") or []
            need_latin = 3 if index == 0 else 0
            need_persian = 10 if index == 0 else 20
            ok = bool(text) and latin >= need_latin and persian >= need_persian and not warnings
            concurrent_ok = concurrent_ok and ok
            concurrent_walls.append(elapsed)
            concurrent_detail.append(
                f"slot{index}={elapsed:.3f}s latin={latin} persian={persian} warn={len(warnings)}"
            )
        concurrent_limit = THRESHOLDS["concurrent_pair_10s_max_sec"]
        concurrent_ok = (
            concurrent_ok
            and bool(concurrent_walls)
            and len(concurrent_walls) == 2
            and max(concurrent_walls) <= concurrent_limit
            and concurrent_total <= concurrent_limit
        )
        _check(
            checks,
            "concurrent_pair_10s_max_sec",
            concurrent_ok,
            f"total={concurrent_total:.3f}s max={max(concurrent_walls) if concurrent_walls else None} "
            f"limit={concurrent_limit}s {'; '.join(concurrent_detail)}",
        )

        stats = _proc_stats(proc.pid)
        _check(
            checks,
            "end_rss_mb",
            stats["rss_mb"] <= THRESHOLDS["end_rss_mb"],
            f"rss={stats['rss_mb']} MB limit={THRESHOLDS['end_rss_mb']} MB",
        )
        _check(
            checks,
            "end_threads",
            stats["threads"] <= THRESHOLDS["end_threads"],
            f"threads={stats['threads']} limit={THRESHOLDS['end_threads']}",
        )
        # Cold lazy-load server: first 10 s mixed request includes model load,
        # then a second request measures the preloaded/warm path.
        _stop_process(proc)
        proc = None
        cold_workdir = Path(tempfile.mkdtemp(prefix="tinyasr-perf-cold-"))
        os.chmod(cold_workdir, 0o700)
        cold_port = pick_free_port()
        if cold_port == LIVE_PORT:
            raise GateError("refusing to use live port")
        cold_proc, cold_log, cold_ready, cold_health = _start_isolated_server(
            models_dir, cold_port, cold_workdir, preload=False
        )
        cold_url = f"http://127.0.0.1:{cold_port}"
        cold_limit = THRESHOLDS["cold_startup_ready_sec"]
        _check(
            checks,
            "cold_startup_ready",
            cold_ready <= cold_limit
            and cold_health.get("offline") is True
            and not (cold_health.get("loaded") or []),
            f"ready={cold_ready:.3f}s limit={cold_limit}s "
            f"loaded={','.join(cold_health.get('loaded') or []) or 'none'} "
            f"offline={cold_health.get('offline')} packs={cold_health.get('packs')}",
        )

        def cold_post(pcm: bytes, label: str):
            fields = [
                ("model", "tinyasr"),
                ("language", "fa"),
                ("response_format", "verbose_json"),
            ]
            return _post_audio(
                cold_url,
                _wav_bytes(pcm),
                fields,
                headers={"X-Dictation-Session": f"perf-gate-cold-{run_id}-{label}"},
                timeout=30.0,
            )

        def cold_text_ok(payload: dict) -> tuple[bool, str]:
            text = payload.get("text", "")
            latin = len(re.findall(r"[A-Za-z]", text))
            persian = len(re.findall(r"[\u0600-\u06ff]", text))
            warnings = payload.get("warnings") or []
            ok = bool(text) and latin >= 3 and persian >= 10 and not warnings
            return ok, f"chars={len(text)} latin={latin} persian={persian} warn={len(warnings)}"

        cold_elapsed, cold_payload = cold_post(
            _fixture_stream_pcm(mixed, 10.0), "first"
        )
        cold_ok, cold_detail = cold_text_ok(cold_payload)
        cold_threshold = THRESHOLDS["cold_10s_mixed_first_sec"]
        _check(
            checks,
            "cold_10s_mixed_first_sec",
            cold_ok and cold_elapsed <= cold_threshold,
            f"wall={cold_elapsed:.3f}s limit={cold_threshold}s {cold_detail}",
        )
        warm_elapsed, warm_payload = cold_post(
            _fixture_stream_pcm(mixed, 10.0, extra_sec=0.04), "second"
        )
        warm_ok, warm_detail = cold_text_ok(warm_payload)
        warm_threshold = THRESHOLDS["preloaded_10s_mixed_sec"]
        _check(
            checks,
            "preloaded_10s_mixed_sec",
            warm_ok and warm_elapsed <= warm_threshold,
            f"wall={warm_elapsed:.3f}s limit={warm_threshold}s {warm_detail}",
        )
        _stop_process(cold_proc)
        cold_proc = None

        leftover = []
        for directory in (workdir, cold_workdir):
            tmp = directory / "tmp"
            if tmp.is_dir():
                leftover.extend(f"{directory.name}/{p.name}" for p in tmp.iterdir())
        _check(
            checks,
            "no_retained_audio",
            not leftover,
            f"tmp_dir_empty={not leftover}"
            + (f" leftover={leftover[:5]}" if leftover else ""),
        )

        failures = [item for item in checks if not item["ok"]]
        print(
            f"Summary: {len(checks) - len(failures)}/{len(checks)} checks passed; "
            f"failures={len(failures)}"
        )
        if failures:
            for item in failures:
                print(f"FAIL {item['name']}: {item['detail']}", file=sys.stderr)
            return 1
        return 0
    finally:
        _stop_process(proc)
        _stop_process(cold_proc)
        shutil.rmtree(workdir, ignore_errors=True)
        if cold_workdir is not None:
            shutil.rmtree(cold_workdir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Run TinyASR latency/accuracy gate on an isolated loopback server "
            "(never touches the live port 18765)."
        )
    )
    parser.add_argument(
        "--require-models",
        action="store_true",
        help="fail with exit code 2 when fa/en-fa/VAD model files are missing",
    )
    parser.add_argument(
        "--models-dir",
        default=None,
        help="model directory (default: $TINYASR_MODELS_DIR or ~/.local/share/tinyasr/models)",
    )
    args = parser.parse_args(argv)
    try:
        return run_gate(args)
    except GateError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
