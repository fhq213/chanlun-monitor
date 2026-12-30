"""四份 `requirements-*.lock` 的**跨锁版本一致性**检查（F-5 / 阶段 2.4）。

为什么需要
----------
`requirements-chartapi.in:2-3` 自述用 `pip-compile --no-index` 生成，而
core/panel/dev 三份用 `uv pip compile`（见 `DEPLOY.md:114`）。**两个生成器
解析策略不同**，当前实测恰好零冲突（纯属巧合），换台机器重生成就可能漂移 ——
届时会出现"锁之间互相打架、装哪个取决于顺序"的隐蔽故障。

本脚本不重生成锁（那需要联网解析、会改动已安装版本基线），而是把
"四锁零冲突"这个**不变量**固化成可执行的门禁：任何一份锁被重新生成后，
只要与其它锁的公共包版本不一致，CI 立刻变红。

用法
----
    python scripts/check_locks.py            # 人类可读报告
    python scripts/check_locks.py --strict   # 有冲突时退出码 1（CI 用）
"""

from __future__ import annotations

import argparse
import pathlib
import re
import sys
from collections import defaultdict

ROOT = pathlib.Path(__file__).resolve().parent.parent
LOCKS = [
    "requirements-core.lock",
    "requirements-panel.lock",
    "requirements-dev.lock",
    "requirements-chartapi.lock",
]

# `name==1.2.3`；容忍 `name[extra]==1.2.3` 与行尾注释 / 环境变量标记
_PIN_RE = re.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9._+-]*)\s*(?:\[[^\]]+\])?\s*==\s*([^\s;#]+)")


def parse_lock(path: pathlib.Path) -> dict[str, str]:
    """返回 {包名(规范化): 版本}。`-r` / `--index-url` 等非 pin 行忽略。"""
    out: dict[str, str] = {}
    for line in path.read_text("utf-8", errors="ignore").splitlines():
        if line.startswith(("-r ", "--", "#", " ")) and "=" not in line.split("#")[0]:
            # 形如 `-r requirements-core.in` 的引用行跳过
            pass
        m = _PIN_RE.match(line.split("#")[0])
        if not m:
            continue
        name = m.group(1).lower().replace("_", "-")
        out[name] = m.group(2).rstrip("\\").strip()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--strict", action="store_true",
                    help="存在冲突时退出码 1（CI 门禁）")
    args = ap.parse_args()

    parsed: dict[str, dict[str, str]] = {}
    missing: list[str] = []
    for name in LOCKS:
        p = ROOT / name
        if not p.exists():
            missing.append(name)
            continue
        parsed[name] = parse_lock(p)

    if missing:
        print(f"[ERROR] 锁文件缺失: {missing}")
        return 1

    # 包 -> {锁名: 版本}
    by_pkg: dict[str, dict[str, str]] = defaultdict(dict)
    for lock, pins in parsed.items():
        for pkg, ver in pins.items():
            by_pkg[pkg][lock] = ver

    conflicts = {p: m for p, m in by_pkg.items() if len(set(m.values())) > 1}

    total = sum(len(v) for v in parsed.values())
    print(f"锁文件 {len(parsed)} 份，pin 合计 {total} 条，"
          f"公共包冲突 {len(conflicts)} 个")
    for lock, pins in parsed.items():
        print(f"  · {lock:32} {len(pins):4d} pin")

    if conflicts:
        print("\n[冲突明细]（同一包在不同锁里版本不一致）")
        for pkg in sorted(conflicts):
            vers = ", ".join(f"{k}={v}" for k, v in sorted(conflicts[pkg].items()))
            print(f"  ✗ {pkg}: {vers}")
        print("\n处置：用 scripts/gen_locks.sh（统一 uv pip compile）重新生成，"
              "再确认已安装版本与锁一致。")
    else:
        print("\n✅ 四份锁在公共包上版本完全一致。")

    return 1 if (conflicts and args.strict) else 0


if __name__ == "__main__":
    sys.exit(main())
