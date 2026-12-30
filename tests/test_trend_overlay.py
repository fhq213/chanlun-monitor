from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from chartapi.serialize import _serialize_trend_overlay

BASE = datetime(2026, 1, 1)


def z(i, zd, zg, *, level=None, upgraded=False):
    t0 = BASE + timedelta(hours=i * 7)
    return {
        "i": i, "zd": zd, "zg": zg,
        "dd": zd - 1, "gg": zg + 1,
        "t0": t0.strftime("%Y-%m-%d %H:%M:%S"),
        "t1": (t0 + timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S"),
        "upgraded": upgraded,
        **({"level": level} if level is not None else {}),
    }


class TestTrendOverlayLevels(unittest.TestCase):
    def test_base_trend_survives_upgrade_and_high_level_is_separate(self):
        seg = [z(0, 10, 20, upgraded=True), z(1, 25, 35, upgraded=True),
               z(2, 40, 50)]
        hl = [z(10, 12, 52, level=2)]
        base, _highs, levels = _serialize_trend_overlay(seg, [], hl)
        self.assertEqual(len(base), 1)
        self.assertEqual(base[0]["kind"], "trend")
        self.assertEqual(base[0]["direction"], "up")
        self.assertEqual(base[0]["zsCount"], 3)
        self.assertEqual(base[0]["level"], 0)  # base 走势带级别
        by = {x["level"]: x["trends"] for x in levels}
        self.assertEqual(sorted(by), [0, 2])
        self.assertEqual(by[0][0]["kind"], "trend")
        self.assertEqual(by[2][0]["kind"], "consolidation")
        # 原级别中枢保留标签；高等级中枢单独打标签
        self.assertEqual(seg[0]["trendKind"], "trend")
        self.assertEqual(hl[0]["trendKind"], "consolidation")

    def test_empty_inputs(self):
        self.assertEqual(_serialize_trend_overlay([], []), ([], [], []))


if __name__ == "__main__":
    unittest.main()
