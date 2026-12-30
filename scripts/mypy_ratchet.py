"""mypy 错误数**棘轮**（阶段 3.4，2026-10-02）。

为什么需要
--------
`ci.yml` 里的 mypy 一直是 `continue-on-error: true`。注释自己也写了：
「不阻断 + 无人看的数字 = 等于没测」。而实测数字在**恶化**：
2026-09-21 的 128 errors / 28 files → 2026-09-28 的 261 errors / 52 files
→ **2026-10-02 实测 524 errors / 109 files**。两年翻两番没人管，
正是因为没有一个「不得更高」的闸门。

本脚本把「错误总数不得高于基线」变成可执行判据：
  · 减少 → **自动写入新基线**（棘轮只允许往紧的方向走，不会倒退）；
  · 增加 → 退出码 1，并打印新增的错误明细位置。

为什么 CI 首轮仍是 continue-on-error
-----------------------------------
mypy 结果随平台/依赖版本有细微差异（Windows 实测 524，ubuntu 可能不同）。
首轮先跑出 CI 自己的基线（`--update`），确认稳定后再把 `continue-on-error`
去掉变成真阻断 —— 与 pip-audit 同策略（先有数字，再有门禁）。

用法
----
    python scripts/mypy_ratchet.py             # 只检查（超基线 → 退出码 1）
    python scripts/mypy_ratchet.py --update    # 允许下调基线（清理后用它收紧）
    python scripts/mypy_ratchet.py --show      # 打印当前 mypy 汇总，不改文件
"""

from __future__ import annotations

import argparse
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
BASELINE_FILE = ROOT / ".mypy-baseline"
# 兜底基线（Windows 实测，2026-10-02）：文件缺失时用它，避免误判为 0 而永久放行。
FALLBACK_BASELINE = 524

_SUMMARY_RE = re.compile(r"Found (\d+) errors in (\d+) files? \(checked (\d+)")


def run_mypy() -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "mypy", "."],
        cwd=str(ROOT), capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def parse_summary(out: str) -> tuple[int, int, int]:
    """返回 (errors, files, checked)。没匹配到汇总行时抛 ValueError。"""
    for line in reversed(out.splitlines()):
        m = _SUMMARY_RE.search(line)
        if m:
            return int(m.group(1)), int(m.group(2)), int(m.group(3))
    raise ValueError("未找到 mypy 汇总行（mypy 本身可能失败了）")


def read_baseline() -> int:
    try:
        return int((BASELINE_FILE).read_text("utf-8").strip())
    except (OSError, ValueError):
        return FALLBACK_BASELINE


def write_baseline(n: int) -> None:
    BASELINE_FILE.write_text(f"{n}\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--update", action="store_true",
                    help="错误数下降时写入新基线（收紧棘轮）")
    ap.add_argument("--show", action="store_true",
                    help="只打印汇总，不比较也不写文件")
    args = ap.parse_args()

    _, out = run_mypy()
    try:
        errs, files, checked = parse_summary(out)
    except ValueError as exc:
        print(f"[ERROR] {exc}")
        print(out[-2000:])
        return 2

    base = read_baseline()
    print(f"mypy: {errs} errors / {files} files (checked {checked}) | 基线 {base}")

    if args.show:
        return 0

    if errs > base:
        print(f"\n[FAIL] 错误数 {errs} 高于基线 {base}（+{errs - base}）—— 棘轮不允许倒退。")
        print("      修到 ≤ 基线再提交；若确属必要的类型放宽，请同步更新基线并说明理由。")
        print("\n错误明细（最多 30 行）：")
        shown = 0
        for line in out.splitlines():
            if ": error:" in line:
                print("   ", line)
                shown += 1
                if shown >= 30:
                    print("    …")
                    break
        return 1

    if errs < base:
        if args.update:
            write_baseline(errs)
            print(f"[OK] 基线 {base} → {errs}（棘轮已收紧，请一并提交 .mypy-baseline）")
        else:
            print(f"[OK] 错误数已降至 {errs}（< 基线 {base}）—— "
                  f"跑 `--update` 可把基线收紧到 {errs}。")
        return 0

    print("[OK] 与基线持平。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
