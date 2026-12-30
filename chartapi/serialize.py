"""引擎结构 → JSON（只读）。

口径铁律：**与面板 `chart.py` 同源**取用引擎访问器 + 同一条显示口径——
  · 分型 = 仅"构成笔端点"的分型（`chart.py::_add_fx_markers` 降噪口径）
  · 笔   = 过 `CHART_BI_MIN_AMP_PCT` 幅度阈值后的笔（`chart.py::_add_bi_layer._amp_ok`）
  · 笔中枢 = `_mark_expanded_zs(valid_zs_list)`（**真实**有效中枢 + 扩张标记；
             2026-09-29 P1-1 前是 `_merge_expanded_zs` 的合并包络）
  · 中枢方向 = `_zs_direction(z)`（内部构造方向，非趋势方向）
  · 信号 = `check_divergence/check_buy_point/check_sell_point/check_segment_*`
  · 段背驰三角 = `check_segment_divergence()`（含 暂定/共振/片区确认 后缀）
所以前端图层与 Plotly 图**同结构、同取舍**，可逐元素对拍（见 `scripts/replay_compare.py`）。

时间统一 naive UTC → Unix 秒（整数），与 `/api/klines` 的 `t` 同口径。

覆盖：fx / bi / zs / seg / segZs / segRoles / hlZs / macd / signals / segDiv / windows / trend / flags。
（「已作废点」(broken) 属面板回放逻辑 + SQLite 历史，暂未纳入 —— 见 DECISIONS D9。）
"""
from __future__ import annotations

import calendar
import zlib
from datetime import datetime
from typing import Any

from czsc import Direction

import config

from . import kinds

# 一次性提示（见 `serialize_fakebi`）：refined 口径下「次级别笔」层必然为空
# —— 只记一次日志，避免每帧刷新刷屏。用 set 而非 bool 是为了免一次 global 声明。
_fakebi_empty_warned: set[bool] = set()

_STR_FMT = "%Y-%m-%d %H:%M:%S"


def ts(dt: datetime | str | None) -> int | None:
    """naive UTC datetime（或 "YYYY-MM-DD HH:MM:SS" 字符串）→ Unix 秒（整数）。

    必须按 UTC 解释（`calendar.timegm`），不能用 `dt.timestamp()`（后者按本地时区，
    会整体偏移时区差）。前端 lightweight-charts 的 `time` 直接吃该秒值。
    """
    if dt is None:
        return None
    if isinstance(dt, str):
        try:
            dt = datetime.strptime(dt, _STR_FMT)
        except ValueError:
            return None
    if not isinstance(dt, datetime):
        return None
    return int(calendar.timegm(dt.timetuple()))


