#!/usr/bin/env python3
"""段→中枢「角色时间线」检查器（observability，SEG-ROLES-CONTRACT §3，task-19）。

用途
----
排查「某个段到底属于哪个中枢 / 为什么这个段没有角色 / 25、26 这类空洞从哪来」。
直接构建引擎（与 chartapi/面板同口径：CHART_COMPUTE_BARS 根 K 线），输出：

  · 每个段中枢：body(本体) / enter(进入) / leaveCandidates(离开候选) /
    pending(悬置) / open(待结算) / leaveConn(A.leave…B.enter 离开段集合)；
  · 顶层角色时间线（engine 侧 `segment_zs.audit_segment_roles` 就绪时）：
    每段的角色集合（enter/body/extension/leave_candidate/pending/open/
    leave_connection/unassigned，可多角色）；
  · 未分配段：不属于任何中枢/角色的段（用于解释 BTCUSDT 4h 的 25/26 空洞）。
    注意：engine 审计未就绪时退化为「未被任何中枢字段引用的段」fallback，
    会在输出里显式标注 `unassignedSource=seg_indices_fallback`，不假装是审计结论。

用法
----
    .venv/bin/python scripts/inspect_seg_roles.py BTCUSDT 4h
    .venv/bin/python scripts/inspect_seg_roles.py BTCUSDT 4h --json
    .venv/bin/python scripts/inspect_seg_roles.py BTCUSDT 4h --bars 2000

只读：不写库、不推送、不启动/重启任何服务。需要联网拉历史 K 线（与面板一致）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 让脚本能 import 项目根下的 config / engine_factory / chartapi
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import engine_factory  # noqa: E402
from chartapi.serialize import serialize_seg_roles, ts  # noqa: E402


# ---------------------------------------------------------------- 字段读取（旧对象兼容）
def _as_list(value) -> list[int]:
    if value is None:
        return []
    try:
        items = list(value)
    except TypeError:
        return []
    out: list[int] = []
    for item in items:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


def _as_idx(value) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _zs_indices(z) -> set[int]:
    """一个中枢引用到的全部段下标（成员 + 角色字段；旧对象只有 seg_indices）。"""
    out = set(_as_list(getattr(z, "seg_indices", ())))
    out |= set(_as_list(getattr(z, "body_indices", ())))
    out |= set(_as_list(getattr(z, "extension_indices", ())))
    out |= set(_as_list(getattr(z, "leave_candidates", ())))
    out |= set(_as_list(getattr(z, "open_indices", ())))
    out |= set(_as_list(getattr(z, "leave_connection", ())))
    for name in ("enter_idx", "leave_idx", "pending_leave_idx", "pending_leave"):
        idx = _as_idx(getattr(z, name, None))
        if idx is not None:
            out.add(idx)
    return out


def _zs_item(i: int, z) -> dict:
    """单个段中枢 → 角色字段字典（缺失字段 → 空/None，兼容旧 engine）。"""
    def _raw(name: str):
        return getattr(z, name, None)

    gg = _raw("gg")
    dd = _raw("dd")
    return {
        "i": i,
        "dir": str(_raw("direction") or ""),
        "state": str(_raw("state") or ""),
        "formal": bool(_raw("formal") if _raw("formal") is not None else True),
        "exited": bool(_raw("exited")),
        "n": _as_idx(_raw("n_seg")) or 0,
        "zg": None if _raw("zg") is None else float(_raw("zg")),
        "zd": None if _raw("zd") is None else float(_raw("zd")),
        "gg": None if gg is None else float(gg),
        "dd": None if dd is None else float(dd),
        "enter": _as_idx(_raw("enter_idx")),
        "leave": _as_idx(_raw("leave_idx")),
        "body": _as_list(_raw("body_indices")),
        "ext": _as_list(_raw("extension_indices")),
        "leaveCandidates": _as_list(_raw("leave_candidates")),
        # 悬置段：新字段 pending_leave 优先，旧对象回落 pending_leave_idx
        "pending": _as_idx(_raw("pending_leave") if _raw("pending_leave") is not None
                           else _raw("pending_leave_idx")),
        "open": _as_list(_raw("open_indices")),
        "leaveConn": _as_list(_raw("leave_connection")),
    }


def _seg_brief(segs: list, i: int) -> dict:
    """段的简要信息（给未分配段解释用）。"""
    if not (0 <= i < len(segs)):
        return {"i": i, "missing": True}
    s = segs[i]
    return {
        "i": i,
        "dir": str(getattr(s, "direction", "") or ""),
        "start": ts(getattr(s, "start_dt", None)),
        "end": ts(getattr(s, "end_dt", None)),
        "start_str": str(getattr(s, "start_dt", "") or ""),
        "end_str": str(getattr(s, "end_dt", "") or ""),
        "high": getattr(s, "high", None),
        "low": getattr(s, "low", None),
        "confirmed": bool(getattr(s, "confirmed", False)),
    }


# ---------------------------------------------------------------- 采集
def collect(engine) -> dict:
    """引擎 → 角色时间线数据（纯读取，不触发网络/写库）。"""
    segs = list(getattr(engine, "seg_list", []) or [])
    zss = list(getattr(engine, "seg_zs_list", []) or [])
    roles = serialize_seg_roles(engine)
    role_items = roles["items"]
    audit_ready = bool(roles["available"])

    if audit_ready:
        # 审计口径：engine 明确标 unassigned 的段才是"未分配"
        unassigned = [r["i"] for r in role_items
                      if "unassigned" in set(r.get("roles") or ())]
        source = "audit"
    else:
        # fallback：未被任何中枢字段引用的段（偏保守，过报不瞒报）
        covered: set[int] = set()
        for z in zss:
            covered |= _zs_indices(z)
        unassigned = [i for i in range(len(segs)) if i not in covered]
        source = "seg_indices_fallback"

    text_warnings: list[str] = []
    if not audit_ready:
        text_warnings.append(
            "engine 侧 segment_zs.audit_segment_roles 未就绪或审计异常："
            "角色时间线为空，未分配段用「无任何中枢引用」fallback（非审计结论）")
    if not getattr(config, "SYS_SEGMENT_ENABLED", False):
        text_warnings.append("SYS_SEGMENT_ENABLED=0：seg_list/seg_zs_list 为空")

    return {
        "segments": len(segs),
        "zsCount": len(zss),
        "segRolesAvailable": audit_ready,
        "segRoles": role_items,
        "unassigned": unassigned,
        "unassignedSource": source,
        "unassignedDetail": [_seg_brief(segs, i) for i in unassigned],
        "zs": [_zs_item(i, z) for i, z in enumerate(zss, start=1)],
        "warnings": text_warnings,
    }


def _load_engine(symbol: str, interval: str, bars: int):
    """构建引擎（默认 CHART_COMPUTE_BARS 根，与 chartapi/面板同口径）。"""
    return engine_factory.build_engine(symbol, interval, limit=bars)


# ---------------------------------------------------------------- 输出
def _print_text(data: dict) -> None:
    sym, iv = data["symbol"], data["interval"]
    print(f"{sym} {iv} · segments={data['segments']} · zs={data['zsCount']} · "
          f"segRolesAvailable={'yes' if data['segRolesAvailable'] else 'no'}")
    for w in data.get("warnings") or []:
        print(f"⚠️ {w}")
    print()

    if not data["zs"]:
        print("（没有段中枢：可能段结构未启用 / K 线不足 / 尚无成枢区间）")
    for z in data["zs"]:
        print(f"[ZS{z['i']}] dir={z['dir']} state={z['state']} n={z['n']} "
              f"formal={z['formal']} exited={z['exited']} "
              f"zd={z['zd']} zg={z['zg']}")
        print(f"       enter={z['enter']} leave={z['leave']} pending={z['pending']}")
        print(f"       body={z['body']}  ext={z['ext']}  "
              f"leaveCandidates={z['leaveCandidates']}")
        print(f"       open={z['open']}  leaveConn={z['leaveConn']}")
    print()

    una = data["unassigned"]
    if una:
        print(f"未分配段（source={data['unassignedSource']}）: 共 {len(una)} 个 → {una}")
        for seg in data.get("unassignedDetail") or []:
            if seg.get("missing"):
                print(f"  seg #{seg['i']}  ← 下标越界（引擎段列表更短）")
            else:
                print(f"  seg #{seg['i']} dir={seg['dir']} "
                      f"{seg['start_str']} → {seg['end_str']} "
                      f"high={seg['high']} low={seg['low']} "
                      f"confirmed={seg['confirmed']}")
        print("  ↑ 这些段没有任何中枢角色引用：可能是趋势连接段/离开后折返段，"
              "也可能是角色字段未覆盖（用 --json 看完整字段）")
    else:
        print(f"未分配段（source={data['unassignedSource']}）: 无 —— "
              "每个段都至少有一个中枢角色")

    roles = data["segRoles"]
    if roles:
        print()
        print(f"角色时间线（{len(roles)} 段，可多角色）:")
        for r in roles:
            print(f"  #{r['i']}: {','.join(r['roles']) or '-'} "
                  f"dir={r['dir']} start={r['start']} end={r['end']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="段→中枢角色时间线检查器（只读；用于排查未分配段/25-26 空洞）")
    parser.add_argument("symbol", help="交易对，如 BTCUSDT")
    parser.add_argument("interval", help="周期，如 15m / 4h")
    parser.add_argument("--json", action="store_true", help="输出 JSON（给脚本/对拍用）")
    parser.add_argument("--bars", type=int, default=None,
                        help="引擎输入K线根数（默认 CHART_COMPUTE_BARS）")
    args = parser.parse_args(argv)

    symbol = args.symbol.strip().upper()
    interval = args.interval.strip()
    if interval not in config.SUPPORTED_INTERVALS:
        print(f"不支持的周期 {interval!r}；可选：{list(config.SUPPORTED_INTERVALS)}",
              file=sys.stderr)
        return 2
    bars = int(args.bars or getattr(config, "CHART_COMPUTE_BARS", 5000) or 5000)
    if bars <= 0:
        print("--bars 必须 > 0", file=sys.stderr)
        return 2

    try:
        engine = _load_engine(symbol, interval, bars)
    except Exception as exc:  # noqa: BLE001  网络/数据源问题给可读错误即可
        print(f"[inspect_seg_roles] 构建引擎失败 {symbol} {interval}: {exc}",
              file=sys.stderr)
        return 1

    data = collect(engine)
    data = {"symbol": symbol, "interval": interval, "bars": bars, **data}
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        _print_text(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
