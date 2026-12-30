"""走势类型（Trend Type）—— 段中枢之上的一层走势分类。

输入：已确认段（stage 2 结构）与段中枢列表（segment_zs 的序列化结果）。
输出：`TrendType` 列表：趋势/盘整、方向、起止、是否暂定、状态（forming/confirmed/
diverged/completed），以及可选的次级别递归（高级别中枢/走势）。

口径（工程化，不是逐字原文）：
  · 盘整 = 1 个或连续重叠的段中枢（下一中枢与上一中枢箱体重叠）；
  · 趋势 = 2 个及以上同向、**箱体不相交**的段中枢；方向由中枢位移决定：
        next.zd > prev.zg  → 向上；next.zg < prev.zd → 向下；
  · 趋势在出现反向位移中枢、或最后一个离开段背驰时结束；
  · 最后一个走势类型若含暂定中枢（tentative/formal=False）→ state=forming；
    否则 state=confirmed；历史单元 state=completed；
  · 高级别：把已完成的“次级别走势类型”按三合一规则（3 个区间重叠 → 高级别中枢）
    用 `composition` 模块组合，再按同样规则识别高级别走势类型。
  · **级别独立（2026-11-09 用户口径）**：中枢升级/合并只会产生更高一级中枢，
    **不会删除原级别中枢，也不会让原级别趋势消失**。走势类型必须按 level 分组计算：
    `build_trends_by_level()` 只拿同层中枢判同层趋势；原级别趋势是否结束，
    只看该级别自己的背驰/最后中枢破坏/反向同级别走势。

纯函数：只做鸭子类型读取，不 import 引擎/数据库/Streamlit。
"""
from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import composition as comp

__all__ = [
    "ZSView", "TrendType", "TrendBuildError",
    "zs_view", "displacement", "build_trend_types", "join_divergences",
    "merge_same_direction",
    "build_higher_level_zss", "build_hierarchy",
]

_EPS = 1e-9


class TrendBuildError(ValueError):
    pass


def _dt(v: Any) -> datetime:
    if isinstance(v, datetime):
        return v
    if isinstance(v, (int, float)):
        return datetime.utcfromtimestamp(float(v))
    if isinstance(v, str):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(v, fmt)
            except ValueError:
                pass
        return datetime.fromisoformat(v.replace("Z", "+00:00")).replace(tzinfo=None)
    raise TrendBuildError(f"无法解析时间: {v!r}")


@dataclass(frozen=True)
class ZSView:
    """一个段中枢的规范化视图（只保留走势分类需要的字段）。"""

    idx: int
    zd: float
    zg: float
    t0: datetime
    t1: datetime
    low: float
    high: float
    direction: str = "flat"      # 中枢内部构造方向（仅观测，不参与趋势方向）
    formal: bool = True
    tentative: bool = False
    level: int = 0               # 0=段中枢本级别；2/3=引擎高等级中枢层
    enter_idx: int | None = None  # 进入段下标（中枢前那一段）；Q1 用它把连接段并入走势类型
    upgraded: bool = False       # 9 段升级标记（仅元数据：升级不删除本级别中枢）

    def __post_init__(self) -> None:
        if not (self.t0 < self.t1):
            raise TrendBuildError("中枢 t0 必须早于 t1")
        if self.zd > self.zg + _EPS:
            raise TrendBuildError("中枢 zd > zg")
        if self.low > self.high + _EPS:
            raise TrendBuildError("中枢 low > high")