def _f(v) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _bi_amp_threshold() -> float:
    """笔幅度阈值（%）。对齐 `config.CHART_BI_MIN_AMP_PCT`。"""
    try:
        return float(getattr(config, "CHART_BI_MIN_AMP_PCT", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _amp_ok(p0: float, p1: float, thr: float) -> bool:
    """笔幅度过滤（**逐字对齐** chart.py::_add_bi_layer 内的 `_amp_ok`）。"""
    if not thr or thr <= 0:
        return True
    lo = min(p0, p1)
    if lo <= 0:
        return True
    return abs(p1 - p0) / lo * 100.0 >= thr


# ---------------------------------------------------------------- 结构层
def serialize_fx(engine) -> list[dict]:
    """分型（**仅"构成笔端点"的分型**）。

    口径对齐 `chart.py::_add_fx_markers`（P2-2 降噪）：全量分型密集处会糊成一片，
    真正有结构意义的分型恰好是笔的端点，故只保留在 `bi.fx_a/fx_b` 中出现过的 dt。
    """
    keep: set = set()
    for b in engine.bi_list:
        for fx in (getattr(b, "fx_a", None), getattr(b, "fx_b", None)):
            dt = getattr(fx, "dt", None)
            if dt is not None:
                keep.add(dt)
    return [
        {"t": ts(f["dt"]), "p": float(f["price"]), "type": f["kind"]}
        for f in engine.fractals()
        if f["dt"] in keep
    ]


def serialize_bi(engine) -> list[dict]:
    """笔：端点、方向、区间极值、MACD 力度面积（**已过幅度阈值**）。"""
    thr = _bi_amp_threshold()
    out: list[dict] = []
    idx = 0
    for bi in engine.bi_list:
        idx += 1
        is_up = bi.direction == Direction.Up
        try:
            a = {"t": ts(bi.fx_a.dt), "p": float(bi.fx_a.fx)}
            b = {"t": ts(bi.fx_b.dt), "p": float(bi.fx_b.fx)}
        except Exception:  # noqa: BLE001  端点分型缺失时退回方向极值
            a = {"t": ts(bi.sdt), "p": float(bi.low if is_up else bi.high)}
            b = {"t": ts(bi.edt), "p": float(bi.high if is_up else bi.low)}
        if not _amp_ok(a["p"], b["p"], thr):
            continue
        try:
            area, _n = engine.bi_macd_area(bi)
        except Exception:  # noqa: BLE001
            area = None
        out.append({
            "i": idx,                      # 序号沿用**引擎原始下标**（面板同理）
            "dir": "up" if is_up else "down",
            "a": a, "b": b,
            "sdt": ts(bi.sdt), "edt": ts(bi.edt),
            "high": float(bi.high), "low": float(bi.low),
            "macdArea": _f(area),
        })
    return out


def serialize_zs(engine) -> list[dict]:
    """笔中枢（**真实**有效中枢 + 扩张标记 + 引擎方向谓词）。

    2026-09-29 P1-1：改用 `_mark_expanded_zs` —— 展示**真实箱体**（不再展示合并后的
    包络），扩张关系由 `expanded` / `expandsNext` 字段承载（前端可选消费；
    原文第 20 课：扩张是"原中枢仍在"的层级标注，非替换）。
    """
    marked = engine._mark_expanded_zs(engine.valid_zs_list)
    out: list[dict] = []
    for i, z in enumerate(marked, start=1):
        is_up = engine._zs_direction(z) == Direction.Up
        out.append({
            "i": i,
            "dir": "up" if is_up else "down",
            "zg": float(z.zg), "zd": float(z.zd),
            "t0": ts(z.sdt), "t1": ts(z.edt),
            "n": len(z.bis),
            "expanded": bool(getattr(z, "expanded", False)),
            "expandsNext": bool(getattr(z, "expands_next", False)),
        })
    return out


def serialize_fakebi(engine) -> list[dict]:
    """**次级别笔**（`BI.fake_bis`）—— 「笔的内部分型连接得到的近似次级别笔」。

    为什么需要它（用户 2026-09-25 报障：一条笔跨了整片震荡）：
        本系统成笔要求「顶底分型**不共用K线**」+ 无包含K线数 ≥ `min_bi_len`(6)。在密集震荡区，
        相邻分型大多只隔 1~5 根 → **谁都成不了笔** → 整片震荡被**一笔吞掉**
        （实测 BTCUSDT 15m 笔#415 跨 104 根、内含 32 个分型、仅 3 对间隔 ≥6）。
        czsc 已把被吞掉的摆动算成 `fake_bis`，直接暴露即可（全量 416 笔 → 1688 个）。

    **纯显示层**：只读引擎现成字段，不参与信号/段/中枢判定，也不回写引擎。
    端点价取 `low/high`（上笔 low→high、下笔 high→low）—— 与笔的端点口径一致（分型极值）。

    ⚠️ **只在 `BI_ENGINE == "czsc"` 时有数据**：该层来自 czsc 的 `BI.fake_bis`，
    自研笔（`refined`）的 `Bi` 没有这个属性 ⇒ 这里会**静默返回空表**（不报错）。
    用户 2026-09-26 决定不补（"不参与段的决策就不用补"），故保持空层 + 日志提示。
    详见 `docs/02-审查与审计/自研笔迁移完成度评估_2026-09-26.md`。
    """
    out: list[dict] = []
    n = 0
    for bi in engine.bi_list:
        try:
            fbs = list(getattr(bi, "fake_bis", None) or [])
        except Exception:                                   # noqa: BLE001
            continue
        for f in fbs:
            n += 1
            t0, t1 = ts(getattr(f, "sdt", None)), ts(getattr(f, "edt", None))
            hi, lo = _f(getattr(f, "high", None)), _f(getattr(f, "low", None))
            if t0 is None or t1 is None or hi is None or lo is None:
                continue
            # ⚠️ czsc 的 Direction 是 pyo3 枚举：`str(Direction.Up)` 返回中文 `'向上'`，
            # 不是 `'Up'` —— 用 endswith("up") 判方向会**全部判成 down**（踩过）。
            # 只能用 `.name`（'Up'/'Down'）。
            is_up = str(getattr(getattr(f, "direction", None), "name", "")) == "Up"
            out.append({
                "i": n, "dir": "up" if is_up else "down",
                "a": {"t": t0, "p": lo if is_up else hi},
                "b": {"t": t1, "p": hi if is_up else lo},
            })
    out.sort(key=lambda x: x["a"]["t"])
    # 空层不是故障：refined 口径下自研笔没有 fake_bis。**打一次日志说明原因**，
    # 免得排障时把"这一层没数据"误判成"接口挂了/数据缺了"。
    if not out and str(getattr(config, "BI_ENGINE", "czsc")) == "refined":
        _fakebi_empty_warned.add(True)
        if len(_fakebi_empty_warned) == 1:
            from logger import get_logger

            get_logger("chartapi").info(
                "「次级别笔」层为空：当前 BI_ENGINE=%s（自研笔无 fake_bis，属预期；"
                "该层仅 czsc 口径有数据）", config.BI_ENGINE)
    return out


def serialize_seg(engine) -> list[dict]:
    """线段（含末段 provisional 与尾部极值）。受 SYS_SEGMENT_ENABLED 门控。

    `tailExt` = 尾部极值（结构端点之后、尚未成笔的行情极值）——面板用它把
    「末端虚线段」的虚线**画到最新极值**并标「延展中」。
    """
    out: list[dict] = []
    for i, s in enumerate(engine.seg_list, start=1):
        tail = None
        px = getattr(s, "tail_ext_px", None)
        dt = getattr(s, "tail_ext_dt", None)
        if px is not None and dt is not None:
            tail = {"t": ts(dt), "p": float(px)}
        try:
            import segment as _seg
            struct_px = float(_seg.struct_end_px(s))
            struct_dt = _seg.struct_end_dt(s)
        except Exception:
            struct_px, struct_dt = float(s.end_px), s.end_dt
        out.append({
            "i": i,
            "dir": str(s.direction),
            "a": {"t": ts(s.start_dt), "p": float(s.start_px)},
            "b": {"t": ts(s.end_dt), "p": float(s.end_px)},
            # Phase 1：结构端点 vs 信号端点；b 保持信号端点（兼容前端）
            "signalEnd": {"t": ts(s.end_dt), "p": float(s.end_px)},
            "structEnd": {"t": ts(struct_dt), "p": struct_px},
            "kind": str(getattr(s, "kind", "")),
            "confirmed": bool(getattr(s, "confirmed", False)),
            "high": float(getattr(s, "high", 0.0) or 0.0),
            "low": float(getattr(s, "low", 0.0) or 0.0),
            "tailExt": tail,
        })
    return out


# ---------------------------------------------------------------- 段→中枢角色（observability）
# SEG-ROLES-CONTRACT（2026-11-15）：中枢从「箱体 + 单个 leave_idx」升级为可解释时间线
#   a + (A + n)；段的身份可重叠（extension / leave_candidate / pending / open …）。
# 本模块只**转发** engine 产出的原始段下标，不重算结构；engine 侧字段并行就绪
# （segment_zs.py 由另一任务改），故全部用 getattr 兜底、缺失返回空/None。
_ROLE_ORDER = ("enter", "body", "extension", "leave", "leave_candidate", "pending", "open",
               "leave_connection", "unassigned")


def _int_tuple(value: Any) -> list[int]:
    """tuple/list/None → 原始段下标 int 列表（非法元素跳过，兼容旧对象/脏数据）。"""
    if value is None:
        return []
    try:
        items = list(value)
    except TypeError:
        return []
    out: list[int] = []
    for item in items:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


def _int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _role_name(role: Any) -> str:
    return str(role).strip().lower().replace("-", "_").replace(" ", "_")


def _role_set(roles: Any) -> list[str]:
    """角色集合 → 去重 + 固定顺序（前端/测试可稳定断言；未知角色排在末尾）。"""
    if roles is None:
        return []
    if isinstance(roles, str):
        raw = [roles]
    else:
        try:
            raw = list(roles)
        except TypeError:
            raw = [roles]
    got = {_role_name(r) for r in raw if r is not None}
    ordered = [r for r in _ROLE_ORDER if r in got]
    ordered.extend(sorted(got - set(_ROLE_ORDER)))
    return ordered


def _audit_rows(engine) -> tuple[list[dict], bool]:
    """调用 `segment_zs.audit_segment_roles`，容错归一成 `[{i,roles,start,end,dir}]`。

    engine 队友的函数/字段**可能尚未就绪**（并行任务）：不存在或抛错都返回
    `([], False)`，绝不把 `/api/structures` 弄崩；顶层 `segRolesAvailable` 如实标注。
    """
    import segment_zs  # 局部导入：只在本接口需要角色时依赖结构模块

    audit = getattr(segment_zs, "audit_segment_roles", None)
    if not callable(audit):
        return [], False
    segs = list(getattr(engine, "seg_list", []) or [])
    zss = list(getattr(engine, "seg_zs_list", []) or [])
    try:
        raw = audit(segs, zss)
    except Exception as exc:  # noqa: BLE001  可观测接口失败不能影响结构主链路
        from logger import get_logger

        get_logger("chartapi").warning("segRoles 审计失败（降级为空）: %s", exc)
        return [], False
    if isinstance(raw, dict):  # 兼容 {i: roles} 形态
        raw = [{"i": k, "roles": v} for k, v in raw.items()]
    rows: list[dict] = []
    for item in list(raw or []):
        idx = roles = start = end = direction = None
        if isinstance(item, dict):
            idx = item.get("i", item.get("index"))
            roles = item.get("roles", item.get("role"))
            start, end = item.get("start"), item.get("end")
            direction = item.get("dir", item.get("direction"))
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            # 兼容 (i, roles[, start, end]) 元组
            idx, roles = item[0], item[1]
            if len(item) >= 3:
                start = item[2]
            if len(item) >= 4:
                end = item[3]
        else:  # 兼容 dataclass / 自定义对象
            idx = getattr(item, "i", getattr(item, "index", None))
            roles = getattr(item, "roles", None)
            start = getattr(item, "start", None)
            end = getattr(item, "end", None)
            direction = getattr(item, "dir", getattr(item, "direction", None))
        i = _int_or_none(idx)
        if i is None or i < 0:
            continue
        seg = segs[i] if i < len(segs) else None
        if seg is not None:
            if start is None:
                start = getattr(seg, "start_dt", None)
            if end is None:
                end = getattr(seg, "end_dt", None)
            if direction is None:
                direction = getattr(seg, "direction", None)
        rows.append({
            "i": i,
            "roles": _role_set(roles),
            "start": ts(start),
            "end": ts(end),
            "dir": "" if direction is None else str(direction),
        })
    rows.sort(key=lambda r: r["i"])
    return rows, True


def serialize_seg_roles(engine) -> dict:
    """段→中枢角色时间线（`/api/structures → segRoles` 的数据源）。

    返回 `{"items": [{i, roles, start, end, dir}], "available": bool}`；
    `available=False` = engine 侧 `audit_segment_roles` 未就绪或审计异常
    （items 为空，但其余结构字段照常返回）。
    """
    items, available = _audit_rows(engine)
    return {"items": items, "available": available}


def serialize_seg_zs(engine) -> list[dict]:
    """段中枢（箱体 + 波动区间 + 后置标签）。

    面板边框与标签口径（`chart.py` 第 1079-1139 行）：
      · 边框：升级 → `dashdot`(2.4)；临时(formal=False) → `dash`(1.8)；正式 → 实线(1.8)
      · 标签：`段ZS{i}·n={n}` + `·升级` + `·暂定`（成员含虚线段）
              + `·待定`（悬置段）+ `·待离开`（formal=False）/`·已离开|·未离开`
      · `⇔ 扩张`（expands_next）
    """
    out: list[dict] = []
    for i, z in enumerate(engine.seg_zs_list, start=1):
        gg = getattr(z, "gg", None)
        dd = getattr(z, "dd", None)
        out.append({
            "i": i,
            "dir": str(getattr(z, "direction", "")),
            "zg": float(z.zg), "zd": float(z.zd),
            "t0": ts(z.sdt), "t1": ts(z.edt),
            "n": int(getattr(z, "n_seg", 0)),
            "gg": None if gg is None else float(gg),
            "dd": None if dd is None else float(dd),
            "upgraded": bool(getattr(z, "upgraded", False)),
            # 9 段升级后的**高级别箱体**（用户 2026-12-13 拍板口径 A）：
            #   33 课「每 3 段构成一个 5 分钟的中枢」+ 17 课「三个连续次级别走势类型重叠」
            #   ⇒ hlZd = max(3 个子中枢 ZD)，hlZg = min(3 个子中枢 ZG)
            # 未升级或子中枢无公共重叠时为 None（此时 upgraded 恒为 False）。
            "hlZd": (None if getattr(z, "hl_zd", None) is None
                     else float(z.hl_zd)),
            "hlZg": (None if getattr(z, "hl_zg", None) is None
                     else float(z.hl_zg)),
            "expanded": bool(getattr(z, "expanded", False)),
            "expandsNext": bool(getattr(z, "expands_next", False)),
            "tentative": bool(getattr(z, "tentative", False)),
            # ⚠️ 旧字段 `pendingLeave` 是 **bool**（frontend/primitives/segZsBands.js
            # 依赖 `!!z.pendingLeave`），语义不能变；契约新增的「原始段下标」由
            # `pendingLeaveIdx` 承载（新字段缺失时回落旧 pending_leave_idx，两者同为悬置段）。
            "pendingLeave": getattr(z, "pending_leave_idx", None) is not None,
            "formal": bool(getattr(z, "formal", True)),
            "exited": bool(getattr(z, "exited", False)),
            # ---- 角色时间线原始段下标（SEG-ROLES-CONTRACT；旧对象缺失 → 空/None）----
            "enter": _int_or_none(getattr(z, "enter_idx", None)),
            "leave": _int_or_none(getattr(z, "leave_idx", None)),
            "body": _int_tuple(getattr(z, "body_indices", ())),
            "ext": _int_tuple(getattr(z, "extension_indices", ())),
            "leaveCandidates": _int_tuple(getattr(z, "leave_candidates", ())),
            "pendingLeaveIdx": _int_or_none(
                getattr(z, "pending_leave", getattr(z, "pending_leave_idx", None))),
            "open": _int_tuple(getattr(z, "open_indices", ())),
            "leaveConn": _int_tuple(getattr(z, "leave_connection", ())),
        })
    return out


def serialize_hl_zs(engine) -> list[dict]:
    """高等级中枢（第 2 层 + 第 3 层；箱体用波动区间，故 zg=gg / zd=dd）。

    `i` = **层内序号**（面板 L2/L3 各自从 1 编号）；`nSrc` = 合并来源个数（>1 时标注）。
    """
    out: list[dict] = []
    for lvl, zs in ((2, list(engine.high_level_zs_list)),
                    (3, list(engine.higher_level_zs_list))):
        for i, z in enumerate(zs, start=1):
            src = getattr(z, "source_zss", ()) or ()
            out.append({
                "i": i,
                "dir": str(getattr(z, "direction", "")),
                "zg": float(z.gg), "zd": float(z.dd),
                "t0": ts(z.sdt), "t1": ts(z.edt),
                "level": int(getattr(z, "level", lvl)),
                "sourceIdx": int(getattr(z, "source_idx", -1)),
                "nSrc": len(src) if src else 1,
            })
    return out


def serialize_macd(engine) -> dict:
    """MACD 副图：DIF 线 + MACD 柱。

    与 `chart.py` 副图一致（它只画 DIF 与柱；DEA 仅内部状态，不上图），故不输出 DEA。
    """
    dts, difs = engine.dif_series()
    _dts2, hists = engine.macd_series()
    return {
        "t": [ts(d) for d in dts],
        "dif": [_f(v) for v in difs],
        "hist": [_f(v) for v in hists],
    }


# ---------------------------------------------------------------- 信号 / 段背驰 / 窗口 / 趋势
def serialize_signals(engine) -> list[dict]:
    """引擎**当前**信号：笔级背驰段 / 笔级买卖点 / 段级买卖点（含暂定）。

    `kind` ∈ {top, bot, buy1..buy3, sell1..sell3, seg_buy1..seg_buy3, seg_sell1..seg_sell3}
    （与 `theme.SIGNAL_LABEL` 同名，前端据此取形状/颜色/文案）。
    `provisional` = 暂定（会重绘）；`broken` 恒 False（作废判定属面板回放逻辑）。
    """
    out: list[dict] = []
    bis = list(engine.bi_list)

    # ① 笔级背驰段（持续态）→ 锚在最后一笔的极值（顶=high / 底=low）
    try:
        d = engine.check_divergence()
    except Exception:  # noqa: BLE001
        d = None
    if d is not None and getattr(d, "has_divergence", False) and bis:
        dtype = getattr(d, "div_type", None)
        last = bis[-1]
        if dtype == "top":
            out.append({"t": ts(last.edt), "p": float(last.high), "kind": "top",
                        "provisional": False, "broken": False,
                        "level": getattr(d, "div_level", None)})
        elif dtype == "bot":
            out.append({"t": ts(last.edt), "p": float(last.low), "kind": "bot",
                        "provisional": False, "broken": False,
                        "level": getattr(d, "div_level", None)})

    # ② 笔级买卖点
    for chk, key in ((engine.check_buy_point, "buy_type"),
                     (engine.check_sell_point, "sell_type")):
        try:
            r = chk()
        except Exception:  # noqa: BLE001
            continue
        if r is not None and getattr(r, "has_signal", False):
            k = getattr(r, key, None)
            if k:
                out.append({
                    "t": ts(getattr(r, "bi_sdt", None)),
                    "p": _f(getattr(r, "signal_price", None)),
                    # ⚠️ 2026-09-29：笔级买卖点**100% 锚在未确认的末笔**上 ⇒ 恒为暂定
                    #    （实测 114/114）。此前写死 False，导致图上永远无法显示
                    #    「(预判)」两态。现如实下发，与段级 `provisional` 同义。
                    "kind": k,
                    "provisional": bool(getattr(r, "provisional", False)),
                    "broken": False,
                    "confidence": getattr(r, "confidence", None),
                })

    # ③ 段级买卖点（可能 provisional）
    segs = list(engine.seg_list)
    for chk in (engine.check_segment_buy_point, engine.check_segment_sell_point):
        try:
            r = chk()
        except Exception:  # noqa: BLE001
            continue
        if r is None or not getattr(r, "has_signal", False):
            continue
        k = getattr(r, "point_type", None)
        if not k:
            continue
        idx = int(getattr(r, "seg_idx", -1))
        _seg = segs[idx] if 0 <= idx < len(segs) else None
        _end_dt = getattr(_seg, "end_dt", None) if _seg is not None else None
        _fx_dt = getattr(_seg, "end_fx_dt", None) if _seg is not None else None
        # 落点口径 `config.seg_mark_field()`（**单一来源**，必须与 `segpoints._to_items`
        # **完全一致**）：
        #   · "vertex" / "price" → `t` 取 `end_dt`（段内**同向极值笔**终点
        #        = 卖点在顶部顶分型 / 买点在底部底分型）
        #   · "end"              → `t` 取 `end_fx_dt`（末笔终点分型）
        # ⚠️ `/api/signals`（本函数）与 `/api/segpoints`（历史回放）是**两条并行通道**：
        #    前端把两者按 `t|kind` 去重合并，口径不一致会让同一点在图上**出现两次**。
        # ⚠️ 本函数**不发 `t_rep`**：快照里无法知道该点是哪一根"报出"的（那是历史事实），
        #    只有逐根回放的 `/api/segpoints` 知道 ⇒ 连接线由回放通道提供。
        _t = _fx_dt if config.seg_mark_field() == "end_fx_dt" else _end_dt
        out.append({
            "t": ts(_t or getattr(r, "seg_start_dt", None)),
            "p": _f(getattr(r, "signal_price", None)),
            "kind": k,
            "provisional": bool(getattr(r, "provisional", False)),
            "broken": False,
            "confidence": getattr(r, "confidence", None),
        })

    return [s for s in out if s["t"] is not None and s["p"] is not None]


def serialize_seg_div(engine) -> list[dict]:
    """段背驰标记（三角，0~1 条）。

    口径对齐 `chart.py::_add_segment_layer` 的「段背驰标记」段（第 1231-1293 行）：
      · 位置 = 离开段的端点（顶背驰用段 `high`、底背驰用段 `low`）
      · 趋势背驰=紫 `#9B59B6` / 盘整背驰=橙 `#E67E22`
      · 后缀：`★共振`（多级别同向趋势）/ `★片区坐实` / `◇片区确认` / `(预判)`
    """
    try:
        import segment_divergence as sd
        r = engine.check_segment_divergence()
    except Exception:  # noqa: BLE001
        return []
    if r is None or not getattr(r, "has_divergence", False):
        return []
    idx = int(getattr(r, "leave_seg_idx", -1))
    segs = list(engine.seg_list)
    if not (0 <= idx < len(segs)):
        return []
    lv = segs[idx]
    is_top = getattr(r, "div_type", None) == getattr(sd, "EV_SEG_TOP", "seg_top")
    is_trend = getattr(r, "div_level", None) == getattr(sd, "LEVEL_TREND", "trend")
    return [{
        "t": ts(lv.end_dt),
        "p": float(lv.high if is_top else lv.low),
        "type": "top" if is_top else "bot",
        "level": "trend" if is_trend else "consolidation",
        "provisional": bool(getattr(r, "provisional", False)),
        "resonance": bool(getattr(r, "resonance", False)),
        "ratio": _f(getattr(r, "ratio", None)),
        # R56：只高亮背驰段用的原始段下标（连接段模式可能是多段）
        "leaveSegments": [int(x) for x in (getattr(r, "leave_segments_idx", ()) or ())],
        "leaveSegment": idx,
        # 2026-12-17 方案 A：进入侧连接段审计字段（不参与前端判定，供核对）
        "enterSegment": int(getattr(r, "enter_seg_idx", -1)),
        "enterSegments": [int(x) for x in
                          (getattr(r, "enter_segments_idx", ()) or ())],
        "enterSpan": ([int(x) for x in r.enter_span]
                      if getattr(r, "enter_span", None) else None),
        "areaIn": _f(getattr(r, "area_in", None)),
        "areaOut": _f(getattr(r, "area_out", None)),
        "areaInSingle": _f(getattr(r, "area_in_single", None)),
    }]


def serialize_div_windows(engine) -> list[dict]:
    """R56：背驰窗口（当前 + 最近关闭）及实际背驰段，供“只高亮背驰段”。

    与 `windows`（桌面区间带）不同：这里只提供结构身份，**不画时间背景带**。
    leaveSegments 是原始段下标（0-based），前端用 seg.i - 1 对齐。
    """
    try:
        w = engine.seg_window()
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(w, dict):
        return []
    out: list[dict] = []
    hist = list(w.get("history") or [])
    _opened = w.get("opened_at")
    # 关闭后 seg_window 仍保留 opened_at；此时 history 末尾已记录同一窗口，
    # 不能重复 append（否则 H5 会画出两个同起点的失效窗口）。
    _already = bool(hist) and hist[-1].get("opened_at") == _opened
    if _opened is not None and (w.get("active") or not _already):
        hist.append({
            "div_type": w.get("div_type"),
            "level": w.get("level"),
            "opened_at": w.get("opened_at"),
            "closed_at": w.get("closed_at"),
            "close_reason": w.get("close_reason") or "",
            "ratio": w.get("ratio"),
            "leave_idx": w.get("leave_idx"),
            "enter_idx": w.get("enter_idx"),
            "leave_segments": w.get("leave_segments") or (),
            "_active": bool(w.get("active")),
        })
    # 只取最近 3 个窗口（活动窗口永远保留）
    for x in hist[-3:]:
        if x.get("opened_at") is None:
            continue
        active = bool(x.get("_active") or (w.get("active") and x is hist[-1]))
        out.append({
            "start": ts(x.get("opened_at")),
            "end": ts(x.get("closed_at")),
            "divType": "top" if x.get("div_type") == "seg_top" else "bot",
            "open": active,
            "level": x.get("level"),
            "ratio": _f(x.get("ratio")),
            "closeReason": x.get("close_reason") or "",
            "leaveSegment": _int_or_none(x.get("leave_idx")),
            "enterSegment": _int_or_none(x.get("enter_idx")),
            "leaveSegments": [int(i) for i in (x.get("leave_segments") or ())
                              if isinstance(i, (int, float))],
        })
    return out


def serialize_windows(engine) -> list[dict]:
    """段背驰**窗口**区间带：[{start, end, divType, open}]（end=None 表示仍在窗口内）。

    口径同 `panels/data.seg_window_bands`：`div_type` seg_top→seg_win_top / 其余→seg_win_bot。
    """
    try:
        w = engine.seg_window()
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(w, dict) or w.get("opened_at") is None:
        return []
    active = bool(w.get("active"))
    dtype = "seg_win_top" if w.get("div_type") == "seg_top" else "seg_win_bot"
    return [{
        "start": ts(w.get("opened_at")),
        "end": None if active else ts(w.get("closed_at")),
        "divType": dtype,
        "open": active,
        "level": w.get("level"),
        "ratio": _f(w.get("ratio")),
    }]


def serialize_trend(engine) -> dict:
    """走势类型（三级别）：{base|high|higher: {n, move, type}}。"""
    try:
        ms = engine.market_state()
    except Exception:  # noqa: BLE001
        ms = {}
    return {
        "base": ms.get("base"),
        "high": ms.get("high"),
        "higher": ms.get("higher"),
    }


def rev_of(engine) -> int:
    """结构修订号：内容标识的稳定哈希。

    变化 ⟺ 结构/信号变了。前端凭它决定"是否重拉"（P3 实时用）。
    用 crc32 而非 `hash()`：后者进程间不稳定（PYTHONHASHSEED），跨进程无意义。
    """
    src = "|".join([
        str(len(engine.bars)),
        str(engine.last_dt),
        str(len(engine.bi_list)),
        str(len(engine.valid_zs_list)),
        str(len(engine.seg_list)),
        str(len(engine.seg_zs_list)),
    ])
    return int(zlib.crc32(src.encode("utf-8")))


def _trend_payload(t) -> dict:
    return {
        "level": int(t.level),
        "kind": t.kind, "direction": t.direction,
        "t0": ts(t.start_dt), "t1": ts(t.end_dt),
        "low": float(t.low), "high": float(t.high),
        "zsCount": int(t.zs_count), "state": t.state,
        "diverged": bool(t.divergence), "tentative": bool(t.tentative),
    }


def _annotate_zone_trends(zs_list: list[dict], trends: list, id_key: str = "i") -> None:
    """给同层中枢打趋势标签（趋势第几枢 / 盘整）；不跨 level。

    ⚠️ **盘整组可能含多个中枢（2026-12-14 审计 D12）**
      原文（17 课）：「盘整：某完成的走势类型**只包含一个**中枢。」
      实测出现 `consolidation` 组含 2~3 个中枢（例如 ETHUSDT 15m 盘整 1/3、2/3、3/3）。
      **依据**：20 课定理二「更大级别中枢产生，当且仅当围绕**连续两个同级别中枢**产生的
      波动区间产生重叠」—— 这 N 个重叠中枢构成**一个更大级别中枢**，因此在本级别视角
      整体记为盘整。
      ⇒ `trendCount > 1` 的盘整不是「一个盘整含 N 个中枢」的字面意义，而是
        「N 个本级别中枢合成为一个更大级别中枢」的解读。**不是原文直述**。
    """
    status = {}
    for t in trends:
        n = len(t.zs_indices)
        for ord_, idx in enumerate(t.zs_indices, start=1):
            status[int(idx)] = {
                "trendKind": t.kind,
                "trendDirection": t.direction,
                "trendOrdinal": ord_,
                "trendCount": n,
                "trendState": t.state,
            }
    for z in zs_list:
        try:
            st = status.get(int(z.get(id_key, -1)))
        except Exception:
            st = None
        if st:
            z.update(st)


def _serialize_trend_overlay(seg_zs: list[dict], seg_div: list[dict],
                             hl_zs: list[dict] | None = None,
                             segments: list | None = None
                             ) -> tuple[list[dict], list[dict], list[dict]]:
    """段中枢/高等级中枢 → 按 level 独立的走势类型。

    2026-11-09 用户口径：升级只生成高一级中枢，原级别中枢/趋势保留。
    因此 base(level 0) 与 high(level 2/3) 分别构建，绝不混合；
    返回 (base趋势, 旧递归高级别中枢, trendsByLevel)。
    """
    try:
        import trend_type as tt
        # Q1（用户 2026-12-13）：传入段序列，走势类型区间回填连接段 → 序列首尾相接
        #   原文 17 课走势分解定理一：「分解成……三种走势类型的**连接**」
        base_trends = tt.build_trend_types(
            seg_zs, level=0, divergences=seg_div,
            segments=segments)
        out = [_trend_payload(t) for t in base_trends]
        _annotate_zone_trends(seg_zs, base_trends)

        by_level: dict[int, list] = {0: base_trends}
        high_out: list[dict] = []
        if hl_zs:
            groups: dict[int, list[dict]] = {}
            for z in hl_zs:
                try:
                    lv = int(z.get("level", 0) or 0)
                except Exception:
                    lv = 0
                if lv > 0:
                    groups.setdefault(lv, []).append(z)
            for lv, items in groups.items():
                # 直接传原始 dict：build_trend_types 内部用 zs_view(z, i) 保留原始 i，
                # 不能再包一层 ZSView（会被按枚举下标重置，导致标注键对不上）。
                trs = tt.build_trend_types(items, level=lv, divergences=seg_div)
                by_level[lv] = trs
                _annotate_zone_trends(items, trs)
                high_out.extend(_trend_payload(t) for t in trs)

        # 旧字段 trendsHigh 仍保留「base 走势三合一」口径，避免旧消费者断档；
        # 新消费者用 trendsByLevel 获取真实 layer 2/3 走势。
        highs = []
        for g in tt.build_higher_level_zss(base_trends):
            highs.append({
                "level": int(g.level), "t0": ts(g.start_dt), "t1": ts(g.end_dt),
                "low": float(g.low), "high": float(g.high),
                "members": int(g.leaf_count),
            })
        levels = [
            {"level": lv, "trends": [_trend_payload(t) for t in trs]}
            for lv, trs in sorted(by_level.items()) if trs
        ]
        return out, highs, levels
    except Exception:  # noqa: BLE001
        return [], [], []


def serialize_same_level(engine) -> dict:
    """同级别分解（第 38/39 课）—— **只读看图分析用**，不参与预警/买卖点。

    原文依据（38 课）：「在这种同级别的分解中，是**不需要中枢延伸或扩展的概念**的，
    只要三段……有价格区间的重合就构成中枢」，且「**允许盘整+盘整**」。
    口径（用户 2026-12-13）：操作级别=段中枢级别，次级别=段；与非同级别分解并存可切换。
    """
    try:
        import same_level as sl
        segs = list(engine.seg_list)
        r = sl.decompose(segs)
        # 39 课：Ai 与 Ai+2 比较力度（力度 = MACD 同向柱面积，第 24/27 课）
        force = sl.build_force_compare(segs, area_fn=engine.seg_macd_area)
    except Exception:  # noqa: BLE001
        return {"units": [], "gaps": [], "trends": [], "force": []}
    return {
        "units": [{
            "i0": u.i0, "i1": u.i1, "n": u.n_seg,
            "zd": float(u.zd), "zg": float(u.zg),
            "dd": float(u.dd), "gg": float(u.gg),
            "dir": u.direction,
            "t0": ts(u.start_dt), "t1": ts(u.end_dt),
        } for u in r["units"]],
        "gaps": [[int(a), int(b)] for a, b in r["gaps"]],
        "trends": [{
            "kind": t.kind, "dir": t.direction,
            "units": [int(k) for k in t.unit_indices],
            "t0": ts(t.start_dt), "t1": ts(t.end_dt),
            "low": float(t.low), "high": float(t.high),
            "state": t.state,
        } for t in r["trends"]],
        # 39 课「Ai vs Ai+2 比力度」：只做看图标注，不生成任何预警信号
        "force": [{
            "i": f["i"], "j": f["j"], "dirI": f["dir_i"], "dirJ": f["dir_j"],
            "ampI": round(float(f["amp_i"]), 4), "ampJ": round(float(f["amp_j"]), 4),
            "areaI": round(float(f["area_i"]), 6), "areaJ": round(float(f["area_j"]), 6),
            "ratio": (round(float(f["ratio"]), 4) if f["ratio"] is not None else None),
            "diverged": bool(f["diverged"]), "point": f["point"], "basis": f["basis"],
            "tJ": ts(f["t_j"]),
        } for f in force],
    }


def _safe_st44(engine) -> dict | None:
    """44 课小背驰-大转折定理的必要条件校验结果（异常时返回 None）。"""
    try:
        return engine.small_to_large_44()
    except Exception:  # noqa: BLE001
        return None


def _safe_buy1dd(engine) -> dict | None:
    """29 课「一买反弹必触 DD」的只读校验结果（引擎异常时返回 None）。"""
    try:
        return engine.buy1_dd_validation
    except Exception:  # noqa: BLE001
        return None


def build_payload(engine, *, same_level: bool = False) -> dict:
    """一次性组装 `/api/structures` 的响应体（不含 symbol/interval/market，由调用方补）。

    `same_level=True` 时额外附 `sameLevel`（同级别分解，只读看图用，默认不返回以免加重负载）。"""
    fx = serialize_fx(engine)
    bi = serialize_bi(engine)
    fake_bi = serialize_fakebi(engine)
    zs = serialize_zs(engine)
    seg = serialize_seg(engine)
    seg_zs = serialize_seg_zs(engine)
    seg_roles = serialize_seg_roles(engine)
    hl_zs = serialize_hl_zs(engine)
    macd = serialize_macd(engine)
    signals = [kinds.tag(x) for x in serialize_signals(engine)]
    seg_div = serialize_seg_div(engine)
    windows = serialize_windows(engine)
    div_windows = serialize_div_windows(engine)
    trend = serialize_trend(engine)
    trends, trends_high, trends_by_level = _serialize_trend_overlay(
        seg_zs, seg_div, hl_zs, segments=seg)
    payload: dict[str, Any] = {
        "rev": rev_of(engine),
        "bars": len(engine.bars),
        "last_dt": ts(engine.last_dt),
        "fx": fx, "bi": bi, "fakeBi": fake_bi, "zs": zs,
        "seg": seg, "segZs": seg_zs, "hlZs": hl_zs,
        # 段→中枢角色时间线（observability，SEG-ROLES-CONTRACT §3）：
        # 只增字段、不改旧字段；图表默认渲染不读它（调试/核对用）。
        "segRoles": seg_roles["items"],
        "segRolesAvailable": seg_roles["available"],
        "macd": macd,
        "signals": signals, "segDiv": seg_div,
        # 29 课「反弹必触 DD」：一买后的最小反弹校验（只读，不否决信号）
        "buy1dd": _safe_buy1dd(engine),
        # 44 课「小背驰-大转折定理」必要条件（只读诊断，不否决信号）
        "st44": _safe_st44(engine),
        "windows": windows, "divWindows": div_windows,
        "trend": trend,
        "trends": trends, "trendsHigh": trends_high,
        "trendsByLevel": trends_by_level,
        # 前端图层需要的**配置口径**（与面板 config 同源，避免前端各自硬编码默认值）
        "flags": {
            # 见 chart.py::_add_bi_layer 末段：开启后画「暂定笔·进行中」虚线延伸
            "tentative": bool(getattr(config, "SEG_TENTATIVE_ENABLED", False)),
            "biNum": bool(getattr(config, "CHART_SHOW_BI_NUM", False)),
            # 各图层默认可见性 —— 逐条对齐 `chart.py::build_figure` 里 `_show` 的算法
            "visibility": {
                "fx": bool(getattr(config, "CHART_SHOW_FX", False)),
                "bi": bool(getattr(config, "CHART_SHOW_BI", False)),
                # 「次级别笔」纯显示层（无面板口径可对齐）→ 只认配置，默认关
                "fakeBi": bool(getattr(config, "CHART_SHOW_FAKE_BI", False)),
                "zs": bool(getattr(config, "CHART_SHOW_ZS", False)),
                "seg": bool(getattr(config, "CHART_SHOW_SEGMENT", False))
                and bool(getattr(config, "CHART_SHOW_SEG", False)),
                "segZs": bool(getattr(config, "CHART_SHOW_SEGMENT", False))
                and bool(getattr(config, "CHART_SHOW_SEG_ZS", False)),
                # 高级别/第3层中枢在面板里与段中枢同一开关门控（见 chart.py 第 1147/1199 行）
                "hlZs": bool(getattr(config, "CHART_SHOW_SEGMENT", False))
                and bool(getattr(config, "CHART_SHOW_SEG_ZS", False)),
                "segDiv": bool(getattr(config, "CHART_SHOW_SEGMENT", False))
                and (bool(getattr(config, "CHART_SHOW_SEG_TREND_DIV", False))
                     or bool(getattr(config, "CHART_SHOW_SEG_CONS_DIV", False))),
                "segWin": bool(getattr(config, "CHART_SHOW_SEGMENT", False))
                and bool(getattr(config, "CHART_SHOW_SEG_WIN", False)),
                # 信号层在面板里是**一个图层、两道门**（见 chart.py::_add_signal_markers）：
                #   笔级（top/bot 背驰段 + buy*/sell*）← CHART_SHOW_SIGNALS
                #   段级（seg_buy*/seg_sell*）      ← CHART_SHOW_SEGMENT ∧ CHART_SHOW_SEG_BP
                # 故必须分开下发；合成一个布尔会导致「面板不画、前端却画」（实测：
                # CHART_SHOW_SIGNALS 默认关，却因合门把笔级 top/bot 一并画出来 → 密密麻麻的红三角）。
                "signalsBi": bool(getattr(config, "CHART_SHOW_SIGNALS", False)),
                # 笔级背驰的**视觉标记**：三角（面板图）/ 整段区间带（本前端）。
                # 2026-09-29 起**独立于 signalsBi** 并默认关 —— 用户口径「清除图上笔背驰标记」。
                # 关掉它只去掉背驰段，笔级买卖点（buy*/sell*）照常绘制。
                "biDiv": bool(getattr(config, "CHART_SHOW_BI_DIV", False)),
                "signalsSeg": bool(getattr(config, "CHART_SHOW_SEGMENT", False))
                and bool(getattr(config, "CHART_SHOW_SEG_BP", False)),
            },
            # 买卖点标记去重阈值（根数）：同类标记间距 < 该值 → 只画前一个
            # （对齐 chart.py::dedup_side_markers，默认 20）
            "markerDedupBars": int(getattr(config, "CHART_MARKER_DEDUP_BARS", 0) or 0),
            # top/bot（背驰段）是**持续状态**，监控进程会随每根K线重复落行
            # （实测 BTCUSDT 1h：9 条 top 实为 4 段、5 条 bot 实为 4 段）。
            # 故对它们按**时间窗**合并：同类且与前一条间隔 < 该小时数 → 视为同一段，只留第一条。
            # 可加 config.CHART_SIGNAL_MERGE_HOURS 覆盖。
            "signalMergeHours": float(
                getattr(config, "CHART_SIGNAL_MERGE_HOURS", 24) or 24),
        },
        # 计数：对拍/自测的快捷断言字段
        "counts": {
            "fx": len(fx), "bi": len(bi), "fakeBi": len(fake_bi), "zs": len(zs),
            "seg": len(seg), "segZs": len(seg_zs), "hlZs": len(hl_zs),
            "segRoles": len(seg_roles["items"]),
            "signals": len(signals), "segDiv": len(seg_div), "trends": len(trends),
            "trendsByLevel": len(trends_by_level),
            "windows": len(windows),
        },
    }
    # 同级别分解（第 38/39 课）—— **只读看图分析用**，不参与预警/买卖点。
    # 默认不返回（避免每次请求都多算一遍）；前端切到「同级别分解」视图时才带上。
    if same_level:
        payload["sameLevel"] = serialize_same_level(engine)
    return payload
