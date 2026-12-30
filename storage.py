"""SQLite 持久化层：信号与引擎状态。

监控进程写入，可视化面板（web.py）读取，两个进程完全解耦：
面板重启不会影响监控，监控重启也不会丢历史信号。
"""
from __future__ import annotations

import contextlib
import getpass
import json
import os
import re
import sqlite3
import subprocess
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

import config
from intervals import sort_key as _iv_sort_key
from logger import get_logger

logger = get_logger("storage")

# 可重入：存在嵌套调用（save_buy_signal → save_signal），普通 Lock 会自锁。
_lock = threading.RLock()


def utcnow_naive() -> datetime:
    """统一时间口径：naive UTC。

    原 P1-6：bar_dt 是 UTC，而 created_at 用 datetime.now()（本机时区 CST），
    同一张表两列时间差 8 小时，排查时极易误判。全项目一律用这个 helper。
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utcnow_str() -> str:
    return utcnow_naive().strftime("%Y-%m-%d %H:%M:%S")

_CREATE_SIGNALS = """
CREATE TABLE IF NOT EXISTS signals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bar_dt      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    interval    TEXT NOT NULL,
    div_type    TEXT NOT NULL,
    div_level   TEXT,
    price       REAL,
    zs_zd       REAL,
    zs_zg       REAL,
    area_in     REAL,
    area_out    REAL,
    ratio       REAL,
    pushed      INTEGER DEFAULT 0,
    source      TEXT DEFAULT 'realtime',
    message     TEXT,
    bi_engine   TEXT,
    confirm_source TEXT,
    anchor      TEXT
);
"""

_CREATE_STATUS = """
CREATE TABLE IF NOT EXISTS engine_status (
    symbol          TEXT NOT NULL,
    interval        TEXT NOT NULL,
    bars            INTEGER,
    bi_count        INTEGER,
    zs_count        INTEGER,
    valid_zs_count  INTEGER,
    seg_count       INTEGER DEFAULT 0,   -- 段体系段数（v11；段体系关闭时恒 0）
    price           REAL,
    last_bar_dt     TEXT,
    updated_at      TEXT,
    -- v14（2026-09-26）：暂定信号的累计计数，用于评估段买卖点**触发档位**
    -- （`SEG_BP_TRIGGER`）：撤销率 = tent_retracted / tent_raised。
    -- 语义：**自监控进程启动以来**的累计（覆盖写，不做跨进程累加 ——
    -- 若用 `+ excluded` 会因每次心跳都写同一个累计值而重复计数）。
    tent_raised     INTEGER DEFAULT 0,
    tent_retracted  INTEGER DEFAULT 0,
    tent_confirmed  INTEGER DEFAULT 0,
    PRIMARY KEY (symbol, interval)
);
"""

_CREATE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_signals_sym_int
    ON signals (symbol, interval, bar_dt DESC);
"""

# 幂等约束：同一交易对、周期、K线时间、背驰类型只保留一条记录
_CREATE_UNIQUE = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_signals_key
    ON signals (symbol, interval, bar_dt, div_type);
