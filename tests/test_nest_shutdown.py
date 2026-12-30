"""停机窗口：线程池已关闭时，收盘回调投递后台任务不得抛异常/刷 ERROR。

2026-11-20 日志审计：监控重启时 `_EXEC.submit` 抛
`RuntimeError: cannot schedule new futures after shutdown`，被外层
`except Exception` 记成 ERROR + 完整堆栈（实测 149 次）。
"""
from __future__ import annotations

import nest_trigger


class _DeadExec:
    """模拟已 shutdown 的线程池。"""

    def submit(self, *_a, **_k):
        raise RuntimeError('cannot schedule new futures after shutdown')


def test_submit_after_shutdown_is_silent(monkeypatch):
    monkeypatch.setattr(nest_trigger.config, "NEST_POINT_ENABLED", True, raising=False)
    monkeypatch.setattr(nest_trigger, "_evaluate", lambda *a, **k: None)
    monkeypatch.setattr(nest_trigger, "_EXEC", _DeadExec())
    logged = []
    monkeypatch.setattr(nest_trigger.logger, "exception",
                        lambda *a, **k: logged.append(a))
    # 不得抛异常，也不得记 exception
    nest_trigger.on_bar_close("BTCUSDT", "15m", engine=object(), bars_of=lambda iv: [])
    assert logged == [], logged


def test_evaluate_error_still_logged(monkeypatch):
    """其它异常仍要走 exception 日志（不能顺手把真故障也吞掉）。"""
    def _boom(*_a, **_k):
        raise ValueError("结构评估炸了")

    monkeypatch.setattr(nest_trigger, "_evaluate", _boom)
    logged = []
    monkeypatch.setattr(nest_trigger.logger, "exception",
                        lambda *a, **k: logged.append(a))
    nest_trigger.on_bar_close("BTCUSDT", "15m", engine=object(), bars_of=None)
    assert logged, "非 shutdown 异常必须继续记 exception"
