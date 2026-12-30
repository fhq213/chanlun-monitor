from __future__ import annotations

import unittest
from datetime import datetime, timedelta

import perfection as p
import trend_type as tt

BASE = datetime(2026, 1, 1)


def tr(i: int, kind: str, direction: str, *, zs_count: int = 2,
       state: str = "completed", div: bool = False) -> tt.TrendType:
    start = BASE + timedelta(hours=i * 10)
    end = start + timedelta(hours=8)
    return tt.TrendType(
        level=0, kind=kind, direction=direction,
        start_dt=start, end_dt=end,
        start_px=10, end_px=20, low=0, high=100,
        zs_indices=tuple(range(zs_count)),
        state=state,
        divergence={"div_type": "seg_top"} if div else None,
    )


class TestValidate(unittest.TestCase):
    def test_valid_sequence(self):
        units = [tr(0, "trend", "up", state="completed"),
                 tr(1, "consolidation", "flat", zs_count=1),
                 tr(2, "trend", "down", state="forming")]
        r = p.validate(units)
        self.assertTrue(r.ok, [str(v) for v in r.violations])
        self.assertEqual(r.total, 3)
        self.assertEqual(r.forming, 1)

    def test_trend_needs_two_zs(self):
        with self.assertRaises(tt.TrendBuildError):
            tr(0, "trend", "up", zs_count=1)

    def test_same_direction_trends(self):
        units = [tr(0, "trend", "up"), tr(1, "trend", "up", state="forming")]
        r = p.validate(units)
        self.assertFalse(r.ok)
        self.assertTrue(any(v.code == "same_dir_trend" for v in r.violations))

    def test_mid_forming(self):
        units = [tr(0, "trend", "up", state="forming"),
                 tr(1, "consolidation", "flat", zs_count=1)]
        r = p.validate(units)
        self.assertFalse(r.ok)
        self.assertTrue(any(v.code == "forming_mid" for v in r.violations))

    def test_strict_divergence(self):
        units = [tr(0, "trend", "up", div=False),
                 tr(1, "consolidation", "flat", zs_count=1)]
        self.assertTrue(p.validate(units).ok)
        strict = p.validate(units, strict_divergence=True)
        self.assertFalse(strict.ok)
        self.assertTrue(any(v.code == "trend_no_div" for v in strict.violations))

    def test_overlap(self):
        a = tr(0, "trend", "up")
        b = tr(0, "consolidation", "flat", zs_count=1)  # 同起始时间 → 重叠
        r = p.validate([a, b])
        self.assertFalse(r.ok)
        self.assertTrue(any(v.code == "overlap" for v in r.violations))


class TestGate(unittest.TestCase):
    def test_buy1_default_allows_confirmed_downtrend(self):
        seq = [tr(0, "trend", "down", state="confirmed")]
        ok, why = p.signal_gate(seq, "seg_buy1")
        self.assertTrue(ok, why)
        ok, why = p.signal_gate(seq, "seg_buy1", strict=True)
        self.assertFalse(ok)

    def test_buy1_blocks_opposite_trend(self):
        seq = [tr(0, "trend", "up", state="forming")]
        ok, why = p.signal_gate(seq, "seg_buy1")
        self.assertFalse(ok)
        self.assertIn("相反", why)

    def test_buy1_allows_consolidation(self):
        seq = [tr(0, "consolidation", "flat", zs_count=1, state="forming")]
        ok, why = p.signal_gate(seq, "seg_buy1")
        self.assertTrue(ok, why)

    def test_strict_buy1_requires_diverged(self):
        seq = [tr(0, "trend", "down", state="diverged", div=True)]
        ok, why = p.signal_gate(seq, "seg_buy1", strict=True)
        self.assertTrue(ok, why)

    def test_buy2_default_allows(self):
        seq = [tr(0, "trend", "down"), tr(1, "trend", "up", state="forming")]
        ok, why = p.signal_gate(seq, "seg_buy2")
        self.assertTrue(ok, why)
        ok, why = p.signal_gate(seq, "seg_buy2", strict=True)
        self.assertTrue(ok, why)

    def test_buy3_default_allows(self):
        seq = [tr(0, "consolidation", "flat", zs_count=1, state="completed"),
               tr(1, "trend", "up", state="forming")]
        ok, why = p.signal_gate(seq, "seg_buy3")
        self.assertTrue(ok, why)
        ok, why = p.signal_gate(seq, "seg_buy3", strict=True)
        self.assertTrue(ok, why)


if __name__ == "__main__":
    unittest.main()
