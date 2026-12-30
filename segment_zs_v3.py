"""段中枢推导 v3 —— 「初始体 → 向前找进入段 → 向后等离开段」+ 段使用账本。

本模块是 2026-11-15 用户口径的**旁路实现**，不替换 `segment_zs.py` 的 v1/v2：

  · 先独立寻找三根连续、有公共重叠的段作为初始体；
  · 再向前搜索最近一根与初始体 [ZD,ZG] 有交集的段作为进入段；
  · 找不到进入段 → 这个初始体不成立；
  · 进入段确定后向后找/等离开段：离开段不能与初始体共用，可以是虚拟末段；
  · 离开尝试若重新触及本体，则退回 extension；只有最后一次离开尝试才是 leave；
  · 找到离开段 → 中枢正式成立；没有离开段 → 只输出候选中枢；
  · 段使用账本：普通段最多属于一个中枢；唯一允许的重叠是
        A.leave == B.enter（相邻两中枢的边界段）。
    任何段不能同时进入 A/B 的非边界角色，更不能进入更远的 C。

与 v2 的关键差异：
  - 不把“上一个中枢的离开段”当扫描起点/默认进入段；
  - 不要求进入段是初始体的紧邻前一段，而是向前搜索；
  - 中枢正式成立必须有离开段（延伸段完成不确认）；
  - 生成时做全局段角色校验，而不是事后审计。

输出复用 `segment_zs.SegmentZS`，下游字段兼容。
"""
from __future__ import annotations

from dataclasses import dataclass

import segment
import segment_zs

_EPS = 1e-9


@dataclass
class _Claim:
    idx: int          # 原始 segments 下标
    zs_id: int
    role: str         # body / extension / enter / leave


class _Ledger:
    """段使用账本：每个原始段 → [(中枢 id, 角色), ...]。"""

    def __init__(self) -> None:
        self.usage: dict[int, list[tuple[int, str]]] = {}

    def allowed(self, idx: int, role: str, prev_zs_id: int | None) -> bool:
        used = self.usage.get(idx) or []
        if not used:
            return True
        # 唯一允许的重叠：本中枢进入段 = 上一中枢离开段
        if role == "enter" and prev_zs_id is not None:
            return (len(used) == 1
                    and used[0][0] == prev_zs_id
                    and used[0][1] == "leave")
        return False

    def add(self, idx: int, zs_id: int, role: str) -> None:
        self.usage.setdefault(idx, []).append((zs_id, role))

    def roles_of(self, idx: int) -> tuple[tuple[int, str], ...]:
        return tuple(self.usage.get(idx) or ())


def _usable(segments, allow_tentative: bool) -> list[tuple[int, object]]:
    out: list[tuple[int, object]] = []
    for i, s in enumerate(segments):
        if getattr(s, "confirmed", False) and getattr(s, "kind", "normal") not in segment.SEG_SKIP_KINDS:
            out.append((i, s))
    if allow_tentative and segments:
        li = len(segments) - 1
        last = segments[li]
        if (getattr(last, "kind", "normal") == "provisional"
                and not bool(getattr(last, "confirmed", False))):
            out.append((li, last))
    return out


def _overlap(a, zd: float, zg: float) -> bool:
    return not (float(a.high) < zd - _EPS or float(a.low) > zg + _EPS)


def _touch(a, zd: float, zg: float) -> bool:
    return _overlap(a, zd, zg)


def _range(seg):
    return float(seg.low), float(seg.high)


def _fmt_dt(seg):
    return getattr(seg, "start_dt", None)


def _end_dt(seg):
    try:
        return segment.struct_end_dt(seg)
    except Exception:  # noqa: BLE001
        return getattr(seg, "end_dt", None)