def zs_view(zs: Any, idx: int = 0) -> ZSView:
    """structures JSON / SegmentZS → ZSView（鸭子类型）。"""
    def g(name: str, default: Any = None) -> Any:
        if isinstance(zs, dict):
            return zs.get(name, default)
        return getattr(zs, name, default)

    zd = float(g("zd"))
    zg = float(g("zg"))
    gg = g("gg")
    dd = g("dd")
    low = min(float(dd) if dd is not None else zd, zd)
    high = max(float(gg) if gg is not None else zg, zg)
    # structures JSON 用 t0/t1；引擎 SegmentZS 用 sdt/edt
    t0 = g("t0") if g("t0") is not None else g("sdt")
    t1 = g("t1") if g("t1") is not None else g("edt")
    return ZSView(
        idx=int(g("i", idx) if isinstance(g("i", idx), (int, float)) else idx),
        zd=zd, zg=zg,
        t0=_dt(t0), t1=_dt(t1),
        low=low, high=high,
        direction=str(g("dir") or "flat"),
        formal=bool(g("formal", True)),
        tentative=bool(g("tentative", False)),
        level=int(g("level", 0) or 0),
        upgraded=bool(g("upgraded", False)),
        enter_idx=(int(g("enter_idx")) if g("enter_idx") is not None else None),
    )


def displacement(prev: ZSView, nxt: ZSView) -> int:
    """中枢相对位移：+1 上移、-1 下移、0 重叠（盘整/形成更大级别中枢）。

    原文依据（第 20 课 · 走势中枢中心定理二）：
      「前后同级别的两个缠中说禅走势中枢，后 **GG** < 前 **DD** 等价于下跌及其延续；
        后 **DD** > 前 **GG** 等价于上涨及其延续。后 ZG < 前 ZD 且后 GG >= 前 DD，或
        后 ZD > 前 ZG 且后 DD <= 前 GG，则等价于**形成高级别的走势中枢**。」
    同课开篇又强调：
      「在趋势里，同级别的前后中枢是**不能有任何重叠**的，这包括**任何围绕走势中枢
        产生的任何瞬间波动之间的重叠**。」
    ⇒ 判据必须用**波动区间 GG/DD**（`ZSView.low/high`），不能用箱体 ZG/ZD。

    ⚠️ 2026-12-13 审计修正（D3）：原实现用 `zd/zg`。箱体比波动区间窄得多 ——
       箱体错开但波动区间仍重叠时，按原文属于「形成高级别中枢」（盘整），
       原实现却判成趋势。实测：50% 的「趋势」是虚报，其中 4 个数据集把整段历史
       判成一个下跌趋势。

    档位与引擎 `ChanlunEngine._is_same_direction_move` **同源**（`config.TREND_CRITERION`）：
      · "ggdd"（默认·原文最严）：后 DD > 前 GG / 后 GG < 前 DD；
      · "moderate"：后 DD > 前 ZG / 后 GG < 前 ZD；
      · "box"（旧口径）：后 ZD > 前 ZG / 后 ZG < 前 ZD。
    """
    try:
        import config as _cfg
        mode = str(getattr(_cfg, "TREND_CRITERION", "ggdd") or "ggdd").strip().lower()
    except Exception:  # noqa: BLE001
        mode = "ggdd"
    if mode == "box":
        if nxt.zd > prev.zg + _EPS:
            return 1
        if nxt.zg < prev.zd - _EPS:
            return -1
        return 0
    if mode == "moderate":
        if nxt.low > prev.zg + _EPS:
            return 1
        if nxt.high < prev.zd - _EPS:
            return -1
        return 0
    # ggdd（默认）：连波动区间都不重叠才叫依次同向
    if nxt.low > prev.high + _EPS:
        return 1
    if nxt.high < prev.low - _EPS:
        return -1
    return 0


