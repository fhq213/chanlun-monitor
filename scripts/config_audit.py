#!/usr/bin/env python3
"""配置审计：`.env` / `.env.example` / 项目源码实际读取键 三方对照（验收整改 2026-11-13）。

背景
----
项目 `.env` 与 `.env.example` 长期手工维护，出现三类漂移：

1. **重复键**：同一键在 `.env` 里写了两遍（python-dotenv 语义是「后者生效」，
   改动时极易只改到一行）；
2. **孤儿键（死键）**：`.env` 里有、但项目代码从不读取的键（历史遗留开关）；
3. **示例漂移**：`.env.example` 落后于源码实际读取的键集合。

本脚本只做**静态文本分析**（不 import 项目业务模块，不触发 `.env` 加载副作用），
默认只读；清理/补齐需显式加 `--fix-env` / `--sync-example`。

与 `scripts/gen_env_example.py` 的分工
-------------------------------------
- `gen_env_example.py`：从源码生成/校验 `.env.example`（**唯一生成器**）；
- 本脚本：审计**真实 `.env`** 的重复/死键，并调用生成器补齐示例；
  两边的「代码读取键」口径共用 `gen_env_example.extract_all_keys()`，避免两套正则漂移。

用法
----
    python scripts/config_audit.py                     # 打印审计报告
    python scripts/config_audit.py --report out.txt    # 同时写报告文件
    python scripts/config_audit.py --check             # 有重复键/死键 → 退出码 1
    python scripts/config_audit.py --fix-env           # 清理 .env：去重复键、删死键
    python scripts/config_audit.py --sync-example      # 重生成 .env.example（补齐缺失键）
    python scripts/config_audit.py --fix-env --sync-example --report out.txt

安全约定
--------
- `--fix-env` 前把 `.env` 原样备份为 `.env.bak-configaudit-<ts>`（保留 0600 权限）；
- **绝不改有效值**：重复键按「后者生效」的 python-dotenv 语义保留最后一行；
  删除的只有「项目代码完全不读取」的键；
- 报告只输出键名与行号，**不输出任何键值**（`.env` 里可能有 Token/Webhook）。
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import re
import shutil
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = PROJECT_ROOT / ".env"
EXAMPLE_PATH = PROJECT_ROOT / ".env.example"
CONFIG_PATH = PROJECT_ROOT / "config.py"
GEN_EXAMPLE_PATH = PROJECT_ROOT / "scripts" / "gen_env_example.py"

_KEY_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
# config.py 里「全大写标识符」形态的默认值（多半是模块常量，不能照抄进 .env）
_CONST_LIKE = re.compile(r"_?[A-Z][A-Z0-9_]*")

# 回退扫描器（gen_env_example 不可用时使用）：整文件匹配、允许换行续写
_FALLBACK_PATTERNS = (
    re.compile(r"""os\.getenv\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""),
    re.compile(r"""os\.environ\.get\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""),
    re.compile(r"""os\.environ\[\s*["']([A-Za-z_][A-Za-z0-9_]*)["']\s*\]"""),
    re.compile(r"""\b_(?:get|env)(?:_[a-z]+)*\(\s*["']([A-Z][A-Z0-9_]*)["']"""),
)
_FALLBACK_SKIP_DIRS = {
    ".venv", "venv", "__pycache__", "data", "logs", "runtime", "node_modules",
    ".git", ".pytest_cache", "build", "dist", ".mypy_cache", ".ruff_cache",
    "tests", "docs", "frontend", "frontend-mobile",
}


# ---------------------------------------------------------------- 解析
def parse_env(path: Path) -> tuple[list[tuple[int, str]], dict[str, list[int]]]:
    """解析 dotenv 文件 → 有序 (行号, 键) 列表 + 键 → 出现行号列表。

    只认行首 `KEY=` 形式（与 python-dotenv 的 dotenv_values 行为一致，
    行内注释不影响键名解析）。
    """
    order: list[tuple[int, str]] = []
    occurrences: dict[str, list[int]] = {}
    if not path.exists():
        return order, occurrences
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = _KEY_LINE.match(raw)
        if not m:
            continue
        key = m.group(1)
        order.append((lineno, key))
        occurrences.setdefault(key, []).append(lineno)
    return order, occurrences


def _load_gen_example():
    """以文件路径加载 scripts/gen_env_example.py（不执行其 main）。"""
    if not GEN_EXAMPLE_PATH.exists():
        return None
    try:
        spec = importlib.util.spec_from_file_location(
            "_chanlun_gen_env_example", GEN_EXAMPLE_PATH)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:  # noqa: BLE001 —— 生成器坏了也不能让审计脚本崩
        return None


def _fallback_code_keys() -> dict[str, list[str]]:
    """回退扫描：整文件正则（允许跨行）+ 跳过注释行。"""
    refs: dict[str, list[str]] = {}
    for py in sorted(PROJECT_ROOT.rglob("*.py")):
        if any(part in _FALLBACK_SKIP_DIRS for part in py.relative_to(PROJECT_ROOT).parts):
            continue
        if py == Path(__file__).resolve():
            continue
        try:
            text = py.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = py.relative_to(PROJECT_ROOT).as_posix()
        for pat in _FALLBACK_PATTERNS:
            for m in pat.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                line_text = text.splitlines()[line - 1] if line - 1 < len(
                    text.splitlines()) else ""
                if line_text.lstrip().startswith("#"):
                    continue
                refs.setdefault(m.group(1), []).append(f"{rel}:{line}")
    return refs


def scan_code_keys() -> tuple[dict[str, list[str]], str]:
    """项目源码读取的环境变量键 → (key → 引用位置, 口径来源)。

    口径来源 = "gen_env_example"（与 .env.example 生成器共用，权威）
    或 "fallback"（生成器不可用时的内置扫描）。
    """
    mod = _load_gen_example()
    if mod is not None and hasattr(mod, "extract_all_keys"):
        try:
            keys = mod.extract_all_keys(str(PROJECT_ROOT))
            refs: dict[str, list[str]] = {k: ["(gen_env_example)"] for k, _ in keys}
            return refs, "gen_env_example"
        except Exception:  # noqa: BLE001
            pass
    return _fallback_code_keys(), "fallback"


def scan_source_defaults() -> dict[str, str]:
    """`键 → 默认值字面量`（供报告说明；示例生成由 gen_env_example 负责）。"""
    mod = _load_gen_example()
    if mod is None or not hasattr(mod, "extract_all_keys"):
        return {}
    try:
        keys = mod.extract_all_keys(str(PROJECT_ROOT))
        if hasattr(mod, "resolve_const_defaults") and CONFIG_PATH.exists():
            keys = mod.resolve_const_defaults(
                keys, CONFIG_PATH.read_text(encoding="utf-8", errors="replace"))
        return {k: v for k, v in keys if v}
    except Exception:  # noqa: BLE001
        return {}


# ---------------------------------------------------------------- 审计
class AuditResult:
    """一次配置审计的完整结果（纯数据，便于 --json / --report 输出）。"""

    def __init__(
        self,
        env_order: list[tuple[int, str]],
        env_occ: dict[str, list[int]],
        example_order: list[tuple[int, str]],
        example_occ: dict[str, list[int]],
        code_refs: dict[str, list[str]],
        code_source: str,
        defaults: dict[str, str],
    ) -> None:
        self.env_keys = [k for _, k in env_order]
        self.example_keys = [k for _, k in example_order]
        self.env_occ = env_occ
        self.example_occ = example_occ
        self.code_refs = code_refs
        self.code_source = code_source
        self.defaults = defaults
        self.env_set = set(self.env_keys)
        self.example_set = set(self.example_keys)
        self.code_set = set(code_refs)

    @property
    def duplicates_env(self) -> dict[str, list[int]]:
        return {k: v for k, v in self.env_occ.items() if len(v) > 1}

    @property
    def duplicates_example(self) -> dict[str, list[int]]:
        return {k: v for k, v in self.example_occ.items() if len(v) > 1}

    @property
    def orphan_keys(self) -> list[str]:
        """`.env` 里有、但项目代码完全不读取的键（按 .env 出现顺序）。"""
        return [k for k in self.env_keys if k not in self.code_set]

    @property
    def only_default_keys(self) -> list[str]:
        """代码读取但 `.env` 未设置 → 仅走默认值（信息性，不是错误）。"""
        return sorted(k for k in self.code_set - self.env_set)

    @property
    def missing_in_example(self) -> list[str]:
        """`.env` 在用、但 `.env.example` 未收录的键（去重，按首次出现顺序）。"""
        return list(dict.fromkeys(
            k for k in self.env_keys
            if k in self.code_set and k not in self.example_set))

    @property
    def example_not_in_env(self) -> list[str]:
        """`.env.example` 有、`.env` 没有的键（示例留白，信息性）。"""
        return [k for k in self.example_keys if k not in self.env_set]

    @property
    def example_stale(self) -> list[str]:
        """`.env.example` 有、但代码从不读取的键（示例过期，应重生成）。"""
        return [k for k in self.example_keys if k not in self.code_set]

    def summary_lines(self) -> list[str]:
        out: list[str] = []
        out.append(f"环境: {PROJECT_ROOT}")
        out.append(
            f"计数: .env {len(self.env_set)} 键/{len(self.env_keys)} 行, "
            f".env.example {len(self.example_set)} 键, "
            f"代码读取 {len(self.code_set)} 键（口径: {self.code_source}）"
        )
        out.append("")
        out.append("== 重复键（python-dotenv 语义：最后一行生效）==")
        dup = self.duplicates_env
        out.extend(f"  {k}: 行 {', '.join(map(str, lines))}" for k, lines in dup.items())
        if not dup:
            out.append("  （无）")
        if self.duplicates_example:
            out.append("== .env.example 重复键 ==")
            out.extend(f"  {k}: 行 {', '.join(map(str, lines))}"
                       for k, lines in self.duplicates_example.items())

        out.append("")
        out.append("== 孤儿键（.env 有、代码从不读取；可安全删除）==")
        orphans = self.orphan_keys
        out.extend(f"  {k}" for k in orphans)
        if not orphans:
            out.append("  （无）")

        out.append("")
        out.append("== 缺失键（.env 在用、.env.example 未收录；需补齐示例）==")
        missing = self.missing_in_example
        out.extend(f"  {k}" for k in missing)
        if not missing:
            out.append("  （无）")

        out.append("")
        out.append("== 仅走默认值（代码读取、.env 未设置；信息性）==")
        only_default = self.only_default_keys
        out.extend(f"  {k}" for k in only_default)
        if not only_default:
            out.append("  （无）")

        out.append("")
        out.append("== 示例过期（.env.example 有、代码从不读取；信息性）==")
        stale = self.example_stale
        out.extend(f"  {k}" for k in stale)
        if not stale:
            out.append("  （无）")

        out.append("")
        out.append("== 示例留白（.env.example 有、.env 未设置；信息性）==")
        gap = self.example_not_in_env
        out.extend(f"  {k}" for k in gap)
        if not gap:
            out.append("  （无）")
        return out

    def to_dict(self) -> dict:
        return {
            "code_key_source": self.code_source,
            "duplicates_env": self.duplicates_env,
            "duplicates_example": self.duplicates_example,
            "orphan_keys": self.orphan_keys,
            "missing_in_example": self.missing_in_example,
            "only_default_keys": self.only_default_keys,
            "example_stale": self.example_stale,
            "example_not_in_env": self.example_not_in_env,
            "counts": {
                "env_keys": len(self.env_set),
                "env_lines": len(self.env_keys),
                "example_keys": len(self.example_set),
                "code_keys": len(self.code_set),
            },
        }


def build_audit() -> AuditResult:
    env_order, env_occ = parse_env(ENV_PATH)
    example_order, example_occ = parse_env(EXAMPLE_PATH)
    code_refs, code_source = scan_code_keys()
    return AuditResult(
        env_order=env_order,
        env_occ=env_occ,
        example_order=example_order,
        example_occ=example_occ,
        code_refs=code_refs,
        code_source=code_source,
        defaults=scan_source_defaults(),
    )


# ---------------------------------------------------------------- 修复
def _backup_env() -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = ENV_PATH.with_name(f"{ENV_PATH.name}.bak-configaudit-{stamp}")
    shutil.copy2(ENV_PATH, backup)
    return backup


def fix_env(audit: AuditResult) -> list[str]:
    """清理 `.env`：重复键只留最后一行；删除孤儿键。返回变更说明（只含键名）。

    ⚠️ python-dotenv 对重复键是「最后一行生效」，故保留最后一行 = **有效值不变**。
    """
    duplicates = audit.duplicates_env
    orphans = set(audit.orphan_keys)
    drop_lines: dict[int, str] = {}
    for key, lineno_list in duplicates.items():
        if key in orphans:
            continue                      # 整键删除，交给下面的死键逻辑
        last = lineno_list[-1]
        for lineno in lineno_list[:-1]:
            drop_lines[lineno] = f"删除重复键 {key}（保留末行 {last}，有效值不变）"

    lines = ENV_PATH.read_text(encoding="utf-8").splitlines(keepends=True)
    out: list[str] = []
    for lineno, raw in enumerate(lines, 1):
        m = _KEY_LINE.match(raw)
        key = m.group(1) if m else None
        if key is not None and key in orphans:
            drop_lines[lineno] = f"删除孤儿键 {key}（代码从不读取）"
            continue
        if lineno in drop_lines:
            continue
        out.append(raw)

    changes = list(dict.fromkeys(drop_lines.values()))
    if drop_lines:
        backup = _backup_env()
        ENV_PATH.write_text("".join(out), encoding="utf-8")
        with contextlib.suppress(OSError):
            ENV_PATH.chmod(0o600)
        changes.insert(0, f"已备份原文件: {backup.name}")
    return changes


def _code_keys_in_order() -> list[tuple[str, str]]:
    """源码读取键（按 gen_env_example 出现顺序）→ [(key, default_repr), ...]。"""
    mod = _load_gen_example()
    if mod is None or not hasattr(mod, "extract_all_keys"):
        return []
    keys = mod.extract_all_keys(str(PROJECT_ROOT))
    if CONFIG_PATH.exists() and hasattr(mod, "resolve_const_defaults"):
        keys = mod.resolve_const_defaults(
            keys, CONFIG_PATH.read_text(encoding="utf-8", errors="replace"))
    return keys


def sync_example() -> list[str]:
    """**最小 diff** 同步 `.env.example`：删过期键、补缺失键，已有行原样保留。

    与 `gen_env_example.py` 的分工：生成器是从源码整份重建（适合大改），
    本函数只做验收整改要求的「补齐键名」，不重排/不改已有键的值，
    便于 review；两者都完成后 `gen_env_example.py --check` 应通过（按键集合判定）。
    """
    keys = _code_keys_in_order()
    if not keys:
        return ["(.env.example 未同步：gen_env_example.py 不可用)"]
    all_names = {k for k, _ in keys}

    with open(EXAMPLE_PATH, encoding="utf-8", newline="") as f:
        raw = f.read() if EXAMPLE_PATH.exists() else ""
    sep = "\r\n" if "\r\n" in raw else "\n"   # 保留原文件换行风格，避免整文件 diff
    existing_keys = set()
    kept: list[str] = []
    removed: list[str] = []
    for line in raw.splitlines(keepends=True):
        m = _KEY_LINE.match(line)
        if m and m.group(1) not in all_names:
            removed.append(m.group(1))
            continue
        if m:
            existing_keys.add(m.group(1))
        kept.append(line)                 # 逐行保留原始换行，不改已有行

    missing = [(k, d) for k, d in keys if k not in existing_keys]
    if missing:
        if kept and not kept[-1].endswith(("\n", "\r")):
            kept[-1] += sep
        if not kept or kept[-1].strip():
            kept.append(sep)
        kept.extend([
            f"# ----------------------------------------------------------------{sep}",
            f"# 补齐（2026-11-13 scripts/config_audit.py）：以下键由源码实际读取，{sep}",
            f"# 原示例未收录；值取自 config.py 默认值（仅作示例，按需修改/留空）。{sep}",
            f"# ----------------------------------------------------------------{sep}",
        ])
        for key, default in missing:
            # 生成器从 config.py 抓默认值时可能带行尾逗号/换行（多行调用），必须清掉，
            # 否则 dotenv 解析失败（实测 LEVEL_HIERARCHY_JSON / DIV_SCORE_WEIGHTS_JSON）。
            default = " ".join(str(default).split()).rstrip(",").strip()
            # 默认值是「另一个键名」或「未解析的模块常量」→ 不能照抄（部署陷阱）
            const_like = bool(_CONST_LIKE.fullmatch(default)) and default not in {
                "True", "False", "None"}
            if default in all_names:
                kept.append(f"# ↑ 留空即跟随 {default}{sep}")
                kept.append(f"{key}={sep}")
            elif const_like:
                kept.append(f"# ↑ 默认是 config.py 内部常量 {default}，留空即用内置默认{sep}")
                kept.append(f"{key}={sep}")
            else:
                kept.append(f"{key}={default}{sep}")
    if missing or removed:
        with open(EXAMPLE_PATH, "w", encoding="utf-8", newline="") as f:
            f.write("".join(kept))
        details = []
        if removed:
            details.append(f"删除过期键 {len(removed)} 个: {', '.join(removed)}")
        if missing:
            details.append(f"补齐缺失键 {len(missing)} 个")
        return [".env.example 已同步（" + "；".join(details) + "）"]
    return [".env.example 无需变更（键集合已与源码一致）"]


# ---------------------------------------------------------------- CLI
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="审计 .env / .env.example / 源码读取键 的一致性")
    parser.add_argument("--report", metavar="PATH",
                        help="把完整报告写入该文件（默认只打印）")
    parser.add_argument("--json", metavar="PATH",
                        help="把审计结果另存为 JSON（键名/行号，不含值）")
    parser.add_argument("--check", action="store_true",
                        help="存在重复键或孤儿键时退出码 1（供本地门禁使用）")
    parser.add_argument("--fix-env", action="store_true",
                        help="清理 .env：去重复键（留末行）、删孤儿键（先备份）")
    parser.add_argument("--sync-example", action="store_true",
                        help="重生成 .env.example（由 gen_env_example.py 补齐缺失键）")
    args = parser.parse_args(argv)

    if not ENV_PATH.exists():
        print(f"[config_audit] 未找到 {ENV_PATH}", file=sys.stderr)
        return 2

    audit = build_audit()
    changes: list[str] = []
    if args.fix_env:
        changes.extend(fix_env(audit))
        audit = build_audit()             # 清理后重新审计
    if args.sync_example:
        changes.extend(sync_example())
        audit = build_audit()

    lines = audit.summary_lines()
    lines.append("")
    lines.append("== 变更 ==")
    if changes:
        lines.extend(f"  {c}" for c in changes)
    else:
        lines.append("  （未修改任何文件）")

    report = "\n".join(lines) + "\n"
    print(report, end="")
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(report, encoding="utf-8")
        print(f"\n[config_audit] 报告已写入 {args.report}", file=sys.stderr)
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(
            json.dumps(audit.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        print(f"[config_audit] JSON 已写入 {args.json}", file=sys.stderr)

    if args.check and (audit.duplicates_env or audit.orphan_keys):
        print("[config_audit] FAIL：存在重复键或孤儿键", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
