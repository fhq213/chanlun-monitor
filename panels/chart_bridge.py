"""图表交互桥（2026-09-15 重构 v2）：前端主导交互 + 按需取数 + Y 轴自适应。

> ⚠️ DEPRECATED（2026-09-25，档2 改造 P4）：本模块是 **Plotly + Streamlit rerun** 组合下
> 为「缩放不卡、视图不丢」而写的一整套补丁（vue/xaxis.range 回写、need_more 取数、
> 四层视图恢复…）。当 `config.CHART_BACKEND = "lightweight"` 时，图表改由 `chartapi`
> 前端渲染 —— 缩放/平移/实时全部由前端自理，本模块**整条链路不再被调用**。
> 现阶段保留（`CHART_BACKEND` 默认仍是 `plotly`，可随时回滚）；P6 验收通过后归档到
> `docs/legacy/`。**不要在新代码里继续扩展它。**

## v2 关键修复：消灭「有/无 range」的属性跳变

v1 让 `resolve_view` 在**首次**返回默认视窗、之后返回 None，本意是「首次给个好看的
初始缩放」。但 Plotly.react 的属性合并语义是：**新 layout 里某属性不存在时，
若上一版存在，会被视为"移除该属性"** → `xaxis.range` 由 `[x0, x1]` 变成空
→ Plotly 回落 autorange → **用户视窗被复位到全量数据**。
时间点恰好是「页面加载 → 第一次自动刷新」，与用户反馈「自动刷新后依旧复位」完全吻合。

v2 的做法：**figure 的 `layout.xaxis.range` 永不写入**（Python 侧只保留一条
「前端明确说自己恢复不了」的兜底通道，且一旦启用就每次都写，不允许时有时无）。
因此：
  - 初始缩放 → 由前端 `applyDefaultView()` 在绑定时设置（纯前端 relayout）；
  - 「↺ 复位视图」→ Python 置 `_reset_pending`，前端收到后同样走 applyDefaultView；
  - 用户缩放/平移 → 前端自理；自动刷新时 figure 里没有 range 属性可撞，
    `uirevision` 稳定保留用户视图。

## v2 另外三个实现缺陷（都会让"保持视图"失效）

1. **`__selfChange` 布尔标志会卡死**：`Plotly.relayout` 返回的 promise 一旦不 settle
   （版本差异/元素被替换），标志永久为 true → 之后**所有**交互与自恢复都被跳过。
   改为**时间窗**判定 `isSelf()`（200ms），不依赖 promise。
2. **handler 累积**：`st.components.v1.html` 的 iframe 每次重载都会重跑 JS，
   旧实现只靠「桥实例序号」判断，于是每次 rerun 都**再挂一组**监听器，
   事件被重复处理（重复回传、重复 relayout）。改为重绑前先 `removeListener` 摘掉上一组。
3. **need_more 判据用错基准**：应基于「**已发送给前端的数据**最早时间」，
   而不是「K线仓里已加载的最早时间」——否则视窗还没到已发送数据的左缘，
   就会去拉更多历史（白拉 + 多余 rerun）。

## 为什么要重构

旧实现里**每一次缩放/平移都回传 Python 并触发一次完整 rerun**：
`relayout → 350ms 防抖 → setComponentValue → 整脚本 rerun → build_figure(211ms)
→ 序列化 182KB → 前端重绘`。用户连续缩放时这条链路被反复排队，
表现就是「缩放卡顿、帧率低」。而 rerun 后还要靠回写 xaxis.range 才能不丢视图，
回写本身又会覆盖用户交互 —— 形成一个自我打架的循环。

## 新架构：交互归前端，Python 只做「取数」

| 交互 | 处理方 | 是否 rerun |
|---|---|---|
| 缩放 / 平移 | 前端 Plotly 原生 | **否**（零开销） |
| Y 轴自适应（跟随可视区间） | 前端 `Plotly.relayout` | **否**（立即生效） |
| 双击锁定/解锁 Y 轴 | 前端立即生效 + 轻量上报持久化 | 是（仅为跨刷新记忆） |
| 拖动 Y 轴 → 转手动 | 前端 + 轻量上报 | 是（同上） |
| 逼近已加载最左端 → 取更早历史 | **Python** 拉数据 | 是（必须） |

**视图保持**用四层，从便宜到兜底：
  1. Plotly `uirevision`（正常情况：重发 figure 自动保留用户视图，零成本）；
  2. 前端 `plotly_react` 自检：发现视图被重置 → `Plotly.relayout` **在前端原地恢复**（零 rerun）；
  3. **会话级视窗记忆（2026-09-22 新增）**：用户视窗同时写入 `sessionStorage`
     （键 `chanlun.view.<symbol>|<interval>`），元素被 Streamlit 重建时按它恢复
     —— 修「看图时被顶回全景」：此前记忆只挂在图表 DOM 元素上，元素一重建就丢，
     前端退回默认视窗，而默认视窗恰是「已发送的全部K线」，视觉上就是跳全景；
  4. 前端拿不到 `Plotly.relayout` → 回传 `{view, restore}`，由 Python 写回 xaxis.range
     （这次 rerun 无法避免，但只在 uirevision 确实失效时才发生）。

Python 侧因此**默认不再回写 x 区间**（只在首次给默认视窗、复位、以及第 4 层兜底时写），
彻底摆脱「回写覆盖用户交互 → 再回写」的循环。

复位标志 `_reset_pending` 现带**原因**：`'user'`（点「↺ 复位视图」→ 连记忆一起清）
与 `'data'`（数据仓重装 → 先试同标的记忆，越界才回默认）。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import streamlit as st

import config
from intervals import interval_seconds
from logger import get_logger
from panels import data

logger = get_logger("panels.chart_bridge")

# 左缘触发加载的阈值：左缘距最早K线 < 视窗宽度 × 该比例 → 追加更早历史
_EDGE_TRIGGER_RATIO = 0.15

# Y 轴自适应模式
Y_MODE_AUTO = "auto"       # 默认：Y 轴跟随可视区间的最高/最低价
Y_MODE_LOCKED = "locked"   # 双击锁定：保持当前 Y 区间，不随缩放变化
Y_MODE_MANUAL = "manual"   # 用户拖动过 Y 轴 → 不再自动干预

_BRIDGE_JS = """
<script>
(function(){
  try {
    var P = window.parent, doc = P && P.document;
    if (!doc) return;

    // ---- Python 注入的配置（每次渲染更新；交互状态由前端自己持有）----
    // 2026-09-18（P2-7）：配置改为**一个 JSON 对象整体注入**（Python 侧 json.dumps），
    // 不再逐个把值拼进 JS 字符串字面量——后者一旦某个值是用户输入且含引号/反斜杠，
    // 就会提前闭合字符串，构成可注入面（当前值受白名单约束暂无可达路径，但要防将来）。
    var CFG = __CHANLUN_CFG__;
    P.__chanlunYMode   = CFG.ymode;                   // auto | locked | manual
    // ⚠️ 这里必须是「**已发送给浏览器**的数据最早时间」，不是「K线仓里已加载最早」。
    // 用错基准会让视窗还没到已发送数据的左缘就去拉历史（白拉 + 多余 rerun）。
    P.__chanlunRenderStart = CFG.renderStartMs;       // ms，null=未知
    P.__chanlunNoMore  = CFG.exhausted;               // true=已到最早历史
    var EDGE = CFG.edgeRatio;
    var DEFAULT_BARS = CFG.defaultBars;               // 初始视窗根数（前端自行设定）
    // RESET 取值：'' 无请求 / 'user' 用户点了「↺ 复位视图」/ 'data' 数据仓重装
    // （换标换周期、或会话重连后重建）—— 两者语义不同，见下方 bind()。
    var RESET = CFG.reset || '';
    // 视窗记忆的存储键：按 symbol|interval 分开，避免换标后把别的标的视窗套上来
    var VIEW_KEY = 'chanlun.view.' + (CFG.viewKey || 'default');

    function send(o){
      o.ts = Date.now();
      if (window.Streamlit && window.Streamlit.setComponentValue)
        window.Streamlit.setComponentValue(o);
    }
    function plotly(){
      try { return (P && P.Plotly) || window.Plotly || null; } catch(e){ return null; }
    }
    function findGd(){
      var els = doc.querySelectorAll('.js-plotly-plot');
      for (var i = els.length - 1; i >= 0; i--) {
        var el = els[i];
        if (el.data && el.data[0] && el.data[0].type === 'candlestick') return el;
      }
      return null;
    }
    function currentView(gd){
      var fl = gd._fullLayout || gd.layout || {};
      var xr = fl.xaxis && fl.xaxis.range;
      if (!xr) return null;
      var a = new Date(xr[0]).getTime(), b = new Date(xr[1]).getTime();
      if (!isFinite(a) || !isFinite(b) || b <= a) return null;
      return [a, b];
    }
    /* 可视区间内所有K线的最高/最低价（上下各留 5% 边距）——Y 轴自适应口径 */
    function visibleYRange(gd){
      var v = currentView(gd);
      if (!v) return null;
      var lo = v[0], hi = v[1], ymin = Infinity, ymax = -Infinity, n = 0;
      var t = gd.data[0];
      if (!t || !t.x) return null;
      for (var i = 0; i < t.x.length; i++) {
        var xt = new Date(t.x[i]).getTime();
        if (xt < lo || xt > hi) continue;
        if (t.low[i] < ymin) ymin = t.low[i];
        if (t.high[i] > ymax) ymax = t.high[i];
        n++;
      }
      if (!n || !(ymax > ymin)) return null;
      var pad = (ymax - ymin) * 0.05;
      return [ymin - pad, ymax + pad];
    }
    /* 自变更：我们自己调 relayout 也会触发 relayout 事件，必须跳过。
       用**时间窗**而不是布尔标志 —— 布尔标志依赖 relayout 返回的 promise settle，
       promise 不落地（版本差异/元素被替换）就会永久卡 true，之后所有交互与
       视图自恢复全被跳过（v1 实测过）。 */
    var selfPatchTs = 0;
    function isSelf(){ return Date.now() - selfPatchTs < 200; }
    function selfRelayout(gd, patch){
      var PL = plotly();
      if (!PL || !PL.relayout) return false;
      try {
        selfPatchTs = Date.now();
        var pr = PL.relayout(gd, patch);
        if (pr && pr.then) pr.then(function(){}, function(){});
        return true;
      } catch(e){ return false; }
    }
    /* 初始/复位视窗（纯前端设定 —— Python 侧永不写 xaxis.range，见模块 docstring）*/
    function applyDefaultView(gd){
      var t = gd.data && gd.data[0];
      if (!t || !t.x || t.x.length < 2) return;
      var end = new Date(t.x[t.x.length - 1]).getTime();
      var step = new Date(t.x[1]).getTime() - new Date(t.x[0]).getTime();
      if (!(step > 0) || !isFinite(end)) return;
      var span = step * (DEFAULT_BARS || 1000);
      gd.__userView = [end - span, end];
      saveStoredView(gd.__userView);
      selfRelayout(gd, {'xaxis.range': [end - span, end]});
    }
    /* ---- 用户视窗的会话级记忆（2026-09-22 修「看图时被顶回全景」）----
       原先用户视窗只记在图表 DOM 元素上（`gd.__userView`）。Streamlit 一旦**重建**
       该元素（自动刷新重发 figure、会话重连、图表前面元素数量变化导致位置键变化…），
       元素上的记忆随之消失 → bind() 判定「还没有用户视窗」→ 退回默认视窗；而默认
       视窗恰是「已发送的全部 K 线」，视觉上就是**跳回全景**。
       现改为同时写入会话存储（键含 symbol|interval），元素被重建时按存储恢复。 */
    function store(){
      try { return P.sessionStorage || null; } catch(e){ return null; }
    }
    function loadStoredView(){
      try {
        var s = store(); if (!s) return null;
        var raw = s.getItem(VIEW_KEY); if (!raw) return null;
        var v = JSON.parse(raw);
        if (!v || !isFinite(v[0]) || !isFinite(v[1]) || !(v[1] > v[0])) return null;
        return [Number(v[0]), Number(v[1])];
      } catch(e){ return null; }
    }
    function saveStoredView(v){
      if (!v || !isFinite(v[0]) || !isFinite(v[1]) || !(v[1] > v[0])) return;
      try { var s = store(); if (s) s.setItem(VIEW_KEY, JSON.stringify([v[0], v[1]])); }
      catch(e){}
    }
    function clearStoredView(){
      try { var s = store(); if (s) s.removeItem(VIEW_KEY); } catch(e){}
    }
    /* 记忆里的视窗是否仍落在**本次已发送数据**范围内：
       越界（换标后数据完全不同、或数据已被截短）→ 视为失效，改用默认视窗。 */
    function viewInData(gd, v){
      var t = gd.data && gd.data[0];
      if (!t || !t.x || t.x.length < 2) return false;
      var lo = new Date(t.x[0]).getTime();
      var hi = new Date(t.x[t.x.length - 1]).getTime();
      return v[1] > lo && v[0] < hi;
    }
    /* 自动 Y 轴：仅 auto 模式生效；x 一变化就重算，立即生效、零 rerun */
    function autoY(gd){
      if (P.__chanlunYMode !== 'auto') return;
      var r = visibleYRange(gd);
      if (r) selfRelayout(gd, {'yaxis.range': r});
    }
    /* 逼近最左端 → 请求更多历史（唯一会触发 Python rerun 的交互） */
    function maybeLoadMore(gd){
      if (P.__chanlunNoMore) return;
      var em = P.__chanlunRenderStart;   // 已发送数据的最早时间
      if (!em) return;
      var v = currentView(gd);
      if (!v) return;
      var span = v[1] - v[0];
      if (span <= 0) return;
      // 判据：视窗左缘**已经抵达/越过**已加载最早K线（或距它不足一个阈值带）。
      // ⚠️ 不要写成 `(em - v[0]) < span * EDGE` —— v[0] 在 em 右侧时该式恒为负、
      // 恒小于阈值，于是「任何缩放」都被判成「到最左端」→ 每次缩放都请求加载、
      // 每次都 rerun，既卡又白拉数据（2026-09-15 由 JS 用例发现）。
      if (v[0] <= em + span * EDGE) {
        if (Date.now() - (gd.__lastNeedMore || 0) > 4000) {   // 冷却，防连发
          gd.__lastNeedMore = Date.now();
          send({need_more: true});
        }
      }
    }
    /* Streamlit 重发 figure 之后：若用户视图被重置 → 先尝试前端恢复，再兜底上报 */
    function restoreIfReset(gd){
      if (!gd.__userView) return;
      setTimeout(function(){
        var v = currentView(gd);
        if (!v) return;
        var span = gd.__userView[1] - gd.__userView[0];
        var tol = Math.max(2000, span * 0.05);
        var moved = Math.abs(v[0] - gd.__userView[0]) > tol ||
                    Math.abs(v[1] - gd.__userView[1]) > tol;
        if (!moved) return;                       // uirevision 生效，无需干预
        if (selfRelayout(gd, {'xaxis.range': [gd.__userView[0], gd.__userView[1]]}))
          return;                                 // 层 2：前端原地恢复（零 rerun）
        send({view: gd.__userView, restore: true}); // 层 3：交给 Python 回写
      }, 150);
    }
    function bind(gd){
      // 幂等重绑：iframe 每次重载都会重跑本脚本，若不先摘掉上一组监听器，
      // handler 会随每次 rerun 累积 → 事件被重复处理（重复回传/重复 relayout）。
      if (gd.__chanlunHandlers) {
        for (var h = 0; h < gd.__chanlunHandlers.length; h++) {
          try {
            var it = gd.__chanlunHandlers[h];
            gd.removeListener && gd.removeListener(it.ev, it.fn);
          } catch(e){}
        }
      }
      gd.__chanlunHandlers = [];
      function on(ev, fn){
        gd.on(ev, fn);
        gd.__chanlunHandlers.push({ev: ev, fn: fn});
      }

      on('plotly_react', function(){
        gd.__lastReact = Date.now();
        restoreIfReset(gd);
      });
      on('plotly_relayout', function(ev){
        if (isSelf()) return;                                 // 我们自己的 relayout
        if (Date.now() - (gd.__lastReact || 0) < 800) return;  // Streamlit 重发连带
        var xChanged = ev['xaxis.range[0]'] !== undefined ||
                       ev['xaxis.range'] !== undefined ||
                       ev['xaxis.autorange'] !== undefined;
        var yChanged = ev['yaxis.range[0]'] !== undefined ||
                       ev['yaxis.range'] !== undefined ||
                       ev['yaxis.autorange'] !== undefined;
        // 用户手动拖 Y 轴 → 转 manual（不再自动覆盖他的选择）
        if (yChanged && !xChanged) {
          if (P.__chanlunYMode === 'auto') {
            P.__chanlunYMode = 'manual';
            send({ymode: 'manual'});
          }
          return;
        }
        if (!xChanged) return;
        var v = currentView(gd);
        if (v) { gd.__userView = v; saveStoredView(v); }  // 本地记录（不回传，避免 rerun）
        autoY(gd);                     // 缩放后 Y 立即跟随
        maybeLoadMore(gd);
      });
      on('plotly_doubleclick', function(){
        if (P.__chanlunYMode === 'auto') {
          var r = visibleYRange(gd);
          if (!r) return false;
          P.__chanlunYMode = 'locked';
          selfRelayout(gd, {'yaxis.range': r});
          send({ymode: 'locked', lo: r[0], hi: r[1]});
        } else {
          P.__chanlunYMode = 'auto';
          send({ymode: 'auto'});
          autoY(gd);
        }
        return false;
      });

      // 初始/恢复视窗：优先级 = 元素上的记忆 → 会话存储里的记忆 → 默认视窗。
      // 这样 figure 里永远没有 xaxis.range 属性，自动刷新时不会发生
      // 「有 range → 无 range」的属性移除跳变（v1 的复位根因）。
      //   · RESET='user'（用户点「↺ 复位视图」）→ 明确清掉记忆、回默认；
      //   · RESET='data'（数据仓重装：换标换周期、会话重连）→ 先试存储里的同标记忆，
      //     换过标的时存储键不同、自然落回默认；
      //   · 其余（含自动刷新重发 figure）→ 元素记忆在就用元素记忆，不在则用存储记忆。
      gd.__chanlunRestored = null;
      if (RESET === 'user') {
        clearStoredView();
        applyDefaultView(gd);
        gd.__chanlunRestored = 'default(explicit-reset)';
      } else if (!gd.__userView) {
        var sv = loadStoredView();
        if (sv && viewInData(gd, sv)) {
          gd.__userView = sv;
          selfRelayout(gd, {'xaxis.range': sv});
          gd.__chanlunRestored = 'session';
        } else {
          clearStoredView();
          applyDefaultView(gd);
          gd.__chanlunRestored = 'default';
        }
      } else {
        gd.__chanlunRestored = 'memory';
      }
      autoY(gd);                                  // 首帧 Y 适配（立即）
      setTimeout(function(){ autoY(gd); }, 350);  // 再兜底一次
      // 诊断只上报**一次**：回传会触发一次 rerun，每次都发就变成自重跑循环。
      if (!gd.__chanlunDiagSent) {
        gd.__chanlunDiagSent = true;
        send({diag: {bound: true, hasUserView: !!gd.__userView,
                     restore: gd.__chanlunRestored}});
      }
    }
    var tries = 0, tm = setInterval(function(){
      var gd = findGd();
      if (gd) { bind(gd); clearInterval(tm); }
      else if (++tries > 40) { clearInterval(tm); send({bind_failed: true}); }
    }, 250);
  } catch (e) {
    try {
      if (window.Streamlit && window.Streamlit.setComponentValue)
        window.Streamlit.setComponentValue({bind_error: String(e), ts: Date.now()});
    } catch (_) {}
    console.warn('[chanlun] 图表交互桥绑定失败（自动加载/双击自适应降级）：', e);
  }
})();
</script>
"""


# ---------------------------------------------------------------- 工具
def _ms_to_dt(ms: int) -> datetime:
    return datetime.fromtimestamp(float(ms) / 1000, tz=timezone.utc).replace(
        tzinfo=None)


def _dt_to_ms(dt) -> int:
    return int((dt - datetime(1970, 1, 1)).total_seconds() * 1000)


def _rerun() -> None:
    """局部重跑（fragment 内优先，避免整页重跑打断其它 Tab）；旧版回退全局。"""
    try:
        st.rerun(scope="fragment")
    except TypeError:  # Streamlit < 1.45 无 scope 参数
        st.rerun()


# ---------------------------------------------------------------- 桥
def handle_events(symbol: str, interval: str, store: dict | None = None,
                  render_start=None) -> None:
    """渲染 JS 桥并处理回传事件（need_more / ymode / restore）。

    必须在 build_figure **之前**调用（need_more 要先扩大发送窗口/补数据）。

    普通缩放/平移**不经过这里**（前端自理），所以不会引发 rerun；
    只处理三类事件：
      need_more —— 视窗抵近「已发送数据」的左缘 → 扩大窗口 / 取更早历史 → rerun
      ymode     —— Y 轴模式变化（locked/manual/auto）→ 持久化到 session_state
      restore   —— 前端无法自行恢复视图（拿不到 Plotly.relayout）→ 回写兜底
    """
    store = store if store is not None else {}
    # 复位请求带**原因**：'user' = 用户点「↺ 复位视图」（须清掉视窗记忆）；
    # 'data' = 数据仓重装（换标换周期 / 会话重连重建）——此时同标的的同一次
    #   重连不该把用户正在看的视窗顶掉，前端会先试会话记忆，越界才回默认。
    # 兼容历史布尔写法：True 视为 'data'（旧调用点语义如此）。
    _reset_raw = st.session_state.pop("_reset_pending", False)
    if isinstance(_reset_raw, str):
        _reset = _reset_raw.strip()
    else:
        _reset = "data" if _reset_raw else ""
    # 2026-09-18（P2-7）：整体 JSON 注入（见 _BRIDGE_JS 里的 CFG 说明）。
    # json.dumps 保证字符串被正确转义，彻底消除"值里带引号提前闭合 JS 字符串"的隐患。
    _cfg = {
        "ymode": str(st.session_state.get("y_adaptive_mode", Y_MODE_AUTO)),
        "renderStartMs": _dt_to_ms(render_start) if render_start else None,
        "exhausted": bool(store.get("exhausted")),
        "edgeRatio": float(_EDGE_TRIGGER_RATIO),
        "defaultBars": max(50, int(getattr(config, "LOOKBACK_DEFAULT", 1000))),
        "reset": _reset,
        # 视窗记忆的命名空间：换标换周期必须换键，否则会把上一个标的的缩放套上来
        "viewKey": f"{symbol}|{interval}",
    }
    _js = _BRIDGE_JS.replace("__CHANLUN_CFG__", json.dumps(_cfg))
    try:
        ret = st.components.v1.html(_js, height=0)
    except Exception:  # noqa: BLE001  # 组件不可用 → 降级到显式按钮
        st.session_state["_chart_js_unavailable"] = True
        return

    if not isinstance(ret, dict):
        return
    if ret.get("bind_error") or ret.get("bind_failed"):
        st.session_state["_chart_js_unavailable"] = True
        return
    st.session_state.pop("_chart_js_unavailable", None)

    _ts = ret.get("ts")
    if not _ts or _ts == st.session_state.get("_chart_js_ts"):
        return
    st.session_state["_chart_js_ts"] = _ts

    # ---- Y 轴模式（双击锁定 / 拖动转手动 / 恢复自动）----
    mode = ret.get("ymode")
    if mode in (Y_MODE_AUTO, Y_MODE_LOCKED, Y_MODE_MANUAL):
        st.session_state["y_adaptive_mode"] = mode
        if mode == Y_MODE_LOCKED:
            try:
                lo, hi = float(ret["lo"]), float(ret["hi"])
                if hi > lo:
                    st.session_state["y_adaptive"] = (lo, hi)
                    st.session_state["y_adapt_rev"] = (
                        int(st.session_state.get("y_adapt_rev", 0)) + 1)
            except (KeyError, TypeError, ValueError):
                pass
        else:
            st.session_state.pop("y_adaptive", None)

    # ---- 兜底回写（仅当前端无法自行恢复视图时上报）----
    view = ret.get("view")
    if ret.get("restore") and isinstance(view, (list, tuple)) and len(view) == 2:
        try:
            x0, x1 = _ms_to_dt(view[0]), _ms_to_dt(view[1])
        except (TypeError, ValueError):
            x0 = x1 = None
        if x0 and x1 and x1 > x0:
            st.session_state["chart_view"] = (x0, x1)
            st.session_state["chart_view_data_end"] = datetime.now(
                timezone.utc).replace(tzinfo=None)
            logger.info("前端无法自行恢复视图，回写 x 区间：%s ~ %s", x0, x1)

    # ---- 需要更多历史（唯一会 rerun 的交互）----
    if ret.get("need_more"):
        _widen_window(symbol, interval, store)

    # 诊断回传：绑定状态显示在图上，便于确认桥是否在工作
    diag = ret.get("diag")
    if isinstance(diag, dict):
        st.session_state["_chart_js_diag"] = diag
        # 2026-09-22：元素被重建（`restore='session'` = 元素上的视窗记忆随元素消失、
        # 已按会话记忆恢复；`'default'` = 无记忆可用，回到默认视窗）。
        # 记一行 INFO，供「看图时被顶回全景」这类报障事后核对 —— 若复现，
        # 日志里会连续出现 default 行，即可确认记忆为何拿不到。
        if diag.get("restore"):
            logger.info("图表视窗记忆恢复来源=%s（%s %s）",
                        diag.get("restore"), symbol, interval)


def _widen_window(symbol: str, interval: str, store: dict) -> None:
    """视窗抵近已发送数据的左缘 → 扩大发送窗口；仓里不够再补历史。

    两级推进避免"白拉数据"：
      ① 仓里还有更早的K线 → 只把**发送窗口**开大（不联网）；
      ② 仓里也到底了 → 才真的 `load_older_bars()` 拉网络。
    """
    win = data.get_render_window()
    total = len(store.get("bars") or [])
    step = int(config.CHART_LOAD_STEP_BARS)

    if win < total:                       # ① 仓里还有 → 只扩窗
        data.set_render_window(win + step)
        _rerun()
        return
    if store.get("exhausted"):            # ② 已到最早历史，扩张无意义
        return
    with st.spinner(f"⏳ 正在加载更早历史（+{step} 根）…"):
        added = data.load_older_bars(symbol, interval)
    if added:
        data.set_render_window(win + added)
        # 注意：**不回写 x 区间** —— figure 里始终没有 range 属性，
        # 数据变多也不会让前端视窗跳位（由 uirevision / 前端自恢复保持）。
        _rerun()
    else:
        store["exhausted"] = True
        _rerun()


# ---------------------------------------------------------------- 视窗回写
def resolve_view(data_start, data_end, interval: str) -> tuple | None:
    """返回需要回写 `xaxis.range` 的区间；**None 表示不写**。

    ⚠️ 铁律：`layout.xaxis.range` 只能「一直不写」或「一直写」，**绝不能时有时无**。
    Plotly.react 会把「上一版有该属性、这一版没有」理解为**移除属性** →
    回落 autorange → 用户视窗被复位。v1 就是「首次写、之后不写」，于是每次
    自动刷新都把视图顶回全量（用户反馈的「自动刷新后依旧复位」）。

    因此本函数只在**一条通道**上返回非 None：前端明确报告「我恢复不了视图」
    （拿不到 `Plotly.relayout`）时的兜底；一旦进入该通道，`chart_view` 会一直有值，
    也就一直回写——保持稳定。其余情况（含首次）一律返回 None，
    初始视窗与复位都由前端 `applyDefaultView()` 完成。
    """
    if st.session_state.get("_chart_js_unavailable"):
        return None                      # 桥不可用：不回写，交给 uirevision

    view = st.session_state.get("chart_view")
    if not view:
        return None
    try:
        x0, x1 = view[0], view[1]
    except (TypeError, IndexError):
        st.session_state.pop("chart_view", None)
        return None
    if not (x1 > x0) or x1 < data_start or x0 > data_end:
        st.session_state.pop("chart_view", None)   # 越界 → 丢弃这条兜底记忆
        return None

    period = interval_seconds(interval) or 60
    last_end = st.session_state.get("chart_view_data_end")
    st.session_state["chart_view_data_end"] = data_end
    # 贴边跟随：视窗盖着数据末端 → 整体右移、span 不变（新K线不被裁在视窗外）
    if last_end and x1 >= last_end - timedelta(seconds=period):
        return (data_end - (x1 - x0), data_end)
    return (x0, x1)


# ---------------------------------------------------------------- 控件
def render_controls(engine) -> None:
    """显式控件：Y 轴自适应 / 复位视图 / 加载更早（JS 桥失效时的可靠替代）。"""
    col_adapt, col_reset, col_more, col_info = st.columns([1, 1, 1, 3])
    with col_adapt:
        if st.button("⚡ Y 轴自适应", key="btn_y_adaptive",
                     help="Y 轴跟随可视区间自动缩放（默认行为，双击图表的等价按钮）"):
            st.session_state["y_adaptive_mode"] = Y_MODE_AUTO
            st.session_state.pop("y_adaptive", None)
            st.session_state["y_adapt_rev"] = (
                int(st.session_state.get("y_adapt_rev", 0)) + 1)
            _rerun()
    with col_reset:
        if st.button("↺ 复位视图", key="btn_y_reset",
                     help="清空缩放/平移，恢复默认视窗与 Y 轴自动缩放"):
            st.session_state.pop("y_adaptive", None)
            st.session_state.pop("chart_view", None)
            st.session_state.pop("chart_view_data_end", None)
            st.session_state["y_adaptive_mode"] = Y_MODE_AUTO
            # 复位由**前端**执行（applyDefaultView），Python 只递一个请求标志：
            # 这样 figure 里依旧不出现 xaxis.range，不会引入属性跳变。
            # 2026-09-22：标志带原因 'user' —— 明确复位要**连会话里的视窗记忆一起清**，
            # 否则元素重建时会按记忆把自己恢复回来（用户会以为按钮失效）。
            st.session_state["_reset_pending"] = "user"
            data.reset_render_window()
            st.session_state["y_adapt_rev"] = (
                int(st.session_state.get("y_adapt_rev", 0)) + 1)
            _rerun()
    with col_more:
        store = st.session_state.get("bar_store") or {}
        win = data.get_render_window()
        disabled = bool(store.get("exhausted")) and win >= len(store.get("bars") or [])
        if st.button("⤒ 加载更早", key="btn_load_older", disabled=disabled,
                     help="JS 桥失效时的兜底：扩大数据窗口 / 向前加载更早历史"):
            _widen_window(st.session_state.get("symbol", ""),
                          st.session_state.get("interval", ""), store)
    with col_info:
        store = st.session_state.get("bar_store") or {}
        n_loaded = len(store.get("bars") or [])
        n_win = len(data.window_bars(store)) if n_loaded else 0
        _earliest = store.get("earliest")
        _d = _earliest.strftime("%Y-%m-%d") if _earliest else "—"
        mode = st.session_state.get("y_adaptive_mode", Y_MODE_AUTO)
        if mode == Y_MODE_LOCKED and st.session_state.get("y_adaptive"):
            lo, hi = st.session_state["y_adaptive"]
            st.caption(f"🔒 Y 轴已锁定（{lo:.2f} ~ {hi:.2f}）· 再次双击或点「⚡」恢复自动")
        elif mode == Y_MODE_MANUAL:
            st.caption("✋ Y 轴手动模式（检测到你拖动过 Y 轴）· 点「⚡」恢复自动跟随")
        if store.get("exhausted") and n_win >= n_loaded:
            st.caption(f"📜 已加载 {n_loaded} 根（最早 {_d}）· **已是最早历史**"
                       f"（计算口径恒为最后 {config.CHART_COMPUTE_BARS} 根）")
        elif n_loaded:
            st.caption(f"📜 已加载 {n_loaded} 根（最早 {_d}）· 已发送 {n_win} 根 · "
                       f"向左缩放自动加载更早（上限 {config.CHART_MAX_LOAD_BARS}）· "
                       f"计算口径恒为最后 {config.CHART_COMPUTE_BARS} 根")
        if st.session_state.get("_chart_js_unavailable"):
            st.caption("ℹ️ 图表交互桥不可用（浏览器/版本限制）："
                       "自动加载、双击自适应与视图自恢复已降级，请用上方按钮")
        elif (st.session_state.get("_chart_js_diag") or {}).get("bound"):
            st.caption("🔗 交互桥已连接：缩放/平移在前端完成（不重算），"
                       "视图由 uirevision + 前端自恢复共同保持")
