"""记忆检索入口 —— 让「无限延伸的记录」**真的找得出来**。

## 为什么需要它

长期记忆是**分层**的（2026-10-01 定，见 `docs/memory/README.md`）：

```
有限常驻（MEMORY.md，≤12KB，每次会话自动注入）
   └─ 触发条件指针 ──► 细则层（docs/memory/，无限）
        └────────────► 日志（.workbuddy/memory/*.md，append-only 无限）
             └─────────► 文档（docs/，96+ 篇，无限）
```

**但"无限"本身不是价值**：写得进去、找不出来 ⇒ 等于没有。
本脚本就是那个"找得出"的入口 —— 一条命令搜穿全部四层，**按层优先级 + 命中密度排序**。

## 用法

```bash
python scripts/memory_query.py 共振            # 单关键词
python scripts/memory_query.py 回测 纪律        # 多关键词（默认 AND；无结果自动降为 OR）
python scripts/memory_query.py schema --or     # 强制 OR
python scripts/memory_query.py 中枢 --layer 常驻 细则
python scripts/memory_query.py 回测 --limit 20 --full
```

## 排序口径

1. **层优先级**（常驻 > 细则 > 日志 > 文档）—— 越靠前越"权威、越该先看"；
2. 层内按 **命中关键词数** 降序；
3. 同分按 **行长度升序**（短行信息密度更高，长段多是叙述）。

> 设计取舍：**不做相关性打分模型**（会引入不可解释的排序）。
> 分层的意义就是"可信度已知"，按层展示比算法排序更有用。
"""
from __future__ import annotations

import argparse
import glob
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_WS = os.path.dirname(_ROOT)

_MEM_WS = os.path.join(_WS, ".workbuddy", "memory")
_MEM_PROJ = os.path.join(_ROOT, ".workbuddy", "memory")
_DOCS_MEM = os.path.join(_ROOT, "docs", "memory")
_DOCS = os.path.join(_ROOT, "docs")

_LAYER_ORDER = ("常驻", "细则", "日志", "文档")


def _sources() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {"常驻": [], "细则": [], "日志": [], "文档": []}

    for base in (_MEM_WS, _MEM_PROJ):
        p = os.path.join(base, "MEMORY.md")
        if os.path.exists(p):
            out["常驻"].append(p)
    # 历史遗留（已改名标记废弃）：不参与检索，避免过时信息回流
    out["细则"] = sorted(glob.glob(os.path.join(_DOCS_MEM, "*.md")))
    for base in (_MEM_WS, _MEM_PROJ):
        # 日志按**文件名倒序**（新 → 旧）：越近的讨论越可能反映当前口径
        out["日志"] += sorted(glob.glob(os.path.join(base, "2*.md")), reverse=True)
    out["文档"] = sorted(
        p for p in glob.glob(os.path.join(_DOCS, "**", "*.md"), recursive=True)
        if not p.startswith(_DOCS_MEM))
    return out


def _rel(p: str) -> str:
    for base, _tag in ((_ROOT, ""), (_WS, "")):
        if p.startswith(base):
            return os.path.relpath(p, base).replace("\\", "/")
    return p


# 「约束型」行的标志词：命中越多，越可能是"该照做的规则"而非"过程叙述"
_CONSTRAINT_WORDS = ("🔴", "❌", "⚠️", "禁止", "勿", "必须", "一律", "不得", "别用", "默认")


def _score(s: str, n_hit: int) -> int:
    """层内排序分：命中关键词数为主，「是条约束」为次。

    为什么需要：同一个词在**日志**里会命中大量"当时的讨论过程"，
    而真正该照做的是**带 🔴/勿/必须**的那些。不加权的话，约束会被叙述淹没。
    """
    w = n_hit * 3
    w += sum(1 for c in _CONSTRAINT_WORDS if c in s)
    if "✅" in s:
        w += 1
    return w


def _collect(sources: dict[str, list[str]], kws: list[str], layers: list[str],
             and_mode: bool) -> tuple[dict[str, list], int]:
    out: dict[str, list] = {k: [] for k in _LAYER_ORDER}
    scanned = 0
    for layer in _LAYER_ORDER:
        if layer not in layers:
            continue
        for path in sources[layer]:
            try:
                with open(path, encoding="utf-8", errors="ignore") as f:
                    text = f.read()
            except OSError:
                continue
            scanned += 1
            for i, raw in enumerate(text.split("\n"), 1):
                s = raw.strip()
                if not s:
                    continue
                low = s.lower()
                n_hit = sum(1 for k in kws if k.lower() in low)
                ok = (n_hit == len(kws)) if and_mode else (n_hit > 0)
                if ok:
                    out[layer].append((_score(s, n_hit), -len(s), _rel(path), i, s))
    return out, scanned


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("keywords", nargs="+")
    ap.add_argument("--or", dest="force_or", action="store_true",
                    help="强制 OR（默认 AND，无结果时自动降级为 OR）")
    ap.add_argument("--layer", nargs="*", choices=list(_LAYER_ORDER),
                    default=list(_LAYER_ORDER))
    ap.add_argument("--limit", type=int, default=8, help="每层最多显示条数（默认 8）")
    ap.add_argument("--full", action="store_true", help="不截断长行")
    args = ap.parse_args()

    kws = [k.strip() for k in args.keywords if k.strip()]
    if not kws:
        print("需要至少一个关键词")
        return 2

    src = _sources()
    mode_and = not args.force_or
    result, scanned = _collect(src, kws, args.layer, mode_and)
    total = sum(len(v) for v in result.values())

    if total == 0 and mode_and and len(kws) > 1:
        print(f"（AND 无结果，自动降为 OR：{' + '.join(kws)}）\n")
        mode_and = False
        result, scanned = _collect(src, kws, args.layer, False)
        total = sum(len(v) for v in result.values())

    print(f"# 记忆检索：`{' + '.join(kws)}`"
          f"（{'AND' if mode_and else 'OR'}；扫 {scanned} 个文件，命中 {total} 行）\n")
    if total == 0:
        print("_无命中。可换关键词，或去掉 `--layer` 限制。_\n")
        print("提示：常驻层只有几十条，很多结论在细则层/日志里 —— 试试更短的关键词（如单个词）。")
        return 0

    for layer in _LAYER_ORDER:
        items = result[layer]
        if not items:
            continue
        # 分高者先；同分短行先（t[1] 存的是 -len）
        items.sort(key=lambda t: (-t[0], -t[1]))
        print(f"## {layer}层（{len(items)} 命中）\n")
        for sc, _neg, rel, i, s in items[: args.limit]:
            shown = s if args.full else (s[:200] + "…" if len(s) > 200 else s)
            print(f"- `[{sc:>2}]` `{rel}:{i}` {shown}")
        if len(items) > args.limit:
            print(f"- _…余 {len(items) - args.limit} 条（`--limit` 调整）_")
        print()

    print("---\n> 层优先级＝**常驻 > 细则 > 日志 > 文档**。前面的更权威；")
    print("> 日志/文档里可能有**已被后续推翻**的旧结论 ⇒ 与常驻层冲突时以常驻层为准。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
