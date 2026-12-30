"""段→中枢「角色时间线」+ 离开段集合背驰（SEG-ROLES-CONTRACT）engine 回归测试。

覆盖契约 §1/§2：
- SegmentZS 新字段（body/extension/leave_candidates/pending_leave/open_indices/
  leave_connection/role_audit）由 v2 `_build` 填充，旧字段语义不变；
- 相邻 A/B 用 `connection_span` 填 `A.leave_connection`（含 B.enter，A.leave==B.enter
  时只出现一次，身份可重叠、不互删）；
- `audit_segment_roles` 每段角色集合（同段可多角色；未分配段标 unassigned，不凭空消失）；
- `SegmentDivergenceResult.leave_segments_idx/leave_direction`；
- area_out 只累加 span 内与进入段同向的段（反向段不计、虚拟段参与、不重复计算），
  无 span 回退旧口径（合成连接段面积 + P3 尾部延伸）。

全部用**合成K线**（确定性波形、无网络）构建真实引擎，不写库/不联网。
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from czsc import Freq, RawBar

import config
import segment_divergence
import segment_zs
from chanlun_engine import ChanlunEngine

SYMBOL = "TESTUSDT"
INTERVAL = "15m"
T0 = datetime(2026, 1, 1)


def _make_bars(n: int = 4000) -> list[RawBar]:
    """确定性合成K线：震荡→离开→再震荡→再离开 的 1200 根循环。

    该波形能让四结构状态机(v2)稳定产出 **多个段中枢**（实测 n=4000 → 4 个 zs、
    48 段），从而是"相邻 A/B 连接段 / 角色时间线"测试的必要夹具。
    """
    bars: list[RawBar] = []
    price = 100.0
    for i in range(n):
        pos = i % 1200
        if pos < 400:                       # 震荡（形成中枢本体+延伸）
            price += 1.1 * math.sin(i / 2.2)
        elif pos < 700:                     # 单边离开（产生确定离开段）
            price += 0.35 + 0.15 * math.sin(i / 3.0)
        elif pos < 900:                     # 次级震荡（形成下一个中枢）
            price += 0.77 * math.sin(i / 2.2)
        else:                               # 反向离开
            price -= 0.35 + 0.15 * math.sin(i / 3.0)
        o = price - 0.1 * math.sin(i / 5.0)
        c = price + 0.1 * math.sin(i / 5.0)
        h = max(o, c) + 0.3 + 0.1 * abs(math.sin(i / 4.0))
        low = min(o, c) - 0.3 - 0.1 * abs(math.sin(i / 4.0))
        bars.append(RawBar(
            symbol=SYMBOL, dt=T0 + timedelta(minutes=15 * i), freq=Freq.F15,
            open=o, close=c, high=h, low=low, vol=10.0 + (i % 7),
            amount=(10.0 + i % 7) * c,
        ))
    return bars


def _set_config(monkeypatch) -> None:
    """显式固定与「段体系 + 四结构状态机(v2)」相关的开关，避免测试受 .env 漂移影响。"""
    for key, value in (
            ("SYS_SEGMENT_ENABLED", True), ("SYS_CHANLUN_ENABLED", True),
            ("SEG_ZS_STATE_MACHINE", True), ("SEG_ZS_EXITED_ONLY", False),
            ("SEG_ZS_REQUIRE_ENTER", True), ("SEG_ZS_ENTER_MUST_OVERLAP", True),
            ("SEG_TENTATIVE_ENABLED", False), ("SEG_SEG_CONNECTION", True),
            # 2026-12-12 R95 生产切 SEG_LAYERED=1 后，本夹具必须显式退回单一口径，
            # 否则走分层（feature_seq+race）中枢数从 4 → 1，§1 断言全崩。
            ("SEG_LAYERED", False)):
        monkeypatch.setattr(config, key, value)


@pytest.fixture()
def engine(monkeypatch) -> ChanlunEngine:
    _set_config(monkeypatch)
    monkeypatch.setattr(config, "SEG_EXT_IN_AREA", False)   # 便于断言纯段面积
    eng = ChanlunEngine(SYMBOL, INTERVAL, _make_bars())
    assert len(eng.seg_list) >= 6, "合成数据段数不足，测试失去意义"
    assert len(eng.seg_zs_list) >= 2, "合成数据段中枢不足，无法验证相邻连接段"
    return eng


# ===========================================================================
# §1 数据模型：v2 角色字段 + 旧字段语义不变
# ===========================================================================
def test_v2_zs_role_fields_populated(engine):
    zss = engine.seg_zs_list
    segs = engine.seg_list
    assert zss, "无段中枢"
    for zs in zss:
        body = tuple(getattr(zs, "body_indices", ()))
        ext = tuple(getattr(zs, "extension_indices", ()))
        open_idx = tuple(getattr(zs, "open_indices", ()))
        assert len(body) >= 3, f"body_indices 应含本体三段：{body}"
        for idx in body + ext + open_idx:
            assert 0 <= int(idx) < len(segs)
            assert int(idx) in set(zs.seg_indices), (
                f"角色段 {idx} 必须仍属于成员 seg_indices={zs.seg_indices}")
        assert set(body) <= set(zs.seg_indices)
        assert set(ext) <= set(zs.seg_indices)
        pending = getattr(zs, "pending_leave", None)
        assert pending is None or (isinstance(pending, int)
                                   and 0 <= pending < len(segs))
        # leave_candidates：越过 [dd,gg] 的段；必然 ⊆ extension（契约允许重叠）
        candidates = tuple(getattr(zs, "leave_candidates", ()))
        assert set(candidates) <= set(ext)
        # 同段允许多角色：候选段同时也是 extension（不互删）
        for idx in candidates:
            assert idx in set(ext)
        # role_audit 与本中枢角色映射一致
        audit = tuple(getattr(zs, "role_audit", ()))
        assert audit, "role_audit 应已填充"
        assert dict(audit) == {i: tuple(r)
                               for i, r in segment_zs._role_map_of(zs).items()}


def test_old_field_semantics_unchanged(engine):
    """新字段不得改变旧字段语义（n_seg/state/formal/exited/成员范围）。"""
    segs = engine.seg_list
    for zs in engine.seg_zs_list:
        idxs = tuple(zs.seg_indices)
        assert zs.n_seg == len(idxs), f"n_seg 语义被改：{zs.n_seg} vs {len(idxs)}"
        assert zs.upgraded == (len(idxs) >= segment_zs.UPGRADE_SEG_COUNT)
        assert zs.formal == (zs.state == "confirmed")
        assert zs.exited == (zs.leave_idx is not None)
        # 2026-11-15 R53：离开段是独立元素，不得出现在成员/延伸索引里
        if zs.leave_idx is not None:
            assert zs.leave_idx not in set(idxs)
            assert zs.leave_idx not in set(zs.extension_indices)
        # body_end_idx = 成员末段（leave 已不在成员内）
        if zs.leave_idx is not None:
            assert zs.body_end_idx == idxs[-1]
        # tentative 与成员段确认状态一致（无虚拟段开关时恒 False）
        assert zs.tentative is False
        assert all(int(i) < len(segs) for i in idxs)


def test_adjacent_zss_leave_connection(engine):
    """相邻 A/B：A.leave_connection = [A.leave_idx .. B.enter_idx]（连续、含 B.enter）。"""
    zss = engine.seg_zs_list
    pairs = 0
    for i in range(len(zss) - 1):
        span = segment_zs.connection_span(zss, i)
        conn = tuple(getattr(zss[i], "leave_connection", ()))
        if span is None:
            assert conn == ()
            continue
        pairs += 1
        lo, hi = span
        assert conn == tuple(range(lo, hi + 1)), (
            f"A/B[{i}] leave_connection 应覆盖连续区间 [{lo},{hi}]，实际 {conn}")
        assert len(conn) == len(set(conn)), "离开段集合不得含重复段"
        # 含 A 的离开段与 B 的进入段；A.leave==B.enter 时只出现一次
        assert zss[i].leave_idx in conn
        assert zss[i + 1].enter_idx in conn
        if zss[i].leave_idx == zss[i + 1].enter_idx:
            assert conn.count(zss[i].leave_idx) == 1
        # role_audit 同步体现 leave_connection 角色（身份不互删）
        audit = dict(getattr(zss[i], "role_audit", ()))
        for idx in conn:
            assert "leave_connection" in audit.get(idx, ()), (
                f"role_audit 缺 leave_connection 角色：idx={idx}")
    assert pairs >= 1, "合成数据没有相邻中枢对，无法验证连接段"


def test_v2_leave_outside_members_and_candidates(monkeypatch):
    """R53：v2 的 leave 是独立元素，不再进入成员/延伸/候选。"""
    _set_config(monkeypatch)
    monkeypatch.setattr(config, "SEG_EXT_IN_AREA", False)
    eng = ChanlunEngine(SYMBOL, INTERVAL, _make_bars(3200))
    checked = 0
    for z in eng.seg_zs_list:
        if z.leave_idx is None:
            continue
        checked += 1
        assert z.leave_idx not in set(z.seg_indices)
        assert z.leave_idx not in set(z.extension_indices)
        assert z.n_seg == len(z.seg_indices)
        assert z.leave_candidates == ()
        # 中枢最后成员不是 leave
        assert z.seg_indices[-1] != z.leave_idx
    assert checked >= 1, "夹具没有 leave 中枢，测试失效"


def test_audit_segment_roles_no_holes(engine):
    """audit 对每个段给出非空角色集合；未分配段显式 unassigned（不凭空消失）。"""
    segs = engine.seg_list
    zss = engine.seg_zs_list
    rows = segment_zs.audit_segment_roles(segs, zss)
    assert len(rows) == len(segs)
    allowed = set(segment_zs._ROLE_ORDER)
    referenced: set[int] = set()
    for zs in zss:
        referenced |= set(segment_zs._role_map_of(zs))
    for row in rows:
        i = row["i"]
        roles = row["roles"]
        assert 0 <= i < len(segs)
        assert roles, f"段 {i} 角色集合为空（违反『不得凭空消失』）"
        assert set(roles) <= allowed
        assert "unassigned" not in roles or len(roles) == 1
        if i not in referenced:
            assert roles == ["unassigned"]
        assert row["dir"] == segs[i].direction
        assert row["start"] == segs[i].start_dt
        assert row["end"] == segs[i].end_dt
    # 至少有一部分段被中枢引用（否则审计无意义）
    assert any("unassigned" not in r["roles"] for r in rows)


def test_audit_backward_compatible_with_old_zs():
    """旧对象（只有 seg_indices / enter_idx）不得让审计丢段/报错。"""
    segs = [
        SimpleNamespace(start_dt=T0 + timedelta(hours=i),
                        end_dt=T0 + timedelta(hours=i + 1), direction="up")
        for i in range(5)
    ]
    old_zs = segment_zs.SegmentZS(
        direction="up", zd=1.0, zg=2.0, sdt=segs[0].start_dt,
        edt=segs[0].end_dt, seg_indices=(0, 1, 2), n_seg=3,
        enter_idx=None, leave_idx=None)
    rows = segment_zs.audit_segment_roles(segs, [old_zs])
    assert [r["roles"] for r in rows] == [
        ["body"], ["body"], ["body"], ["unassigned"], ["unassigned"]]
    assert segment_zs.audit_segment_roles([], []) == []


# ===========================================================================
# §2 离开段集合与背驰力度
# ===========================================================================
def _mixed_direction_span(engine) -> tuple[tuple[int, int], str]:
    """找一个包含反向段的 span（k, k+1），返回方向取 segs[k].direction。"""
    segs = engine.seg_list
    for k in range(len(segs) - 1):
        if segs[k].direction != segs[k + 1].direction:
            return (k, k + 1), segs[k].direction
    raise AssertionError("合成数据没有相邻反向段，无法构造混合方向 span")


def test_span_area_only_counts_same_direction(engine):
    """area_out 只累加与进入段同向的段：反向段（即使有 MACD 面积）不计入。"""
    segs = engine.seg_list
    span, direction = _mixed_direction_span(engine)
    lo, hi = span
    same = [k for k in range(lo, hi + 1) if segs[k].direction == direction]
    other = [k for k in range(lo, hi + 1) if segs[k].direction != direction]
    assert same and other, "span 必须同时含同向/反向段才具敏感性"

    area, _n, idxs = engine._seg_span_leave_area(segs, span, direction)
    expected = sum(engine._seg_macd_area(segs[k])[0] for k in same)
    all_area = sum(engine._seg_macd_area(segs[k])[0] for k in range(lo, hi + 1))
    # 2026-11-19 R71：leave_segments_idx 只含**真正参与力度**的同向段，
    # 反向回抽段不再被标成离开段（图上不会再出现「下跌中枢里的 up 离开段」）。
    assert idxs == tuple(same), "离开段集合必须与同向参与段完全一致"
    assert area == pytest.approx(expected, abs=1e-9)
    # 敏感性：反向段必须有面积，否则本条无法区分新旧口径
    other_area = sum(engine._seg_macd_area(segs[k])[0] for k in other)
    assert other_area > 0, "反向后段面积应 >0（否则测试无法证明过滤生效）"
    assert area < all_area


def test_span_area_virtual_segment_participates(engine):
    """虚拟段（confirmed=False）不做过滤、照常参与同向累加。"""
    segs = list(engine.seg_list)
    span, direction = _mixed_direction_span(engine)
    lo, hi = span
    base, _n, _idx = engine._seg_span_leave_area(segs, span, direction)
    # 把 span 内一个同向段替换成 confirmed=False 的虚拟段副本（其余字段不变）
    same = [k for k in range(lo, hi + 1) if segs[k].direction == direction]
    k = same[0]
    virtual = SimpleNamespace(
        direction=segs[k].direction, start_dt=segs[k].start_dt,
        end_dt=segs[k].end_dt, high=segs[k].high, low=segs[k].low,
        bi_indices=segs[k].bi_indices, confirmed=False,
        kind="provisional")
    segs_v = list(segs)
    segs_v[k] = virtual
    area_v, _n2, _idx2 = engine._seg_span_leave_area(segs_v, span, direction)
    assert area_v == pytest.approx(base, abs=1e-9), "虚拟段应参与同一方向累加"


def test_span_area_no_double_count_single_segment(engine):
    """A.leave == B.enter 的退化 span (k,k)：该段只算一次。"""
    segs = engine.seg_list
    k = len(segs) // 2
    area, _n, idxs = engine._seg_span_leave_area(
        segs, (k, k), segs[k].direction)
    assert idxs == (k,)
    assert area == pytest.approx(engine._seg_macd_area(segs[k])[0], abs=1e-9)


def test_legacy_leave_area_preserved(engine, monkeypatch):
    """无 span 回退旧口径：合成连接段面积 + P3 尾部延伸（开关控制）。"""
    leave = engine.seg_list[len(engine.seg_list) // 2]
    base, _n = engine._seg_macd_area(leave)
    engine._seg_tail_area = lambda _seg: 3.5      # type: ignore[method-assign]
    monkeypatch.setattr(config, "SEG_EXT_IN_AREA", True)
    total, _n2, ext = engine._seg_legacy_leave_area(leave)
    assert ext == pytest.approx(3.5)
    assert total == pytest.approx(base + 3.5)
    monkeypatch.setattr(config, "SEG_EXT_IN_AREA", False)
    total2, _n3, ext2 = engine._seg_legacy_leave_area(leave)
    assert ext2 == 0.0
    assert total2 == pytest.approx(base)          # 关闭延伸 = 旧旧口径


def test_segment_divergence_result_has_leave_fields(engine):
    """结果对象必有 leave_segments_idx / leave_direction（含提前返回/默认路径）。"""
    res = engine.check_segment_divergence()
    assert hasattr(res, "leave_segments_idx")
    assert hasattr(res, "leave_direction")
    assert isinstance(res.leave_segments_idx, tuple)
    assert res.leave_direction in (None, "up", "down")
    # 直接构造（segment_divergence 的默认路径）同样可读（类属性兜底）
    empty = segment_divergence.SegmentDivergenceResult(has_divergence=False)
    assert empty.leave_segments_idx == ()
    assert empty.leave_direction is None
    # 2026-11-15 Lead 整合：已内联为正式 dataclass 字段（不再用类属性桥接）
    assert "leave_segments_idx" in segment_divergence.SegmentDivergenceResult.__dataclass_fields__
    assert "leave_direction" in segment_divergence.SegmentDivergenceResult.__dataclass_fields__


def test_engine_divergence_smoke_with_span_path(monkeypatch):
    """真实引擎逐根更新 + 判段背驰：走连接段路径不抛错，结果字段类型稳定。"""
    for key, value in (
            ("SYS_SEGMENT_ENABLED", True), ("SYS_CHANLUN_ENABLED", True),
            ("SEG_ZS_STATE_MACHINE", True), ("SEG_ZS_EXITED_ONLY", False),
            ("SEG_TENTATIVE_ENABLED", True), ("SEG_SEG_CONNECTION", True),
            ("SEG_EXT_IN_AREA", True)):
        monkeypatch.setattr(config, key, value)
    bars = _make_bars()
    eng = ChanlunEngine(SYMBOL, INTERVAL, bars[:3000])
    res = None
    for bar in bars[3000:]:
        if not eng.update(bar):
            continue
        res = eng.check_segment_divergence()
        assert isinstance(res.leave_segments_idx, tuple)
        assert res.leave_direction in (None, "up", "down")
        if res.has_divergence:
            assert res.leave_segments_idx, "背驰成立时离开段集合不应为空"
            assert res.leave_direction in ("up", "down")
            assert res.area_out >= 0.0 and res.area_in >= 0.0
    assert res is not None


def test_central_body_extension_members_disjoint(engine):
    """R65：本体+延伸的原始段成员必须互斥；中枢左右边界不能重叠。"""
    seen: set[int] = set()
    for z in engine.seg_zs_list:
        members = {int(x) for x in z.seg_indices}
        assert not (members & seen), (
            f"段 {members & seen} 同时属于多个中枢的本体/延伸：{z.sdt}")
        seen |= members


def test_central_time_ranges_disjoint(engine):
    """R83：中枢的左右边界不得重叠（除非不同级别）。

    实测 KORUUSDT 15m：ZS2 ext 含更靠后的段 → 箱体跨到 ZS3 成立之后，
    与 ZS3 横向重叠。修复后必须满足 prev.edt <= next.sdt。
    """
    zss = engine.seg_zs_list
    assert len(zss) >= 1
    for a, b in zip(zss, zss[1:], strict=False):
        assert a.edt <= b.sdt, (
            f"中枢时间重叠：{a.sdt}~{a.edt} 与 {b.sdt}~{b.edt}"
            f"（members {a.seg_indices} / {b.seg_indices}）")
