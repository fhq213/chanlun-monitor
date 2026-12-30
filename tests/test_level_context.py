from __future__ import annotations

import unittest

import level_context as lc


class TestLevelContext(unittest.TestCase):
    def test_parent_mapping(self):
        self.assertEqual(lc.parent_interval("15m"), "4h")
        self.assertEqual(lc.parent_interval("5m"), "15m")
        self.assertIsNone(lc.parent_interval("1M"))

    def test_buy_needs_high_down_diverged(self):
        low = lc.LevelSnapshot("15m", 0, "consolidation", "flat", "confirmed", 1)
        hi = lc.LevelSnapshot("4h", 1, "trend", "down", "diverged", 3)
        r = lc.nested_status(low, hi, "seg_buy1")
        self.assertTrue(r["nested"])
        self.assertEqual(r["higherInterval"], "4h")

    def test_direction_mismatch_not_nested(self):
        low = lc.LevelSnapshot("15m", 0, "trend", "down", "forming", 2)
        hi = lc.LevelSnapshot("4h", 1, "trend", "up", "completed", 2)
        r = lc.nested_status(low, hi, "seg_buy1")
        self.assertFalse(r["nested"])

    def test_high_consolidation_not_nested(self):
        hi = lc.LevelSnapshot("4h", 1, "consolidation", "flat", "confirmed", 1)
        r = lc.nested_status(None, hi, "seg_sell1")
        self.assertFalse(r["nested"])

    def test_perfection_shadow_empty(self):
        class E:
            seg_zs_list = []
        r = lc.perfection_shadow(E())
        self.assertTrue(r["perfectionOk"])
        self.assertEqual(r["perfectionViolations"], 0)

    def test_missing_parent(self):
        r = lc.nested_status(None, None, "seg_buy1")
        self.assertFalse(r["nested"])
        self.assertIn("父级别", r["nestedReason"])


if __name__ == "__main__":
    unittest.main()
