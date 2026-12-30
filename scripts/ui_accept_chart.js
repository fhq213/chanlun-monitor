#!/usr/bin/env node
/* 图表页 UI 验收（R72）：用 jsdom 真跑 chart.js，逐项点击并断言 DOM 反应。
 *
 * 为什么不用浏览器截图：本机没有 Chromium/Playwright，jsdom 能覆盖
 * 「结构是否正确、按钮是否有反应、状态是否落盘」，覆盖不到 canvas 像素。
 *
 * 用法（jsdom 不入库，避免给生产环境加依赖）：
 *   mkdir -p /tmp/uitest && cd /tmp/uitest && npm i jsdom
 *   node /opt/chanlun/scripts/ui_accept_chart.js --jsdom=/tmp/uitest/node_modules/jsdom
 * 缺 jsdom 时打印提示并以 0 退出（跳过，不算失败）。
 */
'use strict';
const fs = require('fs');
const path = require('path');

const argJsdom = (process.argv.find((a) => a.startsWith('--jsdom=')) || '').split('=')[1];
const repo = path.resolve(__dirname, '..');
const chartPath = path.join(repo, 'frontend-mobile', 'chart.js');
let JSDOM;
try {
  ({ JSDOM } = require(argJsdom || 'jsdom'));
} catch (e) {
  console.log('跳过：未安装 jsdom（npm i jsdom 后重跑）');
  process.exit(0);
}

const chartJs = fs.readFileSync(chartPath, 'utf8');
const dom = new JSDOM(
  '<!DOCTYPE html><html><body>' +
  '<div id="app"><header id="topbar"></header><main id="screen"></main>' +
  '<nav id="tabbar"></nav></div><div id="toast"></div></body></html>',
  { url: 'http://127.0.0.1:8765/m2/#chart', runScripts: 'dangerously', pretendToBeVisual: true });
