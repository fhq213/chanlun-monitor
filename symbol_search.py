"""标的关键字检索（P2-M2 第一步：多关键字 AND + 分级打分，2026-09-15）。

替代面板顶部栏原先的 `[s for s in all_symbols if query in s] + [:200]`——
那种实现只能整串包含匹配、按字典序截断，宽关键字（如 `BTC`）排在后面的品种
被**静默吞掉**，也搜不到计价币、去乘数前缀和别名。

规则（纯函数，无 Streamlit / 网络依赖，便于离线单测）：

1. **分词 AND**：空格 / `,` / `，` / `、` / `/` 分隔，**每个 token 都必须命中**，
   全部大小写不敏感。`ETH USDT` ＝ 既含 ETH 又含 USDT，而不是「ETHUSDT」整串。
2. **检索键**（一个标的多个键，取最高分）：代码 `BTCUSDT`（＝base+quote，所以
   搜 `USDC` 这类计价币是走「代码包含」档命中 `ETHUSDC`）、base `BTC`、
   **去乘数前缀**（币安的 `1000PEPE` → 额外键 `PEPE`）、以及**中文/简称词表**
   （`resources/symbol_aliases.json`，由 `load_symbol_aliases()` 按 mtime 缓存加载；
   币安接口不提供中文名，词表自带。词表缺失或写坏时自动退化为「没有别名这一层」，
   检索照常工作，不抛异常）。
3. **分级打分**：精确 > 代码前缀 > base/别名前缀 > 代码包含 > base/别名包含 >
   编辑距离≤1 模糊。排序优先级是
   **分级分数 > 本市场主流计价币(+6) > 24h 成交额 > 代码长度 > 字典序**，
   后三者只在**同级**里当裁判（高量的弱命中永远挤不掉精确级命中），
   这样每次渲染顺序稳定、且不会把「没量的僵尸代码」顶到前面。
4. **不再静默截断**：`search()` 返回全量命中数 `total` 与排序后前 `limit` 条，
   由调用方明示「还有 N 个匹配，继续输入缩小范围」。

刻意不做（留给后续）：键盘上下键自绘联想弹层（P3）。
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

log = logging.getLogger("chanlun.symbol_search")

# 分隔符：空格/制表 + 中英文逗号顿号斜杠（用户会顺手打这些）
_SEPARATORS = " \t,，、/|"

# 币安永续常见的乘数前缀（1000PEPE / 100000SATS / 1000000BOB 等）：
# 检索键的做法是「剥掉 base 前导数字」，因此无需枚举具体倍数。
_MULT_PREFIX = re.compile(r"^\d+")

# 模糊匹配（编辑距离≤1）只对足够长的 token 开：3 个字符以下容错即误报
_FUZZY_MIN_LEN = 4

# 各分级分值（差距拉开，便于「精确 > 前缀 > 包含 > 模糊」稳定排序）
# 同级并列时再依次轮到：主流计价币(+6) → 24h 成交额 → 代码长度 → 字典序
_SCORE = {
    "exact": 100,        # token 与某个检索键完全相等
    "sym_prefix": 90,    # 代码前缀（搜 BTC → BTCUSDT）
    "key_prefix": 80,    # base/别名前缀
    "sym_contains": 70,  # 代码包含（搜 BTC → LBTCUSDT；搜 USDC 也走这档命中 ETHUSDC）
    "key_contains": 60,  # base/别名包含
    "fuzzy": 40,         # 编辑距离≤1
    "quote_pref": 6,     # 主计价币加权：低于任何分级，只在同分并列时打破平手
}


@dataclass(frozen=True)
class SearchableSymbol:
    """检索用的最小标的信息（`data_feed.SymbolInfo` 的子集，测试可直接构造）。"""
    symbol: str
    base: str = ""
    quote: str = ""
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class SearchResult:
    """一次检索的结果：排序后的前 limit 条 + 全量命中数（用于「还有 N 个」提示）。"""
    matches: tuple[str, ...]
    total: int

    @property
    def hidden(self) -> int:
        """被 limit 截掉、但确实命中的条数。"""
        return max(0, self.total - len(self.matches))


def tokenize(query: str) -> tuple[str, ...]:
    """关键字 → token 元组：按分隔符拆分、大写、去空、按出现顺序去重。"""
    if not query:
        return ()
    flat = query.upper().replace("\n", " ")
    for sep in _SEPARATORS:
        if sep != " ":
            flat = flat.replace(sep, " ")
    out: list[str] = []
    for tok in flat.split():
        tok = tok.strip()
        if tok and tok not in out:
            out.append(tok)
    return tuple(out)


def strip_multiplier(base: str) -> str:
    """`1000PEPE` → `PEPE`：剥掉前导数字，让搜 `PEPE` 也能命中乘数合约。

    纯数字的 base（如 `1000000` 这类异常数据）原样返回，避免退化成空键后
    与任意 token 相配。
    """
    stripped = _MULT_PREFIX.sub("", base or "")
    return stripped or (base or "")


def _within_one_edit(a: str, b: str) -> bool:
    """编辑距离≤1（插入/删除/替换各一次）。长度差 >1 直接否。"""
    if abs(len(a) - len(b)) > 1:
        return False
    if a == b:
        return True
    # 保证 a 是较短者，简化逐位比较
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    if len(a) == len(b):
        return a[i + 1:] == b[i + 1:]      # 等长 → 只能是「替换一个字符」
    return a[i:] == b[i + 1:]               # 差一位 → 插入/删除一个字符


def _search_keys(item: SearchableSymbol) -> tuple[tuple[str, str], ...]:
    """一个标的的全部检索键 `(键, 种类)`；种类 ∈ symbol/base/alias（大写、去重）。"""
    sym = (item.symbol or "").upper()
    base = (item.base or "").upper()
    pairs: list[tuple[str, str]] = [(sym, "symbol")] if sym else []
    if base:
        pairs.append((base, "base"))
        stripped = strip_multiplier(base)
        if stripped and stripped != base:
            pairs.append((stripped, "base"))
    pairs.extend((str(a).upper(), "alias") for a in item.aliases if a)
    seen: set[str] = set()
    return tuple(p for p in pairs if p[0] not in seen and not seen.add(p[0]))


def _score_token(token: str, keys: tuple[tuple[str, str], ...]) -> int:
    """单个 token 在某个标的最多能拿到的分级分；0 ＝ 未命中。

    精确 100 > 代码前缀 90 > base/别名前缀 80 > 代码包含 70 > base/别名包含 60 > 模糊 40
    """
    best = 0
    for key, kind in keys:
        if key == token:
            return _SCORE["exact"]                       # 精确即最高，无需再看
        score = 0
        if key.startswith(token):
            score = _SCORE["sym_prefix"] if kind == "symbol" else _SCORE["key_prefix"]
        if token in key:
            score = max(score, _SCORE["sym_contains"] if kind == "symbol"
                        else _SCORE["key_contains"])
        if len(token) >= _FUZZY_MIN_LEN and _within_one_edit(token, key):
            score = max(score, _SCORE["fuzzy"])
        best = max(best, score)
    return best


def make_item(symbol: str, *, base: str = "", quote: str = "",
              aliases: Iterable[str] = ()) -> SearchableSymbol:
    """便捷构造（测试/面板通用）。base 缺省时按 quote 反推，仅作兜底。"""
    base_u = (base or "").upper()
    quote_u = (quote or "").upper()
    if not base_u and quote_u and symbol.upper().endswith(quote_u):
        base_u = symbol.upper()[: -len(quote_u)]
    return SearchableSymbol(symbol=symbol.upper(), base=base_u, quote=quote_u,
                            aliases=tuple(str(a).upper() for a in aliases if a))


def _alias_keys(symbol: str, base: str,
                aliases: Mapping[str, Iterable[str]] | None) -> tuple[str, ...]:
    """别名表支持按完整代码、base 或**去乘数前缀的 base** 键入。

    词表按 `PEPE` 登记，也能作用于 `1000PEPEUSDT` 这类乘数合约。
    """
    if not aliases:
        return ()
    got: list[str] = []
    keys = [symbol, base]
    if base:
        keys.append(strip_multiplier(base))
    for key in keys:
        if not key:
            continue
        for a in aliases.get(key, ()) or ():
            if a:
                got.append(str(a).upper())
    seen: set[str] = set()
    return tuple(a for a in got if not (a in seen or seen.add(a)))


# 词表加载结果缓存：(路径, mtime) → 规范化后的别名表。每次渲染重读文件没必要。
_ALIAS_CACHE: dict[str, tuple[float, dict[str, tuple[str, ...]]]] = {}


def load_symbol_aliases(path: str) -> dict[str, tuple[str, ...]]:
    """读标的中文/简称词表（`resources/symbol_aliases.json`，可 .env 覆盖）。

    规范化：键与别名统一大写、去空、按出现顺序去重；丢弃含分隔符的别名
    （查询按分隔符分词，含分隔符的别名永远匹配不上，留着只会让人误以为生效）；
    下划线开头的键是文件内的说明文字，跳过。
    文件缺失/损坏 → 返回空表并告警：**绝不抛异常**，没有词表检索照常工作。
    """
    if not path or not os.path.isfile(path):
        return {}
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    cached = _ALIAS_CACHE.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("词表根节点必须是对象")
    except (OSError, ValueError) as exc:
        log.warning("标的名词表读取失败（%s），本次不启用中文/简称检索: %s", path, exc)
        return {}

    sep_chars = set(_SEPARATORS)
    table: dict[str, tuple[str, ...]] = {}
    dropped = 0
    for key, vals in raw.items():
        k = str(key).strip().upper()
        if not k or k.startswith("_"):
            continue
        if isinstance(vals, str):
            vals = [vals]
        if not isinstance(vals, (list, tuple)):
            dropped += 1
            continue
        out: list[str] = []
        for v in vals:
            a = str(v).strip().upper()
            if not a:
                continue
            if any(c in a for c in sep_chars):
                dropped += 1
                continue
            if a not in out:
                out.append(a)
        if out:
            table[k] = tuple(out)
    _ALIAS_CACHE[path] = (mtime, table)
    log.info("标的名词表已加载：%s 个键（%s 条别名，丢弃 %d 条含分隔符/非法项）",
             len(table), sum(len(v) for v in table.values()), dropped)
    return table


def rank_symbols(query: str, items: Iterable[SearchableSymbol], *,
                 aliases: Mapping[str, Iterable[str]] | None = None,
                 preferred_quote: str = "",
                 turnover: Mapping[str, float] | None = None,
                 ) -> list[tuple[str, int]]:
    """返回 (代码, 总分) 列表；AND 不满足者不出现。

    排序优先级：**分级分数 > 本市场主流计价(+6) > 24h 成交额 > 代码长度 > 字典序**。
    成交额只做**同分并列**的裁判，不参与打分——搜 `BTC` 时「精确」的 BTCUSDT 永远
    不该被某个高成交量的「包含级」弱命中挤掉；但同为精确命中的 GALAUSDT / GALABTC
    就该由谁更活跃决定先后。
    """
    tokens = tokenize(query)
    if not tokens:
        return []
    pref = (preferred_quote or "").upper()
    out: list[tuple[str, int]] = []
    for item in items:
        item = _with_aliases(item, aliases)
        keys = _search_keys(item)
        total = 0
        for tok in tokens:
            score = _score_token(tok, keys)
            if not score:
                total = 0
                break                       # AND：任一 token 未命中即淘汰
            total += score
        if total:
            if pref and (item.quote or "").upper() == pref:
                total += _SCORE["quote_pref"]
            out.append((item.symbol, total))
    out.sort(key=lambda x: (-x[1], -_vol_of(turnover, x[0]), len(x[0]), x[0]))
    return out


def _vol_of(turnover: Mapping[str, float] | None, symbol: str) -> float:
    """成交额查表（缺表/缺条目一律 0，等价于不参与这一级比较）。"""
    if not turnover:
        return 0.0
    try:
        return float(turnover.get(symbol) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def sort_by_activity(symbols: Iterable[str],
                     turnover: Mapping[str, float] | None) -> list[str]:
    """按 24h 成交额降序排（表里没有的排到最后、按字典序）——搜索框留空时的兜底顺序。"""
    return sorted(symbols, key=lambda s: (-_vol_of(turnover, s), s))


def _with_aliases(item: SearchableSymbol,
                  aliases: Mapping[str, Iterable[str]] | None) -> SearchableSymbol:
    """把外部别名表合并进条目（已带 aliases 的条目不重复注入）。"""
    if not aliases or item.aliases:
        return item
    extra = _alias_keys(item.symbol, item.base, aliases)
    return SearchableSymbol(symbol=item.symbol, base=item.base, quote=item.quote,
                            aliases=extra) if extra else item


def search(query: str, items: Iterable[SearchableSymbol], *,
           aliases: Mapping[str, Iterable[str]] | None = None,
           limit: int = 300,
           preferred_quote: str = "",
           turnover: Mapping[str, float] | None = None) -> SearchResult:
    """面板入口：关键字 + 标的集合 → 排序后前 limit 条与全量命中数。

    `items` 允许传 `data_feed.SymbolInfo`（鸭子类型：只需 symbol/base/quote 三字段）。
    `preferred_quote` / `turnover` 见 `rank_symbols`：同分并列时依次由主流计价币、
    24h 成交额决定先后。
    """
    norm: list[SearchableSymbol] = []
    for it in items:
        if isinstance(it, SearchableSymbol):
            norm.append(it)
        else:
            norm.append(make_item(getattr(it, "symbol", ""),
                                  base=getattr(it, "base", ""),
                                  quote=getattr(it, "quote", "")))
    ranked = rank_symbols(query, norm, aliases=aliases,
                          preferred_quote=preferred_quote, turnover=turnover)
    symbols = [sym for sym, _score in ranked]
    if limit > 0:
        symbols = symbols[:limit]
    return SearchResult(matches=tuple(symbols), total=len(ranked))
