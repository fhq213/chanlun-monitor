"""ARM64（Android/proot Ubuntu）依赖可用性预检（2026-11-07）。

背景
----
项目要迁到 Android 手机跑：Termux + proot-distro Ubuntu（aarch64 + glibc）。
`requirements-*.lock` 是在 **Windows x86_64** 上生成的精确 pin —— 换平台后
若某个 pin 在 PyPI 上**没有 aarch64 预编译 wheel**，pip 会退回源码编译：
轻则装十分钟，重则缺 gcc/rust 直接失败。而失败通常出现在第 60 个包，
前面 59 个白装 —— 所以要在动手前一次性问清楚。

做什么
------
把 lock 里的每个 `name==version` 拿去问 PyPI：
    * 有没有 `py3-none-any` / `py2.py3-none-any`（纯 Python，任何平台都能装）？
    * 有没有 aarch64 平台轮（`manylinux*_aarch64` / `musllinux*_aarch64`）？
      —— 并且 ABI 匹配 cp312 或 abi3（项目 requires-python >=3.10，手机用 3.12）。

判定
----
    OK     纯 Python 轮，或 aarch64 + cp312/abi3 的二进制轮
    WARN   只有 aarch64 轮但 ABI 是别的版本（例如 cp313-only，需换 Python）
    FAIL   只有 sdist，或只有 x86_64/mac/win 轮 → 手机上必须编译/装不了

用法
----
    python scripts/check_arm64_wheels.py                 # 查三份主锁
    python scripts/check_arm64_wheels.py --py 3.12       # 指定目标 Python
    python scripts/check_arm64_wheels.py --json out.json # 机器可读输出
    python scripts/check_arm64_wheels.py --allow-list     # 只打印 FAIL 的包名

⚠️ 只读：本脚本不安装、不下载包体，只拉 PyPI 的 JSON 元数据（每个 ~20-80KB）。
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import re
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOCKS = ("requirements-core.lock", "requirements-panel.lock",
                 "requirements-chartapi.lock")
# PyPI 偶发 429，低调一点：8 并发足够，别把人家打挂
MAX_WORKERS = 8
TIMEOUT = 20

_SPEC = re.compile(r"^([A-Za-z0-9_.\-]+)==([^\s;#]+)")


def parse_lock(path: Path) -> dict[str, str]:
    """从 lock 文件里抽 `name==version`（忽略注释、-r 行、hash 行）。"""
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"[跳过] 读不到 {path.name}: {exc}")
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "-", " ")):
            continue
        m = _SPEC.match(line)
        if m:
            out[m.group(1).lower().replace("_", "-")] = m.group(2)
    return out


def _abi_ok(filename: str, pyver: str) -> bool:
    """wheel 文件名里的 ABI 与目标解释器是否兼容。

    cp312 → 能装 cp312-*、cp3XX-abi3（abi3 向后兼容，cp310-abi3 也能装到 3.12）、
    py3-none-any。装不了 cp313-*（更新的解释器 ABI）、cp312-cp312 之外的特定 ABI。

    ⚠️ ABI tag 为 `none` 的轮与解释器版本**无关**（如
    `watchdog-6.0.0-py3-none-manylinux2014_aarch64.whl`：纯 Python 代码、
    只是打了平台标签），必须判 OK —— 早期版本把它误报成 WARN。
    """
    tag = filename.lower()
    if "-none-any" in tag:
        return True
    # abi 段为 none（py3-none-manylinux… / cp312-none-…）：不限制解释器版本
    if re.search(r"-none-(manylinux|musllinux|linux|macosx|win)", tag):
        return True
    compact = pyver.replace(".", "")            # 3.12 -> 312
    if f"cp{compact}" in tag:
        return True
    # abi3：cp310-abi3 / cp38-abi3 等，只要 <= 目标版本就兼容
    for m in re.finditer(r"cp3(\d+)-abi3", tag):
        try:
            if int(m.group(1)) <= int(compact):
                return True
        except ValueError:
            continue
    return False


def _get_json(name: str, version: str) -> dict:
    """拉 PyPI 元数据，带 2 次退避重试（本机实测代理会偶发 ProxyError/SSLError）。"""
    import time as _t

    url = f"https://pypi.org/pypi/{name}/{version}/json"
    last: Exception | None = None
    for attempt in range(3):
        try:
            r = requests.get(url, timeout=TIMEOUT,
                             headers={"Accept": "application/json"})
            if r.status_code == 404:
                return {"_missing": True}
            r.raise_for_status()
            return r.json()
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < 2:
                _t.sleep(1.0 + attempt)      # 1s, 2s
    raise last if last else RuntimeError("unknown")


def classify(name: str, version: str, pyver: str) -> tuple[str, str]:
    """返回 (等级, 说明)。等级 ∈ OK / WARN / FAIL / MISS。"""
    try:
        meta = _get_json(name, version)
    except Exception as exc:  # noqa: BLE001
        return "MISS", f"查询失败: {type(exc).__name__}"
    if meta.get("_missing"):
        return "MISS", "PyPI 上找不到该版本"
    files = meta.get("urls") or []
    if not files:
        return "MISS", "该版本无发布文件"

    pure, arm_ok, arm_bad = [], [], []
    for f in files:
        fn = f.get("filename", "")
        if f.get("packagetype") not in ("bdist_wheel",):
            continue
        low = fn.lower()
        if low.endswith("-none-any.whl"):
            pure.append(fn)
            continue
        if "aarch64" not in low:
            continue
        if _abi_ok(fn, pyver):
            arm_ok.append(fn)
        else:
            arm_bad.append(fn)

    if pure:
        return "OK", "纯 Python 轮"
    if arm_ok:
        return "OK", arm_ok[0]
    if arm_bad:
        return "WARN", f"有 aarch64 轮但 ABI 不匹配({pyver}): {arm_bad[0]}"

    has_sdist = any(f.get("packagetype") == "sdist" for f in files)
    arches = sorted({a for f in files for a in
                     re.findall(r"(manylinux[^.]*|macosx[^.]*|win_amd64|musllinux[^.]*)",
                                f.get("filename", "").lower())})
    detail = "仅 sdist（需源码编译）" if has_sdist else "无可用轮"
    if arches:
        detail += f"；现有平台: {', '.join(arches[:3])}"
    return "FAIL", detail


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ARM64 依赖 wheel 可用性预检")
    ap.add_argument("--py", default="3.12", help="目标 Python 版本（默认 3.12）")
    ap.add_argument("--lock", nargs="*", default=list(DEFAULT_LOCKS),
                    help="要检查的 lock 文件（默认三份主锁）")
    ap.add_argument("--json", default="", help="把结果写成 JSON")
    ap.add_argument("--allow-list", action="store_true",
                    help="只打印 FAIL/WARN 的包（便于贴进手机部署脚本）")
    args = ap.parse_args(argv)

    pins: dict[str, str] = {}
    for name in args.lock:
        p = ROOT / name
        got = parse_lock(p)
        print(f"[读取] {name}: {len(got)} 个 pin")
        for k, v in got.items():
            pins.setdefault(k, v)           # 三份锁大量重叠，取首个即可

    print(f"\n共 {len(pins)} 个唯一包，目标 = aarch64 + Python {args.py}\n")
    results: dict[str, tuple[str, str]] = {}
    with cf.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futs = {pool.submit(classify, n, v, args.py): n for n, v in pins.items()}
        for fut in cf.as_completed(futs):
            name = futs[fut]
            try:
                results[name] = fut.result()
            except Exception as exc:  # noqa: BLE001
                results[name] = ("MISS", f"异常: {exc}")

    order = {"FAIL": 0, "WARN": 1, "MISS": 2, "OK": 3}
    rows = sorted(results.items(), key=lambda kv: (order.get(kv[1][0], 9), kv[0]))
    bad = [(n, pins[n], lv, d) for n, (lv, d) in rows if lv != "OK"]

    for name, (level, detail) in rows:
        if args.allow_list and level == "OK":
            continue
        mark = {"OK": "  ok ", "WARN": " !!! ", "FAIL": " XXX ", "MISS": " ??? "}[level]
        print(f"{mark}{name}=={pins[name]:<16} {detail[:110]}")

    n_ok = sum(1 for lv, _ in results.values() if lv == "OK")
    print(f"\n汇总: OK={n_ok}  WARN={sum(1 for lv,_ in results.values() if lv=='WARN')}"
          f"  FAIL={sum(1 for lv,_ in results.values() if lv=='FAIL')}"
          f"  MISS={sum(1 for lv,_ in results.values() if lv=='MISS')}")

    if bad:
        print("\n需关注的包（手机上可能要编译或装不上）：")
        for name, ver, lv, detail in bad:
            print(f"  - {lv} {name}=={ver}: {detail}")
    else:
        print("\n✔ 全部依赖在 aarch64 + Python "
              f"{args.py} 上都有预编译轮，可直接 pip install。")

    if args.json:
        Path(args.json).write_text(
            json.dumps({"target": f"aarch64-py{args.py}",
                        "pins": pins,
                        "results": {k: {"level": v[0], "detail": v[1]}
                                    for k, v in results.items()}},
                       ensure_ascii=False, indent=2),
            encoding="utf-8")
        print(f"\n已写出 {args.json}")

    return 0 if not [1 for lv, _ in results.values() if lv in ("FAIL", "MISS")] else 2


if __name__ == "__main__":
    sys.exit(main())
