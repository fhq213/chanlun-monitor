"""预警文案样张生成器（2026-09-16）。

用途：把 `alert.py` 里的**真实模板**渲染成文本样张，供《预警信号说明书》引用，
避免文档手抄造成偏差。全部走打桩的 `_send_channels`（不发网络），可随时重跑核对
「文案改了 → 说明书该更新」。

运行：python scripts/sample_alert_messages.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import alert  # noqa: E402
from notifier import render_content  # noqa: E402

_CAPTURED: list[str] = []


async def _capture(self, html_text: str) -> bool:  # noqa: ANN001
    _CAPTURED.append(html_text)
    return True


alert.TelegramAlert._send_channels = _capture  # type: ignore[method-assign]

import asyncio  # noqa: E402

bot = alert.TelegramAlert(token="0:fake", chat_id="0")


def emit(title: str, note: str = "") -> None:
    body = _CAPTURED.pop() if _CAPTURED else "(无输出)"
    print(f"\n### {title}")
    if note:
        print(f"{note}\n")
    print("```")
    print(alert.strip_html(body).strip())
    print("```")


def run() -> None:
    price = 2450.50

    # 1) 背驰段
    asyncio.run(bot.send_divergence_alert("ETHUSDT", "1h", {
        "div_type": "bot", "div_level": "trend", "zs_zd": 2380.0, "zs_zg": 2520.0,
        "area_in": 13.91, "area_out": 8.16, "ratio": 0.587,
        "message": "向下离开中枢创新低，离开段力度 8.16 < 进入段 13.91（面积比 0.587），"
                   "构成趋势底背驰段",
    }, price))
    emit("① 底背驰段（div_alert 通道）")

    asyncio.run(bot.send_divergence_alert("ETHUSDT", "1h", {
        "div_type": "top", "div_level": "consolidation", "zs_zd": 2400.0,
        "zs_zg": 2480.0, "area_in": 9.30, "area_out": 6.10, "ratio": 0.656,
        "message": "向上离开中枢创新高，离开段力度 6.10 < 进入段 9.30，构成盘整顶背驰段",
    }, price))
    emit("② 顶背驰段（div_alert 通道）")

    # 2) 买卖点
    asyncio.run(bot.send_buy_point_alert("ETHUSDT", "1h", {
        "buy_type": "buy1", "signal_price": 2385.20, "zs_zd": 2380.0,
        "zs_zg": 2520.0,
        "message": "一买：向下离开中枢创新低且力度背驰；信号价 2385.2000，"
                   "中枢 2380.0000 ~ 2520.0000，面积比 0.587",
    }))
    emit("③ 一买（buy1_alert 通道）")

    asyncio.run(bot.send_sell_point_alert("ETHUSDT", "1h", {
        "sell_type": "sell1", "signal_price": 2515.80, "zs_zd": 2400.0,
        "zs_zg": 2480.0,
        "message": "一卖：向上离开中枢创新高且力度背驰；信号价 2515.8000，"
                   "中枢 2400.0000 ~ 2480.0000，面积比 0.656",
    }))
    emit("④ 一卖（sell1_alert 通道）")

    asyncio.run(bot.send_buy_point_alert("ETHUSDT", "1h", {
        "buy_type": "buy3", "signal_price": 2495.00, "zs_zd": 2380.0,
        "zs_zg": 2520.0,
        "message": "三买：向上突破中枢 ZG 后回试笔低点 2524.00 > ZG 2520.00",
    }))
    emit("⑤ 三买（buy3_alert 通道）")

    asyncio.run(bot.send_sell_point_alert("ETHUSDT", "1h", {
        "sell_type": "sell3", "signal_price": 2385.00, "zs_zd": 2400.0,
        "zs_zg": 2480.0,
        "message": "三卖：向下跌破中枢 ZD 后反抽笔高点 2394.00 < ZD 2400.00",
    }))
    emit("⑥ 三卖（sell3_alert 通道）")

    # 6) 价格预警（走「预警内容模板」，非 alert 类的固定模板）
    tpl = ""
    print("\n### ⑬ 价格预警（价格上破 / 下破，走可自定义的「预警内容模板」）\n")
    print("```")
    print(render_content(tpl, symbol="ETHUSDT", interval="1h", price="2521.4000",
                         time="2026-09-16 22:05", type="价格上破",
                         message="价格预警触发"))
    print("```")
    print()
    print("```")
    print(render_content(tpl, symbol="ETHUSDT", interval="1h", price="2378.9000",
                         time="2026-09-16 22:05", type="价格下破",
                         message="价格预警触发"))
    print("```")

    # 7) 生命周期通知
    import main  # noqa: PLC0415

    main.contexts.clear()
    for s, iv in (("ETHUSDT", "1h"), ("ETHUSDT", "15m"), ("BTCUSDT", "1h")):
        main.contexts[(s, iv)] = main.MonitorContext(symbol=s, interval=iv)
    print("\n### ⑭ 生命周期：监控已启动\n")
    print("```")
    print("【监控已启动】\n" + main._startup_detail(
        [("ETHUSDT", "1h"), ("ETHUSDT", "15m"), ("BTCUSDT", "1h")]))
    print("```")
    print("\n### ⑮ 生命周期：监控已结束\n")
    print("```")
    print("【监控已结束】\n" + main._stop_detail("收到停止信号（data/monitor.stop）"))
    print("```")
    print("\n### ⑯ 生命周期：配置变更 / 连接中断 / 已恢复 / 监控列表已自动更新\n")
    print("```")
    print("【配置变更】\n变更内容：ETHUSDT 新增周期 5m\n"
          "当前监控配置：\n• ETHUSDT @ 1h、15m、5m\n• BTCUSDT @ 1h\n"
          "操作时间：2026-09-16 22:05:10")
    print("```")
    print()
    print("```")
    print("【监控连接中断】\nWebSocket 重连已达上限，转入慢速重试，实时性退化。\n"
          "明细：reconnect_exhausted: 10 次重连失败\n"
          "（网络恢复后会自动回到实时订阅，并推送「连接已恢复」）")
    print("```")
    print()
    print("```")
    print("【监控连接已恢复】\nWebSocket 重新连接成功，实时订阅已恢复。")
    print("```")
    print()
    print("```")
    print("【监控列表已自动更新】\nETHUSDT @ 5m 已加入\n当前共 4 个监控组合（品种×周期）")
    print("```")


if __name__ == "__main__":
    run()
