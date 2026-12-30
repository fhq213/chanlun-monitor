"""自研**笔中枢**（改造计划 S2-B）—— 逐行复刻 czsc `get_zs_seq`。

## 为什么自研而不是复用
czsc 的 `get_zs_seq` 是 Rust 实现（`czsc._native`），有 **pyo3 类型检查**，只接受它自己的
`BI` 对象：
    `get_zs_seq(自研Bi列表)` → `TypeError: argument 'bis': 'Bi' object is not an instance of 'BI'`
所以"复用 czsc 中枢函数、只换输入"（S2-A 方案）不成立。

## 算法真相（2026-09-26，**直接读 czsc 源码**，不再黑盒反推）
源：`crates/czsc-core/src/analyze/utils.rs` → `pub fn get_zs_seq(bis: &[BI]) -> Vec<ZS>`

```rust
let mut zs_list = Vec::new();
for bi in bis {
    let Some(last_zs) = zs_list.pop() else {
        zs_list.push(ZS::new(vec![bi]));      // 第一个笔 → 起一个"单笔中枢"
        continue;
    };
    if (bi.direction == Up   && bi.high < last_zs.zd)
    || (bi.direction == Down && bi.low  > last_zs.zg) {
        zs_list.push(last_zs);                // ① 收掉旧中枢
        zs_list.push(ZS::new(vec![bi]));      // ② 用这一笔起新中枢
    } else {
        let mut v = last_zs.bis; v.push(bi);  // ③ 吸收进当前中枢
        zs_list.push(ZS::new(v));
    }
}
```

配 `ZS::new`（`objects/zs.rs`）：
    zg = min(前 3 笔的 high)      ← 不足 3 笔就取现有几笔
    zd = max(前 3 笔的 low)
    gg = max(所有成员笔的 high)
    dd = min(所有成员笔的 low)
    zz = zd + (zg - zd) * 0.5

## ⚠️ 三个反直觉的点（按"前 3 笔定箱体 + 完全离开终止"的直觉实现会全错）
1. **是流式贪心，不是"前 3 笔定箱体后向右吸收"。** zg/zd **每次吸收笔后都重算**，
   而重算只看**当前中枢的前 3 笔** ⇒ 前 4 笔之后 zg/zd 就冻结了。
2. **可以只有 1 笔或 2 笔的中枢。** 输入第 1 笔时先无条件起一个单笔中枢；若第 2 笔立刻
   触发分裂判据，这个中枢就以 1 笔收尾。⇒ **原始输出的中枢数远多于"有效中枢数"**。
3. **分裂判据是不对称的、且带方向：**
   - 向上笔 `high < zd` ⇒ 整根笔**在箱体下方** ⇒ "向下离开了中枢"
   - 向下笔 `low  > zg` ⇒ 整根笔**在箱体上方** ⇒ "向上离开了中枢"
   只有这两种情况分裂。"向上笔 low > zg"（向上笔冲到箱体上方）**不分裂**。

## 上游口径（`analyze/mod.rs:536`）
    `zs_list = get_zs_seq(&self.get_finished_bis())`
    `get_finished_bis()`：`bars_ubi.len() < 5` 时**丢掉最后一笔**，否则返回全部笔。
本模块**不做**这个裁切 —— 引擎传入的 `bi_list` 已经是同一口径（czsc 模式下同源；
自研模式下由 `bi_build` 的 `provisional` 末笔自行处理）。

## 下游口径（`chanlun_engine.valid_zs_list`）
    `[z for z in zs_list if len(z.bis) >= config.MIN_ZS_BI_COUNT]`
⇒ 本模块**必须原样输出全部中枢（含 1/2 笔的）**，过滤交给下游，否则数量对不上。

## 对拍
`scripts/probe_zs_cmp.py`：同一份 czsc 笔 → 本模块 vs `czsc.get_zs_seq`，
要求 **[笔区间下标, zg, zd, gg, dd, zz, 成员数] 逐条相等**。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


def _is_up(d) -> bool:
    """鸭子类型判方向：兼容 czsc 的 pyo3 `Direction`（`.name == 'Up'`）、
    自研 `bi_build.Direction`（`.name == 'Up'`）、以及测试用字符串。"""
    name = getattr(d, "name", None)
    if isinstance(name, str) and name:
        return name.strip().lower() == "up"
    return str(d).strip().lower() in ("up", "向上", "上涨")


@dataclass
class ZS:
    """笔中枢。字段与 czsc 的 `ZS` 对齐，便于下游鸭子类型消费。"""
    bis: list = field(default_factory=list)
    zg: float = 0.0          # 中枢上沿 = min(前 3 笔 high)
    zd: float = 0.0          # 中枢下沿 = max(前 3 笔 low)
    zz: float = 0.0          # 中轴 = zd + (zg - zd) / 2
    gg: float = 0.0          # 中枢最高点 = max(所有成员 high)
    dd: float = 0.0          # 中枢最低点 = min(所有成员 low)

    # ---- 扩张标记（2026-09-29 P1-1：**非破坏式**，对齐 `segment_zs.py` 的 F3）----
    #   原文第 20 课：「两个都完全走出来的同级别中枢，其震荡高低点 GG/DD 有瞬间重合
    #   → 扩张为高一级别中枢」，且**原低级别中枢仍在**（层级关系，非替换）。
    #   ⇒ 本模块只**标注关系**：绝不合并、绝不替换箱体。
    #   ⚠️ 字段由 `chanlun_engine._mark_expanded_zs` 生成**副本**时置位；
    #      `_new_zs` 产出的原始中枢恒为 False（保证对拍脚本 `probe_zs_cmp` 不受影响）。
    expanded: bool = False       # 与相邻（任一侧）中枢构成扩张对
    expands_next: bool = False   # 与「下一个」枢构成扩张对（每对只在左侧枢标一次）

    # ---- 延伸上限/升级（task-14，2026-11-13，与 segment_zs.UPGRADE_SEG_COUNT=9 同口径）----
    # 原文 40 课精神（项目内部亦标注「课次待核 U4」）：中枢延伸不能无限持续，
    # 延伸达到 N 段（默认 9 = 成枢 3 + 延伸 6）即视为升级为更大级别中枢。
    # 本模块的落地方式（**不破坏原中枢**）：
    #   · 达到阈值后不再把后续笔吞进本中枢（保留原中枢及其成员、原级别）；
    #   · 本中枢标 `upgraded=True`（元数据，供图表/诊断/趋势链观测）；
    #   · 后续笔另起一个新中枢，继续按原算法运行。
    # 这样既避免「30 笔巨枢 → GG/DD 过宽 → 趋势链恒假」，又不改变 3/5/9 笔的既有行为。
    # `build_zs(upgrade_at=0)`（默认）= 关闭，旧口径与 czsc 对拍脚本完全不变。
    upgraded: bool = False       # 延伸达到 upgrade_at 后被截断（更高一级别中枢的「下界」）

    @property
    def sdt(self) -> datetime:
        return self.bis[0].sdt

    @property
    def edt(self) -> datetime:
        return self.bis[-1].edt

    @property
    def sdir(self):
        return self.bis[0].direction

    @property
    def edir(self):
        return self.bis[-1].direction

    def is_valid(self) -> bool:
        """与 czsc `ZS::is_valid` **逐行等价**（`objects/zs.rs:90`）。

        ⚠️ 这是**方法**（czsc 侧同样是方法，不是 getter）。
        注意语义：只要 zg >= zd 且每笔都与 [zd,zg] 有交叠即为 True。
        **引擎里的"有效中枢"另有一道过滤** ——
        `chanlun_engine.valid_zs_list` 用 `len(z.bis) >= config.MIN_ZS_BI_COUNT`，
        不依赖本方法（本方法对 1 笔中枢也可能返回 True）。
        """
        zg, zd = self.zg, self.zd
        if zg < zd:
            return False
        for b in self.bis:
            bh, bl = float(b.high), float(b.low)
            high_in = zd <= bh <= zg
            low_in = zd <= bl <= zg
            contains = bh >= zg and bl <= zd
            if not (high_in or low_in or contains):
                return False
        return True

    def __repr__(self) -> str:
        return (f"ZS[{self.sdt:%m-%d %H:%M}→{self.edt:%m-%d %H:%M}] "
                f"{len(self.bis)}笔 zg={self.zg:g} zd={self.zd:g}")


def _new_zs(bis: list) -> ZS:
    """复刻 `ZS::new`：zg/zd 只看**前 3 笔**，gg/dd 看**全部成员**。"""
    mem = list(bis)
    head = mem[:3]
    zg = min(float(b.high) for b in head)
    zd = max(float(b.low) for b in head)
    return ZS(
        bis=mem,
        zg=zg,
        zd=zd,
        zz=zd + (zg - zd) * 0.5,
        gg=max(float(b.high) for b in mem),
        dd=min(float(b.low) for b in mem),
    )


def build_zs(bis, *, upgrade_at: int = 0,
             max_extend: int | None = None) -> list[ZS]:
    """连续笔 → 中枢序列（**逐行等价** czsc `get_zs_seq`）。`bis` 只需鸭子类型属性。

    返回**原始中枢序列**（含 1 笔 / 2 笔的），不做有效性过滤 —— 与 czsc 一致。

    ## 延伸上限 / 9 段升级（task-14，2026-11-13）
    默认 `upgrade_at=0` = **完全兼容旧口径**（czsc 逐行等价，对拍脚本不受影响）。
    传入 `upgrade_at=9`（生产由 `config.BI_ZS_UPGRADE_AT` 传入）后：

      · 当前中枢成员数达到 `cap`（= `max_extend` 若 >0，否则 `upgrade_at`）时，
        再来一笔**不再吞入**：本中枢标 `upgraded=True` 并原样保留（成员/箱体/级别不变），
        该笔另起一个新中枢；
      · 效果：30 笔的「巨枢」被切成多个 ≤cap 笔的中枢，各自箱体/GG/DD 独立，
        趋势链（依次同向不重叠）才有机会成立；3/5/9 笔的行为**不变**（9 笔不会触发，
        第 10 笔才触发截断）。

    ⚠️ 为什么不是「合并成大中枢」：原文 20 课明确「扩张/升级后原低级别中枢仍在」，
       且合并会把 GG/DD 撑成万点巨箱（项目历史踩坑），故这里只截断不合并。
    """
    cap = 0
    if max_extend is not None and int(max_extend) > 0:
        cap = int(max_extend)
    elif int(upgrade_at or 0) > 0:
        cap = int(upgrade_at)
    out: list[ZS] = []
    for bi in bis:
        if not out:
            out.append(_new_zs([bi]))
            continue
        last = out[-1]
        up = _is_up(bi.direction)
        # 分裂判据：向上笔整根在箱体下沿之下 / 向下笔整根在箱体上沿之上
        if (up and float(bi.high) < last.zd) or ((not up) and float(bi.low) > last.zg):
            out.append(_new_zs([bi]))
        elif cap and len(last.bis) >= cap:
            # 延伸达到上限：保留原中枢（原级别/成员/箱体均不变），标升级后另起新枢
            last.upgraded = True
            out.append(_new_zs([bi]))
        else:
            out[-1] = _new_zs(list(last.bis) + [bi])
    return out


def valid_zs(bis, min_bi_count: int = 3, **kwargs) -> list[ZS]:
    """便捷函数：`build_zs` + 下游同款过滤（`len(bis) >= min_bi_count`）。

    `**kwargs` 透传 `upgrade_at` / `max_extend`（见 `build_zs`）。
    """
    return [z for z in build_zs(bis, **kwargs) if len(z.bis) >= min_bi_count]


def bis_index_map(bis) -> dict:
    """`id(bi) → 下标`，供对拍脚本把中枢成员映射回全局笔下标。"""
    return {id(b): i for i, b in enumerate(bis)}
