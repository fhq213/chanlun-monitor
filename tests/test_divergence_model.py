from __future__ import annotations

import unittest

import divergence_model as dm


class TestDivergenceScore(unittest.TestCase):
    def test_strong_vs_weak(self):
        strong = dm.score_divergence(
            area_in=100, area_out=50, height_in=10, height_out=12,
            vol_in=100, vol_out=60, level="trend", nested=True, threshold=0.6)
        weak = dm.score_divergence(
            area_in=100, area_out=99, height_in=10, height_out=9,
            vol_in=100, vol_out=120, level="consolidation", nested=False)
        self.assertTrue(strong.passed)
        self.assertFalse(weak.passed)
        self.assertGreater(strong.score, weak.score)

    def test_missing_data_is_not_zero(self):
        r = dm.score_divergence(area_in=100, area_out=50)
        self.assertGreater(r.score, 0.0)
        self.assertEqual(r.parts["volume"], 0.5)
        self.assertEqual(r.parts["nested"], 0.5)

    def test_invalid_area_zero(self):
        r = dm.score_divergence(area_in=0, area_out=50)
        self.assertEqual(r.score, 0.0)
        self.assertFalse(r.passed)


if __name__ == "__main__":
    unittest.main()