"""

# 价格预警设置：单一 key-value 行（key='main'），面板读写，监控进程读取。
# 字段演进：
#   - 旧版只有 webhook 相关字段；新版新增时间窗 / 触发方式 / 多品种 / Telegram。
#   - 为兼容已存在的旧库，I4 版本化迁移 v2 用 ALTER TABLE 补列（见 _migrate_v2_alert_settings_cols）。
_CREATE_ALERT_SETTINGS = """
CREATE TABLE IF NOT EXISTS alert_settings (
    key             TEXT PRIMARY KEY,
    webhook_url     TEXT DEFAULT '',
    webhook_type    TEXT DEFAULT 'generic',   -- generic / wecom / dingtalk / feishu
    content_tpl     TEXT DEFAULT '',
    enabled         INTEGER DEFAULT 1,
    price_above     REAL,                     -- 预警触发：价格上破
    price_below     REAL,                     -- 预警触发：价格下破
    -- 新增（时间窗 / 触发方式 / 品种 / Telegram）
    time_window     INTEGER DEFAULT 0,        -- 0=全天 1=自定义时间窗
    start_hour      TEXT DEFAULT '08:00',     -- 生效起始（HH:MM，UTC 或本地，见 timezone 说明）
    end_hour        TEXT DEFAULT '22:00',     -- 生效结束（HH:MM）
    tz_offset       INTEGER DEFAULT 8,        -- 时间窗参照时区（相对 UTC 的小时偏移，默认 +8 北京）
    trigger_mode    TEXT DEFAULT 'both',      -- 'price'=价格 / 'divergence'=背驰 / 'both'=两者（2026-09-15 默认改 both：
                                              -- 2026-09-15 起 trigger_mode 对收盘实时链路也生效，
                                              --   默认全开以免把背驰类推送静音）
    buy1_alert      INTEGER DEFAULT 0,        -- 1=额外启用「一买」触发预警（独立于 trigger_mode）
    sell1_alert     INTEGER DEFAULT 0,        -- 1=额外启用「一卖」触发预警（P0-2，镜像 buy1_alert）
    div_alert       INTEGER DEFAULT 1,        -- 1=启用「进入背驰段」推送（改进一 2026-09-11；默认1维持旧行为）
    buy3_alert      INTEGER DEFAULT 1,        -- 1=启用「三买」推送（改进一；默认1维持旧行为）
    sell3_alert     INTEGER DEFAULT 1,        -- 1=启用「三卖」推送（改进一；默认1维持旧行为）
    buy2_alert      INTEGER DEFAULT 0,        -- 1=启用「二买」推送（2026-10-07 补列；默认0与其它笔级通道一致）
    sell2_alert     INTEGER DEFAULT 0,        -- 1=启用「二卖」推送（2026-10-07 补列；默认0）
    zone_div_alert  INTEGER DEFAULT 1,        -- 1=启用「片区顶/底背离兑现」推送（补充信号 2026-09-14）
    zone_cnl_alert  INTEGER DEFAULT 1,        -- 1=启用「片区背离取消」推送（补充信号 2026-09-14）
    seg_bp_alert    INTEGER DEFAULT 1,        -- 1=启用「段级六买卖点」推送（2026-09-19）
    fill_point_alert INTEGER DEFAULT 0,       -- 1=启用「补全买卖点」推送（2026-11-09）
    symbols         TEXT DEFAULT '',          -- 逗号分隔的监控品种（为空则用 config.SYMBOL）
    tg_token        TEXT DEFAULT '',          -- Telegram Bot Token（留空用 config.TELEGRAM_BOT_TOKEN）
    tg_chat_id      TEXT DEFAULT '',          -- Telegram Chat ID（留空用 config.TELEGRAM_CHAT_ID）
    updated_at      TEXT
);
"""

# 信息推送设置：单一 key-value 行（key='main'），面板读写。
# 承载 Telegram Bot API 的 token / chat_id 与启用状态，独立于价格预警的 alert_settings。
_CREATE_PUSH_SETTINGS = """
CREATE TABLE IF NOT EXISTS push_settings (
    key             TEXT PRIMARY KEY,
    bot_token       TEXT DEFAULT '',
    chat_id         TEXT DEFAULT '',
    enabled         INTEGER DEFAULT 1,
    updated_at      TEXT
);
"""

# 监控进程健康表：记录监控进程自身的心跳、启动时间、WS 连接状态、异常标记。
# 面板据此展示「后台运行监测」状态，异常时（进程崩溃/长时间未心跳）告警。
_CREATE_MONITOR_HEALTH = """
CREATE TABLE IF NOT EXISTS monitor_health (
    key             TEXT PRIMARY KEY,        -- 'main'（当前单进程）
    pid             INTEGER,
    started_at      TEXT,                    -- 进程启动时间（UTC）
    last_heartbeat  TEXT,                    -- 最近一次心跳时间（UTC）
    ws_status       TEXT DEFAULT '',         -- connected/disconnected/reconnecting/error/subscribed
    ws_detail       TEXT DEFAULT '',
    error_flag      INTEGER DEFAULT 0,       -- 1=异常（重连耗尽等）
    error_message   TEXT DEFAULT '',
    updated_at      TEXT
);
"""

# 监控交易对表：每个交易对一行，支持独立启用/停用。
# 由面板「监控交易对」栏增删，监控进程启动时读取，最多 MAX_MONITOR_SYMBOLS 个。
_CREATE_MONITOR_SYMBOLS = """
CREATE TABLE IF NOT EXISTS monitor_symbols (
    symbol          TEXT PRIMARY KEY,        -- 交易对（大写）
    interval        TEXT DEFAULT '1h',
    enabled         INTEGER DEFAULT 1,       -- 1=启用 0=停用
    created_at      TEXT,
    updated_at      TEXT
);
"""

# 多周期监控表（v7，2026-09-16，多周期共振 Phase 0）：一个交易对可同时挂多个
# K线周期，每行 = 一个 (symbol, interval) 监控组合，可独立启停。
# monitor_symbols.enabled 仍是**品种级总开关**（关=该品种全部周期暂停）；
# 旧单周期写路径（upsert_monitor_symbol / set_monitor_symbol_interval 等）会
# 兼容地把该品种的周期收敛为单行，保持旧面板/CLI 行为不变。
_CREATE_MONITOR_INTERVALS = """
CREATE TABLE IF NOT EXISTS monitor_intervals (
    symbol          TEXT NOT NULL,
    interval        TEXT NOT NULL,
    enabled         INTEGER DEFAULT 1,       -- 1=启用 0=停用（该周期）
    source          TEXT DEFAULT 'manual',   -- v15：手动添加 / 'auto_nest' 按需嵌套自动激活
    created_at      TEXT,
    updated_at      TEXT,
    PRIMARY KEY (symbol, interval)
);
"""

# 自选标的表（v5，2026-09-15）：面板搜索框**无关键字时**排在热门之前的「我的自选」。
# 只影响选标的的便利性，不参与任何计算/推送；顺序按加入时间（added_at, rowid）稳定排，
# 用户自己加的次序不会被字母序打乱。
_CREATE_WATCHLIST = """
CREATE TABLE IF NOT EXISTS watchlist (
    symbol          TEXT PRIMARY KEY,        -- 标的代码（大写）
    note            TEXT DEFAULT '',         -- 可选备注（如"现货对冲腿"）
    added_at        TEXT
);
"""

# ================================================================ I4（2026-09-11）
# Schema 版本化迁移框架。
#
# 原实现（已替换）：靠 _ALERT_SETTINGS_NEW_COLS 字典 + PRAGMA table_info 探测补列，
# 每加一个开关要改两处（CREATE 语句 + 迁移字典），迁移一旦漏写运行期才炸，
# 且无法做「向前/向后」有序迁移。
#
# 新实现：schema_version 表记录当前版本 + _MIGRATIONS 有序迁移列表。
# 加新开关只需追加 (N, _migrate_vN_xxx)，不再改 CREATE 语句。
# 向后兼容：旧库无 schema_version 表 → 版本视为 0 → 依次跑 v1（CREATE IF NOT EXISTS
# 对已存在表是 no-op）+ v2（探测补列，列已存在则 no-op）→ 落到当前版本。

_CREATE_SCHEMA_VERSION = """
CREATE TABLE IF NOT EXISTS schema_version (
    version     INTEGER NOT NULL,
    updated_at  TEXT
);
"""

# I8/S5（2026-09-11）：操作审计日志。谁在何时改了预警/推送设置、启停了进程，
# 此前仅进文本日志无结构化记录，事后无法追溯。新增 audit_log 表结构化落库。
_CREATE_AUDIT_LOG = """
CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    actor       TEXT DEFAULT 'user',
    action      TEXT NOT NULL,
    target      TEXT,
    old_value   TEXT,
    new_value   TEXT,
    source      TEXT DEFAULT 'panel'
);
"""

# 当前 schema 版本（= _MIGRATIONS 里最高的版本号）
SCHEMA_VERSION = 21

# 审计表索引（审计 S2-2，2026-09-16）：此前 audit_log **零索引**，
# 面板「运维」按 action 过滤是全表扫；保留策略的删除也依赖 id 排序。
_CREATE_AUDIT_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_audit_action_id ON audit_log(action, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts)",
)

# ================================================================ v20（2026-11-14）
# P0 信号生命周期可见 + P2 告警反馈 / 数据运维（契约 P0-P2-CONTRACT.md §1）。
#
# qjt_events：区间套（QJT）父级候选的**生命周期**。此前 qjt.py 只写日志/内存
# （deque 500 条，重启即丢），手机端无法回答"这个一买后来确认了吗"。
# 每次提交 upsert 为 pending，后台结果/超时再 upsert 同一行（UNIQUE 四元组）。
_CREATE_QJT_EVENTS = """
CREATE TABLE IF NOT EXISTS qjt_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    interval        TEXT NOT NULL,
    point_type      TEXT NOT NULL,      -- seg_buy1 / seg_sell1 / seg_buy2...
    anchor          TEXT NOT NULL,      -- 父级锚定段 start_dt
    bar_dt          TEXT,               -- 父级信号 K 线时间
    state           TEXT NOT NULL,      -- pending / confirmed / failed
    kind            TEXT,               -- first / second / third
    child_interval  TEXT,
    child_zs        INTEGER,
    child_point     TEXT,               -- 子级确认点类型（seg_buy1…），null=未确认
    lag_seconds     REAL,
    reason          TEXT,
    UNIQUE(symbol, interval, point_type, anchor)
);
"""

_CREATE_QJT_INDEX = """
CREATE INDEX IF NOT EXISTS idx_qjt_recent ON qjt_events(updated_at DESC);
"""

# level_snapshots：每个 (symbol, interval) 最新一份 LevelGraph 快照（JSON）。
# 面板/H5 的"级别图"以前只能从推送文案里看一行摘要；快照让前端可展开
# operation/chain/parent/child/available/trend。只保留**最新一份**（UPSERT）。
_CREATE_LEVEL_SNAPSHOTS = """
CREATE TABLE IF NOT EXISTS level_snapshots (
    symbol          TEXT NOT NULL,
    interval        TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    payload_json    TEXT NOT NULL,
    PRIMARY KEY(symbol, interval)
);
"""

# signal_feedback：用户对单条信号的「对 / 错 / 待观察」反馈（P2 告警反馈闭环）。
# 主键=signals.id（一条信号一个反馈，重复评价覆盖）。
_CREATE_SIGNAL_FEEDBACK = """
CREATE TABLE IF NOT EXISTS signal_feedback (
    signal_id       INTEGER PRIMARY KEY,   -- signals.id
    rating          TEXT NOT NULL,         -- good / bad / neutral
    note            TEXT DEFAULT '',
    updated_at      TEXT NOT NULL
);
"""

_FEEDBACK_RATINGS = ("good", "bad", "neutral")
_QJT_STATES = ("pending", "confirmed", "failed")

# 旧库补列迁移：列名 -> (类型, 默认值)。SQLite ALTER TABLE ADD COLUMN 无法带 IF NOT EXISTS，
# 所以用 PRAGMA table_info 探测缺失列再逐列补。v2 迁移沿用此字典。
_ALERT_SETTINGS_NEW_COLS = {
    "time_window": "INTEGER DEFAULT 0",
    "start_hour": "TEXT DEFAULT '08:00'",
    "end_hour": "TEXT DEFAULT '22:00'",
    "tz_offset": "INTEGER DEFAULT 8",
    "trigger_mode": "TEXT DEFAULT 'both'",
    "buy1_alert": "INTEGER DEFAULT 0", "sell1_alert": "INTEGER DEFAULT 0",
    "div_alert": "INTEGER DEFAULT 1", "buy3_alert": "INTEGER DEFAULT 1",
    "sell3_alert": "INTEGER DEFAULT 1",
    "zone_div_alert": "INTEGER DEFAULT 1", "zone_cnl_alert": "INTEGER DEFAULT 1",
    "seg_div_alert": "INTEGER DEFAULT 1",   # 段背驰（v11）
    "symbols": "TEXT DEFAULT ''",
    "tg_token": "TEXT DEFAULT ''",
    "tg_chat_id": "TEXT DEFAULT ''",
}


def _get_schema_version(conn) -> int:
    """读当前 schema 版本；无 schema_version 表（旧库）返回 0。"""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
    ).fetchone()
    if row is None:
        return 0
    v = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
    return int(v[0]) if v else 0


def _set_schema_version(conn, version: int) -> None:
    """写 schema 版本（单行表，先清后插）。"""
    conn.execute(_CREATE_SCHEMA_VERSION)
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version (version, updated_at) VALUES (?, ?)",
                 (version, utcnow_str()))


def _migrate_v1_baseline(conn) -> None:
    """v1：初始建表（8 张表，全部 CREATE IF NOT EXISTS，对旧库幂等）。"""
    conn.execute(_CREATE_SIGNALS)
    conn.execute(_CREATE_STATUS)
    conn.execute(_CREATE_INDEX)
    conn.execute(_CREATE_UNIQUE)
    conn.execute(_CREATE_ALERT_SETTINGS)
    conn.execute(_CREATE_PUSH_SETTINGS)
    conn.execute(_CREATE_MONITOR_HEALTH)
    conn.execute(_CREATE_MONITOR_SYMBOLS)


def _migrate_v2_alert_settings_cols(conn) -> None:
    """v2：alert_settings 补齐新增列（原 _migrate_alert_settings 探测式补列）。

    新库的 _CREATE_ALERT_SETTINGS 已含全部列，此处探测为 no-op；
    旧库（v1 之前建的窄表）逐列 ALTER ADD COLUMN 补齐。
    """
    existing = {r[1] for r in conn.execute("PRAGMA table_info(alert_settings)")}
    for col, decl in _ALERT_SETTINGS_NEW_COLS.items():
        if col not in existing:
            conn.execute(f"ALTER TABLE alert_settings ADD COLUMN {col} {decl}")
            logger.info("迁移 v2 alert_settings：新增列 %s", col)


def _migrate_v3_audit_log(conn) -> None:
    """v3：新增 audit_log 表（I8/S5 操作审计，结构化记录设置变更与进程启停）。

    演示 I4 框架可扩展性：加新表只需追加一个迁移函数，不必改其他 CREATE 语句。
    """
    conn.execute(_CREATE_AUDIT_LOG)
    logger.info("迁移 v3：新增 audit_log 表")


def _migrate_v4_zone_divergence(conn) -> None:
    """v4（2026-09-14）：引入片区级 DIF 背离通道，移除段/线段背驰通道与历史信号。

    · alert_settings 补列 zone_div_alert / zone_cnl_alert（默认1）。
    · 删除已废弃的 seg_div_alert 列（SQLite 3.35+ 支持 DROP COLUMN；老版本静默跳过，
      残留列不影响读写——get/save 只按已知键取用）。
    · 清理历史「段背驰」信号行（div_type ∈ seg_top/seg_bot），与新模型对齐。
    """
    existing = {r[1] for r in conn.execute("PRAGMA table_info(alert_settings)")}
    for col in ("zone_div_alert", "zone_cnl_alert"):
        if col not in existing:
            conn.execute(f"ALTER TABLE alert_settings ADD COLUMN {col} INTEGER DEFAULT 1")
            logger.info("迁移 v4 alert_settings：新增列 %s", col)
    if "seg_div_alert" in existing:
        try:
            conn.execute("ALTER TABLE alert_settings DROP COLUMN seg_div_alert")
            logger.info("迁移 v4 alert_settings：删除废弃列 seg_div_alert")
        except sqlite3.OperationalError as exc:
            logger.warning("迁移 v4：删除 seg_div_alert 列失败（保留残留、无影响）: %s", exc)
    cur = conn.execute(
        "DELETE FROM signals WHERE div_type IN ('seg_top','seg_bot')")
    if cur.rowcount:
        logger.info("迁移 v4：清理历史段背驰信号 %d 条", cur.rowcount)


def _migrate_v5_watchlist(conn) -> None:
    """v5（2026-09-15）：新增 watchlist 自选表。

    面板搜索框「无关键字」时先展示自选再展示热门，纯 UI 便利性，
    不参与任何计算/推送，故只需建表、无历史数据搬迁。
    """
    conn.execute(_CREATE_WATCHLIST)
    logger.info("迁移 v5：新增 watchlist 自选表")


def _migrate_v6_audit_indexes(conn) -> None:
    """v6（2026-09-16，审计 S2-2）：给 audit_log 补索引。

    audit_log 自 v3 引入后一直零索引：面板「运维」按 action 过滤是全表扫，
    行数一多就明显变慢；保留策略的「保留最近 N 条」也长期依赖 id 扫描。
    纯加索引，不动数据、不动语义。

    ⚠️ 必须先确保表存在：实测发现「版本号标 v4、却没有 audit_log 表」的库
    （手工构造 / 精简过的库）会在建索引时抛 `no such table` → 整个 init_db 崩溃。
    故这里先跑一次 `CREATE TABLE IF NOT EXISTS`（幂等），使本迁移自足。
    """
    conn.execute(_CREATE_AUDIT_LOG)
    for ddl in _CREATE_AUDIT_INDEXES:
        conn.execute(ddl)
    logger.info("迁移 v6：audit_log 补索引（action,id DESC / ts）")


def _migrate_v7_monitor_intervals(conn) -> None:
    """v7（2026-09-16，多周期共振 Phase 0）：新增 monitor_intervals 多周期表。

    · 建表（幂等）；
    · 种子迁移：monitor_symbols 里每个非空 interval 的行 → monitor_intervals
      单行（enabled=1；品种级停用仍由 monitor_symbols.enabled 把关，不丢信息）。
    旧列 monitor_symbols.interval 保留为遗留字段（旧展示代码仍读它），监控进程
    的数据源改读 get_enabled_interval_targets()（两表 join）。
    """
    conn.execute(_CREATE_MONITOR_INTERVALS)
    cur = conn.execute(
        """INSERT OR IGNORE INTO monitor_intervals
           (symbol, interval, enabled, created_at, updated_at)
           SELECT symbol, interval, 1, COALESCE(created_at, updated_at),
                  COALESCE(updated_at, created_at)
           FROM monitor_symbols
           WHERE symbol IS NOT NULL AND TRIM(COALESCE(interval, '')) != ''""")
    if cur.rowcount:
        logger.info("迁移 v7：monitor_symbols → monitor_intervals 种子 %d 行",
                    cur.rowcount)


def _migrate_v11_segment_signals(conn) -> None:
    """v11（2026-09-18，全栈审查 P1-1 / P2-18 / P2-20）：

    · alert_settings 补 `seg_div_alert`（默认 1）——段背驰此前**完全没有告警链路**
      （`check_segment_divergence` 只被 chart.py 调用、只画图），接上后需要独立开关；
    · engine_status 补 `seg_count` —— `status()` 早已返回段数却无处可存，
      面板无法观测段体系是否真的在工作；
    · signals 补 `bar_dt` / `source` 索引 —— `query_signals(limit=N)` 无 symbol
      过滤、`delete_signals(source=...)` 都只能全表扫。

    全部纯加列 / 加索引，不动数据、不改语义。每步都先 CREATE ... IF NOT EXISTS，
    保证「版本号标 v11 但表被精简过」的库也能自足跑通（v6/v8 同款坑）。
    """
    conn.execute(_CREATE_ALERT_SETTINGS)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(alert_settings)")}
    if "seg_div_alert" not in cols:
        conn.execute(
            "ALTER TABLE alert_settings ADD COLUMN seg_div_alert INTEGER DEFAULT 1")
        logger.info("迁移 v11 alert_settings：新增列 seg_div_alert")

    conn.execute(_CREATE_STATUS)
    ecols = {r[1] for r in conn.execute("PRAGMA table_info(engine_status)")}
    if "seg_count" not in ecols:
        conn.execute(
            "ALTER TABLE engine_status ADD COLUMN seg_count INTEGER DEFAULT 0")
        logger.info("迁移 v11 engine_status：新增列 seg_count")

    conn.execute(_CREATE_SIGNALS)
    # ⚠️ 不能无条件建索引：手工构造的旧库（如测试里的 v1 窄表）可能**没有 source
    # 列**，而 `_CREATE_SIGNALS` 是 CREATE IF NOT EXISTS（已存在则不动、不补列），
    # 此时 CREATE INDEX 会抛 "no such column: source" 把整个 init_db 炸掉。
    scols = {r[1] for r in conn.execute("PRAGMA table_info(signals)")}
    if "bar_dt" in scols:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_signals_bar_dt ON signals(bar_dt DESC)")
    if "source" in scols:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_signals_source ON signals(source)")
    logger.info("迁移 v11：signals 补索引（bar_dt / source，缺列则跳过）")


def _migrate_v12_segment_points(conn) -> None:
    """v12（2026-09-19）：段级六买卖点（段一/二/三买 + 段一/二/三卖）告警通道。

    alert_settings 补 `seg_bp_alert`（默认 1）——六个段级买卖点共用一路开关：
    段体系本身已有 SYS_SEGMENT_ENABLED 总闸与 seg_div_alert（段背驰）通道，
    买卖点再拆六列会让面板通道清单膨胀且难以维护。

    纯加列，不动数据、不改语义；先 CREATE IF NOT EXISTS 再按 PRAGMA 探测补列，
    保证「版本号标 v12 但表被精简过」的库也能自足跑通（v6/v8/v11 同款坑）。
    """
    conn.execute(_CREATE_ALERT_SETTINGS)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(alert_settings)")}
    if "seg_bp_alert" not in cols:
        conn.execute(
            "ALTER TABLE alert_settings ADD COLUMN seg_bp_alert INTEGER DEFAULT 1")
        logger.info("迁移 v12 alert_settings：新增列 seg_bp_alert")


def _migrate_v13_signal_bi_engine(conn) -> None:
    """v13（2026-09-26）：signals 补 `bi_engine` —— **落库口径**（czsc / refined）。

    为什么必须加（而不是"以后再说"）：笔引擎开关切到 `refined` 后，监控进程
    （`main.py`，2026-09-26 08:27 起 `env BI_ENGINE=refined`）把 refined 口径的信号
    写进了同一张表，而表里**没有任何字段能区分口径** ⇒ 887 行旧数据与新数据混在一起
    且**事后无法分离**。这是数据完整性问题，不是优化项。

    **历史行一律标 `czsc`**（用户 2026-09-26 拍板）：加列之前写入的行必然是 czsc 口径
    （切换发生在加列之前）。保留历史、可筛选、可回溯。

    纯加列 + 一次性回填；先 CREATE IF NOT EXISTS 再按 PRAGMA 探测补列，
    保证「版本号标 v13 但表被精简过」的库也能自足跑通（v6/v8/v11/v12 同款坑）。
    """
    conn.execute(_CREATE_SIGNALS)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(signals)")}
    if "bi_engine" not in cols:
        conn.execute("ALTER TABLE signals ADD COLUMN bi_engine TEXT")
        logger.info("迁移 v13 signals：新增列 bi_engine")
    # 回填：加列前的行都是 czsc 口径（切换发生在加列之后）
    n = conn.execute(
        "UPDATE signals SET bi_engine='czsc' WHERE bi_engine IS NULL OR bi_engine=''"
    ).rowcount
    if n:
        logger.info("迁移 v13 signals：%d 行历史信号回填 bi_engine='czsc'", n)


def _migrate_v14_tent_stats(conn) -> None:
    """v14（2026-09-26）：engine_status 补暂定信号计数（`tent_raised/retracted/confirmed`）。

    为什么要统计（此前**完全没有**）：段买卖点有两套触发档位
    （`SEG_BP_TRIGGER`：`reversed_bi` 现状 / `segment_formed` 更早但更易撤销），
    选哪个取决于"撤销率"——实测更早那档点量 +48%，新增点里 78% 的锚定段最终消失。
    没有这项统计就只能凭感觉取舍。

    **纯加列**：不写数据、不改语义（旧库新列默认 0，面板显示"自进程启动以来"）。
    先 CREATE IF NOT EXISTS 再按 PRAGMA 探测补列（v6/v8/v11/v12/v13 同款套路）。
    """
    conn.execute(_CREATE_STATUS)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(engine_status)")}
    for col in ("tent_raised", "tent_retracted", "tent_confirmed"):
        if col not in cols:
            conn.execute(f"ALTER TABLE engine_status ADD COLUMN {col} INTEGER DEFAULT 0")
            logger.info("迁移 v14 engine_status：新增列 %s", col)


def _migrate_v15_nest_source(conn) -> None:
    """v15（2026-10-01）：`monitor_intervals` 补 `source` —— 区分**手动**与**按需嵌套自动激活**。

    为什么必须加：按需嵌套监测（P0）会在段背驰触发时**自动往本表插行**。若没有来源列：
      · 用户会在面板看到**凭空多出来的周期**却不知从哪来；
      · 无法只清理自动行 —— 自动激活的结果必须与手动配置**可分离**；
      · 无法统计「激活频率 / 自动 vs 手动比例」—— 而**这正是 P0 阶段唯一的核心产出**。
    这是数据可解释性问题，不是优化项。

    历史行一律标 `manual`（加列前不存在自动激活）。纯加列 + 一次性回填；
    先 CREATE IF NOT EXISTS 再按 PRAGMA 探测补列（v6/v8/v11/v12/v13/v14 同款套路）。
    """
    conn.execute(_CREATE_MONITOR_INTERVALS)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(monitor_intervals)")}
    if "source" not in cols:
        conn.execute("ALTER TABLE monitor_intervals ADD COLUMN source TEXT")
        logger.info("迁移 v15 monitor_intervals：新增列 source")
    n = conn.execute(
        "UPDATE monitor_intervals SET source='manual' "
        "WHERE source IS NULL OR source=''").rowcount
    if n:
        logger.info("迁移 v15 monitor_intervals：%d 行历史回填 source='manual'", n)


def _migrate_v16_confirm_source(conn) -> None:
    """v16（2026-10-01）：`signals` 补 `confirm_source` —— 记录**这条信号"因为什么"被判为强确认**。

    为什么必须加（这是强度阶梯改造「先只归因」那一步的落点）：
      · 改造前 `_alert_silent()` 是四个布尔量的 `or`，**无法归因** ——
        只知道"响了"，不知道是 `zone_overlap` 还是 `resonance` 让它响的；
      · 回测实测这四档**无一有正面证据**，其中 `resonance` **显著负向**
        （t=−3.65）⇒ 没有归因就无法回答"哪一档真的有效"，也就无法决定去留；
      · 归因必须与信号**同表同时刻**落盘，否则事后无法把"响/静默"与结果配对。

    取值 = `main._CONFIRM_LADDER` 中**最强的一档**（`bi_seg_sync`/`zone_confirmed`/
    `zone_overlap`/`tentative`/`resonance`/`nest`），无任何确认时为 NULL。
    ⚠️ **本列只记录，不参与任何判定** —— 是否"点亮"由 `ALERT_LOUD_SOURCES` 决定。

    纯加列：不改语义、不回填历史（旧行的归因**无从考证**，写默认值等于造数据）。
    先 CREATE IF NOT EXISTS 再按 PRAGMA 探测补列（v6/v8/v11/v12/v13/v14/v15 同款套路）。
    """
    conn.execute(_CREATE_SIGNALS)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(signals)")}
    if "confirm_source" not in cols:
        conn.execute("ALTER TABLE signals ADD COLUMN confirm_source TEXT")
        logger.info("迁移 v16 signals：新增列 confirm_source")


def _migrate_v17_signal_anchor(conn) -> None:
    """v17（2026-10-01）：`signals` 补 `anchor` —— 记录信号的**锚定键**，使配对可精确。

    为什么必须加：嵌套暂定点（P2）的「**坐实率**」此前只能按
    「同 `(symbol, interval, div_type)` + 时间在后」**近似配对**
    （`scripts/nest_point_stats.py` 的口径，文档里也自认是近似）——
    而 `seg_buy1` 这类类型在几个月内会出现多次，**不同锚定段会被混配**，
    导致坐实率虚高。P3（是否接推送）的**唯一门禁**就是这个数字 ⇒ 必须可信。

    取值口径（各链路已有的稳定键，不新增计算）：
      · 段背驰 / 段买卖点：**锚定段 `start_dt`**（笔对齐、虚拟段延伸时不变）
      · 笔级：**锚定笔 `bi_sdt`**
      · 嵌套点：**其切片基准段 `start_dt`**（与真实段点同源，可对齐）

    纯加列；**不回填历史**（旧行无锚定键，编造等于污染配对）。
    先 CREATE IF NOT EXISTS 再按 PRAGMA 探测补列（v6/v8/v11/v12/v13/v14/v15/v16 同款套路）。
    """
    conn.execute(_CREATE_SIGNALS)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(signals)")}
    if "anchor" not in cols:
        conn.execute("ALTER TABLE signals ADD COLUMN anchor TEXT")
        logger.info("迁移 v17 signals：新增列 anchor")


def _migrate_v18_bi2_alert(conn) -> None:
    """v18（2026-10-07）：alert_settings 补列 buy2_alert / sell2_alert。

    此前「二买/二卖」**故意不在**通道开关表内（`SIGNAL_ALERT_COL` 不映射）⇒
    `_channel_enabled` 一律放行，用户无法关闭这类推送。补列后与一买/三买同权。

    ⚠️ DEFAULT 0：新列落库即为「关」——与其它笔级通道（DEFAULT_SYSTEM=segment
    口径）一致；要收二买/二卖需在面板显式打开。
    """
    existing = {r[1] for r in conn.execute("PRAGMA table_info(alert_settings)")}
    for col in ("buy2_alert", "sell2_alert"):
        if col not in existing:
            conn.execute(
                f"ALTER TABLE alert_settings ADD COLUMN {col} INTEGER DEFAULT 0")
            logger.info("迁移 v18 alert_settings：新增列 %s", col)


def _migrate_v19_fill_point_alert(conn) -> None:
    """v19（2026-11-09）：alert_settings 补列 fill_point_alert（补全点推送总开关）。

    补全点此前只能改 .env 的 FILL_POINT_PUSH_ENABLED，面板/手机设置里没有开关。
    迁移时对已有主行默认打开（当前用户明确要求收补全点）；之后可在手机设置里关。
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(alert_settings)")}
    if "fill_point_alert" not in cols:
        conn.execute("ALTER TABLE alert_settings ADD COLUMN fill_point_alert INTEGER DEFAULT 0")
        conn.execute("UPDATE alert_settings SET fill_point_alert = 1 WHERE key = 'main'")
        logger.info("迁移 v19 alert_settings：新增列 fill_point_alert（默认开）")


