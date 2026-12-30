"""版本 / 修订号 —— 面板右上角徽标与 `CHANGELOG.md` 的**单一来源**。

编号口径（2026-10-05 用户拍板）
--------------------------------
  · 形式：**`R{序号}` + 日期**（例 `R5 · 2026-10-05`）；
  · 锚点＝**2026-10-03**（`CHANGELOG.md` 建立之日），此后**每一次"值得留痕的行为 /
    口径 / 工程改动" = 一号**，逐次递增、不跳号；
  · **2026-10-03 之前**的历史只留 `git log`（近 200 条，多数是 docs/style 细碎提交），
    **不编号** —— 回填那些既无从考证、也会让"值得引用"的语义被淹没。
  · 变更时**必须同步两处**：
      ① 本文件的 `REVISION` / `REVISION_DATE` / `REVISION_TITLE`；
      ② `CHANGELOG.md` 顶部新增**同号**小节。
    `tests/test_version_info.py` 会锁①②一致（漏改即红）。

⚠️ 为什么徽标必须**同时**显示「R 号」与「代码指纹」
--------------------------------------------------
两者**不可互相替代**，各自回答一个不同的问题：

  | 显示项 | 回答的问题 | 维护方式 |
  |---|---|---|
  | `R5` | 这是**哪一批**改动（语义） | 人工维护，改了必须有意义 |
  | `4e9c6c4d` | 进程里跑的**到底是不是这份代码** | 自动（按关键文件 mtime 算，`code_fingerprint`） |

2026-09-28 事故（进程连跑 3 天带旧代码，症状「图上有、推送没有」）防的正是后者：
当时 `R` 号早就变了，但**进程没重启** ⇒ 指纹与磁盘不一致。只看 R 号会以为"已生效"。
"""
from __future__ import annotations

# ---------------------------------------------------------------- 当前修订（改这里 + CHANGELOG）
# ⚠️ 每次"值得留痕"的改动：序号 +1，并同步更新日期与标题（标题与 CHANGELOG 小节标题一致）。
REVISION: int = 128
REVISION_DATE: str = "2026-12-18"
REVISION_TITLE: str = "虚拟段遵守71/81课：转折三笔第三笔未破第一笔结束位置不成新段（待定反转）"

# 编号锚点：`CHANGELOG.md` 建立之日；更早的历史不编号（见模块头注释）。
REVISION_ANCHOR: str = "2026-10-03"


def revision_label() -> str:
    """`R5 · 2026-10-05`。"""
    return f"R{REVISION} · {REVISION_DATE}"


def code_fingerprint_str() -> str:
    """关键文件指纹（12 位）；取不到时返回 `unknown`（面板绝不能因此崩）。"""
    try:
        import code_fingerprint

        return str(code_fingerprint.fingerprint())
    except Exception:  # noqa: BLE001  指纹只是展示项，任何异常都不该影响面板
        return "unknown"


def latest_mtime_str() -> str:
    """关键文件里最晚的修改时刻（本地时间，`YYYY-mm-dd HH:MM:SS`）。"""
    try:
        import time

        import code_fingerprint

        t = code_fingerprint.latest_mtime()
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else "未知"
    except Exception:  # noqa: BLE001
        return "未知"


def badge_text() -> str:
    """面板右上角**单行**徽标：`R5 · 10-05 · 4e9c6c4d`（指纹取前 8 位）。"""
    day = REVISION_DATE[5:] if len(REVISION_DATE) >= 10 else REVISION_DATE
    return f"R{REVISION} · {day} · {code_fingerprint_str()[:8]}"


def tooltip() -> str:
    """徽标悬停提示（完整口径；宏观看得见 R 号、日期、标题与指纹）。"""
    return (f"R{REVISION} · {REVISION_DATE} · {REVISION_TITLE}"
            f"｜代码指纹 {code_fingerprint_str()}"
            f"｜关键文件最晚修改 {latest_mtime_str()}"
            f"｜编号锚点 {REVISION_ANCHOR}（详见 CHANGELOG.md）")
