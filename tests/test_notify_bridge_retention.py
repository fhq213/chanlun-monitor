"""Regression: sent 保留必须按 mtime，不能按文件名。

2026-12-19：200 个 cqt-* 通知按名字排在数字监控通知之后，导致所有段级预警
在桥接移动进 sent 的同一秒被裁剪，量化 watcher 永远读不到。
"""
import os
import time

from mobile.dshgo import notify_bridge


def test_prune_keeps_newest_numeric_notifications(tmp_path):
    base = time.time() - 2000
    for i in range(200):
        p = tmp_path / f"cqt-{i:03d}.json"
        p.write_text("{}", encoding="utf-8")
        os.utime(p, (base + i, base + i))
    for i in range(5):
        p = tmp_path / f"1799{i}.json"
        p.write_text("{}", encoding="utf-8")
        os.utime(p, (base + 1000 + i, base + 1000 + i))
    notify_bridge._prune_sent(tmp_path, keep=200)
    names = {p.name for p in tmp_path.iterdir()}
    assert len(names) == 200
    assert all(f"1799{i}.json" in names for i in range(5))
    assert "cqt-000.json" not in names
