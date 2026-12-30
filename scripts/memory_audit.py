"""记忆事实校验 —— 让长期记忆**不再越用越错**。

## 为什么需要它

`MEMORY.md` 里写满了"事实性指涉"（`xxx.py:123`、常量名、函数名、schema 版本）。
项目推进后这些值会**静默过时**，而记忆是"注入即信"的 —— 过时值比体积危险得多。

**实证**：2026-10-01 一次人工通读就抓出 **3 处**过时值：
  · `SQLite schema v14` → 实为 **v17**
  · 「共窗/共振/已确认＝强确认」→ 已被强度阶梯改造推翻
  · 「下一优先级＝X」→ X 已落地
⇒ 这类错误会**持续发生**，靠人偶尔通读不可靠。

## 校验什么

| 类别 | 判据 | 严重度 |
|---|---|---|
| **schema 版本** | 记忆里 `schema vNN` vs `storage.SCHEMA_VERSION` | 🔴 硬失败 |
| **被引用的文件** | `xxx.py` / `xxx.md` / `docs/...` 是否存在 | 🔴 硬失败 |
| **下沉指针** | `docs/memory/*.md` 是否可达（分层机制的生命线） | 🔴 硬失败 |
| **常量名** | `` `SOME_CONST` `` 是否在代码里定义 | ⚠️ 提示 |
| **函数名** | `` `some_func()` `` 是否在代码里定义 | ⚠️ 提示 |
| **行号** | `` `xxx.py:123` `` 是否还在文件行数内 | ⚠️ 提示 |

**为什么常量/函数是"提示"而非"失败"**：它们可能来自第三方库、字符串、或动态生成 ——
误报会让脚本失去可信度。硬失败只留给**确定性高**的三类。

## 用法

```bash
python scripts/memory_audit.py            # 人类可读报告
python scripts/memory_audit.py --quiet    # 只输出问题；有硬失败则退出码 1（可挂 CI/pytest）
```

> 建议：**改完代码涉及迁移/开关/模块重命名后，跑一次**。
"""
from __future__ import annotations

import argparse
import contextlib
import os
import re
import sys
from dataclasses import dataclass, field

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_WS = os.path.dirname(_ROOT)          # 工作区（记忆在 <ws>/.workbuddy/memory/）

# 记忆文件候选（工作区优先；项目内也保留，历史会话用过）
_MEM_CANDIDATES = [
    os.path.join(_WS, ".workbuddy", "memory", "MEMORY.md"),
    os.path.join(_ROOT, ".workbuddy", "memory", "MEMORY.md"),
]
_DOWN_DIR = os.path.join(_ROOT, "docs", "memory")


def _read_text(path: str, **kw) -> str:
    """用 with 打开读文本（SIM115：裸 open() 不保证关闭文件句柄）。"""
    with open(path, **kw) as f:
        return f.read()


_SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules", ".pytest_cache",
              "backtest_cache", "backtest", "logs", "OUT", "data"}

# 模板/占位型文件名：不应按"文件是否存在"校验
_TEMPLATE_NAMES = {"MEMORY.md", "README.md", "YYYY-MM-DD.md", "AGENTS.md"}

# 示意性路径的"词干"（`xxx.py:123`、`foo.md` 这类**行文示例**，不是真实引用）。
# 教学型说明里必然出现占位符（本目录 README 就有），不排除会造成误报 ——
# 而误报会直接毁掉脚本可信度 ⇒ 与 _TEMPLATE_NAMES 同理，一律跳过。
_PLACEHOLDER_STEMS = {"xxx", "xx", "x", "foo", "bar", "baz", "qux",
                      "example", "sample", "placeholder", "tmp", "temp"}

# 函数名校验只认真 snake_case；内置与 JS 驼峰一律跳过（否则误报淹没有用信号）
_BUILTINS = {"str", "int", "float", "bool", "dict", "list", "set", "len", "print",
             "open", "range", "sorted", "sum", "max", "min", "abs", "type"}


def _walk_all():
    """产出 (绝对路径, 相对 _ROOT 的 POSIX 路径)，跳过噪音目录。"""
    for dirpath, dirnames, filenames in os.walk(_ROOT):
        dirnames[:] = [d for d in dirnames
                       if d not in _SKIP_DIRS and not d.startswith(".")]
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            yield p, os.path.relpath(p, _ROOT).replace("\\", "/")


