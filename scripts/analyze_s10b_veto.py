"""S10b / S11「反向三类点否决（veto）」的回测统计 —— **纯查询，不重跑回放**。

背景（用户 2026-09-30 口述的实战用法）：
  · S10b：BTC 背驰段未出现趋势背驰，**反而先出现三类卖点** ⇒ 背驰买点应被否决。
  · S11 ：买入后若再出三类卖点（或上涨背驰）⇒ **减仓观察**，等二买/三买再进。

本脚本要回答的唯一问题：
  **「信号触发后、持仓期内出现「反向三类点」的那批交易，期望是否显著更差？」**
  若是 ⇒ 支持把「反向三类点出现」做成减仓/降级规则。

⚠️ **未来函数警示（必须写在结论里）**：veto 标签用到了信号**之后**才出现的信息，
  因此它**只能**支持"持仓后减仓/降级"（S11）这类**事后动作**，
  **不能**直接当作进场闸（S10b 那种"下单前否决"需要背驰窗口分组，本数据不支持）。

口径
  · 反向三类点：做多信号（side=+1）→ {sell3, seg_sell3}；做空（side=-1）→ {buy3, seg_buy3}
  · 同向三类点（正向对照）：做多 → {buy3, seg_buy3}；做空 → {sell3, seg_sell3}
  · 窗口 W：① **持仓期内**（bars_held，自适应，主口径）② 固定 5 / 10 / 20 根
  · 级别口径：**不限级**（同一张图上任意级别的三类点，主口径）／仅同级（敏感性）

用法: python scripts/analyze_s10b_veto.py [trades.csv]
输出: stdout 即 Markdown 报告（重定向到文件即可）
"""
from __future__ import annotations

import bisect
import json
import math
import os
import statistics as st
import sys
from collections import defaultdict

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import analyze_backtest_long as A  # noqa: E402  复用 load/block/grp/show/month_paired

ROOT = os.path.dirname(_HERE)
BLOB = os.path.join(ROOT, "data", "backtest", "long_signals.json")

THIRD_BUY = ("buy3", "seg_buy3")     # 上涨延续证据
THIRD_SELL = ("sell3", "seg_sell3")  # 下跌延续证据
THIRD = set(THIRD_BUY) | set(THIRD_SELL)


# ---------------------------------------------------------------- 数据装载
def load_signal_index() -> dict[tuple[str, str], list[dict]]:
    """(sym, iv) -> 按 K 线索引 i 升序的信号流（BLOB 全集，2772 条）。"""
    with open(BLOB, encoding="utf-8") as f:
        data = json.load(f)
    by: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for run in data.get("runs", []):
        for s in run.get("signals", []):
            by[(s["sym"], s["iv"])].append(s)
    out = {}
    for k, v in by.items():
        v.sort(key=lambda x: x["i"])
        out[k] = (v, [x["i"] for x in v])
    return out


def attach(rows: list[dict], idx) -> dict:
    """给每笔交易注入 veto 系列标签；返回诊断信息。"""
    # join: (sym, iv, dt, kind) -> signal
    sidx: dict[tuple, dict] = {}
    dup = 0
    for (_sym_iv), (sig_list, _) in idx.items():
        for s in sig_list:
            key = (s["sym"], s["iv"], s["dt"], s["kind"])
            if key in sidx:
                dup += 1
            sidx[key] = s

    miss = 0
    for r in rows:
        key = (r["sym"], r["iv"], r["dt"], r["kind"])
        s = sidx.get(key)
        if s is None:
            miss += 1
            for w in (5, 10, 20):
                r[f"veto{w}"] = False
                r[f"same{w}"] = False
            r["veto_hold"] = False
            r["same_hold"] = False
            continue
        sig_list, ixs = idx[(s["sym"], s["iv"])]
        i0 = int(s["i"])
        try:
            side = int(s["side"])
        except (TypeError, ValueError):
            side = 1 if r["side"] == "买" else -1
        rev = THIRD_SELL if side > 0 else THIRD_BUY      # 反向（不利）三类点
        fwd = THIRD_BUY if side > 0 else THIRD_SELL      # 同向（延续有利）三类点
        lvl = s.get("level")

        def hit(kinds, w: int, same_level: bool = False, *,
                ixs=ixs, i0=i0, sig_list=sig_list, lvl=lvl):
            # 显式把本轮循环变量绑成默认参（B023）：hit 在本迭代内即被调用，
            # 绑定当前值既消除迟绑定告警、又不改行为。
            j = bisect.bisect_right(ixs, i0)
            k = j
            n = len(sig_list)
            while k < n and sig_list[k]["i"] <= i0 + w:
                t = sig_list[k]
                if t["kind"] in kinds and (not same_level or t.get("level") == lvl):
                    return True
                k += 1
            return False

        held = max(0, int(round(float(r.get("bars_held") or 0))))
        for w in (5, 10, 20):
            r[f"veto{w}"] = hit(rev, w)
            r[f"same{w}"] = hit(fwd, w)
        r["veto_hold"] = hit(rev, held) if held > 0 else False
        r["same_hold"] = hit(fwd, held) if held > 0 else False
        r["veto10_same"] = hit(rev, 10, same_level=True)
    return {"dup": dup, "miss": miss, "n_sig": len(sidx)}