def _migrate_v21_signal_void_trace(conn) -> None:
    """v21（2026-12-12 时间分层架构）：signals 加「作废 / 回溯」两列。

    背景：段划分改为时间分层（确认段 strict + 虚拟段 race）后，虚拟段报出的买卖点
    锚定段可能被 strict 重划（合并/拆分）。旧库没有结构化记录，无法回答
    「这个买卖点的锚定段后来被修正了吗」。

    · voided    1 = 锚定段被 strict 重划、原信号判作废（保留作废标记）；
    · traceback 1 = 该信号是 strict 结构上回溯标记的「正确买卖点」。

    幂等：列存在则跳过；默认 0 保持旧信号语义不变。
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(signals)")}
    if "voided" not in cols:
        conn.execute("ALTER TABLE signals ADD COLUMN voided INTEGER DEFAULT 0")
        logger.info("迁移 v21 signals：新增列 voided")
    if "traceback" not in cols:
        conn.execute("ALTER TABLE signals ADD COLUMN traceback INTEGER DEFAULT 0")
        logger.info("迁移 v21 signals：新增列 traceback")


def _migrate_v20_qjt_levels_feedback(conn) -> None:
    """v20（2026-11-14，P0/P2 契约）：QJT 生命周期 / 级别快照 / 信号反馈三张表。

    背景：qjt.py 此前只写日志 + 内存 deque（重启即丢），手机端无法回答
    「这个一买后来确认了吗」；LevelGraph 只进推送文案；信号没有用户反馈入口。
    三张表分别承载：QJT 状态机落库、每组合最新级别快照、单条信号的对/错评价。

    幂等：全部 CREATE IF NOT EXISTS（重复跑 v20 或旧库升级都安全）；
    索引 IF NOT EXISTS。
    """
    conn.execute(_CREATE_QJT_EVENTS)
    conn.execute(_CREATE_QJT_INDEX)
    conn.execute(_CREATE_LEVEL_SNAPSHOTS)
    conn.execute(_CREATE_SIGNAL_FEEDBACK)
    logger.info("迁移 v20：新增 qjt_events / level_snapshots / signal_feedback")


# 有序迁移列表：(目标版本, 迁移函数)。init_db 按序跑所有 > 当前版本的迁移。
# 未来加新表/新列：追加 (N, _migrate_vN_xxx) 并把 SCHEMA_VERSION 提到 N 即可。
_MIGRATIONS = [
    (1, _migrate_v1_baseline),
    (2, _migrate_v2_alert_settings_cols),
    (3, _migrate_v3_audit_log),
    (4, _migrate_v4_zone_divergence),
    (5, _migrate_v5_watchlist),
    (6, _migrate_v6_audit_indexes),
    (7, _migrate_v7_monitor_intervals),
    (11, _migrate_v11_segment_signals),
    (12, _migrate_v12_segment_points),
    (13, _migrate_v13_signal_bi_engine),
    (14, _migrate_v14_tent_stats),
    (15, _migrate_v15_nest_source),
    (16, _migrate_v16_confirm_source),
    (17, _migrate_v17_signal_anchor),
    (18, _migrate_v18_bi2_alert),
    (19, _migrate_v19_fill_point_alert),
    (20, _migrate_v20_qjt_levels_feedback),
    (21, _migrate_v21_signal_void_trace),
]


_dir_perms_set: set[str] = set()


def _db_path() -> str:
    path = config.DB_PATH
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
        # S2（2026-09-11）：收紧 data/ 目录权限，防止同机其他账户读取 SQLite 库
        # （库里存有 Telegram Bot Token / Chat ID 等凭据，见 push_settings 表）。
        # 每进程每目录只设一次，避免每次 _db_path 都 syscall。
        if directory not in _dir_perms_set:
            if os.name == "posix":
                try:
                    os.chmod(directory, 0o700)
                    _dir_perms_set.add(directory)
                except OSError as exc:
                    logger.debug("收紧 data 目录权限失败（忽略）: %s", exc)
            elif os.name == "nt":
                # 2026-09-18（全栈审查 P0-1）：Windows 的 chmod 不映射 ACL，此前
                # 直接跳过、只在 README 里"提示用户自己收紧" —— 等于没有防护。
                # 这里用 icacls 显式去掉继承并只授予当前用户 + SYSTEM，
                # 与 POSIX 0700 对齐。失败不阻断启动（权限收紧是加固不是前提）。
                _dir_perms_set.add(directory)   # 先标记，避免每次启动都重试
                try:
                    user = getpass.getuser()
                    subprocess.run(
                        ["icacls", directory, "/inheritance:r", "/Q",
                         "/grant:r", f"{user}:(OI)(CI)F", "SYSTEM:(OI)(CI)F"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        check=False, timeout=10,
                    )
                    logger.debug("已收紧 data 目录 ACL（仅 %s / SYSTEM 可访问）",
                                 user)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("收紧 data 目录 ACL 失败（忽略）: %s", exc)
    return path


# ---------------------------------------------------------------- 连接管理
# P0-1：连接改为**线程本地长连接**。原实现每次操作都
#   connect() → PRAGMA journal_mode=WAL → ... → close()
# 实测单次 ~105ms，其中：
#   - `PRAGMA journal_mode=WAL` 是**数据库级持久化**设置，只需设一次；
#     每次重设都要额外拿一次排他锁（实测 23ms）；
#   - 每次 close() 都是当时的「最后一个连接」，会触发 WAL checkpoint + fsync
#     （实测 78ms，Windows 上尤其慢）。
# 改为长连接后单次操作 0.009ms（约 1 万倍），WAL 只在 init_db() 里设一次。
#
# 锁改为可重入（存在嵌套调用：save_buy_signal → save_signal）。
_local = threading.local()


def _conn() -> sqlite3.Connection:
    """取当前线程的长连接。DB 路径变化时（测试切换 DB_PATH）自动重建。"""
    path = _db_path()
    conn = getattr(_local, "conn", None)
    if conn is not None and getattr(_local, "path", None) != path:
        with contextlib.suppress(Exception):
            conn.close()
        conn = None
    if conn is None:
        conn = sqlite3.connect(path, timeout=10)
        # 只设连接级参数；journal_mode 是库级的，见 init_db()
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
        # 统一行工厂：所有查询直接 dict(row)，无需每个函数临时设置/还原
        # （旧写法在异常路径下会把 row_factory=None 漏在外面）
        conn.row_factory = sqlite3.Row
        _local.conn = conn
        _local.path = path
    return conn


def reset_connections() -> None:
    """关闭并丢弃本线程长连接（测试切换 DB / 进程退出时调用）。"""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        with contextlib.suppress(Exception):
            conn.close()
    _local.conn = None
    _local.path = None


@contextmanager
def _connect():
    """连接上下文：复用线程本地长连接，锁住整个使用期，异常显式 rollback。"""
    with _lock:
        conn = _conn()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


_init_done = False
_init_path: str | None = None
_init_lock = threading.Lock()


def init_db() -> str:
    """建库建表，返回数据库路径。幂等，且**每个 DB 路径只真正执行一次**。

    原 P2-1：web.py 每次 Streamlit rerun 都会调用，日志里「数据库就绪」几十行刷屏。
    P0-6：路径感知——测试把 DB_PATH 切到临时库后必须重新建表，否则沿用旧的
    _init_done=True 会让临时库保持为空，用例以诡异方式失败。
    """
    global _init_done, _init_path
    path = _db_path()
    if _init_done and _init_path == path:
        return path
    with _init_lock:
        if _init_done and _init_path == path:
            return path
        with _connect() as conn:
            # 库级设置只在这里做一次（持久生效，无需每个连接重复设置）
            conn.execute("PRAGMA journal_mode=WAL")
            # I4：版本化迁移。读当前版本 → 按序跑所有更高版本的迁移 → 逐次落版本号。
            # 旧库无 schema_version 表时版本视为 0，会依次跑 v1（建表，幂等）+ v2（补列）。
            current = _get_schema_version(conn)
            for target, migrate_fn in _MIGRATIONS:
                if current < target:
                    logger.info("执行 schema 迁移 v%d → v%d", current, target)
                    migrate_fn(conn)
                    _set_schema_version(conn, target)
                    current = target
            # I3/D1：prune_signals 已移到 main.heartbeat_loop 每 24h 调一次，
            # 不再只在 init_db 调一次（原实现对长期不重启进程完全不生效）。
        _init_done = True
        _init_path = path
        logger.info("数据库就绪: %s (schema v%d)", os.path.abspath(path), current)
        return path


def _norm_anchor(value) -> str | None:
    """锚定键归一化（v17）：接受 `datetime` 或 ISO 字符串，统一成**秒级字符串**。

    为什么必须归一化：各链路传进来的形态不同 ——
      · `main` 传段的 `start_dt` / 笔的 `bi_sdt`（**datetime**）；
      · `nest_trigger` 走 `_iso()` ⇒ `"2026-10-01T00:00:00"`（**带 `T`**）。
    若不统一，同一个锚定段会以 `"…T00:00:00"` 与 `"… 00:00:00"` 两种形态落库，
    **配对永远命中不了** —— 而"配对"正是本列存在的唯一目的。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    s = str(value).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return s                      # 非时间型锚定键（如笔键）：原样保留


def save_signal(
    symbol: str,
    interval: str,
    result: dict,
    price: float,
    bar_dt,
    pushed: bool = False,
    source: str = "realtime",
    traceback: bool = False,
) -> int | None:
    """写入一条背驰信号，返回写入行的 id（UPSERT 时返回已有行 id）。

    I3/D2（2026-09-11）：ON CONFLICT 此前只更新 pushed，导致 --scan 回放重跑时
    price/message/ratio/area_* 等业务字段残留旧值，历史信号与当前算法口径不一致。
    现改为冲突时刷新全部非键业务字段（div_level/price/zs_zd/zs_zg/area_in/
    area_out/ratio/source/message），pushed 仍取 MAX（任一次推送过即保持已推送），
    created_at 保留首次入库时间不覆盖。
    """
    if isinstance(bar_dt, datetime):
        bar_dt = bar_dt.strftime("%Y-%m-%d %H:%M:%S")
    # 落库口径（v13）：写"这一行是由哪个笔引擎算出来的"。切引擎后可区分/可筛选。
    # ON CONFLICT 也刷新它 —— 业务字段被重算时口径跟着更新，语义才自洽
    # （与 div_level/price/… 一视同仁；"首次由谁产生"不是本列要表达的东西）。
    bi_engine = str(getattr(config, "BI_ENGINE", "czsc") or "czsc")
    # v17：锚定键统一归一化（见 `_norm_anchor`）—— 各链路传 datetime 或 ISO 字符串，
    # 格式不统一会导致同一锚定段配不上对，而"配对"正是本列存在的唯一目的。
    _anchor_val = _norm_anchor(result.get("anchor"))
    with _connect() as conn:
        cur = conn.execute(
            """INSERT INTO signals
               (bar_dt, created_at, symbol, interval, div_type, div_level, price,
                zs_zd, zs_zg, area_in, area_out, ratio, pushed, source, message,
                bi_engine, confirm_source, anchor, traceback)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(symbol, interval, bar_dt, div_type) DO UPDATE SET
                 div_level = excluded.div_level,
                 price     = excluded.price,
                 zs_zd     = excluded.zs_zd,
                 zs_zg     = excluded.zs_zg,
                 area_in   = excluded.area_in,
                 area_out  = excluded.area_out,
                 ratio     = excluded.ratio,
                 source    = excluded.source,
                 message   = excluded.message,
                 bi_engine = excluded.bi_engine,
                 -- v16：用 COALESCE 而非直接覆盖 —— 回放/重算路径不带归因（值为 NULL），
                 -- 直接覆盖会把实时链路记下的归因**抹掉**；而归因是**事后不可重建**的
                 -- （要求当时的 payload 状态）。「有新值才刷新」与其余业务字段的
                 -- 「重算即刷新」并不冲突：后者可重算，前者不可。
                 confirm_source = COALESCE(excluded.confirm_source, signals.confirm_source),
                 -- v17：锚定键与归因同理 —— 回放/重算不带它，且它**不可重建**
                 -- （要求当时的段划分结果），故同样只在有新值时才刷新。
                 anchor    = COALESCE(excluded.anchor, signals.anchor),
                 traceback = MAX(signals.traceback, excluded.traceback),
                 pushed    = MAX(signals.pushed, excluded.pushed)""",
            (
                str(bar_dt),
                utcnow_str(),
                symbol, interval, result.get("div_type"), result.get("div_level"),
                price, result.get("zs_zd"), result.get("zs_zg"),
                result.get("area_in"), result.get("area_out"), result.get("ratio"),
                1 if pushed else 0, source, result.get("message", ""),
                bi_engine, result.get("confirm_source"), _anchor_val,
                1 if traceback else 0,
            ),
        )
        sig_id = cur.lastrowid
    # W-4（2026-10-02 审计 S-3）：带上行 id。此前本行只有 symbol/div_type/bar_dt，
    # 与 main侧「推送结果: 成功/失败」**无法建立对应**（实测 193 条推送结果对不上
    # 任何一条 DB 行）⇒ 推送失败时无法定位是哪条信号。`sig_id` 同时进 main 的
    # 推送 tag 与本行日志，两边即可 join。
    logger.info("信号已入库: id=%s %s %s (%s) pushed=%s",
                sig_id, symbol, result.get("div_type"), bar_dt,
                1 if pushed else 0)
    return sig_id


def save_buy_signal(
    symbol: str,
    interval: str,
    result,
    price: float,
    bar_dt,
    pushed: bool = False,
    source: str = "realtime",
) -> int | None:
    """写入一条买点信号（一买/二买/三买），返回写入行 id。

    复用 signals 表，div_type 用 buy1/buy2/buy3 区分，与背驰 top/bot 互不冲突。
    result 来自 ChanlunEngine.check_buy_point()（BuyPointResult dataclass）。
    """
    # 兼容 dict 与 BuyPointResult dataclass
    # D7（2026-09-11）：原 asdict/dict 三元判断冗余——_DictLikeMixin 提供
    # keys()+__getitem__，dict(result) 对 dataclass 与 plain dict 同样适用。
    mapped = dict(result)
    mapped["div_type"] = mapped.get("buy_type") or result.get("buy_type")
    mapped["div_level"] = "buy"  # 标记为买点类信号
    sig_id = save_signal(symbol, interval, mapped, price, bar_dt,
                         pushed=pushed, source=source)
    logger.info("买点已入库: %s %s", symbol, result.get("buy_type"))
    return sig_id