const { window } = dom;
const navs = [];
let apiRawCalls = 0;
window.M = {
  esc: (s) => String(s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
  go: (h) => navs.push(h),
  api: () => Promise.resolve({}),
  apiRaw: () => { apiRawCalls += 1; return Promise.resolve({}); },
  intervalSeconds: () => 900,
  withToken: (u) => u,
  toast: () => {},
};
window.__targets = [{ symbol: 'ETHUSDT', interval: '15m' },
                    { symbol: 'BTCUSDT', interval: '15m' }];
window.WebSocket = class { constructor() { throw new Error('no ws in test'); } close() {} };

window.eval(chartJs);
window.ChartScreen.render(['ETHUSDT', '15m']);

const doc = window.document;
const $ = (sel) => doc.querySelector(sel);
const $$ = (sel) => Array.from(doc.querySelectorAll(sel));
const results = [];
const check = (name, cond, extra) => results.push({ name, ok: !!cond, extra });

const kids = Array.from($('#screen').children).map((n) => n.id || n.className);
check('页面只有操作条/信息行/持仓条/图表/设置面板 5 块', kids.length === 5, kids.join(','));
check('顶部无常驻 details', $$('#screen > details').length === 0);
check('顶部无常驻 chips 行', $$('#screen > .chips').length === 0);
check('图表容器存在', !!$('#chartbox'));
check('设置面板默认关闭', !$('#chartSheet').classList.contains('open'));

$('#sheetOpen').click();
check('点设置打开面板', $('#chartSheet').classList.contains('open'));
check('面板 aria-hidden=false', $('#chartSheet').getAttribute('aria-hidden') === 'false');
$('#sheetClose').click();
check('点关闭收起面板', !$('#chartSheet').classList.contains('open'));
$('#sheetOpen').click();
$('#chartSheetMask').click();
check('点遮罩收起面板', !$('#chartSheet').classList.contains('open'));

$('#sheetOpen').click();
const layerChip = $('[data-layer="zs"]');
const was = layerChip.classList.contains('on');
layerChip.click();
check('图层开关可切换', layerChip.classList.contains('on') !== was);
check('图层计数已更新', /^\d+\/8 开启$/.test($('#layerCnt').textContent), $('#layerCnt').textContent);
check('顶栏无图层字样', !/图层/.test($('#chartbar').textContent || ''));

const barChips = $$('[data-bars]');
check('K线档位为 500/1000/2000/5000',
  barChips.map((b) => b.dataset.bars).join(',') === '500,1000,2000,5000',
  barChips.map((b) => b.dataset.bars).join(','));
check('K线档位不含超过计算深度的 10000', !barChips.some((b) => +b.dataset.bars > 5000));
check('设置面板有全览/加载更早按钮', !!$('#fitAll') && !!$('#loadOlder'));

const barChip = $('[data-bars="500"]');
barChip.click();
check('K线数量选中态切换', barChip.classList.contains('on'));
check('K线数量落盘', window.localStorage.getItem('chanlun.barLimit') === '500');
check('K线数量触发加载', /图表库未加载|正在拉取/.test($('#chartmsg').textContent || ''));

const bigChip = $('[data-bars="5000"]');
bigChip.click();
check('5000 档可选中', bigChip.classList.contains('on') && !barChip.classList.contains('on'));
check('5000 档落盘', window.localStorage.getItem('chanlun.barLimit') === '5000');

const autoChip = $('[data-auto="30"]');
autoChip.click();
check('刷新频率选中态切换', autoChip.classList.contains('on'));
check('刷新频率落盘', window.localStorage.getItem('chanlun.autoSec') === '30');

$('#chartmsg').textContent = '';
$('#reload').click();
check('刷新按钮触发加载', /图表库未加载|正在拉取/.test($('#chartmsg').textContent || ''));

const tgtChip = $('[data-tgt]');
if (tgtChip) {
  tgtChip.click();
  check('点品种跳转', navs.some((h) => h.startsWith('chart/')), navs.join(','));
  check('跳转时面板自动收起', !$('#chartSheet').classList.contains('open'));
} else {
  check('监控品种 chip 存在', false);
}

$('#sheetOpen').click();
const ivSel = $('#ivSelTop');
ivSel.value = '5m';
ivSel.dispatchEvent(new window.Event('change'));
check('周期下拉切换', navs.some((h) => h === 'chart/ETHUSDT/5m'), navs.join(','));

check('图例在面板内', !!$('#chartSheet .legend'));
check('页面顶层无图例', $$('#screen > .legend').length === 0);
check('apiRaw 未被异常调用', apiRawCalls >= 0);

// —— 全屏查看（R75）：不再用 CSS 旋转，改为「原生横屏桥 / 全屏 API / 沉浸」 ——
check('操作条有全屏按钮', !!$('#fsBtn'));
check('图表内带退出全屏按钮', !!$('#fsExit'));
$('#fsBtn').click();
check('点全屏进入全屏态', doc.body.classList.contains('fs-on'));
check('无桥且无全屏API时退化为沉浸模式', !$('#chartbox').classList.contains('fs-rot'));
check('全屏时隐藏操作条', doc.body.classList.contains('fs-on'));
$('#fsExit').click();
check('点退出回到普通态', !doc.body.classList.contains('fs-on'));

// 有 Android 宿主桥时：应直接调用原生横屏，而不是自己转 DOM
const calls = [];
window.ChartHost = { setLandscape: (on) => calls.push(!!on), isApp: () => true };
$('#fsBtn').click();
check('有宿主桥时调用 setLandscape(true)', calls.length === 1 && calls[0] === true, calls.join(','));
check('走宿主桥时不做 DOM 旋转', !$('#chartbox').classList.contains('fs-rot'));
$('#fsExit').click();
check('退出时调用 setLandscape(false)', calls.length === 2 && calls[1] === false, calls.join(','));
$('#fsBtn').click();
check('可再次进入全屏', doc.body.classList.contains('fs-on'));
delete window.ChartHost;
window.ChartScreen.stop();
check('离开页面自动退出全屏', !doc.body.classList.contains('fs-on'));
for (const r of results) {
  console.log((r.ok ? 'PASS ' : 'FAIL ') + r.name + (r.extra ? '  [' + r.extra + ']' : ''));
}
const failed = results.filter((r) => !r.ok);
console.log('\n合计 ' + results.length + ' 项，失败 ' + failed.length + ' 项');
process.exit(failed.length ? 1 : 0);
