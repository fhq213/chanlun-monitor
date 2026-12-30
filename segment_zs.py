"""段中枢（Segment Zhongshu）——原教旨派实现（17 / 18 / 20 / 40 课）。

纯函数模块：输入 `list[Segment]`，输出 `list[SegmentZS]`；**不 import czsc**。

区间构造（方案 §1.2，缠论第17课）：
  · 构成：至少 3 个线段的区间重叠（2026-09-22 起 `allow_tentative=True` 时**末段虚线段
    可参与成枢**，与 `segment_points.usable_indices` 同口径；早期「provisional 段不进
    中枢」的口径已被取代）；
  · 箱体 ZD（下沿）= max(前三段低点)、ZG（上沿）= min(前三段高点)，成立充要 ZD ≤ ZG；
  · 方向（内部构造）取**前三段的中间段**方向（下-上-下 → up 中枢；上-下-上 → down
    中枢）。⚠️ 与笔中枢 `bis[0].direction` 取法**刻意不同**（方案 §1.2 显式约定）。

延伸（缠论第17课 + text00026「围绕中枢的次级别波动必须触及中枢区间」）：
  · **箱体 ZG/ZD 由最初三段确定后锁定，延伸不重算**（F1，2026-09-18）；后续段只要
    与固定箱体 [ZD,ZG] 有重叠（触及）即纳入，否则延伸结束；
  · 随延伸扩大的是**波动极值 GG/DD**（GG=成员段高点之最高、DD=成员段低点之最低），
    与 czsc `ZS` 的独立 gg/dd 字段同构——箱体固定、波动区间另存。

升级（缠论第40课 text00040「中枢延伸不能超过 5 段，出现 6 段延伸+成枢 3 段=9 段
即构成更大级别中枢」「三个 5 分钟是 30 分钟，九段以后就成日线」）：
  · 成员段数 `n_seg ≥ 9` → `upgraded=True`（F2）：本级别中枢经延伸达 9 段自动升一级。

扩张（缠论第20课 + text00039/00043「两个都完全走出来的同级别中枢，其震荡高低点
GG/DD 有瞬间重合 → 扩张为高一级别中枢」）：
  · 判据用 **GG/DD 波动区间重叠**（F3），非箱体 ZG/ZD；
  · ⚠️ **非破坏式（①，2026-09-18 定稿）**：扩张**只在相邻两枢上打 `expanded=True`
    标记**，绝不替换紧致箱体。原因：段级别单笔常跨万点，一根趋势段被延伸吸收会把
    中枢 GG/DD 撑大、误把"依次趋势中枢"判成扩张并成万点巨枢（实测 16k）；缠论里扩张
    是"生成更高级别中枢、原低级别中枢仍在"的层级关系，故保留 level-1 紧致枢、仅标注
    扩张关系，下游（图表/背驰）始终用真实箱体。`mark_expanded=False` 可完全关闭标注。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import segment  # SEG_SKIP_KINDS 单一来源（2026-09-19 审计 P0-2）

# 缠论第40课：中枢延伸达 9 段（成枢 3 + 延伸 6）即升级为高一级别中枢。
UPGRADE_SEG_COUNT = 9


@dataclass
class SegmentZS:
    """一个段中枢：至少 3 个线段区间重叠；箱体锁定、波动区间(GG/DD)与升级/扩张标记分离。"""

    direction: str                 # 内部构造：up(上涨中枢, 下-上-下) / down(下跌中枢, 上-下-上)
    zd: float                      # 箱体下沿 = max(前三段低点)，延伸期间**固定**
    zg: float                      # 箱体上沿 = min(前三段高点)，延伸期间**固定**
    sdt: datetime
    edt: datetime
    seg_indices: tuple             # 成员段下标（指向传入的 segments 列表）
    n_seg: int                     # 成员段数（>=3）
    gg: float | None = None        # 波动最高点 = max(成员段高点)，随延伸扩大（扩张判据用）
    dd: float | None = None        # 波动最低点 = min(成员段低点)，随延伸扩大
    upgraded: bool = False         # F2：9 段延伸 → 级别升级
    expanded: bool = False         # F3：与相邻枢 GG/DD 重合（扩张关系），仅标记不改箱体
    expands_next: bool = False     # 与"下一个"枢构成扩张对 → 角标只在配对左侧枢标一次（每对只标一次）
    # ---- 后置标签（2026-09-22 用户口径）：都不参与「中枢是否成立」的判定 ----
    exited: bool = False           # 已离开：箱体之后出现过完全不触及 [zd,zg] 的段
    tentative: bool = False        # 暂定·可重绘：成员中含虚线段（未确认末段）
    # ---- 成立条件（2026-09-22 五段模型）：formal 参与下游门控 ----
    formal: bool = True            # 正式成立：离开段 e（与 A 无交集）已走出 ⟺ exited
    #   语义：formal ≡ exited。临时中枢（formal=False）= 最新一个中枢、其离开段尚未走出。
    #   用户 2026-09-22 三轮定稿：临时中枢**同样参与**段背驰/趋势链/三买/二买判定，
    #   只是其派生结论带**暂定身份**（provisional），正式中枢才产确认结论。
    #   ⚠️ 默认 True：直接构造（测试替身 / 旧代码）的 SegmentZS 视为「已正式成立」，
    #   只有 derive_segment_zs 会对「贴到数据末尾、离开段未走出」的那个显式标 False。
    #   ⚠️ 与 exited 的区别：formal 是**成立条件**（下游据此决定暂定/确认），
    #   exited 保留为观测标签（复盘/归档/筛选开关 only_exited 用）。
    # ---- 四结构状态机版（2026-09-24 用户口径，derive_segment_zs_v2 产出）----
    state: str = "confirmed"       # "confirmed"＝已成立（不再退行）/ "candidate"＝等待确认
    enter_idx: int | None = None   # 进入段下标（方向标签＝进入段方向；离开段兼任进入段）
    leave_idx: int | None = None   # 确定离开段下标（exited 的载体；候选期可回退，成立后定死）
    pending_leave_idx: int | None = None
    #   悬置段下标（2026-09-24 用户口径）：段**走出了本体、但未越出波动范围** →
    #   「没有确定的离开段」：后续段回到中枢即救回为延伸段，一直不回才落定为离开段。
    #   该状态期间 exited=False（尚无确定离开段）、且**不是成员**（不并入波动范围）。
    # ---- 角色时间线（2026-11-15，SEG-ROLES-CONTRACT §1；v2 产出）----
    # 全部有默认值：v1 / 直接构造的替身 / 旧序列化对象不受影响。
    # 语义：把「段在中枢里的身份」显式化；**身份可重叠**（同一段可同时是
    # extension 与 leave_candidate），不要为了"干净"互删。
    body_indices: tuple = ()          # 本体三段（原始 segments 下标）
    extension_indices: tuple = ()     # 本体后、仍在箱体/延伸身份中的段
    leave_candidates: tuple = ()      # 越过 [dd,gg] 且**尚未锁定**的段（可同时是 extension）
    pending_leave: int | None = None  # 悬置段（走出本体、仍在波动内）的原始段下标
    open_indices: tuple = ()          # 触及本体、待结算段的原始下标
    leave_connection: tuple = ()      # B 成立后：A.leave … B.enter 的全部段（离开段集合）
    role_audit: tuple = ()            # 可选：((idx, (role,...)), ...) 本中枢相关角色（稳定顺序）
    # ── 9 段升级后的**高级别箱体**（用户 2026-12-13 拍板口径 A）──────────────
    # 原文第 33 课：「每 3 段构成一个 5 分钟的中枢，这样也就可以解释成这是一个
    #   30 分钟的中枢」+ 第 17 课「至少三个连续次级别走势类型重叠的部分」
    #   ⇒ 高级别 ZD = max(3 个子中枢的 ZD)，高级别 ZG = min(3 个子中枢的 ZG)。
    # 本级别箱体 [zd,zg] 仍是最初三段的公共重叠（不变）；这两个字段只描述升级后的口径。
    # 三个子中枢**无公共重叠**时不认定升级（`upgraded=False`），两字段保持 None。
    hl_zd: float | None = None        # 高级别箱体下沿（9 段升级后）
    hl_zg: float | None = None        # 高级别箱体上沿（9 段升级后）

    def __post_init__(self):
        # 直接构造（未显式给 gg/dd）时，令波动区间退化为箱体，保持向后兼容。
        # P2-25：哨兵由 0.0 改为 None——价格恒非 0，但 0.0 哨兵与「合法零值」不可分，
        # None 语义更明确；构造后 gg/dd 必为 float（下游可安全做数值比较）。
        if self.gg is None:
            self.gg = self.zg
        if self.dd is None:
            self.dd = self.zd

    @property
    def body_end_idx(self) -> int:
        """**本体+延伸的末段下标**（＝成员中**不含离开段**的最后一个；空则 -1）。

        🔴 为什么必须用它而不是 `seg_indices[-1]`（2026-10-03 血泪）
        ----------------------------------------------------------
        2026-10-03 起「离开段 ∈ 成员」（用户口径：离开段就是中枢的最后一根延伸段），
        于是 `seg_indices[-1]` **不再等于「中枢的结束位置」** —— 它现在是**离开段自己**。

        所有语义为「**中枢之后**……」的判断（段背驰的"最后确认段必须已离开本中枢"、
        段背驰参照段的扫描区间、段三类点找"中枢后第一个突破段"、`_zs_before` 的先后）
        都必须改用本属性 —— 否则会**把离开段自己当成中枢内部**，判据整体前移一根。

        实测：`chanlun_engine.py` 的段背驰前提门 `leave_idx <= zs.seg_indices[-1]`
        在该改动后变成 `leave_idx <= leave_idx`（**恒真**）⇒ 段背驰被**全否**，
        refined 口径下 15m 夹具的段一/卖点从 220 掉到 186、`test_seg1_no_repeat`
        的"采样区间内一个段点都没出"直接失败。

        ⚠️ 反过来说：**迭代成员**（画图、算箱体、算波动范围）仍应用 `seg_indices`
        —— 那里离开段**应该**被包含。
        """
        idxs = self.seg_indices or ()
        if not idxs:
            return -1
        if self.leave_idx is not None and idxs[-1] == self.leave_idx:
            return int(idxs[-2]) if len(idxs) >= 2 else -1
        return int(idxs[-1])


def body_end_of(zs) -> int:
    """`SegmentZS.body_end_idx` 的**容错版** —— 鸭子类型替身/旧对象也能用。

    🔴 为什么需要它（2026-10-03 实测）
    ---------------------------------
    本项目的共享热路径大量用**假对象**驱动真实逻辑（`SimpleNamespace`、测试替身），
    它们只实现旧字段、**不会有新属性**。`segment_points._zs_before()` 一度直接读
    `zs.body_end_idx`，结果 `panels/data.py::_break_segment_outside_zs()` 里的
    `except Exception` 把 `AttributeError` 吞掉 ⇒ 返回 None，
    连带 `tests/test_seg_point_break.py` 两项静默失败。

    ⇒ 凡在**共享函数**里取该分界线，一律走本函数；`SegmentZS` 本体（有该属性）
    走快路径，替身按「无离开段」退化取 `seg_indices[-1]`（与旧行为一致）。
    """
    v = getattr(zs, "body_end_idx", None)
    if v is not None:
        return int(v)
    idxs = getattr(zs, "seg_indices", None) or ()
    if not idxs:
        return -1
    _leave = getattr(zs, "leave_idx", None)
    if _leave is not None and idxs[-1] == _leave:
        return int(idxs[-2]) if len(idxs) >= 2 else -1
    return int(idxs[-1])


def connection_span(zss, j: int) -> tuple | None:
    """「中枢连接段」的段下标区间 —— **单一来源**（2026-10-04 用户口径）。

    定义（用户三轮澄清定稿）：
      连接段(A→B) ＝ 从 **A 的离开段**（含）到 **B 的进入段**（含）之间的
      **全部段，不分方向、一段不落**。即 `[zss[j].leave_idx, zss[j+1].enter_idx]`。

    为什么需要它（用户指出、实测确认）：
      中枢 A 的离开段**不一定是单段** —— 离开后可能折返（但折返**没回到 A 的
      `[dd,gg]` 内**、不算回中枢）、再上冲、再折返……如此好几段，直到形成中枢 B。
      旧实现取"最后一条可用段"当离开段（往往是**延伸中的半活段**、力度天然偏小）
      ⇒ **必然误判背驰**。
      实测 BTCUSDT 15m（末 5000 根）：中枢[0](down, gg/dd=[62535,64500]) → 中枢[1]，
      中间跨 7 段（[10]up 64610 → [11]down → [12]up → [13]down → [14]up 70000
      → [15]down → [16]up 79500），是**一个连续离开**；逐段力度合计 26404，
      而旧口径只取 [10] 的 3751（差 7 倍）。
      另：中枢[4]（截图那段）连接段 [64..69] 力度 16356 vs 进入段 5979 ⇒ 比值 2.74
      **不背驰**；旧口径取活段 [66] 的 4362 ⇒ 0.73 误判背驰。

    返回 `(lo, hi)`（闭区间，含两端）；无相邻中枢/缺字段 ⇒ None。
    ⚠️ 多数情况 `A.leave_idx == B.enter_idx`（离开段兼任进入段）⇒ 区间退化为单段，
       与旧口径接近；**只有中间真夹了段时才是多段**（这才是旧实现出错的场景）。
    """
    if j < 0 or j + 1 >= len(zss):
        return None
    la = getattr(zss[j], "leave_idx", None)
    eb = getattr(zss[j + 1], "enter_idx", None)
    if la is None or eb is None:
        return None
    la, eb = int(la), int(eb)
    if la < 0 or eb < la:
        return None
    return (la, eb)


def connection_segments(segments, zss, j: int) -> list:
    """连接段覆盖的**段对象列表**（`connection_span` 的取值版，含边界检查）。"""
    sp = connection_span(zss, j)
    if sp is None:
        return []
    lo, hi = sp
    if not (0 <= lo <= hi < len(segments)):
        return []
    return [segments[k] for k in range(lo, hi + 1)]


# ================================================================ 角色时间线（2026-11-15）
# 契约：SEG-ROLES-CONTRACT.md §1/§3。把「段在中枢里的身份」显式化：
#   · 一个段可以同时有多个角色（extension / leave_candidate / …），这是正常状态；
#   · 未出现在任何中枢角色里的段标 `unassigned` —— 用来解释「25/26 这类空洞」，
#     而不是让它们凭空消失。
_ROLE_ORDER = ("enter", "body", "extension", "leave", "leave_candidate", "pending",
               "open", "leave_connection", "unassigned")


def _int_indices(value) -> list[int]:
    """tuple/list/None → 非负 int 列表（跳过脏元素；兼容替身/旧对象）。"""
    out: list[int] = []
    if value is None:
        return out
    try:
        items = list(value)
    except TypeError:
        items = [value]
    for item in items:
        try:
            idx = int(item)
        except (TypeError, ValueError):
            continue
        if idx >= 0 and idx not in out:
            out.append(idx)
    return out


def _role_map_of(zs) -> dict[int, list[str]]:
    """一个中枢 → `{原始段下标: [角色, ...]}`（角色顺序固定，审计/序列化稳定）。

    兼容策略：旧对象/直接构造的替身只有 `seg_indices`（没有新角色字段）时，
    把 `seg_indices` 整体视为 body（并带上 enter_idx）——审计视图因此不会"丢段"。
    """
    roles: dict[int, list[str]] = {}

    def _add(idx, role: str) -> None:
        try:
            i = int(idx)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return
        if i < 0:
            return
        bucket = roles.setdefault(i, [])
        if role not in bucket:
            bucket.append(role)

    _add(getattr(zs, "enter_idx", None), "enter")
    body = _int_indices(getattr(zs, "body_indices", ()))
    ext = _int_indices(getattr(zs, "extension_indices", ()))
    if not body and not ext:
        # v1 / 替身：无角色字段 → 用成员段兜底（与旧 seg_indices 口径一致）
        body = _int_indices(getattr(zs, "seg_indices", ()))
    for idx in body:
        _add(idx, "body")
    for idx in ext:
        _add(idx, "extension")
    # 2026-11-15 R48：离开段是独立角色（v3 不再把它塞进 extension）
    _add(getattr(zs, "leave_idx", None), "leave")
    for idx in _int_indices(getattr(zs, "leave_candidates", ())):
        _add(idx, "leave_candidate")
    _add(getattr(zs, "pending_leave", None), "pending")
    for idx in _int_indices(getattr(zs, "open_indices", ())):
        _add(idx, "open")
    for idx in _int_indices(getattr(zs, "leave_connection", ())):
        _add(idx, "leave_connection")
    return roles


def _role_audit_tuple(zs) -> tuple:
    """中枢自身的 `role_audit`：`((idx, (role,...)), ...)` 按 idx 升序。"""
    return tuple((idx, tuple(roles))
                 for idx, roles in sorted(_role_map_of(zs).items()))


def audit_segment_roles(segments, zss) -> list[dict]:
    """把每段在**全部**中枢里的角色摊平成逐段审计视图（契约 §1，纯函数）。

    返回 `[{i, roles:[...], start, end, dir}]`（按段下标升序）：
      · roles 用固定顺序 enter/body/extension/leave_candidate/pending/open/
        leave_connection/unassigned，同一段可多角色；
      · 未出现在任何中枢角色里的段 → `["unassigned"]`（解释"空洞"，不会凭空消失）。
    供 `chartapi.serialize.serialize_seg_roles`（/api/structures → segRoles）、
    `scripts/inspect_seg_roles.py` 与排查脚本共用。
    """
    merged: dict[int, list[str]] = {}
    for zs in zss or ():
        for idx, roles in _role_map_of(zs).items():
            bucket = merged.setdefault(idx, [])
            for role in roles:
                if role not in bucket:
                    bucket.append(role)
    out: list[dict] = []
    for i, seg in enumerate(segments or ()):
        roles = merged.get(i) or ["unassigned"]
        ordered = [r for r in _ROLE_ORDER if r in roles]
        out.append({
            "i": i,
            "roles": ordered,
            "start": getattr(seg, "start_dt", None),
            "end": getattr(seg, "end_dt", None),
            "dir": getattr(seg, "direction", None),
        })
    return out


def _ggdd_overlap(a: SegmentZS, b: SegmentZS) -> bool:
    """扩张判据（F3）：两中枢**波动区间 [dd,gg]** 是否有瞬间重合（缠论第20课）。"""
    # gg/dd 在 __post_init__ 恒赋为 zg/zd（float），断言仅用于类型窄化
    assert a.gg is not None and a.dd is not None and b.gg is not None and b.dd is not None
    return not (a.gg < b.dd or b.gg < a.dd)


@dataclass
class HighLevelZS:
    """高级别中枢（2026-09-22 用户双层模型）：由**升级中枢（n≥9）**升格 + 延伸 + 合并而成。

    用户拍板口径（三项定稿，见 docs/legacy/superseded/段中枢高级别体系三项口径定稿_2026-09-22.md）：
      · 高级别箱体用**波动区间 [dd, gg]**（整个 9+ 段的波动，而非最初三段的 [zd,zg]）；
      · **口径 1 延伸**：后面任意段触及 [dd,gg] 即吸收，高级箱继续长大（巨枢化）；
      · **口径 2 合并**：升级中枢只与升级中枢合并、未升级只与未升级合并；合并后达 9 段
        可升级；升级中枢之间扩张时，箱体取「先产生的那个升级中枢」的 [dd,gg]（不取包络）；
      · **理解 X**：本级别中枢全部保留，高级枢只是叠加出的新一层。
    """

    direction: str                 # 继承来源升级中枢的方向（中间段方向）
    dd: float                      # 高级别箱体下沿
    gg: float                      # 高级别箱体上沿
    sdt: datetime
    edt: datetime
    source_idx: int = -1           # 首个来源升级中枢在 seg_zs_list 中的下标
    member_indices: tuple = ()     # 高级别吸收的段下标（延伸段），供图上/复盘
    source_zss: tuple = ()         # 参与合并/升格的来源升级中枢下标（口径2）
    level: int = 2                 # 层级（2026-09-24 用户裁决「增加第三层」）：
    #   2＝高级别层（升级枢 / 扩张对 / 未升级 run 升格）；3＝由同级合并升级而来的更大级别层。
    #   **只到第 3 层**：第 3 层内部不再合并、**允许重叠**（用户 2026-09-24 补充口径）。


def _ovl_box(z: SegmentZS, lo: float, hi: float) -> bool:
    """段中枢 z 的波动区间 [dd,gg] 是否与给定箱体 [lo,hi] 有重合（口径 2 扩张/合并判据）。"""
    return not (float(z.gg) < lo or float(z.dd) > hi)


def _make_high_candidate(zss: list[SegmentZS], run: list[int],
                         box: tuple[float, float] | None = None) -> HighLevelZS:
    """把一段「同级且重叠」的源中枢 run 组装成高级枢候选。

    箱体**锚定**在 run 中先产生者（`zss[run[0]]`）的 [dd,gg]——后续成员即使越界也不扩大它
    （用户 2026-09-22「上下范围按先产生的那个升级中枢的 [GG,DD]」）。
    例外（用户 2026-09-24 裁决 B）：**两个本级别中枢扩张形成 a 时取包络**，
    此后 a 与其它高级中枢合并只取 a 的箱体——该情形由调用方经 `box` 显式传入。
    sdt=先者、edt=末者。
    """
    first, last = zss[run[0]], zss[run[-1]]
    dd, gg = ((float(first.dd), float(first.gg)) if box is None
              else (float(box[0]), float(box[1])))
    return HighLevelZS(
        direction=first.direction,
        dd=dd, gg=gg,
        sdt=first.sdt, edt=last.edt,
        source_idx=run[0], source_zss=tuple(run),
    )


def _build_same_level_candidates(
        zss: list[SegmentZS], upgrade_at: int,
        envelope: bool = True,
        merge_upgraded_runs: bool = True) -> list[HighLevelZS]:
    """口径 2 · 阶段 A：把本级别中枢扫成「同级合并」后的高级枢候选。

    单趟左到右扫描，规则（用户 2026-09-22 拍板）：
      1. **同级合并**：升级中枢只与**连续**升级中枢并入一条 run、未升级只与未升级并入；
         run 内后续成员须与 run 的**锚定箱**（先产生者 [dd,gg]）重合才加入（不扩大箱体）；
      2. **未升级 → 升级**：未升级 run 的成员段数累计达 `upgrade_at`（9）→ 整条 run **升格**
         为一个高级枢候选（锚定箱 = 先产生者 [dd,gg]）；不足 9 段则不产出高级枢；
      3. 升级 run 天然每个都是升级中枢 → 直接产出候选（含单枢成 run）。

    ⚠️ 阶段 A 只处理「同级」的连片合并；**升级中枢（含新升格）与前一个已升级中枢的跨-run
    扩张锚定**由阶段 C（`_merge_high_level_same_level`）在延伸之后补上——因为「未升格→升级」
    后它才具备与前枢合并的资格（对应规则「遇上前面的已升级中枢」）。理解 X：本级别中枢全保留。
    """
    cands: list[HighLevelZS] = []
    i, n = 0, len(zss)
    while i < n:
        if zss[i].upgraded:
            if not merge_upgraded_runs:
                # 分层模式：升级枢各自独立成第 2 层单位；同级合并交由 _promote_layers
                # （因为那里「合并即升级」→ 结果进入第 3 层）
                cands.append(_make_high_candidate(zss, [i]))
                i += 1
                continue
            run = [i]
            a_lo, a_hi = float(zss[i].dd), float(zss[i].gg)
            j = i + 1
            while j < n and zss[j].upgraded and _ovl_box(zss[j], a_lo, a_hi):
                run.append(j)
                # 裁决 B 补充：**同级**（升级枢 vs 升级枢）合并 → 继续取包络（a 随之变大）
                if envelope:
                    a_lo = min(a_lo, float(zss[j].dd))
                    a_hi = max(a_hi, float(zss[j].gg))
                j += 1
            cands.append(_make_high_candidate(
                zss, run,
                box=(a_lo, a_hi) if envelope else None))
            i = j
        else:
            run = [i]
            total = int(zss[i].n_seg)
            a_lo, a_hi = float(zss[i].dd), float(zss[i].gg)
            j = i + 1
            while j < n and (not zss[j].upgraded) and _ovl_box(zss[j], a_lo, a_hi):
                run.append(j)
                total += int(zss[j].n_seg)
                # 裁决 B：两个本级别中枢扩张形成 a → **取包络**；此后 a 与其它中枢合并
                # 只取 a 的箱体（不重新包络）——故仅对「第一次扩张合并」取包络。
                if envelope and len(run) == 2:
                    a_lo = min(a_lo, float(zss[j].dd))
                    a_hi = max(a_hi, float(zss[j].gg))
                j += 1
                if total >= upgrade_at:          # 累计达阈值 → 升格成高级枢
                    break
            if total >= upgrade_at:
                cands.append(_make_high_candidate(
                    zss, run,
                    box=(a_lo, a_hi) if envelope and len(run) >= 2 else None))
            i = j                                # 无论是否升格，run 已消费
    return cands


def _expansion_pair_candidates(
        zss: list[SegmentZS], covered: set[int]) -> list[HighLevelZS]:
    """**扩张对升格**（2026-09-24 用户口径）：相邻两个本级别中枢的波动范围 [dd,gg] 有重叠
    （＝中枢扩张）时，这一对升格为一个高级别中枢 a，与 n≥9 升级枢、同级合并枢**同权**
    参与后续高级别合并/趋势判定。

    用户原话：「离开段只离开中枢本体不离开极值，这样产生的中枢必然与前中枢形成扩张……
    扩张升级的中枢也要生效，但是是与其它同级别的升级中枢生效」；「组成这些扩张升级中枢的
    本体依旧保留生效」（本级别中枢全保留，本函数只**叠加**高级层）。

    箱体口径（用户 2026-09-24 裁决 B）：**两个本级别中枢的扩张取包络**
    （dd=min(两者 dd)、gg=max(两者 gg)）→ 得到扩张中枢 a；
    **但 a 一旦升级成立，之后与其它高级中枢合并时只能取 a 的 [dd,gg]**（不重新包络）——
    该「合并取先产生者」由 `_merge_high_level_same_level` 与 run 合并沿用既有口径实现。

    `covered` = 已经是高级单位（升级枢 / 同级合并 run / 扩张中枢）的本级别中枢下标集合：
    若扩张对任一方已在其中，则**不**生成扩张对（交由「合并取先产生者」路径处理，
    避免对已升级者重新包络）。
    """
    out: list[HighLevelZS] = []
    for i in range(len(zss) - 1):
        if i in covered or (i + 1) in covered:
            continue
        a, b = zss[i], zss[i + 1]
        if _ggdd_overlap(a, b):
            out.append(HighLevelZS(                       # 扩张 → 取包络成 a
                direction=a.direction,
                dd=min(float(a.dd), float(b.dd)),
                gg=max(float(a.gg), float(b.gg)),
                sdt=a.sdt, edt=b.edt,
                source_idx=i, source_zss=(i, i + 1),
            ))
            covered.add(i)
            covered.add(i + 1)                            # 已升格为 a：不再被别的扩张对重复包络
    return out


def _promote_layers(units: list[HighLevelZS], start_level: int = 2,
                    max_level: int = 5) -> dict[int, list[HighLevelZS]]:
    """**层级递进**（2026-09-24 用户裁决「增加第三层」）。

    规则（与用户口径同一套尺子递归）：
      · 同一层内**相邻且波动范围 [dd,gg] 重叠**的两个单位 ＝ 同级扩张 → **取包络合并**
        （用户：「如果 a 合并的是与 a 一个级别的中枢，dd/gg 就继续取包络继续升级」）；
      · 合并后的单位**升到上一层**（level+1）——这样本层只留下**级别齐整**的单位，
        不会出现「大小不一的高级单位混在同一层参与趋势判定」；
      · 升上去的单位在同一层内继续按同样规则合并（可继续深化），直到不再产生新合并。

    返回 {level: [units]}；`start_level` 为输入单位所在层（高级别＝2）。

    ⚠️ 用户 2026-09-24 裁决：**合并升层，但原层绘制与效果保留** —— 被合并掉的单位**不从
    本层剔除**（本层原样全保留、照常绘制与参与本层判定），合并结果**额外叠加**到上一层。
    即「叠加，不是替换」（与「本级别中枢全保留、高级层只叠加」同一精神）。"""
    out: dict[int, list[HighLevelZS]] = {}
    cur = list(units)
    lv = int(start_level)
    while cur and lv <= max_level:
        if lv >= max_level:
            # **只到 max_level 层**（用户 2026-09-24 补充：只到第三层）：
            # 本层内部**不再合并、允许重叠**，原样保留。
            out[lv] = list(cur)
            break
        merged: list[HighLevelZS] = []
        promoted: list[HighLevelZS] = []
        for u in cur:
            if merged and _hzs_overlap(merged[-1], u):
                prev = merged[-1]
                merged[-1] = HighLevelZS(          # 同级扩张 → 包络（继续放大）
                    direction=prev.direction,
                    dd=min(float(prev.dd), float(u.dd)),
                    gg=max(float(prev.gg), float(u.gg)),
                    sdt=prev.sdt, edt=max(prev.edt, u.edt),
                    source_idx=prev.source_idx,
                    member_indices=prev.member_indices + u.member_indices,
                    source_zss=prev.source_zss + u.source_zss,
                    level=lv + 1,                   # 同级合并 → 升级
                )
            else:
                merged.append(u)
        # 本层**全部原样保留**（含参与合并者）——「原层绘制和效果保留」
        out[lv] = list(cur)
        # 合并链的产物（发生过合并、level 已升）叠加到上一层
        promoted = [u for u in merged if int(getattr(u, "level", lv)) > lv]
        if not promoted:
            break
        cur = promoted
        lv += 1
    return out


def _hzs_overlap(a: HighLevelZS, b: HighLevelZS) -> bool:
    """两个高级单位波动范围是否重叠（扩张判据）。"""
    return not (float(a.gg) < float(b.dd) or float(a.dd) > float(b.gg))


def upgrade_box(segments, zs, at_least: int = 3) -> tuple[float, float] | None:
    """9 段升级枢的**高级别箱体**（用户 2026-12-13 拍板「口径 A」）。

    原文依据（第 33 课，逐字）：
      「9段以上的1分钟次级别走势，**每3段构成一个5分钟的中枢**，这样也就可以
        解释成这是一个30分钟的中枢。」
    配合第 17 课中枢定义「被至少**三个**连续次级别走势类型所重叠的部分」：
      ⇒ 高级别中枢 = 3 个本级别中枢的**重叠**：
          hl_zd = max(三个子中枢的 ZD)
          hl_zg = min(三个子中枢的 ZG)

    返回 (hl_zd, hl_zg)；若 `at_least` 个子中枢**无公共重叠**（hl_zd > hl_zg）→ None
    （此时不认定升级，见 derive_segment_zs_v2 的 upgraded 判定）。

    ⚠️ 成员按 `zs.seg_indices` 的**真实顺序**每 3 个一组（不能假设下标连续：
       实测 BTC 4h 升级枢成员是 5,6,7,8,9,12,13,14,15，中间缺 10、11）。
    ⚠️ 只用**前** `at_least` 个子中枢 —— 因为「中枢的延伸不能超过 5 段，出现 6 段延伸
       就构成更大级别的中枢」，升级那一刻的高级别箱体由最初的 3 个子中枢锁定。
    """
    mem = [int(x) for x in (getattr(zs, "seg_indices", ()) or ())]
    if len(mem) < 3 * at_least:
        return None
    subs: list[tuple[float, float]] = []
    for g in range(at_least):
        trio = []
        for k in mem[3 * g:3 * g + 3]:
            if 0 <= k < len(segments):
                trio.append(segments[k])
        if len(trio) < 3:
            return None
        subs.append((max(float(x.low) for x in trio),
                     min(float(x.high) for x in trio)))
    hl_zd = max(z for z, _ in subs)
    hl_zg = min(g for _, g in subs)
    if hl_zd > hl_zg:
        return None          # 无公共重叠 → 构不成高级别中枢
    return (hl_zd, hl_zg)


def derive_high_zs_layers(
    segments, zss: list[SegmentZS], *,
    extend_by_segment: bool = False,
    merge_same_level: bool = False,
    extend_grows_box: bool = False,
    high_from_expansion: bool = False,
    same_level_envelope: bool = True,
    upgrade_at: int = UPGRADE_SEG_COUNT,
    max_level: int = 3,
) -> dict[int, list[HighLevelZS]]:
    """分层高级别中枢（2026-09-24 用户裁决「增加第三层」）：
    先按既有口径取第 2 层候选，再做**同级合并 → 升级到第 3 层**的递进。

    返回 {2: [...], 3: [...]}：第 2 层＝级别齐整的高级别单位（升级枢/扩张对/未升级 run 升格），
    第 3 层＝由同级合并升级而来的更大级别单位。
    ⚠️ **只到第 3 层**（用户补充口径）：第 3 层内部**不再合并、允许重叠**——若第 3 层还要升级，
    就不升级了，保持各自独立。"""
    # ── 第 2 层：**完全沿用既有逻辑**（升级枢 run 合并 + 阶段 C 同级合并）
    #   用户裁决「合并升层，但原层绘制和效果保留」→ 第 2 层的单位集合、绘制与判定效果
    #   与单层模式**完全一致**，不因分层而改变。
    l2 = derive_high_level_zs(
        segments, zss,
        extend_by_segment=extend_by_segment,
        merge_same_level=merge_same_level,
        extend_grows_box=extend_grows_box,
        high_from_expansion=high_from_expansion,
        same_level_envelope=same_level_envelope,
        merge_upgraded_runs=True,
        stage_c=True,
        upgrade_at=upgrade_at,
    )
    # ── 第 3 层：**必须由第 2 层的单位扩展而来**（2026-12-13 修正）
    # 原文第 20 课「缠中说禅走势级别延续定理二」：
    #   「更大级别缠中说禅走势中枢产生，当且仅当围绕**连续两个同级别**缠中说禅
    #     走势中枢产生的波动区间产生重叠。」
    # ⇒ 第 N+1 层中枢只能来自「≥2 个第 N 层中枢」的波动区间重叠。
    #
    # ⚠️ 旧实现用「禁用同级合并的原始单位（l2_raw）」作为升层输入 —— 但那些单位
    #    其实就是第 2 层中枢本体，等于把「同级合并」在两层各做一次：
    #    `SEG_HIGH_MERGE_SAME_LEVEL=1` 时 l2 已是合并后的 1 个包络，
    #    l2_raw 再合并又得到**同一个包络** ⇒ 第 2 层与第 3 层完全相同（实测复现）。
    #    按定理二，只有 1 个第 2 层中枢时，第 3 层**必须为空**。
    for u in l2:
        u.level = 2
    layers = _promote_layers(l2, start_level=2, max_level=max_level)
    layers[2] = list(l2)          # 第 2 层＝既有结果（原层绘制与效果保留）
    layers.setdefault(3, [])
    return layers


def derive_high_level_zs(
    segments, zss: list[SegmentZS], *,
    extend_by_segment: bool = False,
    merge_same_level: bool = False,
    extend_grows_box: bool = False,
    high_from_expansion: bool = False,
    same_level_envelope: bool = True,
    merge_upgraded_runs: bool = True,
    stage_c: bool = True,
    upgrade_at: int = UPGRADE_SEG_COUNT,
) -> list[HighLevelZS]:
    """从段中枢列表构建**高级别中枢**（升格 + 口径1 延伸 + 口径2 合并/锚定）。

    纯函数：输入 `derive_segment_zs` 的段列表与中枢列表，输出 HighLevelZS（保持原顺序）。
    原级别中枢本体延伸**不受影响**——本函数只「叠加」高级别身份，不替换、不切开、不改动原中枢。

    参数：
      · merge_same_level（口径 2，默认关）—— 关闭时只把每个升级中枢（n≥upgrade_at）升格为
        一个独立高级枢（旧「方案 A 最小闭环」抽取）；开启时先按「同级合并 + 未升级升格」组候选，
        再在延伸后做「升级中枢扩张 → 合并、箱体锚定先产生者」；
      · extend_by_segment（口径 1，默认关）—— 每个高级枢向后吸收触及 [dd,gg] 的段，
        并把 edt / 成员段向后延伸；
      · extend_grows_box（2026-09-23 用户口径，默认关）—— 延伸时**高级箱是否跟着长大**：
        开＝边吸收边把 dd/gg 往外推（雪球 → 全域巨枢，高级趋势判定失效）；
        **关＝箱体在「高级枢形成的那一刻」锁定**，延伸只把时间与成员向后接长，不放大箱体。
        用户口径依据：普通中枢的箱体在形成时确定、延伸不改变它；只有「扩张/合并」才会
        重新确定一次范围——对应到高级层，即口径 2 的合并（取先产生者箱体）才变一次。
    生产由引擎按 config 传入（延伸默认开、箱体长大默认**关**），纯函数默认关以保合成单测契约。
    """
    # 高级枢候选：口径2 开→同级合并组候选（含未升级升格）；关→逐个升级中枢升格（旧抽取）
    if merge_same_level:
        out = _build_same_level_candidates(zss, upgrade_at,
                                           envelope=same_level_envelope,
                                           merge_upgraded_runs=merge_upgraded_runs)
    else:
        out = [
            HighLevelZS(
                direction=z.direction, dd=float(z.dd), gg=float(z.gg),
                sdt=z.sdt, edt=z.edt, source_idx=i, source_zss=(i,),
            )
            for i, z in enumerate(zss) if getattr(z, "upgraded", False)
        ]
    if high_from_expansion:
        # 扩张对升格（用户裁决 B）：两个**尚未成为高级单位**的本级别中枢扩张 → 取包络成 a；
        # a 之后再与其它高级中枢合并，只取 a 的 [dd,gg]（既有「合并取先产生者」口径）。
        covered = {int(j) for c in out for j in (c.source_zss or ())}
        extra = _expansion_pair_candidates(zss, covered)
        if extra:
            out = sorted(out + extra, key=lambda c: int(c.source_zss[0]))
    if extend_by_segment and segments:
        out = _extend_high_level_by_segment(segments, zss, out,
                                            grow_box=extend_grows_box)
    if merge_same_level and stage_c:
        out = _merge_high_level_same_level(zss, out, envelope=same_level_envelope)
    return out


def _extend_high_level_by_segment(
        segments, zss: list[SegmentZS],
        hzs: list[HighLevelZS], *, grow_box: bool = False) -> list[HighLevelZS]:
    """口径 1：高级别延伸（按段触及）。

    对每个高级枢，从其**最后一个来源中枢**的最后一个成员段之后开始，向后吸收**触及 [dd,gg]**
    的段（**恒按段内真极值 `[low,high]`**，与本级别触及口径一致）。

    ⚠️ 箱体是否随延伸长大由 `grow_box` 决定（2026-09-23 用户口径，默认**关**）：
      · grow_box=False（默认）—— **箱体在高级枢形成那一刻锁定**：只把 edt/成员段向后接长，
        dd/gg 不变。类比普通中枢：箱体在形成时确定，延伸不改变它。
      · grow_box=True —— 边吸收边把 dd/gg 往外推（雪球）：箱体越大越容易吸收下一段，
        最终把整段行情滚成一个全域巨枢，使高级别趋势判定失效（41 集实测：高级趋势命中
        9/41 → 0/41）。仅作对照/回退保留。
    """
    # 触及区间：**恒按段内真极值 [low,high]**（2026-10-03 删 `SEG_ZS_TOUCH_DRAWN` 后固化）。
    # 旧实现会并入 `start_px/end_px`（绘制区间），但 ① tail 端点档下两者恒等、
    # ② 离开段口径修订后「既是构成段又是离开段」的矛盾已从结构上消掉 ⇒ 无操作。
    seg_rng = [(float(s.low), float(s.high)) for s in segments]
    res: list[HighLevelZS] = []
    for hz in hzs:
        # 延伸起点 = 该高级枢最后一个来源中枢的「**本体+延伸**末段」之后
        # （合并 run 时取末个中枢）。
        # ⚠️ 用 `body_end_idx` 而非 `seg_indices[-1]`：离开段并入成员后后者是离开段自己，
        #    会把来源中枢的离开段从高级别延伸的候选集里漏掉（改前它本可被吸收）。
        src = zss[hz.source_zss[-1]] if hz.source_zss else zss[hz.source_idx]
        start = body_end_of(src) + 1
        dd, gg = hz.dd, hz.gg
        edt = hz.edt
        members: list[int] = []
        for i in range(start, len(segments)):
            lo, hi = seg_rng[i]
            if hi < dd or lo > gg:        # 未触及高级箱 → 高级别离开
                break
            members.append(i)
            if grow_box:                  # 仅旧（雪球）口径：箱体随吸收长大
                dd = min(dd, float(segments[i].low))
                gg = max(gg, float(segments[i].high))
            edt = segment.struct_end_dt(segments[i])
        res.append(HighLevelZS(
            direction=hz.direction, dd=dd, gg=gg,
            sdt=hz.sdt, edt=edt,
            source_idx=hz.source_idx, member_indices=tuple(members),
            source_zss=hz.source_zss,
        ))
    return res


def _end_px(seg) -> float:
    """段的**终点价**（离开段判定的唯一输入）。

    真实 `Segment` 一定有 `end_px`；但**测试替身/历史夹具**可能只给 `high/low`。
    此时按方向退化取值（与 `Segment.__init__` 同语义：上段终点=high、下段终点=low），
    **绝不能回落成 0.0** —— 0 会被判定为「终点远在箱体下方」，
    把每一段都误判成离开段（2026-10-03 实测：`tests/test_segment_zs_structure.py`
    的 `_seg` 夹具就没有 `end_px`，曾导致该文件 3 个用例全红）。
    """
    return segment.struct_end_px(seg)


def _merge_high_level_same_level(
        zss: list[SegmentZS], hzs: list[HighLevelZS],
        envelope: bool = True) -> list[HighLevelZS]:
    """口径 2 · 阶段 C：**同级**高级枢的扩张合并（在延伸之后）。

    相邻（列表序）的两个高级枢若 **扩张**（[dd,gg] 有重合）→ 合并为一个高级枢。

    箱体口径（用户 2026-09-24 裁决 B 补充）：**a 合并的是与 a 同一级别的中枢 → 取包络
    并继续升级**（`envelope=True`，当前默认）；只有合并**更低级别**的中枢时才取「a 自己的
    [dd,gg]」（该情形不发生在这一层——本级别中枢不参与高级枢之间的合并；`envelope=False`
    即旧「锚定先产生者」口径，保留作回退/对照）。

    ⚠️ 理解 X：本级别中枢保留，本函数只产出/合并**高级层**，不改 zss。
    ⚠️ 层级限制：当前系统只有「本级别 / 高级别」两层，「继续升级」在数据上表现为同级两个
    高级枢并为一个更大的高级枢（无第三层可承载），后续若要表达再上一级需扩展层数。
    """
    if not hzs:
        return []
    res: list[HighLevelZS] = [hzs[0]]
    for cur in hzs[1:]:
        prev = res[-1]
        # 扩张判据：两高级箱 [dd,gg] 有重合
        overlap = not (prev.gg < cur.dd or prev.dd > cur.gg)
        if overlap:
            if envelope:
                dd, gg = min(prev.dd, cur.dd), max(prev.gg, cur.gg)   # 同级 → 包络
            else:
                dd, gg = prev.dd, prev.gg                            # 回退口径：锚定先产生者
            res[-1] = HighLevelZS(
                direction=prev.direction,
                dd=dd, gg=gg,
                sdt=prev.sdt, edt=max(prev.edt, cur.edt),
                source_idx=prev.source_idx,
                member_indices=prev.member_indices + cur.member_indices,
                source_zss=prev.source_zss + cur.source_zss,
            )
        else:
            res.append(cur)
    return res


def high_level_same_direction_chain(hzs: list[HighLevelZS]) -> tuple[int, str | None]:
    """高级别中枢链的同向移动统计（复用「依次同向不重叠」逻辑，比较 dd/gg）。

    返回 (链长度, 移动方向)：
      · 链长度 —— 末尾连续「依次同向不重叠」的高级别中枢个数；
      · 移动方向 —— "up"（依次上移）/ "down"（依次下移）/ None。

    判据与 chanlun_engine._is_same_direction_move 完全同构，只是比较的是
    高级别箱体 [dd,gg]（而非本级别 [zd,zg]）：
      · prev.gg < cur.dd → up（依次上移，两高级别中枢不重叠）；
      · prev.dd > cur.gg → down（依次下移）；
      · 否则 None（区间重叠 = 高级别扩张，不构成依次同向移动）。
    """
    if not hzs:
        return 0, None
    chain = 1
    move: str | None = None
    for i in range(len(hzs) - 2, -1, -1):
        prev, cur = hzs[i], hzs[i + 1]
        if prev.gg < cur.dd:
            d = "up"
        elif prev.dd > cur.gg:
            d = "down"
        else:
            break
        if move is not None and d != move:
            break
        move = d
        chain += 1
    return chain, move


# ================= 走势类型 / 多级别共振 纯判据（2026-09-23 用户需求） =================

def classify_trend_type(n_same: int) -> str:
    """末尾依次同向中枢链长度 → 走势类型：≥2 趋势 / ==1 盘整 / 0 未成势。"""
    if n_same >= 2:
        return "trend"
    if n_same == 1:
        return "consolidation"
    return "none"


def is_multi_level_resonance(base: dict, high: dict, signal_dir,
                             higher: dict | None = None,
                             allow_l3: bool = False) -> bool:
    """多级别趋势共振判据（纯函数，可脱网单测）。

    条件（用户 2026-09-23 拍板「同向且与信号方向一致」）：
      · 本级别与高级别**同为趋势**（各自依次同向中枢链 ≥2）；
      · 两级别**移动方向一致**（base.move == high.move，绝不跨级混用中枢）；
      · **信号自身方向与该方向一致**（顶背驰/卖点=上，底背驰/买点=下）。
    base/high 为 {"type","move",...} 字典；signal_dir ∈ {"up","down",None}。

    ⚠️ 2026-09-24 用户裁决「让第 3 层也进入判定」：`higher` 传入第 3 层快照且
    `allow_l3=True` 时，**第 2 层不构成共振**的情况下再用第 3 层判一次
    （即「第 2 层无趋势时，用第 3 层的趋势参与共振」）。`higher=None` 时行为与旧版完全一致。
    """
    return resonance_level(base, high, signal_dir, higher,
                           allow_l3=allow_l3) is not None


def resonance_level(base: dict, high: dict, signal_dir,
                    higher: dict | None = None,
                    allow_l3: bool = False) -> int | None:
    """共振发生的级别：2（高级别层）／3（第 3 层）／None（无共振）。

    判据同 `is_multi_level_resonance`；本函数额外给出「是靠哪一层共振上的」，
    供图上与推送文案区分（例：`★` 与 `★(第3层)`）。
    """
    if signal_dir is None:
        return None

    def _ok(lv: dict | None) -> bool:
        return bool(lv) and (base.get("type") == "trend" and lv.get("type") == "trend"
                             and bool(base.get("move"))
                             and base.get("move") == lv.get("move")
                             and signal_dir == base.get("move"))

    if _ok(high):
        return 2
    if allow_l3 and higher is not None and _ok(higher):
        return 3
    return None


def derive_segment_zs(
    segments, *, min_seg: int = 3, mark_expanded: bool = True,
    upgrade_at: int = UPGRADE_SEG_COUNT,
    require_enter: bool = False, reject_data_edge: bool = False,
    allow_tentative: bool = False, only_exited: bool = False,
    canonical_connector: bool = False,
) -> list[SegmentZS]:
    """由线段序列识别并构建段中枢（方案 §2.2 + 缠论 17/20/40 课，F1/F2/F3）。

    ## 离开段口径（2026-10-03 用户拍板，v1 已与 v2 对齐）

    **离开段 = 中枢的最后一根延伸段**，且：
      · 它能被吸收 ⇒ **必然与 `[zd,zg]` 有交集**（它是「从中枢出去的那一段」，
        起点在中枢内）；
      · **本体三段不可兼任离开段**（下标必须 ≥ 本体之后）；
      · 终点已出本体 —— 若它又回到箱体里（终点在本体内），按「离开被救回」处理，
        它只是普通延伸段，此时**没有离开段** ⇒ 不是中枢（`formal=False`）。
    第一个**不触及**箱体的段是「离开之后的行情」（**回试段**），**不是**离开段。
    离开段的极值**不并入** GG/DD（波动范围是"是否离开"的判定基准）。

    ⚠️ **与 v2 的差异（仅此一处）**：v2 是状态机版，`open`（触及本体、待落定）与
    `pend`（出本体未出波动＝悬置）分离，离开段可**回退**复活；本函数是**静态扫描**，
    一次扫完即定，没有回退过程。两者在"离开段必须与 `[zd,zg]` 有交集、
    本体三段不兼任离开段、找不到离开段不是中枢"这三条上**完全一致**。
    `canonical_connector` 参数因此**不再区分行为**（离开段已含在成员内，
    下一中枢本体恒从 `last_rel + 1` 起），保留仅为不破坏调用方。

    segments     —— list[Segment]；
    min_seg      —— 最少成枢段数（硬性 ≥3；**第 17 课**走势中枢定义「至少三个连续次级别
                    走势类型的重叠部分」。⚠️ 原注写作"第20课"有误 —— 20 课讲扩张/GG-DD/
                    第三类买点定理。课次本身项目内标注「待核」，见总则 U4）；
    mark_expanded —— 是否标注相邻中枢的扩张关系（GG/DD 判据；**只标不合并**，①）；
    upgrade_at   —— 延伸升级阈值段数（默认 9，第40课）。

    ## 成立条件（2026-09-22 用户五段模型定稿，三轮对齐）

    有效中枢 = **进入段 a + 本体三段 b/c/d（重叠区 A）+ 离开段 e**。时序语义：
    中枢在**第三段走完那一刻**形成本体，但**「正式成立」须等离开段 e 走出**
    （e 是最后一根延伸段、终点已出本体、且与 A 有交集 —— 见上「离开段口径」）。
    e 走出前 = **临时中枢**（`formal=False`），且临时中枢**至多一个、恒为最新一个**
    （新中枢出现 ⟹ 旧中枢必已被结算为正式或失败，不存在历史悬置，实测 0 例）。

      · require_enter（条件①）—— 窗口不能从第 0 段起：中枢之前必须有可用段把它带进来。
        且**进入段 a 须与箱体 A 有交集**（硬约束，用户 2026-09-22 拍板；不触及则中枢失败）。
      · 条件②（原有）—— `zd = max(lows) ≤ zg = min(highs)`，实打实的公共重叠区；
      · 条件③（reject_data_edge）—— 尾部守卫：形成本体的第三段恰为最后一个可用段时不认定。
      · 条件④（formal）—— **有离开段才正式成立**：`formal = (leave_rel is not None)`
        （⚠️ 2026-10-03 改：旧版是 `formal = (j < n)`，即"存在一个不触及箱体的段"，
        那把**回试段**当成了离开段，与用户口径冲突）。
        找不到离开段 ⇒ 这个箱子不是中枢（照常输出但 `formal=False`）。
        ⚠️ 临时中枢（formal=False）**同样参与**段背驰/趋势链/三买/二买（用户 2026-09-22 拍板），
        只是其派生结论带**暂定身份**，见 downstream 注释。

    ## 触及口径：**恒按段内真极值 `[low, high]`**（2026-10-03 用户拍板，原开关已废）

    延伸吸收 / 离开判定中「段是否触及箱体」，一律用段内真极值区间 `[low, high]`。

    废止沿革（原先是 `touch_drawn: bool` 开关，True=绘制区间）：
      · 2026-09-22 用户裁决「一段不能既是构成段又是离开段」而引入（绘制区间口径），
        背景是当时端点被回切且相邻段共用转折点，实测约 1/3~2/5 的段 `start_px` 落在
        本段 `[low,high]` 之外（5m 37/93、1h 29/86）；
      · 2026-09-27 `SEG_ENDPOINT_MODE=tail` 后端点必落在段内 ⇒ 两套区间**恒等**
        ⇒ 开关退化为无操作；
      · 2026-10-03 离开段口径修订（「离开段必须与 `[zd,zg]` 有交集，且本身就是中枢的
        最后一根延伸段」）**从结构上消掉**了「既是构成段又是离开段」这个矛盾
        ⇒ 开关失去存在理由，**正式废止**。
    ⚠️ 箱体 ZG/ZD 同样按成枢三段 `[low,high]` 的公共重叠计算（从未改变过）。

    ## allow_tentative：虚线段参与（2026-09-22 用户要求）

    成员来源 = 已确认非退化段 **+ 末段虚线段（若为 provisional）**，与段背驰/段买卖点
    早已采用的 `segment_points.usable_indices(..., allow_tentative=True)` 同一口径。
    虚线段可作**延伸段**（箱体锁定不动，只延长中枢）或**箱体三段之一**（此时箱体用它的
    low/high，会随端点滚动而变）——后一种情形该中枢标 `tentative=True`（暂定·可重绘），
    下游（段背驰/买卖点）的结论也必须带暂定身份。
    未确认的**非末段**段一律排除（与 `usable_indices` 的严格口径一致）。

    ## 离开段 = 后置标签 + 后置筛选

    每个中枢带 `exited`（延伸因**遇到未触及箱体的段**而终止 ⟺ 已离开）。它只用于
    复盘/归档/背驰计算等下游，**不影响中枢是否存在**。
    `only_exited=True` 时返回列表被过滤为「已离开」的那些（**筛选开关**，不是生成开关）。

    ## canonical_connector：规范共用段（2026-09-22 用户拍板）

    缠论 a+A+b+B+c 的连接方式：上一中枢的**离开段**同时是下一中枢的**进入段**（过渡段），
    下一中枢的本体从其**下一段**开始。
      · True  —— 下一候选窗口从离开段**之后**起（`k = j + 1`）；
      · False —— 旧行为（`k = j`，下一本体第一段与上一离开段是同一段，两枢无过渡段）。
    生产由引擎按 config.SEG_ZS_CANONICAL_CONNECTOR（默认开）传入。

    ⚠️ 纯函数默认：`require_enter=False / reject_data_edge=False / allow_tentative=False /
    only_exited=False / canonical_connector=False` —— 保留
    「纯重叠 + 仅已确认段」的核心算法契约，便于合成单测。
    生产由引擎按 `config` 传入（`SEG_ZS_REQUIRE_ENTER` / `SEG_ZS_REJECT_DATA_EDGE` /
    `SEG_TENTATIVE_ENABLED` / `SEG_ZS_EXITED_ONLY`）。

    返回 list[SegmentZS]（**紧致 level-1 中枢**，箱体锁定），seg_indices 指向**原
    segments 列表**下标。扩张以 `expanded=True` 标注在成对相邻枢上，不替换箱体。
    """
    if min_seg < 3:
        raise ValueError(f"SEG_ZS_MIN_SEG 硬下限为 3，当前 {min_seg}")
    # 仅已确认段成枢（404 后验；保留原列表下标）。
    # P0-2/P2-1（2026-09-19 段系统审计，经用户确认）：同时排除退化段 kind。
    # derive_segments 把所有非末段无条件标 confirmed=True（含 kind="break"
    # 的单笔毁坏段），旧实现只过滤 confirmed → 实测实证 break 段入枢
    # 会压低 ZD、撑大 GG/DD、乃至翻转中枢方向，使段背驰突破判定/
    # 段三买破 ZG/段二买跌破 ZD 全部基于错误箱体。
    # 2026-09-22：成员来源再放宽一项 —— `allow_tentative=True` 时**允许末段虚线段**
    # （provisional）参与（与 segment_points.usable_indices 的严格口径一致：
    # 只有「末段且未确认且 kind=provisional」才放行；非末段的未确认段一律排除）。
    usable = [(i, s) for i, s in enumerate(segments)
              if getattr(s, "confirmed", False)
              and getattr(s, "kind", "normal")
              not in segment.SEG_SKIP_KINDS]
    if allow_tentative and segments:
        # R127：全部虚拟段（含分层虚拟段）与已确认段同等参与（v1 与 v2 同口径）。
        for _li, _seg in enumerate(segments):
            if bool(getattr(_seg, "confirmed", False)):
                continue
            _kind = str(getattr(_seg, "kind", "normal") or "normal")
            if _kind in segment.SEG_SKIP_KINDS:
                continue
            if _kind != "provisional" and not bool(
                    getattr(_seg, "_layered_virtual", False)):
                continue
            _b0, _b1 = getattr(_seg, "bi_indices", (0, -1))
            if (_b1 - _b0 + 1) >= 3:
                usable.append((_li, _seg))
    zss: list[SegmentZS] = []
    k = 0
    confirmed = usable          # 兼容既有变量名（下方逻辑原样复用）
    n = len(confirmed)
    # 每个可用段的「触及」价格范围：**恒按段内真极值 [low,high]**（见 docstring §触及口径）。
    # 旧实现会并入绘制端点 `start_px/end_px`，tail 端点档下已恒等，且离开段口径修订后
    # 该矛盾不复存在 ⇒ 2026-10-03 起直接取真极值。
    _rng: list[tuple[float, float]] = [(float(_s.low), float(_s.high))
                                      for _i, _s in confirmed]
    while k + min_seg <= n:
        if require_enter and k == 0:
            # 条件①：中枢不能从第 0 段起 —— 之前没有任何段把它「带进来」（孤立三段）。
            # 只可能发生在 k==0（其余窗口的 confirmed[k-1] 必为可用段）。
            k += 1
            continue
        window = confirmed[k:k + min_seg]
        lows = [float(s.low) for _, s in window]
        highs = [float(s.high) for _, s in window]
        # 箱体由最初 min_seg 段确定后【锁定】（F1）
        zd, zg = max(lows), min(highs)
        if zd > zg:
            k += 1                  # 前三段不重叠 → 该窗口不成枢，右移一位重试
            continue
        if require_enter:
            # 条件①强化（2026-09-22 用户拍板硬约束）：进入段 a 除「存在」外，
            # 还须**与箱体 A 有交集**（触及口径同上，即 _rng）——
            # a 完全在箱体上方/下方 = 走势没「进」中枢就跳过去了 → 中枢失败。
            _a = confirmed[k - 1][1]
            _alo, _ahi = _rng[k - 1]
            if _ahi < zd or _alo > zg:
                k += 1
                continue
        if reject_data_edge and (k + min_seg - 1) >= n - 1:
            # 条件③「尾部守卫」：形成中枢的**第三段恰是最后一个可用段** →
            # 数据到此为止（或后续只有未成段的行情），重叠区还没被任何后续段检验过，
            # 下一段可能立刻打穿它 → 暂不认定（等下一段出现后自然放行）。
            # ⚠️ 它**不是**「必须被离开」：中枢延伸多段、只是尚未离开，不归本守卫管。
            k += 1
            continue
        # 波动区间初值 = 成枢段全体（随延伸扩大）
        gg, dd = max(highs), min(lows)
        # 延伸：后续段【触及固定箱体】即纳入（F1），只扩波动区间、不动 ZD/ZG。
        # 「触及」按 _rng[j]（＝段内真极值 [low,high]，见 docstring §触及口径）。
        #
        # ⚠️ 2026-10-03（用户口径，与 v2 对齐）：**离开段 = 最后一个被吸收的段**
        #   （即中枢的最后一根延伸段），且它**必然与 [zd,zg] 有交集**（能被吸收即证明）。
        #   段的身份按**终点**判：终点在本体内 → 纯延伸段（极值并入）；终点出本体 →
        #   **这一段就是离开段**（极值**不并入**，见下方 leave 判定）。
        #   第一个**不触及**箱体的段是「离开之后的行情」（回试段），**不是**离开段。
        #   ⇒ 「找不到离开段的箱子不是中枢」：没有离开段 ⇒ formal=False（临时中枢）。
        j = k + min_seg
        while j < n:
            lo_j, hi_j = _rng[j]
            if hi_j < zd or lo_j > zg:                    # 未触及 [zd,zg] → 延伸结束
                break
            j += 1
        last_rel = j - 1                                  # 最后一个成员（含离开段）
        # ---- 离开段判定（用户 2026-10-03）----
        #   **离开段 = 最后一个被吸收的段**（中枢的最后一根延伸段），且必须**终点出本体**。
        #   ① 它能被吸收 ⇒ 必然与 [zd,zg] 有交集（满足"离开段必须碰过中枢"）；
        #   ② 下标 ≥ k+min_seg ⇒ **本体三段不可兼任离开段**；
        #   ③ 终点出本体 —— 若它又回到箱体里（终点在本体内），说明"离开被救回"，
        #      它就只是普通延伸段，此时**没有离开段** ⇒ 不是中枢（formal=False）。
        #   第一个**不触及**箱体的段是「离开之后的行情」（回试段），**不是**离开段。
        e_last = _end_px(confirmed[last_rel][1])
        leave_rel: int | None = None
        if last_rel >= k + min_seg and not (zd <= e_last <= zg):
            leave_rel = last_rel
        # 极值并入：最后一个成员若是**离开段**，其极值**不并入**波动范围
        # （波动范围是"是否离开"的判定基准，不能被离开段自己抬高）。
        for _x in range(k, last_rel + 1):
            if _x == leave_rel:
                continue
            gg = max(gg, float(confirmed[_x][1].high))
            dd = min(dd, float(confirmed[_x][1].low))
        first_seg = confirmed[k][1]
        last_seg = confirmed[last_rel][1]
        n_seg = last_rel - k + 1
        # 后置标签 + 成立条件（2026-10-03 用户口径改写）：
        #   exited / formal —— **有离开段**（离开段已走出本体）⟺ 正式成立。
        #     ⚠️ 与旧口径相反：旧版是 `j < n`（存在一个不触及箱体的段），
        #        那会把「回试段」当成离开段。
        #   tentative —— 成员中含**虚线段**（未确认末段）→ 箱体/端点可能随行情重绘。
        _tent = any(not bool(getattr(s, "confirmed", False))
                    for _, s in confirmed[k:last_rel + 1])
        zss.append(SegmentZS(
            direction=window[1][1].direction,   # 中间段方向，延伸/合并都不改
            zd=zd, zg=zg,
            sdt=first_seg.start_dt,
            edt=segment.struct_end_dt(last_seg),
            seg_indices=tuple(i for i, _ in confirmed[k:last_rel + 1]),
            n_seg=n_seg,
            gg=gg, dd=dd,
            upgraded=(n_seg >= upgrade_at),     # F2：延伸达 9 段 → 升一级
            tentative=_tent,                    # 后置标签：成员含虚线段（可重绘）
            exited=(leave_rel is not None),     # 后置标签：是否已有离开段
            formal=(leave_rel is not None),     # 成立条件：有离开段 = 正式成立
            leave_idx=(confirmed[leave_rel][0] if leave_rel is not None else None),
            # 进入段 = 本体前一段（与 v2 同口径；`require_enter=False` 时可能没有）
            enter_idx=(confirmed[k - 1][0] if k >= 1 else None),
        ))
        # 下一候选窗口起点（2026-10-03 用户口径）：**离开段已含在成员内**
        # （它是「最后一根延伸段」），故下一中枢本体恒从 `last_rel + 1` 起 ——
        # 缠论 a+A+b+B+c：上一中枢的离开段本身是成员，下一本体从它之后开始。
        # ⚠️ 因此 `canonical_connector` 不再区分两种行为（保留参数仅为不破坏调用方）；
        #    旧语义（True ⇒ k=j+1）会把离开段排除在成员外，与新口径冲突。
        k = last_rel + 1
    if only_exited:
        # **筛选开关**（不是生成开关）：只保留「已走出离开段」的中枢。
        # 打开它不会让别处的中枢生成不出来 —— 生成逻辑与它无关。
        zss = [z for z in zss if z.exited]
    # 扩张标注（F3，①非破坏式）：相邻中枢 GG/DD 重合 → 两枢都标 expanded=True，
    # 箱体保持紧致不替换。缠论扩张=「生成更高级别枢、原低级别枢仍在」的层级关系。
    if mark_expanded:
        for i in range(len(zss) - 1):
            if _ggdd_overlap(zss[i], zss[i + 1]):
                zss[i].expanded = True
                zss[i + 1].expanded = True
                zss[i].expands_next = True   # 角标只在配对左侧枢标一次（每对只标一次）
    return zss


# ============================================================================
# 四结构状态机版（2026-09-24 用户口径，取代/并列于上方静态扫描版）
# ============================================================================
# 用户口述的中枢生命周期（四结构）：
#   ①进入段（＝上一中枢的离开段） ②三段交替重叠确定本体与波动范围 ③延伸
#   ④离开段（必然由延伸段「走出本体」变身而来，本体三段不可兼任离开段）。
#     ⚠️ 2026-10-03 用户口径复核（本条为最终版，勿再改）：
#       · 离开段是「**从中枢出去的那一段**」，起于中枢内 ⇒ **必然与 [zd,zg] 有交集**；
#         与中枢毫无交集的段是「**离开之后的行情**」（回试段，三买看它回不回中枢）。
#       · 因此「当前段不触及本体」时**不得**直接判它为悬置/离开 —— 该分支已删。
#       · **找不到离开段的箱子不是中枢**：本体三段不能兼任离开段、又没有已落定的
#         延伸段可变身时，该候选作废、扫描继续（否则 `active.leave` 永远为 None，
#         而建新候选要求 `leave is not None` ⇒ 整条中枢链卡死）。
# 关键动态规则：
#   · 段身份按**结局**判定：段终点回到本体/波动内 → 延伸段（极值并入波动范围）；
#     段终点越出本体 → 离开段（越出波动范围＝确定离开；只出本体未出波动＝
#     「没有确定的离开段」，身份悬置，且它之后带出的中枢必然与旧枢扩张）。
#   · 悬置的救回：悬置离开段之后的段回到中枢本体 → 该离开段退回延伸段（候选期复活）。
#   · 中枢成立 = 进入段 + 三段重叠 + **一根被确认的延伸段**（延伸段完成＝其后一段出现）。
#     成立后不再退行，且**上一中枢的离开段就此坐实**（永不回退）。
#   · 作废链：等待确认的候选可多个并存；**新的中枢一旦确认，它前面所有未确认候选
#     全部作废**（不是复活为延伸，是作废）。无进入段前导的三段重叠＝非法
#     （离开段与本体段共用一段），不形成候选。
#   · 方向标签 = 进入段方向（「由上涨段带出＝上涨中枢」）。
# ============================================================================


def derive_segment_zs_v2(
    segments, *,
    require_enter: bool = True,
    allow_tentative: bool = False,
    min_seg: int = 3,
    upgrade_at: int = UPGRADE_SEG_COUNT,
    mark_expanded: bool = True,
    only_exited: bool = False,
    skip_unoverlapped_enter: bool = True,
) -> list[SegmentZS]:
    """四结构状态机版段中枢推导（2026-09-24 用户口径，并列于上方 v1 静态扫描）。

    生命周期（用户口述四结构）：
      ①进入段（＝上一中枢的离开段） ②三段交替重叠确定本体与波动范围 ③延伸
      ④离开段——必然由「走出本体的段」担任，本体三段不可兼任离开段。
    段身份按**结局**（段终点）判定，与 v1 的「触及即延伸」根本不同：
      · 段终点回到本体/波动内 → 延伸段，极值并入波动范围；
      · 段终点越出本体、未越出波动 → 「没有确定的离开段」（悬置）：
        后续段回到中枢 → 悬置段退回延伸段（救回/复活）；一直不回 → 落定为离开段，
        且它之后带出的中枢必然与旧枢波动搭界（扩张）；
      · 段终点越出波动范围 → 确定离开段，其极值**不并入**旧枢波动范围。
    中枢成立 = 进入段 + 三段重叠 + 一根**被确认的延伸段**（延伸段完成＝其后一段出现；
    悬置段被救回亦视同延伸段完成）。成立后不再退行，上一中枢的离开段就此坐实。
    作废链：等待确认的候选可多个并存；新中枢一旦确认，其前面所有未确认候选全部
    **作废**（不输出）。无进入段前导的三段重叠＝非法（离开段与本体段共用），不成候选。
    🔴 **进入段必须与本体 [zd,zg] 有交集**（`skip_unoverlapped_enter`，2026-10-04 用户
    口径，**覆盖 2026-09-24 的"不要求触及箱体"**）：找不到与之重叠的进入段 ⇒
    **该中枢不成立**，窗口右移一位继续找。进入段**不计入本体、不计入 dd/gg**。
    进入段是「上一中枢的离开段」时**同样严格要求**（一视同仁，不设豁免）。
    方向标签 = 进入段方向（「由上涨段带出＝上涨中枢」）。
    输出：confirmed（state="confirmed"/formal=True）＋ 活跃候选
    （state="candidate"/formal=False，下游结论自动带暂定身份）。
    """
    if min_seg < 3:
        raise ValueError(f"SEG_ZS_MIN_SEG 硬下限为 3，当前 {min_seg}")

    # 可用段（与 v1 同口径）：已确认非退化段 ＋ 末段虚线（allow_tentative）
    usable = [(i, s) for i, s in enumerate(segments)
              if getattr(s, "confirmed", False)
              and getattr(s, "kind", "normal") not in segment.SEG_SKIP_KINDS]
    if allow_tentative and segments:
        # R127（2026-12-18 用户拍板「放大虚拟段权限」）：**所有虚拟段**（不限末段）
        # 与已确认段同等参与中枢推导（延伸 / 悬置 / 离开 / 成枢窗口）。
        # 沿革：R117 修 `_usable`、R125 放行末段虚拟段、R126 修 `usable_indices`；
        # 此处升级为「全部虚拟段」—— 含虚段的中枢由 `_build` 标 tentative，
        # 产出的结论可被暂定撤销 / 回溯对账纠正（用户 2026-12-18 口径）。
        for _li, _seg in enumerate(segments):
            if bool(getattr(_seg, "confirmed", False)):
                continue
            _kind = str(getattr(_seg, "kind", "normal") or "normal")
            if _kind in segment.SEG_SKIP_KINDS:
                continue
            if _kind != "provisional" and not bool(
                    getattr(_seg, "_layered_virtual", False)):
                continue
            _b0, _b1 = getattr(_seg, "bi_indices", (0, -1))
            if (_b1 - _b0 + 1) >= 3:      # 活段至少三笔（与 segment_points._usable 同口径）
                usable.append((_li, _seg))
    n = len(usable)

    # 触及区间：**恒按段内真极值 [low,high]**（2026-10-03 删 `touch_drawn` 后固化）。
    # 旧实现在 touch_drawn=True 时并入绘制端点（与图上一致），但 tail 端点档下
    # 两者恒等、且离开段口径修订后该矛盾不复存在 ⇒ 已无必要。
    rng: list[tuple[float, float]] = [(float(_s.low), float(_s.high))
                                      for _oi, _s in usable]
    # 注：段「完成」＝其后一段出现。状态机在处理段 t 时即时结算 t-1 的身份
    # （见主循环 (1)），因此无需显式的完成标记数组；末段永不落定、不推框。

    def _touch(t: int, zd: float, zg: float) -> bool:
        lo, hi = rng[t]
        return not (hi < zd or lo > zg)

    confirmed: list[dict] = []    # 已确认中枢（运行态）
    waiting: list[dict] = []      # 未确认候选（注定作废，不输出）
    active: dict | None = None    # 当前活跃候选（candidate）或已确认中枢（confirmed）
    cur_leave: int | None = None  # 最近确定离开段（usable 下标）＝ 下一候选的进入段

    def _merge(rec: dict, t: int) -> None:
        rec["dd"] = min(rec["dd"], float(usable[t][1].low))
        rec["gg"] = max(rec["gg"], float(usable[t][1].high))

    def _admit_leave(rec: dict, p: int) -> None:
        """离开段**并入成员，但不并入波动范围**（2026-10-03 用户口径 B）。

        为什么分开：离开段按定义「本身就是中枢的最后一根延伸段」⇒ 必须是成员
        （`seg_indices` 含它，`n_seg` 计它）；但它的极值**不**并入 `[dd,gg]` ——
        波动范围是「是否离开」的判定基准，让离开段自己抬高基准会让判据失效。
        用户口径 B：形成新中枢则不并入，返回旧中枢则并入（后者由救回路径的
        `_merge` 承担，见 step (2)）。

        幂等：已在 `ext` 里则不重复追加（救回路径会把 leave 退回延伸段）。
        """
        if p not in rec["ext"]:
            rec["ext"].append(p)

    def _make_candidate(b: list[int], enter: int | None) -> dict:
        # ⚠️ 口径锁定（2026-10-04 用户裁决，**勿再当 bug 修**）：
        # zd/zg/dd/gg **恒只从本体段 `b` 取**，进入段 `enter` 整段**从不参与**。
        # 但注意 `b[0]`（本体首段）的**起点价 == 进入段终点价**（段端点相接的必然，
        # 实测 6/6 精确相等，误差 <1e-6）—— 因此进入段"砸的坑"仍会经由
        # `b[0]` 的**起点侧极值**（up 段取 low、down 段取 high）进入 dd/gg。
        # 用户 2026-10-04 明确裁决：**这不算污染** ——
        #   同一价位有两个身份：作为「进入段终点」不贡献，
        #   作为「本体首段起点」**肯定算本体首段自身的波动**。
        # ⇒ 例：BTCUSDT 15m ZS1 的 dd=68902.22 既是进入段 9 的终点、
        #   也是本体首段 10 的起点，它计入 dd **是正确行为**。
        # 若强行排除 `b[0]` 起点侧极值，实测会让 zd/zg 塌成零宽箱子
        # （BTC 15m ZS1 zd==zg==79472.22、ZS3 zd==zg==77164.06），
        # 触及判定退化、n_seg 骤降 ⇒ **该做法已被否决**。
        zd = max(float(usable[x][1].low) for x in b)
        zg = min(float(usable[x][1].high) for x in b)
        return {"kind": "candidate", "body": list(b), "ext": [], "open": None,
                "pend": None, "leave": None, "leave_locked": False,
                "zd": zd, "zg": zg,
                "dd": min(float(usable[x][1].low) for x in b),
                "gg": max(float(usable[x][1].high) for x in b),
                "enter": enter}

    def _confirm(rec: dict) -> None:
        """候选确认：转正式；作废 waiting 全部；上一中枢的离开段就此坐实。"""
        if rec["kind"] != "confirmed":
            rec["kind"] = "confirmed"
            confirmed.append(rec)
            waiting.clear()

    def _confirm_on_leave(rec: dict) -> None:
        """R41：候选一旦出现「离开段」，中枢即成立。

        2026-11-15 用户口径：中枢的进入段/离开段**只由与本中枢的关系决定**；
        不能因为后面还会出现新候选，就把已经拥有离开段的旧候选丢进 waiting。
        旧实现只在「延伸段完成」时确认，导致 69/70/71 这类已成立中枢被
        后面的新候选顶掉、图上缺枢。
        """
        if rec.get("kind") == "candidate" and rec.get("leave") is not None:
            _confirm(rec)

    for t in range(n):
        lo, hi = rng[t]

        # ---------- (1) 结算上一段（t-1）的身份：按其**终点价**三级判定 ----------
        #   终点在本体内 → 延伸段落定（极值并入波动范围）；
        #   终点在波动内、本体之外 → 悬置（「没有确定的离开段」，等待救回或落定）；
        #   终点越出波动 → 确定离开段（极值不并入）。已成立中枢的离开段定死不回退。
        confirmed_ext = False
        if active is not None and t > 0:
            p = t - 1
            is_open = active["open"] == p
            is_pend = active["pend"] == p
            is_leave = active["leave"] == p
            # 回退判据（2026-09-24 用户口径修正）：离开段在「以它为进入段的新中枢完成
            # 三段重叠（第三段已确认）」之前**都可以回退**——与旧中枢是否已成立无关。
            # 旧实现只允许"候选期"回退，导致已成立中枢的离开段把后续行情挡在门外，
            # 使新中枢起点被迫右移（abcd 变 bcd 的现场）。
            if is_open or is_pend or (is_leave and not active.get("leave_locked")):
                e = _end_px(usable[p][1])
                in_body = active["zd"] <= e <= active["zg"]
                in_wave = active["dd"] <= e <= active["gg"]
                if in_body:
                    _admit_leave(active, p)   # 落定为延伸段（幂等）
                    _merge(active, p)
                    confirmed_ext = True
                    if is_open:
                        active["open"] = None       # ⚠️ 必修：落定为延伸段后必须清空 open，
                        # 否则紧随其后「不触及本体的段」会被静默跳过（该判离开的段不判）
                    if is_pend:
                        active["pend"] = None
                    if is_leave:
                        active["leave"] = None
                        if cur_leave == p:
                            cur_leave = None
                elif in_wave:
                    if is_open:
                        active["open"] = None
                        active["pend"] = p
                    # pend/leave 维持现状，等待后续段救回或落定
                else:
                    if is_open:
                        active["open"] = None
                    if is_pend:
                        active["pend"] = None
                    active["leave"] = p
                    _admit_leave(active, p)   # 成员含离开段、极值不并入（B 口径）
                    cur_leave = p
                    _confirm_on_leave(active)
            if confirmed_ext:
                _confirm(active)                            # 第一根完成的延伸段 → 成立

        # ---------- (2) 当前段触及活跃中枢本体 ----------
        if active is not None and _touch(t, active["zd"], active["zg"]):
            if active["leave"] is not None and active.get("leave_locked"):
                pass  # 离开段已被新中枢锁定（新中枢三段重叠已完成）→ 回踩段悬空，不属任何中枢
            else:
                if active["pend"] is not None:
                    # 悬置段被救回 → 延伸段落定（已完成 → 候选就此成立）
                    p = active["pend"]
                    _admit_leave(active, p)   # 幂等：救回后极值**并入**（用户口径 B-①）
                    _merge(active, p)
                    active["pend"] = None
                    _confirm(active)
                if active["leave"] is not None and not active.get("leave_locked"):
                    # 候选期：确定离开段被回踩 → 退回延伸段（复活）
                    p = active["leave"]
                    _admit_leave(active, p)   # 已在 ext 里（幂等，不重复追加）
                    _merge(active, p)         # 回到旧中枢 ⇒ 极值并入（用户口径 B-①）
                    active["leave"] = None
                    if cur_leave == p:
                        cur_leave = None
                    _confirm(active)
                if active["leave"] is None:
                    active["open"] = t    # 触及本体、身份待下一段落定（极值暂不并入）

        # ---------- (3) 当前段不触及本体 → 离开方向 ----------
        if active is not None and not _touch(t, active["zd"], active["zg"]):
            if active["pend"] is not None:
                # 悬置段落定：行情未回中枢 → 确定离开段
                p = active["pend"]
                active["leave"] = p
                _admit_leave(active, p)       # 成员含离开段、极值不并入（B 口径）
                active["pend"] = None
                cur_leave = p
                _confirm_on_leave(active)
            elif active["leave"] is None and active["open"] is None:
                # ⚠️ 2026-10-03（用户口径）：**「找不到离开段的箱子就不是中枢」**。
                # 此情形下没有任何段能充当离开段：
                #   · 当前段与 [zd,zg] **无交集** ⇒ 不是离开段（离开段必须与中枢有交集，
                #     它是「从中枢出去的那一段」）；
                #   · 本体三段**不可兼任**本中枢的离开段（用户 2026-10-03 复核确认）；
                #   · `open is None` ⇒ 也没有任何"已触及本体、待落定"的延伸段可变身。
                # ⇒ 这个箱子永远拿不到离开段 ⇒ **它不是中枢** ⇒ 直接作废，
                #   并把扫描起点推到本体最后一段之后（`cur_leave` 语义＝下一候选的进入段），
                #   否则同一窗口会被反复重建、扫描永不推进。
                # 注：此前那条"当前段不触及本体却直接判悬置/离开"的分支已删除 ——
                #   它会让一个与中枢无交集的段充当离开段，与上述口径直接冲突。
                cur_leave = active["body"][-1]
                active = None
        # 已有确定离开段：后续离开方向的段属于离开后行情（离开段可回退，见 leave_locked）

        # ---------- (4) 新候选窗口：**从左往右找第一个三段重叠**（本体起点尽早锁定）----------
        # 2026-09-24 用户裁决（修正"本体晚一根"）：
        #   · 扫描方向改为「**从左往右找第一个能形成三段重叠的位置**」，一旦找到就钉死，
        #     此后新来的段只能是延伸/离开段，**绝不允许把本体起点往右挪**；
        #   · 旧实现只检查「以最新一根段结尾的三连」→ 最左窗口一旦被跳过就永不回头，
        #     于是永远吃掉最后三段（abcd 变 bcd），这正是"晚一笔"的根因；
        #   · **进入段＝本体的前一段**（按段号取 `_k - 1`，天然不依赖身份判定）。
        #     ⚠️ 2026-10-04 用户口径修订（**覆盖 2026-09-24 的"不要求触及箱体"**）：
        #     **进入段必须与中枢本体 [zd,zg] 有交集**；找不到与之重叠的进入段 ⇒
        #     **该中枢不成立**（窗口右移一位继续找）。进入段**仍不计入本体、不计入 dd/gg**。
        #     一视同仁：进入段即使是「上一中枢的离开段」也照样严格要求。
        #     实测影响（BTC/ETH/BNB 三品种四周期）：4 个中枢因此作废，
        #     如 BTC 15m ZS0 的进入段 9 ∈ [68902.22, 70000] 与本体 [76643.72, 78828.15]
        #     **完全无交集**（中途跳空跳过）⇒ 该中枢按新口径不成立。
        if active is None or active["leave"] is not None:
            start = 0
            if cur_leave is not None:
                start = max(start, cur_leave + 1)
            if active is not None and active["leave"] is not None:
                start = max(start, active["leave"] + 1)
            if True:
                for _k in range(start, t - min_seg + 2):
                    if _k < 1:
                        continue        # 无进入段前导 → 非法（离开段与本体段共用一段）
                    _b = list(range(_k, _k + min_seg))
                    lows = [float(usable[x][1].low) for x in _b]
                    highs = [float(usable[x][1].high) for x in _b]
                    zd, zg = max(lows), min(highs)
                    if zd > zg:
                        continue        # 该窗口不重叠 → 继续右移一根
                    if skip_unoverlapped_enter:
                        # 条件⑤（2026-10-04 用户口径）：进入段必须与本体 [zd,zg] 有交集。
                        # 触及口径与 v1/触及判定一致 —— **恒按段内真极值 [low,high]**。
                        # 进入段完全在箱体上方/下方 ⇒ 走势没「进」中枢就跳过去了 ⇒ 不成枢。
                        _a = usable[_k - 1][1]
                        if float(_a.high) < zd or float(_a.low) > zg:
                            continue    # 右移一位继续找（本窗口作废，不锁死该区域）
                    new_c = _make_candidate(_b, _k - 1)     # 进入段＝本体前一段
                    # 用户口径：以离开段为进入段的新中枢**完成三段重叠且第三段已确认**时，
                    # 离开段就坐实为进入段，从此不可再回退成延伸段。
                    if (active is not None and active["leave"] is not None
                            and bool(getattr(usable[_b[min_seg - 1]][1],
                                             "confirmed", False))):
                        active["leave_locked"] = True
                    if active is not None and active["kind"] == "candidate":
                        waiting.append(active)             # 旧候选转入等待（注定作废）
                    active = new_c
                    break

    # ---- 汇总输出：confirmed ＋ 活跃候选（waiting 全部作废，不输出）----
    def _build(rec: dict, state: str) -> SegmentZS:
        # 2026-11-15 R53：离开段从成员中彻底剔除，单独保留 leave_idx。
        # 旧实现 _admit_leave 会把 leave 塞进 rec["ext"]，导致 seg_indices /
        # n_seg / edt 仍把离开段算进中枢范围；这里只把它当独立元素。
        _leave_x = rec["leave"]
        _ext_member = [x for x in rec["ext"] if x != _leave_x]
        idxs = list(rec["body"]) + _ext_member
        # 未落定段（open）的处理（用户 2026-09-24 裁决 A：**算延伸段成员**）：
        #   · 一律计入成员（seg_indices / n_seg）——它触及过本体，身份是「延伸段，可能变身离开段」；
        #   · 但**极值暂不并入**波动范围（dd/gg）：波动范围是「是否离开」的判定基准，
        #     若让待定段把基准抬高（如冲到远离本体的高位），离开判据会被自己抬高而失效；
        #     落定为延伸段后再并入（`_merge` 只在落定时调用）。
        #   · 终点走出本体、仍在波动内 → 同时通过 pending_leave_idx 暴露「没有确定的离开段」。
        pending = rec["pend"]
        _open_t = rec["open"]
        if _open_t is not None:
            idxs.append(_open_t)
            _e = _end_px(usable[_open_t][1])
            if not (rec["zd"] <= _e <= rec["zg"]) and rec["dd"] <= _e <= rec["gg"]:
                pending = _open_t if pending is None else pending
        segs_ = [usable[x][1] for x in idxs]
        tent = any(not bool(getattr(x, "confirmed", False)) for x in segs_)
        if (_leave_x is not None
                and not bool(getattr(usable[_leave_x][1], "confirmed", False))):
            tent = True
        enter = rec["enter"]
        dir_seg = usable[enter][1] if enter is not None else segs_[1]
        # ---- 角色时间线（v2，契约 §1）----
        # 原始段下标（usable 下标 → segments 下标）；同一段允许多角色。
        body_raw = tuple(int(usable[x][0]) for x in rec["body"])
        ext_raw = tuple(int(usable[x][0]) for x in _ext_member)
        open_raw = (int(usable[_open_t][0]),) if _open_t is not None else ()
        pending_raw = int(usable[pending][0]) if pending is not None else None
        # 离开候选 = 已越过 [dd,gg] 且**尚未被 B 锁定**的段（通常就是 rec["leave"]；
        # 它同时也在 rec["ext"] 里 = extension 身份，契约明确允许重叠）。
        # 离开段是独立元素；不再混进 extension/leave_candidates 的范围身份。
        leave_cand: list[int] = []
        zs_obj = SegmentZS(
            direction=dir_seg.direction,
            zd=rec["zd"], zg=rec["zg"],
            sdt=segs_[0].start_dt, edt=segment.struct_end_dt(segs_[-1]),
            seg_indices=tuple(usable[x][0] for x in idxs),
            n_seg=len(idxs),
            gg=rec["gg"], dd=rec["dd"],
            upgraded=(len(idxs) >= upgrade_at),
            exited=(rec["leave"] is not None),
            tentative=tent,
            formal=(state == "confirmed"),
            state=state,
            enter_idx=(usable[enter][0] if enter is not None else None),
            leave_idx=(usable[rec["leave"]][0] if rec["leave"] is not None else None),
            pending_leave_idx=(usable[pending][0] if pending is not None else None),
            body_indices=body_raw,
            extension_indices=ext_raw,
            leave_candidates=tuple(leave_cand),
            pending_leave=pending_raw,
            open_indices=open_raw,
        )
        zs_obj.role_audit = _role_audit_tuple(zs_obj)
        # 9 段升级：按口径 A 计算高级别箱体；三个子中枢无公共重叠 ⇒ **不认定升级**
        # （用户 2026-12-13 拍板 Q2；原文 17 课要求「三个连续次级别走势类型重叠的部分」）
        if int(zs_obj.n_seg) >= upgrade_at:
            _box = upgrade_box(segments, zs_obj)
            if _box is None:
                zs_obj.upgraded = False
            else:
                zs_obj.hl_zd, zs_obj.hl_zg = float(_box[0]), float(_box[1])
        return zs_obj

    zss = [_build(rec, "confirmed") for rec in confirmed]
    if active is not None and active["kind"] == "candidate":
        zss.append(_build(active, "candidate"))
    # 2026-11-17 R64：中枢本体/延伸的**段成员**必须互斥。
    # v2 的确认流程可能把一段同时收进前中枢 ext 和后中枢 body（实测 SOXL
    # ZS8 extr=62、ZS9 body=62），使两个箱体横向重叠。进入/离开段允许共用，
    # 但不在 seg_indices 里；这里按输出成员做兜底：
    #   · 若重叠段只在前中枢的 extension 中 → 从前中枢剔除该延伸段；
    #   · 若重叠段在前中枢 body 中 → 后中枢无效，直接丢弃。
    def _trim_prev_extension(prev: SegmentZS, overlap: set[int]) -> bool:
        ext = {int(x) for x in prev.extension_indices}
        removable = overlap & ext
        if not removable:
            return False
        prev.extension_indices = tuple(
            int(x) for x in prev.extension_indices if int(x) not in removable)
        prev.seg_indices = tuple(
            int(x) for x in prev.seg_indices if int(x) not in removable)
        prev.n_seg = len(prev.seg_indices)
        prev.upgraded = bool(prev.n_seg >= upgrade_at)
        if prev.seg_indices:
            members = [int(x) for x in prev.seg_indices]
            prev.gg = max(float(segments[i].high) for i in members)
            prev.dd = min(float(segments[i].low) for i in members)
            prev.edt = segment.struct_end_dt(segments[members[-1]])
        prev.role_audit = _role_audit_tuple(prev)
        return True

    _used_members: set[int] = set()
    _exclusive: list[SegmentZS] = []
    for _z in zss:
        _members = {int(x) for x in _z.seg_indices}
        _overlap = _members & _used_members
        if _overlap:
            _bad = False
            for _prev in _exclusive:
                _p_overlap = _members & {int(x) for x in _prev.seg_indices}
                if not _p_overlap:
                    continue
                if not _trim_prev_extension(_prev, _p_overlap):
                    _bad = True
                    break
            # 剔除前中枢 extension 后，used 必须同步收缩；否则 62 仍被当作
            # “已用”，会把本应成立的后一个中枢误删（ZS9 就是这样消失的）。
            _used_members = {int(x) for _p in _exclusive for x in _p.seg_indices}
            _overlap = _members & _used_members
            if _bad or (_overlap and _z.formal):
                # 重叠落在前中枢本体，或后中枢自身是确认中枢 → 保留先出现者，丢弃后者
                continue
            if _overlap:
                continue
        _exclusive.append(_z)
        _used_members |= {int(x) for x in _z.seg_indices}
    zss = _exclusive

    # 2026-11-21 R83：中枢「左右边界」必须互斥。
    # R64 只保证**段成员不重复**，但两个中枢仍可能**时间上互相嵌套**：
    # 实测 KORUUSDT 15m：ZS2 body[4,5,6] ext[10] → 11-13 16:00~11-17 23:00；
    # ZS3 body[7,8,9] → 11-15 09:00 起 ⇒ ZS3 整个落在 ZS2 的 extension 范围里，
    # 图上两个箱子横向重叠（用户报障："中枢是不允许重叠的"）。
    # 根因：后一个中枢成立后，前一个中枢仍把**更靠后**的段当成自己的延伸段。
    # 处理（按段下标先排序，保证相邻关系正确）：
    #   · 前中枢的 extension 中，凡下标 ≥ 后中枢最小成员 → 一律剔除并重算范围；
    #   · 若前中枢**本体**已越过后中枢起点（真嵌套）→ 保留先成立者，丢弃后中枢。
    def _recalc_zs(z: SegmentZS) -> None:
        members = [int(x) for x in z.seg_indices]
        z.n_seg = len(members)
        z.upgraded = bool(z.n_seg >= upgrade_at)
        if members:
            z.gg = max(float(segments[i].high) for i in members)
            z.dd = min(float(segments[i].low) for i in members)
            z.edt = segment.struct_end_dt(segments[members[-1]])
        z.role_audit = _role_audit_tuple(z)

    def _first_member_idx(z: SegmentZS) -> int:
        members = [int(x) for x in z.seg_indices]
        return members[0] if members else 10 ** 9

    zss.sort(key=_first_member_idx)
    _kept: list[SegmentZS] = []
    for _z in zss:
        if not _kept:
            _kept.append(_z)
            continue
        _prev = _kept[-1]
        _next_min = _first_member_idx(_z)
        _prev_body = [int(x) for x in _prev.body_indices]
        if _prev_body and max(_prev_body) >= _next_min:
            # 前中枢本体已经越过后中枢起点：真嵌套，后中枢不成立
            continue
        _prev_members = [int(x) for x in _prev.seg_indices]
        if any(m >= _next_min for m in _prev_members):
            _prev.seg_indices = tuple(m for m in _prev_members if m < _next_min)
            _prev.extension_indices = tuple(
                int(x) for x in _prev.extension_indices if int(x) < _next_min)
            _prev.body_indices = tuple(
                int(x) for x in _prev.body_indices if int(x) < _next_min)
            _recalc_zs(_prev)
        _kept.append(_z)
    zss = _kept
    if only_exited:
        zss = [z for z in zss if z.exited]
    if mark_expanded:
        for i in range(len(zss) - 1):
            if _ggdd_overlap(zss[i], zss[i + 1]):
                zss[i].expanded = True
                zss[i + 1].expanded = True
                zss[i].expands_next = True
    # ---- 角色时间线②：相邻中枢 A/B 的离开段集合（契约 §1）----
    # span = [A.leave_idx, B.enter_idx]（闭区间，connection_span 单一来源）。
    # A.leave == B.enter 时区间退化为单段、天然只出现一次；B 的 enter 身份保留在
    # B 的 enter_idx 上 ⇒ 两个中枢都看得见这一段（身份重叠正常，不互删）。
    for i in range(len(zss) - 1):
        span = connection_span(zss, i)
        if span is None:
            continue
        lo, hi = int(span[0]), int(span[1])
        if not (0 <= lo <= hi < len(segments)):
            continue
        zss[i].leave_connection = tuple(range(lo, hi + 1))
        zss[i].role_audit = _role_audit_tuple(zss[i])
    # ── Q3 已撤销（用户 2026-12-13 二次确认）──────────────────────────────
    # 曾在此执行「升级枢在高级别层截断 + 释放段重建」，产生**嵌套中枢**：
    #   实测 BTCUSDT 5m：ZS5 n=12 箱体[46067,47314]，截断释放段 42/43/44 后
    #   重建出 ZS6 箱体[46407,47067] —— 完全落在 ZS5 箱体内，且 ZS6 全部段
    #   都触及 ZS5 的 [ZD,ZG]。
    # 原文第 20 课·走势中枢中心定理一：
    #   「走势中枢的延伸等价于任意区间 [dn，gn] 与 [ZD，ZG] 有重叠。」
    #   ⇒ 这些段本就是 ZS5 的延伸，不能切走另立中枢。
    # 第 33 课「延伸不超过 5 段就构成更大级别的中枢」是**解读层面**
    #   （9 段可重读为一个更大级别中枢），不是**成员截断**。
    # 因此：成员 = 所有连续触及本级别箱体的段（不截断）；
    #       n ≥ 9 只做 upgraded 标记 + 口径 A 高级别箱体，供上层解读。
    return zss