def save_sell_signal(
    symbol: str,
    interval: str,
    result,
    price: float,
    bar_dt,
    pushed: bool = False,
    source: str = "realtime",
) -> int | None:
    """写入一条卖点信号（一卖/二卖/三卖），返回写入行 id。

    P0-2（2026-09-10 匹配度报告）：与 save_buy_signal 完全镜像，
    复用 signals 表，div_type 用 sell1/sell2/sell3 区分，div_level="sell"。
    result 来自 ChanlunEngine.check_sell_point()（SellPointResult dataclass）。
    """
    # D7（2026-09-11）：原 asdict/dict 三元判断冗余——_DictLikeMixin 提供
    # keys()+__getitem__，dict(result) 对 dataclass 与 plain dict 同样适用。
    mapped = dict(result)
    mapped["div_type"] = mapped.get("sell_type") or result.get("sell_type")
    mapped["div_level"] = "sell"  # 标记为卖点类信号
    sig_id = save_signal(symbol, interval, mapped, price, bar_dt,
                         pushed=pushed, source=source)
    logger.info("卖点已入库: %s %s", symbol, result.get("sell_type"))
    return sig_id


def save_status(symbol: str, interval: str, status: dict) -> None:
    """写入/更新引擎状态（UPSERT）。"""
    last_bar_dt = status.get("last_bar_dt")
    if isinstance(last_bar_dt, datetime):
        last_bar_dt = last_bar_dt.strftime("%Y-%m-%d %H:%M:%S")
    with _connect() as conn:
        conn.execute(
            """INSERT INTO engine_status
               (symbol, interval, bars, bi_count, zs_count, valid_zs_count,
                seg_count, price, last_bar_dt, updated_at,
                tent_raised, tent_retracted, tent_confirmed)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(symbol, interval) DO UPDATE SET
                 bars=excluded.bars, bi_count=excluded.bi_count,
                 zs_count=excluded.zs_count, valid_zs_count=excluded.valid_zs_count,
                 seg_count=excluded.seg_count,
                 price=excluded.price, last_bar_dt=excluded.last_bar_dt,
                 updated_at=excluded.updated_at,
                 -- ⚠️ COALESCE：`engine.status()` 返回的字典**不含**这三个键，
                 -- 而 save_status 有 5 个调用点（部分传 status()、部分传 st）——
                 -- 直接 covered 会被写空、把计数抹掉。缺省时保持原值。
                 tent_raised=COALESCE(excluded.tent_raised, engine_status.tent_raised),
                 tent_retracted=COALESCE(excluded.tent_retracted, engine_status.tent_retracted),
                 tent_confirmed=COALESCE(excluded.tent_confirmed, engine_status.tent_confirmed)""",
            (
                symbol, interval, status.get("bars"), status.get("bi_count"),
                status.get("zs_count"), status.get("valid_zs_count"),
                # 段数（v11）：status() 早就返回，此前没落库，面板看不到段体系是否在工作
                int(status.get("seg_count") or 0),
                status.get("price"), str(last_bar_dt) if last_bar_dt else None,
                utcnow_str(),
                # v14：暂定计数。status() 不含这三键 → None → COALESCE 保持原值
                status.get("tent_raised"), status.get("tent_retracted"),
                status.get("tent_confirmed"),
            ),
        )


def mark_pushed(signal_id: int, ok: bool = True) -> None:
    """回写推送结果。

    原 P1-5：save_signal(pushed=...) 记的只是「打算推送」，推送失败也显示已推送。
    推送回调里据此把真实结果写回，让面板能区分「已推送」与「推送失败」。
    """
    with _connect() as conn:
        conn.execute(
            "UPDATE signals SET pushed = ? WHERE id = ?",
            (1 if ok else 0, signal_id),
        )


def save_monitor_health(
    pid: int,
    ws_status: str = "",
    ws_detail: str = "",
    error_flag: int = 0,
    error_message: str = "",
) -> None:
    """写入监控进程健康状态（UPSERT，key='main'）。

    - started_at 在每次进程启动（save_monitor_health 被调用）时刷新为当前时间，
      使面板「运行时长」反映本次进程的真实存活时长。
    - last_heartbeat 每次调用都刷新，面板据此判断进程是否存活。
    """
    now = utcnow_str()
    with _connect() as conn:
        conn.execute(
            """INSERT INTO monitor_health
               (key, pid, started_at, last_heartbeat, ws_status, ws_detail,
                error_flag, error_message, updated_at)
               VALUES ('main', ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET
                 pid=excluded.pid, started_at=excluded.started_at,
                 last_heartbeat=excluded.last_heartbeat,
                 ws_status=excluded.ws_status, ws_detail=excluded.ws_detail,
                 error_flag=excluded.error_flag, error_message=excluded.error_message,
                 updated_at=excluded.updated_at""",
            (pid, now, now, ws_status, ws_detail, error_flag, error_message, now),
        )


def touch_monitor_liveness(pid: int) -> None:
    """轻量级存活 ping：仅刷新 last_heartbeat / updated_at，不动 ws_status / error_flag。

    与 5 分钟一次的对账心跳（heartbeat_loop）相互独立，由独立的 liveness_loop
    每隔 LIVENESS_PING_SECONDS 调用一次，专门用于面板实时存活指示——
    让「运行时长 / 最后心跳」能在秒级粒度持续刷新，确认进程存活。
    """
    now = utcnow_str()
    with _connect() as conn:
        conn.execute(
            "UPDATE monitor_health SET last_heartbeat=?, updated_at=? WHERE key='main'",
            (now, now),
        )


def get_monitor_health() -> dict | None:
    """读取监控进程健康状态（面板展示用）。"""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM monitor_health WHERE key='main'"
        ).fetchone()
    return dict(row) if row else None


# 心跳**轮次**标记（2026-09-28，全栈审查 P0-2）：独立 row，只由 5 分钟对账心跳在每轮
# 结束后写。`last_heartbeat` 由 liveness_loop 每 10s 刷新 ⇒ 它只证明"进程还活着"，
# 不能证明"心跳线程还在跑"。心跳线程若死掉，旧判据会让看门狗一直判 RUNNING，
# 而面板显示"存活 + connected"（实测踩到过）。
_HEARTBEAT_ROUND_KEY = "main_hb"


def touch_heartbeat_round(pid: int) -> None:
    """记录**一轮对账心跳已完成**（UPSERT，key='main_hb'）。

    仅 `main.heartbeat_loop()` 在每轮末尾调用；它是"心跳线程活性"的专用信号，
    与 liveness 的秒级 `last_heartbeat` 互补。看门狗同时看两者，才能识别
    「liveness 在刷、心跳已停」这一盲区。
    """
    now = utcnow_str()
    with _connect() as conn:
        conn.execute(
            """INSERT INTO monitor_health (key, pid, started_at, last_heartbeat, updated_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET
                 pid=excluded.pid, last_heartbeat=excluded.last_heartbeat,
                 updated_at=excluded.updated_at""",
            (_HEARTBEAT_ROUND_KEY, pid, now, now, now),
        )


def get_heartbeat_round() -> dict | None:
    """读取最近一轮对账心跳（key='main_hb'）。

    旧版本（≤2026-09-27）从未写过这行 ⇒ 返回 None 时看门狗必须**退回**旧的单信号判据，
    否则升级瞬间会把正在正常运行的实例误判为异常。
    """
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM monitor_health WHERE key=?", (_HEARTBEAT_ROUND_KEY,)
        ).fetchone()
    return dict(row) if row else None


def touch_watchdog_heartbeat(pid: int) -> None:
    """看门狗自身的心跳（`monitor_health` 独立行 key='watchdog'）。

    P2-22：看门狗是「最后一道防线」，却只守护监控进程、**自身无存活可见性**——
    它若静默死掉，面板仍显示监控进程正常，用户会以为一切受保护。这里让看门狗
    每个轮询周期写一次独立心跳，面板据此点亮「看门狗」指示灯 / 判其失联。
    """
    now = utcnow_str()
    with _connect() as conn:
        conn.execute(
            """INSERT INTO monitor_health
                 (key, pid, last_heartbeat, ws_status, ws_detail, updated_at)
               VALUES ('watchdog', ?, ?, '', '', ?)
               ON CONFLICT(key) DO UPDATE SET
                 pid=excluded.pid,
                 last_heartbeat=excluded.last_heartbeat,
                 updated_at=excluded.updated_at""",
            (int(pid), now, now),
        )


def get_watchdog_health() -> dict | None:
    """读取看门狗自身心跳（面板展示用；无记录返回 None）。"""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM monitor_health WHERE key='watchdog'"
        ).fetchone()
    return dict(row) if row else None


def touch_monitor_heartbeat(pid: int, ws_status: str = "", ws_detail: str = "") -> None:
    """刷新心跳与 WS 状态，并在状态恢复正常时重置异常标记。

    原隐患：旧实现只更新 ws_status，不重置 error_flag / error_message——
    一旦 _on_error 触发过 error_flag=1，之后即使连接恢复，面板也永远显示「异常」。
    现约定：只要 ws_status 不在异常集合内（error/reconnect_exhausted），
    就同步清零 error_flag，让面板状态随连接恢复而复位。
    """
    with _connect() as conn:
        if ws_status in ("error", "reconnect_exhausted"):
            conn.execute(
                """UPDATE monitor_health SET
                     last_heartbeat=?, ws_status=?, ws_detail=?, updated_at=?
                   WHERE key='main'""",
                (utcnow_str(), ws_status, ws_detail, utcnow_str()),
            )
        else:
            conn.execute(
                """UPDATE monitor_health SET
                     last_heartbeat=?, ws_status=?, ws_detail=?, updated_at=?,
                     error_flag=0, error_message=''
                   WHERE key='main'""",
                (utcnow_str(), ws_status, ws_detail, utcnow_str()),
            )


def mark_monitor_stopped(reason: str = "进程已退出") -> None:
    """监控进程退出时调用：把 WS 状态落库为 stopped。

    原隐患：旧退出路径（Ctrl+C / 收到退出信号）只停 WS、不清理
    monitor_health——面板在进程死后仍读到 ws_status='connected' 的残留值，
    显示「WS 连接：✅ 已连接」+「已失联」的自相矛盾状态，误导排查方向
    （2026-09-09 实测踩坑：进程 23:58 正常退出，次日上午面板仍显示已连接）。
    """
    with _connect() as conn:
        conn.execute(
            """UPDATE monitor_health SET
                 ws_status='stopped', ws_detail=?, updated_at=?
               WHERE key='main'""",
            (reason, utcnow_str()),
        )


def clean_stale_health() -> None:
    """启动时清理陈旧健康记录：心跳异常古老的残留置为 stopped。

    配合 proc_watchdog 的 STALE_DATA 保护：新进程启动时若发现旧记录是历史残留
    （测试污染 pid=9999999/55555、心跳 2000-01-01 之类），先落 stopped，
    避免面板短暂显示死进程残留的「已连接」。
    """
    row = get_monitor_health()
    if not row or row.get("ws_status") == "stopped":
        return
    hb_raw = row.get("last_heartbeat")
    if not hb_raw:
        return
    try:
        hb = datetime.strptime(hb_raw, "%Y-%m-%d %H:%M:%S")
        if (utcnow_naive() - hb).total_seconds() > config.STALE_HEARTBEAT_MAX_SECONDS:
            mark_monitor_stopped("启动时清理历史残留")
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- 停止信号（P2-2）
# 面板「停止监控进程」写入一个标志文件，监控主循环轮询检测到后优雅退出。
# 用文件而非 OS 信号，规避跨进程 / 跨平台信号差异；监控进程退出前自动清理。
def _monitor_stop_flag_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(config.DB_PATH)),
                       "monitor.stop")


def request_monitor_stop() -> None:
    """写入停止标志，通知监控进程优雅退出。"""
    try:
        with open(_monitor_stop_flag_path(), "w", encoding="utf-8") as f:
            f.write("")
    except OSError as exc:  # noqa: BLE001
        logger.warning("写入停止标志失败: %s", exc)


def clear_monitor_stop() -> None:
    """清理停止标志（监控进程启动 / 退出前调用，避免陈旧标志让新进程立即退出）。"""
    with contextlib.suppress(OSError):
        os.remove(_monitor_stop_flag_path())


def is_monitor_stop_requested() -> bool:
    """是否已请求停止。"""
    return os.path.exists(_monitor_stop_flag_path())


# ---------------------------------------------------------------- 监控交易对
# 合法交易对格式：大写字母数字组合（如 BTCUSDT / 1000SHIB），长度 5~20。
# 拒绝裸符号（BTC/ETH）——2026-09-09 日志出现「初始化交易对 BTC/ETH 失败: 400」，
# 正是把裸符号写进了监控表。
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{5,20}$")


def is_valid_monitor_symbol(symbol: str) -> bool:
    """校验监控交易对是否合法（大写字母数字、长度 5~20）。"""
    return bool(_SYMBOL_RE.match((symbol or "").strip().upper()))


def list_monitor_symbols(enabled_only: bool = False) -> list[dict]:
    """列出监控交易对（含品种级启停）。enabled_only=True 只返回启用的。

    ⚠️ 返回的 `interval` 是 v7 兼容层的**单周期占位列**（每品种一条），
    多周期配置下它只等于其中一个周期。**展示/通知周期请改用
    `describe_monitor_config()` 或 `list_monitor_intervals(symbol)`**，
    否则会重现「配了 3 个周期只显示 1 个」的疏漏（2026-09-16 报障）。
    """
    with _connect() as conn:
        q = "SELECT symbol, interval, enabled FROM monitor_symbols"
        if enabled_only:
            q += " WHERE enabled=1"
        q += " ORDER BY created_at ASC"
        rows = conn.execute(q).fetchall()
    return [dict(r) for r in rows]


def _replace_symbol_intervals(conn, symbol: str, interval: str, now: str) -> None:
    """旧单周期写路径的兼容同步：把该品种的周期收敛为单行（旧语义原样保留）。

    upsert_monitor_symbol / set_monitor_symbol_interval / set_all… 走这里，
    保证旧面板/CLI 只会看到并维护「一品种一周期」，不会意外叠加出多行。
    """
    conn.execute("DELETE FROM monitor_intervals WHERE symbol=?", (symbol,))
    conn.execute(
        "INSERT INTO monitor_intervals"
        " (symbol, interval, enabled, created_at, updated_at)"
        " VALUES (?,?,1,?,?)",
        (symbol, interval, now, now))


def upsert_monitor_symbol(symbol: str, interval: str = "1h",
                          enabled: bool = True, *,
                          enforce_cap: bool = True) -> bool:
    """新增/更新一个监控交易对。symbol 统一大写。返回是否写入成功。

    非法 symbol（空 / 裸符号如 BTC / 含非法字符）会被拒绝并记日志，
    不写入（2026-09-09 排查：裸符号导致币安 400）。

    上限（`MAX_MONITOR_SYMBOLS`，默认 10）在这里做**硬闸门**：面板/CLI 的校验
    属于交互体验，直接调存储层的路径（脚本、误改库后的再写入）也必须挡住。
    只拦「新增」——更新既有行（改周期、启停）永不受限，否则超限后连删改都做不了。
    `enforce_cap=False` 仅供初始化回写等受信路径使用。

    v7：同时把该品种的 monitor_intervals 收敛为单行（兼容旧单周期语义，
    多周期须走 upsert_monitor_interval）。
    """
    symbol = symbol.strip().upper()
    if not is_valid_monitor_symbol(symbol):
        logger.warning(
            "忽略非法监控交易对 %r：应为大写字母数字组合（如 BTCUSDT），长度 5~20",
            symbol,
        )
        return False
    now = utcnow_str()
    cap = int(config.MAX_MONITOR_SYMBOLS)
    with _connect() as conn:
        exists = conn.execute(
            "SELECT 1 FROM monitor_symbols WHERE symbol=?", (symbol,)).fetchone()
        if enforce_cap and cap > 0 and exists is None:
            count = int(conn.execute(
                "SELECT COUNT(*) FROM monitor_symbols").fetchone()[0])
            if count >= cap:
                logger.warning("监控交易对已达上限 %d 个，拒绝新增 %s（请先移除一个）",
                               cap, symbol)
                return False
        conn.execute(
            """INSERT INTO monitor_symbols
               (symbol, interval, enabled, created_at, updated_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(symbol) DO UPDATE SET
                 interval=excluded.interval, enabled=excluded.enabled,
                 updated_at=excluded.updated_at""",
            (symbol, interval, 1 if enabled else 0, now, now),
        )
        _replace_symbol_intervals(conn, symbol, interval, now)
    return True