@dataclass(frozen=True)
class TrendType:
    """一个走势类型：趋势（>=2 同向不相交中枢）或盘整（1 组重叠中枢）。"""

    level: int
    kind: str                    # trend | consolidation
    direction: str               # up | down | flat
    start_dt: datetime
    end_dt: datetime
    start_px: float
    end_px: float
    low: float
    high: float
    zs_indices: tuple[int, ...]
    state: str = "confirmed"     # forming | confirmed | diverged | completed
    divergence: dict | None = None
    tentative: bool = False
    children: tuple = ()

    def __post_init__(self) -> None:
        if self.kind not in ("trend", "consolidation"):
            raise TrendBuildError(f"非法走势类型 {self.kind!r}")
        if self.direction not in ("up", "down", "flat"):
            raise TrendBuildError(f"非法方向 {self.direction!r}")
        if not (self.start_dt < self.end_dt):
            raise TrendBuildError("走势 start_dt 必须早于 end_dt")
        if self.low > self.high + _EPS:
            raise TrendBuildError("走势 low > high")
        if not self.zs_indices:
            raise TrendBuildError("走势必须包含至少 1 个中枢")
        if self.kind == "trend" and len(self.zs_indices) < 2:
            raise TrendBuildError("趋势至少需要 2 个中枢")
        if self.kind == "consolidation" and self.direction != "flat":
            raise TrendBuildError("盘整方向应为 flat")

    @property
    def zs_count(self) -> int:
        return len(self.zs_indices)

    def to_unit(self) -> comp.Unit:
        """转成 composition.Unit，供高级别三合一/结合律使用。"""
        direction = self.direction if self.direction in ("up", "down") else "flat"
        return comp.Unit(
            level=self.level,
            direction=direction,
            start_dt=self.start_dt, end_dt=self.end_dt,
            start_px=min(max(self.start_px, self.low), self.high),
            end_px=min(max(self.end_px, self.low), self.high),
            low=self.low, high=self.high,
            kind=self.kind, confirmed=self.state != "forming",
        )


def _make_trend_type(zss: Sequence[ZSView], *, level: int, kind: str,
                     direction: str, state: str, tentative: bool,
                     divergence: dict | None = None) -> TrendType:
    first, last = zss[0], zss[-1]
    mid = (first.zd + first.zg) / 2.0
    end_mid = (last.zd + last.zg) / 2.0
    return TrendType(
        level=level, kind=kind, direction=direction,
        start_dt=first.t0, end_dt=last.t1,
        start_px=mid, end_px=end_mid,
        low=min(z.low for z in zss), high=max(z.high for z in zss),
        zs_indices=tuple(z.idx for z in zss),
        state=state, tentative=tentative, divergence=divergence,
    )


def _partition_optimal(views: list[ZSView]) -> list[tuple[list[ZSView], int]]:
    """中枢序列 → 走势类型划分（路线乙：非同级别分解，**不允许相邻盘整**）。

    用户 2026-12-13 拍板「按路线乙替代贪心」。

    原文依据：
      · 第 17 课趋势定义：「某完成的走势类型至少包含两个以上**依次同向**的中枢」
        ⇒ 趋势 = 连续 ≥2 个中枢、相邻位移全部相同且非 0；
      · 第 17 课盘整定义：「某完成的走势类型**只包含一个**中枢」
        ⇒ 盘整 = 一组相邻位移全为 0 的中枢（它们构成更大级别中枢），或单中枢；
      · 第 38 课：「以前说不允许『盘整+盘整』是在**非同级别分解**方式下的」
        ⇒ 非同级别分解下**不得出现相邻盘整**。

    ⚠️ 为什么不能贪心（审计 D5）：贪心从左吃，会把「趋势的首个中枢」提前吃进盘整，
       紧随其后的转身位移就永远成不了趋势。实测 BTCUSDT 15m：位移链
       0 / -1 / 0 / 0 / -1，贪心 → 盘整[ZS1,ZS2] + 盘整[ZS3,ZS4,ZS5] + 盘整[ZS6]
       （2 处相邻盘整）；最优解 → 盘整[ZS1] + 趋势↓[ZS2,ZS3] + 盘整[ZS4]
       + 趋势↓[ZS5,ZS6]（0 处相邻盘整）。

    做法：对中枢序列做 DP，枚举「最后一段」的所有合法切法：
      · 长度 1 → 盘整；
      · 长度 ≥2 且段内相邻位移**全部相同** → 位移≠0 记趋势、位移=0 记盘整；
      · 段内位移不一致 → 非法（跳过）。
    评分：`趋势数×BIG + 趋势覆盖的中枢数` 最大化，再对相邻盘整扣罚分。
    中枢数 n 通常 ≤10 → DP 为 O(n²)，实测 `build_trend_types` < 0.06 ms。

    返回 `[(中枢列表, 位移方向)]`，与旧贪心同形，后续状态/背驰逻辑不变。
    """
    n = len(views)
    if n == 0:
        return []
    if n == 1:
        return [([views[0]], 0)]
    disp = [displacement(views[i], views[i + 1]) for i in range(n - 1)]
    BIG, PENALTY = 10000, 1
    # dp[i][c] = (得分, 本段起点 j, 本段位移 rel)；c=1 表示「最后一段是盘整」
    dp: list = [[None, None] for _ in range(n + 1)]
    dp[0][1] = (0, None, 0, 0)
    for i in range(1, n + 1):
        for j in range(i):
            if i - j == 1:
                kind_cons, rel = True, 0
            else:
                seg = disp[j:i - 1]
                if len(set(seg)) != 1:
                    continue
                rel = seg[0]
                kind_cons = (rel == 0)
            gain = 0 if kind_cons else (BIG + (i - j))
            nc = 1 if kind_cons else 0
            for pc in (0, 1):
                prev = dp[j][pc]
                if prev is None:
                    continue
                sc = prev[0] + gain
                if kind_cons and pc == 1 and prev[1] is not None:
                    sc -= PENALTY
                if dp[i][nc] is None or sc > dp[i][nc][0]:
                    dp[i][nc] = (sc, j, rel, pc)
    best = None
    best_c = 0
    for c in (0, 1):
        cur = dp[n][c]
        if cur is not None and (best is None or cur[0] > best[0]):
            best, best_c = cur, c
    if best is None:
        return [([views[k]], 0) for k in range(n)]
    runs: list = []
    i, c = n, best_c
    while i > 0:
        cur = dp[i][c]
        if cur is None:               # 防御：理论不可达
            runs.append((views[i - 1:i], 0))
            i -= 1
            continue
        _sc, j, rel, pc = cur
        runs.append((views[j:i], rel))
        c, i = pc, j
    runs.reverse()
    return runs