# ---------------------------------------------------------------- 统计
def welch(a: list[float], b: list[float]) -> tuple[float, float, float]:
    """两组独立样本 Welch t。返回 (t, df, 均值差 a-b)。"""
    na, nb = len(a), len(b)
    if na < 2 or nb < 2:
        return 0.0, 0.0, (st.mean(a) - st.mean(b) if a and b else 0.0)
    ma, mb = st.mean(a), st.mean(b)
    va, vb = st.variance(a), st.variance(b)
    se = math.sqrt(va / na + vb / nb)
    if se == 0:
        return 0.0, 0.0, ma - mb
    t = (ma - mb) / se
    df = (va / na + vb / nb) ** 2 / ((va / na) ** 2 / (na - 1) + (vb / nb) ** 2 / (nb - 1))
    return t, df, ma - mb


def two(rows: list[dict], flag: str, label: str) -> None:
    """一个 flag 的「有 vs 无」完整对照：主表 + Welch t + 训练/测试分段。"""
    a = [r for r in rows if r[flag]]
    b = [r for r in rows if not r[flag]]
    sa, sb = A.block(a), A.block(b)
    if not sa.get("n") or not sb.get("n"):
        print(f"\n**{label}**：一侧无样本，跳过。\n")
        return
    ra = [r["R"] for r in a]
    rb = [r["R"] for r in b]
    t, df, diff = welch(ra, rb)
    print(f"\n### {label}\n")
    print("| 组 | n | 胜率% | 均R | 总R | PF | t(单组) |")
    print("|---|---|---|---|---|---|---|")
    print(f'| 有 veto | {sa["n"]} | {sa["wr"]:.1f} | {sa["avg"]:+.3f} | {sa["tot"]:+.1f} | '
          f'{sa["pf"]:.2f} | {sa["t"]:+.2f} |')
    print(f'| 无 veto | {sb["n"]} | {sb["wr"]:.1f} | {sb["avg"]:+.3f} | {sb["tot"]:+.1f} | '
          f'{sb["pf"]:.2f} | {sb["t"]:+.2f} |')
    verdict = "✅ 方向一致（有 veto 更差）" if diff < 0 else "❌ 与预期相反"
    strong = "且 |t|≥2（显著）" if abs(t) >= 2 else "但 |t|<2（在噪声里）"
    print(f"\n- **均R差（有 − 无）＝ {diff:+.3f}** · Welch t = **{t:+.2f}**（df≈{df:.0f}）"
          f" · {verdict}，{strong}")
    print(f"- veto 覆盖率 = {len(a) / (len(a) + len(b)) * 100:.1f}%")

    # 训练 / 测试分段（按时间前后各半）
    rs = sorted(rows, key=lambda r: r["dt"])
    half = len(rs) // 2
    for tag, part in (("训练(前半)", rs[:half]), ("测试(后半)", rs[half:])):
        pa = [r["R"] for r in part if r[flag]]
        pb = [r["R"] for r in part if not r[flag]]
        if len(pa) >= 5 and len(pb) >= 5:
            tt, _, dd = welch(pa, pb)
            print(f"  - {tag}: 有 n={len(pa)} 均R {st.mean(pa):+.3f} / 无 n={len(pb)} "
                  f"均R {st.mean(pb):+.3f} · 差 {dd:+.3f} (t={tt:+.2f})")


def by_kind(rows: list[dict], flag: str) -> None:
    print(f"\n**按买卖点类型（{flag}，两侧 n≥12 才输出）**\n")
    print("| 类型 | 有-n | 有-均R | 无-n | 无-均R | 差 | Welch t |")
    print("|---|---|---|---|---|---|---|")
    out = []
    for kind in A.KIND_ORDER:
        sel = [r for r in rows if r["kind"] == kind]
        a = [r["R"] for r in sel if r[flag]]
        b = [r["R"] for r in sel if not r[flag]]
        if len(a) < 12 or len(b) < 12:
            continue
        t, _, d = welch(a, b)
        out.append((kind, len(a), st.mean(a), len(b), st.mean(b), d, t))
    for kind, na, ma, nb, mb, d, t in sorted(out, key=lambda x: x[5]):
        print(f"| {kind} | {na} | {ma:+.3f} | {nb} | {mb:+.3f} | {d:+.3f} | {t:+.2f} |")
    if not out:
        print("_无类型两侧样本都够_")


