"""确认来源（`confirm_source`）归因统计 —— 强度阶梯第②步「按数据调档」的输入。

方案：`docs/03-方案与实施/推送强度阶梯改造方案_2026-10-01.md`

## 为什么需要它

改造前 `_alert_silent()` 是四个布尔量的 `or`，**无法归因** —— 只知道"响了"，
不知道是 `zone_overlap` 还是 `resonance` 让它响的。回测已证这四档
**无一有正面证据**（`resonance` 显著负向 t=−3.65），但没有归因就无法回答
"哪一档真的有效"，也就无法决定去留。

本脚本把落库的 `confirm_source` 汇总成**分布**，让"调档"这一步有据可依。

## 口径

- 数据源：`signals` 表（**v16 起**有 `confirm_source` 列）；
- `confirm_source` = `main._CONFIRM_LADDER` 中**最强的一档**（无确认为 NULL）；
- **「响/静默」推演**：按当前 `ALERT_LOUD_SOURCES` 白名单，
  推演每条信号若此刻重放会响还是会静默 —— 用来预估"调整白名单"的影响面。

⚠️ 本脚本**只读**（`mode=ro`），不改任何数据。

用法：`python scripts/confirm_source_stats.py`
"""
from __future__ import annotations

import os
import sqlite3
import sys
from collections import Counter, defaultdict

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(_ROOT, "data", "monitor.db")

# `_CONFIRM_LADDER` 的顺序即强度（越靠前越强）—— 用于按强度展示而非字母序。
_LADDER = ("nest", "bi_seg_sync", "zone_confirmed", "zone_overlap",
           "tentative", "resonance")


def _loud_sources() -> frozenset[str]:
    """当前白名单。优先 `.env`（运行时真值），失败则回退 `config` 默认。

    ⚠️ 项目纪律：`config.py` 的默认值会被 `.env` 覆盖（`load_dotenv(override=True)`），
    所以**必须优先读 `.env`**，否则推演结果会与实际不符。
    """
    env = os.path.join(_ROOT, ".env")
    if os.path.exists(env):
        try:
            with open(env, encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if s.startswith("ALERT_LOUD_SOURCES="):
                        return frozenset(
                            x.strip() for x in s.split("=", 1)[1].split(",") if x.strip())
        except OSError:
            pass
    try:
        sys.path.insert(0, _ROOT)
        import config  # noqa: PLC0415

        raw = str(getattr(config, "ALERT_LOUD_SOURCES", "") or "")
        return frozenset(x.strip() for x in raw.split(",") if x.strip())
    except Exception:  # noqa: BLE001
        return frozenset()


def main() -> int:
    if not os.path.exists(DB):
        print(f"❌ 找不到数据库：{DB}")
        return 1
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    cols = {r[1] for r in con.execute("PRAGMA table_info(signals)")}
    if "confirm_source" not in cols:
        print("⚠️ `signals` 表**尚无 `confirm_source` 列**（schema < v16）。")
        print("   ⇒ 说明**监控进程尚未用新代码重启**，v16 迁移没跑。")
        print("   处理：重启监控进程（`.env` 的 NEST_* 开关同理依赖重启）。")
        con.close()
        return 1
    rows = con.execute(
        "SELECT symbol, interval, div_type, pushed, source, confirm_source "
        "FROM signals ORDER BY bar_dt ASC, id ASC").fetchall()
    con.close()
    if not rows:
        print("`signals` 表为空。")
        return 0

    loud = _loud_sources()
    n = len(rows)
    has = [r for r in rows if r["confirm_source"]]
    missing = n - len(has)

    print("# 确认来源（`confirm_source`）归因统计\n")
    print(f"- `signals` 总行数：**{n}**")
    print(f"- 有归因（非空）：**{len(has)}**（{len(has) / n:.1%}）")
    print(f"- 无归因（NULL）：{missing} —— 含 v16 之前的历史行 + 本就不做分级的链路")
    print(f"- 当前 `ALERT_LOUD_SOURCES`：`{','.join(sorted(loud)) or '(空)'}`")
    print()

    if not has:
        print("_暂无归因数据。需重启进程（跑 v16 迁移）后，段背驰/段买卖点的**确认**信号才会落归因。_")
        return 0

    cnt = Counter(r["confirm_source"] for r in has)
    print("## 1. 各来源分布（按阶梯强度排序）\n")
    print("| 档位 | 条数 | 占比 | 当前是否允许「响」 |")
    print("|---|---|---|---|")
    for k in _LADDER:
        if k in cnt:
            print(f"| `{k}` | {cnt[k]} | {cnt[k] / len(has):.1%} | "
                  f"{'✅ 响' if k in loud else '🔇 静默'} |")
    for k in sorted(set(cnt) - set(_LADDER)):
        print(f"| `{k}`（未知档） | {cnt[k]} | {cnt[k] / len(has):.1%} | — |")
    print()

    print("## 2. 归因 × 信号类型（前 12）\n")
    cross = defaultdict(Counter)
    for r in has:
        cross[r["div_type"]][r["confirm_source"]] += 1
    print("| div_type | " + " | ".join(_LADDER) + " | 合计 |")
    print("|---" * (len(_LADDER) + 2) + "|")
    for dt_, c in sorted(cross.items(), key=lambda kv: -sum(kv[1].values()))[:12]:
        cells = " | ".join(str(c.get(k, 0)) for k in _LADDER)
        print(f"| `{dt_}` | {cells} | {sum(c.values())} |")
    print()

    print("## 3. 「响 / 静默」推演（按当前白名单）\n")
    print("> 段级买卖点**已确认**信号一律响（`_alert_silent` 对非暂定直接放行）；")
    print("> 因此本表只是「若这些行都是暂定信号」的上界推演，用于评估调档影响面。\n")
    would_loud = sum(cnt[k] for k in cnt if k in loud)
    print(f"- 落在白名单内（会响）：**{would_loud}** / {len(has)}（{would_loud / len(has):.1%}）")
    print(f"- 不在白名单内（推演为静默）：**{len(has) - would_loud}**")
    print()
    print("### 若把某档移出白名单，影响面\n")
    print("| 移出档位 | 新增静默条数 | 占归因总数 |")
    print("|---|---|---|")
    for k in _LADDER:
        if cnt.get(k):
            print(f"| `{k}` | {cnt[k]} | {cnt[k] / len(has):.1%} |")

    print("\n---\n")
    print("_本脚本只读；调整档位请改 `.env` 的 `ALERT_LOUD_SOURCES` 并**重启进程**。_")
    return 0


if __name__ == "__main__":
    sys.exit(main())
