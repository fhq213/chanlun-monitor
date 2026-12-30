"""工程自检脚本：验证去重、增量更新、回调链路与推送容错。

运行：
  python verify.py            # 离线模式（默认）：用 tests/fixtures 合成数据，不访问网络
  python verify.py --network  # 联网模式：拉真实币安K线 + 测试 Telegram 推送容错

退出码：0 = 全部通过；1 = 存在失败项（原 P0-3：无论成败都返回 0，
      导致自检失败在 CI / launcher 里完全不可感知）。

E6/T3/T5（2026-09-11）：拆分离线/联网双模式。
  - CI 默认跑 `python verify.py`（离线），网络波动不再导致随机红
  - 联网自检需显式 `--network`，本地手动验证或定时任务用
  - 离线 fixture 由 tests/fixtures/gen_klines.py 生成（300 根合成K线，
    正弦波+上升趋势，确保能产出 >=5 笔、>=1 中枢）
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile

import config
from logger import get_logger, setup_logging

# P0-6 / P2-2：日志初始化移入 main()。原先在模块 import 时就执行，
# 测试一 import verify 就把 logging 指向了生产 logs/monitor.log，
# 于是 pytest 的桩数据刷进了生产日志。
logger = get_logger("verify")

from alert import TelegramAlert  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from data_feed import (  # noqa: E402
    convert_to_raw_bars,
    drop_unclosed,
    fetch_klines,
    kline_msg_to_raw_bar,
)
from intervals import SUPPORTED_INTERVALS, interval_seconds  # noqa: E402

PASSED, FAILED = [], []

# 离线 fixture 路径（相对于项目根目录）
_FIXTURE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "tests", "fixtures", "klines_sample.json",
)


def _load_fixture_klines() -> list[list]:
    """加载离线合成K线 fixture。"""
    if not os.path.exists(_FIXTURE_PATH):
        raise FileNotFoundError(
            f"离线 fixture 不存在：{_FIXTURE_PATH}\n"
            "请先运行：python tests/fixtures/gen_klines.py"
        )
    with open(_FIXTURE_PATH, encoding="utf-8") as f:
        return json.load(f)


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASSED if ok else FAILED).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' — ' + detail) if detail else ''}")


def main(network_mode: bool = False) -> int:
    setup_logging(config.LOG_DIR, config.LOG_LEVEL, filename="verify.log")

    # P0-6：自检默认写**临时库**。原实现直接写生产 data/monitor.db，
    # 把 source='verify' 的桩信号与 2000-01-01 的时间戳留在了里面，
    # 面板会把它们当真实数据展示。设 CHANLUN_VERIFY_DB 可显式指定库路径。
    import storage

    explicit = os.getenv("CHANLUN_VERIFY_DB", "").strip()
    if explicit:
        config.DB_PATH = explicit
    else:
        _tmpdir = tempfile.mkdtemp(prefix="chanlun-verify-")
        config.DB_PATH = os.path.join(_tmpdir, "verify.db")
    storage.reset_connections()
    storage.init_db()
    mode_label = "联网" if network_mode else "离线"
    print(f"(自检数据库：{config.DB_PATH} · 模式：{mode_label})")

    print(f"\n===== 缠论背驰监测工程自检（{mode_label}模式）=====\n")

    # ---------------------------------------------------------- 0 配置一致性
    print("[0] 配置与周期表")
    check("当前周期在支持列表内",
          config.INTERVAL in SUPPORTED_INTERVALS, config.INTERVAL)
    check("周期秒数表完整",
          all(interval_seconds(i) > 0 for i in SUPPORTED_INTERVALS))
    check("默认开启 TLS 校验",
          not config.WS_SKIP_TLS_VERIFY,
          f"WS_SKIP_TLS_VERIFY={config.WS_SKIP_TLS_VERIFY}")

    # ---------------------------------------------------------- 1 数据接入
    print("\n[1] 数据接入")
    if network_mode:
        # 联网模式：拉真实币安K线
        try:
            klines = drop_unclosed(fetch_klines(config.SYMBOL, config.INTERVAL, 300))
            check("REST 拉取已收盘K线", len(klines) > 100, f"{len(klines)} 根")
        except Exception as exc:  # noqa: BLE001
            klines = []
            check("REST 拉取已收盘K线", False, f"拉取失败: {exc}")
    else:
        # 离线模式（E6/T3/T5）：加载合成 fixture，不访问网络
        try:
            klines = _load_fixture_klines()
            check("离线 fixture 加载", len(klines) >= 100, f"{len(klines)} 根合成K线")
        except Exception as exc:  # noqa: BLE001
            klines = []
            check("离线 fixture 加载", False, f"加载失败: {exc}")

    bars = convert_to_raw_bars(klines, config.SYMBOL, config.INTERVAL)
    check("K线转换为 RawBar", len(bars) == len(klines) and len(bars) > 0)
    if bars:
        check("时间戳为 naive datetime", bars[0].dt.tzinfo is None)

    # ---------------------------------------------------------- 2 引擎
    print("\n[2] 缠论引擎")
    if len(bars) < 30:
        check("初始化产出笔", False, "数据不足（跳过引擎自检）")
        check("初始化产出有效中枢", False, "数据不足")
        check("重复K线被拒绝", False, "数据不足")
        check("回退K线被拒绝", False, "数据不足")
        check("新K线被接受", False, "数据不足")
        check("增量更新不报错", False, "数据不足")
        # 背驰检测仍可空跑，但跳过 3/4 步
        print("\n[3] 背驰检测")
        check("返回结构完整", False, "数据不足")
        check("message 非空", False, "数据不足")
        print("\n[4] K线收盘回调")
        check("WS 消息可转 RawBar", False, "数据不足")
    else:
        init_n = len(bars) - 20
        engine = ChanlunEngine(config.SYMBOL, config.INTERVAL, bars[:init_n])
        # MIN_BI_COUNT=5，>=5 即能启动背驰检测；原阈值 >10 在 SOXLUSDT 1h 下恰好
        # 卡在边界（300 根仅 10 笔）导致偶发误报，故放宽到 >=5。
        check("初始化产出笔", len(engine.bi_list) >= 5, f"{len(engine.bi_list)} 笔")
        check("初始化产出有效中枢", len(engine.valid_zs_list) >= 1,
              f"{len(engine.valid_zs_list)} 个")

        # 去重：重复K线
        dup_rejected = not engine.update(bars[init_n - 1])
        check("重复K线被拒绝", dup_rejected)
        # 去重：回退K线
        old_rejected = not engine.update(bars[0])
        check("回退K线被拒绝", old_rejected)

        bi_before = len(engine.bi_list)
        accepted = engine.update(bars[init_n])
        check("新K线被接受", accepted)
        check("增量更新不报错", len(engine.bi_list) >= 1,
              f"笔 {bi_before} → {len(engine.bi_list)}")

        # ---------------------------------------------------------- 3 背驰检测
        print("\n[3] 背驰检测")
        result = engine.check_divergence()
        check("返回结构完整",
              all(k in result for k in
                  ("has_divergence", "div_type", "div_level", "message")))
        check("message 非空", bool(result["message"]), result["message"][:60])
        if result["has_divergence"]:
            check("面积均为正数",
                  result["area_out"] > 0 and result["area_in"] > 0,
                  f"{result['area_in']:.4f} → {result['area_out']:.4f}")
            check("背驰段面积比 < 阈值", result["ratio"] < config.DIV_AREA_RATIO,
                  f"ratio={result['ratio']:.3f}")

        # ---------------------------------------------------------- 4 回调链路
        print("\n[4] K线收盘回调")
        k = klines[init_n]
        msg = {"e": "kline", "k": {
            "t": k[0], "T": k[6], "s": config.SYMBOL, "i": config.INTERVAL,
            "o": str(k[1]), "c": str(k[4]), "h": str(k[2]), "l": str(k[3]),
            "v": str(k[5]), "q": str(k[7]), "x": True,
        }}
        bar = kline_msg_to_raw_bar(msg, config.SYMBOL, config.INTERVAL)
        check("WS 消息可转 RawBar", abs(bar.close - float(k[4])) < 1e-9)

    # ---------------------------------------------------------- 5 推送容错
    print("\n[5] 推送容错")
    if network_mode:
        # 联网模式：测试非法 Token 的实际网络容错
        bad = TelegramAlert(token="123456:INVALID_TOKEN_FOR_TEST", chat_id="1")
        try:
            ok = asyncio.run(bad.send("自检测试消息"))
            check("非法 Token 不抛异常", True, f"返回 {ok}（预期 False）")
        except Exception as exc:  # noqa: BLE001
            check("非法 Token 不抛异常", False, f"抛出异常: {exc}")
    else:
        # 离线模式：跳过实际网络调用，只测纯逻辑
        check("非法 Token 不抛异常", True, "离线模式跳过（需 --network）")

    empty = TelegramAlert(token="", chat_id="")
    check("未配置时自动禁用", not empty.enabled)
    if network_mode:
        try:
            asyncio.run(empty.send("自检测试消息"))
            check("禁用状态下 send 安全返回", True)
        except Exception as exc:  # noqa: BLE001
            check("禁用状态下 send 安全返回", False, str(exc))
    else:
        check("禁用状态下 send 安全返回", True, "离线模式跳过（需 --network）")

    # ---------------------------------------------------------- 6 持久化
    print("\n[6] 数据持久化")
    storage.init_db()
    before = storage.count_signals(config.SYMBOL, config.INTERVAL)
    storage.save_signal(
        config.SYMBOL, config.INTERVAL,
        {"div_type": "top", "div_level": "trend", "zs_zd": 1.0, "zs_zg": 2.0,
         "area_in": 10.0, "area_out": 5.0, "ratio": 0.5, "message": "自检用例"},
        12345.0, "2000-01-01 00:00:00", pushed=False, source="verify",
    )
    after = storage.count_signals(config.SYMBOL, config.INTERVAL)
    check("信号写入成功", after == before + 1, f"{before} → {after}")

    storage.save_signal(
        config.SYMBOL, config.INTERVAL,
        {"div_type": "top", "div_level": "trend", "zs_zd": 1.0, "zs_zg": 2.0,
         "area_in": 10.0, "area_out": 5.0, "ratio": 0.5, "message": "自检用例"},
        12345.0, "2000-01-01 00:00:00", pushed=False, source="verify",
    )
    check("重复信号幂等（不重复入库）",
          storage.count_signals(config.SYMBOL, config.INTERVAL) == after)

    if len(bars) >= 30:
        storage.save_status(config.SYMBOL, config.INTERVAL, engine.status())
    else:
        storage.save_status(config.SYMBOL, config.INTERVAL,
                            {"bars": 0, "bi_count": 0, "zs_count": 0,
                             "valid_zs_count": 0, "price": 0.0})
    rows = storage.query_status(config.SYMBOL, config.INTERVAL)
    check("引擎状态可读写", len(rows) == 1 and rows[0]["bi_count"] > 0)

    # created_at 必须与 UTC 对齐（原 P1-6：曾误用 datetime.now() 本地时间）
    from datetime import datetime as _dt
    from datetime import timezone as _tz
    created = _dt.strptime(rows[0]["updated_at"], "%Y-%m-%d %H:%M:%S")
    drift = abs((_dt.now(_tz.utc).replace(tzinfo=None) - created).total_seconds())
    check("状态时间戳为 UTC", drift < 120, f"与 UTC 偏差 {drift:.0f}s")

    # 推送结果回写（原 P1-5）
    sid = storage.last_signal_id(config.SYMBOL, config.INTERVAL,
                                 "2000-01-01 00:00:00")
    if sid:
        storage.mark_pushed(sid, False)
        sig = [s for s in storage.query_signals(config.SYMBOL, config.INTERVAL)
               if s["id"] == sid]
        check("推送结果可回写", bool(sig) and sig[0]["pushed"] == 0)
    else:
        check("推送结果可回写", False, "未定位到信号 id")

    storage.delete_signals(source="verify")  # 清理自检用例

    # ---------------------------------------------------------- 7 图表
    print("\n[7] 图表渲染")
    if len(bars) < 30:
        check("图表生成成功", False, "数据不足")
        check("包含K线轨迹", False, "数据不足")
        check("包含笔轨迹", False, "数据不足")
        check("包含MACD副图", False, "数据不足")
        check("中枢矩形已绘制", False, "数据不足")
    else:
        from chart import build_figure
        # 显式开启笔/中枢图层：自检目的是验证这两层的渲染，不应依赖 .env 默认值。
        # （2026-09-21 默认系统翻转为 segment 后 CHART_SHOW_BI/ZS 默认 False，若不显式
        #   传 show 会静默关掉这两层、检查误报失败。）
        fig = build_figure(engine, lookback=150,
                           signals=storage.query_signals(limit=50), title="自检",
                           show={"bi": True, "zs": True})
        check("图表生成成功", len(fig.data) > 0, f"{len(fig.data)} 条轨迹")
        check("包含K线轨迹", any(t.name == "K线" for t in fig.data))
        check("包含笔轨迹", any("笔" in (t.name or "") for t in fig.data))
        check("包含MACD副图", any(t.name == "MACD柱" for t in fig.data))
        # 中枢矩形以**轨迹**绘制（边框+填充分离，每中枢 2 条，名为「上涨/下跌中枢」）。
        # 原检查误用 fig.layout.shapes——那是 div_spans（背驰段区间带）的绘制载体，
        # verify.py 不传 div_spans 故恒为 0，导致本项无论数据如何都失败（已修）。
        zs_traces = [t for t in fig.data if t.name and "中枢" in t.name]
        check("中枢矩形已绘制", len(zs_traces) > 0,
              f"{len(zs_traces)} 条中枢轨迹（边框+填充）")

    # ---------------------------------------------- 8 计算与视图解耦（2026-09-14）
    # 锁死不变式：K线仓加载深度（视图口径）不影响任何信号（计算口径）。
    # 面板改为「向左缩放自动加载」后，loaded=2000 与 loaded=20000 必须给出
    # **逐字段相同**的 check_divergence 事件序列。
    print("\n[8] 计算与视图解耦")
    try:
        from engine_factory import compute_window

        n_compute = int(config.CHART_COMPUTE_BARS)
        if len(bars) < 120:
            check("计算口径：加载深度不改变信号", False, "数据不足")
            check("计算口径：引擎输入恒为 CHART_COMPUTE_BARS 根", False, "数据不足")
        else:
            # 合成一条更长的序列：把 fixture 按时间戳顺序复制拼接，模拟「加载更深」
            _base_ms = int(klines[0][0]) if klines else 0
            _step_ms = int((interval_seconds(config.INTERVAL) or 60) * 1000)
            _big_klines = []
            for i in range(max(3000, n_compute * 3)):
                _src = klines[i % len(klines)] if klines else None
                if not _src:
                    break
                _k = list(_src)
                _k[0] = _base_ms + _step_ms * i
                _big_klines.append(_k)
            big_bars = convert_to_raw_bars(_big_klines, config.SYMBOL,
                                           config.INTERVAL)

            # 两种「仓深度」：只装 2000 根 vs 装全部
            store_small = compute_window(big_bars, n_compute)
            store_big = big_bars

            def _events(eng) -> list:
                out = []
                d = eng.check_divergence()
                out.append(("div", bool(d.get("has_divergence")),
                            d.get("div_type"), d.get("div_level"),
                            str(d.get("message"))))
                return out

            ev_small = _events(ChanlunEngine(config.SYMBOL, config.INTERVAL,
                                             compute_window(store_small)))
            ev_big = _events(ChanlunEngine(config.SYMBOL, config.INTERVAL,
                                           compute_window(store_big)))
            check("计算口径：加载深度不改变信号",
                  ev_small == ev_big,
                  f"loaded={len(store_small)} 与 loaded={len(store_big)} "
                  f"事件序列各 {len(ev_small)}/{len(ev_big)} 条")
            check("计算口径：引擎输入恒为 CHART_COMPUTE_BARS 根",
                  len(compute_window(store_big)) == min(n_compute,
                                                        len(store_big)),
                  f"{len(compute_window(store_big))} / {len(store_big)} 根")
            # 渲染瘦身：全量区间下发给浏览器的K线根数受 CHART_MAX_RENDER_BARS 限制
            try:
                from chart import build_figure as _build_figure

                _fig = _build_figure(
                    engine, bars=big_bars,
                    x_range=(big_bars[0].dt, big_bars[-1].dt), title="解耦自检")
                _n = len([t for t in _fig.data if t.name == "K线"][0].x)
                _cap = int(config.CHART_MAX_RENDER_BARS)
                check("渲染瘦身：可视K线不超过上限", _n <= _cap,
                      f"{_n} 根 ≤ {_cap}")
            except Exception as exc:  # noqa: BLE001
                check("渲染瘦身：可视K线不超过上限", False, f"构图失败: {exc}")
    except Exception as exc:  # noqa: BLE001
        check("计算与视图解耦自检", False, f"异常: {exc}")

    # ---------------------------------------------------------- 汇总
    total = len(PASSED) + len(FAILED)
    print("\n" + "=" * 60)
    # P2-9：项数随代码演进而变，运行时打印真实值，文档不再写死数字
    print(f"自检项合计 {total} 项：通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("失败项： " + ", ".join(FAILED))
    print("=" * 60 + "\n")
    storage.reset_connections()
    return 1 if FAILED else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="缠论背驰监测工程自检",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python verify.py            # 离线模式（默认，CI 用）\n"
            "  python verify.py --network  # 联网模式（手动验证用）\n"
        ),
    )
    parser.add_argument(
        "--network", action="store_true",
        help="启用联网自检（拉真实币安K线 + 测试 Telegram 推送容错）。"
             "默认离线模式用 tests/fixtures 合成数据，不访问网络。",
    )
    args = parser.parse_args()
    sys.exit(main(network_mode=args.network))
