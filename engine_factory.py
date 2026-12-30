"""缠论引擎构建的统一入口（P2-4 去重）。

「拉K线 → 剔除未收盘 → 转 RawBar → 建 ChanlunEngine」这套样板原先分散在
main.py:192 / web.py:683 / verify.py:58 / main.py:710 四处，参数（timeout、
retries、最小根数）各不相同，改一处漏三处。统一收敛到这里。
"""
from __future__ import annotations

import config
from chanlun_engine import ChanlunEngine
from data_feed import (
    DataFeedError,
    convert_to_raw_bars,
    drop_unclosed,
    fetch_klines,
)
from logger import get_logger

logger = get_logger("engine_factory")

# 建引擎所需的最小已收盘K线数（少于此数无法可靠识别笔）。
# P2-23：上提到 config.ENGINE_MIN_BARS（默认 50），运维可调。
MIN_BARS = config.ENGINE_MIN_BARS


def compute_window(bars: list, n: int | None = None) -> list:
    """**计算口径**（2026-09-14）：取序列最后 n 根作为引擎唯一输入。

    面板把「视图」与「计算」解耦：K线仓可随缩放加载上万根，但引擎恒定只吃
    最后 CHART_COMPUTE_BARS 根（以「现在」为锚）。于是加载深度、缩放位置
    **都不会改变任何信号**，与监控进程（main.py）的推送口径一致。

    纯函数、无 streamlit 依赖，便于自检/单测直接锁定该不变式。
    """
    n = int(n if n is not None else config.CHART_COMPUTE_BARS)
    if n <= 0:
        return list(bars)
    return list(bars)[-n:] if len(bars) > n else list(bars)


def fetch_bars(
    symbol: str,
    interval: str,
    limit: int | None = None,
    *,
    timeout: int = 15,
    retries: int = 3,
    min_bars: int = MIN_BARS,
) -> list:
    """拉历史K线并转为 RawBar 列表（**不建引擎**）。

    C3（2026-09-11）：从 build_engine 拆出「取数」环节，供面板做跨会话只读缓存
    （web.get_shared_bars）。RawBar 是不可变 dataclass，缓存后多会话共享引用安全；
    引擎构建（build_engine_from_bars）每渲染单独做，避免共享可变状态污染。
    """
    limit = limit or config.HISTORY_LIMIT
    klines = drop_unclosed(fetch_klines(symbol, interval, limit,
                                        timeout=timeout, retries=retries),
                           interval=interval)
    if len(klines) < min_bars:
        raise DataFeedError(
            f"历史K线不足（仅 {len(klines)} 根，已剔除未收盘），"
            f"至少需要 {min_bars} 根才能识别笔"
        )
    return convert_to_raw_bars(klines, symbol, interval)


def build_engine_from_bars(symbol: str, interval: str, bars: list) -> ChanlunEngine:
    """从已有 RawBar 列表构建缠论引擎（**不取数**）。

    C3（2026-09-11）：面板每渲染调用本函数得到**全新引擎实例**——
      - buy1_fired / sell1_fired 去重锁恒为初始 False → 买点/卖点稳定显示，
        修掉「刷新一下买点就没了」（原共享引擎被首次渲染消费掉锁）；
      - 每会话/每渲染独立，无跨标签页信号污染；
      - check_divergence 幂等（引擎文档 L695 保证「同一根K线重复调用结果一致」），
        且 decayed/peak_bar_delta 均由当前离开段的 deltas 现场算出（L815-821），
        故重建引擎的判定结果与持久引擎**完全一致**；
      - 监控进程 main.py 的持久引擎 + 推送去重锁完全不受影响（仍走 build_engine）。

    成本：CZSC 构建 ~10ms（1000 根实测基线），远小于原 refresh_engine 每渲染
    ~1.5s 网络往返。
    """
    if not bars:
        raise DataFeedError(f"K线为空，无法构建引擎: {symbol} {interval}")
    engine = ChanlunEngine(symbol, interval, list(bars))
    logger.info(
        "引擎就绪: %s %s | 笔 %d | 中枢 %d（有效 %d）| 最后K线 %s",
        symbol, interval, len(engine.bi_list), len(engine.zs_list),
        len(engine.valid_zs_list), engine.last_dt,
    )
    return engine


def build_engine(
    symbol: str,
    interval: str,
    limit: int | None = None,
    *,
    timeout: int = 15,
    retries: int = 3,
    min_bars: int = MIN_BARS,
) -> ChanlunEngine:
    """拉历史K线并构建缠论引擎（全量）= fetch_bars + build_engine_from_bars。

    面板路径应传较短 timeout / retries，避免代理异常时整页长时间转圈；
    监控进程用默认值保证健壮。

    C3（2026-09-11）：本函数行为不变（监控进程 main.py 仍用它建持久引擎）；
    面板改用 fetch_bars（缓存）+ build_engine_from_bars（每渲染重建）的组合。
    """
    bars = fetch_bars(symbol, interval, limit,
                      timeout=timeout, retries=retries, min_bars=min_bars)
    return build_engine_from_bars(symbol, interval, bars)


def update_engine(
    engine: ChanlunEngine,
    symbol: str,
    interval: str,
    limit: int = 5,
    *,
    timeout: int = 10,
    retries: int = 1,
) -> int:
    """把最新K线增量喂进已有引擎，返回实际新增根数。

    用于面板等高频路径：引擎重建实测仅 13.5ms/1000根，真正的成本在
    每次全量拉 1000 根的网络往返。这里只拉最后几根做 O(1) 增量（0.05ms/根）。
    返回：新增根数（0 = 无新K线），-1 = 拉取失败（调用方应回退全量重建）。
    """
    try:
        klines = drop_unclosed(fetch_klines(symbol, interval, limit,
                                            timeout=timeout, retries=retries),
                               interval=interval)
    except Exception as exc:  # noqa: BLE001
        logger.debug("增量拉K线失败（将回退全量重建）: %s", exc)
        return -1
    if not klines:
        return -1
    bars = convert_to_raw_bars(klines, symbol, interval)
    added = 0
    for bar in bars:
        try:
            if engine.update(bar):
                added += 1
        except Exception as exc:  # noqa: BLE001
            logger.debug("增量更新失败（%s）: %s", bar.dt, exc)
            return -1
    return added
