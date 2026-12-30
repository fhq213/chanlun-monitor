"""把项目打成「手机部署包」。

电脑上执行：

    python scripts/make_phone_bundle.py                # → dist/chanlun-phone.zip
    python scripts/make_phone_bundle.py --selfextract   # 再生成 dist/chanlun-install.sh

两种产物：

  zip            传到手机，解压到 ~/ 得到 ~/chanlun，然后跑 mobile/install.sh
  selfextract    单个 .sh（zip 内容 base64 内嵌）。手机上传过来，Termux 里
                 `bash chanlun-install.sh` 一步解压 + 装环境，不需要先解压。

排除规则里最要紧的一条：**绝不打包 .env**。里面是真实 Bot Token，
一旦随包外流等于凭据泄露。打包后本脚本会再自检一遍，命中就报错退出。
"""

from __future__ import annotations

import argparse
import base64
import io
import os
import sys
import tarfile
import time
import zipfile
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DIST_DIR = BASE_DIR / "dist"
TOP_NAME = "chanlun"

# 目录级排除：开发产物、历史截图、测试夹具、缓存、密钥
EXCLUDE_DIRS = {
    ".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", "_scratch", "_probe_write", "dist",
    "OUT", "docs", "tests", "test_results", "assets",
    "logs", "runtime", "data", ".github", ".agents", ".workbuddy",
}
# 文件名/后缀排除
EXCLUDE_SUFFIX = {".db", ".db-wal", ".db-shm", ".sqlite", ".log", ".pyc", ".pyo"}
EXCLUDE_NAMES = {".coverage", "monitor.db", "thumbs.db", ".ds_store"}

# 密钥类文件：**除 .env.example 外的所有 .env 变体**都要排掉。
# 只排 `.env` 会漏掉 .env.bak-* 这类备份 —— 里面的 Token 与 .env 完全一样，
# 一等一的外泄（2026-11-07 打包时实测漏了两个 .env.bak-*）。
ENV_TEMPLATE = ".env.example"

# 手机端不需要的开发期资源（体积占大头，且运行时不读）
EXCLUDE_REL_PREFIX = {
    "mobile/ui/shots",           # UI 设计稿截图
    "frontend-mobile/_shot.html",  # 无头截图用的 iframe 壳（本地调试工具）
}


def _rel(path: Path) -> str:
    return path.relative_to(BASE_DIR).as_posix()


def _excluded(rel: str, name: str) -> bool:
    low = name.lower()
    if low in EXCLUDE_NAMES:
        return True
    # 密钥文件：.env / .env.bak-* / .env.local … 一律排除，只放行模板
    if low != ENV_TEMPLATE and (low == ".env" or low.startswith(".env.")):
        return True
    if any(low.endswith(s) for s in EXCLUDE_SUFFIX):
        return True
    return any(rel == pre or rel.startswith(pre + "/") for pre in EXCLUDE_REL_PREFIX)


def collect() -> list[Path]:
    """返回要打包的文件绝对路径列表（已排除密钥与开发产物）。"""
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(BASE_DIR):
        d = Path(dirpath)
        dirnames[:] = sorted(
            n for n in dirnames
            if n not in EXCLUDE_DIRS and not n.startswith(".venv")
        )
        for fn in sorted(filenames):
            p = d / fn
            rel = _rel(p)
            if _excluded(rel, fn):
                continue
            if p.is_symlink() and not p.exists():
                continue
            out.append(p)
    return out


def build_zip(files: list[Path], dest: Path) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for p in files:
            arc = f"{TOP_NAME}/{_rel(p)}"
            # 保留可执行位：条目属性写 0o755 给脚本用
            info = zipfile.ZipInfo.from_file(p, arc)
            mode = 0o755 if p.suffix in {".sh", ".py"} else 0o644
            info.external_attr = (mode & 0xFFFF) << 16
            info.date_time = time.localtime(p.stat().st_mtime)[:6]
            with p.open("rb") as fh:
                zf.writestr(info, fh.read(), compress_type=zipfile.ZIP_DEFLATED)
    return dest.stat().st_size


def build_selfextract(files: list[Path], dest: Path) -> int:
    """单文件自解压脚本：bash 头 + base64(tar.gz)。"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=9) as tf:
        for p in files:
            info = tf.gettarinfo(str(p), arcname=f"{TOP_NAME}/{_rel(p)}")
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            if p.suffix in {".sh", ".py"}:
                info.mode = 0o755
            with p.open("rb") as fh:
                tf.addfile(info, fh)
    payload = base64.encodebytes(buf.getvalue()).decode("ascii")

    header = """#!/data/data/com.termux/files/usr/bin/bash
