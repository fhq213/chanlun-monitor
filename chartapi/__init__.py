"""chartapi —— 档2：独立数据/结构服务（复用既有引擎与数据源）。

定位：只读地对前端暴露「Binance K 线 + 缠论结构」的 JSON，供独立前端渲染。
铁律：不改动 chanlun_engine / data_feed / 面板业务逻辑；前端直连本服务，不经 Streamlit 回传。

方案：docs/改造旧系统_档2_实施与交接方案_2026-09-25.md
"""
from __future__ import annotations

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent


def _project_version() -> str:
    """项目版本（`pyproject.toml` 的 `[project].version`，单一来源）。

    优先 `tomllib`（Python 3.11+）；3.10 没装 tomli 时退回正则，再失败用 0.0.0。
    """
    path = _ROOT / "pyproject.toml"
    try:
        import tomllib

        with open(path, "rb") as fh:
            return str(tomllib.load(fh)["project"]["version"])
    except Exception:  # noqa: BLE001  3.10 无 tomllib / 文件异常：走正则兜底
        pass
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
        if match:
            return match.group(1)
    except Exception:  # noqa: BLE001
        pass
    return "0.0.0"


def _revision() -> str:
    """项目修订号（`version_info.REVISION`，如 `r20`）。"""
    try:
        import version_info

        rev = getattr(version_info, "REVISION", None)
        return f"r{rev}" if rev is not None else "r?"
    except Exception:  # noqa: BLE001  指纹/版本只做展示，绝不因此启动失败
        return "r?"


# 验收整改（2026-11-13）：与项目版本统一，如 `1.3.0-r20`。
# 旧值 `0.2.0` 是 chartapi 单模块版本，与项目版本脱节，`/api/health` 会误导排障。
__version__ = f"{_project_version()}-{_revision()}"
