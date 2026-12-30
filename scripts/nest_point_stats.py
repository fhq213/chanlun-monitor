"""嵌套暂定点（P2）「坐实率 / 撤销率」统计。

方案：`docs/03-方案与实施/按需嵌套监测_落实计划_2026-10-01.md` P2

## 口径

- **nest 暂定点** = `signals` 表中 `source='nest'` 的行（P2 **只落库、不推送**）；
- **坐实** = 该点之后，**同一锚定段**出现了 `source != 'nest'` 的真实点
  —— 即「段系统自己后来也认了这个点」；
- **未坐实** = 至今未出现（含"点已被价格打穿"的情况，**本口径不区分**）。

### 配对的两条轨道（v17 起）

| 轨道 | 条件 | 含义 |
|---|---|---|
| **精确** | 两侧 `anchor` 都非空且相等 | 同一锚定段（`signals.anchor`，v17 起落库） |
| **近似** | 任一側无 `anchor` | 退回「同类型 + 时间在后」 |

> ⚠️ **近似轨道会高估坐实率**：`seg_buy1` 这类类型几个月内会出现多次，不同锚定段
> 会被混配。⇒ 只要 v17 之后的数据够用，就应以**精确轨道**为准；
> 输出里的「配对方式」列可用来判断当前样本落在哪条轨道。

⇒ 坐实率 = 坐实数 / nest 总数。**这是 P2 阶段唯一的核心产出**
（决定是否值得接推送，见计划 §11.6 红线）。

## 局限（必须知道）

- 未坐实**不区分**「尚未出现」与「已被价格打穿」；
- v17 之前的行没有 `anchor` ⇒ 只能走近似轨道；
- `bar_dt` 是 **UTC**，且为**该根开盘时间**；脚本只做相对比较，不做时区换算。

用法：`python scripts/nest_point_stats.py`
"""
from __future__ import annotations

import os
import sqlite3
from collections import defaultdict
from datetime import datetime

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(_ROOT, "data", "monitor.db")

_FMT = "%Y-%m-%d %H:%M:%S"


def _parse(s):
    for f in (_FMT, "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(str(s), f)
        except (ValueError, TypeError):
            continue
    return None


def _g(row, key):
    """取列值；旧库缺该列时返回 None（不抛）。"""
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


def main() -> int:
    if not os.path.exists(DB):
        print(f"❌ 找不到数据库：{DB}")
        return 1
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    cols = {r[1] for r in con.execute("PRAGMA table_info(signals)")}
    sel = "bar_dt, symbol, interval, div_type, price, ratio, source"
    if "anchor" in cols:
        sel += ", anchor"
    rows = con.execute(
        f"SELECT {sel} FROM signals ORDER BY bar_dt ASC, id ASC").fetchall()
    con.close()
    if not rows:
        print("signals 表为空。")
        return 0
    if "anchor" not in cols:
        print("⚠️ `signals` 无 `anchor` 列（schema < v17）⇒ **只能走近似轨道**，"
              "坐实率会偏高。重启进程跑完迁移后再看。\n")

    nests = [r for r in rows if (r["source"] or "") == "nest"]
    print("# 嵌套暂定点（P2）统计\n")
    print(f"- `signals` 总行数：**{len(rows)}**")
    print(f"- 其中 `source='nest'`（嵌套暂定点）：**{len(nests)}**")
    if not nests:
        print("\n_暂无嵌套暂定点。开启 `NEST_ENABLED=1` + `NEST_POINT_ENABLED=1` 并重启后才会产生；_")
        print("_注意 `NEST_POINT_ENABLED` 默认关（P2 只落库不推送）。_")
        return 0

    # 真实点索引：精确轨道含锚定键，近似轨道只有三元组。
    real_exact: dict[tuple, list] = defaultdict(list)
    real_loose: dict[tuple, list] = defaultdict(list)
    for r in rows:
        if (r["source"] or "") == "nest":
            continue
        dt = _parse(r["bar_dt"])
        if dt is None:
            continue
        loose = (r["symbol"], r["interval"], r["div_type"])
        real_loose[loose].append(dt)
        a = _g(r, "anchor")
        if a:
            real_exact[loose + (a,)].append(dt)
    for v in real_exact.values():
        v.sort()
    for v in real_loose.values():
        v.sort()

    settled: list = []
    pending: list = []
    for r in nests:
        dt = _parse(r["bar_dt"])
        if dt is None:
            continue
        loose = (r["symbol"], r["interval"], r["div_type"])
        a = _g(r, "anchor")
        nxt = None
        how = "—"
        if a:                                     # ① 精确：同一锚定段
            nxt = next((x for x in real_exact.get(loose + (a,), []) if x > dt), None)
            if nxt:
                how = "精确"
        if nxt is None:                           # ② 回退近似
            nxt = next((x for x in real_loose.get(loose, []) if x > dt), None)
            if nxt:
                how = "近似"
        (settled if nxt else pending).append((r, dt, nxt, how))

    n = len(settled) + len(pending)
    print("\n## 坐实率\n")
    print("| 项 | 数 | 占比 |")
    print("|---|---|---|")
    print(f"| **已坐实**（段系统后来也给出同型点） | {len(settled)} | "
          f"{len(settled) / n * 100:.1f}% |")
    print(f"| **未坐实** | {len(pending)} | {len(pending) / n * 100:.1f}% |")

    n_exact = sum(1 for _r, _d, _nx, how in settled if how == "精确")
    n_approx = len(settled) - n_exact
    print(f"\n- 配对方式：**精确（同锚定段）{n_exact}** · 近似 {n_approx}"
          + ("" if n_approx == 0 else "  ⚠️ 近似会**高估**坐实率"))

    if settled:
        lags = [(nx - dt).total_seconds() / 3600.0 for _r, dt, nx, _h in settled]
        lags.sort()
        med = lags[len(lags) // 2]
        print(f"- 坐实时滞：中位 **{med:.1f} 小时** · 最短 {lags[0]:.1f} · "
              f"最长 {lags[-1]:.1f}")

    print("\n## 按品种 / 周期 / 方向\n")
    grp = defaultdict(lambda: [0, 0])
    for r, _dt, _nx, _h in settled:
        grp[(r["symbol"], r["interval"], r["div_type"])][0] += 1
    for r, _dt, _nx, _h in pending:
        grp[(r["symbol"], r["interval"], r["div_type"])][1] += 1
    print("| 品种 | 周期 | 类型 | 坐实 | 未坐实 | 坐实率 |")
    print("|---|---|---|---|---|---|")
    for k in sorted(grp):
        s, p = grp[k]
        print(f"| {k[0]} | {k[1]} | {k[2]} | {s} | {p} | {s / (s + p) * 100:.0f}% |")

    print("\n## 明细（最近 20 条）\n")
    print("| bar_dt | 品种 | 周期 | 类型 | 价 | ratio | 锚定段 | 坐实 | 配对 |")
    print("|---|---|---|---|---|---|---|---|---|")
    for r, _dt, nx, how in (settled + pending)[-20:]:
        print(f"| {r['bar_dt']} | {r['symbol']} | {r['interval']} | {r['div_type']} | "
              f"{r['price']} | {r['ratio']} | {_g(r, 'anchor') or '—'} | "
              f"{'✅' if nx else '—'} | {how} |")

    print("\n> ⚠️ 未坐实**不区分**「尚未出现」与「已被价格打穿」。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
