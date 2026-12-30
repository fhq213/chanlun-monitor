"""移动端人工操作请求记录（只追加，不 import 量化引擎）。

与 chanlun-quant/cqt/oplog.py 的请求记录格式保持一致；路径默认由
CQT_STATUS_PATH 推导为 `<量化项目>/data/user_ops`，可用 CQT_OPS_DIR 覆盖。
"""
from __future__ import annotations

import fcntl
import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA = 1
CST = timezone(timedelta(hours=8))


def ops_dir_from_status(status_path: Path) -> Path:
    env = os.environ.get("CQT_OPS_DIR")
    if env:
        return Path(env)
    return Path(status_path).parent.parent / "data" / "user_ops"


def make_op_id(ts: float | None = None) -> str:
    ts = float(ts if ts is not None else time.time())
    return f"op-{int(ts * 1000)}-{uuid.uuid4().hex[:6]}"


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    with path.open("a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.seek(0, os.SEEK_END)
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def position_snapshot(pos: Any) -> dict[str, Any]:
    if not isinstance(pos, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in pos.items():
        if isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = v
        else:
            try:
                json.dumps(v)
                out[k] = v
            except (TypeError, ValueError):
                out[k] = str(v)
    return out


def status_context(status: dict[str, Any], symbol: str, age: float | None) -> dict[str, Any]:
    pos = None
    for p in status.get("positions") or []:
        if isinstance(p, dict) and str(p.get("symbol") or "").upper() == symbol.upper():
            pos = position_snapshot(p)
            break
    return {
        "price": pos.get("price") if pos else None,
        "equity": status.get("equity"),
        "cash": status.get("cash"),
        "status_age_s": round(float(age), 1) if age is not None else None,
        "position": pos or {},
    }


def request_record(*, op_id: str, ts: float, source: str, action: str,
                   symbol: str, payload: dict[str, Any], accepted: bool,
                   error: str = "", context: dict[str, Any] | None = None,
                   extra: dict[str, Any] | None = None) -> dict[str, Any]:
    ctx = dict(context or {})
    rec: dict[str, Any] = {
        "schema": SCHEMA,
        "record": "request",
        "op_id": op_id,
        "ts": ts,
        "dt": datetime.fromtimestamp(float(ts), CST).strftime("%Y-%m-%d %H:%M:%S"),
        "source": source,
        "action": action,
        "symbol": symbol.upper(),
        "payload": payload,
        "accepted": bool(accepted),
        "error": str(error or ""),
    }
    for k in ("price", "equity", "cash", "status_age_s", "position"):
        if k in ctx:
            rec[k] = ctx[k]
    rec["context"] = ctx
    if extra:
        rec.update(extra)
    return rec
