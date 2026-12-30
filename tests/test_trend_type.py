from __future__ import annotations

import unittest
from datetime import datetime, timedelta

import trend_type as tt

BASE = datetime(2026, 1, 1)


def zs(i: int, zd: float, zg: float, *, formal: bool = True,
       tentative: bool = False, gap_hours: float = 7.0,
       level: int = 0, upgraded: bool = False) -> tt.ZSView:
    t0 = BASE + timedelta(hours=i * gap_hours)
    t1 = t0 + timedelta(hours=5)
    return tt.ZSView(idx=i, zd=zd, zg=zg, t0=t0, t1=t1,
                     low=zd - 1, high=zg + 1, formal=formal, tentative=tentative,
                     level=level, upgraded=upgraded)


class TestBuild(unittest.TestCase):
    def test_up_trend(self):
        units = tt.build_trend_types([zs(0, 10, 20), zs(1, 25, 35)])
        self.assertEqual(len(units), 1)
        u = units[0]
        self.assertEqual(u.kind, "trend")
        self.assertEqual(u.direction, "up")
        self.assertEqual(u.zs_count, 2)
        self.assertEqual(u.state, "confirmed")

    def test_three_zs_trend(self):
        units = tt.build_trend_types([zs(0, 10, 20), zs(1, 25, 35), zs(2, 40, 50)])
        self.assertEqual(len(units), 1)
        self.assertEqual(units[0].zs_count, 3)

    def test_down_trend(self):
        units = tt.build_trend_types([zs(0, 40, 50), zs(1, 25, 35), zs(2, 10, 20)])
        self.assertEqual(units[0].direction, "down")
        self.assertEqual(units[0].kind, "trend")

    def test_overlap_consolidation(self):
        units = tt.build_trend_types([zs(0, 10, 20), zs(1, 15, 25)])
        self.assertEqual(len(units), 1)
        self.assertEqual(units[0].kind, "consolidation")
        self.assertEqual(units[0].direction, "flat")
        self.assertEqual(units[0].zs_count, 2)

    def test_up_then_consolidation(self):
        units = tt.build_trend_types([zs(0, 10, 20), zs(1, 25, 35), zs(2, 30, 40)])
        # 第一组：zs0,zs1 上移成趋势；zs2 与 zs1 重叠 → 盘整
        self.assertEqual([u.kind for u in units], ["trend", "consolidation"])
        self.assertEqual(units[0].state, "completed")
        self.assertEqual(units[1].state, "confirmed")

    def test_up_then_down(self):
        units = tt.build_trend_types([
            zs(0, 10, 20), zs(1, 25, 35),      # 上趋势
            zs(2, 40, 50), zs(3, 55, 65),      # 继续上？需要构造下移
        ])
        self.assertEqual(units[0].direction, "up")
        units = tt.build_trend_types([
            zs(0, 10, 20), zs(1, 25, 35), zs(2, 40, 50),   # 上趋势 3 枢
            zs(3, 20, 30), zs(4, 5, 15),                    # 下趋势 2 枢
        ])
        self.assertGreaterEqual(len(units), 2)
        self.assertEqual(units[0].direction, "up")
        self.assertEqual(units[-1].direction, "down")
        self.assertEqual(units[-1].kind, "trend")

    def test_tentative_last_forming(self):
        units = tt.build_trend_types([zs(0, 10, 20), zs(1, 25, 35, formal=False, tentative=True)])
        self.assertEqual(units[-1].state, "forming")
        self.assertTrue(units[-1].tentative)

    def test_empty(self):
        self.assertEqual(tt.build_trend_types([]), [])

    def test_higher_level_zss(self):
        units = tt.build_trend_types([
            zs(0, 10, 20), zs(1, 25, 35),      # 上趋势
            zs(2, 20, 30), zs(3, 5, 15),       # 下趋势
            zs(4, 12, 22), zs(5, 27, 37),      # 上趋势
        ])
        groups = tt.build_higher_level_zss(units)
        self.assertTrue(isinstance(groups, list))

    def test_higher_level_from_three_completed_trends(self):
        from datetime import datetime, timedelta
        base = datetime(2026, 1, 1)
        def tr(i, direction):
            return tt.TrendType(
                level=0, kind="trend", direction=direction,
                start_dt=base + timedelta(hours=i * 10),
                end_dt=base + timedelta(hours=i * 10 + 8),
                start_px=10, end_px=20, low=0, high=100,
                zs_indices=(i * 2, i * 2 + 1), state="completed")
        groups = tt.build_higher_level_zss([tr(0, "up"), tr(1, "down"), tr(2, "up")])
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].level, 1)
        self.assertEqual((groups[0].low, groups[0].high), (0.0, 100.0))

    def test_merge_same_direction(self):
        from datetime import datetime, timedelta
        base = datetime(2026, 1, 1)
        def tr(i):
            return tt.TrendType(
                level=0, kind="trend", direction="up",
                start_dt=base + timedelta(hours=i * 10),
                end_dt=base + timedelta(hours=i * 10 + 8),
                start_px=10, end_px=20, low=0, high=100,
                zs_indices=(i * 2, i * 2 + 1), state="completed")
        merged = tt.merge_same_direction([tr(0), tr(1)])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].zs_count, 4)
        self.assertEqual(merged[0].state, "completed")

    def test_upgrade_keeps_original_level_trend(self):
        """原级别 A/B 升级为高级别 H 后，A/B 仍参与原级别趋势；C 在 H 外延续。"""
        base = [zs(0, 10, 20, upgraded=True),
                zs(1, 25, 35, upgraded=True),
                zs(2, 40, 50),                 # H 之外的新原级别中枢
                zs(10, 12, 52, level=2)]       # 升级后的高级别中枢 H
        by_level = tt.build_trends_by_level(base)
        self.assertEqual(sorted(by_level), [0, 2])
        # 原级别趋势没有被升级删除，仍是 3 个中枢的趋势
        l0 = by_level[0]
        self.assertEqual(len(l0), 1)
        self.assertEqual(l0[0].kind, "trend")
        self.assertEqual(l0[0].direction, "up")
        self.assertEqual(l0[0].zs_count, 3)
        # 高级别只有一个 H → 盘整，不能拿 C 这个次级别中枢当同级别趋势
        l2 = by_level[2]
        self.assertEqual(len(l2), 1)
        self.assertEqual(l2[0].kind, "consolidation")
        self.assertEqual(l2[0].zs_count, 1)

    def test_levels_never_mixed(self):
        zss = [zs(0, 10, 20), zs(1, 25, 35),
               zs(10, 12, 52, level=2)]
        by_level = tt.build_trends_by_level(zss)
        self.assertEqual(sorted(by_level), [0, 2])
        self.assertTrue(all(t.level == 0 for t in by_level[0]))
        self.assertTrue(all(t.level == 2 for t in by_level[2]))

    def test_upgraded_flag_does_not_drop_zone(self):
        by_level = tt.build_trends_by_level([
            zs(0, 10, 20, upgraded=True), zs(1, 25, 35, upgraded=True)])
        self.assertEqual(len(by_level[0]), 1)
        self.assertEqual(by_level[0][0].kind, "trend")
        self.assertEqual(by_level[0][0].zs_count, 2)

    def test_hierarchy(self):
        zss = [zs(0, 10, 20), zs(1, 25, 35), zs(2, 20, 30), zs(3, 5, 15),
               zs(4, 12, 22), zs(5, 27, 37)]
        levels = tt.build_hierarchy(zss, max_levels=2)
        self.assertGreaterEqual(len(levels), 1)
        self.assertGreaterEqual(len(levels[0]), 1)