def build_trend_types(zss: Iterable[Any], *, level: int = 0,
                      divergences: Sequence[dict] | None = None,
                      segments: Sequence[Any] | None = None) -> list[TrendType]:
    """段中枢序列 → 走势类型序列（趋势/盘整交替的初步分解）。

    规则：相邻中枢位移相同且非 0 的连续段构成趋势（>=2 中枢）；
    位移为 0 的连续段构成盘整（1..n 个重叠中枢）。
    最后单元：若含 tentative/formal=False 中枢 → forming，否则 confirmed；
    其余单元 completed（后续还有走势）。
    """
    views = [zs_view(z, i) for i, z in enumerate(zss)]
    if not views:
        return []
    groups = _partition_optimal(views)

    out: list[TrendType] = []
    divs = list(divergences or [])
    for gi, (zs_group, rel) in enumerate(groups):
        is_last = gi == len(groups) - 1
        kind = "trend" if rel != 0 and len(zs_group) >= 2 else "consolidation"
        direction = "up" if rel > 0 else ("down" if rel < 0 else "flat")
        tentative = any(z.tentative or not z.formal for z in zs_group)
        state = "forming" if (is_last and tentative) else ("confirmed" if is_last else "completed")
        div = _match_divergence(divs, zs_group, kind, direction) if kind == "trend" else None
        if div and is_last:
            state = "diverged"
        elif div and not is_last:
            state = "completed"
        out.append(_make_trend_type(zs_group, level=level, kind=kind,
                                    direction=direction, state=state,
                                    tentative=tentative, divergence=div))
    merged = merge_same_direction(out)
    return _connect_gaps(merged, segments)


