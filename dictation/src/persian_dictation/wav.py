"""Minimal PCM -> WAV builder (16 kHz mono s16le) used for in-memory requests."""

from __future__ import annotations

import struct

SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2  # bytes per sample (s16le)
BYTES_PER_SECOND = SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH  # 32000


def build_wav(
    pcm: bytes,
    sample_rate: int = SAMPLE_RATE,
    channels: int = CHANNELS,
    sample_width: int = SAMPLE_WIDTH,
) -> bytes:
    """Return a canonical RIFF/WAVE container around raw little-endian PCM."""
    if sample_rate <= 0 or channels <= 0 or sample_width <= 0:
        raise ValueError("sample_rate, channels and sample_width must be positive")
    if channels > 2**16 - 1 or sample_width > 2**16 - 1:
        raise ValueError("channels/sample_width out of range")
    frames = len(pcm) // (channels * sample_width)
    data_size = frames * channels * sample_width
    payload = pcm[:data_size]
    byte_rate = sample_rate * channels * sample_width
    block_align = channels * sample_width
    bits = sample_width * 8
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(payload),
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits,
        b"data",
        len(payload),
    )
    return header + payload


def wav_duration(pcm_len: int, bytes_per_second: int = BYTES_PER_SECOND) -> float:
    return pcm_len / float(bytes_per_second)
