/* 图元基类工厂：把"数据 → 像素几何 → Canvas 绘制"的公共部分收敛一次。
 *
 * 各图层只需提供两个纯函数：
 *   project(item, ctx) -> 像素几何对象（返回 null 表示本帧跳过该项）
 *   draw(ctx2d, items, pr) -> 用 Canvas 2D 画（items 是 project 的结果数组）
 *
 * ctx 提供：{ chart, series, ts, width, visible, x(time), y(price) }
 * pr  提供：{ hr, vr }（bitmap/CSS 像素比）
 *
 * 为什么不在 draw 里换算坐标：lightweight-charts 每次重绘前会调 updateAllViews()，
 * 在那里把 time/price 换算好可避免 draw 期间反复做同样的换算（也便于缩放/平移跟随）。
 */
export function createPrimitive({ zOrder = "normal", project, draw }) {
  let items = [];
  let chart = null;
  let series = null;
  let requestUpdate = () => {};

  const renderer = {
    draw(target) {
      const px = view._px;
      if (!px.length) return;
      target.useBitmapCoordinateSpace((scope) => {
        draw(scope.context, px, {
          hr: scope.horizontalPixelRatio,
          vr: scope.verticalPixelRatio,
          // 以下两个 = 主窗格的尺寸（设备像素之外的 CSS 尺寸在 pr 中是同一含义，
          // 这里给的是 **device 像素**，供"整幅高/宽"类图元（如背驰窗口区间带）使用）
          w: scope.mediaSize.width,
          h: scope.mediaSize.height,
        });
      });
    },
  };

  const view = {
    _px: [],
    zOrder() { return zOrder; },
    renderer() { return renderer; },
    update() {
      const out = [];
      if (chart && series) {
        const ts = chart.timeScale();
        const ctx = {
          chart, series, ts,
          width: ts.width(),
          visible: ts.getVisibleRange(),
          x: (t) => ts.timeToCoordinate(t),
          y: (p) => series.priceToCoordinate(p),
        };
        for (const it of items) {
          const p = project(it, ctx);
          if (p) out.push(p);
        }
      }
      view._px = out;
    },
  };

  return {
    attached(p) { chart = p.chart; series = p.series; requestUpdate = p.requestUpdate; },
    detached() { chart = null; series = null; },
    paneViews() { return [view]; },
    updateAllViews() { view.update(); },
    /** 更新图层数据（切换标的/周期或实时刷新时调用）。 */
    setData(list) { items = Array.isArray(list) ? list : []; requestUpdate(); },

    /** 自检：本帧**实际投影出来**（= 会被画）的元素数。供 `?dump=1` 渲染自证用。 */
    drawnCount() { return view._px.length; },

    /** 自检：当前持有的输入元素数。 */
    inputCount() { return items.length; },
  };
}

/** 判断 [t0, t1] 是否与当前可视时间区间有交集（完全在视窗外则跳过）。 */
export function visible(ctx, t0, t1) {
  const v = ctx.visible;
  if (!v) return true;
  return !(t1 < v.from || t0 > v.to);
}

/** 把时间坐标夹到 [0, width]：视窗左侧→贴左缘，右侧→贴右缘。 */
export function clampX(x, ctx) {
  if (x == null) return null;
  if (x < 0) return -8;
  if (x > ctx.width) return ctx.width + 8;
  return x;
}
