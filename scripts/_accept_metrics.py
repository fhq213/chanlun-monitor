"""验收用：统计函数长度 / 圈复杂度近似 / 嵌套深度 / except 密度。只读。"""
from __future__ import annotations

import ast
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARGETS = [ROOT] + [os.path.join(ROOT, d) for d in ("panels", "scripts")]


def _walk():
    for base in TARGETS:
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames
                           if d not in {"__pycache__", ".git", "OUT", "runtime",
                                        "data", "logs", "docs", "resources",
                                        "frontend", "_scratch", "_probe_write",
                                        ".venv", "venv", "site-packages",
                                        "node_modules", "chartapi", "build"}]
            for f in filenames:
                if f.endswith(".py"):
                    yield os.path.join(dirpath, f)


class FnStat:
    __slots__ = ("file", "name", "lineno", "length", "branches", "maxdepth", "tries")


def _depth(node, d=0):
    best = d
    for ch in ast.iter_child_nodes(node):
        nd = d
        if isinstance(ch, (ast.If, ast.For, ast.While, ast.Try, ast.With,
                           ast.AsyncFor, ast.AsyncWith)):
            nd = d + 1
        best = max(best, _depth(ch, nd))
    return best


def collect() -> list[FnStat]:
    out = []
    for path in _walk():
        rel = os.path.relpath(path, ROOT)
        try:
            with open(path, encoding="utf-8") as _f:
                src = _f.read()
            tree = ast.parse(src)
        except Exception:  # noqa: BLE001
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            end = getattr(node, "end_lineno", node.lineno) or node.lineno
            branches = 0
            tries = 0
            for sub in ast.walk(node):
                if isinstance(sub, (ast.If, ast.For, ast.While, ast.AsyncFor)):
                    branches += 1
                elif isinstance(sub, ast.BoolOp):
                    branches += max(0, len(sub.values) - 1)
                elif isinstance(sub, ast.IfExp):
                    branches += 1
                elif isinstance(sub, ast.Try):
                    tries += 1
                elif isinstance(sub, ast.ExceptHandler):
                    branches += 1
            s = FnStat()
            s.file = rel
            s.name = node.name
            s.lineno = node.lineno
            s.length = end - node.lineno + 1
            s.branches = branches
            s.maxdepth = _depth(node)
            s.tries = tries
            out.append(s)
    return out


def main() -> int:
    stats = collect()
    print(f"统计函数总数：{len(stats)}")
    files = sorted({s.file for s in stats})
    print(f"涉及文件：{len(files)}\n")

    print("=== 最长函数 Top 20（>=80 行）===")
    for s in sorted(stats, key=lambda x: -x.length)[:20]:
        print(f"  {s.length:>4} 行  分支{s.branches:>3}  深{s.maxdepth}  "
              f"{s.file}:{s.lineno} · {s.name}")

    print("\n=== 圈复杂度近似 Top 20（branches+1）===")
    for s in sorted(stats, key=lambda x: -x.branches)[:20]:
        print(f"  CC≈{s.branches + 1:>3}  {s.length:>4}行  深{s.maxdepth}  "
              f"{s.file}:{s.lineno} · {s.name}")

    print("\n=== 嵌套最深 Top 10 ===")
    for s in sorted(stats, key=lambda x: -x.maxdepth)[:10]:
        print(f"  深度{s.maxdepth}  {s.length:>4}行  CC≈{s.branches + 1}  "
              f"{s.file}:{s.lineno} · {s.name}")

    over80 = [s for s in stats if s.length > 80]
    cc20 = [s for s in stats if s.branches + 1 > 20]
    d5 = [s for s in stats if s.maxdepth >= 5]
    print(f"\n汇总：>80行函数 {len(over80)} 个 | CC>20 的 {len(cc20)} 个 | "
          f"嵌套>=5 的 {len(d5)} 个 | try 块总数 {sum(s.tries for s in stats)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
