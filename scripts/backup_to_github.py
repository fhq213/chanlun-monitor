"""把项目**当前快照**推送到 GitHub（不带 git 历史，避免历史里的密钥外泄）。

## 为什么不带历史
本机 git 历史中含**真实的 Telegram Bot Token**（`docs/项目改进报告_四视角.md` 与
`tests/test_offline.py` 的历史版本，约 9 个提交）。当前文件内容已清理，但历史提交里还在。
直接 `git push` 会把历史一并上传 ⇒ 本脚本改为：只导出**当前工作区**的文件，新建一个
只有 1 个提交的新仓库再推送，GitHub 侧因此**不含任何历史密钥**。

## 用法
    # 推荐：先在 GitHub 网页建好**私有**仓库，再跑（脚本会提示输入凭据）
    .venv\\Scripts\\python.exe scripts/backup_to_github.py fhq213/chanlun-monitor

    # 或给完整 URL
    .venv\\Scripts\\python.exe scripts/backup_to_github.py https://github.com/fhq213/chanlun-monitor.git

    # 非交互（CI / 自动化）：用环境变量传 token
    set GITHUB_TOKEN=ghp_xxx
    .venv\\Scripts\\python.exe scripts/backup_to_github.py fhq213/chanlun-monitor --yes

## 安全门禁
推送前强制校验快照里不得出现：真实 bot token、`.env`（非 .env.example）、`*.db`、
`.venv`、`secrets*`。任一项命中即**中止**，不推送。
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Bot token 形如 `<8~10位数字>:<35位字母数字>`。
# ⚠️ 这里**刻意不写死**任何真实 bot_id（那等于把泄露值再扩散一份），改为通用格式匹配；
#    测试代码里两个固定占位值在白名单内，其余一律视为疑似真实密钥。
_BOT_TOKEN_RE = re.compile(r"\d{8,10}:[A-Za-z0-9_-]{35}")
_TEST_BOT_IDS = {"123456789", "1000000001"}   # tests/test_audit_log.py / test_offline.py


def _run(cmd: list[str], cwd: str | None = None, env: dict | None = None) -> tuple[int, str]:
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=env)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def build_snapshot(dest: str) -> int:
    """导出当前工作区 → dest。返回文件数。"""
    os.makedirs(dest, exist_ok=True)
    # 1) git 已跟踪文件（HEAD 版本）
    rc, out = _run(["git", "archive", "HEAD"], cwd=ROOT)
    if rc != 0:
        raise SystemExit(f"git archive 失败：{out}")
    tar_path = os.path.join(dest, "_snap.tar")
    with open(tar_path, "wb") as f:
        p = subprocess.run(["git", "archive", "HEAD"], cwd=ROOT, stdout=f)
        if p.returncode != 0:
            raise SystemExit("git archive 写入失败")
    # 用 Python 解 tar，避免 Windows tar 对盘符路径的解析问题
    import tarfile
    with tarfile.open(tar_path) as t:
        t.extractall(dest)
    os.remove(tar_path)

    # 2) 覆盖未提交的改动 + 未跟踪的新文件（使快照 == 当前工作区）
    rc, out = _run(["git", "status", "--porcelain"], cwd=ROOT)
    n_dirty = 0
    for line in out.splitlines():
        if not line.strip():
            continue
        rel = line[3:].strip().strip('"')
        if not rel:
            continue
        src = os.path.join(ROOT, rel)
        if not os.path.isfile(src):
            continue
        dst = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        n_dirty += 1
    if n_dirty:
        print(f"  覆盖未提交/新增文件 {n_dirty} 个")
    return sum(len(fns) for _, _, fns in os.walk(dest))


def security_gate(dest: str) -> None:
    """安全门禁：命中任一项即中止。"""
    problems: list[str] = []

    for dp, _dns, fns in os.walk(dest):
        for fn in fns:
            rel = os.path.relpath(os.path.join(dp, fn), dest)
            low = fn.lower()
            if fn == ".env" or (low.startswith(".env.") and not low.startswith(".env.example")):
                problems.append(f"含 .env 类文件：{rel}")
            if low.endswith(".db"):
                problems.append(f"含数据库文件：{rel}")
            if low.startswith("secrets"):
                problems.append(f"含 secrets 文件：{rel}")
            if dp.endswith(".venv") or ".venv" in rel.split(os.sep):
                problems.append(f"含虚拟环境：{rel}")
            # 真实 token 扫描（只扫小文本文件，避免二进制误报拖慢）
            if os.path.getsize(os.path.join(dp, fn)) < 2_000_000:
                try:
                    with open(os.path.join(dp, fn), encoding="utf-8",
                              errors="ignore") as f:
                        txt = f.read()
                except OSError:
                    continue
                for m in _BOT_TOKEN_RE.finditer(txt):
                    bot_id = m.group().split(":")[0]
                    if bot_id in _TEST_BOT_IDS:
                        continue          # 测试占位值，放行
                    problems.append(f"疑似真实 bot token（bot_id={bot_id}）：{rel}")
                    break

    if problems:
        print("\n⛔ 安全门禁未通过，已中止（未推送任何内容）：")
        for p in problems[:20]:
            print(f"   - {p}")
        raise SystemExit(1)
    print("  安全门禁通过：无 .env / 无 .db / 无 .venv / 无 secrets / 无已知泄露 token")


def env_example_gate() -> None:
    """门禁：.env.example 必须与源码实际读取的配置键一致，否则阻断推送。

    设计意图（2026-10-11）：R7–R11 每轮都会新增 SEG_*/ZONE_* 等配置键，
    若只改 config.py 忘跑 gen_env_example.py，.env.example 就会漏键 ⇒
    目标机 cp .env.example .env 后新开关永远不生效（且不易排查）。
    本门禁在推送前调用 `gen_env_example.py --check`，发现漂移即中止，
    强制先 `python scripts/gen_env_example.py` 重新生成。
    """
    script = os.path.join(ROOT, "scripts", "gen_env_example.py")
    if not os.path.exists(script):
        print("  [skip] scripts/gen_env_example.py 不存在，跳过 .env.example 一致性校验")
        return
    rc, out = _run([sys.executable, script, "--check"], cwd=ROOT)
    if out.strip():
        print(out.strip())
    if rc != 0:
        print("\n⛔ .env.example 与源码配置键不一致，已中止（未推送）。")
        print("   请先跑：python scripts/gen_env_example.py  （重新生成 .env.example 后再备份）")
        raise SystemExit(1)
    print("  .env.example 一致性通过：键集合与源码实际读取的键一致")


def main() -> int:
    ap = argparse.ArgumentParser(description="项目快照 → GitHub（不带历史）")
    ap.add_argument("repo", help="owner/name 或完整 git URL")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--message", default="chore: 项目快照备份（不含 git 历史）")
    ap.add_argument("--yes", action="store_true", help="非交互（用 GITHUB_TOKEN 环境变量）")
    ap.add_argument("--force", action="store_true",
                    help="强制推送（覆盖远端）。远端只有旧快照时用它，例如仓库里已推过一版")
    ap.add_argument("--proxy", default="", metavar="URL",
                    help="显式给 git 指定代理（如 http://127.0.0.1:7897）。"
                         "⚠️ git 不读 HTTP_PROXY 环境变量，国内直连必 502，需在此显式传")
    args = ap.parse_args()

    repo = args.repo
    if "://" not in repo and not repo.endswith(".git"):
        repo = f"https://github.com/{repo}.git"
    if not repo.endswith(".git"):
        repo += ".git"

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    push_url = repo
    if token and repo.startswith("https://"):
        # https://<token>@github.com/owner/repo.git
        push_url = repo.replace("https://", f"https://{token}@", 1)
        print("  使用 GITHUB_TOKEN 认证")

    work = tempfile.mkdtemp(prefix="gh_backup_")
    snap = os.path.join(work, "snap")
    print(f"\n[1/4] 生成快照 → {snap}")
    n = build_snapshot(snap)
    print(f"  文件数 {n}")

    print("[2/4] 安全校验 + .env.example 一致性")
    env_example_gate()
    security_gate(snap)

    print("[3/4] 初始化新仓库（仅 1 个提交，不含历史）")
    for cmd in (["git", "init", "-b", args.branch],
                ["git", "add", "-A"],
                ["git", "-c", "user.name=backup", "-c", "user.email=backup@local",
                 "commit", "-m", args.message]):
        rc, out = _run(cmd, cwd=snap)
        if rc != 0:
            print(out)
            raise SystemExit(f"失败：{' '.join(cmd)}")

    print(f"[4/4] 推送 → {repo}" + ("（强制）" if args.force else ""))
    push_cmd = ["git", "-c", "credential.helper="]
    if args.proxy:
        # git **不读** HTTP_PROXY/HTTPS_PROXY 环境变量，必须显式配置，否则国内直连 502
        push_cmd += ["-c", f"http.proxy={args.proxy}", "-c", f"https.proxy={args.proxy}"]
    push_cmd += ["push", "-u"]
    if args.force:
        push_cmd.append("--force")
    push_cmd += [push_url, args.branch]
    rc, out = _run(push_cmd, cwd=snap)
    # 脱敏：输出里可能带回显的 token
    safe_out = out
    if token:
        safe_out = safe_out.replace(token, "***")
    print(safe_out)
    if rc != 0:
        print("\n推送失败。常见原因：")
        print("  1) 仓库尚未创建 —— 先在 GitHub 网页建一个**私有**仓库（不要勾选初始化）")
        print("  2) 认证失败 —— 设 GITHUB_TOKEN 环境变量（需 repo 权限），或跑本脚本后交互输入")
        print("  3) 仓库非空且含初始提交 —— 换空仓库，或先删掉远端 README")
        return rc

    print(f"\n✅ 已推送 {n} 个文件到 {repo}（分支 {args.branch}）")
    print("⚠️ 提醒：旧 Telegram Bot Token 曾明文出现在历史与本机多处，建议到 BotFather 执行 /revoke 重发。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
