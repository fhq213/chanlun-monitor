"""段→中枢角色 observability 测试（SEG-ROLES-CONTRACT §3，task-19）。

覆盖（**全部离线，不建真引擎、不联网**）：
1. `serialize_seg_zs` 新增字段（body/ext/leaveCandidates/pendingLeaveIdx/open/leaveConn/enter）；
2. 旧对象兼容（engine 另一任务字段未就绪时 → 空/None，旧字段语义不变）；
3. `/api/structures` 顶层 `segRoles` + `segRolesAvailable`（含审计异常/函数缺失降级）；
4. `scripts/inspect_seg_roles.py --json` 冒烟 + 未分配段（BTC 4h 25/26 型空洞）解释；
5. `audit_segment_roles` 返回 dict / 元组 / dataclass 三种形态的归一化。
"""
from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import chartapi.serialize as ser
import segment_zs

ROOT = Path(__file__).resolve().parent.parent
T0 = datetime(2026, 11, 1, 0, 0, 0)


# ---------------------------------------------------------------- 测试替身
class FakeSeg:
    """最小线段替身：serialize 只读方向/端点/极值。"""

    def __init__(self, i: int, direction: str = "up", confirmed: bool = True):
        self.start_dt = T0 + timedelta(hours=4 * i)
        self.end_dt = T0 + timedelta(hours=4 * (i + 1))
        self.start_px = 90.0 + i
        self.end_px = 95.0 + i
        self.high = 100.0 + i
        self.low = 80.0 + i
        self.direction = direction
        self.confirmed = confirmed


