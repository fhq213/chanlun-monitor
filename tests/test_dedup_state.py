"""去重状态持久化（dedup_state）离线单测。

验收整改（工程二轮）：原 9 个测试覆盖不到 dedup_state（重启后去重状态恢复）。
本文件只用临时目录（`DEDUP_STATE_DIR`）+ 假 ctx，不写项目 runtime/、不联网。

覆盖：
- datetime/date 的 JSON 往返标签（`_enc` / `_dec`）；
- 回填上限裁剪 `_cap`；
- 暂定槽位按锚点年龄清理 `_prune_stale_tentative`；
- save → restore 往返（`tentative_live` 按设计**不回填**）；
- 文件缺失/损坏/版本不识别时静默降级；
- clear 的两种返回值。
"""

from __future__ import annotations

import json
import threading
import time
from datetime import date, datetime, timedelta, timezone

import pytest

import dedup_state


class _FakeCtx:
    """`MonitorContext` 的最小替身：只提供 dedup_state 读取的容器与锁。"""

    def __init__(self, symbol: str = "BTCUSDT", interval: str = "15m") -> None:
        anchor = datetime(2026, 1, 1, 12, 0)
        self.symbol = symbol
        self.interval = interval
        self.lock = threading.RLock()
        self.emitted = {f"{symbol}_{interval}|top|1": None}
        self.last_alert_time = {"top": 1_700_000_000.0, "bad": "not-a-float"}
        self.last_alerted_bi = {"top": anchor}
        self.seg_point_dead = {"bot|1": {"price": 99.0, "dt": anchor}}
        self.tentative_live = {"buy": {"anchor": anchor, "price": 100.0}}
        self.seg_window_rec = {"bot": {"start": "2026-01-01 12:00:00"}}


@pytest.fixture()
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("DEDUP_STATE_DIR", str(tmp_path))
    return tmp_path


def test_enc_dec_roundtrip() -> None:
    dt = datetime(2026, 1, 2, 3, 4, 5)
    d = date(2026, 1, 2)
    payload = {"dt": dt, "d": d, "n": 1, "s": "x", "none": None,
               "nested": [dt, {"inner": d}]}

    encoded = dedup_state._enc(payload)
    assert encoded["dt"] == {"__dt__": "2026-01-02T03:04:05"}
    assert encoded["d"] == {"__date__": "2026-01-02"}

    decoded = dedup_state._dec(encoded)
    assert decoded["dt"] == dt
    assert decoded["d"] == d
    assert decoded["nested"][0] == dt
    assert decoded["nested"][1]["inner"] == d


def test_dec_tolerates_bad_datetime(monkeypatch) -> None:
    assert dedup_state._dec({"__dt__": "not-a-datetime"}) == "not-a-datetime"
    assert dedup_state._dec({"__date__": "not-a-date"}) == "not-a-date"


def test_cap_keeps_newest(monkeypatch) -> None:
    monkeypatch.setattr(dedup_state, "_MAX_ENTRIES", 3)
    data = {str(i): i for i in range(6)}
    out = dedup_state._cap(data, "emitted")
    assert list(out) == ["3", "4", "5"]


def test_prune_stale_tentative() -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    fresh = {"anchor": {"__dt__": (now - timedelta(hours=1)).isoformat()},
             "price": 1.0}
    stale = {"anchor": {"__dt__": (now - timedelta(hours=48)).isoformat()},
             "price": 2.0}
    no_anchor = {"price": 3.0}
    tl = {"fresh": fresh, "stale": stale, "no_anchor": no_anchor}

    keep, drop, deepest = dedup_state._prune_stale_tentative(tl, 24.0)
    assert drop == 1
    assert set(keep) == {"fresh", "no_anchor"}
    assert deepest >= 47.0

    # <=0 表示不过滤
    keep2, drop2, _ = dedup_state._prune_stale_tentative(tl, 0)
    assert drop2 == 0
    assert set(keep2) == set(tl)


def test_save_restore_roundtrip(state_dir) -> None:
    ctx = _FakeCtx()
    assert dedup_state.save(ctx) is True
    path = dedup_state._path(ctx.symbol, ctx.interval)
    assert state_dir.joinpath(f"{ctx.symbol}_{ctx.interval}.json").exists()

    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    assert raw["v"] == 1 and raw["symbol"] == ctx.symbol

    ctx2 = _FakeCtx()
    ctx2.last_alert_time.clear()
    ctx2.last_alerted_bi.clear()
    ctx2.tentative_live.clear()
    restored = dedup_state.restore(ctx2)
    assert restored > 0
    assert ctx2.last_alerted_bi["top"] == datetime(2026, 1, 1, 12, 0)
    assert ctx2.emitted  # 键被回填（值恒 None）
    # 非数值的 last_alert_time 不应被回填
    assert "bad" not in ctx2.last_alert_time
    assert ctx2.last_alert_time["top"] == 1_700_000_000.0
    # 设计约束（A，2026-10-17）：tentative_live 刻意不回填，避免重启后幽灵撤销
    assert ctx2.tentative_live == {}


def test_restore_missing_corrupt_and_unknown_version(state_dir) -> None:
    ctx = _FakeCtx()
    assert dedup_state.restore(ctx) == 0          # 文件不存在

    path = dedup_state._path(ctx.symbol, ctx.interval)
    with open(path, "w", encoding="utf-8") as f:
        f.write("{not-json")
    assert dedup_state.restore(ctx) == 0          # 损坏 → 静默降级

    with open(path, "w", encoding="utf-8") as f:
        json.dump({"v": 2, "ts": 0}, f)
    assert dedup_state.restore(ctx) == 0          # 版本不识别


def test_restore_skips_expired_snapshot(state_dir) -> None:
    ctx = _FakeCtx()
    assert dedup_state.save(ctx) is True
    # 把快照时间改成 10 小时前，再按 1 小时门槛回填 → 必须整份放弃
    path = dedup_state._path(ctx.symbol, ctx.interval)
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    raw["ts"] = time.time() - 10 * 3600
    with open(path, "w", encoding="utf-8") as f:
        json.dump(raw, f)
    ctx2 = _FakeCtx()
    assert dedup_state.restore(ctx2, max_age_hours=1.0) == 0


def test_clear_returns_false_when_absent(state_dir) -> None:
    ctx = _FakeCtx()
    assert dedup_state.clear(ctx.symbol, ctx.interval) is False
    assert dedup_state.save(ctx) is True
    assert dedup_state.clear(ctx.symbol, ctx.interval) is True
    assert dedup_state.clear(ctx.symbol, ctx.interval) is False
