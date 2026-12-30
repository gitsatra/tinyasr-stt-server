"""REQ-6: recorder incremental read helpers stay in memory."""

import unittest

from persian_dictation.recorder import Recorder


class RecorderSliceTests(unittest.TestCase):
    def test_incremental_slices_without_full_copy(self):
        rec = Recorder()
        rec._buffer.extend(b"abcdefgh")
        self.assertEqual(rec.available_bytes(), 8)
        self.assertEqual(rec.read_range(2, 5), b"cde")
        self.assertEqual(rec.read_range(5), b"fgh")
        self.assertEqual(rec.read_from(6), b"gh")
        self.assertEqual(rec.snapshot(), b"abcdefgh")
        self.assertEqual(rec.read_range(-2), b"gh")


if __name__ == "__main__":
    unittest.main()