def _connect_gaps(trends: Sequence[TrendType],
                  segments: Sequence[Any] | None = None) -> list[TrendType]:
    """Q1（用户 2026-12-13 拍板）：把中枢之间的**连接段**并入【后一个】走势类型。

    原文依据（第 17 课 · 走势分解定理一）：
      「任何级别的任何走势，都可以分解成同级别『盘整』『下跌』与『上涨』三种
        走势类型的**连接**。」——「连接」要求首尾相接，不能有缺口。

    ⚠️ 审计实测：原实现走势类型区间取「首个中枢开始 → 末个中枢结束」，
       中枢之间的连接段（39 课的 a / b / c）没有归属，导致序列缺口
       （BTCUSDT 4h 3 处、15m 2 处；未被中枢覆盖的段占全部段 20~32%）。

    做法：第 k 个走势类型的起点回填为第 k-1 个的终点；价格区间同时并入连接段
    （有 `segments` 时精确取段极值，否则以两端点价格界定）。
    """
    if len(trends) < 2:
        return list(trends)
    out = list(trends)
    for k in range(1, len(out)):
        prev, cur = out[k - 1], out[k]
        if cur.start_dt <= prev.end_dt:
            continue
        # 连接段的价格跨度：以**两端点**界定（上一走势终点 → 本走势起点）。
        # ⚠️ 不能用 `zs_indices` 去索引 `segments` —— `zs_indices` 装的是**中枢**下标，
        #    段下标是另一套编号（审计实测按中枢下标取段会得到离谱的极值）。
        lo, hi = float(prev.end_px), float(cur.start_px)
        if lo > hi:
            lo, hi = hi, lo
        out[k] = dataclasses.replace(
            cur,
            start_dt=prev.end_dt,
            start_px=float(prev.end_px),
            low=min(float(cur.low), lo),
            high=max(float(cur.high), hi),
        )
    return out


def build_trends_by_level(zss: Iterable[Any], *,
                         divergences: Sequence[dict] | None = None,
                         default_level: int = 0) -> dict[int, list[TrendType]]:
    """按中枢自带 level 分组，**同层独立**构建走势类型。

    用户 2026-11-09 口径：中枢升级/合并只生成更高一级中枢，原级别中枢保留；
    因此这里绝不把不同 level 的中枢混在一条序列里，也绝不因 `upgraded=True`
    把原级别中枢删掉。返回 `{level: [TrendType, ...]}`。

    典型用法（引擎）：
        base = engine.seg_zs_list                    # level 0
        high = engine.high_level_zs_list             # level 2
        higher = engine.higher_level_zs_list         # level 3
        levels = trend_type.build_trends_by_level([*base, *high, *higher])

    这样「15m 原级别上涨趋势 + 4h 盘整」可以同时成立，互不覆盖。
    """
    views = [zs_view(z, i) for i, z in enumerate(zss)]
    if not views:
        return {}
    groups: dict[int, list[ZSView]] = {}
    for v in views:
        groups.setdefault(int(v.level), []).append(v)
    out: dict[int, list[TrendType]] = {}
    for lv in sorted(groups):
        seq = sorted(groups[lv], key=lambda z: z.t0)
        if seq:
            out[lv] = build_trend_types(seq, level=lv, divergences=divergences)
    return out


def merge_same_direction(trends: Sequence[TrendType]) -> list[TrendType]:
    """把相邻、同向、无反向走势间隔的趋势合并为一个更大趋势（趋势延伸）。

    段中枢链里常见的「上-上-上」如果中间只隔了一个盘整/转折中枢，
    原始分解会切成多个同向趋势；原文意义上这是同一个更大趋势的延伸。
    """
    out: list[TrendType] = []
    for tr in trends:
        if (out and out[-1].kind == "trend" and tr.kind == "trend"
                and out[-1].direction == tr.direction
                and out[-1].end_dt <= tr.start_dt):
            prev = out[-1]
            state = tr.state
            if prev.state == "diverged" and state == "forming":
                state = "forming"
            merged = TrendType(
                level=prev.level, kind="trend", direction=prev.direction,
                start_dt=prev.start_dt, end_dt=tr.end_dt,
                start_px=prev.start_px, end_px=tr.end_px,
                low=min(prev.low, tr.low), high=max(prev.high, tr.high),
                zs_indices=prev.zs_indices + tr.zs_indices,
                state=state,
                divergence=tr.divergence or prev.divergence,
                tentative=prev.tentative or tr.tentative,
            )
            out[-1] = merged
        else:
            out.append(tr)
    return out


