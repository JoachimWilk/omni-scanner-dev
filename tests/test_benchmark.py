"""Smoke-benchmarki haszowania do wykrywania rażących regresji wydajności."""
from __future__ import annotations

import os
import time
import unittest

from omniscanner.hashing import full_hash, sample_hash
from tests.helpers import TmpCase


class HashBenchmarks(TmpCase):
    def test_full_hash_completes_within_budget(self):
        data = os.urandom(4 * 1024 * 1024)
        self.make("big.bin", data)
        start = time.time()
        full_hash(str(self.root / "big.bin"))
        elapsed = time.time() - start
        self.assertLess(elapsed, 60.0, f"full_hash zajął {elapsed:.1f}s")

    def test_sample_hash_completes_within_budget(self):
        size = 11 * 1024 * 1024
        data = os.urandom(size)
        self.make("big.bin", data)
        start = time.time()
        sample_hash(str(self.root / "big.bin"), size)
        elapsed = time.time() - start
        self.assertLess(elapsed, 60.0, f"sample_hash zajął {elapsed:.1f}s")


if __name__ == "__main__":
    unittest.main()
