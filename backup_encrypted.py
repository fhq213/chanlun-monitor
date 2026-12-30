#!/usr/bin/env python
# 加密备份脚本：把整个 chanlun-monitor 项目（含 .env 与 data/）打包成 AES-256 加密 7z，
# 输出到 OneDrive 文件夹（自动同步上传）。排除 venv/logs/runtime/OUT/_scratch*/cdp-probe*/.git 等。
# 用法：双击 backup_encrypted.bat，或 `.venv\Scripts\python.exe backup_encrypted.py`
import datetime
import getpass
import os
import sys

try:
    import py7zr
except ImportError:  # 依赖未装：给出明确指引，而不是抛裸 ImportError
    sys.exit('缺少依赖 py7zr（加密备份用）。请先安装：\n'
             '    .venv\\Scripts\\python.exe -m pip install "py7zr>=1.0"\n'
             '（它只被本脚本使用，不属于监控主链路；不需要加密备份可不装）')

ROOT = os.path.dirname(os.path.abspath(__file__))
EXCLUDES_DIRS = {'.venv', 'logs', 'runtime', 'OUT', '.git', '__pycache__', '.workbuddy'}
EXCLUDES_PREFIX = ('_scratch', 'cdp-probe')
EXCLUDE_FILES = {'monitor.lock'}
EXCLUDE_SUFFIX = ('.pyc',)


def collect(root):
    out = []
    for dp, dns, fns in os.walk(root):
        rel = os.path.relpath(dp, root)
        top = '' if rel == '.' else rel.split(os.sep)[0]
        if top in EXCLUDES_DIRS or top.startswith(EXCLUDES_PREFIX):
            dns[:] = []  # 剪枝，不进入
            continue
        for fn in fns:
            if fn in EXCLUDE_FILES or fn.endswith(EXCLUDE_SUFFIX):
                continue
            out.append(os.path.join(dp, fn))
    return out


def onedrive_dir():
    p = os.path.expanduser('~/OneDrive')
    return p if os.path.isdir(p) else r'C:\tmp'


if __name__ == '__main__':
    print('=== chanlun-monitor 加密备份 ===')
    print('提示：请先停止 monitor / panel / chartapi 进程，确保 WAL 已回写（降低不一致风险）。')
    # DB checkpoint（WAL 回写进 monitor.db，降低打包不一致风险）
    # ⚠️ 这里只需"回写"，**不要**调 backup_db()：那会把库复制到另一个文件
    #   （指向自身则被 backup_db 拒绝，见 storage.backup_db 的自检）。
    try:
        sys.path.insert(0, ROOT)
        from storage import checkpoint_wal
        busy, _log, _ckpt = checkpoint_wal('TRUNCATE')
        if busy == 0:
            print('[ok] data/monitor.db WAL checkpoint 完成')
        else:
            print(f'[warn] WAL 未完全回写（busy={busy}），打包的库可能缺最近写入；'
                  '建议停掉监控/面板后重跑')
    except Exception as e:
        print(f'[warn] DB checkpoint 跳过（若监控在跑请手动停进程后再打包）：{e}')
    # 优先用环境变量（非交互/自动化），否则回退到交互输入
    pw = os.environ.get('CHANLUN_BACKUP_PW') or getpass.getpass('输入 7z 备份密码（不回显）：')
    if not pw:
        print('密码为空，中止')
        sys.exit(1)
    files = collect(ROOT)
    od = onedrive_dir()
    os.makedirs(od, exist_ok=True)
    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M')
    out = os.path.join(od, f'chanlun-monitor_backup_{stamp}.7z')
    with py7zr.SevenZipFile(out, 'w', password=pw) as z:
        for f in files:
            z.write(f, os.path.relpath(f, ROOT))
    print(f'[ok] 已生成加密包：{out}（{len(files)} 个文件）')
    print('该文件在 OneDrive 目录内会自动同步上传；恢复：用 7z 解压后按迁移方案 §6 建 venv / 装依赖 / 启动。')