def set_monitor_symbol_enabled(symbol: str, enabled: bool) -> None:
    """切换单个交易对的启停状态（品种级总开关：关=该品种全部周期暂停）。"""
    with _connect() as conn:
        conn.execute(
            "UPDATE monitor_symbols SET enabled=?, updated_at=? WHERE symbol=?",
            (1 if enabled else 0, utcnow_str(), symbol.strip().upper()),
        )


def remove_monitor_symbol(symbol: str) -> None:
    """移除一个监控交易对（v7：连同其全部周期行）。"""
    symbol = symbol.strip().upper()
    with _connect() as conn:
        conn.execute(
            "DELETE FROM monitor_symbols WHERE symbol=?", (symbol,))
        conn.execute(
            "DELETE FROM monitor_intervals WHERE symbol=?", (symbol,))


def set_monitor_symbol_interval(symbol: str, interval: str) -> None:
    """修改单个交易对的K线周期（interval 须在 intervals.SUPPORTED_INTERVALS 内）。

    v7 兼容：同步把该品种 monitor_intervals 收敛为单行。
    """
    symbol = symbol.strip().upper()
    # P2-19：周期白名单校验（与 set_all_monitor_symbols_interval 等同类函数一致）。
    # 非法周期会被 data_feed 拼进 WS URL，故在此拦截而非等到订阅失败。
    if interval not in config.SUPPORTED_INTERVALS:
        raise ValueError(
            f"非法周期 {interval!r}：必须在 {config.SUPPORTED_INTERVALS} 内")
    now = utcnow_str()
    with _connect() as conn:
        conn.execute(
            "UPDATE monitor_symbols SET interval=?, updated_at=? WHERE symbol=?",
            (interval, now, symbol),
        )
        _replace_symbol_intervals(conn, symbol, interval, now)


def set_all_monitor_symbols_interval(interval: str) -> None:
    """把全部监控交易对的K线周期统一设为 interval（v7：各自收敛为单行）。"""
    now = utcnow_str()
    with _connect() as conn:
        rows = conn.execute("SELECT symbol FROM monitor_symbols").fetchall()
        conn.execute("UPDATE monitor_symbols SET interval=?, updated_at=?",
                     (interval, now))
        for r in rows:
            _replace_symbol_intervals(conn, r["symbol"], interval, now)


def get_enabled_interval_targets() -> list[dict]:
    """启用的监控组合（品种级开关 ∧ 周期级开关），供 desired_targets 读取。

    v7 数据源：monitor_intervals ⋈ monitor_symbols——品种停用会整体暂停，
    单周期停用只暂停该周期。返回 [{symbol, interval}, ...]（按加入顺序稳定）。
    """
    with _connect() as conn:
        rows = conn.execute(
            """SELECT mi.symbol AS symbol, mi.interval AS interval
               FROM monitor_intervals mi
               JOIN monitor_symbols ms ON ms.symbol = mi.symbol
               WHERE mi.enabled=1 AND ms.enabled=1
               ORDER BY mi.created_at ASC, mi.rowid ASC"""
        ).fetchall()
    return [dict(r) for r in rows]


def get_enabled_monitor_targets() -> list[dict]:
    """返回启用的监控目标（含各自的 interval）。

    P0-2：原 `get_enabled_monitor_symbols()` 只返回 symbol，监控进程被迫统一用
    config.INTERVAL，导致表里配的周期**永远不生效**——面板「改周期」是假控件。
    v7：改读 monitor_intervals join（多周期时同一 symbol 会出现多行）。
    """
    return get_enabled_interval_targets()


def get_enabled_monitor_symbols(interval: str | None = None) -> list[str]:
    """返回启用的监控交易对列表（大写，去空，**去重**——多周期品种只列一次）。

    interval 为 None 时返回全部；传入周期时只返回配了该周期的交易对。
    """
    targets = get_enabled_monitor_targets()
    syms = [r["symbol"] for r in targets
            if r.get("symbol") and (not interval or r.get("interval") == interval)]
    return list(dict.fromkeys(syms))


# ---------------------------------------------------------------- 多周期监控（v7）
def list_monitor_intervals(symbol: str | None = None) -> list[dict]:
    """列出监控周期行。传 symbol 时只返回该品种的周期；否则全部。

    ⚠️ 返回结构**刻意不含** v15 的 `source` —— 本函数是既有公开接口，多处调用方
    按固定字段集比较（如 `tests/test_monitor_intervals.py`），加字段等于破坏契约。
    需要来源信息请用 `list_auto_nest_intervals()`（只列自动行）。
    """
    q = "SELECT symbol, interval, enabled FROM monitor_intervals"
    args: tuple = ()
    if symbol:
        q += " WHERE symbol=?"
        args = (symbol.strip().upper(),)
    q += " ORDER BY symbol ASC, created_at ASC, rowid ASC"
    with _connect() as conn:
        rows = conn.execute(q, args).fetchall()
    return [dict(r) for r in rows]


def list_monitor_intervals_with_source(symbol: str | None = None) -> list[dict]:
    """列出监控周期行并带上 `source`，供按需嵌套判断手动/自动基准。

    与 `list_monitor_intervals()` 保持相同排序和字段集合之外只多一个 `source`，
    不影响既有调用方的固定字段契约。
    """
    q = ("SELECT symbol, interval, enabled, "
         "COALESCE(source, 'manual') AS source FROM monitor_intervals")
    args: tuple = ()
    if symbol:
        q += " WHERE symbol=?"
        args = (symbol.strip().upper(),)
    q += " ORDER BY symbol ASC, created_at ASC, rowid ASC"
    with _connect() as conn:
        rows = conn.execute(q, args).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 按需嵌套自动激活（v15）
# 方案：docs/03-方案与实施/按需嵌套监测_落实计划_2026-10-01.md
NEST_SOURCE = "auto_nest"


def upsert_auto_nest_interval(symbol: str, interval: str) -> bool:
    """按需嵌套监测：把 `(symbol, interval)` 作为**自动激活**行写入监控表。

    与 `upsert_monitor_interval` 的两点差别（2026-10-01）：
      · `enforce_cap=False` ⇒ **不占** `MAX_INTERVALS_PER_SYMBOL` 的手动额度
        （总开关 `NEST_MAX_ACTIVE` 由调用方 `nest_trigger` 自行把关）；
      · 写 `source='auto_nest'`，使自动行可被单独列出 / 统计 / 清理。

    幂等：已存在的行只更新 `source`（`created_at` 不动，保留首次加入顺序）。

    🔧 2026-10-02 审计 S-4（修正 B-1）：此前本函数是**两个独立事务** ——
    先 `upsert_monitor_interval()`（内部已 commit），再另开 `_connect()` 写 `source`。
    第二步失败时只 `logger.exception` 并返回 False ⇒ **留下 `source='manual'` 的行**，
    而调用方 `nest_trigger.py:224` 收到 False 会重试，形成"行已建、source 写不进"的
    持续不一致（面板自动激活列表漏显示 + `NEST_MAX_ACTIVE` 限流统计失真）。
    现改为**单事务**：`source` 由 `upsert_monitor_interval(source=...)` 一并写入。
    """
    return upsert_monitor_interval(
        symbol, interval, True, enforce_cap=False, source=NEST_SOURCE)


def list_auto_nest_intervals() -> list[dict]:
    """列出所有**自动激活**的监控组合（供面板展示与限流统计）。"""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT symbol, interval, enabled, created_at FROM monitor_intervals "
            "WHERE source=? ORDER BY created_at ASC, rowid ASC", (NEST_SOURCE,)
        ).fetchall()
    return [dict(r) for r in rows]


def count_auto_nest_intervals() -> int:
    """当前自动激活行数（`nest_trigger` 用它做 `NEST_MAX_ACTIVE` 限流）。"""
    try:
        with _connect() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) FROM monitor_intervals WHERE source=?",
                (NEST_SOURCE,)).fetchone()[0])
    except Exception:  # noqa: BLE001
        logger.exception("统计 auto_nest 行数失败")
        return 0


def describe_monitor_config() -> list[dict]:
    """监控配置的规范化视图（多周期），供面板 / CLI / 通知统一展示。

    返回按品种加入顺序排列的 list，每项：
      {"symbol", "enabled"（品种级总开关）, "intervals"（大周期在前）,
       "enabled_intervals", "disabled_intervals"}

    数据源是 monitor_intervals ⋈ monitor_symbols（Phase 0 契约）。
    **不要**改回读 monitor_symbols.interval——那是 v7 兼容层的单周期占位列，
    多周期配置下只保留其中一个周期，正是「配了 3 个周期却只显示 1 个」这类
    展示疏漏的根源（2026-09-16 报障）。
    """
    by_sym: dict[str, list[dict]] = {}
    for r in list_monitor_intervals():
        by_sym.setdefault(r["symbol"], []).append(r)
    out: list[dict] = []
    for s in list_monitor_symbols():
        sym = s["symbol"]
        rows = sorted(by_sym.get(sym, []),
                      key=lambda r: _iv_sort_key(r["interval"]))
        out.append({
            "symbol": sym,
            "enabled": bool(s["enabled"]),
            "intervals": [r["interval"] for r in rows],
            "enabled_intervals": [r["interval"] for r in rows if r["enabled"]],
            "disabled_intervals": [r["interval"] for r in rows if not r["enabled"]],
        })
    return out


def bulk_monitor_interval(interval: str, *, op: str) -> dict:
    """对**全部**监控品种批量添加（op="add"）/ 移除（op="remove"）一个周期。

    非破坏性：其它已配周期一律不动。区别于旧的 set_all_monitor_symbols_interval，
    后者会把每个品种收敛为单周期——多周期时代用它等于一键清空配置。
    每品种周期上限仍由 upsert_monitor_interval 把关，超限品种跳过并在 over_cap 回报。

    返回 {"op", "interval", "changed", "skipped", "over_cap", "error"}。
    """
    interval = (interval or "").strip()
    result: dict = {"op": op, "interval": interval, "changed": [], "skipped": [],
                    "over_cap": [], "error": None}
    if op not in ("add", "remove"):
        result["error"] = f"未知操作 {op!r}"
        return result
    if interval not in config.SUPPORTED_INTERVALS:
        result["error"] = f"不支持的周期 {interval!r}"
        return result
    for s in list_monitor_symbols():
        sym = s["symbol"]
        have = {r["interval"] for r in list_monitor_intervals(sym)}
        if op == "add":
            if interval in have:
                result["skipped"].append(sym)
            elif upsert_monitor_interval(sym, interval, enabled=True):
                result["changed"].append(sym)
            else:
                result["over_cap"].append(sym)
        elif interval not in have:
            result["skipped"].append(sym)
        else:
            remove_monitor_interval(sym, interval)
            result["changed"].append(sym)
    return result


def upsert_monitor_interval(symbol: str, interval: str, enabled: bool = True, *,
                            enforce_cap: bool = True,
                            source: str | None = None) -> bool:
    """新增/更新一个 (品种, 周期) 监控组合。返回是否写入成功。

    双闸门（Phase 0，2026-09-16）：
      · 品种数 ≤ MAX_MONITOR_SYMBOLS（新品种才拦，与单周期路径同口径）；
      · 每品种周期数 ≤ MAX_INTERVALS_PER_SYMBOL（默认 3；新周期行才拦，
        既有行启停/更新不受限）。
    interval 必须在 config.SUPPORTED_INTERVALS 内；symbol 需为合法交易对。
    品种主行不存在时会自动补建（enabled=1，尊重品种上限）。

    `source`（2026-10-02 审计 S-4 修正 B-1）：写 `monitor_intervals.source`，缺省
    不动（保持既有行的来源，见下方说明）。**只传关键字参数**，不改变既有调用方
    的位置参数语义。

    ⚠️ 为什么既有行的 UPDATE 分支**不**无条件写 source：
      · 新行（INSERT）才用 `source or 'manual'`；
      · 既有行仅当**显式传入** `source` 时才更新 —— 否则「面板手动改一个自动激活
        组合的启停」会把 `auto_nest` 冲成 `manual`，使 `list_auto_nest_intervals()`
        漏列、`count_auto_nest_intervals()` 限流统计失真。
      · 此前 `upsert_auto_nest_interval` 为此**另开了一个事务**写 source（两事务），
        第二步失败会留下 `source='manual'` 的行且调用方收到 False 后重试 ⇒ 持续不一致。
        现合并进本函数的同一事务，从根上消除。
    """
    symbol = symbol.strip().upper()
    interval = (interval or "").strip()
    if not is_valid_monitor_symbol(symbol):
        logger.warning("忽略非法监控交易对 %r（upsert_monitor_interval）", symbol)
        return False
    if interval not in config.SUPPORTED_INTERVALS:
        logger.warning("忽略不支持的周期 %r（%s）", interval, symbol)
        return False
    now = utcnow_str()
    sym_cap = int(config.MAX_MONITOR_SYMBOLS)
    iv_cap = int(getattr(config, "MAX_INTERVALS_PER_SYMBOL", 3))
    with _connect() as conn:
        exists_sym = conn.execute(
            "SELECT 1 FROM monitor_symbols WHERE symbol=?", (symbol,)).fetchone()
        if exists_sym is None:
            if enforce_cap and sym_cap > 0:
                count = int(conn.execute(
                    "SELECT COUNT(*) FROM monitor_symbols").fetchone()[0])
                if count >= sym_cap:
                    logger.warning("监控交易对已达上限 %d 个，拒绝新增 %s（请先移除一个）",
                                   sym_cap, symbol)
                    return False
            conn.execute(
                "INSERT INTO monitor_symbols"
                " (symbol, interval, enabled, created_at, updated_at)"
                " VALUES (?,?,1,?,?)",
                (symbol, interval, now, now))
        exists_iv = conn.execute(
            "SELECT 1 FROM monitor_intervals WHERE symbol=? AND interval=?",
            (symbol, interval)).fetchone()
        if exists_iv is None:
            if enforce_cap and iv_cap > 0:
                n = int(conn.execute(
                    "SELECT COUNT(*) FROM monitor_intervals WHERE symbol=?",
                    (symbol,)).fetchone()[0])
                if n >= iv_cap:
                    logger.warning(
                        "%s 的监控周期已达上限 %d 个，拒绝新增 %s（请先移除一个周期）",
                        symbol, iv_cap, interval)
                    return False
            conn.execute(
                "INSERT INTO monitor_intervals"
                " (symbol, interval, enabled, created_at, updated_at, source)"
                " VALUES (?,?,?,?,?,?)",
                (symbol, interval, 1 if enabled else 0, now, now,
                 (source or "manual")))
        else:
            # 既有行：source 仅在显式传入时更新（见 docstring）
            if source is None:
                conn.execute(
                    "UPDATE monitor_intervals SET enabled=?, updated_at=?"
                    " WHERE symbol=? AND interval=?",
                    (1 if enabled else 0, now, symbol, interval))
            else:
                conn.execute(
                    "UPDATE monitor_intervals SET enabled=?, updated_at=?, source=?"
                    " WHERE symbol=? AND interval=?",
                    (1 if enabled else 0, now, source, symbol, interval))
    return True


def set_monitor_interval_enabled(symbol: str, interval: str, enabled: bool) -> None:
    """启/停某品种的单个监控周期（品种级总开关不受影响）。"""
    with _connect() as conn:
        conn.execute(
            "UPDATE monitor_intervals SET enabled=?, updated_at=?"
            " WHERE symbol=? AND interval=?",
            (1 if enabled else 0, utcnow_str(),
             symbol.strip().upper(), (interval or "").strip()))