def _build_index() -> tuple[set[str], set[str], dict[str, int], dict[str, str]]:
    """返回 (常量集, 函数集, {相对路径: 行数}, {basename: 相对路径})。

    为什么建 basename 索引：记忆里大量用**裸文件名**（如 `S11_分批减仓与重入_…md`），
    它们在 `docs/02-审查与审计/` 之类的子目录下。只查项目根会产生**大量误报**，
    而误报会直接毁掉脚本的可信度。
    """
    consts: set[str] = set()
    funcs: set[str] = set()
    lines: dict[str, int] = {}
    by_name: dict[str, str] = {}
    for path, rel in _walk_all():
        by_name.setdefault(os.path.basename(path), rel)
        if not path.endswith(".py"):
            continue
        try:
            text = _read_text(path, encoding="utf-8", errors="ignore")
        except OSError:
            continue
        lines[rel] = text.count("\n") + 1
        consts.update(re.findall(r"^\s*([A-Z][A-Z0-9_]{2,})\s*[:=]", text, re.M))
        funcs.update(re.findall(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(", text, re.M))
    # 记忆自身所在目录（`09-29.md` 这类日志引用）
    for base in (_WS,):
        mem = os.path.join(base, ".workbuddy", "memory")
        if os.path.isdir(mem):
            for fn in os.listdir(mem):
                by_name.setdefault(fn, os.path.join(".workbuddy", "memory", fn))
    return consts, funcs, lines, by_name


def _is_placeholder(tok: str) -> bool:
    """是否为**示意性路径**（`xxx.py:123`、`foo.md`）。

    判定用"词干 + 扩展名前的基础名"，避免把真实文件误判；
    另外把 `xxx*` / `your_*` / `some_*` 前缀也算占位（常见于文档示例）。
    """
    base = os.path.basename(tok.split(":")[0])
    stem = base.rsplit(".", 1)[0].lower().strip("_")
    if not stem:
        return False
    return (stem in _PLACEHOLDER_STEMS
            or stem.startswith(("xxx", "your_", "some_", "example")))


def _ref_exists(tok: str, by_name: dict[str, str]) -> bool:
    """文件引用是否存在（相对根 / 裸文件名 / 工作区 三级回退）。"""
    if os.path.exists(os.path.join(_ROOT, tok)) or os.path.exists(os.path.join(_WS, tok)):
        return True
    base = os.path.basename(tok)
    if base in _TEMPLATE_NAMES:
        return True
    if tok in by_name or base in by_name:
        return True
    # 目录式引用（docs/memory/ 这种，无扩展名）
    for cand in (os.path.join(_ROOT, tok), os.path.join(_WS, tok)):
        if os.path.isdir(cand):
            return True
    return False



def _collect_docs() -> list[str]:
    if not os.path.isdir(_DOWN_DIR):
        return []
    return [os.path.join(_DOWN_DIR, f) for f in sorted(os.listdir(_DOWN_DIR))
            if f.endswith(".md")]


def _load_texts(include_legacy: bool = False) -> list[tuple[str, str]]:
    """默认只校验**主记忆**（工作区那份）+ 下沉文档。

    ⚠️ 项目内 `.workbuddy/memory/MEMORY.md` 是**历史遗留**（2026-09-26 起停更、
    31KB 远超红线），它的引用**大量失效**。默认扫它会把真问题淹掉 ⇒ 需显式开启。
    """
    out: list[tuple[str, str]] = []
    ws_mem = _MEM_CANDIDATES[0]
    if os.path.exists(ws_mem):
        out.append((ws_mem, _read_text(ws_mem, encoding="utf-8")))
    else:
        for p in _MEM_CANDIDATES:
            if os.path.exists(p):
                out.append((p, _read_text(p, encoding="utf-8")))
                break
    if include_legacy:
        for p in _MEM_CANDIDATES:
            if os.path.exists(p) and all(os.path.abspath(p) != os.path.abspath(s)
                                         for s, _t in out):
                out.append((p, _read_text(p, encoding="utf-8")))
    for p in _collect_docs():
        out.append((p, _read_text(p, encoding="utf-8")))
    return out


@dataclass
class AuditResult:
    """校验结果。

    **为什么要有这个结构**：CLI（`main`）与 pytest（`tests/test_memory_facts.py`）
    必须用**同一份判据**。若测试里再实现一遍"什么算硬失败"，两边迟早漂移
    ——那正是本脚本要防的那类问题（事实与断言不同步）。
    """
    n_files: int = 0
    total_bytes: int = 0
    n_tokens: int = 0
    files: list = field(default_factory=list)  # 已扫描的相对路径（供 CLI 打印）
    hard: list = field(default_factory=list)   # [(类型, 位置, 问题)]
    soft: list = field(default_factory=list)
    skipped_reason: str = ""

    @property
    def ok(self) -> bool:
        return not self.hard


def audit(include_legacy: bool = False) -> AuditResult:
    """执行一次事实校验（**无副作用，可被测试直接调用**）。"""
    res = AuditResult()
    texts = _load_texts(include_legacy=include_legacy)
    if not texts:
        res.skipped_reason = "找不到任何记忆文件（MEMORY.md / docs/memory/*.md）"
        return res
    res.n_files = len(texts)
    res.total_bytes = sum(len(t.encode("utf-8")) for _s, t in texts)
    res.files = [os.path.relpath(src, _WS).replace("\\", "/") for src, _t in texts]

    consts, funcs, py_lines, by_name = _build_index()
    hard = res.hard
    soft = res.soft
    n_tok = 0

    schema_mem: set[str] = set()
    for src, text in texts:
        name = os.path.relpath(src, _WS).replace("\\", "/")

        # ---- ① schema 版本 ----
        for m in re.findall(r"schema\s*\*{0,2}v(\d+)", text):
            schema_mem.add(m)

        # ---- ② 反引号内的 token ----
        for tok in re.findall(r"`([^`\n]{2,80})`", text):
            n_tok += 1
            t = tok.strip()

            # 行号引用：xxx.py:123
            m2 = re.fullmatch(r"([\w./\-]+\.py):(\d+)(?:-(\d+))?", t)
            if m2:
                rel, ln = m2.group(1), int(m2.group(2))
                if _is_placeholder(rel):
                    continue
                key = next((k for k in py_lines if k.endswith(rel)), None)
                if key is None:
                    hard.append(("行号引用", f"{name}: `{t}`", f"文件 {rel} 不存在"))
                elif ln > py_lines[key]:
                    hard.append(("行号引用", f"{name}: `{t}`",
                                 f"行号 {ln} 超出 {key} 的实际行数 {py_lines[key]}"))
                continue

            # 文件引用：xxx.py / xxx.md / docs/...
            if re.fullmatch(r"[\w./\-]+\.(py|md|json|csv)", t):
                if _is_placeholder(t):
                    continue
                if not _ref_exists(t, by_name):
                    hard.append(("文件引用", f"{name}: `{t}`", "文件不存在"))
                continue

            # 常量：全大写 SNAKE（排除标的代码如 SOXLUSDT —— 那是数据，不是常量）
            if re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", t):
                if not t.endswith(("USDT", "USDC", "BUSD")) and t not in consts:
                    soft.append(("常量名", f"{name}: `{t}`", "代码里未找到定义（可能已改名/来自三方）"))
                continue

            # 函数：只看 snake_case（排除 JS 驼峰如 mergedSignals 与内置函数）
            m3 = re.fullmatch(r"([a-z_][a-z0-9_]*)\(\)", t)
            if m3 and m3.group(1) not in funcs and m3.group(1) not in _BUILTINS:
                soft.append(("函数名", f"{name}: `{t}`", "代码里未找到定义（可能已改名/来自三方）"))

    # ---- ③ schema 版本比对 ----
    try:
        sys.path.insert(0, _ROOT)
        import storage  # noqa: PLC0415

        real = str(storage.SCHEMA_VERSION)
        if schema_mem and real not in schema_mem:
            hard.append(("schema 版本", f"记忆写 v{sorted(schema_mem)}",
                         f"实际为 v{real}（storage.SCHEMA_VERSION）"))
    except Exception as exc:  # noqa: BLE001
        soft.append(("schema 版本", "—", f"无法导入 storage 取实际值：{exc}"))

    res.n_tokens = n_tok
    return res


def _print_report(res: AuditResult, quiet: bool) -> None:
    """人类可读报告（与校验逻辑分离 ⇒ 测试只调 `audit()`，不依赖 stdout）。"""
    hard, soft = res.hard, res.soft
    if not quiet:
        print("# 记忆事实校验\n")
        print(f"- 扫描文件：**{res.n_files}** 个（合计 {res.total_bytes} 字节）")
        for rel in res.files:
            print(f"  - `{rel}`")
        print(f"- 抽取反引号 token：**{res.n_tokens}** 个")
        print(f"- 🔴 硬失败：**{len(hard)}** · ⚠️ 提示：**{len(soft)}**")
        print()

    if hard:
        print("## 🔴 硬失败（必须改）\n")
        print("| 类型 | 位置 | 问题 |")
        print("|---|---|---|")
        for k, loc, why in hard:
            print(f"| {k} | {loc} | {why} |")
        print()
    if soft and not quiet:
        print("## ⚠️ 提示（核对后决定）\n")
        print("| 类型 | 位置 | 说明 |")
        print("|---|---|---|")
        for k, loc, why in soft[:40]:
            print(f"| {k} | {loc} | {why} |")
        if len(soft) > 40:
            print(f"\n_余 {len(soft) - 40} 条略_")
        print()
    if not hard and not soft:
        print("✅ 全部通过：无过时引用。")
    elif not hard:
        print("✅ 无硬失败；提示项请人工核对（多为三方库/字符串，非真错）。")


def main() -> int:
    # Windows 控制台默认 GBK 码页，报告里的 ✅/🔴/⚠️/❌ 会触发 UnicodeEncodeError 直接崩掉
    # 进程（CI/pytest 的「CLI 退出码==audit().ok」契约用例正是栽在这）。强制 stdout/stderr
    # 走 UTF-8、无法编码字符降级替换，保证退出码只反映校验结果、不受控制台码页影响。
    for _stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):   # 老版本/被重定向无 reconfigure 时静默跳过
            _stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--include-legacy", action="store_true",
                    help="一并校验项目内的历史遗留 MEMORY.md（默认跳过，噪音大）")
    args = ap.parse_args()

    res = audit(include_legacy=args.include_legacy)
    if not res.n_files:
        print(f"❌ {res.skipped_reason}")
        return 1
    _print_report(res, quiet=args.quiet)
    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