def _match_divergence(divs: Sequence[dict], zs_group: Sequence[ZSView],
                      kind: str, direction: str) -> dict | None:
    """从 segDiv 事件里找与最后中枢时间重叠、方向一致的背驰（可选）。"""
    if kind != "trend" or direction not in ("up", "down"):
        return None
    want = "seg_top" if direction == "up" else "seg_bot"
    t0, t1 = zs_group[0].t0, zs_group[-1].t1
    for d in divs:
        raw = str(d.get("div_type") or d.get("type") or "").lower()
        dtp = ("seg_" + raw) if raw in ("top", "bot") else raw
        if dtp != want:
            continue
        t = d.get("t") or d.get("dt") or d.get("signal_dt")
        if t is None:
            continue
        try:
            dt = _dt(t)
        except Exception:
            continue
        if t0 <= dt <= t1:
            return dict(d)
    return None


def join_divergences(trends: Sequence[TrendType], divergences: Sequence[dict]) -> list[TrendType]:
    """把 segDiv 事件合入走势类型（重新计算 state/divergence）。"""
    out = []
    for tr in trends:
        if tr.kind != "trend" or not divergences:
            out.append(tr)
            continue
        zss = []
        for idx in tr.zs_indices:
            # 只用于时间范围；没有 ZSView 时用走势起止兜底
            zss.append(ZSView(idx=idx, zd=tr.low, zg=tr.high,
                              t0=tr.start_dt, t1=tr.end_dt, low=tr.low, high=tr.high))
        div = _match_divergence(divergences, zss, tr.kind, tr.direction)
        out.append(replace(tr, divergence=div,
                           state="diverged" if div and tr.state != "completed" else tr.state))
    return out


# ---------------------------------------------------------------- 高级别递归
def build_higher_level_zss(trends: Sequence[TrendType], *,
                           require_completed: bool = True) -> list[comp.Unit]:
    """次级别走势类型 → 高级别中枢（3 个区间重叠的三合一，复用 composition）。

    ⚠️ 2026-12-13 澄清（P2）：本函数**需要至少 3 个已完成走势类型**才能产出，
    依据是中枢定义「被至少三个连续次级别走势类型所重叠的部分」（第 17 课）。
    因此 `trendsHigh` 为空**通常是正常的**（当前数据不足 3 个已完成走势类型），
    不是缺陷。旧字段 `trendsHigh` 已由 `trendsByLevel` 取代，前端不再使用它
    （只把 `hlZs` 用于高级别中枢图层）。
    """
    units = []
    for tr in trends:
        if require_completed and tr.state not in ("completed", "diverged"):
            continue
        units.append(tr.to_unit())
    if len(units) < 3:
        return []
    # 走势类型边界来自中枢 t0/t1，中间可能有连接段空隙；这里按“顺序连续”分组
    res = comp.partition_units(units, require_adjacent=False)
    return list(res.best.groups) if res.best else []


def build_hierarchy(zss: Iterable[Any], *, max_levels: int = 3,
                    divergences: Sequence[dict] | None = None) -> list[list[TrendType]]:
    """逐级构建：段中枢 → 走势类型(L0) → 高级别中枢 → 走势类型(L1) → …

    返回 levels[0] = L0 走势类型列表，levels[1] = L1 ……
    高级别中枢只来自「三合一」；若不足 3 个走势单元则停止。
    """
    levels: list[list[TrendType]] = []
    cur_zss = list(zss)
    cur_level = 0
    cur_divs = list(divergences or [])
    while cur_zss and cur_level < max_levels:
        trends = build_trend_types(cur_zss, level=cur_level, divergences=cur_divs)
        levels.append(trends)
        groups = build_higher_level_zss(trends, require_completed=True)
        if len(groups) < 3:
            break
        # 高级别中枢 → ZSView → 下一轮走势类型
        next_zss = []
        for k, g in enumerate(groups):
            next_zss.append(ZSView(idx=k, zd=g.low, zg=g.high,
                                   t0=g.start_dt, t1=g.end_dt,
                                   low=g.low, high=g.high,
                                   formal=True, tentative=False))
        cur_zss = next_zss
        cur_level += 1
        cur_divs = []
    return levels
