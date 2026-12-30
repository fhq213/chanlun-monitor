from __future__ import annotations

import unittest
from datetime import datetime, timedelta

import config
import segment
import segment_zs


class TestEndpointSplit(unittest.TestCase):
    def setUp(self):
        self.old = config.SEG_STRUCT_ENDPOINT_MODE
        base = datetime(2026, 1, 1)
        self.seg = segment.Segment(
            direction="up", start_dt=base, start_px=10.0,
            end_dt=base + timedelta(hours=8), end_px=100.0,
            bi_indices=(0, 3), high=110.0, low=10.0,
            confirmed=True, kind="normal",
            ext_dt=base + timedelta(hours=6), ext_px=110.0,
        )

    def tearDown(self):
        config.SEG_STRUCT_ENDPOINT_MODE = self.old

    def test_signal_end_is_tail(self):
        self.assertEqual(segment.signal_end_px(self.seg), 100.0)
        self.assertEqual(segment.signal_end_dt(self.seg), self.seg.end_dt)

    def test_tail_mode_keeps_legacy(self):
        config.SEG_STRUCT_ENDPOINT_MODE = "tail"
        self.assertEqual(segment.struct_end_px(self.seg), 100.0)
        self.assertEqual(segment_zs._end_px(self.seg), 100.0)

    def test_extreme_mode_uses_structural_extreme(self):
        config.SEG_STRUCT_ENDPOINT_MODE = "extreme"
        self.assertEqual(segment.struct_end_px(self.seg), 110.0)
        self.assertEqual(segment.struct_end_dt(self.seg), self.seg.ext_dt)
        self.assertEqual(segment_zs._end_px(self.seg), 110.0)
        # 信号端点不随结构模式变化
        self.assertEqual(segment.signal_end_px(self.seg), 100.0)


if __name__ == "__main__":
    unittest.main()
