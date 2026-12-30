import { JSDOM } from 'jsdom';
import fs from 'fs';
const html = fs.readFileSync('./frontend-mobile/index.html','utf8');
const app  = fs.readFileSync('./frontend-mobile/app.js','utf8');
const js   = fs.readFileSync('./frontend-mobile/chart.js','utf8');
const dom = new JSDOM(html, { runScripts:'outside-only', url:'http://127.0.0.1:8765/m/' });
const { window } = dom; global.window=window; global.document=window.document;
const ctxProxy = new Proxy({}, { get(t,p){
  if (p==='canvas') return {width:800,height:400};
  if (p==='measureText') return ()=>({width:10});
  if (p==='getImageData') return ()=>({data:new Uint8ClampedArray(4)});
  if (p==='createLinearGradient'||p==='createRadialGradient') return ()=>({addColorStop(){}});
  if (typeof p==='string' && /^(fill|stroke|line|font|text|global|shadow|miter|lineDash)/.test(p)) return t[p];
  return ()=>{};
}, set(t,p,v){ t[p]=v; return true; } });
window.HTMLCanvasElement.prototype.getContext = () => ctxProxy;
window.Chart = class { constructor(){this.data={datasets:[]};this.options={};} update(){} destroy(){} resize(){} };
window.fetch = () => Promise.resolve({ ok:true, json:()=>Promise.resolve({targets:[],klines:[]}) });
window.requestAnimationFrame=(cb)=>setTimeout(cb,0);
window.matchMedia=()=>({matches:false,addEventListener(){},removeEventListener(){}});
window.WebSocket = class { constructor(){ this.readyState=1; setTimeout(()=>this.onopen&&this.onopen({}),0);} send(){} close(){} };
try { window.eval(app); } catch(e){ console.log('APP_ERR', e.message); }
try { window.eval(js); } catch(e){ console.log('CHART_ERR', e.message); }
const doc=window.document;
try { window.ChartScreen.render(['BTCUSDT','4h']); } catch(e){ console.log('RENDER_ERR', e.message); }
await new Promise(r=>setTimeout(r,150));
const screen=doc.getElementById('screen');
console.log('#screen onclick 绑定:', !!(screen&&screen.onclick));
const so=doc.getElementById('sheetOpen');
if (so) so.dispatchEvent(new window.MouseEvent('click',{bubbles:true}));
await new Promise(r=>setTimeout(r,100));
const chips=[...doc.querySelectorAll('[data-zsmode]')];
console.log('中枢口径 chip:', chips.length, chips.map(c=>c.dataset.zsmode+(c.classList.contains('on')?'[on]':'')).join(' '));
if (chips.length) {
  console.log('点击前 LS =', window.localStorage.getItem('chart.zsMode'));
  doc.querySelector('[data-zsmode="same"]').dispatchEvent(new window.MouseEvent('click',{bubbles:true}));
  await new Promise(r=>setTimeout(r,100));
  console.log('点击后 LS =', window.localStorage.getItem('chart.zsMode'));
  if (so) so.dispatchEvent(new window.MouseEvent('click',{bubbles:true}));
  await new Promise(r=>setTimeout(r,100));
  console.log('重开面板:', [...doc.querySelectorAll('[data-zsmode]')].map(c=>c.dataset.zsmode+(c.classList.contains('on')?'[选中]':'')).join(' '));
}
