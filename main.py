"""主程序入口。

两种运行模式：
  1. 实时模式   python main.py          —— WebSocket 订阅，K线收盘即检测并推送
  2. 回放自检   python main.py --scan   —— 用历史K线逐根回放，验证引擎能否检出背驰
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import config
import env_clock
from logger import get_logger, setup_logging

setup_logging(config.LOG_DIR, config.LOG_LEVEL)
logger = get_logger("main")

# 进程启动时刻：用于「启动静默期」抑制重启/模式切换时大量暂定信号同时推送。
_PROCESS_START_TS = time.time()


def _in_startup_quiet() -> bool:
    q = int(getattr(config, "ALERT_STARTUP_QUIET_SECONDS", 0) or 0)
    return q > 0 and (time.time() - _PROCESS_START_TS) < q


# ---------------------------------------------------------------- 启动并行化（task-11）
# 2026-11-13 验收：7 组合冷启动实测 6m19s（19:46:13→19:52:32）。根因是**串行**初始化：
# 每个组合 init_engine + backfill 各走一次 REST，OKX 当前 15s connect timeout × 3 retries
# 叠加重试退避，单个组合就要 60–100s（多源换源成功后才继续）。
# 这里改成：
#   1) 组合初始化并发（默认 4 workers）；
#   2) 启动期 REST 超时/重试调小（默认 5s × 1 次）→ 主源故障时**快速进入多源换源**，
#      而不是在 OKX 上耗 45s；单组合硬超时 25s，超时组合跳过、由 monitor_sync_loop 稍后重试；
#   3) 启动阶段打点（阶段耗时 + 总耗时），下次重启即可从 monitor.log 直接核对目标 <90s。
# 全部可用环境变量覆盖（不改 config.py，避免与动 config 的队友冲突）。
def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        raw = int(str(os.environ.get(name, "")).strip() or default)
    except ValueError:
        raw = default
    return max(lo, min(hi, raw))


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        raw = float(str(os.environ.get(name, "")).strip() or default)
    except ValueError:
        raw = default
    return max(lo, min(hi, raw))


STARTUP_INIT_WORKERS: int = _env_int("CHANLUN_STARTUP_INIT_WORKERS", 4, 1, 8)
# 单组合启动期硬超时（秒）：超时记 WARNING、登记 _init_fail 由热加载线程重试。
STARTUP_INIT_TIMEOUT: float = _env_float("CHANLUN_STARTUP_INIT_TIMEOUT", 25.0, 5.0, 120.0)
# 启动期 REST 单次超时 / 重试次数：**比运行时默认（15s×3）小**，主源故障时快速换源。
STARTUP_REST_TIMEOUT: int = _env_int("CHANLUN_STARTUP_REST_TIMEOUT", 5, 2, 30)
STARTUP_REST_RETRIES: int = _env_int("CHANLUN_STARTUP_REST_RETRIES", 1, 1, 5)

import bi_seg_sync  # noqa: E402  # 笔段共振判定（实时/面板回放/chartapi 三处共用的单一真相源）
import code_fingerprint  # noqa: E402  # 代码指纹：检测「改了代码但进程没重启」（2026-09-28）
import dedup_state  # noqa: E402  # 去重状态跨重启持久化（2026-10-02 M-3）
import metrics  # noqa: E402
import segment_points  # noqa: E402  # 点作废判据的单一来源（纯函数模块）
import storage  # noqa: E402
from alert import TelegramAlert, push_notice_sync  # noqa: E402
from chanlun_engine import (
    LEVEL_SEG_BUY,  # noqa: E402
    LEVEL_SEG_SELL,  # noqa: E402
    SEG_BOT,  # noqa: E402
    SEG_TOP,  # noqa: E402
    SEG_WIN_BOT,  # noqa: E402
    SEG_WIN_TOP,  # noqa: E402
    SIGNAL_ALERT_COL,  # noqa: E402
    SIGNAL_TYPE_CN,
    ChanlunEngine,
)
from data_feed import (  # noqa: E402
    DataFeedError,
    PermanentFeedError,
    build_data_feed,
    convert_to_raw_bars,
    drop_unclosed,
    fetch_klines,
    kline_msg_to_raw_bar,
)
from engine_factory import build_engine  # noqa: E402
from error_handling import FAILURES, safe_call  # noqa: E402
from intervals import interval_seconds  # noqa: E402
from notifier import send_webhook  # noqa: E402


@dataclass
class MonitorContext:
    """单个监控标的的完整上下文。

    原 P1-3：此前 `MONITORED_SYMBOLS` / `engines` 字典看似支持多标的，
    但回调里用的是**全局** config.INTERVAL，冷却状态也是全局 dict——
    加第二个不同周期的标的必然串味。现把 symbol/interval/engine/告警状态
    打包在一起，回调按 symbol 取 ctx，不再引用全局周期。
    """
    symbol: str
    interval: str
    engine: ChanlunEngine | None = None
    last_alert_time: dict[str, float] = field(default_factory=dict)   # div_type -> ts
    last_alerted_bi: dict[str, object] = field(default_factory=dict)  # div_type -> bi 起点
    # P0-3：跨类型的已推送集合，key = f"{kind}|{bi_key}"。
    # 「底背驰段」与「一买」本质是同一事件（一买复用 check_divergence），
    # 原来的两套去重状态互不相通，会重复推送。
    # ⚠️ 用 dict 而非 set：需要一个**按插入顺序**的容器来做 FIFO 淘汰。
    # 旧实现是 set + `sorted(...)`，排序按**字符串字典序**、与插入时间无关，
    # 于是按 kind 名称系统性偏袒：`seg_bp:`/`sell:` 键被保留、`buy:`/`div:` 键被
    # 优先淘汰 —— 而后者恰是 _FAMILY_TWINS 的孪生对，非对称淘汰会削弱跨链路去重
    # （2026-09-21 代码审查报告 P2）。dict 的 `in` 仍是 O(1)，语义不变。
    emitted: dict[str, None] = field(default_factory=dict)

    # M4（2026-09-10 Review）：缓存最近一次收盘算好的背驰 / 买点 / 卖点结果。
    # 心跳预警链路（_run_alert_checks）原本每个周期对每个标的重算一遍
    # check_buy_point()（它内部还会再调一次 check_divergence），而 K 线收盘时
    # 已经算过一轮。这里按 engine.last_dt 比对：引擎未推进则直接复用，
    # 避免同一根K线被重复计算 2~3 次。
    cached_div: object | None = None
    cached_buy: object | None = None
    cached_sell: object | None = None    # P0-2：卖点与买点同链路缓存
    # 段级买卖点（2026-09-19）：与笔级缓存同款，供心跳链路复用、不重复计算。
    # 引擎侧自身也有 _seg_bp_cache，此处缓存的意义是「同一次收盘的两条链路
    # 拿到同一份结果对象」，与 cached_buy/cached_sell 完全同构。
    cached_seg_buy: object | None = None
    cached_seg_sell: object | None = None
    cached_bar_dt: object | None = None
    cached_scan_done: bool = False       # P0-2：本轮三算是否已执行（None 结果也有效）
    # 当下模式（SEG_TENTATIVE_ENABLED）：按买卖侧记录「已推送但未确认」的暂定段信号
    # {side: {"key","ptype","anchor","price"}}，用于消失补发撤销、确认时升级。
    # ⚠️ 读写须持 self.lock（与 emitted/last_alert_* 同临界区纪律：锁内不做 IO）。
    tentative_live: dict = field(default_factory=dict)
    # 启动时已经存在的暂定信号：只记录、永不作为"暂定"推送（2026-11-09）；
    # key = f"{ptype}|{anchor}"。与 tentative_live 不同：这里不登记槽位、不发撤销；
    # 后续若被确认，确认分支不看此集合，仍会正常推「已确认」。
    startup_tentative_seen: dict[str, None] = field(default_factory=dict)
    # 暂定信号的**累计计数**（2026-09-26 新增，用于评估"触发档位"取值）：
    #   raised    = 登记过多少个暂定点（= 报了但还没确认的"苗头"总数）
    #   retracted = 补发过多少次「已撤销 / 已作废」
    #   confirmed = 多少次暂定转确认（升级为板上钉钉）
    # 撤销率 = retracted / raised —— 这是判断 `SEG_BP_TRIGGER=segment_formed`
    # （段成型即触发、更早但更易撤销）**值不值**的核心指标；此前**完全没有统计**。
    # 随心跳写入 engine_status（累加语义，跨重启累计），面板与 CLI 可直接看。
    tent_stats: dict = field(default_factory=lambda: {
        "raised": 0, "retracted": 0, "confirmed": 0})

    # 段背驰**窗口**的上一次快照（2026-09-22 窗口/点分层）：
    # 背驰段＝持续态（窗口），main 侧按 `revision` 差分识别「开启 / 关闭」迁移。
    # 只落库、不推送（用户拍板：窗口只上图 + 入库，推送只留点的触发/作废）。
    seg_window_rec: dict = field(default_factory=dict)

    # 笔段共振记账（2026-09-29 用户口径）：**最近一次笔级买卖点信号**的侧 / 类型 / 龄。
    # 段级信号处理时按 `BI_SEG_RESONANCE_BARS` 窗口与之比对方向（见 `_bi_seg_relation`）。
    # `last_bi_signal_ago` = 距今多少根K线（0 = 本根）；**只由收盘链路 `_on_bar_close`
    # 每根老化一次** —— 心跳链路只读不老化，否则同一根会被反复计数、窗口失真。
    last_bi_signal_side: str | None = None
    last_bi_signal_type: str | None = None
    last_bi_signal_ago: int | None = None

    # 「点」的已作废锚点名单（2026-09-22 窗口/点分层）：
    # {tent_key: {"px": 锚定价位, "ptype": 信号类型}}。
    # 点锚定在某价位上、宣称「此处是转折点」；价格越过该价位即作废（见
    # `_tent_break_check`）。
    #
    # ⚠️ 2026-09-27 口径 B（用户拍板「买卖点允许反复取消又建立」）：
    #    名单**不再是永久黑名单** —— 它只在「价格仍在越界侧」期间封锁同一锚点的
    #    重新登记（防抖），一旦价格回到锚定侧就由 `_tent_dead_refresh` 解除，
    #    同一条段上的同一个点即可**重新触发、重新推送**。
    #    旧口径（作废即永不复活）会把「活段端点滚动后再回来」的正确信号永久吞掉，
    #    与用户在 B 档下接受的「撤销变多」相冲突。
    # 与 emitted 同款：dict 保插入序，便于必要时做容量约束。
    seg_point_dead: dict[str, dict] = field(default_factory=dict)

    # P1-5（2026-09-17 审计修复）：上面这些去重/冷却容器会被 **WS 回调线程**
    # 与 **心跳线程** 并发读写。旧实现裸访问时，「重建容器」与另一线程的写入
    # 相撞会抛 RuntimeError（Set changed size during iteration）、或静默丢失去重项
    # （表现为同一信号被推两次）。这把锁保护它们。
    # ⚠️ 临界区内**绝不做 IO**（推送 / 入库 / 网络），否则会把心跳线程堵死。
    # ⚠️ 2026-09-21 复核：`tentative_live` 与 `cached_seg_*` / `cached_bar_dt`
    #    此前未持锁（与本节自述的纪律相矛盾），已一并补齐。新增字段前先确认
    #    它是否属于本临界区；属于则必须走 `with ctx.lock` 或原子访问器。
    lock: threading.RLock = field(default_factory=threading.RLock,
                                  repr=False, compare=False)

    # ---- 去重状态的原子访问器（统一走这里，不要再裸访问字典）----
    def alert_age(self, key: str, now: float) -> float:
        """距上次推送该 key 的秒数（从未推送过返回很大的数）。"""
        with self.lock:
            return now - self.last_alert_time.get(key, 0.0)

    def alerted_bi(self, key: str):
        """上次推送该 key 时的笔标识（未推送过返回 None）。"""
        with self.lock:
            return self.last_alerted_bi.get(key)

    def note_alert(self, key: str, bi_key, now: float) -> None:
        """原子记录「已推送」的时间 + 笔标识（两个字典必须一起写，否则
        一边说冷却中、另一边说没推过，判据会自相矛盾）。"""
        with self.lock:
            self.last_alert_time[key] = now
            self.last_alerted_bi[key] = bi_key

    def note_alert_time(self, key: str, now: float) -> None:
        with self.lock:
            self.last_alert_time[key] = now

    def note_alerted_bi(self, key: str, bi_key) -> None:
        with self.lock:
            self.last_alerted_bi[key] = bi_key

    @property
    def name(self) -> str:
        return f"{self.symbol}@{self.interval}"


# 同一事件族：底背驰段≡一买、顶背驰段≡一卖（第一类买卖点直接复用背驰状态机），
# 每对只能推一次。P0-2 由二元组扩展为族表，卖点镜像买点。
_FAMILY_TWINS = {
    "div:bot": "buy:buy1",
    "buy:buy1": "div:bot",
    "div:top": "sell:sell1",
    "sell:sell1": "div:top",
    # 段级（2026-09-19 引入、**2026-09-22 撤销**）：曾把「段一买 ≡ 段底背驰」
    # 「段一卖 ≡ 段顶背驰」当**同一事件**互相抑制推送。窗口/点分层后二者是
    # **不同事件**：段背驰＝窗口（持续态，由力度比定义）、段一买/一卖＝点
    # （锚定价位、由价格越界作废）。两者关系是「窗口门控点」，不是孪生去重——
    # 窗口已经不推送（只上图+入库），也未占用本函数的推送闸门，因此这里
    # **刻意不再登记这对孪生**：保留它会让「点」被一个已经不再推送的窗口抑制。
    #
    # ⚠️ 笔级那一对（div:bot ↔ buy:buy1）**保留**：笔级的「背驰段」是状态机、
    # 一买直接复用同一份裁决对象，仍属同一事件，抑制关系继续成立。
}

# 已推送集合上限（长期运行防膨胀）
_EMIT_CAP = 500


def _emitted_key(kind: str, bi_key) -> str:
    return f"{kind}|{bi_key}"


def _family_conflict(ctx: MonitorContext, kind: str, bi_key) -> bool:
    """同一 bi_key 是否已被同族的孪生信号推送过。"""
    twin = _FAMILY_TWINS.get(kind)
    if twin is None or bi_key is None:
        return False
    # P1-5：与 _mark_emitted 共用 ctx.lock，避免读到重建到一半的集合
    with ctx.lock:
        return _emitted_key(twin, bi_key) in ctx.emitted


def _already_emitted(ctx: MonitorContext, kind: str, bi_key) -> bool:
    """该 (kind, key) 是否已处理过（补全层多点去重使用）。"""
    if bi_key is None:
        return False
    with ctx.lock:
        return _emitted_key(kind, bi_key) in ctx.emitted


def _mark_emitted(ctx: MonitorContext, kind: str, bi_key) -> None:
    if bi_key is None:
        return
    with ctx.lock:
        ctx.emitted[_emitted_key(kind, bi_key)] = None
        # FIFO 淘汰：dict 自 3.7 起保证插入顺序，`next(iter(...))` 即最早插入的键。
        # 旧实现 `set(sorted(...)[-250:])` 按**字典序**淘汰、与插入时间无关，会按
        # kind 名称系统性偏袒（详见 MonitorContext.emitted 的字段说明）。
        # 注：旧注释提到「锁外 sorted() 重建会与另一线程 add 相撞抛
        # RuntimeError: Set changed size during iteration」—— 该竞态已由本锁解决，
        # 换成 dict 后连「遍历中重建」这一模式本身也不存在了。
        while len(ctx.emitted) > _EMIT_CAP:
            ctx.emitted.pop(next(iter(ctx.emitted)))


def _startup_tent_key(ptype, anchor) -> str | None:
    if not ptype or anchor is None:
        return None
    return f"{ptype}|{anchor}"


def _note_startup_tentative(ctx: MonitorContext, ptype, anchor) -> None:
    key = _startup_tent_key(ptype, anchor)
    if key is None:
        return
    with ctx.lock:
        ctx.startup_tentative_seen[key] = None


def _startup_tentative_suppressed(ctx: MonitorContext, ptype, anchor) -> bool:
    key = _startup_tent_key(ptype, anchor)
    if key is None:
        return False
    with ctx.lock:
        return key in ctx.startup_tentative_seen


# ------------------------------------------------- 暂定（当下模式）生命周期原语
# 段底背驰 ≡ 段一买、段顶背驰 ≡ 段一卖（见 _FAMILY_TWINS）——同一事件族的两个 handler
# **必须共用同一个暂定槽位**，否则（2026-09-22 修 P1-3）同时开启暂定推送时同一事件会推
# 两条、且撤销与升级各自为政。故槽位按「族侧」划分（buy=底族 / sell=顶族），槽内键用
# **族规范键**（只含族侧 + 锚定段起点 + 可选价位，不含信号类型名），两个 handler 对同一
# 事件算出的键完全一致。
#
# 槽位条目：{key, tent_key, ptype, anchor, price, src}；src 标记写入者（div / bp），
# 用于「只回收自己拥有的槽位」，避免族内 A 链路误撤 B 链路的暂定。
_TENT_SIDES = ("buy", "sell")
_TENT_SRC_DIV = "div"
_TENT_SRC_BP = "bp"
# ---- 笔级买卖点的暂定槽位（2026-09-29，对齐段系统）----
# 🔴 **必须与段级隔离**：`ctx.tentative_live` 是 `dict[side]`，**一个 side 只有一个条目**；
#    若笔级复用 "buy"/"sell"，`_tent_register` 会**覆盖**段级条目，并把旧条目当
#    "被顶替"去补发撤销 ⇒ 笔级会**误撤段级的暂定点**。
#    `_tent_*` 原语天然支持隔离：它们只回收 `prev["src"] == src` 的槽位。
_TENT_SRC_BI_BP = "bi_bp"
_TENT_SIDES_BI = ("bi_buy", "bi_sell")


def _tent_side_bi(is_buy: bool) -> str:
    """笔级买卖点 → 独立暂定槽位（**不与段级共用**，见 `_TENT_SIDES_BI` 注释）。"""
    return "bi_buy" if is_buy else "bi_sell"


def _tent_side_div(kind: str | None) -> str | None:
    """段背驰类型 → 暂定族侧（seg_bot=底族 buy / seg_top=顶族 sell）。"""
    if kind == SEG_BOT:
        return "buy"
    if kind == SEG_TOP:
        return "sell"
    return None


def _tent_side_point(ptype: str | None) -> str | None:
    """段级买卖点类型 → 暂定族侧（seg_buy*=买族 / seg_sell*=卖族）。"""
    if not ptype:
        return None
    _p = str(ptype)
    if _p.startswith(("seg_buy", "buy")):
        return "buy"
    if _p.startswith(("seg_sell", "sell")):
        return "sell"
    return None


def _tent_key(side: str, anchor, price=None) -> str:
    """暂定槽内的族规范键：族侧 + 锚定段起点（+ 价位）。

    价位参与键的理由同规则②（2026-09-20）：虚线段端点被重新锚定时价位必变，
    那是**另一个**暂定事件，应撤旧推新。
    """
    k = f"{side}:{anchor}"
    return k if price is None else f"{k}:{price}"


def _tent_same_event(prev: dict | None, key: str | None, price) -> bool:
    """新旧暂定是否属于「**同一事件的呈现切换**」（方案 A，2026-10-10 用户报障修复）。

    背景：段顶背驰（seg_top）与段一卖（seg_sell1）是**同一事件**的两条链路
    （窗口门控点关系，见 `_FAMILY_TWINS` 注释），它们共用同一个暂定槽位
    （槽位按族侧 buy/sell 划分），但对同一个锚定段给出的**端点价位不同**
    （实测 BTCUSDT 4h：87220.0 vs 86999.11）⇒ `tent_key` 的价位段不同
    ⇒ 每轮 4h 收盘两条链路互相判「stale」各撤一次、各建一次，形成固定噪音。

    判据（两条**同时**成立才算同一事件）：
      · **锚定段相同**（族规范键 `side:anchor` 相等）—— 结构没有换段；
      · **价位相对差 ≤ `SEG_TENT_REANCHOR_TOL_PCT`** —— 只是族内两条链路的
        端点口径差异，而不是末段真延伸出的新端点。

    ⚠️ 与规则②的边界：槽位**保持首次登记的价位**（本函数不改槽位），
       后续累计漂移一旦超过容差，仍会正常「撤旧推新」——规则②语义完整保留。
    ⚠️ 开关关 / 容差 ≤0 / 价位缺失 ⇒ 一律返回 False（逐字回到旧行为）。
    """
    if not bool(getattr(config, "SEG_TENT_SAME_ANCHOR_MERGE", True)):
        return False
    if not prev or not key or prev.get("key") != key:
        return False
    tol = abs(float(getattr(config, "SEG_TENT_REANCHOR_TOL_PCT", 0.0) or 0.0))
    if tol <= 0.0:
        return False
    try:
        _anchor_px = float(prev.get("price"))
        _new_px = float(price)
    except (TypeError, ValueError):
        return False
    if _anchor_px <= 0.0:
        return False
    return abs(_new_px - _anchor_px) / _anchor_px * 100.0 <= tol


def _tent_retract_stale(ctx, side: str, *, src: str,
                        cur_key: str | None, cur_tent: str | None,
                        cur_price=None, allow_structure: bool = True) -> dict | None:
    """消失/移动 → 从槽中取出待撤销条目（锁内判定，推送在锁外）。

    cur_key 为 None = 本链路本轮无信号；cur_tent 为 None = 本轮信号已确认
    （确认走升级路径、不算移动）。**只回收自己拥有的槽位**：族内另一条链路写入的
    暂定由它自己回收，否则两条链路会互相误撤。

    `cur_price`（2026-10-10 新增，可选）：本轮信号价，供 `_tent_same_event`
    判定「同一事件的呈现切换」。传 None 时退化为旧行为（不合并）。
    """
    with ctx.lock:
        prev = ctx.tentative_live.get(side)
        if not prev or prev.get("src") != src:
            return None
        if cur_key == prev.get("key") and (cur_tent is None
                                           or cur_tent == prev.get("tent_key")):
            return None
        # 方案 A（2026-10-10）：锚定段没换、只是族内孪生链路（段背驰 / 段买卖点）
        # 对同一段给出的端点口径不同 ⇒ 同一事件的呈现切换，**不撤销**。
        # 不补这一段，每轮 4h 收盘都会刷一条「暂定 已撤销（结构否证/端点重锚）」。
        if _tent_same_event(prev, cur_key, cur_price):
            return None
        if not allow_structure:
            # 补全层（2026-11-11 用户口径）：结构重算/端点重锚**不撤销**旧点；
            # 旧点只允许由价格越界（_tent_break_check）撤销。
            return None
        return ctx.tentative_live.pop(side, None)


def _tent_break_check(ctx, side: str, *, src: str,
                      cur_price: float | None) -> dict | None:
    """**点作废**：价格越过该点锚定价位 → 取出槽位（锁内判定）并把锚点记入已作废名单。

    ## 规则（用户 2026-09-22 拍板）：只有「**同一段内**被打穿」才作废

      · 虚线段（未坐实）触发买卖点后、**坐实之前**被打穿 → **作废**；
      · 一旦该段**坐实**（已有后继段），此后由**新段**打穿 → **不算作废**
        —— 那属于新段的行情，新段自会产生它自己的买卖点；旧点是当时的转折事实。

    ## 本函数如何实现该规则（槽位生命周期即判据，无需额外判断）

      · 只有 `provisional=True`（锚定段未坐实）的点才登记槽位 —— 产出在**已坐实**段
        上的点从不登记，故**永不作废**（对应「坐实后被打穿不算」）；
      · 段一旦坐实：同族确认信号走 `_tent_promote` **清槽**，锚点变化/信号消失走
        `_tent_retract_stale` **清槽**；两者都发生在打穿判定**之前**，于是坐实之后
        再被打穿时槽位已不存在，自然不会作废。

    ⚠️ 因此**不要**给「已坐实的点」登记槽位：那会让「坐实后被打穿」误判成作废。
    ⚠️ 与窗口的分工：窗口由**力度**定义，破极值**不关闭窗口**（创新极值＋力度衰竭
       正是背驰的成立条件）；只有「点」以锚定价位被越过为失效依据。

    记入 `ctx.seg_point_dead` 的用途（2026-09-27 口径 B 修订）：该名单是一把
    **可解除的**防抖锁 —— 只在价格**仍处于越界侧**期间阻止同一锚点重新登记，
    否则价格在锚定价位附近来回穿越就会形成「作废 → 重登记 → 再作废」的抖动推送。
    一旦价格回到锚定侧（`_tent_dead_refresh` 用**同一把** `point_broken` 判据
    判定不再越界），封锁立即解除，同一条段上的同一个点可再次触发
    —— 这就是用户要的「允许反复取消又建立」。
    新极值出现时锚点价位会变（新 tent_key），本来就与旧条目无关。
    """
    if cur_price is None:
        return None
    with ctx.lock:
        prev = ctx.tentative_live.get(side)
        if not prev or prev.get("src") != src:
            return None
        _anchor_px = prev.get("price")
        if _anchor_px is None:
            return None
        try:
            _a = float(_anchor_px)
        except (TypeError, ValueError):
            return None
        _tol = abs(float(getattr(config, "SEG_POINT_BREAK_TOL_PCT", 0.0) or 0.0))
        # 判据与「图上历史两态」**共用** segment_points.point_broken（单一来源）：
        # 买点看新低、卖点看新高。cur_price 由调用方按 side 传入对应**最值**
        # （买传最低价、卖传最高价），见 _handle_segment_points 的取数。
        # 若调用方只给了单一价（如 close），则高低都以它代入——退化为收盘价判定。
        _broken = segment_points.point_broken(
            prev.get("ptype"), _a, cur_price, cur_price, tol_pct=_tol)
        if not _broken:
            return None
        ctx.tentative_live.pop(side, None)
        _k = prev.get("tent_key") or _tent_key(side, prev.get("anchor"), _a)
        # 存价位与类型：解封判定（_tent_dead_refresh）要用**同一把** point_broken
        # 复算「是否仍在越界侧」，所以必须留下锚定价位与信号类型（buys/sells 方向相反）。
        ctx.seg_point_dead[_k] = {"px": _a, "ptype": prev.get("ptype")}
        return prev


def _tent_dead_refresh(ctx, *, bar_high, bar_low) -> list[str]:
    """**解除作废封锁**（2026-09-27 口径 B）：价格回到锚定侧 → 允许重建该点。

    用户拍板：「买卖点**允许反复取消又建立**」。旧实现把作废过的 tent_key 永久
    写进 `seg_point_dead`（"不复活"），于是活段端点被否证一次后，即便价格完全
    回到锚定侧、结构再次给出同一个点，也永远不会重新触发 —— 与 B 档口径冲突。

    现在的分工：
      · **越界期间**（`point_broken` 仍为真）→ 保持封锁，杜绝「作废→重登记→再作废」
        的逐根抖动推送；
      · **回到锚定侧**（`point_broken` 为假）→ 删除该键，同一点可重新登记推送。

    ⚠️ 判据与 `_tent_break_check` / `panels.data._replay_seg_point_history` **共用**
        `segment_points.point_broken`（单一来源），否则「解封」与「作废」会各说各话。
    ⚠️ bar_high/bar_low 必须是**同一根**K线的最高/最低价（与作废判定同源）。

    返回被解除的键（调用方用于日志/统计）。
    """
    if bar_high is None or bar_low is None:
        return []
    _tol = abs(float(getattr(config, "SEG_POINT_BREAK_TOL_PCT", 0.0) or 0.0))
    freed: list[str] = []
    with ctx.lock:
        for _k, _info in list(ctx.seg_point_dead.items()):
            if segment_points.point_broken(_info.get("ptype"), _info.get("px"),
                                           bar_high, bar_low, tol_pct=_tol):
                continue                      # 仍在越界侧 → 保持封锁（防抖）
            ctx.seg_point_dead.pop(_k, None)
            freed.append(_k)
    return freed


def _tent_register(ctx, side: str, *, src: str, key: str, tent_key: str,
                   ptype, anchor, price,
                   allow_new: bool = True) -> tuple[bool, dict | None]:
    """登记（或顶替）暂定槽位 → (是否首次登记, 被顶替的旧条目)。

    被顶替的旧条目可能是**族内另一条链路**写的，调用方须为它补发撤销，
    否则用户会收到一条永不回收的「暂定」推送。
    """
    with ctx.lock:
        prev = ctx.tentative_live.get(side)
        if prev is not None and prev.get("tent_key") == tent_key:
            return False, None
        # 方案 A（2026-10-10）：同锚定段 + 价位在容差内 ⇒ **同一事件的呈现切换**，
        # 静默让位：不顶替、不推送（返回 (False, None) 即「不算首次、无可回收」）。
        # ⚠️ 槽位**保持首次登记的锚定价**（此处不写槽位）——后续累计漂移一旦超过容差，
        #    仍会走下面的正常顶替路径 ⇒ 规则②「端点重锚应撤旧推新」语义不受影响。
        if prev is not None and _tent_same_event(prev, key, price):
            return False, None
        # 越界期间封锁（见 _tent_break_check 与 _tent_dead_refresh）：价格仍在锚定价位
        # 的越界侧时不得重建，否则会形成「作废 → 重登记 → 再作废」的抖动推送；
        # **一旦价格回到锚定侧，该封锁已被解除**（口径 B：买卖点允许反复取消又建立），
        # 此时同一条段上的同一个点可正常重新登记并推送。
        if tent_key in ctx.seg_point_dead:
            return False, None
        if not allow_new:
            # 首次产出被门控（D2，2026-10-16）：不登记、不推送、不顶替旧槽位。
            # 已产出的暂定点（同键/同事件/越界封锁）在上方已早退，一概不受影响。
            return False, None
        ctx.tentative_live[side] = {
            "key": key, "tent_key": tent_key, "ptype": ptype,
            "anchor": anchor, "price": price, "src": src,
        }
        # 累计计数（评估触发档位用）：**首次登记**才算"报了一个苗头"；
        # 同 key 重复登记（tent_key 相同）走上面的 early-return，不计。
        ctx.tent_stats["raised"] += 1
        return True, prev


def _tent_promote(ctx, side: str, key: str) -> bool:
    """暂定 → 确认：同族键命中则清槽并返回 True（调用方据此给推送加「已确认」标记）。"""
    with ctx.lock:
        prev = ctx.tentative_live.get(side)
        if prev is not None and prev.get("key") == key:
            ctx.tentative_live.pop(side, None)
            ctx.tent_stats["confirmed"] += 1     # 暂定转确认（升级为板上钉钉）
            return True
    return False


def _tent_retract_notify(symbol: str, interval: str, prev: dict | None,
                         cur_price: float, *, push: bool,
                         reason: str = "structure",
                         ctx=None, system: str = "段系统") -> None:
    """补发「暂定已撤销 / 点已作废」通知 + 日志（**锁外**调用）。

    reason 区分两类失效（2026-09-22 窗口/点分层）：
      · "structure" —— 结构否证 / 端点重锚：标注因结构变化而收回；
      · "price_break" —— **点作废**：价格越过该点锚定价位，该点「此处是转折点」
        的断言被直接否证。这也是**唯一**以「破极值」为失效依据的判定。

    `system`（2026-09-29）：文案所属体系 —— "段系统"（默认）/ "笔系统"。
    两者**共用本函数**（推送模板与日志格式同构），只换体系名。
    """
    if not prev:
        return
    if ctx is not None:
        ctx.tent_stats["retracted"] += 1          # 真正补发了撤销/作废才计
    # 通道门控（2026-10-07 修复）：本函数段 / 笔两系统共用，此前**完全绕过**
    # `_channel_enabled` ⇒ 面板关闭对应通道后「暂定已撤销」仍持续推送（用户实测
    # 笔级场景）。此处按 prev 记录的类型统一门控，段 / 笔一并生效。
    # 只控推送：登记 / 去重 / 统计一律不受影响（与 _channel_enabled 的既有语义一致）。
    if push and not _channel_enabled(prev.get("ptype")):
        logger.info("暂定撤销 %s 不推送（%s 通道已关闭）：%s %s",
                    prev.get("ptype"),
                    SIGNAL_ALERT_COL.get(prev.get("ptype") or "", "-"),
                    symbol, interval)
        push = False
    if push:
        # 2026-11-15 R38：撤销通知也要受总开关/触发方式/品种范围约束。
        try:
            import price_alert  # noqa: PLC0415
            _ok, _why = price_alert.alert_gate(symbol, "divergence")
        except Exception:  # noqa: BLE001
            _ok, _why = True, ""
        if not _ok:
            logger.info("暂定撤销不推送（%s）：%s", _why, symbol)
            push = False
    if push and _alert_bot and _alert_loop:
        _fn = _alert_bot.send_segment_point_retract
        # ⚠️ **段级路径不传 `system`**（与改动前的调用签名**逐字一致**）：
        #    项目里大量既有测试用**假 Bot**（只实现旧签名），多传一个 kwarg 会让它们
        #    集体报 TypeError（实测 7 例）。只有笔级（system != "段系统"）才显式传 ——
        #    那是本次新增的能力，新链路的测试自己会带上。
        _extra = {} if system == "段系统" else {"system": system}
        _alert_loop.submit(_fn(symbol, interval, prev.get("ptype"),
                               prev.get("price"), cur_price,
                               reason=reason, **_extra))
    _verb = "已作废（价格越界）" if reason == "price_break" else "已撤销（结构否证/端点重锚）"
    _level = "段级" if system == "段系统" else "笔级"
    logger.info("%s暂定 %s | %s %s | %s", _level, _verb, symbol, interval,
                prev.get("ptype"))


# ---------------------------------------------------------------- 全局状态
# (symbol, interval) -> 监控上下文（多周期共振 Phase 0，2026-09-16）：
# 一个品种可同时挂多个周期，每个组合一个独立上下文/引擎/冷却状态。
# 收盘回调按 (k["s"], k["i"]) 二元组取上下文——报文周期对不上的一律丢弃
# （防串味：15m 收盘K线混进 1h 引擎会以更大的 dt 被接受，污染笔/中枢结构）。
contexts: dict[tuple[str, str], MonitorContext] = {}
# M2（2026-09-10 Review）：contexts 被 WS 回调线程与心跳线程并发读写，
# 且 reconcile() 在缺口过大时会**替换** ctx.engine。旧实现完全无同步，极端时序下
# 会出现「在旧引擎上计算、往新引擎上写」的串味。用可重入锁保护（允许嵌套调用）。
#
# P0-2（2026-09-15）持锁顺序约定（新增调用点前先读，乱序＝死锁）：
#   contexts_lock  →  engine._struct_lock  →  engine._divergence_lock
#   ① 只允许这个方向嵌套，**永不反向**（引擎侧代码不得回调本锁）；
#   ② 持本锁期间只做「取引擎引用 / 改字典」，**禁止网络与重建**：
#      init_engine() / fetch_klines() / storage 写入一律在锁外做完，再持锁原子替换
#      （reconcile 与 sync_monitor_targets 已经是这个形状，别改回去）；
#   ③ 由 tests/test_engine_lock.py 做 grep 级断言兜底，防止以后有人图省事在锁内打网络。
contexts_lock = threading.RLock()

# 后台运行监测：WS 连接状态（on_status 回写，供心跳与面板展示）
_ws_status = {"status": "", "detail": ""}

# ---------------------------------------------- 监控列表热加载（2026-09-15）
# 面板「监控交易对」栏增/删/改周期后，监控进程在 MONITOR_SYNC_SECONDS 内自行跟上，
# 不再要求重启进程。以下状态供同步循环使用：
#   _feeds     当前按周期分组的 WS 连接（重建订阅时必须能停掉旧的，否则会留下
#              僵尸连接继续回调，表现为"已删除的标的还在推信号"）
#   _init_fail 建引擎失败的 (品种, 周期) 组合 → 下次允许重试的 monotonic 时刻
#              （退避，避免每 5 秒为一个不存在的代码反复打网络，把 IP 权重耗光）
#   _sync_lock 非阻塞闸门：串行化同步（定时循环与手动触发不并发；并发触发**跳过**
#              而非阻塞，避免任何调用方被闸门内的网络 I/O 卡住）
_feeds: list = []
_init_fail: dict[tuple[str, str], float] = {}
_sync_lock = threading.Lock()

# 生命周期推送（2026-09-11）：
#   _net_state.exhausted —— 重连耗尽边沿，只推一次；恢复后置位推「已恢复」，
#     慢速重试期间不刷屏（旧行为：只写 error_flag，用户完全无感）。
#   _started_mono —— 进程启动时刻，用于停止消息里的运行时长。
_net_state = {"exhausted": False}
_started_mono: float | None = None


def _now_cn_str() -> str:
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


def _lifecycle_notice(title: str, plain: str) -> None:
    """发送生命周期通知，绝不抛出、绝不阻断主流程/退出清理。

    Telegram 优先复用存活的 AlertLoop（异步、不阻塞心跳线程）；
    循环不可用或已停止时退回 push_notice_sync 的同步路径。
    """
    used_loop = False
    if (_alert_bot is not None and getattr(_alert_bot, "enabled", False)
            and _alert_loop is not None and _alert_loop.is_running()):
        try:
            # submit() 返回「是否真正投递」：循环已停/已关闭时返回 False，
            # 此时必须走下面的同步兜底，否则这条通知会静默消失。
            used_loop = bool(_alert_loop.submit(
                _alert_bot.send(f"【{title}】\n{plain}")))
        except Exception:  # noqa: BLE001  循环已关闭等
            used_loop = False
    try:
        if used_loop:
            # Telegram 已异步投递，这里只补钉钉（同步，钉钉本身很快）
            if config.DINGTALK_WEBHOOK_URL:
                from notifier import send_dingtalk_alert
                send_dingtalk_alert(
                    config.DINGTALK_WEBHOOK_URL,
                    f"【{title}】\n{plain}",
                    config.DINGTALK_SECRET, config.DINGTALK_KEYWORD)
        else:
            push_notice_sync(title, plain)
    except Exception:  # noqa: BLE001
        logger.exception("生命周期通知推送失败（%s）", title)


def _startup_detail(ok_pairs: list[tuple[str, str]]) -> str:
    """启动消息正文：品种@周期、数据源/市场、推送通道、PID、时间。"""
    by_iv: dict[str, list[str]] = {}
    for c in contexts.values():
        by_iv.setdefault(c.interval, []).append(c.symbol)
    parts = []
    for iv in sorted(by_iv):
        parts.append(f"{iv}×{len(by_iv[iv])}（{'，'.join(by_iv[iv])}）")
    lines = [f"监控组合（{len(ok_pairs)} 个，品种×周期）："
             + ("；".join(parts) if parts else "-")]
    lines.append(f"市场/数据源：{config.universe_label()} · {config.rest_base()}")
    lines.append(f"WebSocket：{config.ws_base()}")
    chs = []
    if config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID:
        chs.append("Telegram✅")
    if config.DINGTALK_WEBHOOK_URL:
        chs.append("钉钉✅")
    lines.append("推送通道：" + ("、".join(chs) if chs else "⚠️未配置"))
    lines.append(f"周期档位：{len(by_iv)} 个 interval 分组")
    lines.append(f"PID {os.getpid()} · 启动时间 {_now_cn_str()} (UTC+8)")
    return "\n".join(lines)


def _stop_detail(reason: str) -> str:
    """停止消息正文：原因、运行时长、最后 WS 状态。"""
    lines = [f"结束原因：{reason}"]
    if _started_mono is not None:
        secs = int(time.time() - _started_mono)
        lines.append(f"运行时长：{secs // 3600}h{(secs % 3600) // 60:02d}m{secs % 60:02d}s")
    ws = _ws_status.get("status") or "-"
    dt_ = _ws_status.get("detail") or ""
    lines.append(f"最后WS状态：{ws}" + (f"（{dt_}）" if dt_ else ""))
    lines.append(f"PID {os.getpid()} · 停止时间 {_now_cn_str()} (UTC+8)")
    return "\n".join(lines)


class AlertLoop:
    """独立线程中运行 asyncio 事件循环，供 WebSocket 回调线程提交协程。"""

    def __init__(self):
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run, name="alert-loop", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        assert self._loop is not None
        asyncio.set_event_loop(self._loop)
        # 抑制 Windows proactor 的 ConnectionResetError(WinError 10054) 噪音：
        # 推送连接被重置时会打 "Exception in callback" 完整 traceback，非致命。
        from alert import _ignore_conn_reset
        self._loop.set_exception_handler(_ignore_conn_reset)
        self._loop.run_forever()

    def submit(self, coro, on_done=None) -> bool:
        """提交协程，并可挂回调观测结果。

        原 P1-5：旧实现直接丢弃 run_coroutine_threadsafe 返回的 Future，
        协程里抛的异常只会被 asyncio 默认 handler 打一行，极易被日志淹没
        → 推送失败了你可能永远不知道。这里统一挂上 done_callback。

        ⚠️ 2026-10-02：一度给本方法加了 `tag` 参数想让"推送结果: 成功/失败"
        带上信号标识，结果**打爆了 5 个测试里的假 AlertLoop**
        （`tests/test_segment_div_tentative.py` 等只实现 `submit(self, coro, ...)`）。
        项目硬约束（见长期记忆 §6）：**共享热路径给假对象用的方法不得加 kwarg**。
        可观测性改由 `_submit_and_mark_pushed` 在回写回调里打 `sig_id` 提供
        —— 那才是能与 DB 行一一对应的标识。
        """
        if not self._loop:
            logger.warning("事件循环未启动，丢弃推送任务")
            return False
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)

        def _done(f):
            try:
                ok = f.result()
            except Exception as exc:  # noqa: BLE001
                logger.error("推送任务异常: %s", exc)
                if on_done:
                    on_done(False)
                return
            logger.info("推送结果: %s", "成功" if ok else "失败")
            if on_done:
                on_done(bool(ok))

        fut.add_done_callback(_done)
        return True

    def stop(self, *, join_timeout: float = 5.0) -> None:
        # P1-1（2026-09-17 审计修复）：stop() 后必须把 _loop / _thread 置 None。
        # 旧实现只停止循环却保留对象，而 `_lifecycle_notice`（本文件 170 行附近）
        # 用「_alert_loop is not None」判断循环可用——于是 stop() 之后再 submit()
        # 会把协程投进一个已停止的 loop，**永不执行**；又因 used_loop=True 而不走
        # push_notice_sync 的同步兜底。后果：所有交易对初始化失败 / 停服时，
        # 用户一条 Telegram 都收不到。置 None 后判据等价于「循环是否真在跑」。
        if self._loop:
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread:
            self._thread.join(timeout=join_timeout)
        self._loop = None
        self._thread = None

    def is_running(self) -> bool:
        """循环是否真的还在跑（供调用方判断「能否安全 submit」）。

        只看 `_alert_loop is not None` 是不够的：stop() 之后对象仍在、loop 已停，
        submit() 会把任务投进死循环并静默丢弃（见 stop() 的注释）。
        """
        loop = self._loop
        if loop is None:
            return False
        try:
            return bool(loop.is_running())
        except Exception:  # noqa: BLE001  循环已关闭
            return False


# L8（2026-09-10 Review）：_alert_bot / _alert_loop 的声明**后置**到 AlertLoop 定义之后。
# 旧实现把它们写在类定义之前构成前向引用，仅靠模块顶部的
# `from __future__ import annotations`（PEP 563，注解延迟为字符串不求值）才不报错；
# 一旦有人移除那行 import 就会立刻 NameError。显式后置更稳、且不依赖 PEP 563。
_alert_bot: TelegramAlert | None = None
_alert_loop: AlertLoop | None = None

# P2-8（2026-09-17 审计修复）：停服/异常退出时，留给 AlertLoop 把已投递的
# Telegram 消息发完的等待上限。loop 空闲时会立即退出，不额外拖慢退出流程；
# 只在代理慢（接近 notifier.TIMEOUT）时多等，换取停服通知不被截断。
_ALERT_LOOP_DRAIN_SECONDS = 15.0


# ---------------------------------------------------------------- 推送 + 回写（共享原语）
def _submit_and_mark_pushed(symbol: str, interval: str, bar_dt,
                            coro, *, sig_id: int | None = None) -> bool:
    """提交推送任务，并在**完成时**把真实结果回写 `signals.pushed`（S-3，2026-10-02 审计）。

    为什么要有这个原语（此前是三份逐字复制的闭包）：
      · `pushed` 落库时只表示「打算推送」，真实结果只有推送结束才知道；
      · 此前只有 `_handle_divergence`（段背驰）与 `_handle_side_point`（笔/段买卖点）
        挂了 `on_done` 回写，而**片区背离**（`_handle_zone_events`）与**暂定段背驰**
        （`_handle_segment_divergence`）没有 ⇒ 这两类信号推送失败后 DB 仍显示
        `pushed=1`，面板无法区分"已推"与"推失败"，且失败**无任何日志**。

    语义（与既有两处**逐字一致**，避免行为漂移）：
      · `sig_id` 缺省时才反查 `storage.last_signal_id(symbol, interval, bar_dt)`；
      · 反查/回写都包 `_safe_save`（P0-4：DB 抖动不得影响推送链路）；
      · `sig_id is None` 时**静默跳过**回写（不抛不记 —— 此前就是此行为）。

    ⚠️ 调用方必须已确保 `coro` 只被提交一次 —— 本函数会**无条件**把它投出去。
    """
    if not (_alert_bot and _alert_loop):
        return False
    sid = sig_id if sig_id is not None else _safe_save(
        lambda: storage.last_signal_id(symbol, interval, bar_dt))

    def _on_pushed(ok: bool, sid=sid):
        if sid is None:
            return
        # W-4（2026-10-02）：把 `sig_id` 打进日志 —— 这才是能与 `signals` 表行
        # 一一对应的标识。此前"推送结果: 成功/失败"不带任何标识，实测 193 条
        # 推送结果无法定位到具体信号行。
        logger.info("推送结果回写: sig_id=%s %s@%s → %s",
                    sid, symbol, interval, "成功" if ok else "失败")
        _safe_save(lambda: storage.mark_pushed(sid, ok))

    return bool(_alert_loop.submit(coro, on_done=_on_pushed))


# ---------------------------------------------------------------- 退出落库（P0-2）
# 2026-11-12 验收 P0-2：进程"被外部杀掉"此前零可观测性 —— 没有退出码、没有
# SIGTERM 处理、日志里连 shutdown 都没有，只能猜"崩溃 / OOM / 被外部终止"。
# 现在所有退出路径统一落 `runtime/monitor.exit`（JSON 单行：ISO 时间 + reason
# + code + signal），供 proc_watchdog / 运维脚本判断死因：
#   · SIGTERM(15) 被本进程接管 → 优雅清理后以 143 退出并落库；
#   · SIGINT(2) 同上 → 130；
#   · 业务退出（锁被占 / 所有交易对初始化失败 / 未捕获异常）→ 1；
#   · **SIGKILL(137) / OOM / 系统回收** 走不到落库路径 → "没有记录"就是 137 的线索。
# ⚠️ 只在**实时监控主进程**（run_realtime）注册，`--scan`/工具入口不受影响。
EXIT_RECORD_NAME = "monitor.exit"
# task-11：`monitor.exit` 只保留最后一轮（新实例持锁即清理），SIGKILL/OOM 历史全丢。
# 每次写退出记录时同步追加一份到 `monitor.exit.history.jsonl`（保留最近 50 条），
# 供 proc_watchdog 在"当前记录缺失"时回看最近一次死因与资源峰值。
EXIT_HISTORY_NAME = "monitor.exit.history.jsonl"
EXIT_HISTORY_MAX = 50


def _exit_record_path() -> str:
    return os.path.join(config.BASE_DIR, "runtime", EXIT_RECORD_NAME)


def _exit_history_path() -> str:
    return os.path.join(config.BASE_DIR, "runtime", EXIT_HISTORY_NAME)


def _append_exit_history(payload: dict) -> None:
    """把本次退出记录追加到 history（JSONL，保留最近 EXIT_HISTORY_MAX 条）。

    只做 best-effort：读/写失败静默（退出路径绝不允许因为观测文件再抛异常）。
    连续相同记录（同 pid+code+reason+signal）不重复追加，避免重试路径刷出重复行。
    """
    path = _exit_history_path()
    try:
        lines: list[str] = []
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                lines = [ln for ln in f.read().splitlines() if ln.strip()]
        key = (payload.get("pid"), payload.get("code"),
               payload.get("reason"), payload.get("signal"))
        if lines:
            try:
                last = json.loads(lines[-1])
                if isinstance(last, dict) and (
                        last.get("pid"), last.get("code"),
                        last.get("reason"), last.get("signal")) == key:
                    lines.pop()          # 同一条记录重复写 → 覆盖时区时间戳后重写
            except (ValueError, TypeError):
                pass
        lines.append(json.dumps(payload, ensure_ascii=False))
        lines = lines[-EXIT_HISTORY_MAX:]
        tmp = f"{path}.tmp"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001
        logger.debug("追加退出历史失败（忽略）: %s", exc)


def _signal_name(signum: int | None) -> str:
    if not signum:
        return ""
    try:
        return signal.Signals(int(signum)).name
    except (ValueError, TypeError):
        return f"SIG{signum}"


def _write_exit_record(reason: str, code: int = 0,
                       signal_number: int | None = None) -> None:
    """把本次退出原因落到 `runtime/monitor.exit`（写失败只记 debug，绝不阻断退出）。

    task-11：同时追加到 `runtime/monitor.exit.history.jsonl`（最近 50 条）。
    """
    payload = {
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "time_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "pid": os.getpid(),
        "reason": str(reason),
        "code": int(code),
        "signal": _signal_name(signal_number),
        "signal_number": int(signal_number) if signal_number else None,
    }
    _append_exit_history(payload)
    path = _exit_record_path()
    tmp = f"{path}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001  # 退出路径上不允许再抛异常
        logger.debug("写退出记录失败（忽略）: %s", exc)


def _clear_stale_exit_record() -> None:
    """新实例**拿到单实例锁之后**清理上一轮的 monitor.exit。

    否则看门狗在下一轮 LOST_DEAD_PID 时会读到上一轮的旧死因（pid 对不上）。
    只能在持锁后调用：否则"重复启动失败的那个进程"会把并发实例的记录清掉。
    """
    path = _exit_record_path()
    with contextlib.suppress(OSError):
        if os.path.exists(path):
            os.remove(path)
            logger.debug("已清理上一轮退出记录 %s", path)


# SIGTERM/SIGINT 只置位（不在 handler 里做清理）：信号可能在任意字节码间到达
# （包括 logging 锁 / SQLite 写事务内部），在 handler 里调 logger/storage 有死锁
# 风险。置位后由主循环 1s 内看到，走与 monitor.stop 完全相同的收尾路径。
_exit_signal: int | None = None


def _install_exit_signal_handlers() -> None:
    """注册 SIGTERM / SIGINT → 置退出标志。仅实时监控主进程调用。"""
    global _exit_signal
    _exit_signal = None

    def _handler(signum, _frame):
        global _exit_signal
        if _exit_signal is None:
            _exit_signal = int(signum)

    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(signum, _handler)
        except (ValueError, OSError, AttributeError) as exc:
            logger.warning("注册 %s 处理器失败（继续用默认行为）: %s",
                           _signal_name(signum), exc)


# ---------------------------------------------------------------- WS 日志降噪（task-11）
# 2026-11-13：WS 重连/SSL EOF 在弱网下成串刷 WARNING/ERROR（monitor.log 实测：
# "WebSocket 连接关闭" 98 条、"连接断开/重连" 184 条、含 SSL EOF 的 ERROR 30 条），
# 真正的信号日志被淹没。重连日志的**源码在 data_feed.py**（本轮文件范围不含），
# 故在 main.py 用进程级 logging 策略实现同一可观测口径，**不改变任何重连行为**：
#   · 一轮抖动里第一条（即使是 ERROR）保留为 WARNING，后续降级 DEBUG；
#   · 收到 "WebSocket 连接成功" 视为恢复 → 打一条 INFO 汇总（本轮降级了多少条）。
# 这是"日志治理"层，不涉及数据源逻辑；若后续允许改 data_feed.py，可内联同款限频。
_WS_TRANSIENT_MARKERS = (
    "WebSocket 连接关闭",
    "WebSocket 连接断开",
    "WebSocket 错误:",
    "未收到消息（阈值",
    "WebSocket 连续失败",
    "关闭连接失败",
)
_WS_RECOVERY_MARKER = "WebSocket 连接成功"
_WS_THIRD_PARTY_MARKERS = ("goodbye", "EOF", "SSL", "Connection to remote host was lost")
_WS_EPISODE: dict = {"open": False, "suppressed": 0}
_ws_log_throttle_installed = False


class _WsNoiseThrottle(logging.Filter):
    """data_feed / websocket-client 的瞬时连接噪音限频（task-11）。

    filter 挂在 **logger**（不是 handler）上：logging 在进入 handler 前先跑
    `Logger.handle → filter`，因此在 filter 里改 level 不会和 handler 锁冲突，
    也可以安全地从 filter 里再发一条汇总 INFO（不同 logger，无递归）。
    """

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        if not msg:
            return True
        # 恢复：复位 + 一条 INFO 汇总（"恢复时 INFO"）
        if _WS_RECOVERY_MARKER in msg:
            if _WS_EPISODE["open"] or _WS_EPISODE["suppressed"]:
                suppressed = _WS_EPISODE["suppressed"]
                _WS_EPISODE["open"] = False
                _WS_EPISODE["suppressed"] = 0
                logging.getLogger("main").info(
                    "WS 日志降噪：连接已恢复（本轮抖动期间 %d 条重连/SSL 日志降级为 DEBUG）",
                    suppressed)
            return True
        transient = any(m in msg for m in _WS_TRANSIENT_MARKERS)
        if not transient and record.name == "websocket":
            transient = any(m in msg for m in _WS_THIRD_PARTY_MARKERS)
        if not transient:
            return True
        if not _WS_EPISODE["open"]:
            # 首次：保留现场（ERROR 也降为 WARNING，避免一串 ERROR 抢排障注意力）
            _WS_EPISODE["open"] = True
            _WS_EPISODE["suppressed"] = 0
            record.levelno = logging.WARNING
            record.levelname = "WARNING"
            return True
        _WS_EPISODE["suppressed"] += 1
        record.levelno = logging.DEBUG
        record.levelname = "DEBUG"
        return True


def _install_ws_log_throttle() -> None:
    """启用 WS 日志限频（幂等，仅实时监控主进程调用）。"""
    global _ws_log_throttle_installed
    if _ws_log_throttle_installed:
        return
    filt = _WsNoiseThrottle()
    for name in ("data_feed", "websocket"):
        target = logging.getLogger(name)
        if not any(isinstance(f, _WsNoiseThrottle) for f in target.filters):
            target.addFilter(filt)
    _ws_log_throttle_installed = True
    logger.info("WS 日志降噪已启用（首次 WARNING / 重复 DEBUG / 恢复 INFO）")


# ---------------------------------------------------------------- 单实例锁
# 防止多次点击面板「启动」或重复 `python main.py` 起多个进程：
# 多进程会重复订阅同一条 WS、互相覆盖 monitor_health 的 pid、重复推送告警。
# 用跨平台文件锁（Windows msvcrt / 类 Unix fcntl）占用 data/monitor.lock，
# 进程存活期间锁一直持有，退出（含 Ctrl+C / 异常）时释放。
_instance_lock_fd = None


def _acquire_instance_lock() -> None:
    """获取单实例锁；已被占用则直接退出进程。"""
    global _instance_lock_fd
    lock_path = os.path.join(config.BASE_DIR, "data", "monitor.lock")
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    # noqa: SIM115 —— 这是**有意保持打开**的单实例锁句柄，存活整个进程生命周期
    # （存于全局 _instance_lock_fd，仅进程退出时关闭）；用 with 会立即关闭而破坏锁。
    _instance_lock_fd = open(lock_path, "w")  # noqa: SIM115
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(_instance_lock_fd.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(_instance_lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        logger.error(
            "另一个监控进程已在运行（锁文件 %s 被占用），拒绝重复启动。"
            "若确认已无进程运行，可手动删除该锁文件后重试。",
            lock_path,
        )
        # P0-2：把"被锁挡下"也落库 —— 这正是 supervisor/看门狗误判出新进程
        # 后最常见的退出原因（18:08–18:09 那两条锁冲突日志此前只能翻 monitor.log）。
        _write_exit_record("另一个监控进程已在运行（data/monitor.lock 被占用），"
                           "拒绝重复启动", 1)
        sys.exit(1)

    # 2026-11-09：拿到锁后写**真实 PID**（失败启动/重复启动不写），
    # 避免 supervisor 把失败子进程的 PID 留在 monitor.pid 里，出现
    # 「状态显示僵尸 PID、实际进程无人管理」的假死。
    try:
        pid_path = os.path.join(config.BASE_DIR, "runtime", "monitor.pid")
        os.makedirs(os.path.dirname(pid_path), exist_ok=True)
        with open(pid_path, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception as exc:  # noqa: BLE001
        logger.warning("写 monitor.pid 失败（不影响监控）：%s", exc)

    # P0-2：本实例持锁成功 ⇒ 上一轮的退出记录已过期，清掉（看门狗按 pid 判新鲜度，
    # 但旧记录留着会让"无记录=137"的推断失效）。
    _clear_stale_exit_record()


def _release_instance_lock() -> None:
    """释放单实例锁（进程退出时调用）。"""
    global _instance_lock_fd
    if _instance_lock_fd is None:
        return
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(_instance_lock_fd.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(_instance_lock_fd.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        with contextlib.suppress(Exception):
            _instance_lock_fd.close()
        _instance_lock_fd = None


def _shutdown_resources(*, reason: str | None = None,
                        notice_title: str = "监控已结束",
                        detail_extra: str = "") -> None:
    """统一的资源清理（P2-1，2026-09-17 审计修复）。

    此前退出清理有 **3 份实现、覆盖不一**：
      1. `_cleanup_and_exit`（本文件）：只释放锁 + 落库，不停数据源/预警循环；
      2. 未捕获异常分支：发通知 + 释放锁 + 落库，也不停数据源；
      3. `_run_realtime_impl` 的 finally：最全，但顺序与前两份不同。
    后果是「异常退出时 WS 连接与 AlertLoop 线程没被停」、以及
    「停服通知在有的路径发得出、有的路径发不出」。这里收敛为唯一实现。

    **顺序有讲究：先发通知，再停 loop** —— 反过来通知永远发不出去。
    """
    global _feeds
    with contextlib.suppress(Exception):
        storage.clear_monitor_stop()
    if reason is not None:
        try:
            _lifecycle_notice(notice_title, _stop_detail(reason) + detail_extra)
        except Exception:  # noqa: BLE001
            logger.exception("结束/异常通知失败")
    for f in list(_feeds):
        try:
            f.stop()
        except Exception:  # noqa: BLE001
            logger.exception("停止数据源异常")
    _feeds = []
    # P2-8：给已投递的 Telegram 消息留出发送时间，避免被 loop.stop() 截断
    if _alert_loop is not None:
        with contextlib.suppress(Exception):
            _alert_loop.stop(join_timeout=_ALERT_LOOP_DRAIN_SECONDS)
    # P1-1：关闭复用实例底层的 HTTPX 传输，避免退出时残留未关闭连接
    try:
        import asyncio

        from alert import shutdown_all

        asyncio.run(shutdown_all())
    except Exception:  # noqa: BLE001
        logger.debug("关闭推送客户端异常（忽略）")
    with contextlib.suppress(Exception):
        _release_instance_lock()
    if reason is not None:
        with contextlib.suppress(Exception):
            storage.mark_monitor_stopped(reason=reason)
    # 2026-09-21（代码审查报告 P2）：退出前显式 checkpoint WAL。
    # SQLite 在「最后一个写连接正常关闭」时本会自动 checkpoint，但看门狗强杀
    # （proc_watchdog 走 SIGKILL）不触发该路径 → 留下未截断的 -wal 占盘
    # （实测当前仅 0.13 MiB，故优先级低，但成本同样是一个调用）。
    # ⚠️ 必须放在 reset_connections() **之前**：连接关掉后就没有连接可执行 PRAGMA。
    with contextlib.suppress(Exception):
        storage.checkpoint_wal("TRUNCATE")
    # M-3（2026-10-02）：退出前把去重状态落盘 —— 否则「正常重启」这一最常见场景
    # 恰恰会丢掉最后一次心跳之后的所有去重记账（重复推送的主要来源）。
    if config.DEDUP_STATE_ENABLED:
        try:
            with contexts_lock:
                _ctxs = list(contexts.values())
            for c in _ctxs:
                dedup_state.save(
                    c, tentative_max_age_hours=config.DEDUP_TENTATIVE_MAX_AGE_HOURS)
        except Exception as exc:  # noqa: BLE001
            logger.debug("退出前保存去重状态失败（忽略）: %s", exc)
    with contextlib.suppress(Exception):
        storage.reset_connections()


def _cleanup_and_exit(reason: str, code: int = 1, *,
                      notify: bool = True) -> None:
    """统一退出清理：释放单实例锁 + 落库「已停止」+ 关闭 DB 连接，然后退出。

    M8（2026-09-10 Review）：原实现在「所有交易对初始化失败」分支直接 `sys.exit(1)`，
    既没有释放单实例锁（只靠 OS 关闭 fd 兜底，锁实现异常时下次启动会被误判为
    「已有进程在运行」而拒绝启动），也没有把 monitor_health 落库为已停止 ——
    面板会残留「已失联但 WS 已连接」的自相矛盾状态。所有退出路径统一走这里。
    """
    # P2-1：清理逻辑全部下沉到 _shutdown_resources，这里只负责退出码。
    _shutdown_resources(
        reason=reason if notify else None,
        notice_title="监控已结束（启动失败）",
    )
    # P0-2（2026-11-12 验收）：退出原因落 runtime/monitor.exit 供看门狗/运维读取。
    _write_exit_record(reason, code)
    sys.exit(code)


# ---------------------------------------------------------------- 初始化
def _safe_save(func):
    """数据库写入失败绝不影响监控主流程。返回 func 的返回值（失败返回 None）。

    I5/H2：失败同时计入 `FAILURES["db_save"]`——否则"信号没入库"和"没信号"
    在面板上长得一模一样，只有翻日志才能区分。
    """
    try:
        result = func()
    except Exception as exc:  # noqa: BLE001
        FAILURES.record_failure("db_save", exc)
        logger.error("写入数据库失败: %s", exc)
        return None
    FAILURES.record_success("db_save")
    return result


def load_closed_bars(symbol: str, interval: str, limit: int) -> list:
    """拉取历史K线并剔除未收盘的（含时钟安全边界，见 data_feed.drop_unclosed）。"""
    klines = fetch_klines(symbol, interval, limit)
    closed = drop_unclosed(klines, interval=interval)
    if len(closed) < len(klines):
        logger.debug("丢弃 %d 根未收盘K线", len(klines) - len(closed))
    return closed


def init_engine(symbol: str, interval: str, *,
                timeout: int | None = None,
                retries: int | None = None) -> ChanlunEngine:
    """初始化缠论引擎（全量重建）。

    task-11：`timeout`/`retries` 供**启动/热加载初始化**传更激进的快速失败参数
    （默认 None = 沿用 build_engine 的 15s×3，行为与旧实现一字不差）。
    """
    kwargs: dict = {}
    if timeout is not None:
        kwargs["timeout"] = int(timeout)
    if retries is not None:
        kwargs["retries"] = int(retries)
    # P2-4：样板统一到 engine_factory.build_engine
    return build_engine(symbol, interval, config.HISTORY_LIMIT, **kwargs)


def backfill(ctx: MonitorContext, limit: int = 0, *,
             timeout: int | None = None,
             retries: int | None = None) -> int:
    """补齐 engine.last_dt 之后缺失的K线（重启空档 / WS 断连期间的缺口）。

    task-11：`timeout`/`retries` 同 `init_engine` —— 启动期快速失败，运行期
    （heartbeat/reconcile 调用）不传参，保持原有健壮性。

    返回实际补进的根数。调用方据此判断缺口大小。
    """
    engine = ctx.engine
    if engine is None:
        return 0
    n = limit or config.MAX_REPAIR_BARS
    kwargs: dict = {}
    if timeout is not None:
        kwargs["timeout"] = int(timeout)
    if retries is not None:
        kwargs["retries"] = int(retries)
    klines = fetch_klines(ctx.symbol, ctx.interval, max(n, 20), **kwargs)
    closed = drop_unclosed(klines, interval=ctx.interval)
    if not closed:
        return 0
    # P1-5：一次批量转换。原实现在循环里逐根 convert_to_raw_bars([k], ...)，
    # 每根都要新建列表 + 查一次周期表。
    bars = convert_to_raw_bars(closed, ctx.symbol, ctx.interval)
    added = 0
    for bar in bars:
        if bar.dt <= engine.last_dt:
            continue
        if engine.update(bar):
            added += 1
    if added:
        logger.info("补齐 %d 根缺口K线（%s），最后K线 %s",
                    added, ctx.name, engine.last_dt)
    return added


def reconcile(ctx: MonitorContext, force: bool = False) -> None:
    """心跳对账：检测并自愈「数据缺口 / 断流」。

    force=True：环境挂起恢复后的**强制对账** —— 跳过下面的「数据新鲜」闸门，
    无条件走一次 REST 对账/重建（R81）。

    原 P0-1（本项目最严重的缺陷）：backfill() 只在启动时调用一次，
    WebSocket 看门狗重连期间收盘的K线会**永久丢失且没有任何提示**——
    引擎在「数据陈旧但无异常」的状态下继续跑，笔/中枢被污染，告警全部失真。
    一个监控工具最怕的不是崩溃，而是「它以为自己在正常工作」。

    策略（三级）：
      1. 每次心跳用 REST 对账，补齐 last_dt 之后的缺口；
      2. 最后一根K线滞后超过 N 个周期 → 判定断流，ERROR 级告警；
      3. 滞后超过 M 个周期（或对账补不上）→ 全量重建引擎，避免结构被污染。
    """
    # M2：在锁内取引擎快照
    with contexts_lock:
        engine = ctx.engine
    if engine is None:
        return

    period = interval_seconds(ctx.interval)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    age = (now - engine.last_dt).total_seconds()

    stale_limit = period * config.STALE_BAR_MULTIPLIER
    rebuild_limit = period * config.RESYNC_REBUILD_MULTIPLIER

    # 0) 新鲜度闸门（方案 D 配套，2026-11-12）
    #    距最后一根已喂K线不足 2 个周期 ⇒ 下一根尚未收盘、没有缺口可补，
    #    跳过本次 REST 对账。原实现每个心跳、每个监控组合都盲目拉一次 K 线
    #    （6 组合 × 每 5 分钟 ≈ 72 次/小时），在「按收盘时刻喂K线」的数据源下纯属浪费；
    #    若 feed 异常，最多等 2 个周期闸门即打开，心跳对账仍能兜底，不会漏根。
    if age < period * 2 and not force:
        logger.debug("对账跳过（数据新鲜）: %s 滞后 %.2f 个周期",
                     ctx.name, age / period)
        return
    if force:
        logger.info("强制对账（环境恢复）: %s 滞后 %.2f 个周期", ctx.name, age / period)

    # 3) 缺口过大 → 直接全量重建，逐根补齐已无意义（且会污染结构）
    if age > rebuild_limit:
        logger.error(
            "★ 数据缺口过大（滞后 %.1f 个周期 > %.1f），全量重建引擎 %s",
            age / period, config.RESYNC_REBUILD_MULTIPLIER, ctx.name,
        )
        try:
            # M2：先在锁外把新引擎完整构建好，再持锁原子替换。
            # 旧实现直接 `ctx.engine = init_engine(...)`，构造期间 ctx.engine 仍是
            # 旧值、构造完成瞬间被换掉，读侧可能拿到不一致的状态。
            new_engine = init_engine(ctx.symbol, ctx.interval)
            with contexts_lock:
                ctx.engine = new_engine
            _safe_save(lambda c=new_engine: storage.save_status(
                c.symbol, c.interval, c.status()
            ))
            FAILURES.record_success("resync")
            return
        except (DataFeedError, ValueError) as exc:
            # 重建失败 = 引擎继续跑在陈旧数据上，是最需要被看见的静默降级
            FAILURES.record_failure("resync", exc)
            logger.error("重建引擎失败: %s", exc)
            return

    # 1) 常规对账：补齐缺口
    try:
        backfill(ctx)
        FAILURES.record_success("backfill")
    except Exception as exc:  # noqa: BLE001
        FAILURES.record_failure("backfill", exc)
        logger.error("对账失败: %s", exc)

    # 2) 新鲜度检查（补齐后再判一次）
    with contexts_lock:
        engine = ctx.engine
    if engine is None:
        return
    age = (now - engine.last_dt).total_seconds()
    if age > stale_limit:
        logger.error(
            "★ 数据断流：%s 最后K线 %s 已滞后 %.1f 个周期（阈值 %.1f），"
            "请检查网络或 WebSocket 连接",
            ctx.name, engine.last_dt, age / period, config.STALE_BAR_MULTIPLIER,
        )


# ---------------------------------------------------------------- 实时回调
def on_status(status: str, detail: str = "") -> None:
    logger.info("WebSocket 状态: %s %s", status, detail)
    # 后台运行监测：记录 WS 连接状态，供心跳落库与面板展示。
    _ws_status["status"] = status
    _ws_status["detail"] = detail
    # 仅「重连耗尽」才永久标记 error_flag=1。瞬时 error（单次 TLS/网络抖动）
    # 不应污染状态——否则连接恢复后面板仍长期显示「异常」。
    if status == "reconnect_exhausted":
        _safe_save(lambda: storage.save_monitor_health(
            os.getpid(), ws_status=status, ws_detail=detail,
            error_flag=1, error_message=f"{status}: {detail}",
        ))
        # 生命周期推送（2026-09-11）：断连**边沿**只推一次
        if not _net_state["exhausted"]:
            _net_state["exhausted"] = True
            _lifecycle_notice(
                "监控连接中断",
                "WebSocket 重连已达上限，转入慢速重试，实时性退化。\n"
                + f"明细：{detail or '-'}\n"
                + "（网络恢复后会自动回到实时订阅，并推送「连接已恢复」）")
    elif status in ("connected", "subscribed") and _net_state["exhausted"]:
        # 断连后恢复：复位边沿并推送一次「已恢复」
        _net_state["exhausted"] = False
        _lifecycle_notice("监控连接已恢复",
                          "WebSocket 重新连接成功，实时订阅已恢复。")
        _safe_save(lambda: storage.touch_monitor_heartbeat(
            os.getpid(), ws_status=status, ws_detail=detail))
    else:
        # 其余状态（connected/disconnected/reconnecting/error/subscribed）
        # 走 touch_monitor_heartbeat，恢复正常时会自动清零 error_flag。
        _safe_save(lambda: storage.touch_monitor_heartbeat(
            os.getpid(), ws_status=status, ws_detail=detail,
        ))


# ---------------------------------------------------------------- 嵌套：按需拉取
# 为什么需要（2026-10-01 晚查明）：`bars_of` 原先**只从已在监控的 (标的,周期) 取数**，
# 而生产只监控 15m/1h/4h ⇒ 自适应下钻实际只能挑到 15m，`NEST_MIN_SUB_INTERVAL`
# 再往下放宽也**形同虚设**（候选 ≠ 可达）。
# 用户口径：「4h 发现背驰就**自动放大**背驰段找中枢，**不需要人为激活周期**」
# ⇒ 改为：**现成引擎优先**；没有就**现拉一小段历史**（不写监控表、不建常驻订阅）。
_NEST_FETCH_CACHE: dict[tuple, tuple] = {}      # (symbol, interval) -> (ts, bars)
_NEST_FETCH_LOCK = threading.Lock()
_NEST_FETCH_TTL = 300.0     # 秒：同一 (标的,周期) 的结果复用 5 分钟（避免反复拉）
# 单次上限：6000 根 1m ≈ 100 小时。定这个数是按「1h 段典型跨度 55–73 根(=55–73 小时)
# + 预热 900 根(=15 小时)」倒推的 —— 5000 会略紧，6000 能覆盖且分页仅 6 次（秒级）。
_NEST_FETCH_MAX = 6000


def _nest_fetch_n(symbol: str, interval: str, base_iv: str) -> int:
    """估算该次级别需要多少根：覆盖「base 段典型跨度 + 切片预热」，并夹到上限。"""
    from intervals import INTERVAL_SECONDS  # noqa: PLC0415
    b = INTERVAL_SECONDS.get(base_iv)
    s = INTERVAL_SECONDS.get(interval)
    if not b or not s:
        return 0
    span = b * int(getattr(config, "NEST_SEG_SPAN_BARS", 90) or 90)
    pre = int(getattr(config, "NEST_SLICE_PRE_BARS", 900) or 900)
    return min(max(int(span / s) + pre, 200), _NEST_FETCH_MAX)


def _nest_fetch_bars(symbol: str, interval: str, base_iv: str):
    """现拉一段该周期历史（带 TTL 缓存）；关闭/失败一律返回 None（宁漏不误）。"""
    if not bool(getattr(config, "NEST_AUTOFETCH_ENABLED", True)):
        return None
    key = (symbol, interval)
    now = time.time()
    with _NEST_FETCH_LOCK:
        hit = _NEST_FETCH_CACHE.get(key)
        if hit and now - hit[0] < _NEST_FETCH_TTL:
            return list(hit[1])
    n = _nest_fetch_n(symbol, interval, base_iv)
    if n <= 0:
        return None
    try:
        klines = load_closed_bars(symbol, interval, n)
        bars = convert_to_raw_bars(klines, symbol, interval)
    except Exception as exc:  # noqa: BLE001
        logger.warning("嵌套按需拉取失败 %s @ %s（%s）",
                       symbol, interval, type(exc).__name__)
        return None
    if not bars:
        return None
    with _NEST_FETCH_LOCK:
        _NEST_FETCH_CACHE[key] = (now, list(bars))
    logger.info("嵌套按需拉取 | %s @ %s | %d 根（base=%s）",
                symbol, interval, len(bars), base_iv)
    return bars


def _nest_bars_provider(symbol: str, base_iv: str = ""):
    """给「按需嵌套监测」取**次级别** K 线的回调（P1/P2，2026-10-01）。

    返回 `_get(iv) -> list[RawBar] | None`。取数优先级：
      ① 该周期**已在监控** ⇒ 直接取现成引擎的 bars（零成本，首选）；
      ② 否则 ⇒ **按需现拉**（自动下探；不写监控表、不建订阅，带 5 分钟缓存）。
    ② 走网络（秒级）⇒ 调用方 `nest_trigger` 已把该步放到**后台线程**，
    **不得移回收盘线程**（本项目有「临界区不做 IO」纪律）。

    锁纪律：`contexts_lock` 内**只取引用**，`list()` 复制在锁外做
    （bars 可能上千根，锁内复制会拖住 WS 收盘线程）。
    """
    def _get(interval: str):
        with contexts_lock:
            _c = contexts.get((symbol, interval))
            _e = getattr(_c, "engine", None) if _c is not None else None
        _b = getattr(_e, "bars", None)
        if _b:
            return list(_b)
        return _nest_fetch_bars(symbol, interval, base_iv or config.INTERVAL)
    return _get


def on_kline_close(kline: dict) -> None:
    """K线收盘回调：更新引擎 → 检测背驰 → 冷却判定 → 推送。"""
    k = kline.get("k", {})
    symbol = k.get("s", "")
    # Phase 0：按 (symbol, interval) 二元组路由。报文周期缺失或对不上已配置
    # 组合的K线一律丢弃——多周期订阅后 15m 报文若按 symbol 裸匹配会混进 1h
    # 引擎（update 只按 dt 去重，更大的 dt 会被接受），污染笔/中枢结构。
    iv_msg = (k.get("i") or "").strip()
    ctx = contexts.get((symbol, iv_msg)) if iv_msg else None
    if ctx is None:
        logger.debug("K线周期不匹配或未配置：%s @ %r，丢弃", symbol, iv_msg)
        return
    # M2：在锁内取引擎快照，避免与 reconcile() 的引擎替换形成竞态
    # （旧实现无同步，可能出现「读旧引擎 → 被替换 → 往新引擎写状态」的串味）
    with contexts_lock:
        engine = ctx.engine
    if engine is None:
        return

    # 周期取自 ctx（键已含周期，二者恒等）
    interval = ctx.interval

    # I5/H4（2026-09-11）：K线转换与三段信号检测统一走 safe_call——
    # 失败记入 FAILURES 计数器 + ERROR 日志（此前 div/buy/sell 异常被吞成 None，
    # 该根K线完全不出信号且不告警，是最危险的一类静默失败）。
    bar = safe_call("kline_convert", kline_msg_to_raw_bar, kline, symbol, interval,
                    default=None, log_level="error")
    if bar is None:
        logger.error("K线转换失败，跳过本根：%s %s", symbol, interval)
        return

    if not engine.update(bar):
        logger.debug("K线 %s 未产生更新（重复或回退），跳过", bar.dt)
        return

    st = engine.status()
    # v14：把暂定计数并入状态载荷 —— 这是"触发档位值不值"的唯一量化依据。
    # ⚠️ `engine.status()` 的字典**不含**这三键；save_status 侧用 COALESCE 兜底，
    #    所以只有这里补上才会真正写入（其余 4 个 save_status 调用点不补，也不会抹掉计数）。
    st["tent_raised"] = ctx.tent_stats["raised"]
    st["tent_retracted"] = ctx.tent_stats["retracted"]
    st["tent_confirmed"] = ctx.tent_stats["confirmed"]
    logger.info(
        "K线收盘 %s %s %s | O=%.4f H=%.4f L=%.4f C=%.4f | 笔=%d 中枢=%d(有效%d)",
        symbol, interval, bar.dt, bar.open, bar.high, bar.low, bar.close,
        st["bi_count"], st["zs_count"], st["valid_zs_count"],
    )
    _safe_save(lambda: storage.save_status(symbol, interval, st))

    # P0-3：背驰、买点、卖点各只算一次，再统一裁决推送。
    # 原实现 _handle_divergence / _handle_buy_point 各自内部再算一遍
    # （check_buy_point 内部还嵌套调用 check_divergence），且两套去重互不相通，
    # 一次底背驰最多会发出 4 条消息。
    # P0-2（2026-09-10 匹配度报告）：check_sell_point 与买点并行接入，
    # 一卖复用背驰状态机（与一买共享 buy1_fired/sell1_fired 去重）。
    div = safe_call("check_divergence", engine.check_divergence,
                    default=None, log_level="error")
    buy = safe_call("check_buy_point", engine.check_buy_point,
                    default=None, log_level="error")
    sell = safe_call("check_sell_point", engine.check_sell_point,
                     default=None, log_level="error")

    # H4：任一检测异常（safe_call 返回 default=None）→ 明确记 ERROR，
    # 让「漏信号」可追溯（此前静默吞掉，排查时无任何现场）。
    for _name, _res in (("背驰", div), ("买点", buy), ("卖点", sell)):
        if _res is None:
            logger.error(
                "★ 信号漏报：%s %s K线 %s 的%s检测异常，本根未产出该信号"
                "（详见上方 ERROR 日志与 FAILURES 计数）",
                symbol, interval, bar.dt, _name,
            )

    # M4：缓存本轮结果供心跳预警链路复用（同一根K线不再重复计算）
    ctx.cached_div = div
    ctx.cached_buy = buy
    ctx.cached_sell = sell
    ctx.cached_bar_dt = bar.dt
    # P0-1（2026-09-19 段系统审计）：段级结果必须在此主动清空。
    # 上一行把 cached_bar_dt 写成 bar.dt（== engine.last_dt），而
    # _seg_point_results 的缓存判据是「cached_bar_dt == engine.last_dt
    # 且 cached_seg_* 非 None」——不清空则判据恒真，从第 2 根K线起
    # 永远返回首根的旧结果，段级买卖点永久冻结（引擎侧 _seg_bp_cache
    # 虽在 update() 正确失效，却被这层 ctx 缓存短路，根本没机会重算）。
    # 清空后由本根 _handle_segment_points 现算并回写；随后心跳链路
    # 命中同一份结果复用——这才是「与收盘链路共享一次计算」的设计意图。
    # 笔级三项无此问题：它们在赋值处已算好，判据命中是复用而非短路。
    ctx.cached_seg_buy = None
    ctx.cached_seg_sell = None
    ctx.cached_scan_done = True

    # 笔级买卖点「暂定生命周期」（2026-09-29，对齐段系统）：
    # 解封 → 作废 → 消失回收 → 新暂定即时推。**必须每根K线都跑**（信号消失正是
    # 锚定笔被重新划分那一刻），且排在 `_handle_side_point` **之前** ——
    # 先回收与登记，再让确认分支做「升级 + 落库」。
    safe_call("bi_tentative", _handle_bi_tentative, ctx, symbol, interval, bar,
              engine, {"buy": buy, "sell": sell}, default=None, log_level="error")

    # 笔段共振记账（2026-09-29）：**先老化、后登记** —— 本根若有笔级信号则龄归 0，
    # 否则 +1。老化只在这里做（收盘链路每根一次）；紧随其后的段级判定读它即本根口径。
    if isinstance(ctx.last_bi_signal_ago, int):
        ctx.last_bi_signal_ago += 1
    for _side, _res in (("buy", buy), ("sell", sell)):
        if _res is not None and getattr(_res, "has_signal", False):
            ctx.last_bi_signal_side = _side
            ctx.last_bi_signal_type = (getattr(_res, "buy_type", None)
                                       or getattr(_res, "sell_type", None))
            ctx.last_bi_signal_ago = 0
    if div is not None:
        _handle_divergence(ctx, symbol, interval, bar, engine, result=div)
    if buy is not None:
        _handle_side_point(ctx, symbol, interval, bar, engine,
                           result=buy, is_buy=True)
    if sell is not None:
        _handle_side_point(ctx, symbol, interval, bar, engine,
                           result=sell, is_buy=False)
    # 段体系背驰（2026-09-18，全栈审查 P1-1）：此前段体系只接了图表、零告警零落库，
    # 这里补上第三条信号链路（与笔级背驰 / 片区背离并列）。SYS_SEGMENT_ENABLED=0
    # 时函数内部第一行即返回，零开销。
    safe_call("segment_div", _handle_segment_divergence, ctx, symbol, interval,
              bar, engine, default=None, log_level="error")
    # 段背驰「窗口」落库（2026-09-22）：背驰段是持续态，窗口开启/关闭各记一次
    # （一个窗口一行，关闭时原地刷新），**不推送**。放在段背驰处理之后：
    # 前者已调用过 check_segment_divergence，这里复用同一份缓存。
    safe_call("segment_window", _track_seg_window, ctx, symbol, interval,
              engine, default=None, log_level="error")
    # 按需嵌套监测（P0，2026-10-01）：大级别进入段背驰 ⇒ **自动激活次级别监控**
    # （往 monitor_intervals 插一行 source='auto_nest'，由热加载接管建引擎 + 订阅）。
    # NEST_ENABLED 默认 0 ⇒ 函数内部第一行即返回，零开销；**只插行 + 记日志，不推送**。
    # 放在这里是为了复用上面几次调用已算好的 check_segment_divergence 缓存。
    import nest_trigger  # noqa: PLC0415
    safe_call("nest_trigger", nest_trigger.on_bar_close, symbol, interval, engine,
              _nest_bars_provider(symbol, interval), default=None, log_level="error")
    # 段级六买卖点（2026-09-19）：段一/二/三买 + 段一/二/三卖。与段背驰并列的
    # 第四条信号链路；SYS_SEGMENT_ENABLED=0 或 SEG_BP_ENABLED=0 时函数内部即返回。
    safe_call("segment_points", _handle_segment_points, ctx, symbol, interval,
              bar, engine, default=None, log_level="error")
    # 区间套 QJT（Phase 3，2026-11-14）：推进 pending 候选（后台线程，不阻塞收盘）。
    # 只推进已提交的候选；没有候选时函数内部瞬间返回。
    try:
        import qjt  # noqa: PLC0415
        safe_call("qjt", qjt.on_bar_close, symbol, interval, engine,
                  _nest_bars_provider(symbol, interval), default=None,
                  log_level="error")
    except Exception:  # noqa: BLE001
        pass
# ---------------------------------------------------------------- 背驰信号
def _handle_divergence(ctx: MonitorContext, symbol: str, interval: str,
                       bar, engine: ChanlunEngine,
                       result: dict | None = None) -> None:
    """背驰检测 → 冷却判定 → 入库 → 推送。

    result 由调用方传入（已算好），避免在两条推送链路里重复计算。
    """
    try:
        if result is None:
            result = engine.check_divergence()
    except Exception as exc:  # noqa: BLE001
        logger.exception("背驰检测异常: %s", exc)
        return

    if not result["has_divergence"]:
        logger.info("无背驰：%s", result["message"])
        return

    div_type = result["div_type"]
    bi_key = result.get("last_bi_sdt")
    kind = f"div:{div_type}"

    # 冷却双条件：同一笔只报一次；不同笔之间受冷却时间限制
    # 冷却状态挂在 ctx 上（原实现是全局 dict，多标的会互相干扰）
    if ctx.alerted_bi(div_type) == bi_key:
        logger.info("同一笔已告警过（%s），跳过", bi_key)
        return

    # P0-3：底背驰 与 一买 是同一事件，已被买点链路推送过则不再重复
    if _family_conflict(ctx, kind, bi_key):
        logger.info("同族信号（一买）已推送过该笔（%s），跳过底背驰推送", bi_key)
        _mark_emitted(ctx, kind, bi_key)
        _safe_save(lambda: storage.save_signal(
            symbol, interval, result, engine.current_price,
            bar.dt, pushed=True, source="realtime",
        ))
        return

    now = time.time()
    elapsed = ctx.alert_age(div_type, now)
    cooldown = int(config.ALERT_COOLDOWN_SECONDS)
    should_push = elapsed >= cooldown
    # P1 去重漏报修复（2026-09-24）：区分「闸门/通道挡下」与「冷却挡下」两种被挡。
    # 前者＝该笔已处理、永不补推（置位去重键）；后者＝冷却暂缓、冷却后可推（不置位，
    # 否则冷却内的信号会被永久吞掉 → 漏报）。
    blocked_hard = False
    if not should_push:
        logger.info("%s 冷却中，距上次告警 %.0fs（阈值 %ss），仅入库不推送",
                    div_type, elapsed, cooldown)
    # 统一闸门（2026-09-15）：`trigger_mode` 与「预警品种」此前只有心跳链路查，
    # 收盘实时链路直接绕过，同一份设置两条路径行为不一致。挡下时照样入库（面板可见），
    # 只是 pushed 如实置 False，并把被挡原因写进日志，不留"看得到信号却不知为何没推"。
    import price_alert  # noqa: PLC0415
    if should_push:
        gate_ok, gate_why = price_alert.alert_gate(symbol, "divergence")
        if not gate_ok:
            logger.info("背驰信号被预警闸门挡下，仅入库不推送（%s）：%s",
                        div_type, gate_why)
            should_push = False
            blocked_hard = True
        elif not _channel_enabled(div_type):
            # 改进一：「进入背驰段」通道开关（关闭=仅入库不推送）
            logger.info("div_alert 通道已关闭，背驰信号仅入库不推送（%s）", div_type)
            should_push = False
            blocked_hard = True

    # 无论是否推送都落库，保证面板能看到完整信号序列
    _safe_save(lambda: storage.save_signal(
        symbol, interval, result, engine.current_price,
        bar.dt, pushed=should_push, source="realtime",
    ))
    if not should_push:
        # 被闸门/通道挡下 → 同样置位「该笔已处理」（对齐 `_handle_side_point` 的
        # `note_alerted_bi` 模式与本函数 docstring「被挡下时同样会置位」），使心跳链路
        # `_already_sent_by_close_path` 判「已处理」不再补推——否则「通道关闭＝不推」
        # 会被心跳绕过，用户在关闭通道后仍收到该笔推送。
        if blocked_hard and bi_key is not None:
            ctx.note_alerted_bi(div_type, bi_key)
        return

    ctx.note_alert(div_type, bi_key, now)
    _mark_emitted(ctx, kind, bi_key)

    logger.signal(
        "★ 检测到背驰段 | %s | %s | 中枢 %.4f~%.4f | 面积 %.4f → %.4f（比 %.3f）",
        symbol, div_type, result["zs_zd"] or 0, result["zs_zg"] or 0,
        result["area_in"], result["area_out"], result["ratio"] or 0,
    )

    if _alert_bot and _alert_loop:
        # 推送完成后把真实结果回写 DB（原 P1-5：pushed 只表示「打算推送」）
        # P0-4：此处原先是唯一没包 _safe_save 的 DB 调用，数据库抖动时异常会
        # 冒泡出 _handle_divergence，导致同一轮里的 _handle_buy_point 被整体跳过，
        # 买点静默漏检。
        _submit_and_mark_pushed(
            symbol, interval, bar.dt,
            _alert_bot.send_divergence_alert(
                symbol, interval, result, engine.current_price),
        )


def _attach_div_score(payload: dict, res) -> None:
    """Phase 3 shadow：附加多因子分数字段，**不改变判定/推送**。"""
    try:
        mode = str(getattr(config, "DIV_SCORE_MODE", "shadow")).lower()
        if mode == "off" or payload is None:
            return
        import divergence_model
        sc = divergence_model.score_divergence(
            area_in=float(getattr(res, "area_in", 0.0) or 0.0),
            area_out=float(getattr(res, "area_out", 0.0) or 0.0),
            height_in=float(getattr(res, "height_in", 0.0) or 0.0),
            height_out=float(getattr(res, "height_out", 0.0) or 0.0),
            vol_in=float(getattr(res, "vol_in", 0.0) or 0.0),
            vol_out=float(getattr(res, "vol_out", 0.0) or 0.0),
            level=str(getattr(res, "div_level", "") or ""),
            nested=payload.get("nested"),
            threshold=float(getattr(config, "DIV_SCORE_THRESHOLD", 0.60)),
            weights=getattr(config, "DIV_SCORE_WEIGHTS", {}) or None,
            area_thr=float(getattr(config, "SEG_DIV_AREA_RATIO", 1.0) or 1.0),
        )
        payload["divScore"] = sc.score
        payload["divShadowPass"] = bool(sc.passed)
        payload["divScoreParts"] = {k: round(float(v), 3) for k, v in sc.parts.items()}
        payload["divScoreMode"] = mode
    except Exception as exc:  # noqa: BLE001
        logger.debug("背驰多因子评分异常（忽略）：%s", exc)


def seg_div_event_payload(sdiv) -> dict | None:
    """段背驰结果 → 入库/推送用的 result dict（**实时链路与 --scan 回放共用**）。

    与 seg_point_event_payload() 同款设计：抽成公共函数是为了让两条链路给出完全一致的
    div_type / div_level / message，否则回放补出的历史信号与实时信号在面板上会
    呈现两种样子。
    """
    kind = getattr(sdiv, "div_type", None)
    if not kind or not getattr(sdiv, "has_divergence", False):
        return None
    level = getattr(sdiv, "div_level", None) or "consolidation"
    is_top = kind == SEG_TOP
    lvl_cn = "趋势" if level == "trend" else "盘整"
    ratio = getattr(sdiv, "ratio", 0.0)
    _res = bool(getattr(sdiv, "resonance", False))
    _dir_cn = {"up": "上涨", "down": "下跌"}.get(
        getattr(sdiv, "trend_move", None), "")
    _rlv = int(getattr(sdiv, "resonance_level", None) or 2)
    _l3_sfx = "(第3层)" if _rlv == 3 else ""
    _prefix = (f"【多级别趋势共振{_l3_sfx}·{_dir_cn}】" if _res else "")
    _result = {
        "div_type": kind,
        "div_level": level,
        # 多级别共振加强（2026-09-23）：本/高级别同为趋势、同向且背驰方向一致
        "resonance": _res,
        "resonance_level": (_rlv if _res else None),
        # 2026-09-22 修 P1-3：段背驰与段买卖点同属当下模式，暂定身份必须随载荷传下去
        # （此前字段在引擎侧置了、到载荷/入库/推送/图表全丢，暂定背驰被当确认信号处理）。
        "provisional": bool(getattr(sdiv, "provisional", False)),
        "message": (f"{_prefix}段{lvl_cn}{'顶' if is_top else '底'}背驰："
                    f"离开段/进入段 MACD 面积比 {ratio:.3f}"
                    f"（{'<' if ratio < 1 else '≥'} 阈值）。"
                    f"{getattr(sdiv, 'message', '') or ''}".strip()),
        "zs_zd": getattr(sdiv, "zs_zd", None),
        "zs_zg": getattr(sdiv, "zs_zg", None),
        "area_in": getattr(sdiv, "area_in", None),
        "area_out": getattr(sdiv, "area_out", None),
        "ratio": ratio,
    }
    _attach_div_score(_result, sdiv)
    return _result


def _track_seg_window(ctx: MonitorContext, symbol: str, interval: str,
                      engine) -> None:
    """段背驰**窗口**的落库（2026-09-22「窗口 / 点」分层）。

    口径：**背驰段是持续态（窗口），一买/一卖是窗口内的点**——
      · 窗口由**力度比**定义：比值 < 阈值开启、≥ 阈值（追平）关闭，或结构否证/换段；
      · 点由「端点分型成立」触发、由「价格越过该点锚定价位」作废。
    用户拍板：**窗口只上图 + 落库，不推送**；推送只留点的触发与作废。
    ⚠️ 破极值**不关闭窗口**——创新极值＋力度衰竭正是背驰的成立条件。

    落库口径 = **一个窗口一行**：开启时以 `bar_dt = 开启K线时间` 写一行；关闭时以
    **同一** (symbol, interval, bar_dt, div_type) 再写一次，`save_signal` 的
    ON CONFLICT 会原地刷新该行（message/ratio 等），于是「窗口时长」直接回查即可。
    """
    if not getattr(config, "SYS_SEGMENT_ENABLED", False):
        return
    try:
        # 幂等：复用 _seg_div_cache，同时确保窗口状态已按本轮裁决更新
        engine.check_segment_divergence()
        snap = dict(engine.seg_window())
    except Exception as exc:  # noqa: BLE001
        logger.exception("段背驰窗口快照失败: %s", exc)
        return

    with ctx.lock:
        prev = dict(ctx.seg_window_rec)
        ctx.seg_window_rec = snap

    if snap.get("revision") == prev.get("revision"):
        return                                  # 无迁移 → 不做任何事（不产生写入压力）

    _div = snap.get("div_type") or prev.get("div_type")
    _win_t = None
    if _div == SEG_TOP:
        _win_t = SEG_WIN_TOP
    elif _div == SEG_BOT:
        _win_t = SEG_WIN_BOT
    _opened = snap.get("opened_at") or prev.get("opened_at")
    if _win_t is None or _opened is None:
        return

    _lvl = "趋势" if snap.get("level") == "trend" else "盘整"
    _ratio = snap.get("ratio")
    _ratio_txt = f"{float(_ratio):.3f}" if _ratio is not None else "—"
    if snap.get("active"):
        _reason = "背驰段窗口开启"
        _msg = (f"{_reason}（{_lvl}）：离开段力度弱于进入段（面积比 {_ratio_txt}）。"
                f"窗口持续有效直至力度追平——按口径仅上图与入库，不推送")
    else:
        _dur = snap.get("duration_seconds")
        _dur_txt = ""
        if _dur is not None:
            _dur_txt = f"，历时 {int(_dur) // 3600}h{(int(_dur) % 3600) // 60}m"
        _reason = f"背驰段窗口关闭（{snap.get('close_reason') or '未知'}{_dur_txt}）"
        _msg = f"{_reason}：面积比 {_ratio_txt}"
    try:
        storage.save_signal(
            symbol, interval,
            {"div_type": _win_t,
             "div_level": snap.get("level") or "consolidation",
             "message": _msg,
             "ratio": _ratio},
            float(getattr(engine, "current_price", 0.0) or 0.0),
            _opened, pushed=False, source="realtime",
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("段背驰窗口落库失败: %s", exc)
        return
    logger.info("%s | %s %s | 开启于 %s", _reason, symbol, interval, _opened)


def _handle_segment_divergence(ctx: MonitorContext, symbol: str, interval: str,
                               bar, engine: ChanlunEngine) -> None:
    """段体系背驰 → 去重 → 入库 → 推送（2026-09-18，全栈审查 P1-1）。

    背景：段体系（线段/段中枢/段背驰）2026-09-18 落地时**只接了图表**——
    `engine.check_segment_divergence()` 全项目只有 chart.py 调用，`main.py` 零调用。
    于是 `SYS_SEGMENT_ENABLED=1` 后段体系只画图、零告警、零落库，与"三体系并列"
    的目标不符（方案文档 §2.3 明确要求段背驰是可推送的信号源之一）。

    链路口径与片区背离完全对齐：通道开关（seg_div_alert）→ 独立冷却 →
    统一预警闸门 → 落库（被挡下时仍入库，面板可见）→ 推送。

    ⚠️ 2026-09-22 修 P1-3（当下模式）：本函数此前**完全忽略** `sdiv.provisional`——
    引擎在离开段未确认（末段虚线段）时已把结果标为暂定，但载荷/入库/推送/图表四处
    全部丢弃该标记，导致「建立在没走完的线上的预判」被当成**板上钉钉的结论**：
    落库、写入 `last_alerted_bi` 记账、推送文案与确认信号毫无区别，且没有撤销链路、
    真正确认后也因去重键相同不再补发升级。现与段级买卖点链路对齐：
      · 暂定（provisional）→ **不落库、不记账**，只在 SEG_TENTATIVE_PUSH_ENABLED=1
        时即时推送（文案带「暂定·可能重绘」），并登记到暂定槽位；
      · 暂定消失/端点重锚 → 补发「已撤销」；
      · 同族暂定转确认 → 本次推送带「已确认」升级标记并清槽。
    暂定槽位与「段一买」（`_FAMILY_TWINS` 孪生）**共用**（同族侧），避免同一事件推两条。
    """
    # 门控放在最前：段体系默认关闭，关闭时连 check 都不做（引擎内部同样有门控）
    if not getattr(config, "SYS_SEGMENT_ENABLED", False):
        return
    tent_on = bool(getattr(config, "SEG_TENTATIVE_ENABLED", False))
    tent_push = tent_on and bool(getattr(config, "SEG_TENTATIVE_PUSH_ENABLED", False))
    try:
        sdiv = engine.check_segment_divergence()
    except Exception as exc:  # noqa: BLE001
        logger.exception("段背驰检测异常: %s", exc)
        return

    has_div = bool(getattr(sdiv, "has_divergence", False))
    kind = getattr(sdiv, "div_type", None) if has_div else None
    provisional = bool(getattr(sdiv, "provisional", False)) if has_div else False
    price = engine.current_price
    anchor = seg_div_anchor(engine, sdiv) if has_div else None
    side = _tent_side_div(kind) if has_div else None
    sig_price = seg_div_price(engine, sdiv) if has_div else None

    # ---- 暂定生命周期①：消失/移动 → 补发撤销 ----
    # ⚠️ 必须在「本轮无背驰」时**同样执行**——否则暂定背驰消失后撤销通知永远发不出去。
    if tent_on:
        for _side in _TENT_SIDES:
            _hit = (kind is not None and _side == side and anchor is not None)
            _prev = _tent_retract_stale(
                ctx, _side, src=_TENT_SRC_DIV,
                cur_key=_tent_key(_side, anchor) if _hit else None,
                cur_tent=(_tent_key(_side, anchor, sig_price)
                          if (_hit and provisional) else None),
                # 方案 A（2026-10-10）：本轮信号价，供「同一事件的呈现切换」判定
                # （段背驰 seg_top 价 87220 vs 段一卖 seg_sell1 价 86999 属同一事件）。
                cur_price=(sig_price if _hit else None))
            _tent_retract_notify(symbol, interval, _prev, price, push=tent_push, ctx=ctx)

    if not has_div:
        return

    result = seg_div_event_payload(sdiv)
    if result is None:
        return
    # 时间字段注入（2026-10-10 用户要求）：所有信号都要显示触发时间与信号K线时间。
    _inject_signal_time(result, engine, sdiv, bar, interval)

    # ---- 暂定生命周期②：暂定 → 不落库不记账；仅在开启暂定推送时即时推 ----
    # 「不落库」是本次修复的核心：暂定结论不得占用确认信号的去重键与历史记录。
    if provisional:
        # 启动时已存在的暂定背驰：永久跳过暂定推送；确认后仍走确认分支。
        if _startup_tentative_suppressed(ctx, kind, anchor):
            logger.debug("启动已存在的暂定背驰不补推：%s %s %s",
                         symbol, interval, kind)
            return
        if _in_startup_quiet():
            _note_startup_tentative(ctx, kind, anchor)
            logger.info("启动静默期：段背驰暂定不推送（记录后跳过）%s %s %s",
                        symbol, interval, kind)
            return
        _fresh = False
        if tent_on and side is not None and anchor is not None:
            _fresh, _displaced = _tent_register(
                ctx, side, src=_TENT_SRC_DIV,
                key=_tent_key(side, anchor),
                tent_key=_tent_key(side, anchor, sig_price),
                ptype=kind, anchor=anchor, price=sig_price,
                allow_new=segment_points.anchor_extreme_ok(
                    getattr(engine, "seg_list", None) or [], sdiv))
            # 顶替掉的可能正是族内「段一买」写的同族槽位 → 必须为它补发撤销
            _tent_retract_notify(symbol, interval, _displaced, price, push=tent_push, ctx=ctx)
        if _fresh:
            result["tentative_status"] = None
            logger.signal("★ 段背驰(暂定) | %s %s | %s | 信号价 %s",
                          symbol, interval, kind, sig_price)
            if tent_push and _alert_bot and _alert_loop:
                # ⚠️ **刻意不走 `_submit_and_mark_pushed`**（S-3）：暂定结论
                # **不落库**（见上「暂定 → 不落库不记账」），没有 `signals` 行可回写
                # `pushed`。其标识由紧邻的 `logger.signal("★ 段背驰(暂定) …")` 提供
                # （类型 + 标的 + 周期）—— 不给 `submit()` 加参数（会打爆测试里的假
                # AlertLoop，见 `AlertLoop.submit` 注释）。
                _alert_loop.submit(
                    _alert_bot.send_divergence_alert(
                        symbol, interval, result, price,
                        silent=_alert_silent(result)))
        else:
            logger.debug("段背驰(暂定) %s 同族槽位已存在同一事件，不重复推送", kind)
        return

    # ---- 暂定生命周期③：同族暂定 → 本次确认推送带「已确认」升级、清槽 ----
    _promoted = False
    if (tent_on and side is not None and anchor is not None
            and _tent_promote(ctx, side, _tent_key(side, anchor))):
        result["tentative_status"] = "confirmed"
        _promoted = True

    # 段背驰与段一买是孪生（只门控一侧 ⇒ 孪生破裂），必须同门控（2026-10-16 D2）。
    # 刚由暂定升级（_promoted）的点放行；非极值离开段且非升级 → 不产出（不落库不记账，
    # 故离开段变回极值后仍可产出）。
    if (not _promoted
            and not segment_points.anchor_extreme_ok(
                getattr(engine, "seg_list", None) or [], sdiv)):
        logger.debug("段背驰离开段非极值成段，不产出：%s %s", kind, symbol)
        return

    now = time.time()
    # 缺陷2 修复（2026-09-19）：锚定段提前算出，令段背驰侧也查 _family_conflict，
    # 与段买卖点侧对称——去重不再依赖「段背驰先于段买卖点执行」的固定顺序。
    seg_cd = int(getattr(config, "SEG_ALERT_COOLDOWN_SECONDS", 0))
    elapsed = ctx.alert_age(kind, now)
    blocked = ""
    if not bool(getattr(config, "SEG_DIV_PUSH_ENABLED", False)):
        # 2026-09-22（窗口/点分层）：段背驰**就是窗口** —— 用户拍板「窗口只上图不推送」。
        # 生产配置下离开段恒未确认、走上面的暂定分支，本分支根本不参与；但
        # feature_seq / 关暂定等配置下离开段可已确认，会走到这里，故必须设闸，
        # 否则「窗口不推送」形同虚设。开关置 1 可恢复旧的确认推送行为。
        blocked = "段背驰已改为窗口：只上图与入库，不推送"
    elif seg_cd > 0 and elapsed < seg_cd:
        blocked = f"冷却中（距上次 {elapsed:.0f}s / 阈值 {seg_cd}s）"
    elif not _channel_enabled(kind):
        blocked = f"{kind} 通道已关闭"
    elif not _interval_push_ok(interval):
        blocked = f"周期 {interval} 不在推送白名单（PUSH_INTERVAL_WHITELIST）"
    elif not _segtype_push_ok(kind):
        blocked = f"类型 {kind} 不在推送白名单（PUSH_SEGLIST_WHITELIST）"
    elif _family_conflict(ctx, f"div:{kind}", anchor):
        # 2026-09-22：段级孪生已拆除（窗口≠点），此分支对段级恒不命中；
        # 保留判据是为了兼容笔级风格的历史注释与将来复用。
        blocked = "同一事件的段一买/一卖已推送（段底背驰≡段一买 / 段顶背驰≡段一卖）"
    else:
        # 与背驰段/片区背离同款统一闸门（触发方式 + 预警品种范围）
        import price_alert  # noqa: PLC0415
        blocked = price_alert.alert_gate(symbol, "divergence")[1]
    should_push = not blocked

    # v16 归因（2026-10-01）：落库**之前**回填 confirm_source —— `_alert_silent()` 在
    # 下面的推送处才被调用，若等到那时算，本行的归因列永远是空。
    _attach_confirm(result)
    # v17 锚定键（2026-10-01）：离开段起点 —— 落库后配对可精确（坐实率不再靠近似）。
    result["anchor"] = anchor
    _safe_save(lambda result=result, should_push=should_push: storage.save_signal(
        symbol, interval, result, price, bar.dt,
        pushed=should_push, source="realtime"))
    if not should_push:
        logger.info("段背驰 %s 仅入库不推送（%s）：%s", kind, symbol, blocked)
        return

    # 2026-09-19：冷却时间与「锚定段」一并记账。锚定段 = 离开段的 start_dt，
    # 与段级第一类买卖点（段一买≡底背驰 / 段一卖≡顶背驰）共用同一把去重键，
    # 使两条链路可通过 _FAMILY_TWINS 相互识别、避免同一事件推两条。
    ctx.note_alert(kind, anchor, now)
    _mark_emitted(ctx, f"div:{kind}", anchor)
    logger.signal("★ 段背驰 | %s %s | %s | ratio=%s",
                  symbol, interval, kind, result["ratio"])
    if _alert_bot and _alert_loop:
        # 复用背驰段推送模板：段背驰与笔级背驰同属"背驰"语义，文案由 message 承载
        _alert_loop.submit(_alert_bot.send_divergence_alert(
            symbol, interval, result, price, silent=_alert_silent(result)))


# ------------------------------------------------- 段级六买卖点（2026-09-19）
def seg_div_anchor(engine, sdiv):
    """段背驰的**锚定键** = 离开段的 start_dt（与段级第一类买卖点共用去重键）。

    离开段下标由 `SegmentDivergenceResult.leave_seg_idx` 携带；段级一买/一卖就是
    该离开段的极值点，因此两侧必须用同一把键，`_FAMILY_TWINS` 的孪生去重才成立。
    取不到时返回 None（此时孪生去重退化为不判——宁可多推一条，也不因取数失败漏信号）。
    """
    idx = getattr(sdiv, "leave_seg_idx", -1)
    if not isinstance(idx, int) or idx < 0:
        return None
    try:
        segs = engine.seg_list
    except Exception:  # noqa: BLE001
        return None
    if idx >= len(segs):
        return None
    return getattr(segs[idx], "start_dt", None)


def seg_div_price(engine, sdiv):
    """段背驰的**信号价** = 离开段极值（底背驰取段低 / 顶背驰取段高）。

    与段一买/段一卖同口径（`segment_points.first_point` 取 leave_seg 极值），
    使族内两条链路算出的暂定键（含价位）完全一致、可以互相顶替而非并存。
    """
    idx = getattr(sdiv, "leave_seg_idx", -1)
    if not isinstance(idx, int) or idx < 0:
        return None
    try:
        segs = engine.seg_list
    except Exception:  # noqa: BLE001
        return None
    if idx >= len(segs):
        return None
    seg = segs[idx]
    try:
        return (float(seg.high) if getattr(sdiv, "div_type", None) == SEG_TOP
                else float(seg.low))
    except (AttributeError, TypeError, ValueError):
        return None


def seg_signal_dt(engine, res):
    """段级结果的「**信号K线时间**」＝ 该信号所锚定的那一段的终点 `end_dt`。

    与图上标记落点**同源**：`chartapi.serialize` / 面板回放都用段端点 end_dt 落标记，
    所以推送里显示它，用户才能把「图上的标记」与「收到的推送」对上是同一根。

    取数口径与 `seg_div_anchor` / `seg_div_price` 一致：
      · 段级买卖点（`SegPointResult`）：`seg_idx`（点位所在段的下标）；
      · 段背驰（`SegmentDivergenceResult`）：优先 `seg_idx`，回落到 `leave_seg_idx`
        （离开段的终点就是该背驰的极值所在根）。

    ⚠️ 一律容错返回 None（假引擎 / 假结果对象 / 下标越界）——模板层见 None 就跳过该行，
       绝不因时间取数失败而影响推送主链路（项目纪律：宁可少一行文案，不可丢信号）。
    """
    if res is None or engine is None:
        return None
    idx = getattr(res, "seg_idx", None)
    if idx is None:
        idx = getattr(res, "leave_seg_idx", -1)
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        return None
    segs = getattr(engine, "seg_list", None) or []
    if not 0 <= idx < len(segs):
        return None
    return getattr(segs[idx], "end_dt", None)


def fmt_dt(value) -> str | None:
    """时间值 → **北京时间** `YYYY-mm-dd HH:MM:SS` 文本；None 原样返回 None。

    ⚠️ **为什么转北京时间**（2026-10-11 用户提问「怎么知道触发到收到隔了多久」）：
    项目**内部**一律 naive UTC（MEMORY §8：DB / 日志 / 图表同口径），但
    **给人看的推送文案必须用北京时间** —— 用户拿它与手机上收到消息的时刻相减
    才是正确间隔；显示 UTC 会让用户**多算 8 小时**（实测：日志行首 `08:00:00`
    而推送写 `00:00 UTC`，两者本是同一刻）。
    这与项目既有惯例一致：生命周期通知（`_now_cn_str`）本来就是北京时间。

    ⚠️ **必须容错**：项目里大量单测用**假 bar**，其 `dt` / `last_dt` 是**字符串**
    （如 `"2026-09-18 12:00:00"`）而非 datetime ⇒ 直接 `.strftime()` 会抛
    `AttributeError`（实测 6 个既有测试因此炸）；且对字符串做 +8 毫无意义
    ⇒ 字符串一律**原样透传**。
    """
    if value is None:
        return None
    try:
        return (value + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, AttributeError):
        return str(value)


def _inject_signal_time(result: dict, engine, res, bar, interval: str) -> None:
    """给推送 payload 注入「触发时间 / 信号K线 / 距触发根数」（2026-10-10 用户要求）。

    用户原话：「所有信号都要显示触发时间，不然我都不知道他什么时候触发的，
    和我接收到信息的时间差了多少」。

      · `trigger_dt` —— 引擎判定并推送的**这一根**（`bar.dt`；心跳链路 bar 为 None
        时回落到引擎最后一根已收盘K线 `last_dt`）；
      · `signal_dt`  —— **结构给出信号的那一根**（段端点 end_dt，与图上标记同源）；
      · `bars_ago`   —— 前者距后者的根数（用户判断"信号有多旧"的关键数字）。

    ⚠️ 全程容错：时间值用 `fmt_dt`（字符串假 bar 也安全）；任何一步取不到就写 None，
       模板层（`alert._signal_time_line`）见 None 自动跳过该行
       —— 绝不因时间取数失败而中断推送主链路。
    """
    if not isinstance(result, dict):
        return
    _bar_dt = getattr(bar, "dt", None) or getattr(engine, "last_dt", None)
    _sig_dt = seg_signal_dt(engine, res)
    result["trigger_dt"] = fmt_dt(_bar_dt)
    result["signal_dt"] = fmt_dt(_sig_dt)
    result["bars_ago"] = None
    if _bar_dt is not None and _sig_dt is not None:
        try:
            _iv = float(interval_seconds(interval, default=60) or 60)
            result["bars_ago"] = round(
                (_bar_dt - _sig_dt).total_seconds() / _iv, 1)
        except (TypeError, ValueError, ZeroDivisionError, AttributeError):
            result["bars_ago"] = None


def _chart_only_seg_point(res) -> bool:
    """R123（2026-12-17 用户拍板）：**三买/三卖分型候选**只图上提示，不推送不落库。

    它们由 `_seg_fractal_third_candidate` 在「回试低点」处先报（`trigger_mode=fractal`），
    回试段成立后由结构侧 `third_point` 确认；候选只用于图上「三买(候选)+N根」与作废打×。
    盘整背驰候选（seg_cons_*）走另一条路（point_type 不在 SEG_POINT_TYPES → payload None）。
    """
    if res is None or not getattr(res, "has_signal", False):
        return False
    return (str(getattr(res, "trigger_mode", None)) == "fractal"
            and str(getattr(res, "point_type", "")) in (
                segment_points.SEG_BUY3, segment_points.SEG_SELL3))


def seg_point_event_payload(res) -> dict | None:
    """段级买卖点结果 → 入库/推送用的 result dict（**实时链路与 --scan 回放共用**）。

    与 seg_div_event_payload() 同款设计：抽成公共函数是为了让
    两条链路给出完全一致的 div_type / div_level / message，否则回放补出的历史信号与
    实时信号在面板上会呈现两种样子。
    """
    if not getattr(res, "has_signal", False):
        return None
    ptype = getattr(res, "point_type", None)
    if not ptype:
        return None
    # 2026-12-17（用户选 B）：**盘整背驰候选**（seg_cons_*，单中枢）不是买卖点 ⇒
    # 不产信号载荷、不落库、不推送（不入一卖/一买登记）。原文 27 课：第一个中枢后
    # 的背驰只能算盘整背驰，不是真正意义上的背驰。它只在图上显示「盘整背驰」提示。
    if str(ptype) not in segment_points.SEG_POINT_TYPES:
        return None
    # R123（2026-12-17 用户拍板）：三买/三卖**分型候选**只图上标「三买(候选)+N根」、
    # 作废打× —— 不产信号载荷、不落库、不推送（结构三买/三卖照常：trigger_mode 为空）。
    if _chart_only_seg_point(res):
        return None
    is_buy = bool(getattr(res, "is_buy", True))
    _res = bool(getattr(res, "resonance", False))
    _dir_cn = {"up": "上涨", "down": "下跌"}.get(
        getattr(res, "trend_move", None), "")
    _rlv = int(getattr(res, "resonance_level", None) or 2)
    _l3_sfx = "(第3层)" if _rlv == 3 else ""
    _prefix = (f"【多级别趋势共振{_l3_sfx}·{_dir_cn}】" if _res else "")
    _level = LEVEL_SEG_BUY if is_buy else LEVEL_SEG_SELL
    _result = {
        "div_type": ptype,
        # 面板「级别」列按 SIGNAL_LEVEL_CN 映射 → seg_buy=段买点 / seg_sell=段卖点
        "div_level": _level,
        # 多级别共振加强（2026-09-23）：本/高级别同为趋势、同向且信号方向一致
        "resonance": _res,
        "resonance_level": (_rlv if _res else None),
        "provisional": bool(getattr(res, "provisional", False)),
        # R31：fractal = 分型触发候选（结构确认前先推）；None = 结构触发。
        "trigger_mode": getattr(res, "trigger_mode", None),
        # R35：二买/三买、二卖/三卖重合标签（空=单一类型）。
        "overlap_points": list(getattr(res, "overlap_points", ()) or ()),
        "overlap_label": (
            "二买/三买重合" if is_buy and "seg_buy2" in (getattr(res, "overlap_points", ()) or ())
            else "二卖/三卖重合" if (not is_buy) and "seg_sell2" in (getattr(res, "overlap_points", ()) or ())
            else None),
        "message": f"{_prefix}{getattr(res, 'message', '') or ''}".strip(),
        "zs_zd": getattr(res, "zs_zd", None),
        "zs_zg": getattr(res, "zs_zg", None),
        "area_in": getattr(res, "area_in", 0.0),
        "area_out": getattr(res, "area_out", 0.0),
        "ratio": getattr(res, "ratio", None),
        "signal_price": getattr(res, "signal_price", None),
    }
    _attach_div_score(_result, res)
    return _result


def _seg_point_results(ctx: MonitorContext, engine):
    """取最近一轮的段级买卖点结果；引擎未推进则复用 ctx 缓存（同 _latest_results）。

    段级判定在引擎侧已有 _seg_bp_cache，此处缓存的意义与 cached_buy/cached_sell
    完全同构：让「收盘链路」与「心跳链路」拿到同一份结果对象，而不是各算一遍。
    """
    if (getattr(ctx, "cached_bar_dt", None) == engine.last_dt
            and (getattr(ctx, "cached_seg_buy", None) is not None
                 or getattr(ctx, "cached_seg_sell", None) is not None)):
        return ctx.cached_seg_buy, ctx.cached_seg_sell

    buy = sell = None
    try:
        buy = engine.check_segment_buy_point()
    except Exception as exc:  # noqa: BLE001
        logger.exception("段级买点检测异常: %s", exc)
    try:
        sell = engine.check_segment_sell_point()
    except Exception as exc:  # noqa: BLE001
        logger.exception("段级卖点检测异常: %s", exc)
    # 2026-09-21（代码审查报告 P1）：这两个缓存被 WS 收盘线程与心跳线程并发读写，
    # 而读侧 `_seg_point_results` 的判据 `cached_bar_dt == engine.last_dt` 与这里的
    # 三行写入是**非原子组合** —— 无锁时极端时序会读到「新 bar_dt + 旧 buy」的错配。
    # 与 P1-5 同款纪律：临界区内不做 IO（此三行是纯赋值）。
    with ctx.lock:
        ctx.cached_seg_buy, ctx.cached_seg_sell = buy, sell
        ctx.cached_bar_dt = engine.last_dt
    return buy, sell


def _bi_seg_relation(ctx: MonitorContext, res) -> tuple[str, int, str | None] | None:
    """段级信号 × 最近笔级信号 的关系 ——「笔段共振」判定（2026-09-29 用户拍板口径）。

    口径（用户 2026-09-29 确认）：
      · 两侧取**同一张图**（同 symbol+interval）的信号 —— 本图段级 vs 本图笔级。
        级别语义上是「本级别（段） vs 次级别代理（笔）」，正是可共振的那两级（非跨周期）。
      · 窗口 `BI_SEG_RESONANCE_BARS`（默认 5 根）：段级触发根与**最近一次笔级信号**
        触发根的根距 ≤ 窗口才参与判定（根距由 `_on_bar_close` 每根老化维护）。
      · 同向 → `("sync", bars, bi_type)`；反向 → `("conflict", bars, bi_type)`。

    ⚠️ 反向**不抑制**（用户拍板）：两条都是真实信号，抑制会丢信息 —— 只由推送文案
    给出「方向冲突」警示。实测反向并不罕见（±5 根内 5 例 / 8800 根，全是段级买 vs 笔级卖）。

    返回 None = 不参与判定（窗口外 / 尚无笔级信号 / 开关关闭）。
    """
    if not bi_seg_sync.enabled():
        return None
    return bi_seg_sync.classify(
        getattr(ctx, "last_bi_signal_ago", None),
        getattr(ctx, "last_bi_signal_side", None),
        getattr(ctx, "last_bi_signal_type", None),
        bool(getattr(res, "is_buy", True)),
    )


def _trend_gate_for_seg_point(engine: ChanlunEngine, ptype: str,
                                 bar_dt=None) -> tuple[bool, str]:
    """走势必完美门控：段级买卖点推送前复核走势类型/状态。

    返回 (放行?, 原因)。异常/无段中枢时**放行**（fail-open），门控只做减法不做加法。
    """
    if not bool(getattr(config, "TREND_GATE_ENABLED", True)):
        return True, ""
    pt = str(ptype or "")
    if not pt.startswith("seg_"):
        return True, ""
    try:
        from dataclasses import replace as _dc_replace

        import perfection
        import trend_type

        zss = [trend_type.zs_view(z, i) for i, z in enumerate(engine.seg_zs_list)]
        if not zss:
            return True, ""
        # 门控只看本级别（level 0）走势；高等级中枢的升级不改变原级别趋势
        trends = trend_type.build_trends_by_level(zss).get(0, [])
        if not trends:
            return True, ""
        # 一买/一卖本身就是段背驰事件：把当前背驰挂到最后一个走势，供门控识别
        if pt in ("seg_buy1", "seg_sell1"):
            want = "seg_bot" if pt == "seg_buy1" else "seg_top"
            trends[-1] = _dc_replace(
                trends[-1], state="diverged",
                divergence={"div_type": want, "t": bar_dt or getattr(engine, "last_dt", None)})
        ok, why = perfection.signal_gate(
            trends, pt, strict=bool(getattr(config, "TREND_GATE_STRICT", False)))
        return bool(ok), str(why)
    except Exception as exc:  # noqa: BLE001
        logger.warning("走势必完美门控异常（放行）：%s", exc)
        return True, f"门控异常已放行：{exc}"


def _attach_qjt_candidate(symbol: str, interval: str, ptype: str,
                           res, engine, payload: dict, *, bar_dt=None) -> None:
    """Phase 2/4：把段一/二/三类点提交给 QJT 后台确认（固定 log 口径，不推送）。

    v20（契约 §2）：额外传 `bar_dt`（父级信号 K 线时间）与 `level_payload`
    （当前 levelGraph 快照）给 `qjt.submit`，由 qjt 把 pending/confirmed/failed
    生命周期 upsert 到 `qjt_events`（手机端可回看"确认了没有"）。
    结果**只写日志/DB 状态**，不改变买卖点数量、不影响推送内容。
    """
    if payload is None:
        return
    try:
        import qjt
        if not qjt.enabled() or qjt.mode() == "off":
            return
        if ptype not in ("seg_buy1", "seg_sell1",
                         "seg_buy2", "seg_sell2",
                         "seg_buy3", "seg_sell3"):
            return
        anchor = getattr(res, "seg_start_dt", None)
        p_end = getattr(engine, "last_dt", None)
        if anchor is None or p_end is None:
            return
        direction = 1 if bool(getattr(res, "is_buy", True)) else -1
        level_payload = payload.get("levelGraph") if isinstance(payload, dict) else None
        holder = qjt.submit(symbol, interval, ptype, anchor, p_end, direction,
                            _nest_bars_provider(symbol, interval),
                            bar_dt=bar_dt, level_payload=level_payload)
        if holder is not None:
            payload.update(holder.payload())
            payload["qjtMode"] = qjt.mode()
            logger.info("QJT 候选 | %s %s | %s | 父锚 %s | 模式=%s",
                        symbol, interval, ptype, anchor, qjt.mode())
    except Exception as exc:  # noqa: BLE001
        logger.warning("QJT 候选提交异常（已忽略，不影响信号）：%s", exc)


def _attach_level_graph(symbol: str, interval: str, payload: dict) -> None:
    """Phase 1 LevelGraph：给段点 payload 附加级别图快照（**只读，不影响推送**）。

    不取网络、不建引擎、不改变买卖点数量；父/子级别未监控时只标 available=false。
    关闭开关：LEVEL_GRAPH_ENABLED=0。
    """
    if payload is None:
        return
    try:
        import level_graph
        if not level_graph.enabled():
            return
        chain = level_graph.chain_intervals()
        if not chain:
            return
        ctx_map = {}
        with contexts_lock:
            for iv in chain:
                c = contexts.get((symbol, iv))
                if c is not None:
                    ctx_map[iv] = c
        graph = level_graph.build(symbol, interval, ctx_map)
        graph_payload = graph.payload()
        payload.update(graph_payload)
        payload["levelGraphSummary"] = graph.summary()
        # v20（契约 §2）：同时落每个 (symbol, interval) 最新 LevelGraph 快照，
        # 供 H5/面板「级别图」展开（此前只能从推送文案看一行摘要）。
        # DB 写失败只 warning，不影响信号/推送。
        try:
            storage.save_level_snapshot(symbol, interval, graph_payload)
        except Exception as exc:  # noqa: BLE001
            logger.warning("级别图快照落库失败（已忽略，不影响信号）：%s", exc)
        logger.info("级别图 | %s", graph.summary())
    except Exception as exc:  # noqa: BLE001
        logger.warning("级别图快照异常（已忽略，不影响信号）：%s", exc)


def _attach_level_nested(symbol: str, interval: str, ptype: str,
                        engine, payload: dict) -> None:
    """Phase 2：给段点 payload 附加 level/nested 字段（**只读，不影响推送**）。"""
    _attach_level_graph(symbol, interval, payload)
    try:
        import level_context
        mode = level_context.gate_mode()
        if mode == "off" or payload is None:
            return
        lower = level_context.snapshot_from_engine(engine, interval, 0)
        parent_iv = level_context.parent_interval(interval)
        higher = None
        if parent_iv:
            with contexts_lock:
                hctx = contexts.get((symbol, parent_iv))
            heng = getattr(hctx, "engine", None) if hctx is not None else None
            if heng is not None:
                higher = level_context.snapshot_from_engine(heng, parent_iv, 1)
        st = level_context.nested_status(lower, higher, ptype)
        payload["level"] = 0
        payload["levelInterval"] = interval
        payload["nestedLevel"] = 1
        payload["nestedGateMode"] = mode
        payload.update(level_context.perfection_shadow(engine))
        payload.update({
            "nested": bool(st.get("nested")),
            "nestedReason": str(st.get("nestedReason") or ""),
            "higherInterval": st.get("higherInterval"),
            "higherTrendKind": st.get("higherTrendKind"),
            "higherTrendDirection": st.get("higherTrendDirection"),
            "higherTrendState": st.get("higherTrendState"),
        })
        if st.get("nested"):
            logger.info("区间套确认 | %s %s %s | %s", symbol, interval, ptype,
                        st.get("nestedReason"))
        elif mode == "log":
            logger.debug("区间套未确认 | %s %s %s | %s", symbol, interval, ptype,
                         st.get("nestedReason"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("区间套字段计算异常（已忽略，不影响信号）：%s", exc)


def _tent_active_unbroken(ctx: MonitorContext, side: str, src: str,
                          cur_extreme: float) -> dict | None:
    """同一方向已有暂定点且价格未越界 → 返回它；此时新点不应成立。

    用户 2026-11-11 口径：一段的有效点最多 1 个；旧点没被价格破坏，
    新点就不可能成立。结构重算/重锚不能用来制造新点。
    """
    with ctx.lock:
        prev = ctx.tentative_live.get(side)
        if not prev or prev.get("src") != src:
            return None
    px = prev.get("price")
    if px is None:
        return prev
    try:
        _a = float(px)
    except (TypeError, ValueError):
        return prev
    tol = abs(float(getattr(config, "SEG_POINT_BREAK_TOL_PCT", 0.0) or 0.0))
    broken = segment_points.point_broken(
        prev.get("ptype"), _a, cur_extreme, cur_extreme, tol_pct=tol)
    return None if broken else prev


def _run_seg_point_lifecycle(ctx: MonitorContext, symbol: str, interval: str,
                             bar, engine: ChanlunEngine, *,
                             results, src: str) -> None:
    """段级六买卖点（段一/二/三买 + 段一/二/三卖）→ 去重 → 入库 → 推送。

    背景（2026-09-19）：段体系此前只有「线段背驰」接了告警链路；买卖点维度缺失，
    段级结构只能画图、无法作为信号源。本函数补齐六类买卖点，链路口径与段背驰/
    片区背离完全对齐：体系与通道开关 → 独立冷却 → 统一预警闸门 → 落库（被挡下时
    仍入库，面板可见）→ 推送。

    去重分两层（缺一不可）：
      · **同类型同锚定段**：`ctx.alerted_bi(point_type) == 锚定段 start_dt`
        —— 锚定段（离开段 / 回调段 / 回试段）划分稳定后不再变化，同一买卖点
        只报一次；该记账在收盘链路无条件完成，心跳链路因此天然不会重复推。
      · **孪生事件族**：段一买 ≡ 段底背驰、段一卖 ≡ 段顶背驰（见 _FAMILY_TWINS），
        段背驰链路已推送过同一离开段时，本函数仅入库不推送。
    """
    # 门控由调用方（两个薄壳）负责 —— 严苛层与补全层**各有各的开关**，
    # 不能在这里统一判（否则关掉 SEG_BP_ENABLED 会连带关掉补全层）。


    # `results`：side → 该侧结果列表（按时间序）。中枢点每侧至多 1 条；
    # 补全点每侧可能**多条同时成立**（不同锚定段）⇒ 必须逐条走完
    # "暂定登记 → 去重 → 入库 → 推送"；只取"最近一个"会让更早的锚定段
    # 永远轮不到（与图上回放口径分裂）。
    _lists = {_s: list(results.get(_s) or []) for _s in _TENT_SIDES}
    # `current`：每侧"最新一条"，只供暂定槽位 / 撤销 / "坐实优先"判断使用。
    current = {_s: (_lists[_s][-1] if _lists[_s] else None)
               for _s in _TENT_SIDES}
    now = time.time()
    price = engine.current_price
    bar_dt = getattr(bar, "dt", None) or getattr(engine, "last_dt", None)
    tent_on = bool(getattr(config, "SEG_TENTATIVE_ENABLED", False))
    tent_push = tent_on and bool(getattr(config, "SEG_TENTATIVE_PUSH_ENABLED", False))
    # 「点」的推送策略（2026-09-22 用户政策：只推「点触发 + 点作废」）：
    # 与 tent_push（管**结构否证/重锚**类撤回，仍默认关闭）刻意分开——
    # 点触发/点作废是用户明确要看的两类通知。置 SEG_POINT_PUSH_ENABLED=0 可回到静默。
    point_push = tent_on and bool(getattr(config, "SEG_POINT_PUSH_ENABLED", True))
    # 点作废用的**最值**：买点看最新K线**最低价**、卖点看**最高价**——比收盘价灵敏，
    # 且与面板回放（`panels.data._replay_seg_point_history` 用 bar.high/low）同口径，
    # 否则「图上历史」与「实时推送」会各说各话。心跳链路 bar=None → 回落到引擎
    # 最后一根已收盘K线。
    _lb = bar if bar is not None else (
        engine.bars[-1] if getattr(engine, "bars", None) else None)
    _px_break = {
        "buy": float(getattr(_lb, "low", price) or price),
        "sell": float(getattr(_lb, "high", price) or price),
    }

    # ★ 过期越界信号拦截（2026-09-28 用户口径）—— 参数预取（循环外算一次）
    #   用户原话：「不是不再推『注定要撤』的信号 —— 如果这个信号距离当下时间不超过
    #   两根预警周期的K线（≤2），则可补推送。」
    #   ⇒ 只拦「**已越界 且 已过期**」的暂定信号；越界但新鲜的照推。
    _stale_bars = int(getattr(config, "SEG_POINT_STALE_BARS", 0) or 0)
    # ② **超龄静默**门槛（2026-10-10 方案 B）：与 ① 不同，**不看是否越界**，
    #    只看「信号根距当下多少根」。用于拦「卖点已过、价格回落、锚定价永不被
    #    反向越过」的僵尸暂定点（实测 5 天重推 29 次）。
    _max_age_bars = int(getattr(config, "SEG_POINT_MAX_AGE_BARS", 0) or 0)
    _break_tol = abs(float(getattr(config, "SEG_POINT_BREAK_TOL_PCT", 0.0) or 0.0))
    _iv_sec = float(interval_seconds(interval, default=60) or 60)

    def _keys_of(res):
        """(族规范键, 暂定键, 锚定段, 信号价)；res 无信号时全 None。

        2026-09-22：键改为**族规范形式**（`_tent_key`，只含族侧+锚+价位，不含信号类型名），
        使族内孪生的段背驰与段一买对同一事件算出同一把键——两条链路共用暂定槽位，
        既不会重复推送，也不会互相误判为「结构移动」而误发撤销。
        规则②（2026-09-20）：暂定键**追加价位**——末端虚线段端点被重锚时价位必变，
        那是另一个暂定事件，应撤旧推新。
        """
        if res is None or not getattr(res, "has_signal", False):
            return None, None, None, None
        _side = _tent_side_point(getattr(res, "point_type", None))
        if _side is None:
            return None, None, None, None
        _anchor = getattr(res, "seg_start_dt", None)
        _price = getattr(res, "signal_price", None)
        _base = _tent_key(_side, _anchor)
        _tent = (_tent_key(_side, _anchor, _price)
                 if getattr(res, "provisional", False) else None)
        return _base, _tent, _anchor, _price

    # ---- ★ 作废封锁的解除（口径 B，2026-09-27）：价格回到锚定侧 → 允许重建 ----
    # 必须排在「点作废判定」**之前**：本根若仍在越界侧，refresh 不会解封；
    # 本根若已回到锚定侧，则先解封、再由后面的 ② 重新登记并推送 —— 这正是
    # 用户要的「取消了又建立」。两侧判据共用同一把 `point_broken`，严格互补。
    if tent_on:
        _bh = float(getattr(_lb, "high", price) or price) if _lb is not None else None
        _blw = float(getattr(_lb, "low", price) or price) if _lb is not None else None
        _freed = _tent_dead_refresh(ctx, bar_high=_bh, bar_low=_blw)
        if _freed:
            logger.info("段级买卖点：价格回到锚定侧，解除已作废锚点的封锁 %d 个"
                        "（口径 B：买卖点允许反复取消又建立）", len(_freed))

    # ---- ★ 点作废（2026-09-22 窗口/点分层）：本层**唯一**以「破极值」为失效依据 ----
    # 一买/一卖是「点」：锚定在某价位上、宣称「此处是转折点」。价格越过该价位
    # （买点看跌破、卖点看升破）即这句断言的直接否证 → 立即作废 + 推送 + 该锚点
    # 记入「已作废」名单（**越界期间**封锁重建，价格回到锚定侧即解封 —— 口径 B）。
    # ⚠️ 与窗口的分工：窗口由力度定义，**破极值不关闭窗口**（创新极值＋力度衰竭
    #    正是背驰的成立条件）。用户报障的「顶分型被上破后一卖仍不消失」正是缺本段。
    # ⚠️ 必须放在生命周期①**之前**：先判作废、再判「消失/移动」——否则同一轮里已被
    #    价格否证的槽位会被 ① 当成「结构移动」重复发一条撤销通知。
    if tent_on:
        for side in _TENT_SIDES:
            # 规则边界（用户 2026-09-22）：**「坐实」与「打穿」同轮发生时，坐实优先**。
            # 若本轮该侧已产出**非暂定**信号（= 锚定段已坐实），则这次打穿属于**新段**
            # 的行情，不算作废 —— 该槽位随后会被 ③(_tent_promote)/① 正常清掉。
            # 不这样判的话，「段刚坐实的那一根恰好打穿锚点」会被误报成作废。
            _cur = current.get(side)
            if (_cur is not None and getattr(_cur, "has_signal", False)
                    and not getattr(_cur, "provisional", False)):
                continue
            _dead = _tent_break_check(ctx, side, src=src,
                                      cur_price=_px_break.get(side, price))
            _tent_retract_notify(symbol, interval, _dead, price, ctx=ctx,
                                 push=point_push, reason="price_break")

    # ---- 暂定生命周期①：消失/移动 → 补发撤销 ----
    # 同族键相同但价位变＝端点重锚（规则②）→ 撤旧推新；族键变＝结构否证，同样撤。
    # 2026-09-21（代码审查报告 P1）：读-判-删（pop）必须在**同一临界区**内完成，
    # 否则与另一线程的②/③路径交错会漏发撤销或重复撤销。锁内只做状态判定与删除，
    # 推送 submit 与日志移到锁外（遵守「临界区不做 IO」）。
    if tent_on:
        for side in _TENT_SIDES:
            _base, _tent, _anchor, _price = _keys_of(current[side])
            _prev = _tent_retract_stale(
                ctx, side, src=src,
                cur_key=_base, cur_tent=_tent, cur_price=_price,
                allow_structure=False)
            _tent_retract_notify(symbol, interval, _prev, price, push=tent_push, ctx=ctx)

    for side in _TENT_SIDES:
        _seen_res: set = set()
        for res in _lists[side]:
            if res is None or not getattr(res, "has_signal", False):
                continue
            ptype = getattr(res, "point_type", None)
            # 同一轮结果列表内去重（补全扫描偶发同一锚定段重复对象）：
            # 不改变“不同锚定段各报一次”的口径，只去掉完全重复的通知。
            _rk = (ptype, getattr(res, "seg_start_dt", None),
                   getattr(res, "signal_price", None))
            if _rk in _seen_res:
                continue
            _seen_res.add(_rk)
            payload = seg_point_event_payload(res)
            if payload is None:
                continue
            _attach_level_nested(symbol, interval, ptype, engine, payload)
            # QJT 生命周期在 **信号成功落库之后** 提交（见下方 save_signal 之后），
            # 避免"被过滤/去重/未落库的点"产生孤立的 qjt_events。
            # 笔段共振（2026-09-29）：本根段级信号与最近笔级信号的关系，写进 payload →
            # 推送文案标识 + 落库/下发用。**暂定分支与确认分支共用同一 payload 对象**，
            # 故只需在此注入一次（两处 `send_segment_point_alert` 都会带上）。
            _rel = _bi_seg_relation(ctx, res)
            if _rel is not None:
                payload["bi_seg_relation"], payload["bi_seg_bars"], payload["bi_seg_type"] = _rel
            anchor = getattr(res, "seg_start_dt", None)
            _base_key, _tent_key_v, _, _sig_price = _keys_of(res)

            # 缺陷3 修复（2026-09-19）：anchor（锚定段 start_dt）缺失则无法去重——
            # 下方 L1 判重会因 `anchor is not None` 短路、而 note_alerted_bi 仍写 None，
            # 造成每根K线重复入库+推送。Segment.start_dt 实际必填非空，此为纯防御：
            # anchor 为 None 时跳过该结果（不入库不推送），杜绝去重整体失效路径。
            if anchor is None:
                logger.warning("段级买卖点 %s 缺锚定段 start_dt，跳过（防御：否则去重失效）",
                               ptype)
                continue
            key = _base_key          # 暂定槽位键（族规范形式，与族内段背驰共用）
            provisional = bool(getattr(res, "provisional", False))
            # 暂定身份＝含价位的完整键（规则②：价位变＝端点重锚）；
            # tentative_live 另存不含价位的 base key 作「同族键」判定依据。
            tent_key = _tent_key_v

            # ---- ★ 时效拦截：两级门槛（2026-10-10 由 ① 扩展为 ①+②）----
            # 位置：本轮**作废判定之后**、新暂定登记之前 ⇒ 只拦"从未登记过"的，
            #       不影响「先撤后立」「坐实优先」等既有规则；两条门槛**只砍推送**，
            #       登记 / 去重 / 入库 / 图表渲染一律不受影响。
            # ① `SEG_POINT_STALE_BARS`（2026-09-28 用户口径）—— **已越界 且 已过期**才拦：
            #    越界但新鲜（≤ _stale_bars 根）照推（可能只是插针，值得看）。
            #    「是否已越界」复用本轮已算好的 `_px_break`（与作废判定同源的最值）。
            # ② `SEG_POINT_MAX_AGE_BARS`（2026-10-10 方案 B）—— **不看是否越界**，
            #    只看信号根距当下的根数。理由：一/二/三类**卖点**的信号价天然**高于**
            #    当前价，价格回落过程中**永远不会升破锚定价** ⇒ ① 的「已越界」前提
            #    永不成立 ⇒ 实测 BTCUSDT 4h 段一卖 5 天内每 4h 重推，累计 29 次。
            # 信号时间取**锚定段终点 end_dt** —— 与图上标记落点同源（serialize.py 同款）。
            # 🔴 六类同等、**不设类型豁免**（拦截条件里不得出现 point_type 白名单）。
            _sig_dt = seg_signal_dt(engine, res) if bar_dt is not None else None
            _bars_ago = None
            if _sig_dt is not None:
                try:
                    _bars_ago = (bar_dt - _sig_dt).total_seconds() / _iv_sec
                except (TypeError, AttributeError):
                    # 假对象 / 字符串时间（单测）/ 时区型不匹配 → 放弃根距计算，
                    # 但**保留** _sig_dt 供文案显示（时间字符串本身仍是有用信息）。
                    _bars_ago = None
            # 时间字段注入（2026-10-10 用户要求）：**所有**信号（暂定 / 已确认）都带
            # 「触发时间」与「信号K线时间」，用户据此判断"收到时已经晚了多少"。
            # ⚠️ 一律经 `fmt_dt` 容错 —— 单测的假 bar 里 `bar_dt` 是**字符串**。
            payload["trigger_dt"] = fmt_dt(bar_dt)
            payload["signal_dt"] = fmt_dt(_sig_dt)
            payload["bars_ago"] = (round(_bars_ago, 1) if _bars_ago is not None else None)
            # 2026-11-12：超龄门槛必须覆盖**已确认**信号。重启/断线回填时，
            # 旧 bar 上的已确认补全点会重新算出来；若只拦暂定，就会出现
            # “同一位置 8 小时后又推一次”的重复提醒（ETH 2085.11 / SOXL 69.79）。
            if (_max_age_bars > 0 and _bars_ago is not None
                    and _bars_ago > _max_age_bars):
                logger.info(
                    "段级买卖点 跳过「超龄」信号：%s %s | %s | 信号根 %s 距现在 "
                    "%.1f 根 > 门槛 %d 根（SEG_POINT_MAX_AGE_BARS）",
                    symbol, interval, ptype, _sig_dt, _bars_ago, _max_age_bars)
                continue
            if provisional and tent_on:
                _age_anchor_px = payload.get("signal_price")
                if _stale_bars > 0 and _bars_ago is not None and _age_anchor_px is not None:
                    _is_broken_now = segment_points.point_broken(
                        ptype, _age_anchor_px, _px_break["sell"], _px_break["buy"],
                        tol_pct=_break_tol)
                    if _is_broken_now and _bars_ago > _stale_bars:
                        logger.info(
                            "段级买卖点 跳过「过期越界」信号：%s %s | %s | 锚定价 %s 已被越过，"
                            "且距现在 %.1f 根 > 门槛 %d 根（SEG_POINT_STALE_BARS）",
                            symbol, interval, ptype, _age_anchor_px, _bars_ago, _stale_bars)
                        continue

            # ---- 暂定生命周期②：新暂定 → 即时推（不落库、不占确认去重键）----
            if provisional and tent_on:
                # 用户口径：同向旧点未被价格破坏时，新点不成立（结构重算不能制造新点）。
                _active = _tent_active_unbroken(
                    ctx, side, src, _px_break.get(side, price))
                if _active is not None:
                    logger.info("同一方向旧点未被破坏，新点不成立：%s %s %s "
                                "（旧点 %s，现价极值 %s）",
                                symbol, interval, ptype,
                                _active.get("price"), _px_break.get(side, price))
                    continue
                # 启动基线里已存在的暂定点：永久跳过暂定分支（不补推），确认后仍推确认点。
                if _startup_tentative_suppressed(ctx, ptype, anchor):
                    logger.debug("启动已存在的暂定点不补推：%s %s %s",
                                 symbol, interval, ptype)
                    continue
                # 启动/模式切换后的静默期：新形成的暂定点也不推，登记进 same set，
                # 避免静默期结束后又补推一批。
                if _in_startup_quiet():
                    _note_startup_tentative(ctx, ptype, anchor)
                    logger.info("启动静默期：%s %s %s 暂定不推送（记录后跳过）",
                                symbol, interval, ptype)
                    continue
                # 2026-09-21（代码审查报告 P1）：读-判-写必须在**同一临界区**内完成，
                # 否则与另一线程的撤销路径交错会重复推送或缺状态。锁内只做纯状态操作，
                # 日志与 `_alert_loop.submit` 移到锁外（遵守「临界区不做 IO」）。
                # 2026-09-22：改走共享原语 `_tent_register`，并回收它顶替掉的旧条目
                #（可能是族内段背驰写的同一事件槽位）—— 同 tent_key 时不算首次，不重复推。
                _fresh, _displaced = _tent_register(
                    ctx, side, src=src, key=key, tent_key=tent_key,
                    ptype=ptype, anchor=anchor, price=payload.get("signal_price"),
                    allow_new=segment_points.anchor_extreme_ok(
                        getattr(engine, "seg_list", None) or [], res))
                _tent_retract_notify(symbol, interval, _displaced,
                                     price, push=tent_push, ctx=ctx)
                if _fresh:
                    payload["tentative_status"] = None
                    logger.signal("★ 段级买卖点(暂定) | %s %s | %s | 信号价 %s",
                                  symbol, interval, ptype, payload.get("signal_price"))
                    # 2026-09-22：原实现此处不受任何推送开关约束（隐式常开）；现改由
                    # SEG_POINT_PUSH_ENABLED 显式管——用户政策「只推点触发+点作废」下默认开，
                    # 置 0 即可让段级买卖点的暂定点回到「只上图不推送」。
                    # 2026-11-15 R38：暂定点此前**绕过通道/总开关/触发方式/品种范围**，
                    # 关掉手机「推送总开关」或对应通道后仍会收到暂定推送。与确认分支
                    # 使用同一套闸门。
                    import price_alert  # noqa: PLC0415
                    _gate_ok, _gate_why = price_alert.alert_gate(
                        symbol, "divergence")
                    if not _gate_ok:
                        logger.info("段级买卖点(暂定) %s 仅上图不推送（%s）：%s",
                                    ptype, _gate_why, symbol)
                    elif not _channel_enabled(ptype):
                        logger.info("段级买卖点(暂定) %s 仅上图不推送（通道已关闭）：%s",
                                    ptype, symbol)
                    elif point_push and _alert_bot and _alert_loop:
                        _alert_loop.submit(_alert_bot.send_segment_point_alert(
                            symbol, interval, payload, price,
                            silent=_alert_silent(payload)))
                continue

            # ---- 暂定生命周期③：同族暂定 → 本次确认推送带「已确认」升级、清暂定 ----
            # 2026-09-21（代码审查报告 P1）：MonitorContext.tentative_live 的 docstring
            # 明确要求读写持 self.lock，此处原先裸访问。现改走共享原语 `_tent_promote`
            # （锁内 check-then-act，避免与另一线程的撤销路径交错后漏清/重复升级）。
            _promoted = _tent_promote(ctx, side, key)
            if _promoted:
                payload["tentative_status"] = "confirmed"

            # L1 去重：同一类型 + 同一锚定段只报一次（跨收盘/心跳两条链路共享）
            if ctx.alerted_bi(ptype) == anchor:
                logger.debug("段级买卖点 %s 同一锚定段已报过（%s），跳过", ptype, anchor)
                continue

            # 产出时极值性门控（2026-10-16 D2）：只拦首次产出（已产出者已被上方 L1 跳过）；
            # 被拦时**不落库、不记账**（故锚段变回极值后仍可产出）。
            # ⚠️ 与冷却/通道等"仅入库不推送"闸门**不同**：本门控是"点不存在"，不进 DB、不上图。
            # ⚠️ 刚由暂定升级（_promoted）的点放行 —— 它尚未进 L1 记账，若被门控会"静默消失"
            #    （槽位已被 promote 清掉、又无撤销通知），违背 D2"正常升级不抹除"。
            if (not _promoted
                    and not segment_points.anchor_extreme_ok(
                        getattr(engine, "seg_list", None) or [], res)):
                logger.debug("段级买卖点 %s 锚定段非极值成段，本次不产出：%s", ptype, symbol)
                continue

            cd = int(getattr(config, "SEG_BP_ALERT_COOLDOWN_SECONDS", 0))
            elapsed = ctx.alert_age(ptype, now)
            blocked = ""
            if cd > 0 and elapsed < cd:
                blocked = f"冷却中（距上次 {elapsed:.0f}s / 阈值 {cd}s）"
            elif not _channel_enabled(ptype):
                blocked = f"{ptype} 通道已关闭"
            elif not _interval_push_ok(interval):
                blocked = f"周期 {interval} 不在推送白名单（PUSH_INTERVAL_WHITELIST）"
            elif not _segtype_push_ok(ptype):
                blocked = f"类型 {ptype} 不在推送白名单（PUSH_SEGLIST_WHITELIST）"
            elif _family_conflict(ctx, f"seg_bp:{ptype}", anchor):
                blocked = "同一事件的段背驰已推送（段一买≡底背驰 / 段一卖≡顶背驰）"
            else:
                # 与背驰段/片区背离/段背驰同款统一闸门（触发方式 + 预警品种范围）
                import price_alert  # noqa: PLC0415
                blocked = price_alert.alert_gate(symbol, "divergence")[1]
            # 走势必完美门控（2026-11-08）：只拦严苛段级六类点
            if (not blocked
                    and bool(getattr(config, "TREND_GATE_ENABLED", True))):
                _tg_ok, _tg_why = _trend_gate_for_seg_point(engine, ptype, bar_dt)
                payload["trend_gate"] = None if _tg_ok else _tg_why
                if not _tg_ok:
                    _mode = str(getattr(config, "TREND_GATE_MODE", "block")).strip().lower()
                    if _mode == "log":
                        logger.info("走势必完美门控（仅记录，不拦截）：%s %s | %s | %s",
                                    symbol, interval, ptype, _tg_why)
                    else:
                        blocked = f"走势必完美门控：{_tg_why}"
            should_push = not blocked

            # 无论是否推送都落库，保证面板能看到完整序列（与笔级买卖点同口径）
            # v16 归因（2026-10-01）：与段背驰链路同款 —— 落库前先回填 confirm_source。
            _attach_confirm(payload)
            # v17 锚定键：锚定段起点（与段一买/一卖的去重键同源，天然可配对）。
            payload["anchor"] = anchor
            _sig_id = _safe_save(lambda payload=payload, should_push=should_push:
                                 storage.save_signal(
                                     symbol, interval, payload,
                                     payload.get("signal_price") or price, bar_dt,
                                     pushed=should_push, source="realtime"))
            # P0：只有**真正落库的信号**才提交 QJT 生命周期，避免孤立 qjt_events
            # （此前在过滤/去重前提交，导致研究统计里出现没有对应 signals 行的候选）。
            if _sig_id:
                _attach_qjt_candidate(symbol, interval, ptype, res, engine,
                                      payload, bar_dt=bar_dt)
            # 记账「该锚定段已处理」：即使被挡下也不再由心跳链路补推（笔级同语义）
            ctx.note_alerted_bi(ptype, anchor)

            if not should_push:
                logger.info("段级买卖点 %s 仅入库不推送（%s）：%s", ptype, symbol, blocked)
                continue

            ctx.note_alert_time(ptype, now)
            _mark_emitted(ctx, f"seg_bp:{ptype}", anchor)
            logger.signal("★ 段级买卖点 | %s %s | %s | 信号价 %s",
                          symbol, interval, ptype, payload.get("signal_price"))
            if _alert_bot and _alert_loop:
                _alert_loop.submit(_alert_bot.send_segment_point_alert(
                    symbol, interval, payload, price,
                    silent=_alert_silent(payload)))




def _traceback_mark_batch(symbol: str, interval: str,
                          bars: list, voided_sigs: list[dict]) -> None:
    """回溯标记（后台线程）：strict 口径回放，对账作废点，标 traceback=1。

    为什么是「回放」而非「临时建引擎 check 当前」：作废点对应的 strict 正确买卖点
    在「报出时刻之后」才被 strict 特征序列分型确认，只有逐根回放记录历史 strict 点
    才能对账命中（临时建引擎只 check 数据末尾，实测命中 0/8）。

    为什么后台线程：strict 回放约 100~150s（5000 根），同步会阻塞实时链路；
    回溯是「事后修正」，延迟可接受，故异步跑。
    """
    import segpoint_replay  # 局部导入
    saved_mode = str(getattr(config, "SEG_MODE", "race"))
    saved_strict = bool(getattr(config, "SEG_FEATURE_SEQ_STRICT", False))
    try:
        config.SEG_MODE = "feature_seq"
        config.SEG_FEATURE_SEQ_STRICT = True
        pts = segpoint_replay._replay_seg_point_history(
            symbol, interval, bars, keep_broken=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("回溯标记 strict 回放失败（忽略）: %s", exc)
        pts = []
    finally:
        config.SEG_MODE = saved_mode
        config.SEG_FEATURE_SEQ_STRICT = saved_strict
    for sig in voided_sigs:
        vtype = sig.get("div_type")
        try:
            vprice = float(sig.get("price") or 0)
        except (TypeError, ValueError):
            vprice = 0.0
        for p in pts:
            if p.get("div_type") != vtype:
                continue
            p2 = float(p.get("price") or 0)
            if vprice and abs(p2 - vprice) / vprice < 0.02:
                storage.save_signal(
                    symbol, interval,
                    {"div_type": vtype, "div_level": p.get("div_level"),
                     "message": "回溯（strict 结构重划后）",
                     "anchor": p.get("anchor")},
                    price=p2, bar_dt=p.get("bar_dt") or p.get("mark_dt"),
                    source="traceback", traceback=True)
                logger.warning("回溯标记: %s %s (%s) 价 %.2f（strict 结构）",
                               symbol, interval, vtype, p2)
                break


def _traceback_void_check(ctx, symbol: str, interval: str,
                          engine: ChanlunEngine) -> None:
    """回溯对账（v21 时间分层）：锚定段被 strict 重划消失 → 作废（voided=1）。

    只在 `SEG_LAYERED=1` 时启用。用「锚定段集合指纹」防抖 —— 段集合不变（未重划）时
    不查库；段重划发生在每笔结束（`seg_list` 重建），故本函数挂在段买卖点处理后。
    """
    # 判断引擎是否分层（实例级 seg_layered 优先，回退全局 config —— 与引擎 seg_list 同口径）
    _layered = (engine._seg_layered_override
                if engine._seg_layered_override is not None
                else bool(getattr(config, "SEG_LAYERED", False)))
    _layered = (_layered and engine._seg_mode_override is None
                and engine._seg_strict_override is None)
    if not _layered:
        return
    try:
        seg_starts = frozenset(
            s.start_dt.strftime("%Y-%m-%d %H:%M:%S") for s in engine.seg_list)
    except Exception:  # noqa: BLE001
        return
    if getattr(ctx, "_traceback_fp", None) == seg_starts:
        return
    ctx._traceback_fp = seg_starts
    try:
        active = storage.query_active_seg_signals(symbol, interval)
    except Exception as exc:  # noqa: BLE001
        logger.debug("回溯对账查询失败（忽略）: %s", exc)
        return
    voided_batch: list[dict] = []
    for sig in active:
        anchor = sig.get("anchor")
        if not anchor or anchor in seg_starts:
            continue
        if storage.mark_signal_voided(sig["id"]):
            logger.warning("回溯作废: %s %s (%s) 锚定段 %s 已被 strict 重划",
                           symbol, interval, sig.get("div_type"), anchor)
            voided_batch.append(sig)
    if voided_batch:
        # 回溯标记（后台线程）：strict 回放对账，标 traceback=1。不阻塞实时链路。
        _bars = list(engine.bars)
        threading.Thread(
            target=_traceback_mark_batch,
            args=(symbol, interval, _bars, voided_batch),
            name=f"traceback-{symbol}-{interval}", daemon=True,
        ).start()


def _handle_segment_points(ctx: MonitorContext, symbol: str, interval: str,
                           bar, engine: ChanlunEngine) -> None:
    """【严苛六类 · 门控壳】段级六买卖点 → 去重 → 入库 → 推送。

    实现体（暂定点五步生命周期 / 作废封锁与解封 / 去重 / 落库 / 推送闸门）已抽到
    `_run_seg_point_lifecycle`，与**补全层**（`_handle_fill_points`）共用同一套原语。
    本函数只负责三件事：严苛体系门控、取数、槽位标识（`src="bp"`）。

    🔴 抽出后行为与抽出前**逐行等价**：`layer="seg_bp"`、无额外推送策略、
    族键仍是 `seg_bp:*` —— 段级买卖点自身的口径一字未改。
    """
    if not getattr(config, "SYS_SEGMENT_ENABLED", False):
        return
    if not getattr(config, "SEG_BP_ENABLED", True):
        return
    _b, _s = _seg_point_results(ctx, engine)
    # R123：三买/三卖分型候选只图上提示 —— 不进实时生命周期（不推送/不落库/不占暂定槽位）
    if _chart_only_seg_point(_b):
        _b = None
    if _chart_only_seg_point(_s):
        _s = None
    _run_seg_point_lifecycle(
        ctx, symbol, interval, bar, engine,
        results={"buy": [_b] if _b is not None else [],
                 "sell": [_s] if _s is not None else []},
        src=_TENT_SRC_BP)
    # 回溯对账（v21）：锚定段被 strict 重划 → 作废。防抖在函数内（段集合指纹）。
    _traceback_void_check(ctx, symbol, interval, engine)


def _channel_enabled(stype: str | None) -> bool:
    """改进一（2026-09-11）：信号类型 → 通道开关查询。

    开关只控制**推送**；落库与图表标记不受影响。未列入 SIGNAL_ALERT_COL 的
    类型（二买/二卖）无开关，维持旧行为始终推送。读设置失败按放行处理
    （预警配置异常不得静默吞掉信号）。
    """
    col = SIGNAL_ALERT_COL.get(stype or "")
    if not col:
        return True
    try:
        return bool(storage.get_alert_settings().get(col, 0))
    except Exception:  # noqa: BLE001
        return True


# ------------------------------------------------ 段信号质量过滤（2026-09-23 回测驱动）
def _csv_set(raw: str) -> frozenset:
    return frozenset(x.strip() for x in (raw or "").split(",") if x.strip())


def _interval_push_ok(interval: str | None) -> bool:
    """周期白名单：空 = 不限；否则仅白名单内周期才推送。"""
    wl = _csv_set(getattr(config, "PUSH_INTERVAL_WHITELIST", ""))
    return (not wl) or (interval in wl)


def _segtype_push_ok(div_type: str | None) -> bool:
    """信号类型白名单：空 = 不限；否则仅白名单内类型才推送。"""
    wl = _csv_set(getattr(config, "PUSH_SEGLIST_WHITELIST", ""))
    return (not wl) or (div_type in wl)


# 确认强度阶梯（2026-10-01 改造）：**有序**，越靠前越强，只取最强一档。
# 为什么改：原实现是四个布尔量的 `or` ——
#   ① 无法归因「到底是哪一项让它响的」；
#   ② 回测实测这四档**无一有正面证据**，其中 `resonance` **显著负向**
#      （245 笔 均R −0.264、t=−3.65）⇒ 等价于「让最差的一档响得最响」。
#      ✅ **2026-10-01 用户拍板：已把 resonance 移出 `ALERT_LOUD_SOURCES`**（降为只归因、不点亮）。
# ⚠️ 顺序即强度，改动本元组须同步 `_confirm_source()` 的分支顺序（有测试守护）。
_CONFIRM_LADDER: tuple[str, ...] = (
    "nest",            # 跨周期次级别确认（按需嵌套监测，待接入）
    "bi_seg_sync",     # 笔段共振（同图 段级 × 笔级）
    "tentative",       # 本级别「暂定 → 坐实」
    "resonance",       # 多级别共振（同图嵌套）—— 已证负向 ⇒ **10-01 起已从 ALERT_LOUD_SOURCES 移除、不再点亮**，此处**仅为归因**（confirm_source 仍记 resonance）
)


def _confirm_source(payload: dict) -> str | None:
    """返回**最强的一档**确认来源；`None` = 无任何确认（纯预判）。

    这是强度阶梯改造的核心产出：把「为什么这条响」变成**单值**，
    替代原来 `or` 在一起、无法归因的写法。
    本函数是纯读取，不做任何判定 —— 是否"点亮"由 `_alert_silent` 比对
    `config.ALERT_LOUD_SOURCES` 决定。
    """
    if payload.get("nest_status") == "confirmed":
        return "nest"
    if payload.get("bi_seg_relation") == "sync":
        return "bi_seg_sync"
    if payload.get("tentative_status") == "confirmed":
        return "tentative"
    if payload.get("resonance"):
        return "resonance"
    return None


def _attach_confirm(payload: dict) -> str | None:
    """算出**最强确认来源**并**回填**到 payload，供落库归因（schema v16）。

    为什么需要它：`_alert_silent()` 的调用时机在**落库之后**（`silent=` 参数），
    若只在那一刻算，`confirm_source` 永远赶不上落库。故必须在落库前先算一次。

    ⚠️ **纯归因、不参与判定** —— 是否"点亮"仍由 `ALERT_LOUD_SOURCES` 在
    `_alert_silent()` 里决定。本函数只做两件事：调 `_confirm_source()`、写回 dict。
    回填幂等（同 payload 多次调用结果相同），非 dict 输入直接跳过（返回 None）。
    """
    if not isinstance(payload, dict):
        return None
    src = _confirm_source(payload)
    payload["confirm_source"] = src
    return src


def _loud_sources() -> frozenset[str]:
    """允许「放弃静默」的确认来源集合（`config.ALERT_LOUD_SOURCES`，逗号分隔）。"""
    raw = str(getattr(config, "ALERT_LOUD_SOURCES", "") or "")
    return frozenset(x.strip() for x in raw.split(",") if x.strip())


def _alert_silent(payload: dict) -> bool:
    """即时性优先的"轻/响"分级（2026-09-23 用户方案A；2026-10-01 改**强度阶梯**）。

    暂定(预判)信号的**最强确认来源**若落在 `config.ALERT_LOUD_SOURCES` 内 → 正常响铃；
    否则（无确认，或来源未在白名单）→ 静默轻提示（Telegram 禁用提示音，消息照发）。
    非暂定（已确认）信号一律正常响；`ALERT_PROVISIONAL_SILENT=0` 时一律响（旧行为）。

    改造首步「**只加归因、零行为变化**」：`ALERT_LOUD_SOURCES` 的默认值刻意与改造前
    的四个 `or` 项逐字等价（`zone_overlap`/`resonance`/`bi_seg_relation=sync`/`tentative=confirmed`），
    且 `zone_confirmed`/`nest` 只归因不点亮 —— 故**既有测试断言全部不需要改动**。
    """
    if not getattr(config, "ALERT_PROVISIONAL_SILENT", True):
        return False
    if not payload.get("provisional"):
        return False                       # 已确认信号一律正常响
    src = _confirm_source(payload)
    if src is None:
        return True                        # 无任何确认 ⇒ 静默轻提示
    return src not in _loud_sources()


def _handle_bi_tentative(ctx: MonitorContext, symbol: str, interval: str,
                         bar, engine: ChanlunEngine, current: dict) -> None:
    """笔级买卖点的**暂定生命周期**（2026-09-29，镜像段级三段式）。

    ## 背景（实测）
      笔级买卖点 **100% 都锚在末笔**上，而末笔恒为未确认（`provisional=True`）
      ⇒ 笔级信号天生是「暂定」性质；但旧实现当确认信号推（**落库 + 记账**），
      锚定笔后来被重新划分时（实测 29.8%）**不会有任何跟进** —— 推了就没下文。

    ## 三段式（顺序与 `_handle_segment_points` **严格一致**，不可调换）
      ⓪ 解封：价格回到锚定侧 → 允许同一点重新登记（口径 B：允许反复取消又建立）
      ① 点作废：锚定价位被越过（**唯一**以「破极值」为失效依据的判定）
      ② 消失/移动：锚定笔被重新划分或键变化 → 补发「已撤销（结构否证）」
      ③ 新暂定：登记 + **即时推**（静默），**不落库、不占确认去重键**
      （④ 坐实升级：由 `_handle_side_point` 的非暂定分支调 `_tent_promote` 完成）

    ## 为什么要独立成函数
      `_handle_side_point` 只在**有信号**时被调用；而 ⓪①② 必须**每根K线**都跑 ——
      「信号消失」正是锚定笔被重新划分那一刻，恰恰是必须回收的时刻。

    ⚠️ 槽位用 `bi_buy`/`bi_sell`，与段级 `buy`/`sell` **严格隔离**（见 `_TENT_SIDES_BI`）。
    ⚠️ 全程 `getattr` 容错：单测用假引擎/假结果时取不到新属性即跳过（回到旧行为）。
    """
    if not bool(getattr(config, "BI_POINT_TENTATIVE_ENABLED", True)):
        return
    tent_push = bool(getattr(config, "BI_POINT_TENTATIVE_PUSH_ENABLED", True))
    price = float(getattr(bar, "close", 0.0) or 0.0)
    _hi = float(getattr(bar, "high", price) or price)
    _lo = float(getattr(bar, "low", price) or price)

    def _res_of(side: str):
        return current.get("buy" if side == "bi_buy" else "sell")

    def _keys_of(res, side: str):
        """(族规范键, 暂定键, 锚定笔, 信号价)；无信号时全 None。"""
        if res is None or not getattr(res, "has_signal", False):
            return None, None, None, None
        _anchor = getattr(res, "bi_sdt", None)
        if _anchor is None:
            return None, None, None, None
        _px = getattr(res, "signal_price", None)
        _base = _tent_key(side, _anchor)
        _tent = (_tent_key(side, _anchor, _px)
                 if getattr(res, "provisional", False) else None)
        return _base, _tent, _anchor, _px

    # ---- ⓪ 作废封锁的解除（口径 B）：价格回到锚定侧 → 允许重建 ----
    # 必须排在①**之前**：本根仍在越界侧则不解封；已回到锚定侧则先解封、
    # 再由③重新登记并推送 —— 即用户要的「取消了又建立」。
    _freed = _tent_dead_refresh(ctx, bar_high=_hi, bar_low=_lo)
    if _freed:
        logger.info("笔级买卖点：价格回到锚定侧，解除已作废锚点的封锁 %d 个"
                    "（口径 B：买卖点允许反复取消又建立）", len(_freed))

    # ---- ① 点作废：价格越过锚定价位（买看跌破、卖看升破）----
    # 规则边界：**「坐实」与「打穿」同轮发生 ⇒ 坐实优先**（同段级）。
    for side in _TENT_SIDES_BI:
        _cur = _res_of(side)
        if (_cur is not None and getattr(_cur, "has_signal", False)
                and not getattr(_cur, "provisional", False)):
            continue
        _dead = _tent_break_check(
            ctx, side, src=_TENT_SRC_BI_BP,
            cur_price=(_lo if side == "bi_buy" else _hi))
        _tent_retract_notify(symbol, interval, _dead, price, ctx=ctx,
                             push=tent_push, reason="price_break",
                             system="笔系统")

    # ---- ② 消失/移动 → 补发撤销（结构否证：锚定笔被重新划分）----
    for side in _TENT_SIDES_BI:
        _base, _tent, _anchor_bi, _bp_px = _keys_of(_res_of(side), side)
        _prev = _tent_retract_stale(ctx, side, src=_TENT_SRC_BI_BP,
                                    cur_key=_base, cur_tent=_tent,
                                    cur_price=_bp_px)
        _tent_retract_notify(symbol, interval, _prev, price, ctx=ctx,
                             push=tent_push, system="笔系统")

    # ---- ③ 新暂定 → 登记 + 即时推（不落库、不占确认去重键）----
    for side in _TENT_SIDES_BI:
        _res = _res_of(side)
        if _res is None or not getattr(_res, "has_signal", False):
            continue
        if not getattr(_res, "provisional", False):
            continue
        _base, _tent, _anchor, _px = _keys_of(_res, side)
        if _tent is None:
            continue
        _is_buy = side == "bi_buy"
        _stype = getattr(_res, "buy_type" if _is_buy else "sell_type", None)
        _fresh, _displaced = _tent_register(
            ctx, side, src=_TENT_SRC_BI_BP, key=_base, tent_key=_tent,
            ptype=_stype, anchor=_anchor, price=_px)
        _tent_retract_notify(symbol, interval, _displaced, price, ctx=ctx,
                             push=tent_push, system="笔系统")
        if not _fresh:
            continue
        logger.signal("★ 笔级买卖点(暂定) | %s %s | %s | 信号价 %s",
                      symbol, interval, _stype, _px)
        # 通道门控（2026-10-07 修复）：笔级暂定此前**只受 config 开关控制、
        # 完全绕过 `_channel_enabled`** ⇒ 面板关闭 buy1/buy2/buy3/sell1/sell2/sell3
        # 后仍持续推送（用户实测根因）。此处补上，与段级暂定对齐
        # （_handle_segment_points 的 `elif not _channel_enabled(ptype)`）。
        # 登记 / 去重已在上面完成，开关**只拦推送**。
        _chan = tent_push and _channel_enabled(_stype)
        if tent_push and not _chan:
            logger.info("笔级暂定 %s 不推送（%s 通道已关闭）：仅登记不推送",
                        _stype, SIGNAL_ALERT_COL.get(_stype or "", "-"))
        if _chan and _alert_bot and _alert_loop:
            _fn = getattr(_alert_bot,
                          "send_buy_point_alert" if _is_buy
                          else "send_sell_point_alert")
            _alert_loop.submit(_fn(symbol, interval, _res,
                                   silent=_alert_silent(_res)))


# ---------------------------------------------------------------- 买卖点信号
def _handle_side_point(ctx: MonitorContext, symbol: str, interval: str,
                       bar, engine: ChanlunEngine,
                       result=None, is_buy: bool = True) -> None:
    """买点（一/二/三买）或卖点（一/二/三卖）→ 去重 → 入库 → 推送。

    P0-2（2026-09-10 匹配度报告）：原 _handle_buy_point 泛化为买卖对称，
    字段名（buy_type/sell_type）、落库（save_buy_signal/save_sell_signal）、
    推送（send_buy_point_alert/send_sell_point_alert）按 is_buy 分派。

    result 由调用方传入（已算好），避免重复计算。
    """
    side_cn = "买" if is_buy else "卖"
    try:
        if result is None:
            result = (engine.check_buy_point() if is_buy
                      else engine.check_sell_point())
    except Exception as exc:  # noqa: BLE001
        logger.exception("%s点检测异常: %s", side_cn, exc)
        return

    if not result["has_signal"]:
        return

    stype = result.get("buy_type" if is_buy else "sell_type")
    bi_key = result.get("bi_sdt")
    kind = f"{'buy' if is_buy else 'sell'}:{stype}"

    # ---- 笔级暂定生命周期（2026-09-29，对齐段系统）----
    # ① 暂定（锚定末笔尚未被后续走势确认）→ 由 `_handle_bi_tentative` 走**暂定推**
    #    通道（即时推、静默、**不落库、不占确认去重键**、可坐实/可作废）。
    #    此处直接返回：否则同一信号会被推两次，并被当确认信号落库（= 旧行为）。
    if (bool(getattr(config, "BI_POINT_TENTATIVE_ENABLED", True))
            and bool(result.get("provisional"))):
        return
    # ② 非暂定（锚定笔已被确认）→ 若此前登记过同族暂定，本次即「暂定→确认」**升级**：
    #    清槽 + 打标记，供推送文案显示「已确认」。
    _bi_side = _tent_side_bi(is_buy)
    if _tent_promote(ctx, _bi_side, _tent_key(_bi_side, bi_key)):
        # 结果对象不可写时忽略（不影响主链路）；用 suppress 保持 except-pass 的 lint 清洁
        with contextlib.suppress(Exception):
            result.tentative_status = "confirmed"
    save_fn = storage.save_buy_signal if is_buy else storage.save_sell_signal
    alert_fn = ("send_buy_point_alert" if is_buy else "send_sell_point_alert")

    # 去重：同一笔只报一次（买卖点类信号不受冷却时间限制，但同一笔去重）
    if ctx.alerted_bi(stype) == bi_key:
        logger.info("同一笔已报过%s点（%s），跳过", side_cn, stype)
        return

    # P0-3：一买≡底背驰 / 一卖≡顶背驰，孪生链路已推过则不再重复
    if _family_conflict(ctx, kind, bi_key):
        logger.info("同族信号（%s背驰）已推送过该笔（%s），跳过%s点推送",
                    "底" if is_buy else "顶", bi_key, side_cn)
        _mark_emitted(ctx, kind, bi_key)
        _safe_save(lambda: save_fn(
            symbol, interval, result,
            result.get("signal_price") or engine.current_price,
            bar.dt, pushed=True, source="realtime",
        ))
        return

    # 改进一（2026-09-11）：一买/一卖/三买/三卖各有独立开关；
    # 2026-09-15：再并入统一闸门（触发方式 + 预警品种），与背驰/心跳链路同一份语义。
    # 任一挡下都仍然入库（面板可见），只是 pushed 如实置 False。
    import price_alert  # noqa: PLC0415
    chan_on = _channel_enabled(stype)
    blocked = "" if not chan_on else price_alert.alert_gate(symbol, "divergence")[1]
    chan_on = chan_on and not blocked
    # 无论是否推送都落库，保证面板能看到完整序列
    sig_id = _safe_save(lambda: save_fn(
        symbol, interval, result, result.get("signal_price") or engine.current_price,
        bar.dt, pushed=chan_on, source="realtime",
    ))

    ctx.note_alerted_bi(stype, bi_key)
    _mark_emitted(ctx, kind, bi_key)

    if not chan_on:
        logger.info("%s点信号仅入库不推送（%s）：%s", side_cn, stype,
                    blocked or f"{SIGNAL_ALERT_COL.get(stype, '-')} 通道已关闭")
        return

    st_cn = SIGNAL_TYPE_CN.get(stype, stype)
    logger.signal(
        "★ 检测到%s点 %s | %s | %s | 中枢 %.4f~%.4f | 信号价 %.4f",
        side_cn, st_cn, symbol, interval, result["zs_zd"] or 0,
        result["zs_zg"] or 0, result.get("signal_price") or 0,
    )

    if _alert_bot and _alert_loop:
        # P0-4：同样加保护，DB 异常不得影响推送链路
        _submit_and_mark_pushed(
            symbol, interval, bar.dt,
            getattr(_alert_bot, alert_fn)(symbol, interval, result),
            sig_id=sig_id,
        )


# 兼容旧调用名（tests/其他模块若有引用不致断链）
_handle_buy_point = _handle_side_point


# ---------------------------------------------------------------- 健康检查与微信告警
# 每次心跳采集资源/状态指标，按规则触发企业微信群机器人推送（WECOM_WEBHOOK_URL）。
# 状态（连续超阈值计数 + 告警冷却）用模块级 dict 维护，跨心跳周期保留。
_health_state = {
    "cpu_high_streak": 0,       # CPU 连续超阈值次数
    "mem_high_streak": 0,       # 内存连续超阈值次数
    "last_alert_ts": 0.0,       # 上次告警时间戳（冷却用）
    "summary_count": 0,         # 心跳计数（定期汇总用）
}


def _health_check_once() -> None:
    """采集资源/状态指标并按规则触发微信告警（heartbeat_loop 每次心跳调用一次）。

    规则：① error_flag=1（重连耗尽等硬异常）→ 告警；② CPU 连续超阈值 N 次 → 告警；
    ③ 内存连续超阈值 N 次 → 告警。告警带冷却，避免同一条反复刷屏。
    """
    if not config.WECOM_WEBHOOK_URL:
        return
    health = storage.get_monitor_health() or {}
    pid = health.get("pid")
    cpu = metrics.cpu_percent(pid)
    mem = metrics.memory_mb(pid)

    alerts: list[str] = []

    # error_flag（重连耗尽等硬异常）
    if health.get("error_flag"):
        alerts.append(f"🚫 进程异常：{health.get('error_message', '')[:100]}")

    # CPU 连续超阈值
    if cpu is not None:
        if cpu >= config.HEALTH_CPU_THRESHOLD:
            _health_state["cpu_high_streak"] += 1
        else:
            _health_state["cpu_high_streak"] = 0
        if _health_state["cpu_high_streak"] >= config.HEALTH_CPU_CONSECUTIVE:
            alerts.append(
                f"🔥 CPU 过高：{cpu:.1f}%（阈值 {config.HEALTH_CPU_THRESHOLD:.0f}%，"
                f"连续 {_health_state['cpu_high_streak']} 次）"
            )

    # 内存连续超阈值
    if mem is not None:
        if mem >= config.HEALTH_MEM_MB_THRESHOLD:
            _health_state["mem_high_streak"] += 1
        else:
            _health_state["mem_high_streak"] = 0
        if _health_state["mem_high_streak"] >= config.HEALTH_MEM_CONSECUTIVE:
            alerts.append(
                f"🧠 内存过高：{mem:.0f} MB（阈值 {config.HEALTH_MEM_MB_THRESHOLD:.0f} MB，"
                f"连续 {_health_state['mem_high_streak']} 次）"
            )

    if not alerts:
        return

    now = time.time()
    if now - _health_state["last_alert_ts"] < config.HEALTH_ALERT_COOLDOWN:
        return
    _health_state["last_alert_ts"] = now
    text = "\n".join(alerts)
    logger.signal("★ 健康告警：%s", text.replace("\n", " | "))
    send_webhook(
        config.WECOM_WEBHOOK_URL, text,
        webhook_type="wecom", title="缠论监控健康告警",
    )


def _health_summary_once() -> None:
    """定期推送「系统正常运行」存活摘要（可选，HEALTH_SUMMARY_EVERY>0 时启用）。"""
    if config.HEALTH_SUMMARY_EVERY <= 0 or not config.WECOM_WEBHOOK_URL:
        return
    _health_state["summary_count"] += 1
    if _health_state["summary_count"] < config.HEALTH_SUMMARY_EVERY:
        return
    _health_state["summary_count"] = 0
    health = storage.get_monitor_health() or {}
    pid = health.get("pid")
    cpu = metrics.cpu_percent(pid)
    mem = metrics.memory_mb(pid)
    ws = health.get("ws_status", "") or "unknown"
    lines = ["✅ 系统正常运行", f"进程：pid={pid}，WS={ws}"]
    if cpu is not None:
        lines.append(f"CPU：{cpu:.1f}%")
    if mem is not None:
        lines.append(f"内存：{mem:.0f} MB")
    for _key, ctx in list(contexts.items()):
        if ctx.engine is not None:
            st = ctx.engine.status()
            lines.append(
                f"{ctx.symbol}@{st['interval']}：{st['bi_count']}笔/{st['valid_zs_count']}中枢"
                f"，价 {st['price']:.4f}"
            )
    send_webhook(
        config.WECOM_WEBHOOK_URL, "\n".join(lines),
        webhook_type="wecom", title="缠论监控状态",
    )


# ------------------------------------------------------- 监控列表热加载
def desired_targets() -> tuple[list[tuple[str, str]], list[str]]:
    """期望的监控列表 `([(symbol, interval), ...] 已排序, 因超上限被丢弃的 symbol)`。

    Phase 0（2026-09-16）：数据源改为 monitor_intervals ⋈ monitor_symbols
    （品种级开关 ∧ 周期级开关），同一品种可返回多个周期组合。
    表里**一行都没有**时才回退到 config.MONITOR_SYMBOLS / config.SYMBOL，并把结果回写
    进表（面板才有可管理的行）。注意不能用「没有启用的行」当回退条件：那样用户把最后
    一个标的停用后，进程会以为没配置，又回退把默认标的加回来跑，表现为"停而不止"。
    """
    if not storage.list_monitor_symbols():
        for s in config.parse_monitor_symbols():
            storage.upsert_monitor_symbol(s, config.INTERVAL, enabled=True)
    rows = storage.get_enabled_interval_targets()
    cap = int(config.MAX_MONITOR_SYMBOLS)
    dropped: list[str] = []
    if cap > 0:
        # 上限按**品种**计：同一品种的多个周期要么全保留、要么全丢弃
        seen: set[str] = set()
        kept: list[dict] = []
        for r in rows:
            sym = r["symbol"]
            if sym not in seen:
                if len(seen) >= cap:
                    dropped.append(sym)
                    continue
                seen.add(sym)
            kept.append(r)
        if dropped:
            logger.warning("监控交易对超过上限 %d 个，忽略 %s",
                           cap, ",".join(sorted(set(dropped))))
        rows = kept
    out: list[tuple[str, str]] = []
    for r in rows:
        iv = (r.get("interval") or config.INTERVAL).strip()
        if iv not in config.SUPPORTED_INTERVALS:
            logger.warning("交易对 %s 的周期 %r 不受支持，回退为 %s",
                           r["symbol"], iv, config.INTERVAL)
            iv = config.INTERVAL
        out.append((r["symbol"], iv))
    out.sort()
    return out, sorted(set(dropped))


def _mark_startup_baseline(ctx: MonitorContext) -> int:
    """启动基线（2026-10-17 用户口径「摒弃历史信号」）。

    把**启动时已经存在**的当下信号记入去重状态（`alerted_bi` / `emitted`），
    使它们在后续心跳/收盘链路的 L1 去重里被直接跳过 —— **不推送、不落库、不碰图表**。

    口径：
      · 启动后第一根**新收盘** K 线的锚点与基线不同 ⇒ 正常推送（"包含监控开启瞬间"）；
      · **暂定信号不进基线**（2026-10-17 用户口径「刚确认的也推」）：启动时是暂定、
        启动后确认（同一锚点）时，走「暂定→确认」升级并推送；
      · 只标记「当下仍有效」的信号（`has_signal=True`）：已经消失的历史信号本就不会推；
      · 任何一步失败都降级为「不标记」（宁可多推，不可漏推 —— 与 dedup_state 同向）。

    返回标记条数（供日志观测）。
    """
    if not bool(getattr(config, "ALERT_STARTUP_BASELINE", True)):
        return 0
    engine = getattr(ctx, "engine", None)
    if engine is None:
        return 0

    n = 0

    def _mark(ptype, anchor, family: str, *, note: bool = True,
              provisional: bool = False) -> None:
        nonlocal n
        if not ptype or anchor is None:
            return
        # 2026-10-17 用户口径「刚确认的也推」：**暂定信号不进基线** ——
        # 启动时是暂定、启动后确认（同一锚点）时，走「暂定→确认」升级并推送。
        # 历史暂定的噪音由既有 `SEG_POINT_MAX_AGE_BARS` / 超龄门槛拦截。
        if provisional:
            # 2026-11-09：启动时已存在的暂定点不推、也不登记；记录后永久跳过
            # 暂定分支（否则静默期一过会补推），确认后仍走确认分支。
            _note_startup_tentative(ctx, ptype, anchor)
            return
        if note:
            ctx.note_alerted_bi(str(ptype), anchor)
        _mark_emitted(ctx, f"{family}:{ptype}", anchor)
        n += 1

    # ---- 笔级背驰 + 笔级买卖点（与 _latest_results 同源，命中缓存）----
    try:
        div, buy, sell = _latest_results(ctx, engine)
    except Exception:  # noqa: BLE001
        logger.debug("启动基线：笔级三算失败（忽略）", exc_info=True)
        div = buy = sell = None
    if isinstance(div, dict) and div.get("has_divergence"):
        _mark(div.get("div_type"), div.get("last_bi_sdt"), "div",
              provisional=bool(div.get("provisional", False)))
    for _res, _attr, _fam in ((buy, "buy_type", "buy"), (sell, "sell_type", "sell")):
        if _res is not None and getattr(_res, "has_signal", False):
            _mark(getattr(_res, _attr, None), getattr(_res, "bi_sdt", None), _fam,
                  provisional=bool(getattr(_res, "provisional", False)))

    # ---- 段背驰（窗口：只有族键 _mark_emitted，无 alerted_bi L1）----
    try:
        sdiv = engine.check_segment_divergence()
        if getattr(sdiv, "has_divergence", False):
            _mark(getattr(sdiv, "div_type", None), seg_div_anchor(engine, sdiv),
                  "div", note=False,
                  provisional=bool(getattr(sdiv, "provisional", False)))
    except Exception:  # noqa: BLE001
        logger.debug("启动基线：段背驰盘点失败（忽略）", exc_info=True)

    # ---- 段级六类买卖点 ----
    try:
        for _res in (engine.check_segment_buy_point(),
                     engine.check_segment_sell_point()):
            if (_res is not None and getattr(_res, "has_signal", False)
                    and str(getattr(_res, "point_type", ""))
                    in segment_points.SEG_POINT_TYPES
                    and not _chart_only_seg_point(_res)):
                _mark(getattr(_res, "point_type", None),
                      getattr(_res, "seg_start_dt", None), "seg_bp",
                      provisional=bool(getattr(_res, "provisional", False)))
    except Exception:  # noqa: BLE001
        logger.debug("启动基线：段级六类盘点失败（忽略）", exc_info=True)

    if n:
        logger.info("启动基线：已标记 %d 条启动前信号（不推送）%s@%s",
                    n, ctx.symbol, ctx.interval)
    return n


def _build_context(symbol: str, interval: str, *,
                   init_timeout: int | None = None,
                   init_retries: int | None = None) -> MonitorContext | None:
    """建引擎 + 回补历史。失败返回 None（不抛），由调用方登记退避。

    热加载路径必须"单个标的失败不影响其它"，否则一个写错的代码会拖死整个同步循环。

    task-11：`init_timeout`/`init_retries` 由启动/热加载路径传入更短的 REST 超时，
    让主源故障时快速换源；不传则保持旧行为（None → build_engine 默认 15s×3）。
    本函数只读写**本 ctx** 与线程本地 SQLite 连接，可安全并发（由启动并行化使用）。
    """
    ctx = MonitorContext(symbol=symbol, interval=interval)
    # M-3（2026-10-02）：重启后回填去重状态，避免"刚推过的事件重启后又推一遍"。
    # 失败一律降级为不回填（宁可重复、不可漏推）。
    if config.DEDUP_STATE_ENABLED:
        dedup_state.restore(
            ctx, max_age_hours=config.DEDUP_STATE_MAX_AGE_HOURS,
            tentative_max_age_hours=config.DEDUP_TENTATIVE_MAX_AGE_HOURS)
    try:
        ctx.engine = init_engine(symbol, interval,
                                 timeout=init_timeout, retries=init_retries)
        backfill(ctx, timeout=init_timeout, retries=init_retries)
    except (DataFeedError, ValueError) as exc:
        logger.error("监控标的 %s @ %s 初始化失败: %s", symbol, interval, exc)
        return None
    except Exception as exc:  # noqa: BLE001  # 循环内兜底：任何异常都不该冒泡
        logger.exception("监控标的 %s @ %s 初始化异常", symbol, interval)
        _ = exc
        return None
    _safe_save(lambda c=ctx: storage.save_status(c.symbol, c.interval,
                                                 c.engine.status()))
    # 2026-10-17 用户口径「摒弃历史信号」：把启动时已存在的当下信号记入去重
    # （只记账、不推送、不落库）；启动后新收盘 K 线产生的新信号不在基线里，正常推。
    _mark_startup_baseline(ctx)
    return ctx


def _init_contexts_parallel(
    pairs: list[tuple[str, str]],
    *,
    reason: str = "启动",
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """并发初始化监控组合（task-11：启动并行化 + 快速失败）。纯 IO/CPU 混合，可单测。

    返回 `(ok_pairs, deferred_pairs)`：
      · ok_pairs      —— 成功建好上下文、已写入模块级 `contexts`；
      · deferred_pairs —— 超时/失败的组合（调用方登记 `_init_fail` 由热加载线程重试）。

    为什么用「阶段总 deadline」而不是无限等：
      n 个组合 / w workers 分 ceil(n/w) 波，每波最多 STARTUP_INIT_TIMEOUT 秒；
      到期仍未完成的记 WARNING 跳过（后台重试），**绝不把启动拖成分钟级**。
    线程池在退出时 `shutdown(wait=False, cancel_futures=True)`：还在跑的任务
      最多再耗掉它自己的 REST 超时（默认 5s×1），不会阻塞主启动流程。
      为此本函数**不用** `with ThreadPoolExecutor(...)`（它的 __exit__ 会 wait 全部线程）。
    """
    if not pairs:
        return [], []
    workers = max(1, min(STARTUP_INIT_WORKERS, len(pairs)))
    waves = (len(pairs) + workers - 1) // workers
    phase_budget = STARTUP_INIT_TIMEOUT * max(1, waves)
    submitted_at = time.monotonic()
    logger.info("%s初始化：%d 个组合并发启动（%d workers，单组合超时 %.0fs，"
                "阶段预算 %.0fs，REST %.0fs×%d 次）",
                reason, len(pairs), workers, STARTUP_INIT_TIMEOUT,
                phase_budget, STARTUP_REST_TIMEOUT, STARTUP_REST_RETRIES)
    executor = ThreadPoolExecutor(max_workers=workers,
                                  thread_name_prefix="init-ctx")
    futures: dict = {}
    submitted: dict = {}
    ok_pairs: list[tuple[str, str]] = []
    deferred: list[tuple[str, str]] = []
    deadline = submitted_at + phase_budget
    try:
        for pair in pairs:
            fut = executor.submit(
                _build_context, pair[0], pair[1],
                init_timeout=STARTUP_REST_TIMEOUT,
                init_retries=STARTUP_REST_RETRIES)
            futures[fut] = pair
            submitted[fut] = time.monotonic()
        for fut, pair in futures.items():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("监控组合 %s @ %s 初始化超时（>%.0fs），跳过并在后台重试",
                               pair[0], pair[1], STARTUP_INIT_TIMEOUT)
                deferred.append(pair)
                continue
            try:
                ctx = fut.result(timeout=min(STARTUP_INIT_TIMEOUT, remaining))
            except FutureTimeoutError:
                logger.warning("监控组合 %s @ %s 初始化超时（>%.0fs），跳过并在后台重试",
                               pair[0], pair[1], STARTUP_INIT_TIMEOUT)
                deferred.append(pair)
                continue
            except Exception:  # noqa: BLE001  # _build_context 已兜底，这里防线程池异常
                logger.exception("监控组合 %s @ %s 并发初始化异常", pair[0], pair[1])
                deferred.append(pair)
                continue
            cost = time.monotonic() - submitted[fut]
            if ctx is None:
                deferred.append(pair)
                logger.warning("监控组合 %s @ %s 初始化失败（%.1fs），稍后重试",
                               pair[0], pair[1], cost)
                continue
            with contexts_lock:
                contexts[(pair[0], pair[1])] = ctx
            ok_pairs.append(pair)
            logger.info("组合就绪 %s @ %s（%.1fs）", pair[0], pair[1], cost)
    finally:
        # 不阻塞启动：取消尚未开始的排队任务，正在跑的线程由自身 REST 超时自然收敛
        with contextlib.suppress(Exception):
            executor.shutdown(wait=False, cancel_futures=True)
    _log_alert_channels_state()
    logger.info("%s初始化完成：%d/%d 就绪，%d 个待后台重试，耗时 %.1fs",
                reason, len(ok_pairs), len(pairs), len(deferred),
                time.monotonic() - submitted_at)
    return ok_pairs, deferred


def _timed_on_kline_close(kline: dict) -> None:
    """包一层计时：收盘回调超过 0.5s 时记录，用于定位阻塞其他周期收盘的慢回调。"""
    _t0 = time.monotonic()
    try:
        on_kline_close(kline)
    finally:
        _cost = time.monotonic() - _t0
        if _cost >= 0.5:
            _k = kline.get("k", {})
            logger.info(
                "收盘回调耗时 %.2fs：%s@%s",
                _cost, _k.get("s"), _k.get("i"),
            )


def _resubscribe_feeds() -> None:
    """按当前 contexts 的周期分组重建 WS 订阅。

    必须先 stop 旧连接再建新的：一条组合流只能带一个 interval，改周期等于换流；
    不关旧连接会留下僵尸订阅继续回调，表现为"已经删除的标的还在推信号"。
    """
    global _feeds
    for f in _feeds:
        try:
            f.stop()
        except Exception:  # noqa: BLE001
            logger.exception("停止旧数据源异常（继续重建订阅）")
    _feeds = []
    by_interval: dict[str, list[str]] = {}
    with contexts_lock:
        for ctx in contexts.values():
            by_interval.setdefault(ctx.interval, []).append(ctx.symbol)
    for iv in sorted(by_interval):
        syms = sorted(by_interval[iv])
        feed = build_data_feed(_timed_on_kline_close, on_status)
        feed.subscribe_kline(syms, iv)
        feed.start()
        _feeds.append(feed)
        logger.info("WS 订阅已重建 | %s | %s", iv, ",".join(syms))


def sync_monitor_targets(force: bool = False) -> dict:
    """把 monitor_intervals 表的改动落到运行时：新增 / 删除 / 改周期（按组合）。

    Phase 0：diff 粒度从 symbol 变为 (symbol, interval)——同品种改周期=
    旧组合移除+新组合加入（changed_iv 仍按品种汇总，仅用于展示与通知文案）。
    幂等且默认零开销：期望与当前一致时直接返回 `{"changed": False}`。
    返回 `{"changed", "added", "removed", "changed_iv", "deferred", "dropped"}`，
    其中 added / removed / deferred 均为 (symbol, interval) 二元组列表。
    失败退避：某组合建引擎失败后 `MONITOR_INIT_RETRY_SECONDS` 内不再重试
    （否则热加载会每 5 秒为一个不存在的代码打一次网络，白耗 IP 权重）。
    """
    now = time.monotonic()
    # P2-12：非阻塞闸门。网络（建引擎 / 重建 WS）虽在闸门内进行，但闸门**不阻塞**：
    # 并发触发直接跳过本次、下轮补上。单调用方（定时循环）行为不变；即便未来新增
    # 「手动立即同步」，它也不会被别人的网络 I/O 卡住——消除「锁内慢 I/O 阻塞他人」。
    if not _sync_lock.acquire(blocking=False):
        return {"changed": False, "added": [], "removed": [],
                "changed_iv": [], "deferred": [], "dropped": []}
    try:
        desired, dropped = desired_targets()
        want = set(desired)
        with contexts_lock:
            current = set(contexts.keys())          # {(symbol, interval), ...}
        removed_pairs = sorted(current - want)
        added_pairs = sorted(want - current)
        # changed_iv（同品种改周期）：removed/added 的同品种交叉，纯展示用
        add_by_sym: dict[str, list[str]] = {}
        for s, iv in added_pairs:
            add_by_sym.setdefault(s, []).append(iv)
        changed_iv = [{"symbol": s, "from": iv_from, "to": iv_to}
                      for s, iv_from in removed_pairs
                      for iv_to in add_by_sym.get(s, [])]
        deferred_pairs = [p for p in added_pairs
                          if now < _init_fail.get(p, 0.0)]
        due_pairs = [p for p in added_pairs if p not in set(deferred_pairs)]
        if not (removed_pairs or due_pairs or dropped or deferred_pairs or force):
            return {"changed": False, "added": [], "removed": [],
                    "changed_iv": [], "deferred": [], "dropped": dropped}

        for p in removed_pairs:
            with contexts_lock:
                contexts.pop(p, None)
        added: list[tuple[str, str]] = []
        for s, iv in due_pairs:
            # task-11：热加载与启动共用"快速失败"参数（主源故障时几秒内换源，
            # 而不是让面板新增的标的在 OKX 上卡 45s）；失败仍走 _init_fail 退避。
            ctx = _build_context(s, iv,
                                 init_timeout=STARTUP_REST_TIMEOUT,
                                 init_retries=STARTUP_REST_RETRIES)
            if ctx is None:
                _init_fail[(s, iv)] = now + max(
                    1, int(config.MONITOR_INIT_RETRY_SECONDS))
                deferred_pairs.append((s, iv))
                continue
            _init_fail.pop((s, iv), None)
            with contexts_lock:
                contexts[(s, iv)] = ctx
            added.append((s, iv))
            logger.info("★ 热加载：已加入监控 %s @ %s（引擎 %d 根K线）",
                        s, iv, ctx.engine.status().get("bars", 0))
        for c in changed_iv:
            logger.info("★ 热加载：%s 周期 %s → %s",
                        c["symbol"], c["from"], c["to"])
        if removed_pairs:
            logger.info("★ 热加载：已移出监控 %s",
                        ",".join(f"{s}@{iv}" for s, iv in removed_pairs))

        if added or removed_pairs or changed_iv or force:
            _resubscribe_feeds()
        return {"changed": True, "added": added, "removed": removed_pairs,
                "changed_iv": changed_iv,
                "deferred": sorted(set(deferred_pairs)),
                "dropped": dropped}
    finally:
        _sync_lock.release()


def monitor_sync_loop() -> None:
    """守护线程：按 `MONITOR_SYNC_SECONDS` 轮询监控列表变化，让面板改动免重启生效。

    `<=0` 表示关闭热加载（退回旧的"改完必须重启"行为），此时线程直接退出。
    """
    every = int(config.MONITOR_SYNC_SECONDS)
    if every <= 0:
        logger.info("监控列表热加载已关闭（MONITOR_SYNC_SECONDS<=0），改动需重启生效")
        return
    logger.info("监控列表热加载已启用，轮询间隔 %ds", every)
    while True:
        time.sleep(every)
        if storage.is_monitor_stop_requested():
            continue          # 停止流程正在收尾，不做订阅重建
        try:
            info = sync_monitor_targets()
        except Exception:  # noqa: BLE001  # 同步失败下一轮重试，绝不拖垮心跳/主流程
            logger.exception("监控列表热加载异常（下一轮重试）")
            continue
        if info.get("changed") and (info.get("added") or info.get("removed")
                                    or info.get("changed_iv")):
            lines = [f"{s} @ {iv} 已加入" for s, iv in info["added"]
                     if (s, iv) in contexts]
            for c in info["changed_iv"]:
                lines.append(f"{c['symbol']} 周期 {c['from']}→{c['to']}")
            for s, iv in info["removed"]:
                lines.append(f"{s} @ {iv} 已移出")
            try:
                _lifecycle_notice(
                    "监控列表已自动更新",
                    "\n".join(lines)
                    + f"\n当前共 {len(contexts)} 个监控组合（品种×周期）")
            except Exception:  # noqa: BLE001
                logger.exception("热加载通知推送异常（不影响监控）")


# ---------------------------------------------------------------- 模式
# 信号类推送通道（用于启动自检：全关时必须显式告警，否则会静默无声）
_SIGNAL_ALERT_KEYS = (
    "buy1_alert", "sell1_alert", "buy2_alert", "sell2_alert",
    "buy3_alert", "sell3_alert", "div_alert", "seg_div_alert",
    "seg_bp_alert",
)


def _log_alert_channels_state() -> list[str]:
    """启动时打印一次「哪些推送通道开着」。

    2026-11-24 报障「最近都不弹预警」根因：11-15 的一次全量写入把
    buy1/sell1/div/resonance 等通道写成了 0，之后十几天**一条信号都不推**，
    而日志里没有任何提示。这里补一条显式自检：全关 → WARNING 级。
    返回已开启的通道名列表（供测试断言）。
    """
    try:
        st = storage.get_alert_settings()
    except Exception as exc:  # noqa: BLE001
        logger.debug("读取推送通道设置失败（忽略）: %s", exc)
        return []
    on = [k for k in _SIGNAL_ALERT_KEYS if bool(st.get(k))]
    if not on:
        logger.warning(
            "★ 所有信号推送通道均已关闭（buy/sell/背驰/片区/共振/段点）——"
            "只会收到价格与生命周期通知；如需预警请在设置页开启")
    else:
        logger.info("信号推送通道已启用 %d/%d：%s",
                    len(on), len(_SIGNAL_ALERT_KEYS),
                    ", ".join(k.replace("_alert", "") for k in on))
    if str(st.get("trigger_mode") or "") == "price":
        logger.warning(
            "★ 预警触发方式 = 仅价格（trigger_mode=price）：背驰/买卖点类推送会被拦下；"
            "如需信号预警请改为 both/divergence")
    return on


def _consume_resume_mark_once() -> int:
    """环境恢复标记 → 立即对所有组合强制对账（R81）。

    单独成函数便于单测；返回本轮强制对账的组合数。
    ⚠️ 心跳间隔默认 300s，靠心跳消费标记最坏要等 5 分钟 —— 恢复对账等不起，
    所以另起 10s 轮询线程专门消费它。
    """
    mark = env_clock.read_resume_mark()
    if not mark:
        return 0
    env_clock.clear_resume_mark()
    gap = float(mark.get("gap") or 0.0)
    logger.warning("★ 收到环境恢复标记（挂起 %.0f 秒，来源 %s），立即强制对账",
                   gap, mark.get("source"))
    done = 0
    for _key, ctx in list(contexts.items()):
        if ctx.engine is None:
            continue
        try:
            reconcile(ctx, force=True)
            done += 1
        except Exception as exc:  # noqa: BLE001
            logger.exception("环境恢复后的强制对账失败: %s", exc)
    return done


def resume_watch_loop() -> None:
    """每 10s 检查一次「环境刚恢复」标记；有则立即强制对账。"""
    while True:
        try:
            _consume_resume_mark_once()
        except Exception as exc:  # noqa: BLE001  守护线程绝不退出
            logger.debug("恢复标记检查失败（忽略）: %s", exc)
        time.sleep(10)


def heartbeat_loop() -> None:
    """心跳：打印状态 + **对账自愈**（原 P0-1 的核心）。

    旧实现只打印日志，对断连期间的K线缺口毫无感知，
    引擎会在陈旧数据上继续运行且不报错。
    """
    # I3/D1（2026-09-11）：信号表定期清理。prune_signals 原只在 init_db 调一次，
    # 对长期不重启的监控进程（_docker/无头部署尤其）完全不生效，signals 只增不删。
    # 用 monotonic 计时每 24h 调一次（不依赖 wall clock，避免系统改时间误触发）。
    last_prune = time.monotonic()
    prune_interval = 24 * 3600
    # P1-6（2026-09-17）：WAL 定期 checkpoint。三进程长驻、连接从不 close，
    # 自动 checkpoint 实际永不触发（实测 db 0.22MiB / wal 4.12MiB）。1 小时一次，
    # TRUNCATE 模式把 -wal 截断到 0，真正把空间还回去。
    last_wal_ckpt = time.monotonic()
    wal_ckpt_interval = 3600
    # 2026-09-29：**首轮不等 HEARTBEAT_SECONDS**（旧实现先 sleep 300s）。两个原因：
    #  ① 新进程在跑完首轮前，`main_hb` 行仍是**上一个进程**的时间戳 —— 看门狗重启宽限
    #     只有 60s，会把它判成 LOST_HUNG 并连环杀掉（实测每 ~2 分钟杀一次，监控起不来）。
    #     根治办法是让它尽快写出属于自己的心跳行（diagnose 侧另有 pid 归属校验兜底）。
    #  ② 启动后要等整整一个心跳周期才做首次对账，断流缺口白白多留 5 分钟。
    # 之后每轮之间仍按 HEARTBEAT_SECONDS 间隔。
    _first_round = True
    while True:
        if not _first_round:
            time.sleep(config.HEARTBEAT_SECONDS)
            # 错开整分钟收盘：心跳每 5 分钟一次，若启动时刻落在整分钟前后，
            # 心跳里的对账/预警检查会与 1m/5m/15m K 线收盘线程争用 GIL 与
            # 磁盘/网络，实测可把收盘回调推迟 5~7 秒。这里把启动时刻挪到
            # 每分钟的 :20~:40，给收盘回调留出窗口。
            _now = time.time()
            _sec = _now % 60
            if _sec < 20 or _sec > 40:
                _target = (int(_now // 60) + (1 if _sec > 40 else 0)) * 60 + 20
                _wait = _target - _now
                if _wait > 0:
                    time.sleep(min(_wait, 45))
        _first_round = False
        _round_started = time.monotonic()
        # R81：环境挂起检测（wall − monotonic）。恢复后**强制对账**补齐冻结期间的缺口。
        _force_reconcile = False
        try:
            _gap = env_clock.detect_suspend("monitor")
            _thr = int(getattr(config, "MONITOR_SUSPEND_SECONDS", 120) or 0)
            if _thr > 0 and _gap >= _thr:
                logger.warning(
                    "★ 检测到环境挂起 %.0f 秒（%.1f 分钟）：冻结期间无信号，立即强制对账",
                    _gap, _gap / 60.0)
                env_clock.record_suspend_event(_gap, "monitor")
                _force_reconcile = True
            _mark = env_clock.read_resume_mark()
            if _mark:
                env_clock.clear_resume_mark()
                logger.info("收到环境恢复标记（挂起 %.0f 秒，来源 %s），本轮强制对账",
                            float(_mark.get("gap") or 0.0), _mark.get("source"))
                _force_reconcile = True
        except Exception as exc:  # noqa: BLE001  检测失败不影响心跳
            logger.debug("环境挂起检测失败（忽略）: %s", exc)
        # 代码指纹比对（2026-09-28）：磁盘代码比本进程新 → 告警提示重启
        _check_code_staleness()
        # 后台运行监测：每次心跳刷新进程存活时间戳 + 当前 WS 状态
        _safe_save(lambda: storage.touch_monitor_heartbeat(
            os.getpid(),
            ws_status=_ws_status.get("status", ""),
            ws_detail=_ws_status.get("detail", ""),
        ))
        for _key, ctx in list(contexts.items()):
            if ctx.engine is None:
                continue
            try:
                reconcile(ctx, force=_force_reconcile)
            except Exception as exc:  # noqa: BLE001
                logger.exception("心跳对账异常: %s", exc)
            engine = ctx.engine
            if engine is None:
                continue
            st = engine.status()
            # 落库运行态：面板据此区分「表里配了」与「进程真的在跑」（热加载后必需）
            _safe_save(lambda c=ctx, s=st: storage.save_status(
                c.symbol, c.interval, s))
            logger.info(
                "心跳 | %s %s | K线 %d | 笔 %d | 有效中枢 %d | 最新价 %.4f | 最后K线 %s",
                ctx.symbol, st["interval"], st["bars"], st["bi_count"],
                st["valid_zs_count"], st["price"], st["last_bar_dt"],
            )
            # 预警：价格触发 + 背驰触发（见 price_alert.check_*）
            try:
                _run_alert_checks(ctx)
            except Exception as exc:  # noqa: BLE001
                logger.exception("预警检查异常: %s", exc)
            # M-3：把去重状态落盘（锁内快照、锁外 IO）。放在预警之后，
            # 保证"本轮刚推出的信号"立刻进入快照；进程被强杀时最多丢一个心跳窗口。
            if config.DEDUP_STATE_ENABLED:
                dedup_state.save(
                    ctx, tentative_max_age_hours=config.DEDUP_TENTATIVE_MAX_AGE_HOURS)

        # 健康检查：采集 CPU/内存/error_flag，按规则推微信告警（失败不影响主流程）
        try:
            _health_check_once()
        except Exception as exc:  # noqa: BLE001
            logger.exception("健康检查异常: %s", exc)
        # 定期存活摘要（可选）
        try:
            _health_summary_once()
        except Exception as exc:  # noqa: BLE001
            logger.exception("健康摘要异常: %s", exc)

        # I3/D1：每 24h 清理一次超过 SIGNAL_RETENTION 的旧信号（失败不影响心跳）
        # 审计 S2-2（2026-09-16）：audit_log 同周期清理，此前只增不删、无界膨胀。
        if time.monotonic() - last_prune >= prune_interval:
            try:
                deleted = storage.prune_signals()
                if deleted:
                    logger.info("每日信号清理：删除 %d 条超过 SIGNAL_RETENTION 的旧记录",
                                deleted)
            except Exception as exc:  # noqa: BLE001
                logger.exception("信号清理异常: %s", exc)
            try:
                pruned_audit = storage.prune_audit()
                if pruned_audit:
                    logger.info("每日审计清理：删除 %d 条超过 AUDIT_RETENTION 的旧记录",
                                pruned_audit)
            except Exception as exc:  # noqa: BLE001
                logger.exception("审计清理异常: %s", exc)
            last_prune = time.monotonic()

        # P1-6（2026-09-17）：显式 WAL checkpoint，避免 -wal 长期卡在自动阈值附近。
        # busy=1 只是「此刻有其它连接在读写」，下个周期再试即可，不算失败。
        if time.monotonic() - last_wal_ckpt >= wal_ckpt_interval:
            last_wal_ckpt = time.monotonic()
            try:
                busy, log_pages, ckpt_pages = storage.checkpoint_wal()
                if ckpt_pages or log_pages:
                    logger.info("WAL checkpoint：回写 %d 页（WAL 剩余 %d 页，busy=%d）",
                                ckpt_pages, log_pages, busy)
            except Exception as exc:  # noqa: BLE001
                logger.exception("WAL checkpoint 异常: %s", exc)

        # 2026-09-28（全栈审查 P0-2）：**整轮已完成**的标记。
        # 放在轮末（而不是轮首）：若本轮在 reconcile 里卡死，标记不会刷新，
        # 看门狗才能在阈值内识别"心跳线程停止推进"。它只由本线程写，
        # 因此与 liveness_loop 的 10s last_heartbeat 是两个独立信号。
        _safe_save(lambda: storage.touch_heartbeat_round(os.getpid()))
        logger.info("心跳轮完成，耗时 %.1fs", time.monotonic() - _round_started)


def liveness_loop() -> None:
    """轻量存活 ping 循环：每隔 LIVENESS_PING_SECONDS 刷新一次心跳时间戳，
    供面板实时判断进程是否存活（与 5 分钟一次的对账心跳相互独立）。

    预警稀少时，平时难以判断程序是否仍在正常运行；该循环让 monitor_health
    的 last_heartbeat 在秒级粒度持续刷新，配合面板顶部「存活指示」状态条，
    用户可随时确认系统仍在活动。
    """
    while True:
        time.sleep(config.LIVENESS_PING_SECONDS)
        _safe_save(lambda: storage.touch_monitor_liveness(os.getpid()))


def _latest_results(ctx: MonitorContext, engine):
    """取最近一次收盘算好的 (div, buy, sell)；引擎未推进则直接复用缓存。

    M4（2026-09-10 Review）：旧实现在心跳里对每个标的重算 `check_buy_point()`
    （它内部还会再调一次 `check_divergence()`），而 K 线收盘时 `on_kline_close`
    已经算过一轮 —— 同一根K线被重复计算 2~3 次。这里按 engine.last_dt 命中缓存。

    P0-2（2026-09-10 匹配度报告）：
    - 并入 `check_sell_point()` 结果，返回三元组；
    - 缓存有效性的旧判据「cached_div/buy 非 None 才算命中」在"本轮无信号
      （对象仍非 None）"时本来就成立，但 `on_kline_close` 若因异常把某项
      置 None 会导致心跳永久 miss、每 5 分钟全量重算——改为只以
      cached_bar_dt == engine.last_dt 判命中，None 项同样有效（异常项
      本轮不推，下一根K线自然重算）。
    """
    if (getattr(ctx, "cached_bar_dt", None) == engine.last_dt
            and (getattr(ctx, "cached_div", None) is not None
                 or getattr(ctx, "cached_buy", None) is not None
                 or getattr(ctx, "cached_sell", None) is not None
                 or getattr(ctx, "cached_scan_done", False))):
        return ctx.cached_div, ctx.cached_buy, ctx.cached_sell

    div = buy = sell = None
    try:
        div = engine.check_divergence()
    except Exception as exc:  # noqa: BLE001
        logger.exception("预警链路背驰检测异常: %s", exc)
    try:
        buy = engine.check_buy_point()
    except Exception as exc:  # noqa: BLE001
        logger.exception("预警链路买点检测异常: %s", exc)
    try:
        sell = engine.check_sell_point()
    except Exception as exc:  # noqa: BLE001
        logger.exception("预警链路卖点检测异常: %s", exc)
    ctx.cached_div, ctx.cached_buy, ctx.cached_sell = div, buy, sell
    ctx.cached_bar_dt = engine.last_dt
    ctx.cached_scan_done = True
    return div, buy, sell


def _already_sent_by_close_path(ctx: MonitorContext, div, buy, sell
                                ) -> tuple[bool, bool, bool]:
    """收盘链路是否已处理过本轮信号 → (背驰, 一买, 一卖)，供心跳链路跳过重复推送。

    2026-09-16：两条链路的去重状态此前互不相通——同一个背驰段可能先由收盘链路推一条，
    再被心跳巡检（最长 5 分钟延迟）补推一条；收盘侧的 `ALERT_COOLDOWN_SECONDS` 冷却对
    心跳也完全无效（实测：收盘"冷却中，仅入库不推送"的信号，4 分钟后被心跳推出去）。
    这里把收盘链路的记账翻译为「已推送」判据：

      · 背驰：`ctx.last_alerted_bi[div_type]` 命中同一笔，或该方向仍在冷却窗内；
      · 一买/一卖：`ctx.last_alerted_bi[buy1|sell1]` 命中同一笔。

    注意 `last_alerted_bi` 在收盘链路「被闸门/通道挡下」时同样会置位，语义是
    「该笔已处理」——因此心跳也不会推，与「通道关闭＝不推」的语义一致。
    """
    _cooldown = int(config.ALERT_COOLDOWN_SECONDS)
    _now = time.time()
    _div = div or {}
    _div_type = _div.get("div_type")
    _div_bi = _div.get("last_bi_sdt")
    # ⚠️ 必须显式要求笔标识非空：`None == None` 会被判成「已推送」，
    # 于是「本轮无买点（bi_sdt=None）」会误判为收盘链路已处理过。
    div_already = bool(
        _div_type and _div_bi
        and (ctx.alerted_bi(_div_type) == _div_bi
             or ctx.alert_age(_div_type, _now) < _cooldown))
    _buy_bi = getattr(buy, "bi_sdt", None)
    _sell_bi = getattr(sell, "bi_sdt", None)
    buy1_already = bool(_buy_bi and ctx.alerted_bi("buy1") == _buy_bi)
    sell1_already = bool(_sell_bi and ctx.alerted_bi("sell1") == _sell_bi)
    return div_already, buy1_already, sell1_already


def _run_alert_checks(ctx: MonitorContext) -> None:
    """执行两类预警检查。

    1) 背驰触发：基于当前引擎的 check_divergence()（只对已建引擎的品种有效）。
    2) 价格触发：遍历预警设置里配置的所有品种，用 REST 轻量拉取最新价判定
       （不依赖引擎，因此可以覆盖任意数量的预警品种，含 SOXLUSDT）。
    """
    import price_alert  # noqa: PLC0415

    # M2：在锁内取引擎快照
    with contexts_lock:
        engine = ctx.engine
    if engine is None:
        return

    # P0-3：一买≡底背驰、一卖≡顶背驰（同一事件两条链路各自去重会发两条）。
    # 先算买卖点，若第一类成立则跳过对应的背驰预警（买卖点信息更具体）。
    # M4：div / buy / sell 一并取（命中缓存时零重复计算），不再各算各的。
    div, buy, sell = _latest_results(ctx, engine)

    def _first_side(res, attr, want) -> bool:
        return bool(res is not None
                    and getattr(res, "has_signal", False)
                    and getattr(res, attr, None) == want)

    buy1_hit = _first_side(buy, "buy_type", "buy1")
    sell1_hit = _first_side(sell, "sell_type", "sell1")

    # 2026-09-16：与收盘链路共享去重 / 冷却，消除「两条链路各推一条」的重复预警
    # （判据见 _already_sent_by_close_path 的 docstring）。
    div_already, buy1_already, sell1_already = _already_sent_by_close_path(
        ctx, div, buy, sell)

    if buy1_hit:
        try:
            sent = price_alert.check_buy1_alerts(
                ctx.symbol, ctx.interval, buy, engine.current_price,
                already_sent=buy1_already,
            )
            if sent:
                logger.signal("★ 一买预警已发送 %d 条（%s）", sent, ctx.symbol)
        except Exception as exc:  # noqa: BLE001
            logger.exception("一买预警检查异常: %s", exc)
    elif sell1_hit:
        # P0-2：一卖与顶背驰互斥（同一事件），一卖成立时不再推顶背驰
        try:
            sent = price_alert.check_sell1_alerts(
                ctx.symbol, ctx.interval, sell, engine.current_price,
                already_sent=sell1_already,
            )
            if sent:
                logger.signal("★ 一卖预警已发送 %d 条（%s）", sent, ctx.symbol)
        except Exception as exc:  # noqa: BLE001
            logger.exception("一卖预警检查异常: %s", exc)
    else:
        # 背驰触发（div 由 _latest_results 一并提供，命中缓存时不重复计算）
        try:
            if div is not None:
                price_alert.check_divergence_alerts(
                    ctx.symbol, ctx.interval, div, engine.current_price,
                    already_sent=div_already,
                )
        except Exception as exc:  # noqa: BLE001
            logger.exception("背驰预警检查异常: %s", exc)
        # P2-6（2026-09-17 审计修复）：下面这个循环是**死代码**，已删除。
        # 它曾对二/三买、二/三卖调用 check_buy1_alerts / check_sell1_alerts，
        # 但这两个函数内部对非第一类买卖点一律早退返回 0（price_alert.py 的
        # `first_side` 判定，目的是避免与收盘链路重复推送），所以 sent 恒为 0、
        # `if sent:` 分支永不执行 —— 只消耗一次函数调用且误导读者。
        # 二/三类的推送由收盘链路 `_handle_side_point` 负责，这里不再重复调用。

    # 段级六买卖点（2026-09-19）：心跳周期补一次。与收盘链路共享去重——同类型 +
    # 同锚定段的记账由收盘链路无条件完成（`note_alerted_bi`），故这里通常不会重复推，
    # 只在「收盘链路之外的时段内结构刚成立」时兜底。bar 传 None → 落库时间取
    # engine.last_dt（心跳没有新K线，信号本就属于最后一根已收盘K线）。
    try:
        _handle_segment_points(ctx, ctx.symbol, ctx.interval, None, engine)
    except Exception as exc:  # noqa: BLE001
        logger.exception("段级买卖点心跳检查异常: %s", exc)

    # 段背驰窗口（2026-09-22）：心跳周期同样跟踪——窗口可能在心跳时段内因
    # 「面积数据补齐/结构否证」而迁移，收盘链路之外的迁移不能漏记。
    try:
        _track_seg_window(ctx, ctx.symbol, ctx.interval, engine)
    except Exception as exc:  # noqa: BLE001
        logger.exception("段背驰窗口心跳跟踪异常: %s", exc)

    # 价格触发（多品种）
    settings = storage.get_alert_settings()
    syms = storage.parse_alert_symbols(settings) or [ctx.symbol]
    for sym in syms:
        try:
            # 引擎内的品种直接用 engine 价，其余用 REST 轻量拉取
            if sym == ctx.symbol:
                price = engine.current_price
            else:
                price = _fetch_symbol_price(sym, ctx.interval)
                if price is None:
                    continue
            sent = price_alert.check_price_alerts(
                sym, ctx.interval, price, message="价格预警触发",
            )
            if sent:
                logger.info("价格预警已发送 %d 条（%s）", sent, sym)
        except Exception as exc:  # noqa: BLE001
            logger.exception("价格预警检查异常（%s）: %s", sym, exc)


# 2026-09-28（全栈审查 P0-1）：永久性取价失败（HTTP 400：符号不属于当前市场）的品种，
# 记下来不再每心跳重试。进程级；重启后会重新探测一次（那时若已修好 MARKET_TYPE 即自动恢复）。
_PRICE_PERMANENT_FAILURES: set[str] = set()


def _fetch_symbol_price(symbol: str, interval: str) -> float | None:
    """轻量拉取某个品种的最新收盘价（1 根K线）。失败返回 None。

    I5/H2：失败计数进 `FAILURES["alert_price"]`——价警用的取价一旦持续失败，
    面板上看起来就是"价格预警不触发"，不记就永远查不到原因。

    2026-09-28（全栈审查 P0-1）：**永久性失败**（HTTP 400：符号不属于当前市场）
    记入 `_PRICE_PERMANENT_FAILURES`，此后不再尝试。理由（实测）：`SOXLUSDT` 是
    USDⓈ-M 永续，而 `.env MARKET_TYPE=spot` ⇒ 现货端点稳定返回 `Invalid symbol`；
    旧实现每个心跳都为它走满 3 次重试 + 退避（阻塞 ≥3s）、刷 2 行 WARNING，
    而该品种的价格预警**永远不可能触发** —— 必须让它一次性说清楚，而不是静默刷屏。
    """
    if symbol in _PRICE_PERMANENT_FAILURES:
        return None
    try:
        klines = fetch_klines(symbol, interval, 1)
        if klines:
            price = float(klines[-1][4])
            FAILURES.record_success("alert_price")
            return price
    except PermanentFeedError as exc:
        # 打一次、说清楚、然后闭嘴：给出可行动的处置建议
        _PRICE_PERMANENT_FAILURES.add(symbol)
        FAILURES.record_failure("alert_price", exc)
        want = "futures" if not config.is_futures() else "spot"
        logger.warning(
            "价格预警取价遭遇**永久性失败**，已停止重试该品种：%s（%s）—— %s。"
            "若是永续合约，请把 .env 的 MARKET_TYPE 改为 %s（或从推送白名单移除该品种）；"
            "在修复前，该品种的价格预警不会触发。",
            symbol, interval, exc, want,
        )
    except Exception as exc:  # noqa: BLE001
        FAILURES.record_failure("alert_price", exc)
        logger.debug("拉取 %s 价格失败: %s", symbol, exc)
    return None


# ---------------------------------------------------------------- 代码指纹（2026-09-28）
# 事故背景：监控进程从 09-25 10:42 连续跑了 **3 天 11 小时**，期间代码改了 1112 行
# （含笔引擎由 czsc 换成自研 refined），**毫无提示**。表现为「图上早就有、推送才刚来」，
# 排查耗时很长 —— 而它本可由一行告警直接指出。
# 机制：启动时记基准时刻，心跳时比对关键文件 mtime；磁盘比本进程新 ⇒ 告警。
_CODE_TS: float = 0.0            # 本进程启动时刻（比对基准）
_CODE_STALE_FP: str = ""         # 上次已告警的指纹（同一批改动只报一次，不刷屏）


def _check_code_staleness() -> None:
    """磁盘上的关键代码比本进程新 → 告警（绝不抛异常）。

    ⚠️ **只读**检查：仅 stat 文件 mtime，不碰任何判定逻辑与推送链路。
       任何失败一律静默返回 —— 告警本身绝不能拖垮监控进程。
    """
    global _CODE_STALE_FP
    if _CODE_TS <= 0:
        return
    try:
        stale = code_fingerprint.stale_files(_CODE_TS)
        if not stale:
            return
        fp = code_fingerprint.fingerprint()
        if fp == _CODE_STALE_FP:
            return                      # 同一批改动已报过
        _CODE_STALE_FP = fp
    except Exception:                   # noqa: BLE001
        return
    _names = "、".join(
        f"{n}（{time.strftime('%H:%M:%S', time.localtime(m))}）" for n, m in stale[:5])
    _more = f" 等共 {len(stale)} 个文件" if len(stale) > 5 else ""
    logger.warning(
        "⚠️ 检测到代码已更新但**进程未重启**：%s%s —— 当前判定仍用旧代码，"
        "请重启监控进程后再判断信号（否则会重现「图上有、推送没有」）",
        _names, _more)


def run_realtime() -> None:
    """实时监控入口：包一层顶层异常兜底。

    原实现只在主循环外套 try/finally，初始化阶段（建引擎/订阅 WS）一旦抛
    未捕获异常会**静默崩溃**（traceback 只进 stderr，极易被淹没）——2026-09-09
    排查「崩溃日志」时发现 pid=4272 无任何现场。这里兜底捕获：记录 traceback +
    落库 error_flag，并释放单实例锁，便于定位死因。
    """
    try:
        _run_realtime_impl()
    except SystemExit:
        raise  # 已显式处理的退出（单实例锁 / 所有交易对失败）不重复兜底
    except Exception as exc:  # noqa: BLE001
        logger.exception("监控进程异常退出: %s", exc)
        # F821 修复（2026-09-11）：Python3 在 except 块结束时删除 exc，
        # 若 _safe_save 延迟调用 lambda 会 NameError。先把消息固化到局部变量。
        _exc_msg = f"未捕获异常: {exc}"
        _exc_detail = f"未捕获异常：{type(exc).__name__}: {exc}"
        _safe_save(lambda: storage.save_monitor_health(
            os.getpid(), ws_status="error", error_flag=1,
            error_message=_exc_msg,
        ))
        # P2-1：与 _cleanup_and_exit / finally 共用同一份清理。旧实现既没停 WS
        # 数据源、也没停 AlertLoop（异常退出后线程仍在跑），这里一并收敛。
        _shutdown_resources(
            reason=_exc_detail,
            notice_title="监控异常退出",
            detail_extra="\n请立即检查日志 logs/monitor.log 排查。",
        )
        # P0-2（2026-11-12 验收）：未捕获异常也是可定位死因，落 runtime/monitor.exit。
        _write_exit_record(_exc_detail, 1)
        sys.exit(1)


def _run_realtime_impl() -> None:
    global _alert_bot, _alert_loop

    for warning in config.validate_config():
        logger.warning("配置提示: %s", warning)

    # 单实例锁：避免重复启动多个监控进程（P0-3）
    _acquire_instance_lock()

    # P0-2（2026-11-12 验收）：接管 SIGTERM/SIGINT（旧实现只捕获 KeyboardInterrupt，
    # 被 kill 时连一行日志都没有）；--scan 等入口不走这里，行为不变。
    _install_exit_signal_handlers()

    # 代码指纹（2026-09-28）：记录本进程启动时刻 + 打印当前指纹。
    # 心跳线程据此检测「磁盘代码比本进程新」→ 告警提示重启（见 _check_code_staleness）。
    global _CODE_TS
    _CODE_TS = time.time()
    logger.info("代码指纹: %s", code_fingerprint.describe())

    storage.init_db()
    # 清理可能遗留的停止标志（P2-2），避免陈旧标志让新进程启动后立即退出
    storage.clear_monitor_stop()
    # 清理历史残留健康记录（测试污染/死进程），避免面板短暂显示残留「已连接」
    storage.clean_stale_health()
    _alert_loop = AlertLoop()
    _alert_loop.start()
    # 预警设置写路径收口：chartapi/面板/CLI 只落命令文件，由本进程唯一写入 DB。
    # 放在启动早期，monitor 冷启动几十秒期间也能及时响应手机设置页的修改。
    import settings_cmd  # noqa: E402
    threading.Thread(target=settings_cmd.applier_loop, name="settings-cmd",
                     daemon=True).start()
    _alert_bot = TelegramAlert()
    # 统一告警路径（P1-2）：价格/一买/背驰预警走同一个 AlertLoop，
    # 不再在心跳线程里 asyncio.run 阻塞对账。
    import price_alert  # noqa: E402  (_run_alert_checks 也会引入，这里统一注入)
    price_alert.set_alert_loop(_alert_loop)

    # task-11：启动可见性 + 日志治理
    #   ① 长启动（弱网并行初始化可达数十秒）期间也要让看门狗/面板看到"进程活着"：
    #      先落 starting + 立即起 liveness 线程（旧实现要等组合初始化完才写健康，
    #      6 分钟启动期内 monitor_health 一直停留在上一轮 pid/心跳）。
    #   ② WS 日志限频（见 _WsNoiseThrottle），避免重连刷屏淹没信号日志。
    _startup_mono = time.monotonic()
    _safe_save(lambda: storage.save_monitor_health(
        os.getpid(), ws_status="starting", ws_detail="启动中（组合初始化）",
    ))
    threading.Thread(target=liveness_loop, name="liveness", daemon=True).start()
    _install_ws_log_throttle()

    # 监控交易对来源、上限截断、周期合法性统一由 desired_targets() 负责：
    #   1) monitor_symbols 表里 enabled=1 的行（面板可动态增删改，持久化）；
    #   2) 表为空时回退 config.MONITOR_SYMBOLS / SYMBOL 并回写进表。
    # 每个标的自带 interval（P0-2）；启动阶段失败的标的登记退避，
    # 之后由热加载循环按 MONITOR_INIT_RETRY_SECONDS 重试，不会每 5 秒空打网络。
    #
    # task-11：串行 → **并发**（默认 4 workers）+ 单组合硬超时。2026-11-13 实测：
    # OKX 15s connect timeout ×3 retries 下串行 7 组合要 6m19s；并发 + 启动期
    # REST 快速失败（5s×1）目标 <90s。
    desired, dropped = desired_targets()
    # P2 数据运维（v20 契约 §6）：清掉 engine_status 里已不在 monitor_intervals 的
    # 陈旧行（当前库实测有 SOLUSDT 5m 一条，9 小时未更新却仍占面板）。
    # 放在 desired_targets() 之后：monitor_intervals 刚播种完毕，此时删除安全；
    # 失败只 warning，不影响启动。
    try:
        _stale_n = storage.cleanup_stale_engine_status()
        if _stale_n:
            logger.info("数据运维：清理陈旧 engine_status %d 行"
                        "（不在 monitor_intervals）", _stale_n)
        else:
            logger.debug("数据运维：无陈旧 engine_status 行")
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理陈旧 engine_status 失败（忽略）: %s", exc)
    retry_at = time.monotonic() + max(1, int(config.MONITOR_INIT_RETRY_SECONDS))
    ok_pairs, deferred_pairs = _init_contexts_parallel(desired)
    for _pair in deferred_pairs:
        _init_fail[_pair] = retry_at
    if dropped:
        logger.warning("启动时超出上限未监控：%s", ",".join(dropped))

    if not ok_pairs:
        if deferred_pairs:
            # task-11「快速失败但不要重启风暴」：全部超时/失败时**不退出**——
            # 退出会让 supervisor 每 ~90s 重拉一次、网络没恢复前无限循环。
            # 改为降级运行：0 个组合 + 热加载线程按 MONITOR_INIT_RETRY_SECONDS
            # 后台重试，网络恢复后自动补上（唯一代价是启动通知/信号延后）。
            logger.error(
                "本次启动 0 个组合就绪（%d 个超时/失败）→ 降级运行，"
                "由热加载线程每 %ss 后台重试；请检查网络连通性",
                len(deferred_pairs), config.MONITOR_INIT_RETRY_SECONDS)
        else:
            logger.error("所有交易对初始化失败，退出")
            logger.error("请检查网络连通性或 BINANCE_REST_URL 配置")
            # P1-1/P2-1：旧实现在这里先 stop() 掉 AlertLoop，导致紧随其后的停服通知
            # 被投进一个已停止的循环、永不执行。清理（含停 loop）现在统一交给
            # _cleanup_and_exit → _shutdown_resources，通知能走异步 loop 发出去。
            _cleanup_and_exit("所有交易对初始化失败", 1)

    _t_contexts = time.monotonic()

    # 生命周期推送（2026-09-11）：开始监控详情。取代旧的 send_startup_notification
    #（其只带品种/周期、不含数据源/市场/通道状态/PID，也不推钉钉）。
    global _started_mono
    _started_mono = time.time()

    # task-11「WS 尽量先起」：先订阅数据源，再发启动通知 / 共振补评。
    # 旧顺序是"通知 → 订阅 → 共振"，而启动通知走网络（Telegram/本地桥），
    # 弱网下会把"数据真正开始流入"再推迟几秒到几十秒。
    # 按周期分组订阅（一条组合流只能带一个 interval，多周期需要多条连接）。
    # 订阅句柄统一放在模块级 _feeds，热加载改列表时才能停掉旧连接重建。
    _resubscribe_feeds()
    _t_feeds = time.monotonic()

    if ok_pairs:
        _lifecycle_notice("监控已启动", _startup_detail(ok_pairs))
    threading.Thread(target=heartbeat_loop, name="heartbeat", daemon=True).start()
    # R81：环境挂起恢复后要**立刻**补数据，不能等下一个 5 分钟心跳
    threading.Thread(target=resume_watch_loop, name="resume-watch", daemon=True).start()
    # 轻量存活 ping 已在启动最前面就起好了（见 `_startup_mono` 附近），这里不再重复。
    # 监控列表热加载：面板增/删/改监控交易对后，进程自行跟上，无需重启
    threading.Thread(target=monitor_sync_loop, name="targets-sync",
                     daemon=True).start()

    _t_ready = time.monotonic()
    _sync_desc = (f"热加载 {config.MONITOR_SYNC_SECONDS}s"
                  if config.MONITOR_SYNC_SECONDS > 0 else "热加载已关闭")
    # task-11：启动耗时打点（验收目标 <90s）。下次重启可直接在 monitor.log 里核对：
    #   "启动耗时" 行 = 组合初始化 / WS 订阅 / 通知补评 / 总计（含解释器启动）。
    logger.info(
        "启动耗时: 组合初始化 %.1fs（%d/%d 就绪，%d 个待重试，并行 %d workers），"
        "WS 订阅 %.1fs，通知/补评 %.1fs，启动阶段合计 %.1fs，"
        "进程启动以来 %.1fs（目标 <90s）",
        _t_contexts - _startup_mono, len(ok_pairs), len(desired),
        len(deferred_pairs), STARTUP_INIT_WORKERS,
        _t_feeds - _t_contexts, _t_ready - _t_feeds, _t_ready - _startup_mono,
        time.time() - _PROCESS_START_TS,
    )
    logger.info(
        "实时监控已启动: %d 个监控组合（品种×周期） %s（数据源 %s，%s）",
        len(ok_pairs), ",".join(f"{s}@{iv}" for s, iv in ok_pairs),
        (f"OKX 期货全市场（{getattr(config,'DATA_FEED_MODE','ws')}）"
         if getattr(config, "OKX_FUTURES_MARKET", False)
         else {"hybrid": "WS+JIT 混合（DATA_FEED_MODE=hybrid）",
               "sched": "JIT 准时抓取（DATA_FEED_MODE=sched）"}.get(
                   getattr(config, "DATA_FEED_MODE", "ws"), config.ws_base())),
        _sync_desc,
    )

    stop_reason = "未知退出"
    exit_code = 0
    normal_exit = False
    try:
        while True:
            # P0-2（2026-11-12 验收）：SIGTERM/SIGINT 由 _install_exit_signal_handlers
            # 置位，这里统一按「手动停止」走 finally 清理 —— 与 monitor.stop 同一条
            # 收尾路径；退出码 128+signum（SIGTERM→143）供外层判断是"被优雅终止"
            # 而不是崩溃，同时写 runtime/monitor.exit 落死因。
            if _exit_signal is not None:
                _sig = int(_exit_signal)
                stop_reason = f"收到信号 {_signal_name(_sig)}（{_sig}），优雅退出"
                exit_code = 128 + _sig
                normal_exit = True
                logger.info("收到退出信号 %s，正在停止...", _signal_name(_sig))
                break
            # 优雅停止（P2-2）：面板写入 monitor.stop 标志后，此处检测到即退出，
            # finally 会落库 stopped 状态并释放单实例锁。
            if storage.is_monitor_stop_requested():
                storage.clear_monitor_stop()
                logger.info("收到停止信号（monitor.stop），正在优雅退出...")
                stop_reason = "面板/命令行手动停止（优雅退出）"
                normal_exit = True
                break
            time.sleep(1)
    except KeyboardInterrupt:
        logger.info("收到退出信号，正在停止...")
        stop_reason = "终端 Ctrl+C / 信号终止（手动结束）"
        exit_code = 130
        normal_exit = True
    finally:
        # P0-2：**先落退出记录再清理**。清理里含停数据源 / 发停服通知（网络），
        # 弱网下可能超过 supervisor 的 5s TERM→KILL 窗口；记录先落盘才能保证
        # "143 优雅终止"不会因为清理没跑完而被看门狗误判成 137。
        # 真正抛异常的路径由 run_realtime 的 except 分支写 code=1，这里跳过，
        # 避免先用 0 覆盖真实死因。
        if normal_exit:
            _write_exit_record(stop_reason, exit_code,
                               signal_number=_exit_signal)
        # 兜底清理：无论是 Ctrl+C、信号、异常还是其他退出途径，
        # 都必须把健康状态落库为「已停止」——否则面板会一直读到
        # ws_status='connected' 的残留值，显示「已失联但 WS 已连接」的
        # 自相矛盾状态（2026-09-09 实测踩坑）。
        # P2-1：与 _cleanup_and_exit / 未捕获异常分支共用同一份清理实现。
        _shutdown_resources(reason=stop_reason)
        logger.info("已退出")
    # 被信号终止时用 128+signum 退出（SIGTERM→143），让外层/看门狗能区分
    # 「优雅终止」与「正常业务退出(0)」「异常退出(1)」。
    if exit_code:
        sys.exit(exit_code)


def _replay_bars(engine, bars: list, init_n: int, symbol: str, interval: str):
    """逐根喂K线回放，收集背驰/买卖点/段体系信号并落库（source=scan）。

    2026-09-21 抽取自 run_scan（原内联约 107 行）。返回
    (found, buy_found, sell_found, seg_found) 四类结果列表。
    """
    found = []
    seen = set()
    buy_found = []
    buy_seen = set()
    sell_found = []          # P0-2：卖点回放统计（与买点镜像）
    sell_seen = set()
    seg_found = []   # 段体系信号（段背驰 + 段级六买卖点）
    seg_seen = set()
    for bar in bars[init_n:]:
        if not engine.update(bar):
            continue
        try:
            result = engine.check_divergence()
            buy_result = engine.check_buy_point()
            sell_result = engine.check_sell_point()
        except Exception as exc:  # noqa: BLE001
            logger.exception("回放检测异常: %s", exc)
            continue
        # 段背驰（2026-09-18 P1-1）：与实时链路同一载荷构造函数，保证回放补出的
        # 历史信号与实时信号在面板上长得一样。SYS_SEGMENT_ENABLED=0 时恒空转。
        if getattr(config, "SYS_SEGMENT_ENABLED", False):
            try:
                sdiv = engine.check_segment_divergence()
                # 2026-09-22 修 P1-3：暂定（离开段未确认）**不入库** —— 与实时链路
                # 同口径（实时路径对暂定结果不落库、不记账）。此前回放会把「预判」当
                # 确认信号写进历史库，使回放补出的信号序列比实时多出、且无法分辨。
                spayload = (None if getattr(sdiv, "provisional", False)
                            else seg_div_event_payload(sdiv))
                if spayload is not None:
                    skey = (spayload["div_type"], bar.dt)
                    if skey not in seg_seen:
                        seg_seen.add(skey)
                        seg_found.append((bar.dt, bar.close, spayload))
                        _safe_save(
                            lambda r=spayload, p=bar.close, d=bar.dt:
                            storage.save_signal(
                                symbol, interval, r, p, d, pushed=False,
                                source="scan",
                            )
                        )
            except Exception as exc:  # noqa: BLE001
                logger.exception("回放段背驰检测异常: %s", exc)
        # 段级六买卖点（2026-09-19）：与实时链路同一载荷构造函数，保证回放补出的
        # 历史信号与实时信号在面板上长得一样。去重键 = (类型, 锚定段 start_dt)。
        if (getattr(config, "SYS_SEGMENT_ENABLED", False)
                and getattr(config, "SEG_BP_ENABLED", True)):
            try:
                for _res in (engine.check_segment_buy_point(),
                             engine.check_segment_sell_point()):
                    sp = seg_point_event_payload(_res)
                    if sp is None:
                        continue
                    # 2026-09-22 修 P1-3：暂定（锚定段未确认）**不入库** —— 与实时链路
                    # 同口径（实时路径对暂定结果不落库、不记账），否则回放会把「预判」
                    # 当确认信号写进历史库，与实时信号序列不一致且无法分辨。
                    if sp.get("provisional"):
                        continue
                    pkey = (sp["div_type"], getattr(_res, "seg_start_dt", None))
                    if pkey in seg_seen:
                        continue
                    seg_seen.add(pkey)
                    seg_found.append((bar.dt, bar.close, sp))
                    _safe_save(
                        lambda r=sp, p=bar.close, d=bar.dt: storage.save_signal(
                            symbol, interval, r, r.get("signal_price") or p, d,
                            pushed=False, source="scan",
                        )
                    )
            except Exception as exc:  # noqa: BLE001
                logger.exception("回放段级买卖点检测异常: %s", exc)
        if result["has_divergence"]:
            sig = (result["div_type"], result["last_bi_sdt"])
            if sig not in seen:
                seen.add(sig)
                found.append((bar.dt, bar.close, result))
                # B023：用默认参数把循环变量绑定进 lambda，避免闭包延迟取值
                _safe_save(
                    lambda r=result, p=bar.close, d=bar.dt: storage.save_signal(
                        symbol, interval, r, p, d, pushed=False, source="scan",
                    )
                )
        if buy_result["has_signal"]:
            bsig = (buy_result["buy_type"], buy_result.get("bi_sdt"))
            if bsig not in buy_seen:
                buy_seen.add(bsig)
                buy_found.append((bar.dt, bar.close, buy_result))
                _safe_save(
                    lambda r=buy_result, p=bar.close, d=bar.dt:
                    storage.save_buy_signal(
                        symbol, interval, r, r.get("signal_price") or p, d,
                        pushed=False, source="scan",
                    )
                )
        if sell_result["has_signal"]:
            ssig = (sell_result["sell_type"], sell_result.get("bi_sdt"))
            if ssig not in sell_seen:
                sell_seen.add(ssig)
                sell_found.append((bar.dt, bar.close, sell_result))
                _safe_save(
                    lambda r=sell_result, p=bar.close, d=bar.dt:
                    storage.save_sell_signal(
                        symbol, interval, r, r.get("signal_price") or p, d,
                        pushed=False, source="scan",
                    )
                )
    return found, buy_found, sell_found, seg_found


def _format_replay_report(symbol: str, interval: str, replayed: int,
                          found: list, buy_found: list, sell_found: list,
                          seg_found: list) -> str:
    """历史回放报告的纯文本（不含 IO，便于单测）。2026-09-21 抽取自 run_scan。"""
    L: list[str] = []
    L.append("=" * 74)
    L.append(f"历史回放结果：{symbol} {interval}，共回放 {replayed} 根K线")
    L.append("=" * 74)
    if not found:
        L.append("未检出背驰段（在给定参数与数据区间内）")
    else:
        for dt_, price, r in found:
            level_cn = "趋势背驰" if r["div_level"] == "trend" else "盘整背驰"
            type_cn = "顶背驰段" if r["div_type"] == "top" else "底背驰段"
            L.append(
                f"[{dt_}] {type_cn:5s} {level_cn:5s} | 价 {price:>10.4f} | "
                f"中枢 {r['zs_zd']:.4f}~{r['zs_zg']:.4f} | "
                f"面积 {r['area_in']:.4f} → {r['area_out']:.4f} "
                f"(比 {r['ratio']:.3f})"
            )
    if buy_found or sell_found:
        L.append("")
        L.append(f"--- 买卖点信号（买 {len(buy_found)} 个 / 卖 {len(sell_found)} 个）---")
        for dt_, price, r in buy_found:
            L.append(
                f"[{dt_}] {SIGNAL_TYPE_CN.get(r['buy_type'], r['buy_type']):4s} | "
                f"信号价 {r.get('signal_price') or price:>10.4f} | "
                f"中枢 {r['zs_zd']}~{r['zs_zg']}"
            )
        for dt_, price, r in sell_found:
            L.append(
                f"[{dt_}] {SIGNAL_TYPE_CN.get(r['sell_type'], r['sell_type']):4s} | "
                f"信号价 {r.get('signal_price') or price:>10.4f} | "
                f"中枢 {r['zs_zd']}~{r['zs_zg']}"
            )
    L.append("")
    if not seg_found:
        L.append("--- 段体系信号：未检出（段体系需 SYS_SEGMENT_ENABLED=1） ---")
    else:
        L.append(f"--- 段体系信号：{len(seg_found)} 个 ---")
        for dt_, price, r in seg_found:
            L.append(f"[{dt_}] {SIGNAL_TYPE_CN.get(r['div_type'], r['div_type']):12s} "
                     f"| 价 {price:>10.4f} | {r['message']}")
    seg_bp_cnt = sum(
        1 for _, _, r in seg_found
        if r.get("div_level") in (LEVEL_SEG_BUY, LEVEL_SEG_SELL))
    L.append(f"\n合计 {len(found)} 个背驰信号，{len(buy_found)} 个买点信号，"
             f"{len(sell_found)} 个卖点信号"
             f"（其中段级买卖点 {seg_bp_cnt} 个，见上方「段体系信号」）")
    L.append("=" * 74)
    return "\n".join(L)


def run_scan(limit: int) -> None:
    """历史回放自检：逐根喂K线，输出所有被检出的背驰点。"""
    logger.info("进入历史回放自检模式（%s %s，%d 根）",
                config.SYMBOL, config.INTERVAL, limit)

    symbol, interval = config.SYMBOL, config.INTERVAL
    storage.init_db()
    klines = load_closed_bars(symbol, interval, limit)
    if len(klines) < 100:
        logger.error("历史K线不足（%d 根），无法回放", len(klines))
        return
    bars = convert_to_raw_bars(klines, symbol, interval)

    init_n = max(100, len(bars) // 3)
    engine = ChanlunEngine(symbol, interval, bars[:init_n])
    logger.info("用前 %d 根初始化，笔=%d 有效中枢=%d，开始回放剩余 %d 根...",
                init_n, len(engine.bi_list), len(engine.valid_zs_list),
                len(bars) - init_n)

    found, buy_found, sell_found, seg_found = _replay_bars(
        engine, bars, init_n, symbol, interval)

    print()
    print(_format_replay_report(symbol, interval, len(bars) - init_n,
                                found, buy_found, sell_found, seg_found))

    st = engine.status()
    logger.info("回放结束 | 笔 %d | 中枢 %d（有效 %d）| 最新价 %.4f",
                st["bi_count"], st["zs_count"], st["valid_zs_count"], st["price"])
    _safe_save(lambda: storage.save_status(symbol, interval, st))


def main() -> None:
    parser = argparse.ArgumentParser(description="缠论背驰段实时监测工具")
    parser.add_argument("--scan", action="store_true",
                        help="历史回放自检模式，验证引擎能否检出背驰")
    parser.add_argument("--limit", type=int, default=config.HISTORY_LIMIT,
                        help=f"回放使用的K线数量（默认 {config.HISTORY_LIMIT}）")
    args = parser.parse_args()

    if args.scan:
        # L4（2026-09-10 Review）：原实现调用 validate_config() 却丢弃返回的
        # 告警列表，导致「关闭了 TLS 校验」这类配置隐患在回放模式下完全看不到。
        for _w in config.validate_config():
            logger.warning("配置提示: %s", _w)
        run_scan(args.limit)
    else:
        run_realtime()


if __name__ == "__main__":
    main()