# =============================================================
#  缠论监测 · 手机一键安装包（自解压）
#
#  用法（Termux 里）：
#      bash chanlun-install.sh
#
#  它会先把项目解压到 ~/chanlun，然后自动调 mobile/install.sh
#  装 proot Ubuntu + Python 依赖。全程 15-30 分钟，可断点重跑。
# =============================================================
set -uo pipefail

if [ -z "${PREFIX:-}" ]; then
    echo "必须在 Termux 里运行本脚本（当前 PREFIX 为空）" >&2
    exit 1
fi

DEST="$HOME"
echo "解压到 $DEST/chanlun ..."
LINE=$(awk '/^__PAYLOAD_BELOW__$/{ print NR + 1; exit }' "$0")
tail -n +"$LINE" "$0" | base64 -d | tar xzf - -C "$DEST" || {
    echo "解压失败（文件可能被截断）" >&2
    exit 1
}
echo "解压完成。开始安装环境 ..."
exec bash "$DEST/chanlun/mobile/install.sh"

__PAYLOAD_BELOW__
"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    # 头部含中文注释，必须 utf-8；base64 段本身是纯 ASCII，混排无影响
    with dest.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(header)
        fh.write(payload)
    return dest.stat().st_size


def _members(path: Path, is_zip: bool) -> list[str]:
    """取出包内成员名（zip 直接读；自解压包解 base64 后读 tar 目录）。"""
    if is_zip:
        with zipfile.ZipFile(path) as zf:
            return zf.namelist()
    marker = b"__PAYLOAD_BELOW__\n"
    raw = path.read_bytes()
    idx = raw.find(marker)
    if idx < 0:
        return []
    data = base64.b64decode(raw[idx + len(marker):])
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        return tf.getnames()


def audit(dest: Path, is_zip: bool) -> list[str]:
    """打包后自检：确认没有密钥文件混进去。返回问题清单。"""
    bad: list[str] = []
    for n in _members(dest, is_zip):
        base = n.rsplit("/", 1)[-1].lower()
        # 密钥文件（.env 及其一切变体，模板除外）
        if base != ENV_TEMPLATE and (base == ".env" or base.startswith(".env.")):
            bad.append(f"包含密钥文件：{n}")
        if any(base.endswith(s) for s in EXCLUDE_SUFFIX):
            bad.append(f"包含二进制/日志：{n}")
    return bad


def human(n: int) -> str:
    v = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if v < 1024 or unit == "GB":
            return f"{v:.1f} {unit}"
        v /= 1024.0
    return f"{v:.1f} GB"


def main() -> int:
    ap = argparse.ArgumentParser(description="打包手机部署包")
    ap.add_argument("--selfextract", action="store_true",
                    help="额外生成单文件自解压 .sh")
    ap.add_argument("--out", default=str(DIST_DIR), help="输出目录")
    args = ap.parse_args()

    out_dir = Path(args.out)
    files = collect()
    if not files:
        print("[x] 没收集到任何文件，检查 BASE_DIR", file=sys.stderr)
        return 1

    py = sum(1 for p in files if p.suffix == ".py")
    print(f"收集 {len(files)} 个文件（其中 .py {py} 个）")

    zip_path = out_dir / "chanlun-phone.zip"
    size = build_zip(files, zip_path)
    print(f"  ✔ {zip_path.relative_to(BASE_DIR)}  {human(size)}")

    problems = audit(zip_path, is_zip=True)
    if problems:
        print("\n[x] 安全自检失败，包里混入了不该带的文件：", file=sys.stderr)
        for p in problems[:20]:
            print("   -", p, file=sys.stderr)
        zip_path.unlink(missing_ok=True)
        return 2
    print("  ✔ 安全自检：无 .env / 无 db / 无日志")

    if args.selfextract:
        sh_path = out_dir / "chanlun-install.sh"
        s2 = build_selfextract(files, sh_path)
        print(f"  ✔ {sh_path.relative_to(BASE_DIR)}  {human(s2)}")
        problems2 = audit(sh_path, is_zip=False)
        if problems2:
            print("\n[x] 自解压包安全自检失败：", file=sys.stderr)
            for p in problems2[:20]:
                print("   -", p, file=sys.stderr)
            sh_path.unlink(missing_ok=True)
            return 2
        print("  ✔ 自解压包安全自检通过")
        print("     手机上传后：bash chanlun-install.sh")

    print("\n用法：")
    print("  1) 把 chanlun-phone.zip 传到手机（微信/QQ/USB 都行）")
    print("  2) Termux 里：unzip ~/Download/chanlun-phone.zip -d ~/")
    print("  3) bash ~/chanlun/mobile/install.sh")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