def _base_kind(k: str) -> str:
    return k[4:] if k.startswith("seg_") else k


def selfcheck(idx, w: int = 10) -> None:
    """方向自检（本项目已三次踩符号反的坑，必须一眼可判）。

    三条断言，任一失败即结论不可用：
      ① kind ↔ side 一致：buy* 恒 side=+1，sell* 恒 side=−1；
      ② **反向**三类点（veto 用的那个）的 side 必须与源信号**相反**；
      ③ **同向**三类点（对照用）的 side 必须与源信号**相同**。
    """
    ks_bad = rev_bad = fwd_bad = n_rev = n_fwd = 0
    for _key, (sig_list, ixs) in idx.items():
        for s in sig_list:
            try:
                side = int(s["side"])
            except (TypeError, ValueError):
                continue
            b = _base_kind(s["kind"])
            if b.startswith("buy") and side != 1:
                ks_bad += 1
            if b.startswith("sell") and side != -1:
                ks_bad += 1
            rev = THIRD_SELL if side > 0 else THIRD_BUY   # 不利方向
            fwd = THIRD_BUY if side > 0 else THIRD_SELL   # 有利方向
            i0 = int(s["i"])
            m = bisect.bisect_right(ixs, i0)
            while m < len(sig_list) and sig_list[m]["i"] <= i0 + w:
                t = sig_list[m]
                try:
                    tside = int(t["side"])
                except (TypeError, ValueError):
                    m += 1
                    continue
                if t["kind"] in rev:
                    n_rev += 1
                    if tside != -side:
                        rev_bad += 1
                if t["kind"] in fwd:
                    n_fwd += 1
                    if tside != side:
                        fwd_bad += 1
                m += 1
    ok = (ks_bad == 0 and rev_bad == 0 and fwd_bad == 0)
    print(f"\n> **方向自检（W={w}）**：")
    print(f"> ① kind↔side 一致：错 {ks_bad} 处")
    print(f"> ② 反向三类点 side 相反：检查 {n_rev} 对，错 {rev_bad} 处")
    print(f"> ③ 同向三类点 side 相同：检查 {n_fwd} 对，错 {fwd_bad} 处")
    print(f"> → {'✅ 三条全通过' if ok else '❌ 有反转，结论不可用'}")


def family(rows: list[dict], flag: str) -> None:
    """族分层：**反转族**（一买/一卖）vs **趋势族**（二类/三类）。
    两族对 veto 的反应方向相反，混在一起看会互相抵消。"""
    REV = ("buy1", "sell1", "seg_buy1", "seg_sell1")
    print(f"\n### 族分层（{flag}）\n")
    print("| 族 | 有-n | 有-均R | 无-n | 无-均R | 差 | Welch t | 覆盖率% |")
    print("|---|---|---|---|---|---|---|---|")
    for name, is_rev in (("反转族(一买/一卖)", True), ("趋势族(二类/三类)", False)):
        sel = [r for r in rows if (r["kind"] in REV) == is_rev]
        a = [r["R"] for r in sel if r[flag]]
        b = [r["R"] for r in sel if not r[flag]]
        if len(a) < 8 or len(b) < 8:
            print(f"| {name} | {len(a)} | - | {len(b)} | - | - | - | - |")
            continue
        t, _, d = welch(a, b)
        tag = "✅更差" if d < 0 else "❌反而更好"
        print(f"| {name} | {len(a)} | {st.mean(a):+.3f} | {len(b)} | {st.mean(b):+.3f} | "
              f"{d:+.3f} | {t:+.2f} | {len(a) / len(sel) * 100:.1f} | {tag}")
        # 训练 / 测试
        rs = sorted(sel, key=lambda r: r["dt"])
        half = len(rs) // 2
        outs = []
        for tag2, part in (("训", rs[:half]), ("测", rs[half:])):
            pa = [r["R"] for r in part if r[flag]]
            pb = [r["R"] for r in part if not r[flag]]
            if len(pa) >= 5 and len(pb) >= 5:
                tt, _, dd = welch(pa, pb)
                outs.append(f"{tag2} 差 {dd:+.3f}(n={len(pa)},t={tt:+.2f})")
        if outs:
            print(f"  - {' · '.join(outs)}")
        A.month_paired(sel, flag, min_each=3)


