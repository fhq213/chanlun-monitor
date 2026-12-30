#!/usr/bin/env python3
"""Phase 0：导出信号基线，供端点/级别/背驰改造前后对比。

用法: python scripts/export_signal_baseline.py [days]
输出: runtime/signal_baseline_<UTC日期>.json
"""
from __future__ import annotations

import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
DB = BASE / "data" / "monitor.db"
OUT_DIR = BASE / "runtime"


def main() -> int:
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    if not DB.exists():
        print(f"缺少数据库: {DB}")
        return 2
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    since = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    # created_at 是 naive UTC；用 SQLite datetime 相对计算
    rows = con.execute(
        "SELECT symbol, interval, div_type, bar_dt, created_at, price, ratio, pushed, source "
        "FROM signals WHERE created_at >= datetime('now', ?) "
        "ORDER BY created_at ASC, id ASC", (f"-{days} days",)).fetchall()
    keys = Counter((r["symbol"], r["interval"], r["div_type"]) for r in rows)
    by_type = Counter(r["div_type"] for r in rows)
    payload = {
        "generated_at": since,
        "days": days,
        "total": len(rows),
        "by_type": dict(sorted(by_type.items())),
        "by_target_type": {"|".join(k): v for k, v in sorted(keys.items())},
        "rows": [dict(r) for r in rows],
    }
    OUT_DIR.mkdir(exist_ok=True)
    out = OUT_DIR / ("signal_baseline_%s.json" % datetime.now(timezone.utc).strftime("%Y%m%d"))
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"已导出 {len(rows)} 条 → {out}")
    print("按类型:", dict(sorted(by_type.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