def _fake_zs(**overrides):
    """旧版 SegmentZS 的最小字段（不依赖 engine 新增字段）。"""
    base = dict(
        direction="down", zd=90.0, zg=100.0, gg=105.0, dd=85.0,
        sdt=T0, edt=T0 + timedelta(hours=8),
        seg_indices=(0, 1, 2), n_seg=3,
        upgraded=False, expanded=False, expands_next=False,
        tentative=False, formal=True, exited=True, state="confirmed",
        enter_idx=0, leave_idx=25, pending_leave_idx=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _fake_engine(seg_n: int = 27, zss: list | None = None):
    return SimpleNamespace(
        seg_list=[FakeSeg(i, "up" if i % 2 == 0 else "down") for i in range(seg_n)],
        seg_zs_list=zss if zss is not None else [_fake_zs()],
        bars=[object()] * 10,
        last_dt=T0 + timedelta(hours=4 * seg_n),
    )


def _fake_audit_rows(seg_n: int = 27, unassigned=(25, 26)):
    """模拟 engine 侧 audit_segment_roles 的返回（每段一个 dict）。"""
    rows = []
    for i in range(seg_n):
        if i in unassigned:
            roles = {"unassigned"}
        elif i < 3:
            roles = {"body", "enter"} if i == 0 else {"body"}
        elif i == 3:
            roles = {"extension", "leave_candidate"}
        else:
            roles = {"body"}
        rows.append({"i": i, "roles": roles})
    return rows


# ---------------------------------------------------------------- 1) 新字段 + 2) 旧对象兼容
def test_serialize_seg_zs_new_fields():
    z = _fake_zs(
        body_indices=(0, 1, 2), extension_indices=(3, 4),
        leave_candidates=(25,), pending_leave=26, open_indices=(27,),
        leave_connection=(25, 26), enter_idx=0,
    )
    out = ser.serialize_seg_zs(_fake_engine(zss=[z]))[0]
    assert out["body"] == [0, 1, 2]
    assert out["ext"] == [3, 4]
    assert out["leaveCandidates"] == [25]
    assert out["open"] == [27]
    assert out["leaveConn"] == [25, 26]
    assert out["enter"] == 0
    # 旧字段语义保持：pendingLeave 仍是 bool；新原始下标进 pendingLeaveIdx
    assert out["pendingLeave"] is False
    assert out["pendingLeaveIdx"] == 26
    # 旧字段全部还在
    for key in ("i", "dir", "zg", "zd", "t0", "t1", "n", "gg", "dd",
                "upgraded", "expanded", "expandsNext", "tentative",
                "formal", "exited"):
        assert key in out, f"旧字段 {key} 丢失"


def test_serialize_seg_zs_old_object_compat():
    """engine 侧新字段未就绪：旧对象 → 新字段空/None，旧字段不受影响。"""
    out = ser.serialize_seg_zs(_fake_engine(zss=[_fake_zs(pending_leave_idx=7)]))[0]
    assert out["body"] == []
    assert out["ext"] == []
    assert out["leaveCandidates"] == []
    assert out["open"] == []
    assert out["leaveConn"] == []
    assert out["enter"] == 0          # 旧字段 enter_idx 本就存在
    assert out["pendingLeave"] is True   # 旧字段：旧 pending_leave_idx=7
    assert out["pendingLeaveIdx"] == 7   # 新字段回落旧值（同为悬置段语义）


def test_serialize_seg_zs_dirty_indices_are_tolerated():
    z = _fake_zs(body_indices=(0, "x", 2), extension_indices=None,
                 leave_candidates=("3", 4))
    out = ser.serialize_seg_zs(_fake_engine(zss=[z]))[0]
    assert out["body"] == [0, 2]          # 非法元素跳过
    assert out["ext"] == []               # None → []
    assert out["leaveCandidates"] == [3, 4]


# ---------------------------------------------------------------- 3) segRoles 归一化
def test_seg_roles_from_engine_audit(monkeypatch):
    monkeypatch.setattr(segment_zs, "audit_segment_roles",
                        lambda segs, zss: _fake_audit_rows(), raising=False)
    data = ser.serialize_seg_roles(_fake_engine())
    assert data["available"] is True
    rows = data["items"]
    assert [r["i"] for r in rows] == list(range(27))
    assert rows[25]["roles"] == ["unassigned"]
    assert rows[26]["roles"] == ["unassigned"]
    # 角色顺序固定（enter 在 body 前），且 start/end 为 Unix 秒、dir 从段对象补
    assert rows[0]["roles"] == ["enter", "body"]
    assert isinstance(rows[0]["start"], int) and isinstance(rows[0]["end"], int)
    assert rows[0]["dir"] in ("up", "down")


def test_seg_roles_accepts_tuple_and_dict_and_dataclass(monkeypatch):
    class AuditRow:
        def __init__(self, i, roles):
            self.i = i
            self.roles = roles

    for fake in (
        lambda segs, zss: [(0, ("body", "enter")), (1, ["unassigned"])],
        lambda segs, zss: {0: {"body"}, 1: {"pending", "leave_candidate"}},
        lambda segs, zss: [AuditRow(0, {"extension"}), AuditRow(1, {"open"})],
    ):
        monkeypatch.setattr(segment_zs, "audit_segment_roles", fake, raising=False)
        data = ser.serialize_seg_roles(_fake_engine(seg_n=3))
        assert data["available"] is True
        assert len(data["items"]) == 2
        assert data["items"][0]["i"] == 0
        assert data["items"][1]["i"] == 1


def test_seg_roles_degrades_when_audit_missing(monkeypatch):
    monkeypatch.setattr(segment_zs, "audit_segment_roles", None, raising=False)
    data = ser.serialize_seg_roles(_fake_engine())
    assert data == {"items": [], "available": False}


def test_seg_roles_degrades_when_audit_raises(monkeypatch):
    def boom(segs, zss):
        raise RuntimeError("engine 内部错误")

    monkeypatch.setattr(segment_zs, "audit_segment_roles", boom, raising=False)
    data = ser.serialize_seg_roles(_fake_engine())
    assert data == {"items": [], "available": False}


# ---------------------------------------------------------------- 4) build_payload（/api/structures）
def test_build_payload_includes_seg_roles(monkeypatch):
    """`/api/structures` 顶层 segRoles 由 build_payload 组装（其余层用桩替换）。"""
    monkeypatch.setattr(segment_zs, "audit_segment_roles",
                        lambda segs, zss: _fake_audit_rows(seg_n=5, unassigned=(4,)),
                        raising=False)
    empty = lambda engine: []  # noqa: E731
    for name in ("serialize_fx", "serialize_bi", "serialize_fakebi", "serialize_zs",
                 "serialize_seg", "serialize_hl_zs", "serialize_signals",
                 "serialize_seg_div", "serialize_windows",
                 "serialize_trend"):
        monkeypatch.setattr(ser, name, empty)
    monkeypatch.setattr(ser, "serialize_macd",
                        lambda engine: {"t": [], "dif": [], "hist": []})
    monkeypatch.setattr(ser, "_serialize_trend_overlay",
                        lambda *a, **k: ([], [], {}))
    monkeypatch.setattr(ser, "rev_of", lambda engine: 7)

    engine = _fake_engine(seg_n=5)
    payload = ser.build_payload(engine)
    assert payload["segRolesAvailable"] is True
    assert [r["i"] for r in payload["segRoles"]] == [0, 1, 2, 3, 4]
    assert payload["segRoles"][4]["roles"] == ["unassigned"]
    assert payload["counts"]["segRoles"] == 5
    # 旧字段照常存在（不改既有 API 语义）
    for key in ("rev", "bars", "last_dt", "segZs", "flags", "counts"):
        assert key in payload


# ---------------------------------------------------------------- 4.5) 真实 engine 对象联调
def test_serialize_real_segment_zs_defaults_empty():
    """真实 SegmentZS（直接构造、旧调用方式）→ 新字段默认空，旧字段完整。"""
    from segment_zs import SegmentZS

    z = SegmentZS(direction="down", zd=90.0, zg=100.0, sdt=T0,
                  edt=T0 + timedelta(hours=8), seg_indices=(0, 1, 2), n_seg=3)
    out = ser.serialize_seg_zs(_fake_engine(zss=[z]))[0]
    assert out["body"] == [] and out["ext"] == [] and out["leaveCandidates"] == []
    assert out["open"] == [] and out["leaveConn"] == [] and out["pendingLeaveIdx"] is None
    assert out["n"] == 3 and out["dir"] == "down"


def test_seg_roles_with_real_engine_audit():
    """不 monkeypatch：用 engine 真实的 audit_segment_roles 验证归一化/时间戳。"""
    from segment_zs import SegmentZS

    segs = [FakeSeg(i) for i in range(4)]
    z = SegmentZS(direction="down", zd=90.0, zg=100.0, sdt=T0,
                  edt=T0 + timedelta(hours=8), seg_indices=(0, 1, 2), n_seg=3,
                  enter_idx=0, leave_idx=3, body_indices=(0, 1, 2),
                  extension_indices=(3,), leave_connection=(3,))
    data = ser.serialize_seg_roles(SimpleNamespace(seg_list=segs, seg_zs_list=[z]))
    assert data["available"] is True
    rows = data["items"]
    assert [r["i"] for r in rows] == [0, 1, 2, 3]
    assert rows[0]["roles"] == ["enter", "body"]
    assert rows[3]["roles"] == ["extension", "leave", "leave_connection"]
    assert isinstance(rows[0]["start"], int) and isinstance(rows[0]["end"], int)
    assert rows[0]["dir"] in ("up", "down")


# ---------------------------------------------------------------- 5) inspect 脚本
def _load_inspect_module():
    path = ROOT / "scripts" / "inspect_seg_roles.py"
    spec = importlib.util.spec_from_file_location("inspect_seg_roles_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_inspect_script_json_explains_unassigned(monkeypatch, capsys):
    mod = _load_inspect_module()
    engine = _fake_engine(seg_n=27)
    monkeypatch.setattr(mod, "_load_engine", lambda sym, iv, bars: engine)
    monkeypatch.setattr(segment_zs, "audit_segment_roles",
                        lambda segs, zss: _fake_audit_rows(27, (25, 26)),
                        raising=False)

    rc = mod.main(["BTCUSDT", "4h", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["symbol"] == "BTCUSDT" and data["interval"] == "4h"
    assert data["segments"] == 27
    assert data["segRolesAvailable"] is True
    assert data["unassigned"] == [25, 26]
    assert data["unassignedSource"] == "audit"
    assert [d["i"] for d in data["unassignedDetail"]] == [25, 26]
    assert data["unassignedDetail"][0]["dir"] in ("up", "down")
    # ZS 角色表字段齐全
    zs = data["zs"][0]
    for key in ("i", "body", "ext", "leaveCandidates", "pending", "open",
                "leaveConn", "enter"):
        assert key in zs


def test_inspect_script_fallback_when_audit_missing(monkeypatch, capsys):
    mod = _load_inspect_module()
    # 旧 engine：只有 seg_indices，25/26 不被任何中枢引用
    zss = [_fake_zs(seg_indices=tuple(range(0, 25)),
                     enter_idx=None, leave_idx=None, pending_leave_idx=None)]
    monkeypatch.setattr(mod, "_load_engine",
                        lambda sym, iv, bars: _fake_engine(seg_n=27, zss=zss))
    monkeypatch.setattr(segment_zs, "audit_segment_roles", None, raising=False)

    rc = mod.main(["BTCUSDT", "4h", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["segRolesAvailable"] is False
    assert data["segRoles"] == []
    assert data["unassignedSource"] == "seg_indices_fallback"
    assert 25 in data["unassigned"] and 26 in data["unassigned"]


def test_inspect_script_text_mode(monkeypatch, capsys):
    mod = _load_inspect_module()
    monkeypatch.setattr(mod, "_load_engine",
                        lambda sym, iv, bars: _fake_engine(seg_n=27))
    monkeypatch.setattr(segment_zs, "audit_segment_roles",
                        lambda segs, zss: _fake_audit_rows(27, (25, 26)),
                        raising=False)
    assert mod.main(["BTCUSDT", "4h"]) == 0
    out = capsys.readouterr().out
    assert "未分配段" in out
    assert "25" in out and "26" in out
    assert "[ZS1]" in out


def test_inspect_script_rejects_bad_interval(monkeypatch, capsys):
    mod = _load_inspect_module()
    assert mod.main(["BTCUSDT", "bogus"]) == 2
    err = capsys.readouterr().err
    assert "不支持的周期" in err


def test_inspect_script_load_failure(monkeypatch, capsys):
    mod = _load_inspect_module()

    def boom(sym, iv, bars):
        raise RuntimeError("network down")

    monkeypatch.setattr(mod, "_load_engine", boom)
    assert mod.main(["BTCUSDT", "4h"]) == 1
    err = capsys.readouterr().err
    assert "构建引擎失败" in err