def derive_segment_zs_v3(
    segments,
    *,
    min_seg: int = 3,
    allow_tentative: bool = False,
    upgrade_at: int = segment_zs.UPGRADE_SEG_COUNT,
    mark_expanded: bool = True,
    # 保留参数仅为与 v2 调用方对拍；v3 不依赖它们
    require_enter: bool = True,
    only_exited: bool = False,
    skip_unoverlapped_enter: bool = True,
) -> list[segment_zs.SegmentZS]:
    """按「初始体 → 进入段 → 离开段」推导段中枢（v3）。"""
    if min_seg < 3:
        raise ValueError(f"SEG_ZS_MIN_SEG 硬下限为 3，当前 {min_seg}")
    if only_exited:
        # 本函数先产出全部；筛选由调用方做，避免改变账本语义
        pass
    usable = _usable(segments, allow_tentative)
    n = len(usable)
    if n < min_seg:
        return []

    ledger = _Ledger()
    out: list[segment_zs.SegmentZS] = []
    cursor = 0
    prev_zs_id: int | None = None

    def _overlap_body(pos: int) -> bool:
        if pos + min_seg > n:
            return False
        lows = [float(usable[pos + k][1].low) for k in range(min_seg)]
        highs = [float(usable[pos + k][1].high) for k in range(min_seg)]
        return max(lows) <= min(highs) + _EPS

    while cursor <= n - min_seg:
        # 1) 独立找第一个三连重叠的初始体（不带进入段条件）
        body_pos: int | None = None
        for pos in range(cursor, n - min_seg + 1):
            if not _overlap_body(pos):
                continue
            body = usable[pos:pos + min_seg]
            if all(ledger.allowed(int(seg_index), "body", prev_zs_id)
                   for seg_index, _ in body):
                body_pos = pos
                break
        if body_pos is None:
            break

        b = body_pos
        body_segs = usable[b:b + min_seg]
        body_raw = [int(x[0]) for x in body_segs]
        lows = [float(x[1].low) for x in body_segs]
        highs = [float(x[1].high) for x in body_segs]
        zd, zg = max(lows), min(highs)

        # 2) 向前搜索最近一根与初始体重叠的段作为进入段
        entry_pos: int | None = None
        for p in range(b - 1, -1, -1):
            raw, seg = usable[p]
            if not _overlap(seg, zd, zg):
                continue
            if ledger.allowed(raw, "enter", prev_zs_id):
                entry_pos = p
                break
        if entry_pos is None:
            # 找不到进入段 → 这个初始体不成立，继续找下一个初始体
            cursor = b + 1
            continue

        entry_raw, entry_seg = usable[entry_pos]

        def _new_body_ahead(pos: int, _zd=zd, _zg=zg) -> bool:
            """pos 起是否出现一个新的三连重叠体（且不再属于当前中枢范围）。

            这是当前中枢延伸的边界：一旦后面已经长出下一个独立中枢体，
            当前中枢的离开段就定死，不能再把后续回到本区间的行情吸成 extension。
            """
            if pos + min_seg > n:
                return False
            wins = [usable[pos + k][1] for k in range(min_seg)]
            if any(_touch(w, _zd, _zg) for w in wins):
                return False
            lo = max(float(w.low) for w in wins)
            hi = min(float(w.high) for w in wins)
            return lo <= hi + _EPS

        # 3) 本体后：触及本体的段 = 延伸。
        #    离开尝试如果后面又触及本体，则整段离开尝试（leave + 中间的非触及段）
        #    全部退回为 extension；只有最后一次离开尝试才算 final leave。
        #    但如果后面已经出现新的三连重叠初始体，当前中枢到此为止，不再吞后续。
        ext_pos: list[int] = []
        dd = min(lows)
        gg = max(highs)
        j = b + min_seg
        pending_leave: int | None = None
        outside_pos: list[int] = []
        while j < n:
            if pending_leave is not None and j > pending_leave and _new_body_ahead(j):
                break
            raw, seg = usable[j]
            if _touch(seg, zd, zg):
                if pending_leave is not None:
                    # 离开被救回：离开段及中间非触及段全部成为 extension
                    for p in outside_pos:
                        ext_pos.append(p)
                        dd = min(dd, float(usable[p][1].low))
                        gg = max(gg, float(usable[p][1].high))
                    pending_leave = None
                    outside_pos = []
                ext_pos.append(j)
                dd = min(dd, float(seg.low))
                gg = max(gg, float(seg.high))
                j += 1
                continue
            if pending_leave is None:
                pending_leave = j
            outside_pos.append(j)
            j += 1
        leave_pos = pending_leave

        # 账本预检：延伸/离开不得占用其他中枢
        ext_raw = [int(usable[p][0]) for p in ext_pos]
        if any(not ledger.allowed(r, "extension", prev_zs_id) for r in ext_raw):
            cursor = b + 1
            continue
        if leave_pos is not None:
            leave_raw_probe = int(usable[leave_pos][0])
            if not ledger.allowed(leave_raw_probe, "leave", prev_zs_id):
                cursor = b + 1
                continue

        # 账本提交
        zs_id = len(out)
        for raw in body_raw:
            ledger.add(raw, zs_id, "body")
        for raw in ext_raw:
            ledger.add(raw, zs_id, "extension")
        ledger.add(int(entry_raw), zs_id, "enter")

        leave_raw: int | None = None
        leave_seg = None
        if leave_pos is not None:
            leave_raw = int(usable[leave_pos][0])
            leave_seg = usable[leave_pos][1]
            ledger.add(leave_raw, zs_id, "leave")

        # 2026-11-15 用户口径：进入段/离开段独立于中枢之外。
        # 中枢成员只含 body + extension；leave_idx 单独记录，不进 seg_indices、
        # 不进 edt、不计 n_seg、不参与 gg/dd / upgraded。
        member_positions = list(range(b, b + min_seg)) + ext_pos
        member_raw = [int(usable[p][0]) for p in member_positions]
        member_segs = [usable[p][1] for p in member_positions]
        tentative = any(not bool(getattr(s, "confirmed", False)) for s in member_segs)
        if leave_seg is not None and not bool(getattr(leave_seg, "confirmed", False)):
            tentative = True
        formal = leave_raw is not None
        direction = str(getattr(entry_seg, "direction", "up"))
        # 中枢的最后时间 = body+extension 的末段；离开段不是中枢成员。
        end_seg = member_segs[-1]
        zs = segment_zs.SegmentZS(
            direction=direction,
            zd=zd, zg=zg,
            sdt=getattr(usable[b][1], "start_dt", None),
            edt=_end_dt(end_seg),
            seg_indices=tuple(member_raw),
            n_seg=len(member_raw),
            gg=gg, dd=dd,
            upgraded=(len(member_raw) >= upgrade_at),
            expanded=False, expands_next=False,
            exited=formal,
            tentative=tentative,
            formal=formal,
            state="confirmed" if formal else "candidate",
            enter_idx=int(entry_raw),
            leave_idx=leave_raw,
            pending_leave_idx=None,
            body_indices=tuple(body_raw),
            extension_indices=tuple(ext_raw),
            leave_candidates=(),
            pending_leave=None,
            open_indices=(),
            leave_connection=(),
        )
        zs.role_audit = segment_zs._role_audit_tuple(zs)
        out.append(zs)
        prev_zs_id = zs_id

        if leave_pos is None:
            # 数据末尾仍无离开段：候选中枢，不会再接出后续中枢
            cursor = b + min_seg + len(ext_pos)
            # 没有新段可扫，直接结束
            break
        cursor = leave_pos + 1

    # 4) 相邻中枢的扩张标记与连接段（只做后置标签，不改变账本）
    for i in range(len(out) - 1):
        a, bnext = out[i], out[i + 1]
        a_gg, a_dd = getattr(a, "gg", a.zg), getattr(a, "dd", a.zd)
        b_gg, b_dd = getattr(bnext, "gg", bnext.zg), getattr(bnext, "dd", bnext.zd)
        if not (a_gg < b_dd or b_gg < a_dd):
            a.expanded = True
            bnext.expanded = True
            a.expands_next = True
        if a.leave_idx is not None and bnext.enter_idx is not None:
            lo, hi = int(a.leave_idx), int(bnext.enter_idx)
            if 0 <= lo <= hi < len(segments):
                a.leave_connection = tuple(range(lo, hi + 1))

    if mark_expanded:
        # role_audit 不依赖 expanded；保持稳定即可
        pass
    return out