def rename_monitor_interval(symbol: str, old_interval: str,
                            new_interval: str) -> bool:
    """**原地**改一个周期槽的值（保持槽位顺序不变）。返回是否成功。

    报障修复（2026-09-17）：面板三槽位表格此前把「改某个槽的周期」实现为
    `remove_monitor_interval(旧) + upsert_monitor_interval(新)` 两步。
    而槽位顺序来自 `list_monitor_intervals` 的
    `ORDER BY symbol ASC, created_at ASC, rowid ASC` —— 新插入那行的
    `created_at` 是**当前时间**，必然是同品种里最大的，于是
    **刚改过的那个值会排到最后一栏**：用户在第一栏改成 30m，刷新后 30m
    出现在第三栏。

    这里改成单条 UPDATE：只改 interval 与 updated_at，
    **不动 created_at、不动 rowid** → 该行留在原来的槽位上。
    """
    symbol = symbol.strip().upper()
    old = (old_interval or "").strip()
    new = (new_interval or "").strip()
    if not old or not new or old == new:
        return False
    if new not in config.SUPPORTED_INTERVALS:
        logger.warning("忽略不支持的周期 %r（rename %s）", new, symbol)
        return False
    try:
        with _connect() as conn:
            cur = conn.execute(
                "UPDATE monitor_intervals SET interval=?, updated_at=?"
                " WHERE symbol=? AND interval=?",
                (new, utcnow_str(), symbol, old))
            return int(cur.rowcount) > 0
    except sqlite3.IntegrityError as exc:
        # 目标周期已存在（并发写入 / 旧会话重放）。不吞异常，交给调用方决定回退方式。
        logger.warning("改周期失败（%s %s → %s）：目标已存在 %s",
                       symbol, old, new, exc)
        return False


def remove_monitor_interval(symbol: str, interval: str) -> None:
    """移除某品种的一个监控周期行（不影响品种主行与其它周期）。"""
    with _connect() as conn:
        conn.execute(
            "DELETE FROM monitor_intervals WHERE symbol=? AND interval=?",
            (symbol.strip().upper(), (interval or "").strip()))


# ================================================================ 自选（v5）
# 纯 UI 便利性表：面板搜索框「无关键字」时先列自选再列热门。
# 不参与缠论/片区计算，也不参与任何推送判定。
def list_watchlist() -> list[dict]:
    """自选列表（按加入顺序，不是字母序）：[{symbol, note, added_at}]。"""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT symbol, note, added_at FROM watchlist"
            " ORDER BY added_at ASC, rowid ASC").fetchall()
    return [dict(r) for r in rows]


def watchlist_symbols() -> list[str]:
    """自选代码列表（加入顺序）。"""
    return [r["symbol"] for r in list_watchlist()]


def in_watchlist(symbol: str) -> bool:
    sym = (symbol or "").strip().upper()
    if not sym:
        return False
    with _connect() as conn:
        return conn.execute(
            "SELECT 1 FROM watchlist WHERE symbol=?", (sym,)).fetchone() is not None


def add_watchlist(symbol: str, note: str = "") -> tuple[bool, str]:
    """加入自选。返回 (是否新增, 说明)；幂等，重复加入不是错误。

    拒绝条件：代码非法（非 5~20 位大写字母数字，裸符号如 `BTC` 无此交易对）、
    或已达 `WATCHLIST_MAX` 上限（下拉无限膨胀会拖慢渲染，且自选该是精选）。
    """
    sym = (symbol or "").strip().upper()
    if not _SYMBOL_RE.match(sym):
        msg = f"代码非法：{symbol!r}（应为 BTCUSDT 这类 5~20 位大写字母数字）"
        logger.warning("忽略非法自选标的 %r", symbol)
        return False, msg
    limit = int(getattr(config, "WATCHLIST_MAX", 0) or 0)
    with _connect() as conn:
        exists = conn.execute(
            "SELECT 1 FROM watchlist WHERE symbol=?", (sym,)).fetchone()
        if exists:
            return False, f"{sym} 已在自选里"
        if limit > 0:
            count = int(conn.execute(
                "SELECT COUNT(*) FROM watchlist").fetchone()[0])
            if count >= limit:
                msg = f"自选已达上限 {limit} 个，先移出一个再加"
                logger.warning("加自选被拒：%s", msg)
                return False, msg
        conn.execute(
            "INSERT INTO watchlist (symbol, note, added_at) VALUES (?,?,?)",
            (sym, (note or "").strip(), utcnow_str()))
    logger.info("加入自选：%s", sym)
    return True, f"{sym} 已加入自选"


def remove_watchlist(symbol: str) -> bool:
    """从自选移除。返回是否真的删掉了一行。"""
    sym = (symbol or "").strip().upper()
    with _connect() as conn:
        cur = conn.execute("DELETE FROM watchlist WHERE symbol=?", (sym,))
        removed = int(cur.rowcount) > 0
    if removed:
        logger.info("移出自选：%s", sym)
    return removed


def toggle_watchlist(symbol: str) -> tuple[bool, str]:
    """在/不在之间切换。返回 (切换后是否在自选里, 说明)。"""
    if in_watchlist(symbol):
        remove_watchlist(symbol)
        return False, f"{(symbol or '').upper()} 已移出自选"
    return add_watchlist(symbol)


def prune_signals(keep: int | None = None) -> int:
    """信号保留策略（P2-8）：只保留最近 keep 条，删除更旧的，返回删除行数。

    长期运行 signals 只增不删，会让面板查询与 DB 体积持续膨胀。
    默认保留条数取自 config.SIGNAL_RETENTION（<=0 表示不清理）。
    """
    keep = config.SIGNAL_RETENTION if keep is None else keep
    if keep is None or keep <= 0:
        return 0
    with _connect() as conn:
        total = int(conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0])
        if total <= keep:
            return 0
        cur = conn.execute(
            "DELETE FROM signals WHERE id NOT IN "
            "(SELECT id FROM signals ORDER BY id DESC LIMIT ?)",
            (keep,),
        )
        deleted = int(cur.rowcount)
    if deleted:
        logger.info("信号清理：保留最近 %d 条，删除 %d 条", keep, deleted)
    return deleted


def checkpoint_wal(mode: str = "TRUNCATE") -> tuple[int, int, int]:
    """显式 WAL checkpoint（审计 P1-6，2026-09-17）。返回 (busy, log, checkpointed)。

    背景：监控 / 面板 / 看门狗**三进程长驻**，SQLite 连接从不 close，而自动
    checkpoint 只在「最后一个写连接关闭」或 WAL 超过 1000 页时发生 —— 实测
    monitor.db 0.22 MiB 而 monitor.db-wal 4.12 MiB（≈1006 页，正好卡在阈值），
    全项目此前 `wal_checkpoint` 命中 **0 次**。

    返回 `busy=1` 表示有其它连接正在读写、本次未能完整回写，**不是错误**，
    下个周期再试即可（面板与监控并发时属常态）。

    mode（SQLite 原生取值，已白名单校验）：
      PASSIVE  — 不阻塞其它连接；FULL — 等待读事务结束后回写全部；
      TRUNCATE — FULL 之外再把 -wal 文件截断到 0（默认，真正释放磁盘）。
    """
    if mode not in ("PASSIVE", "FULL", "TRUNCATE", "RESTART"):
        mode = "TRUNCATE"
    with _connect() as conn:
        row = conn.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
    if not row:
        return (0, 0, 0)
    return (int(row[0]), int(row[1]), int(row[2]))


def backup_db(dest: str | None = None, *, retries: int = 3) -> str | None:
    """**安全**备份数据库（验收 F2，2026-09-29）。返回备份文件路径，失败返回 None。

    ⚠️ 为什么不能直接 `cp monitor.db`：库跑在 **WAL 模式**且三个进程（监控/面板/看门狗）
    长驻、连接从不 close ⇒ 自动 checkpoint 命中 0 次，实测 `monitor.db` 仅 0.22 MiB
    而 `monitor.db-wal` 有 4.12 MiB —— **绝大多数数据还在 -wal 里**。直接复制主库文件
    会拿到一份**缺了绝大部分写入**的快照。

    正确顺序：① `checkpoint_wal("TRUNCATE")` 把 WAL 回写进主库 → ② 校验 `busy == 0`
    （busy=1 表示有并发连接未回写完，需重试）→ ③ 用 SQLite 官方 `backup()` API 复制
    （它对在线库是**原子一致**的，比文件拷贝更稳）。

    dest：目标路径；None 时自动生成 `<库名>_backup_<时间戳>.db` 放在库同目录。
    """
    import sqlite3  # noqa: PLC0415
    import time as _time

    src = config.DB_PATH
    if dest is None:
        stem = os.path.splitext(os.path.basename(src))[0]
        dest = os.path.join(
            os.path.dirname(os.path.abspath(src)),
            f"{stem}_backup_{_time.strftime('%Y%m%d_%H%M%S')}.db",
        )
    # ⚠️ 自检：目标不能就是源库本身。`sqlite3.Connection.backup()` 要求源/目标是两个
    #    不同的连接；指向同一文件时退化成"自己拷自己"，会与 WAL 回写互相打架，
    #    有损坏主库的风险。只想做 checkpoint 的调用方请直接用 `checkpoint_wal()`。
    if os.path.abspath(dest) == os.path.abspath(src):
        logger.error("备份中止：目标路径就是源库本身（%s）；"
                     "仅需回写 WAL 请改调 checkpoint_wal()", dest)
        return None

    # ① + ②：回写 WAL，busy 则重试（面板与监控并发时属常态）
    busy = 1
    for attempt in range(max(1, int(retries))):
        busy, _log, _ckpt = checkpoint_wal("TRUNCATE")
        if busy == 0:
            break
        if attempt < max(1, int(retries)) - 1:
            logger.warning("备份前 WAL 回写未完成（busy=1），%d/%d 重试…",
                           attempt + 1, retries)
            _time.sleep(0.5)
    if busy != 0:
        logger.error("备份中止：WAL 未能完整回写（busy=%d），此时复制会丢数据", busy)
        return None

    # ③：官方 backup API（在线库原子快照）
    try:
        os.makedirs(os.path.dirname(os.path.abspath(dest)) or ".", exist_ok=True)
        with _connect() as conn:
            src_conn = conn
            with sqlite3.connect(dest) as dst:
                src_conn.backup(dst)
    except Exception as exc:  # noqa: BLE001
        logger.error("数据库备份失败: %s: %s", type(exc).__name__, exc)
        return None

    try:
        size = os.path.getsize(dest)
    except OSError:
        size = -1
    logger.info("数据库已备份: %s（%.2f MiB）", dest, size / 1024 / 1024)
    return dest


def prune_audit(keep: int | None = None) -> int:
    """审计保留策略（审计 S2-2，2026-09-16）：只保留最近 keep 条，返回删除行数。

    此前 audit_log 只增不删（signals 有 24h prune，audit 没有任何清理），
    库体积无界增长。默认保留条数取自 config.AUDIT_RETENTION（<=0 表示不清理）。
    与 prune_signals 同风格、同周期调用（main.heartbeat_loop 每 24h）。
    """
    keep = config.AUDIT_RETENTION if keep is None else keep
    if keep is None or keep <= 0:
        return 0
    with _connect() as conn:
        total = int(conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0])
        if total <= keep:
            return 0
        cur = conn.execute(
            "DELETE FROM audit_log WHERE id NOT IN "
            "(SELECT id FROM audit_log ORDER BY id DESC LIMIT ?)",
            (keep,),
        )
        deleted = int(cur.rowcount)
    if deleted:
        logger.info("审计清理：保留最近 %d 条，删除 %d 条", keep, deleted)
    return deleted


# ---------------------------------------------------------------- 操作审计（I8/S5）
# 敏感字段名单：这些 target 的 old/new 值不落明文，只记掩码占位，
# 避免 audit_log 本身变成凭据泄露面（S2 的延伸防护）。
_AUDIT_SENSITIVE_TARGETS = {
    "tg_token", "bot_token", "tg_chat_id", "webhook_url",
    "dingtalk_secret", "api_key", "api_secret", "alltick_token",
}


def log_audit(action: str, target: str = "",
              old_value: object = None, new_value: object = None,
              actor: str = "user", source: str = "panel") -> None:
    """记一条操作审计（设置变更 / 进程启停 / 凭据修改）。

    I8/S5（2026-09-11）：此前谁在何时改了预警/推送设置、启停了进程仅进文本日志，
    无结构化记录，事后无法追溯。现落 audit_log 表。

    敏感 target（token/secret/webhook 等）的 old/new 值自动掩码，不落明文，
    避免审计表本身成为凭据泄露面。审计写入失败不影响主流程（best-effort）。
    """
    def _mask(target_name: str, val: object) -> str:
        if val is None:
            return ""
        s = str(val)
        if target_name in _AUDIT_SENSITIVE_TARGETS and s:
            # 只记「是否变更」与长度，不记内容
            return f"<masked len={len(s)}>"
        return s[:200]

    try:
        with _connect() as conn:
            conn.execute(
                """INSERT INTO audit_log
                   (ts, actor, action, target, old_value, new_value, source)
                   VALUES (?,?,?,?,?,?,?)""",
                (utcnow_str(), actor, action, target,
                 _mask(target, old_value), _mask(target, new_value), source),
            )
    except Exception as exc:  # noqa: BLE001  # 审计是 best-effort，失败不阻断主流程
        logger.warning("审计写入失败（不影响主流程）: %s", exc)


def query_audit(limit: int = 100, action: str | None = None) -> list[dict]:
    """读最近审计记录（面板「运维」展示用），可按 action 过滤。"""
    sql = "SELECT * FROM audit_log"
    params: list = []
    if action:
        sql += " WHERE action = ?"
        params.append(action)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    with _connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def last_signal_id(symbol: str, interval: str, bar_dt) -> int | None:
    """取刚写入的那条信号 id，供推送结果回写定位。"""
    if isinstance(bar_dt, datetime):
        bar_dt = bar_dt.strftime("%Y-%m-%d %H:%M:%S")
    with _connect() as conn:
        row = conn.execute(
            "SELECT id FROM signals WHERE symbol=? AND interval=? AND bar_dt=? "
            "ORDER BY id DESC LIMIT 1",
            (symbol, interval, str(bar_dt)),
        ).fetchone()
    return int(row[0]) if row else None


def query_signals(
    symbol: str | None = None,
    interval: str | None = None,
    limit: int = 200,
    bi_engine: str | None = None,
) -> list[dict]:
    """查历史信号。`bi_engine` 可按落库口径过滤（v13 起有该列）。

    ⚠️ 加列之前的行一律是 `'czsc'`（v13 迁移回填），所以**不要**用
    `bi_engine IS NULL` 表达"未标注" —— 那个语义在本库里不存在。
    """
    sql = "SELECT * FROM signals"
    params: list = []
    conds = []
    if symbol:
        conds.append("symbol = ?")
        params.append(symbol)
    if interval:
        conds.append("interval = ?")
        params.append(interval)
    if bi_engine:
        conds.append("bi_engine = ?")
        params.append(bi_engine)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY bar_dt DESC, id DESC LIMIT ?"
    params.append(limit)

    with _connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def query_active_seg_signals(symbol: str | None = None,
                              interval: str | None = None) -> list[dict]:
    """查「未作废」的段级买卖点信号（v21 时间分层回溯对账用）。

    只返回 `voided=0` 且 `div_type` 以 `seg_` 开头的信号（含 anchor），
    供回溯对账判断「锚定段是否已被 strict 重划」。
    """
    sql = ("SELECT id, div_type, anchor, price FROM signals "
           "WHERE voided = 0 AND div_type LIKE 'seg_%'")
    params: list = []
    if symbol:
        sql += " AND symbol = ?"
        params.append(symbol)
    if interval:
        sql += " AND interval = ?"
        params.append(interval)
    with _connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def mark_signal_voided(signal_id: int) -> bool:
    """把一条信号标记为「作废」（锚定段被 strict 重划，结构作废）。"""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE signals SET voided = 1 WHERE id = ? AND voided = 0",
            (signal_id,))
        return cur.rowcount > 0


