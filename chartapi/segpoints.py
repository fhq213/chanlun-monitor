"""段级历史买卖点（逐根回放）—— 面板段级回放（`segpoint_replay._replay_seg_point_history`）的 chartapi 侧承载。

**为什么必须回放（不是读库）**
    面板 `panels/monitor.py:119-130` 明确：段级历史买卖点**不用 DB**，而是面板侧回放计算，
    并把 DB 里的 `seg_*` 行**主动剔除**。原因写在代码注释里 —— `signals` 表只存监控进程
    实时落库的信号（监控何时启动、哪些周期建过引擎，就只有哪些），面板切到 4h 这类
    「引擎从未收盘产出过信号」的周期时图上会零标记，而引擎其实能算出完整历史（实测 4h 全史 15 个点）。
    所以 chartapi 若只读库，图上**永远**不会有段级买卖点
    —— 这正是用户 2026-09-25 报障「段级买卖点无显示」的真正原因（DB 里根本没有 seg_buy*/seg_sell* 行）。

**双档策略（用户 2026-09-25 拍板）**
    · `tail` —— 只回放尾部 `CHART_SEGPOINT_TAIL_BARS` 根（默认 1500，实测 ~1.4s）
                → 近端段买卖点**秒出**，不必等全量；
    · `full` —— 全量回放（默认 5000 根，实测 ~18-24s）→ **后台线程**跑，跑完替换 tail 结果。
    实测成本（BTCUSDT 15m）：尾部 1200 根 0.87s / 4 点；2000 根 2.97s / 9 点；
    3000 根 7.84s / 16 点；**全量 4999 根 22.4s / 29 点**。

**缓存**
    · 内存：按 (symbol, interval, keep_broken) 存，键内带 K 线指纹 `(根数, 末根时间)`
      —— 指纹变了（新收盘K线）才重算；
    · 落盘：全量结果写 `data/segpoints/{SYM}_{interval}[_kb].json`（含指纹），
      进程重启后指纹一致即 0 秒命中，避免每次重启都要重付 22s。

**单一来源**
    回放逻辑**不复制**，直接调用 `segpoint_replay._replay_seg_point_history`（延迟导入，
    避免模块级拉起 streamlit）。面板与 chartapi 共用同一份实现 → 口径不可能漂移；
    `tests/test_chartapi_segpoints.py` 另有等值锁。

**不预热**：全量回放**只由前端请求触发**（`mode=tail` 会顺带启动后台全量）。
    这样"没人看图时零 CPU"，而不是每个订阅标的每根K线都烧 22s。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import config
from logger import get_logger

from . import serialize, service

logger = get_logger("chartapi.segpoints")

_DISK_DIR = Path(config.BASE_DIR) / "data" / "segpoints"

# 回放函数引用缓存（延迟导入 segpoint_replay）
_REPLAY_CACHE: tuple | None = None


def _replay_fns():
    """返回 (回放函数, 预热根数)。

    ⚠️ 2026-10-02（M-4 / 阶段 2.1 方案 B）：回放逻辑已抽到**纯模块**
    `segpoint_replay`（零 UI 依赖），这里**改为直接导入它**，不再经过
    `panels.data` —— 后者模块级 `import streamlit`，而 chartapi 的依赖锁
    里没有 streamlit，实测会让 `/api/health`（经 `segpoints.status()`）
    与 `/api/segpoints` 一起 500。

    仍保留延迟导入：`_replay_fns()` 只在真要回放时才被触发，
    `/api/klines` 等热路径不付这份导入成本。
    """
    global _REPLAY_CACHE
    if _REPLAY_CACHE is None:
        from segpoint_replay import (  # noqa: PLC0415  延迟导入
            _SEG_REPLAY_WARMUP,
            _replay_seg_point_history,
        )
        _REPLAY_CACHE = (_replay_seg_point_history, int(_SEG_REPLAY_WARMUP))
    return _REPLAY_CACHE


def _tail_bars() -> int:
    """尾部回放根数：至少要比预热根数多 100（否则回放直接早退返回空）。"""
    _, warm = _replay_fns()
    v = int(getattr(config, "CHART_SEGPOINT_TAIL_BARS", 1500) or 0)
    return max(v, warm + 100)


def _warm_enabled() -> bool:
    return bool(getattr(config, "CHART_SEGPOINT_WARM", True))


def disk_cache_enabled() -> bool:
    return bool(getattr(config, "CHART_SEGPOINT_DISK_CACHE", True))


def _fingerprint(bars) -> str:
    """K线指纹：**口径版本** + 根数 + 末根时间。

    ⚠️ 必须带**口径版本**（`config.SEG_REPLAY_CACHE_VER`）：只盯 K 线的话，
    改了回放逻辑而 K 线没变 ⇒ 磁盘缓存继续供旧结果，表现是"代码改了、面板没变"
    （2026-09-27 落点冻结实测踩过：要等下一根收盘才生效）。
    """
    ver = str(getattr(config, "SEG_REPLAY_CACHE_VER", "v1"))
    if not bars:
        return f"{ver}|0|"
    return f"{ver}|{len(bars)}|{getattr(bars[-1], 'dt', '')}"


# ---------------------------------------------------------------- 状态与锁
_BY_KEY: dict[tuple[str, str, bool], dict] = {}
_LOCKS: dict[tuple[str, str, bool], threading.Lock] = {}
_GUARD = threading.Lock()


def _key(symbol: str, interval: str, keep_broken: bool) -> tuple[str, str, bool]:
    return (symbol.upper(), interval, bool(keep_broken))


def _lock_for(k) -> threading.Lock:
    with _GUARD:
        lk = _LOCKS.get(k)
        if lk is None:
            lk = _LOCKS[k] = threading.Lock()
        return lk


def _blank() -> dict:
    return {"fp": None, "tail": None, "tail_cost": None,
            "full": None, "full_cost": None, "running": False}


# ---------------------------------------------------------------- 落盘缓存
def _disk_file(sym: str, iv: str, keep_broken: bool) -> Path:
    """落盘缓存路径。**必须**落在 `_DISK_DIR` 内（纵深防御，第二道防线）。

    🔒 安全（2026-10-02 审计 M-2）：第一道防线是 `app._validate_symbol` 的白名单
    （`^[A-Z0-9]{2,20}$`），已挡住 `../` 穿越。但本函数是**唯一**拼路径的地方，
    一旦将来新增调用点绕过 app 层（例如内部回放、脚本直调），防护即失效。
    ⇒ 这里再做一次「解析后父目录必须等于 `_DISK_DIR`」的断言，用异常而非静默纠正，
    避免写错位置却返回成功。

    `_DISK_DIR` 自身可能尚未创建（首次调用时），故用 `resolve()` 的纯路径比较，
    不依赖 `is_dir()`。
    """
    p = _DISK_DIR / f"{sym}_{iv}{'_kb' if keep_broken else ''}.json"
    # `strict=False`（默认）：父目录不存在时仍返回绝对化路径，不抛错。
    if p.resolve().parent != _DISK_DIR.resolve():
        raise ValueError(
            f"segpoints 落盘路径逃逸出 {_DISK_DIR}：{p.resolve()}"
        )
    return p


def _load_disk(sym: str, iv: str, keep_broken: bool) -> dict | None:
    if not disk_cache_enabled():
        return None
    p = _disk_file(sym, iv, keep_broken)
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("points") else None


def _save_disk(sym: str, iv: str, keep_broken: bool, fp: str,
               points: list, cost: float) -> None:
    if not disk_cache_enabled():
        return
    try:
        _DISK_DIR.mkdir(parents=True, exist_ok=True)
        p = _disk_file(sym, iv, keep_broken)
        tmp = p.with_name(p.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({
                "symbol": sym, "interval": iv, "keepBroken": bool(keep_broken),
                "fp": fp, "points": points, "cost_s": round(float(cost), 2),
                "computed_at": int(time.time()),
            }, fh, ensure_ascii=False)
        os.replace(tmp, p)          # 原子替换：避免半截 JSON 被下次读到
    except OSError as exc:
        logger.warning("段点落盘缓存写入失败 %s@%s: %s", sym, iv, exc)


# ---------------------------------------------------------------- 回放
def _to_items(pts: list[dict]) -> list[dict]:
    """回放记录（面板口径字段名）→ 前端信号项（与 `/api/signals` 同结构）。"""
    out: list[dict] = []
    for r in pts:
        if not isinstance(r, dict):
            continue
        kind = str(r.get("div_type") or "")
        price = r.get("price")
        # 横坐标口径 `config.seg_mark_field()`（**单一来源**，与 `/api/signals` 同源）：
        #   "vertex"/"price" → `mark_dt` = 价格极值出现时间（segment_points.price_dt；
        #                     一类点=离开段起点顶/底，二/三类=段 ext_dt）
        #   "end"            → `mark_dt` = `end_fx_dt`（末笔终点分型）
        # `price` 档下 `mark_dt` 与 `bar_dt` 同值，等价于旧的"价格出现处"口径。
        _use_mark = config.seg_mark_uses_report_line()      # 非 price 档
        t = serialize.ts((r.get("mark_dt") if _use_mark else None) or r.get("bar_dt"))
        if not kind or price is None or t is None:
            continue
        item = {
            "t": t, "p": float(price), "kind": kind,
            "provisional": False,
            "broken": bool(r.get("broken")),
            "level": "seg", "source": "replay",
        }
        if r.get("gap_bars") is not None:
            item["gap_bars"] = int(r["gap_bars"])
        # 2026-12-15：真实极值时间（anchor_dt），与 gap_bars 配套；前端可选择用
        _anch = serialize.ts(r.get("anchor_dt"))
        if _anch is not None:
            item["anchor_dt"] = _anch
        if r.get("trigger_mode"):
            item["triggerMode"] = str(r["trigger_mode"])
        # 笔段共振（2026-09-29）：回放侧已算好并**冻结**在记录上
        # （见 `segpoint_replay._replay_seg_point_history`），这里只透传给前端打角标。
        # 窗口外的绝大多数点没有该键 → 前端 `undefined` 即「无共振」。
        if r.get("bi_seg_relation"):
            item["biSeg"] = {
                "rel": r.get("bi_seg_relation"),
                "bars": r.get("bi_seg_bars"),
                "biType": r.get("bi_seg_type"),
            }
        # `t_rep` = **报出根**（预警信息发出的那一根）。前端据此把标记连到报出根，
        # 让"图上这个标记 = 那条预警"可见。
        # ⚠️ 2026-09-27 用户口径：连的是**报出根**，**不是**"价格出现处"
        #    （后者中位 10 根、最大 17 根，会把标记拉成一条看起来像"价位线/延长线"的长线）。
        #    `vertex` 档下落点本身就是"价格出现处"（price_dt，顶/底分型），这条线量的就是
        #    「极值分型 → 段成型并报出」的距离（中位 ~10 根）。
        _t_rep = serialize.ts(r.get("rep_dt"))
        if _use_mark and _t_rep is not None and _t_rep != t:
            item["t_rep"] = _t_rep
        out.append(item)
    out.sort(key=lambda x: x["t"])
    return out


# 2026-12-10 性能审计：段点回放实测 16s（尾档）/32~77s（全量），
# 多个品种同时回放会把手机 CPU 打满，拖慢缠论计算与画图。
# 这里加**全局并发闸**（默认 1），超出的请求排队，避免互相抢 CPU。
_MAX_PARALLEL = int(os.getenv("CHART_SEGPOINT_MAX_PARALLEL", "1") or 1)
_COMPUTE_SEM = threading.Semaphore(max(1, _MAX_PARALLEL))


def _compute(symbol: str, interval: str, bars: list, keep_broken: bool,
             *, tail_bars: int | None = None) -> tuple[list[dict], float]:
    """跑一次回放（阻塞）。`tail_bars=None` = 全量。

    R92：受全局并发闸限制（`CHART_SEGPOINT_MAX_PARALLEL`，默认 1）。
    排队等待超过 5s 会记一条 WARNING，便于事后确认是不是回放拥堵。
    """
    fn, _warm = _replay_fns()
    src = bars if tail_bars is None else bars[-int(tail_bars):]
    t_wait = time.perf_counter()
    got = _COMPUTE_SEM.acquire(timeout=120)
    waited = time.perf_counter() - t_wait
    if not got:
        raise TimeoutError("段点回放排队超时（120s）")
    try:
        if waited > 5.0:
            logger.warning("段点回放排队 %.1fs（并发闸=%d）：%s@%s",
                           waited, _MAX_PARALLEL, symbol, interval)
        t0 = time.perf_counter()
        pts = fn(symbol, interval, src, keep_broken=keep_broken)
        return _to_items(pts), time.perf_counter() - t0
    finally:
        _COMPUTE_SEM.release()


# ---------------------------------------------------------------- 后台全量
def _warm_worker(sym: str, iv: str, bars: list, fp: str, keep_broken: bool) -> None:
    k = _key(sym, iv, keep_broken)
    try:
        pts, cost = _compute(sym, iv, bars, keep_broken)
        with _lock_for(k):
            ent = _BY_KEY.setdefault(k, _blank())
            if ent["fp"] == fp:              # 期间有新K线 → 丢弃本次结果
                ent["full"] = pts
                ent["full_cost"] = cost
        _save_disk(sym, iv, keep_broken, fp, pts, cost)
        logger.info("段点全量回放完成 %s@%s: %d 点 / %.1fs",
                    sym, iv, len(pts), cost)
    except Exception as exc:                 # noqa: BLE001  后台任务不可炸掉进程
        logger.warning("段点全量回放失败 %s@%s: %s", sym, iv, exc)
    finally:
        restart = False
        with _lock_for(k):
            ent = _BY_KEY.setdefault(k, _blank())
            ent["running"] = False
            # 回放期间来了新K线（fp 已变、full 仍空）→ 需要再跑一轮
            restart = _warm_enabled() and ent["fp"] is not None and ent["full"] is None
        if restart:
            try:
                fresh = service.get_bars(sym, iv)
                start_warm(sym, iv, fresh, _fingerprint(fresh), keep_broken)
            except Exception as exc:         # noqa: BLE001
                logger.debug("段点全量续跑启动失败 %s@%s: %s", sym, iv, exc)


def start_warm(symbol: str, interval: str, bars: list, fp: str,
               keep_broken: bool) -> bool:
    """启动后台全量回放（已在跑 / 已有当前指纹结果 → 不重复启动）。"""
    if not _warm_enabled():
        return False
    sym = symbol.upper()
    k = _key(sym, interval, keep_broken)
    with _lock_for(k):
        ent = _BY_KEY.setdefault(k, _blank())
        if ent["running"] or (ent["full"] is not None and ent["fp"] == fp):
            return False
        ent["running"] = True
    threading.Thread(
        target=_warm_worker, args=(sym, interval, bars, fp, keep_broken),
        name=f"segpt-{sym}-{interval}", daemon=True,
    ).start()
    return True


# ---------------------------------------------------------------- 对外查询
def query(symbol: str, interval: str, *, warm: bool = True,
          keep_broken: bool = config.CHART_KEEP_BROKEN_POINTS) -> dict:
    """段级买卖点（双档）。

    **契约（单一 URL，客户端只轮询它）**：
      · 无论何时都**保证尾部档已算**（~1.4s）→ 响应里总有内容可画，`stage` 不会掉回 `pending`；
      · 全量若已就绪（内存/落盘命中）→ 直接给全量（`stage == "full"`），此时本轮**零回放**；
      · 否则返回 tail 结果并**启动后台全量**（`warm=True` 时），客户端按 `fullPending`
        每隔几秒再调一次，直到 `stage == "full"`。

    ⚠️ 初版按 `mode=tail|full` 分档，`mode=full` 时**不重算尾部** —— 实测新K线收盘使指纹
    变化后，轮询会返回 `stage="pending" count=0`，图上的段点会**先消失再出现**（18s 空窗）。
    改为一律先保底尾部即可消除该空窗。
    """
    sym = symbol.upper()
    kb = bool(keep_broken)
    k = _key(sym, interval, kb)
    bars = service.get_bars(sym, interval)
    fp = _fingerprint(bars)

    with _lock_for(k):
        ent = _BY_KEY.setdefault(k, _blank())
        if ent["fp"] != fp:                  # K线变了 → 两档结果全部作废
            ent.update(fp=fp, tail=None, tail_cost=None,
                       full=None, full_cost=None)
        if ent["full"] is None:              # 尝试落盘缓存
            d = _load_disk(sym, interval, kb)
            if d and d.get("fp") == fp and d.get("points"):
                ent["full"] = d["points"]
                ent["full_cost"] = d.get("cost_s")
                logger.info("段点全量落盘命中 %s@%s: %d 点", sym, interval,
                            len(ent["full"]))
        # 尾部保底：全量未就绪时**一定**要有一条可画的结果（消除"点数掉 0"的空窗）
        if ent["full"] is None and ent["tail"] is None:
            ent["tail"], ent["tail_cost"] = _compute(
                sym, interval, bars, kb, tail_bars=_tail_bars())

    if warm and _BY_KEY[k]["full"] is None:
        start_warm(sym, interval, bars, fp, kb)

    return _respond(sym, interval, kb, _BY_KEY[k], fp, len(bars))


def _respond(sym: str, iv: str, kb: bool, ent: dict, fp: str,
             n_bars: int) -> dict:
    has_full = ent.get("full") is not None
    stage = "full" if has_full else ("tail" if ent.get("tail") else "pending")
    pts = ent["full"] if has_full else (ent.get("tail") or [])
    return {
        "symbol": sym, "interval": iv,
        "keepBroken": kb,
        "stage": stage,
        "points": pts,
        "count": len(pts),
        "broken": sum(1 for p in pts if p.get("broken")),
        "fullPending": not has_full,
        "running": bool(ent.get("running")),
        "tailBars": _tail_bars(),
        "computeBars": n_bars,
        "fp": fp,
        "cost": {"tail": ent.get("tail_cost"), "full": ent.get("full_cost")},
        "source": "replay",
    }


def status() -> dict:
    """/api/health 自检：各键的双档就绪情况与成本。"""
    with _GUARD:
        keys = list(_BY_KEY)
    return {
        "diskCache": disk_cache_enabled(),
        "warm": _warm_enabled(),
        "tailBars": _tail_bars(),
        "entries": [
            {"key": list(k), "fp": (_BY_KEY.get(k) or {}).get("fp"),
             "tail": len((_BY_KEY.get(k) or {}).get("tail") or []) or None,
             "full": (None if (_BY_KEY.get(k) or {}).get("full") is None
                      else len((_BY_KEY[k])["full"])),
             "running": bool((_BY_KEY.get(k) or {}).get("running"))}
            for k in keys
        ],
    }