if __name__ == "__main__":
    unittest.main()


class TestRouteYiDP(unittest.TestCase):
    """路线乙：非同级别分解**不允许相邻盘整**（原文 38 课）。

    用户 2026-12-13 拍板「按路线乙替代贪心」。
    """

    def test_no_adjacent_consolidation(self):
        """BTCUSDT 15m 真实位移链 0/-1/0/0/-1：DP 必须切出 0 处相邻盘整。

        贪心会给出 盘整+盘整+盘整（2 处相邻盘整）。
        """
        # 按目标位移链构造：0 / -1 / 0 / 0 / -1
        chain = [
            zs(0, 100, 110),   # A
            zs(1, 104, 112),   # A→B 重叠 (0)
            zs(2, 50, 60),     # B→C 下移 (-1)
            zs(3, 54, 62),     # C→D 重叠 (0)
            zs(4, 56, 64),     # D→E 重叠 (0)
            zs(5, 20, 30),     # E→F 下移 (-1)
        ]
        units = tt.build_trend_types(chain)
        kinds = [u.kind for u in units]
        adj = sum(1 for a, b in zip(kinds, kinds[1:], strict=False)
                  if a == "consolidation" and b == "consolidation")
        self.assertEqual(adj, 0, f"不得出现相邻盘整，实际 {kinds}")
        self.assertGreaterEqual(sum(1 for k in kinds if k == "trend"), 2,
                                f"应切出至少 2 个趋势，实际 {kinds}")

    def test_all_overlap_is_one_consolidation(self):
        """全部位移为 0 → 合并成一个盘整（更大级别中枢），不产生相邻盘整。"""
        chain = [zs(0, 100, 110), zs(1, 104, 112), zs(2, 106, 114)]
        units = tt.build_trend_types(chain)
        self.assertEqual(len(units), 1)
        self.assertEqual(units[0].kind, "consolidation")
        self.assertEqual(len(units[0].zs_indices), 3)

    def test_single_zs_is_consolidation(self):
        units = tt.build_trend_types([zs(0, 10, 20)])
        self.assertEqual(len(units), 1)
        self.assertEqual(units[0].kind, "consolidation")

    def test_dp_is_deterministic(self):
        chain = [zs(0, 100, 110), zs(1, 104, 112), zs(2, 50, 60),
                 zs(3, 54, 62), zs(4, 56, 64), zs(5, 20, 30)]
        a = tt.build_trend_types(chain)
        b = tt.build_trend_types(chain)
        self.assertEqual([(u.kind, u.zs_indices) for u in a],
                         [(u.kind, u.zs_indices) for u in b])