# ---------------------------------------------------------------- 主流程
def main() -> int:
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        ROOT, "data", "backtest", "trade_rules_trades_20260930_1939_long.csv")
    rows = A.load(path)
    idx = load_signal_index()
    diag = attach(rows, idx)

    print("# S10b / S11「反向三类点否决」回测统计\n")
    print(f"样本 **{len(rows)}** 笔 · 源 `{os.path.basename(path)}`")
    print(f"信号全集 {diag['n_sig']} · join 重复 {diag['dup']} · 未匹配 {diag['miss']}")
    print(f"区间 {min(r['dt'] for r in rows)[:10]} → {max(r['dt'] for r in rows)[:10]}")
    print(f"周期 {sorted({r['iv'] for r in rows})} · 品种数 {len({r['sym'] for r in rows})}")

    print("\n> ⚠️ **口径声明**：veto = 信号触发**之后**（窗口内）出现**反向三类点**"
          "（做多遇 sell3/seg_sell3，做空遇 buy3/seg_buy3）。")
    print("> 这是**事后标签** ⇒ 只支持「持仓后减仓/降级」（S11），"
          "**不能**当进场闸（S10b 需背驰窗口分组，本数据不支持）。\n")

    print("## 1. 主口径：持仓期内（bars_held）出现反向三类点\n")
    two(rows, "veto_hold", "veto_hold：持仓期内出现反向三类点")
    by_kind(rows, "veto_hold")
    A.month_paired(rows, "veto_hold")

    print("\n## 2. 固定窗口敏感性（5 / 10 / 20 根）\n")
    print("| 窗口 | 有-n | 有-均R | 无-n | 无-均R | 差 | Welch t | 覆盖率% |")
    print("|---|---|---|---|---|---|---|---|")
    for w in (5, 10, 20):
        f = f"veto{w}"
        a = [r["R"] for r in rows if r[f]]
        b = [r["R"] for r in rows if not r[f]]
        t, _, d = welch(a, b)
        print(f"| {w} 根 | {len(a)} | {st.mean(a):+.3f} | {len(b)} | {st.mean(b):+.3f} | "
              f"{d:+.3f} | {t:+.2f} | {len(a) / len(rows) * 100:.1f} |")
    print("\n**W=10 的明细**\n")
    two(rows, "veto10", "veto10：10 根内出现反向三类点")
    by_kind(rows, "veto10")

    print("\n## 3. 级别口径敏感性（仅同级 vs 不限级，W=10）\n")
    a = [r["R"] for r in rows if r["veto10_same"]]
    b = [r["R"] for r in rows if not r["veto10_same"]]
    t, _, d = welch(a, b)
    print("| 口径 | 有-n | 有-均R | 无-n | 无-均R | 差 | t |")
    print("|---|---|---|---|---|---|---|")
    print(f"| 仅同级 | {len(a)} | {st.mean(a):+.3f} | {len(b)} | {st.mean(b):+.3f} | {d:+.3f} | {t:+.2f} |")
    a10 = [r["R"] for r in rows if r["veto10"]]
    b10 = [r["R"] for r in rows if not r["veto10"]]
    t10, _, d10 = welch(a10, b10)
    print(f"| 不限级 | {len(a10)} | {st.mean(a10):+.3f} | {len(b10)} | {st.mean(b10):+.3f} | {d10:+.3f} | {t10:+.2f} |")

    print("\n## 4. 正向对照：同向三类点（应为**更好**，否则说明只是噪声）\n")
    for f in ("same_hold", "same10"):
        a = [r["R"] for r in rows if r[f]]
        b = [r["R"] for r in rows if not r[f]]
        if len(a) >= 10 and len(b) >= 10:
            t, _, d = welch(a, b)
            print(f"- **{f}**：有 n={len(a)} 均R {st.mean(a):+.3f} / 无 n={len(b)} "
                  f"均R {st.mean(b):+.3f} · 差 {d:+.3f} (t={t:+.2f}) "
                  f"{'✅ 同向更好' if d > 0 else '❌ 与预期相反'}")

    print("\n## 5. 族分层（**固定窗口**，外生、无持仓期内生性）\n")
    print("> `veto_hold` 的窗口 = 实际持仓根数 ⇒ 持仓越久窗口越大、越容易命中，"
          "**标签内生**。固定 W 才是干净口径，故族分层只用固定窗口。\n")
    for f in ("veto10", "veto20"):
        family(rows, f)

    print("\n## 6. 方向自检\n")
    selfcheck(idx, w=10)
    selfcheck(idx, w=20)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
