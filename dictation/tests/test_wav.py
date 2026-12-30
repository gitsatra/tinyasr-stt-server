"""REQ-2: in-memory WAV container builder."""

import struct
import unittest

from persian_dictation.wav import BYTES_PER_SECOND, build_wav, wav_duration


class WavTests(unittest.TestCase):
    # REQ-2 RIFF/WAVE header layout and one second of PCM
    def test_header(self):
        pcm = b"\x00\x01" * 16000
        wav = build_wav(pcm)
        self.assertEqual(wav[:4], b"RIFF")
        self.assertEqual(wav[8:12], b"WAVE")
        self.assertEqual(wav[12:16], b"fmt ")
        riff_size = struct.unpack("<I", wav[4:8])[0]
        self.assertEqual(riff_size, 36 + len(pcm))
        fmt = struct.unpack("<HHIIHH", wav[20:36])
        self.assertEqual(fmt, (1, 1, 16000, 32000, 2, 16))
        self.assertEqual(wav[36:40], b"data")
        data_size = struct.unpack("<I", wav[40:44])[0]
        self.assertEqual(data_size, len(pcm))
        self.assertEqual(wav[44:], pcm)

    # REQ-2 odd byte tail is trimmed to whole frames
    def test_partial_frame_trimmed(self):
        wav = build_wav(b"\x01\x02\x03")
        data_size = struct.unpack("<I", wav[40:44])[0]
        self.assertEqual(data_size, 2)
        self.assertEqual(len(wav), 44 + 2)

    # REQ-2 empty PCM still valid
    def test_empty(self):
        wav = build_wav(b"")
        self.assertEqual(len(wav), 44)

    def test_invalid_args(self):
        with self.assertRaises(ValueError):
            build_wav(b"", sample_rate=0)
        with self.assertRaises(ValueError):
            build_wav(b"", channels=0)

    def test_duration(self):
        self.assertEqual(BYTES_PER_SECOND, 32000)
        self.assertAlmostEqual(wav_duration(64000), 2.0)


if __name__ == "__main__":
    unittest.main()
