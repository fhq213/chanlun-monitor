from __future__ import annotations

import unittest
from datetime import datetime, timedelta

import composition as c

BASE = datetime(2026, 1, 1)


def mk(i: int, direction: str = "up", low: float = 10.0, high: float = 20.0) -> c.Unit:
    return c.Unit(
        level=0, direction=direction,
        start_dt=BASE + timedelta(hours=i),
        end_dt=BASE + timedelta(hours=i + 1),
        start_px=low, end_px=high, low=low, high=high,
        kind="segment", confirmed=True,
    )


def seq(n: int, low: float = 10.0, high: float = 20.0) -> list[c.Unit]:
    return [mk(i, "up" if i % 2 == 0 else "down", low, high) for i in range(n)]


class TestCompose(unittest.TestCase):
    def test_associative(self):
        a, b, d = mk(0), mk(1), mk(2)
        self.assertTrue(c.associative_triple(a, b, d))
        left = c.compose(c.compose(a, b), d)
        right = c.compose(a, c.compose(b, d))
        self.assertEqual(left.key, right.key)
        self.assertEqual(left.leaves, right.leaves)
        self.assertEqual(len(left.leaves), 3)

    def test_compose_requires_adjacency(self):
        with self.assertRaises(c.CompositionError):
            c.compose(mk(0), mk(2))

    def test_compose_requires_same_level(self):
        b = c.Unit(1, "up", BASE + timedelta(hours=1), BASE + timedelta(hours=2),
                   10, 20, 10, 20)
        with self.assertRaises(c.CompositionError):
            c.compose(mk(0), b)

    def test_compose_requires_confirmed(self):
        b = c.Unit(0, "up", BASE + timedelta(hours=1), BASE + timedelta(hours=2),
                   10, 20, 10, 20, confirmed=False)
        with self.assertRaises(c.CompositionError):
            c.compose(mk(0), b)

    def test_compose_many(self):
        u = c.compose_many(seq(4))
        self.assertEqual(u.leaves, tuple(seq(4)))
        self.assertEqual(u.key[1], BASE)
        self.assertEqual(u.key[2], BASE + timedelta(hours=4))

    def test_direction_mixed(self):
        a = mk(0, "up")
        b = mk(1, "down")
        self.assertEqual(c.compose(a, b).direction, "mixed")


class TestGroup3(unittest.TestCase):
    def test_overlap_creates_higher(self):
        u = c.group3(seq(3, 10, 20))
        self.assertIsNotNone(u)
        self.assertEqual(u.level, 1)
        self.assertEqual(u.kind, "zs")
        self.assertEqual((u.low, u.high), (10.0, 20.0))

    def test_no_overlap(self):
        a = mk(0, "up", 10, 12)
        b = mk(1, "down", 13, 15)
        d = mk(2, "up", 16, 18)
        self.assertIsNone(c.group3([a, b, d]))

    def test_partial_overlap(self):
        a = mk(0, "up", 10, 20)
        b = mk(1, "down", 15, 25)
        d = mk(2, "up", 18, 30)
        u = c.group3([a, b, d])
        self.assertEqual((u.low, u.high), (18.0, 20.0))


class TestPartition(unittest.TestCase):
    def test_three_groups(self):
        r = c.partition_units(seq(3, 10, 20))
        self.assertEqual(r.best.group_count, 1)
        self.assertEqual(len(r.best.leftovers), 0)
        self.assertFalse(r.ambiguous)

    def test_six_groups_two(self):
        r = c.partition_units(seq(6, 10, 20))
        self.assertEqual(r.best.group_count, 2)
        self.assertFalse(r.ambiguous)

    def test_ambiguity_four(self):
        # 4 段全部重叠：{[0,1,2],剩3} 与 {剩0,[1,2,3]} 同分
        r = c.partition_units(seq(4, 10, 20))
        self.assertTrue(r.ambiguous)
        self.assertEqual(r.best.group_count, 1)
        self.assertGreaterEqual(len(r.alternatives), 1)

    def test_empty(self):
        r = c.partition_units([])
        self.assertIsNone(r.best)
        self.assertEqual(r.total_units, 0)


class TestFromSegments(unittest.TestCase):
    def test_structures_dict(self):
        seg = {"direction": "up", "confirmed": True, "kind": "normal",
               "a": {"t": 1767225600, "p": 10.0},
               "b": {"t": 1767229200, "p": 20.0},
               "low": 9.0, "high": 21.0}
        u = c.unit_from_segment(seg)
        self.assertEqual(u.direction, "up")
        self.assertEqual(u.end_px, 20.0)
        self.assertEqual(u.low, 9.0)

    def test_report(self):
        rep = c.associativity_report(seq(6, 10, 20))
        self.assertTrue(rep.ok)
        self.assertEqual(rep.compose_triples, 4)
        self.assertIn("分组", rep.summary())


if __name__ == "__main__":
    unittest.main()