def query_status(symbol: str | None = None,
                 interval: str | None = None) -> list[dict]:
    sql = "SELECT * FROM engine_status"
    params: list = []
    conds = []
    if symbol:
        conds.append("symbol = ?")
        params.append(symbol)
    if interval:
        conds.append("interval = ?")
        params.append(interval)
    if conds:
        sql += " WHERE " + " AND ".join(conds)

    with _connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def delete_signals(source: str | None = None,
                   symbol: str | None = None) -> int:
    """按条件删除信号（自检用例清理用），返回删除行数。"""
    if not source and not symbol:
        return 0
    sql = "DELETE FROM signals"
    params: list = []
    conds = []
    if source:
        conds.append("source = ?")
        params.append(source)
    if symbol:
        conds.append("symbol = ?")
        params.append(symbol)
    sql += " WHERE " + " AND ".join(conds)
    with _connect() as conn:
        return int(conn.execute(sql, params).rowcount)


def count_signals(symbol: str | None = None,
                  interval: str | None = None) -> int:
    sql = "SELECT COUNT(*) FROM signals"
    params: list = []
    conds = []
    if symbol:
        conds.append("symbol = ?")
        params.append(symbol)
    if interval:
        conds.append("interval = ?")
        params.append(interval)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    with _connect() as conn:
        return int(conn.execute(sql, params).fetchone()[0])


# ---------------------------------------------------------------- 价格预警设置
# 默认设置（覆盖所有字段，含新增的时间窗 / 触发方式 / 品种 / Telegram）
# 2026-09-21 方向三：通道默认按 config.DEFAULT_SYSTEM 推导——segment=只开段
# 系统两路；bi=只开笔级；all=全开（旧口径）。已有存库设置行的用户不受影响
# （行内各列显式覆盖默认）。config 不可用时回退 segment（安全侧：少推不误推）。
try:
    from config import DEFAULT_SYSTEM as _DEF_SYS  # noqa: PLC0415
except Exception:  # noqa: BLE001
    _DEF_SYS = "segment"
_SEG_DEFAULT = _DEF_SYS == "segment"
_BI_DEFAULT = _DEF_SYS == "bi"
_DEFAULT_ALERT = {
    "key": "main", "webhook_url": "", "webhook_type": "generic",
    "content_tpl": "", "enabled": 1,
    "price_above": None, "price_below": None,
    "time_window": 0, "start_hour": "08:00", "end_hour": "22:00",
    # trigger_mode 默认 both：2026-09-15 起它对「收盘实时」与「心跳巡检」两条链路
    # 统一生效（此前实时链路直接绕过）。若仍默认 price，新装用户会发现背驰/一买一卖/
    # 片区突然全不推——那是回归，不是意图。想只推价格类，在面板里显式改成「仅价格」。
    "tz_offset": 8, "trigger_mode": "both",
    # 笔系统通道（默认随 DEFAULT_SYSTEM：segment=关 / bi=开 / all=开）
    "buy1_alert": int(_BI_DEFAULT), "sell1_alert": int(_BI_DEFAULT),
    "div_alert": int(_BI_DEFAULT), "buy3_alert": int(_BI_DEFAULT),
    "sell3_alert": int(_BI_DEFAULT),
    # 二买/二卖（2026-10-07 补列）：此前无开关、始终推送；现纳入笔系统组同上推导
    "buy2_alert": int(_BI_DEFAULT), "sell2_alert": int(_BI_DEFAULT),
    # 片区/共振通道（segment=关，其余开）
    "zone_div_alert": int(not _SEG_DEFAULT), "zone_cnl_alert": int(not _SEG_DEFAULT),
    # 段体系两路通道（segment=开，bi=关，all=开）：
    # 段背驰（v11 加列）与段级六买卖点（v12 加列）。
    "seg_div_alert": int(_SEG_DEFAULT), "seg_bp_alert": int(_SEG_DEFAULT),
    "fill_point_alert": 0,
    "symbols": "",
    "tg_token": "", "tg_chat_id": "", "updated_at": "",
}


def get_alert_settings(key: str = "main") -> dict:
    """读取预警设置；未配置时返回默认设置（含全部字段）。"""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM alert_settings WHERE key = ?", (key,)
        ).fetchone()
    if row is None:
        return dict(_DEFAULT_ALERT)
    merged = dict(_DEFAULT_ALERT)
    merged.update(dict(row))
    return merged


_ALERT_PATCH_FIELDS = (
    "webhook_url", "webhook_type", "content_tpl", "enabled",
    "price_above", "price_below", "time_window", "start_hour", "end_hour",
    "tz_offset", "trigger_mode", "buy1_alert", "sell1_alert", "div_alert",
    "buy2_alert", "sell2_alert", "buy3_alert", "sell3_alert",
    "zone_div_alert", "zone_cnl_alert",
    "seg_div_alert", "seg_bp_alert", "fill_point_alert",
    "symbols", "tg_token", "tg_chat_id",
)
_ALERT_BOOL_FIELDS = {
    "enabled", "time_window", "buy1_alert", "sell1_alert", "div_alert",
    "buy2_alert", "sell2_alert", "buy3_alert", "sell3_alert",
    "zone_div_alert", "zone_cnl_alert",
    "seg_div_alert", "seg_bp_alert", "fill_point_alert",
}


_SIGNAL_CHANNEL_KEYS = (
    "buy1_alert", "sell1_alert", "buy2_alert", "sell2_alert",
    "buy3_alert", "sell3_alert", "div_alert", "seg_div_alert",
    "seg_bp_alert", "zone_div_alert", "zone_cnl_alert",
    "fill_point_alert",
)


def _warn_if_all_signal_channels_off(written: dict) -> None:
    """写入后发现「信号通道全关」立刻 WARNING（2026-11-24 R87）。

    11-15 那次全量写入把 buy/div/zone/resonance 全部置 0，之后十几天零预警，
    而当时**没有任何日志提示**。这条把「静默失效」变成「当场可见」。
    """
    try:
        on = [k for k in _SIGNAL_CHANNEL_KEYS if bool(written.get(k))]
        if not on:
            logger.warning(
                "★ 预警设置已写入，但**所有信号推送通道都是关闭的**"
                "（buy/sell/背驰/片区/共振/段点）——之后不会再有信号预警；"
                "如需恢复请在设置页开启")
        if str(written.get("trigger_mode") or "") == "price":
            logger.warning(
                "★ 预警设置已写入 trigger_mode=price：背驰/买卖点类推送会被拦下")
    except Exception:  # noqa: BLE001
        pass


def merge_alert_settings(**patch) -> dict:
    """**局部更新**推送设置（只改传入的键，其余保持原值）。

    ⚠️ 为什么必须有它：`save_alert_settings()` 的每个参数都有默认值，是**全量 UPSERT**。
    直接传半张表会把没传的列重置成默认 —— 实测踩过两次：
      · 2026-11-15 06:02 那次写入把 buy1/sell1/div/zone/resonance 等通道全写成 0，
        之后十几天「没有任何预警推送」（用户报障「是不是坏掉了」）；
      · 2026-11-24 手工只传通道布尔值时，`trigger_mode` 被默认成 `price`，
        背驰类推送会被静默拦掉。
    本函数先读全量、合并 patch、逐字段做类型收敛，再整体写回。
    """
    cur = get_alert_settings()
    merged = {k: cur.get(k) for k in _ALERT_PATCH_FIELDS if k in cur}
    unknown = sorted(set(patch) - set(_ALERT_PATCH_FIELDS))
    if unknown:
        raise ValueError(f"未知的推送设置字段: {unknown}")
    merged.update(patch)
    kwargs = {}
    for k in _ALERT_PATCH_FIELDS:
        if k not in merged:
            continue
        v = merged[k]
        if k in _ALERT_BOOL_FIELDS:
            kwargs[k] = bool(v)
        elif k == "tz_offset":
            kwargs[k] = int(v if v is not None else 8)
        elif k in ("price_above", "price_below"):
            kwargs[k] = None if v is None else float(v)
        else:
            kwargs[k] = "" if v is None else str(v)
    save_alert_settings(**kwargs)
    _warn_if_all_signal_channels_off(kwargs)
    return get_alert_settings()


def save_alert_settings(
    webhook_url: str = "",
    webhook_type: str = "generic",
    content_tpl: str = "",
    enabled: bool = True,
    price_above: float | None = None,
    price_below: float | None = None,
    time_window: bool = False,
    start_hour: str = "08:00",
    end_hour: str = "22:00",
    tz_offset: int = 8,
    trigger_mode: str = "price",
    buy1_alert: bool = False,
    sell1_alert: bool = False,
    div_alert: bool = True,
    buy3_alert: bool = True,
    sell3_alert: bool = True,
    buy2_alert: bool = False,
    sell2_alert: bool = False,
    zone_div_alert: bool = True,
    zone_cnl_alert: bool = True,
    seg_div_alert: bool = True,
    seg_bp_alert: bool = True,
    fill_point_alert: bool = False,
    symbols: str = "",
    tg_token: str = "",
    tg_chat_id: str = "",
    key: str = "main",
) -> None:
    """写入/更新预警设置（UPSERT）。

    通道列须与 `chanlun_engine.ALL_ALERT_CHANNELS` 同步——新增一类信号时两处都要加。
    """
    with _connect() as conn:
        conn.execute(
            """INSERT INTO alert_settings
               (key, webhook_url, webhook_type, content_tpl, enabled,
                price_above, price_below, time_window, start_hour, end_hour,
                tz_offset, trigger_mode, buy1_alert, sell1_alert,
                div_alert, buy3_alert, sell3_alert, buy2_alert, sell2_alert,
                zone_div_alert, zone_cnl_alert,
                seg_div_alert, seg_bp_alert, fill_point_alert,
                symbols, tg_token, tg_chat_id,
                updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET
                 webhook_url=excluded.webhook_url,
                 webhook_type=excluded.webhook_type,
                 content_tpl=excluded.content_tpl,
                 enabled=excluded.enabled,
                 price_above=excluded.price_above,
                 price_below=excluded.price_below,
                 time_window=excluded.time_window,
                 start_hour=excluded.start_hour,
                 end_hour=excluded.end_hour,
                 tz_offset=excluded.tz_offset,
                 trigger_mode=excluded.trigger_mode,
                 buy1_alert=excluded.buy1_alert,
                 sell1_alert=excluded.sell1_alert,
                 div_alert=excluded.div_alert,
                 buy3_alert=excluded.buy3_alert,
                 sell3_alert=excluded.sell3_alert,
                 buy2_alert=excluded.buy2_alert,
                 sell2_alert=excluded.sell2_alert,
                 zone_div_alert=excluded.zone_div_alert,
                 zone_cnl_alert=excluded.zone_cnl_alert,
                 seg_div_alert=excluded.seg_div_alert,
                 seg_bp_alert=excluded.seg_bp_alert,
                 fill_point_alert=excluded.fill_point_alert,
                 symbols=excluded.symbols,
                 tg_token=excluded.tg_token,
                 tg_chat_id=excluded.tg_chat_id,
                 updated_at=excluded.updated_at""",
            (
                key, webhook_url, webhook_type, content_tpl,
                1 if enabled else 0, price_above, price_below,
                1 if time_window else 0, start_hour, end_hour,
                tz_offset, trigger_mode, 1 if buy1_alert else 0,
                1 if sell1_alert else 0,
                1 if div_alert else 0, 1 if buy3_alert else 0,
                1 if sell3_alert else 0, 1 if buy2_alert else 0,
                1 if sell2_alert else 0, 1 if zone_div_alert else 0,
                1 if zone_cnl_alert else 0,
                1 if seg_div_alert else 0, 1 if seg_bp_alert else 0,
                1 if fill_point_alert else 0, symbols,
                tg_token, tg_chat_id, utcnow_str(),
            ),
        )
    logger.info("预警设置已保存: %s", key)


def is_valid_bot_token(token: str) -> bool:
    """校验 Telegram Bot Token 格式：必须形如 `<bot_id>:<secret>`（含冒号且两端非空）。

    空串视为「未配置」（回退 .env），返回 True；仅对非空但缺冒号的值判非法。
    用于在面板保存前拦截「被截断/粘贴不完整」的 token。
    """
    t = (token or "").strip()
    if not t:
        return True  # 留空 = 用 .env，合法
    return ":" in t and all(t.split(":", 1))


def default_alert_symbols() -> list[str]:
    """预警品种兜底列表（P2-4 去重）：config.DEFAULT_ALERT_SYMBOLS，并保证
    config.DEFAULT_SYMBOL 一定在列（用户硬性要求 SOXLUSDT 必须在预警品种里）。

    原先这段逻辑同时写在 price_alert._target_symbols 与 cli.py 里，两份实现
    会各自漂移；现在统一收敛到此处。
    """
    base = config.DEFAULT_ALERT_SYMBOLS or config.SYMBOL
    out: list[str] = []
    for s in base.replace("，", ",").split(","):
        s = s.strip().upper()
        if s and s not in out:
            out.append(s)
    if config.DEFAULT_SYMBOL and config.DEFAULT_SYMBOL not in out:
        out.insert(0, config.DEFAULT_SYMBOL)
    return out


def parse_alert_symbols(settings: dict) -> list[str]:
    """解析监控品种列表：逗号分隔，去空、去重、统一大写。"""
    raw = (settings.get("symbols") or "").strip()
    if not raw:
        return []
    syms = []
    for s in raw.replace("，", ",").split(","):
        s = s.strip().upper()
        if s and s not in syms:
            syms.append(s)
    return syms


# ---------------------------------------------------------------- 信息推送设置
# 默认推送设置：token 回退到 config 的默认 Bot（用户指定），chat_id 回退到 config。
def _default_push() -> dict:
    return {
        "key": "main",
        "bot_token": config.TELEGRAM_BOT_TOKEN,
        "chat_id": config.TELEGRAM_CHAT_ID,
        "enabled": 1,
        "updated_at": "",
    }


def get_push_settings(key: str = "main") -> dict:
    """读取信息推送设置；未配置时返回默认（token 用 config 默认 Bot）。"""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM push_settings WHERE key = ?", (key,)
        ).fetchone()
    if row is None:
        return _default_push()
    merged = _default_push()
    merged.update(dict(row))
    # token/chat_id 为空时回退到 config 默认，保证开箱即用
    if not merged.get("bot_token"):
        merged["bot_token"] = config.TELEGRAM_BOT_TOKEN
    if not merged.get("chat_id"):
        merged["chat_id"] = config.TELEGRAM_CHAT_ID
    return merged


def save_push_settings(
    bot_token: str = "",
    chat_id: str = "",
    enabled: bool = True,
    key: str = "main",
) -> None:
    """写入/更新信息推送设置（UPSERT）。"""
    with _connect() as conn:
        conn.execute(
            """INSERT INTO push_settings (key, bot_token, chat_id, enabled, updated_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET
                 bot_token=excluded.bot_token,
                 chat_id=excluded.chat_id,
                 enabled=excluded.enabled,
                 updated_at=excluded.updated_at""",
            (key, bot_token, chat_id, 1 if enabled else 0, utcnow_str()),
        )
    logger.info("信息推送设置已保存: enabled=%s", enabled)


# ---------------------------------------------------------------- 移动端总览聚合（R18）
# 手机 H5 的总览页要「一眼看全部品种」，若逐品种调 query_signals 会产生
# targets×2 次连接（11 组合 = 22 次），5 秒轮询下等于每分钟 260+ 次开连接。
# 这两条用**单条 SQL** 拿全量，是总览页能在手机上 <30ms 返回的前提。

def latest_signal_per_target() -> dict[tuple[str, str], dict]:
    """每个 (symbol, interval) 的最新一条信号 —— 一次查询拿全。

    取 `MAX(id)` 而非 `MAX(bar_dt)`：signals 是追加型日志表，id 单调递增，
    而 `(symbol, interval, id)` 上有主键顺序可用；同 bar_dt 多次报出时
    `MAX(id)` 才是真正的"最后那条"。
    """
    with _connect() as conn:
        rows = conn.execute(
            """SELECT * FROM signals
               WHERE id IN (SELECT MAX(id) FROM signals GROUP BY symbol, interval)"""
        ).fetchall()
    return {(r["symbol"], r["interval"]): dict(r) for r in rows}


