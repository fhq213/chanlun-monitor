"""移动端量化接口（/api/m/quant/*）—— 只读状态文件 + 命令文件。

边界
----
- **不 import 量化引擎 / streamlit / data_feed**：只读 state/*.json，写命令文件；
- 量化引擎仍是唯一写 state.json 的进程；
- 命令（平仓 / 加仓 / 减仓）写 state/manual.json，由引擎下一轮消费；
- 与 /api/m/positions 共用 CQT_STATUS_PATH 环境变量。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from . import oplog as _oplog

router = APIRouter(prefix="/api/m/quant", tags=["mobile-quant"])

_STATUS = Path(os.environ.get(
    "CQT_STATUS_PATH", "/root/workspace/chanlun-quant/state/status.json"))
_STATE = _STATUS.parent / "state.json"
_EQUITY = _STATUS.parent / "equity.jsonl"
_CONFIG = _STATUS.parent.parent / "config.json"
_MANUAL = _STATUS.parent / "manual.json"

_CACHE: dict[str, tuple[float, Any]] = {}

# 与 cqt/chanlun.py LABELS 保持一致；旧成交没有 trigger_label 时按 kind 回退。
KIND_LABELS = {
    "top": "笔顶背驰", "bot": "笔底背驰", "seg_top": "段顶背驰", "seg_bot": "段底背驰",
    "zone_top": "片区顶背离", "zone_bot": "片区底背离",
    "zone_cnl_top": "片区顶背离·取消", "zone_cnl_bot": "片区底背离·取消",
    "seg_win_top": "段背驰窗·顶", "seg_win_bot": "段背驰窗·底",
    "buy1": "一买", "buy2": "二买", "buy3": "三买",
    "sell1": "一卖", "sell2": "二卖", "sell3": "三卖",
    "seg_buy1": "段一买", "seg_buy2": "段二买", "seg_buy3": "段三买",
    "seg_sell1": "段一卖", "seg_sell2": "段二卖", "seg_sell3": "段三卖",
    "seg_fill_buy": "补全买点", "seg_fill_sell": "补全卖点",
    "seg_cons_buy": "盘整背驰·买", "seg_cons_sell": "盘整背驰·卖",
}


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _cache_get(key: str, ttl: float, fn):
    now = time.time()
    hit = _CACHE.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    value = fn()
    _CACHE[key] = (now, value)
    return value


def _equity_series(days: int = 30) -> dict[str, Any]:
    def build() -> dict[str, Any]:
        by_day: dict[str, float] = {}
        try:
            with _EQUITY.open(encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    day = str(d.get("day") or "")[:10]
                    eq = d.get("equity")
                    if day and isinstance(eq, (int, float)):
                        by_day[day] = float(eq)
        except OSError:
            pass
        all_days = sorted(by_day)
        peak = 0.0
        max_dd = 0.0
        for day in all_days:
            eq = by_day[day]
            peak = max(peak, eq)
            if peak > 0:
                max_dd = max(max_dd, (peak - eq) / peak * 100)
        n = int(days)
        picked = all_days if n <= 0 else all_days[-n:]
        return {
            "dates": [d[5:] for d in picked],
            "values": [round(by_day[d], 2) for d in picked],
            "from": picked[0] if picked else "",
            "to": picked[-1] if picked else "",
            "days": len(picked),
            "max_drawdown_pct": round(max_dd, 2),
        }
    return _cache_get(f"eq:{days}", 30.0, build)


_CLEAN_EXCLUDE = {"void", "invalid_structure", "kill", "daily_stop", "manual"}


def _stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    wins = [t for t in trades if float(t.get("pnl") or 0) > 0]
    losses = [t for t in trades if float(t.get("pnl") or 0) <= 0]
    gross_win = sum(float(t.get("pnl") or 0) for t in wins)
    gross_loss = abs(sum(float(t.get("pnl") or 0) for t in losses))
    total = sum(float(t.get("pnl") or 0) for t in trades)
    rs = [float(t.get("r_multiple") or 0) for t in trades]
    return {
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(trades) * 100, 2) if trades else 0.0,
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else None,
        "total_pnl": round(total, 2),
        "avg_r": round(sum(rs) / len(rs), 3) if rs else 0.0,
    }


def _trade_row(t: dict[str, Any]) -> dict[str, Any]:
    """统一交易列表字段；旧交易缺少仓位/买卖点字段时兼容回退。"""
    qty = float(t.get("qty") or 0)
    entry_price = float(t.get("entry_price") or 0)
    trigger_kind = str(t.get("trigger_kind") or t.get("kind") or "")
    trigger_label = str(t.get("trigger_label") or "") or KIND_LABELS.get(trigger_kind, trigger_kind)
    exit_trigger_kind = str(t.get("exit_trigger_kind") or "")
    exit_trigger_label = str(t.get("exit_trigger_label") or "") or KIND_LABELS.get(
        exit_trigger_kind, exit_trigger_kind)
    return {
        "symbol": t.get("symbol"), "interval": t.get("interval"),
        "side": t.get("side"), "kind": t.get("kind"),
        "trigger_kind": trigger_kind, "trigger_label": trigger_label,
        "exit_trigger_kind": exit_trigger_kind, "exit_trigger_label": exit_trigger_label,
        "entry_ts": t.get("entry_ts"), "exit_ts": t.get("exit_ts"),
        "entry_price": t.get("entry_price"), "exit_price": t.get("exit_price"),
        "qty": qty,
        "entry_notional": round(qty * entry_price, 2),
        "margin": round(float(t.get("margin") or 0), 2),
        "leverage": float(t.get("leverage") or 1),
        "pnl": round(float(t.get("pnl") or 0), 2),
        "pnl_pct": round(float(t.get("pnl_pct") or 0), 2),
        "fee": round(float(t.get("fee") or 0), 2),
        "r_multiple": round(float(t.get("r_multiple") or 0), 2),
        "reason": t.get("reason"), "chart_path": t.get("chart_path") or "",
        "origin": t.get("origin") or "signal",
    }


def _overview(days: int, trades_limit: int = 20) -> dict[str, Any]:
    status = _read_json(_STATUS)
    state = _read_json(_STATE) or {}
    cfg = _read_json(_CONFIG) or {}
    if status is None:
        return {"ok": True, "available": False, "reason": "status-missing",
                "positions": [], "trades": [], "equity_curve": _equity_series(days)}
    age = max(0.0, time.time() - _STATUS.stat().st_mtime) if _STATUS.exists() else None
    trades = [t for t in (state.get("trades") or []) if isinstance(t, dict)]
    clean = [t for t in trades if str(t.get("reason") or "") not in _CLEAN_EXCLUDE]
    risk = cfg.get("risk") or {}
    positions = []
    for p in (status.get("positions") or []):
        if not isinstance(p, dict):
            continue
        positions.append({
            "symbol": str(p.get("symbol") or ""),
            "interval": str(p.get("interval") or ""),
            "kind": str(p.get("kind") or ""),
            "side": str(p.get("side") or "long"),
            "qty": float(p.get("qty") or 0),
            "entry_price": float(p.get("entry_price") or 0),
            "price": float(p.get("price") or 0),
            "stop": float(p.get("stop") or 0),
            "take_profit": float(p.get("take_profit") or 0),
            "leverage": float(p.get("leverage") or 1),
            "margin": float(p.get("margin") or 0),
            "unrealized": float(p.get("unrealized") or 0),
            "unrealized_pct": float(p.get("unrealized_pct") or 0),
            "hold_seconds": int(p.get("hold_seconds") or 0),
            "entry_ts": int(p.get("entry_ts") or 0),
            "origin": str(p.get("origin") or "signal"),
            "add_count": int(p.get("add_count") or 0),
            "risk_weight": float(p.get("risk_weight") or 0),
            "max_hold_seconds": int(p.get("max_hold_seconds") or 0),
            "scale_out_done": list(p.get("scale_out_done") or []),
            "episode_id": str(p.get("episode_id") or ""),
            "anchor_entry": float(p.get("anchor_entry") or 0),
            "legs_count": int(p.get("legs_count") or 0),
        })
    recent = sorted(trades, key=lambda t: int(t.get("exit_ts") or 0), reverse=True)
    if trades_limit > 0:
        recent = recent[:trades_limit]
    recent_rows = [_trade_row(t) for t in recent]
    return {
        "ok": True, "available": True,
        "engine": {
            "age": round(age, 1) if age is not None else None,
            "stale": bool(age is not None and age > 180),
            "mode": status.get("mode"), "market_type": status.get("market_type"),
            "leverage": status.get("leverage"),
            "halted": bool(status.get("halted")),
            "halt_reason": status.get("halt_reason") or "",
            "kill_switch": bool(status.get("kill_switch")),
            "signal_ok": bool((status.get("signal_source") or {}).get("ok")),
            "dt": status.get("dt"),
        },
        "account": {
            "equity": float(status.get("equity") or 0),
            "cash": float(status.get("cash") or 0),
            "initial_cash": float(status.get("initial_cash") or 0),
            "return_pct": float(status.get("return_pct") or 0),
            "realized_pnl_today": float(status.get("realized_pnl_today") or 0),
            "day": status.get("day"), "positions": len(positions),
        },
        "positions": positions,
        "stats": _stats(trades),
        "stats_clean": _stats(clean),
        "trades_total": len(trades),
        "equity_curve": _equity_series(days),
        "recent_trades": recent_rows,
        "recent_alerts": _recent_alerts(15),
        "risk": {
            "risk_per_trade_pct": risk.get("risk_per_trade_pct"),
            "max_positions": risk.get("max_positions"),
            "max_same_direction": risk.get("max_same_direction"),
            "max_gross_exposure_pct": risk.get("max_gross_exposure_pct"),
            "daily_loss_limit_pct": risk.get("daily_loss_limit_pct"),
            "atr_stop_mult": risk.get("atr_stop_mult"),
            "take_profit_rr": risk.get("take_profit_rr"),
            "trailing": risk.get("trailing"),
        },
    }


@router.get("/overview")
def overview(days: int = Query(30, ge=0, le=100000),
             trades_limit: int = Query(20, ge=0, le=100000)) -> dict:
    try:
        return _overview(days, trades_limit)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"量化总览失败: {exc}") from exc


@router.get("/trades")
def trades(limit: int = Query(0, ge=0, le=100000),
           filter: str = Query("all", pattern="^(all|clean)$")) -> dict:
    state = _read_json(_STATE) or {}
    rows = [t for t in (state.get("trades") or []) if isinstance(t, dict)]
    if filter == "clean":
        rows = [t for t in rows if str(t.get("reason") or "") not in _CLEAN_EXCLUDE]
    rows.sort(key=lambda t: int(t.get("exit_ts") or 0), reverse=True)
    out = []
    total = len(rows)
    picked = rows if limit == 0 else rows[:limit]
    for t in picked:
        out.append(_trade_row(t))
    return {"ok": True, "items": out, "filter": filter,
            "total": total, "returned": len(out)}


@router.get("/equity")
def equity(days: int = Query(30, ge=0, le=100000)) -> dict:
    return {"ok": True, **_equity_series(days)}


async def _write_manual_command(request: Request, action: str, payload_of) -> dict:
    """手机页人工命令公共流程：鉴权 → 校验持仓与参数 → 记请求 → 原子写 manual.json。

    引擎是唯一写 state.json 的进程；这里只写命令文件，由引擎下一轮消费并删除。
    """
    if request.headers.get("X-Chanlun-Client") != "mobile":
        raise HTTPException(status_code=403, detail="仅允许手机页调用")
    ts = time.time()
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"JSON 解析失败: {exc}") from exc
    body = body if isinstance(body, dict) else {}
    symbol = str(body.get("symbol") or "").upper()
    if not symbol:
        raise HTTPException(status_code=400, detail="缺少 symbol")
    source = f"mobile_{action}"
    op_id = _oplog.make_op_id(ts)
    ops_path = _oplog.ops_dir_from_status(_STATUS) / "requests.jsonl"

    def _record(accepted: bool, error: str = "", context: dict | None = None) -> None:
        try:
            rec = _oplog.request_record(
                op_id=op_id, ts=ts, source=source, action=action,
                symbol=symbol, payload=dict(body), accepted=accepted,
                error=error, context=context or {},
                extra={"client": request.headers.get("user-agent", "")[:120]})
            _oplog.append_jsonl(ops_path, rec)
        except Exception as exc2:  # noqa: BLE001
            import logging
            logging.getLogger("chartapi.mobile_quant").warning(
                "写人工操作请求记录失败: %s", exc2)

    def _fail(status_code: int, detail: str, context: dict | None = None):
        _record(False, detail, context)
        raise HTTPException(status_code=status_code, detail=detail)

    status = _read_json(_STATUS) or {}
    try:
        age = max(0.0, time.time() - _STATUS.stat().st_mtime)
    except OSError:
        age = None
    context = _oplog.status_context(status, symbol, age)
    have = {str(p.get("symbol") or "").upper()
            for p in (status.get("positions") or []) if isinstance(p, dict)}
    if symbol not in have:
        _fail(404, f"没有 {symbol} 的持仓", context)

    try:
        queued = payload_of(body)
    except (TypeError, ValueError) as exc:
        _fail(400, str(exc) or "参数不合法", context)
    meta = {"op_id": op_id, "requested_ts": ts, "source": source,
            "context": context}
    payload = {"symbol": symbol, "action": action}
    payload.update(queued)
    payload["_ops"] = {symbol: meta}
    tmp = _MANUAL.with_suffix(".json.tmp")
    try:
        _MANUAL.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, _MANUAL)
    except OSError as exc:
        _fail(500, f"写命令文件失败: {exc}", context)
    _record(True, "", context)
    return {"ok": True, "symbol": symbol,
            "queued": {k: v for k, v in payload.items() if k != "_ops"},
            "op_id": op_id}


async def _write_close(request: Request) -> dict:
    return await _write_manual_command(
        request, "close",
        lambda body: {"symbols": [str(body.get("symbol") or "").upper()],
                      "reason": str(body.get("reason") or "manual")})


@router.post("/close")
async def close_position(request: Request) -> dict:
    """人工平仓：写 state/manual.json，引擎下一轮市价平掉。"""
    return await _write_close(request)


@router.post("/add")
async def add_position(request: Request) -> dict:
    """人工加仓：写 state/manual.json，引擎下一轮按 quote/qty 加仓（止损只能收紧）。"""
    def _payload(body: dict) -> dict:
        quote = body.get("quote")
        qty = body.get("qty")
        has_quote = quote is not None
        has_qty = qty is not None
        if has_quote == has_qty:
            raise ValueError("quote 和 qty 只能给一个")
        raw = quote if has_quote else qty
        try:
            amount = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{'quote' if has_quote else 'qty'} 必须是正数") from exc
        if not (amount > 0) or amount != amount or amount == float("inf"):
            raise ValueError(f"{'quote' if has_quote else 'qty'} 必须是正数")
        out = {"quote" if has_quote else "qty": amount}
        if body.get("stop") is not None:
            try:
                stop = float(body["stop"])
            except (TypeError, ValueError) as exc:
                raise ValueError("stop 必须是正数") from exc
            if not (stop > 0):
                raise ValueError("stop 必须是正数")
            out["stop"] = stop
        if body.get("reason") is not None:
            out["reason"] = str(body["reason"])[:120] or "manual"
        return out

    return await _write_manual_command(request, "add", _payload)


@router.post("/reduce")
async def reduce_position(request: Request) -> dict:
    """人工减仓：写 state/manual.json，引擎下一轮按 pct 或 qty 部分减仓。"""
    def _payload(body: dict) -> dict:
        pct = body.get("pct")
        qty = body.get("qty")
        has_pct = pct is not None
        has_qty = qty is not None
        if has_pct == has_qty:
            raise ValueError("pct 和 qty 只能给一个")
        try:
            amount = float(pct if has_pct else qty)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{'pct' if has_pct else 'qty'} 必须是正数") from exc
        if not (amount > 0) or amount != amount or amount == float("inf"):
            raise ValueError(f"{'pct' if has_pct else 'qty'} 必须是正数")
        if has_pct and amount >= 1:
            raise ValueError("pct 必须在 (0, 1) 之间；全平请用平仓按钮")
        out = {"pct" if has_pct else "qty": amount}
        if body.get("reason") is not None:
            out["reason"] = str(body["reason"])[:120] or "manual"
        return out

    return await _write_manual_command(request, "reduce", _payload)


def _recent_alerts(limit: int = 30) -> list[dict[str, Any]]:
    """从事件日志聚合最近的信号处理结果（供/信号对账）。"""
    path = _STATUS.parent / "events.jsonl"
    rows: list[dict[str, Any]] = []
    try:
        with path.open(encoding="utf-8") as fh:
            lines = fh.readlines()[-3000:]
    except OSError:
        return []
    decisions: dict[str, dict[str, Any]] = {}
    for line in lines:
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        typ = str(d.get("type") or "")
        if typ == "tentative":
            c = d.get("candidate") or {}
            key = str(c.get("key") or f"{c.get('symbol')}|{c.get('kind')}|{c.get('price')}")
            decisions[key] = {
                "key": key, "symbol": c.get("symbol"), "interval": c.get("interval"),
                "kind": c.get("kind"), "price": c.get("price"),
                "outcome": d.get("outcome"), "ts": d.get("ts"),
                "dt": d.get("dt"),
                "alert_ts": c.get("created_ts") or c.get("signal_bar_ts"),
                "signal_bar_ts": c.get("signal_bar_ts"),
                "title": c.get("title") or "",
            }
        elif typ == "tentative_unparsed":
            key = f"unparsed|{d.get('file')}|{d.get('title')}"
            decisions[key] = {
                "key": key, "symbol": "", "interval": "", "kind": "",
                "price": None, "outcome": "parse_failed", "ts": d.get("ts"),
                "dt": d.get("dt"), "alert_ts": d.get("ts"),
                "title": d.get("title") or "",
            }
        elif typ == "open":
            s = d.get("signal") or {}
            # 与 tentative 候选同 key，覆盖成最终 opened，避免同一预警两行
            key = f"{s.get('symbol')}|{s.get('interval')}|{s.get('kind')}|{s.get('bar_ts')}|{s.get('price'):.8g}"
            decisions[key] = {
                "key": key, "symbol": s.get("symbol"), "interval": s.get("interval"),
                "kind": s.get("kind"), "price": s.get("price"),
                "outcome": "opened", "ts": d.get("ts"), "dt": d.get("dt"),
                "alert_ts": s.get("created_ts"), "signal_bar_ts": s.get("bar_ts"),
                "title": s.get("label") or "",
            }
    rows = sorted(decisions.values(), key=lambda x: int(x.get("ts") or 0), reverse=True)
    return rows[:max(1, min(int(limit), 100))]


@router.get("/alerts")
def alerts(limit: int = Query(30, ge=1, le=100)) -> dict:
    return {"ok": True, "items": _recent_alerts(limit)}