def count_signals_since(since: str, pushed_only: bool = False) -> int:
    """统计 `bar_dt >= since` 的信号条数（since 为 naive UTC 字符串）。

    ⚠️ 用 `bar_dt` 而不是 `created_at`：用户看的是"这根K线上的信号"，
    `created_at` 只是落库时刻（同一根K线会被重复报出）。口径与推送文案一致。
    """
    sql = "SELECT COUNT(*) FROM signals WHERE bar_dt >= ?"
    params: list = [since]
    if pushed_only:
        sql += " AND pushed = 1"
    with _connect() as conn:
        row = conn.execute(sql, params).fetchone()
    return int(row[0]) if row else 0


def query_signals_page(
    pushed: bool | None = None,
    symbol: str | None = None,
    interval: str | None = None,
    kinds: list[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[int, list[dict]]:
    """分页查信号 → `(总条数, 当页行)`。移动端信号列表专用。

    与 `query_signals` 的区别：那个只按 `limit` 取尾部、且**不给总数**，
    手机列表要「47 条 · 第 2 页」就必须两个一起拿。
    """
    where: list[str] = []
    params: list = []
    if pushed is not None:
        where.append("pushed = ?")
        params.append(1 if pushed else 0)
    if symbol:
        where.append("symbol = ?")
        params.append(symbol)
    if interval:
        where.append("interval = ?")
        params.append(interval)
    if kinds:
        where.append(f"div_type IN ({','.join('?' * len(kinds))})")
        params.extend(kinds)
    clause = (" WHERE " + " AND ".join(where)) if where else ""

    lim = max(1, min(int(limit), 500))
    off = max(0, int(offset))
    with _connect() as conn:
        total = int(conn.execute(
            "SELECT COUNT(*) FROM signals" + clause, params).fetchone()[0])
        rows = conn.execute(
            "SELECT * FROM signals" + clause
            + " ORDER BY bar_dt DESC, id DESC LIMIT ? OFFSET ?",
            [*params, lim, off],
        ).fetchall()
    return total, [dict(r) for r in rows]


def query_signal_kinds() -> list[tuple[str, int]]:
    """信号类型直方图（移动端筛选条用）→ [(div_type, count), ...] 按条数降序。"""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT div_type, COUNT(*) AS n FROM signals "
            "WHERE div_type IS NOT NULL GROUP BY div_type ORDER BY n DESC"
        ).fetchall()
    return [(str(r["div_type"]), int(r["n"])) for r in rows]


def query_signals_grouped(
    pushed: bool | None = None,
    symbol: str | None = None,
    interval: str | None = None,
    kinds: list[str] | None = None,
    limit: int = 60,
    offset: int = 0,
) -> tuple[int, list[dict]]:
    """**按事件折叠**后分页 → `(事件数, 当页行)`，每行带 `dup` = 该事件被报了几次。

    为什么需要：监控每根K线都会重新判定，同一个买卖点只要还成立就会被反复落库
    （实测 SOXLBUSDT 的补全买在 30m 上连报 7 次，价格一模一样）。用户翻列表时
    看到的是「补全买 95.21 / 补全买 95.21 / …」，真实事件只有一个。

    分组键 `(symbol, interval, div_type, price)`：
      · 加 symbol/interval —— 同一价位在不同周期是两个独立事件；
      · 加 div_type —— 同价位的买点与背驰是两回事；
      · **不加 anchor** —— 老库里 anchor 可能为 NULL，加进去会分裂成两组。
    `COALESCE(price, -1)`：`top`/`zone_*` 等信号 price 可能为 NULL，
    直接用 NULL 做分区键在 SQLite 里会被当成同一组（NULL 相等），能跑，
    但显式写出来更清楚，也避免将来换库踩坑。
    """
    where: list[str] = []
    params: list = []
    if pushed is not None:
        where.append("pushed = ?")
        params.append(1 if pushed else 0)
    if symbol:
        where.append("symbol = ?")
        params.append(symbol)
    if interval:
        where.append("interval = ?")
        params.append(interval)
    if kinds:
        where.append(f"div_type IN ({','.join('?' * len(kinds))})")
        params.extend(kinds)
    clause = (" WHERE " + " AND ".join(where)) if where else ""

    lim = max(1, min(int(limit), 500))
    off = max(0, int(offset))
    part = "PARTITION BY symbol, interval, div_type, COALESCE(price, -1)"
    with _connect() as conn:
        total = int(conn.execute(
            "SELECT COUNT(*) FROM (SELECT 1 FROM signals" + clause
            + " GROUP BY symbol, interval, div_type, COALESCE(price, -1))",
            params).fetchone()[0])
        rows = conn.execute(
            "SELECT * FROM ("
            "  SELECT s.*, COUNT(*) OVER (" + part + ") AS dup,"
            "         ROW_NUMBER() OVER (" + part + " ORDER BY bar_dt DESC, id DESC) AS rn"
            "  FROM signals s" + clause +
            ") WHERE rn = 1 ORDER BY bar_dt DESC, id DESC LIMIT ? OFFSET ?",
            [*params, lim, off],
        ).fetchall()
    return total, [dict(r) for r in rows]

# ================================================================ v20 helpers（2026-11-14）
# QJT 生命周期 / 级别快照 / 信号反馈 / 数据运维（契约 P0-P2-CONTRACT.md §1）。
# 沿用本模块既有纪律：`_connect()` 线程本地长连接 + 可重入锁；helper 只负责读写，
# 写失败由调用方决定是否容忍（qjt.py 只 warning，绝不影响信号/推送）。

_QJT_FIELDS = ("bar_dt", "state", "kind", "child_interval", "child_zs",
               "child_point", "lag_seconds", "reason")


def upsert_qjt_event(symbol: str, interval: str, point_type: str, anchor,
                     **fields) -> None:
    """按 `UNIQUE(symbol, interval, point_type, anchor)` upsert 一条 QJT 生命周期。

    语义（契约 §2）：提交时 state=pending；后台结果/超时再以同一四元组 upsert，
    只更新传入的字段（child_* / lag / reason / bar_dt）。`created_at` 保留首次时间。
    非法 state 抛 ValueError（调用方应只传 pending/confirmed/failed）。
    """
    sym = str(symbol or "").strip().upper()
    iv = str(interval or "").strip()
    pt = str(point_type or "").strip()
    anc = _norm_anchor(anchor)
    if not sym or not iv or not pt or not anc:
        raise ValueError("qjt_events 需要 symbol/interval/point_type/anchor")
    state = str(fields.get("state") or "pending").strip()
    if state not in _QJT_STATES:
        raise ValueError(f"非法 qjt state: {state!r}（允许 {_QJT_STATES}）")
    values: dict = {
        "bar_dt": _norm_anchor(fields.get("bar_dt")),
        "state": state,
        "kind": fields.get("kind"),
        "child_interval": fields.get("child_interval"),
        "child_zs": fields.get("child_zs"),
        "child_point": fields.get("child_point"),
        "lag_seconds": fields.get("lag_seconds"),
        "reason": fields.get("reason"),
    }
    for key in ("child_zs",):
        if values[key] is not None:
            try:
                values[key] = int(values[key])
            except (TypeError, ValueError):
                values[key] = None
    if values["lag_seconds"] is not None:
        try:
            values["lag_seconds"] = float(values["lag_seconds"])
        except (TypeError, ValueError):
            values["lag_seconds"] = None
    now = utcnow_str()
    with _connect() as conn:
        # 只更新"本次传入"的字段：pending 的重试不该把 confirmed 时写下的
        # child_* 抹掉（COALESCE 也有同样效果，这里双保险且保住 bar_dt）。
        updates = ["updated_at = ?", "state = ?"]
        params: list = [now, values["state"]]
        for key in _QJT_FIELDS:
            if key == "state":
                continue
            if values.get(key) is None:
                continue
            updates.append(f"{key} = ?")
            params.append(values[key])
        conn.execute(
            """INSERT INTO qjt_events
               (created_at, updated_at, symbol, interval, point_type, anchor,
                bar_dt, state, kind, child_interval, child_zs, child_point,
                lag_seconds, reason)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(symbol, interval, point_type, anchor) DO UPDATE SET
               """ + ", ".join(updates),
            [now, now, sym, iv, pt, anc,
             values["bar_dt"], values["state"], values["kind"],
             values["child_interval"], values["child_zs"],
             values["child_point"], values["lag_seconds"], values["reason"],
             *params],
        )


def _qjt_where(symbol=None, interval=None, point_type=None, anchor=None,
               state=None) -> tuple[str, list]:
    where: list[str] = []
    params: list = []
    if symbol:
        where.append("symbol = ?")
        params.append(str(symbol).strip().upper())
    if interval:
        where.append("interval = ?")
        params.append(str(interval).strip())
    if point_type:
        where.append("point_type = ?")
        params.append(str(point_type).strip())
    if anchor:
        where.append("anchor = ?")
        params.append(_norm_anchor(anchor))
    if state:
        state = str(state).strip()
        if state not in _QJT_STATES:
            raise ValueError(f"非法 qjt state 过滤: {state!r}")
        where.append("state = ?")
        params.append(state)
    return ((" WHERE " + " AND ".join(where)) if where else ""), params


def list_qjt_events(symbol: str | None = None, interval: str | None = None,
                    point_type: str | None = None, anchor=None,
                    state: str | None = None,
                    limit: int = 50) -> list[dict]:
    """查 QJT 生命周期事件（按 updated_at 倒序）。契约 §3 GET /api/m/qjt 用。"""
    clause, params = _qjt_where(symbol, interval, point_type, anchor, state)
    lim = max(1, min(int(limit or 50), 500))
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM qjt_events" + clause
            + " ORDER BY updated_at DESC, id DESC LIMIT ?", [*params, lim],
        ).fetchall()
    return [dict(r) for r in rows]


def count_qjt_events(symbol: str | None = None, interval: str | None = None,
                     point_type: str | None = None, anchor=None,
                     state: str | None = None) -> int:
    """满足过滤条件的 QJT 事件总数（API 的 total 字段）。"""
    clause, params = _qjt_where(symbol, interval, point_type, anchor, state)
    with _connect() as conn:
        return int(conn.execute(
            "SELECT COUNT(*) FROM qjt_events" + clause, params).fetchone()[0])


def qjt_state_counts() -> dict:
    """QJT 状态计数 `{pending, confirmed, failed}`（overview 用；缺省补 0）。"""
    out = dict.fromkeys(_QJT_STATES, 0)
    with _connect() as conn:
        rows = conn.execute(
            "SELECT state, COUNT(*) AS n FROM qjt_events GROUP BY state").fetchall()
    for r in rows:
        state = str(r["state"])
        if state in out:
            out[state] = int(r["n"])
    return out


def save_level_snapshot(symbol: str, interval: str, payload: dict) -> None:
    """UPSERT 每个 (symbol, interval) 最新一份 LevelGraph 快照（JSON 字符串存储）。

    只保留最新一份（契约 §1）；JSON 序列化失败抛 ValueError（调用方捕获后只 warning）。
    """
    sym = str(symbol or "").strip().upper()
    iv = str(interval or "").strip()
    if not sym or not iv:
        raise ValueError("level_snapshots 需要 symbol/interval")
    if not isinstance(payload, dict):
        raise ValueError("level_snapshots.payload 必须是 dict")
    try:
        raw = json.dumps(payload, ensure_ascii=False, default=str)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"level snapshot 无法序列化: {exc}") from exc
    now = utcnow_str()
    with _connect() as conn:
        conn.execute(
            """INSERT INTO level_snapshots (symbol, interval, updated_at, payload_json)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(symbol, interval) DO UPDATE SET
                 updated_at = excluded.updated_at,
                 payload_json = excluded.payload_json""",
            (sym, iv, now, raw))


def _snapshot_row(row) -> dict:
    payload: dict = {}
    err = ""
    try:
        parsed = json.loads(row["payload_json"])
        payload = parsed if isinstance(parsed, dict) else {"value": parsed}
    except (TypeError, ValueError) as exc:
        err = str(exc)
    item = {
        "symbol": row["symbol"],
        "interval": row["interval"],
        "updated_at": row["updated_at"],
        "payload": payload,
    }
    if err:
        item["payload_error"] = err
    return item


def get_level_snapshot(symbol: str, interval: str) -> dict | None:
    """读某个 (symbol, interval) 的最新级别快照；无则 None。"""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM level_snapshots WHERE symbol = ? AND interval = ?",
            (str(symbol or "").strip().upper(), str(interval or "").strip()),
        ).fetchone()
    return _snapshot_row(row) if row is not None else None


def list_level_snapshots(symbol: str | None = None, interval: str | None = None,
                         limit: int = 200) -> list[dict]:
    """列出级别快照（可按 symbol/interval 过滤），按 updated_at 倒序。"""
    where: list[str] = []
    params: list = []
    if symbol:
        where.append("symbol = ?")
        params.append(str(symbol).strip().upper())
    if interval:
        where.append("interval = ?")
        params.append(str(interval).strip())
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    lim = max(1, min(int(limit or 200), 500))
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM level_snapshots" + clause
            + " ORDER BY updated_at DESC LIMIT ?", [*params, lim],
        ).fetchall()
    return [_snapshot_row(r) for r in rows]


def save_signal_feedback(signal_id: int, rating: str, note: str = "") -> dict:
    """UPSERT 单条信号的用户反馈（rating ∈ good/bad/neutral；note ≤500 字）。

    返回落库后的 `{signal_id, rating, note, updated_at}`。
    """
    try:
        sid = int(signal_id)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"非法 signal_id: {signal_id!r}") from exc
    if sid <= 0:
        raise ValueError(f"非法 signal_id: {signal_id!r}")
    rate = str(rating or "").strip().lower()
    if rate not in _FEEDBACK_RATINGS:
        raise ValueError(f"非法 rating: {rating!r}（允许 {_FEEDBACK_RATINGS}）")
    text = str(note or "")[:500]
    now = utcnow_str()
    with _connect() as conn:
        conn.execute(
            """INSERT INTO signal_feedback (signal_id, rating, note, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(signal_id) DO UPDATE SET
                 rating = excluded.rating,
                 note = excluded.note,
                 updated_at = excluded.updated_at""",
            (sid, rate, text, now))
    return {"signal_id": sid, "rating": rate, "note": text, "updated_at": now}


def get_signal_feedback(signal_ids) -> dict:
    """批量取反馈 → `{signal_id: {rating, note, updated_at}}`（缺失的 id 不在 map 里）。"""
    ids: list[int] = []
    for sid in signal_ids or []:
        try:
            value = int(sid)
        except (TypeError, ValueError):
            continue
        if value > 0:
            ids.append(value)
    if not ids:
        return {}
    ids = sorted(set(ids))[:500]
    placeholders = ",".join("?" * len(ids))
    with _connect() as conn:
        rows = conn.execute(
            "SELECT signal_id, rating, note, updated_at FROM signal_feedback "
            f"WHERE signal_id IN ({placeholders})", ids,
        ).fetchall()
    return {int(r["signal_id"]): {"rating": r["rating"], "note": r["note"] or "",
                                  "updated_at": r["updated_at"]} for r in rows}


def feedback_map(signal_ids) -> dict:
    """`get_signal_feedback` 的契约命名（chartapi/面板/研究脚本共用同一口径）。"""
    return get_signal_feedback(signal_ids)


def get_signal(signal_id: int) -> dict | None:
    """按 id 取一条 signals 行（POST /feedback 校验 signal_id 存在用）。"""
    try:
        sid = int(signal_id)
    except (TypeError, ValueError):
        return None
    with _connect() as conn:
        row = conn.execute("SELECT * FROM signals WHERE id = ?", (sid,)).fetchone()
    return dict(row) if row is not None else None


def cleanup_stale_engine_status() -> int:
    """删除 `engine_status` 中已不在 `monitor_intervals` 的行，返回删除数（P2 数据运维）。

    背景（契约 §6）：监控组合被移除/换周期后，engine_status 会留下永远不更新的
    陈旧行（面板上看起来像"这个组合还在监控，只是很久没更新"）。当前库实测有
    `SOLUSDT 5m` 一行（早已不在监控列表）。
    ⚠️ 只删 engine_status，**不动** signals / watchlist / audit_log /
       push_settings（属"冗余讨论"，本轮不碰）。
    """
    with _connect() as conn:
        cur = conn.execute(
            "DELETE FROM engine_status WHERE NOT EXISTS ("
            "  SELECT 1 FROM monitor_intervals mi"
            "  WHERE mi.symbol = engine_status.symbol"
            "    AND mi.interval = engine_status.interval)")
        return int(cur.rowcount or 0)
