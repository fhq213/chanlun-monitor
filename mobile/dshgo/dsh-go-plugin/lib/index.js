// local-chanlun —— 缠论监测的 dsh-go 原生入口（胶囊 + 状态条 + 原生面板）
// 另外在引擎启动时把四进程拉起来（等价于 Termux 的 Termux:Boot），满足长期后台运行。
//
// 运行在 DSH 引擎（Node）里；App 只画 package.json 里声明的东西、并在点按时调这里。
import { spawn } from 'node:child_process'
import { request as httpRequest } from 'node:http'
import { appendFileSync, existsSync } from 'node:fs'

export const name = 'local-chanlun'

const BASE = '/opt/chanlun'
const CTL = `${BASE}/mobile/dshgo/ctl.sh`
const BOOT = `${BASE}/mobile/dshgo/boot.sh`
const LOG = `${BASE}/logs/plugin.log`
const OVERVIEW = 'http://127.0.0.1:8765/api/m/overview'
// 监控页（手机 App 的「总览」）：经本机 8899 通知由 App 打开
const MONITOR_URL = 'http://127.0.0.1:8765/m/#/overview'

function log(msg) {
  try {
    appendFileSync(LOG, `${new Date().toISOString()} [plugin] ${msg}\n`)
  } catch (_) {}
}

// 面板「打开监控页」：App 插件 effect 不能直接开本地 http 页，
// 发一条本机通知（缠论监测 App 的 8899 通知口），点通知直达 /m/ 总览。
function pushMonitorNotice() {
  try {
    const payload = JSON.stringify({
      title: '📊 打开监控页',
      text: '点这条通知打开缠论监控页（总览）',
      url: MONITOR_URL,
      ts: Date.now(),
    })
    const req = httpRequest({
      host: '127.0.0.1', port: 8899, path: '/notify', method: 'POST',
      headers: { 'content-type': 'application/json; charset=utf-8',
                 'content-length': Buffer.byteLength(payload) },
      timeout: 2500,
    })
    req.on('error', () => {})
    req.on('timeout', () => { try { req.destroy() } catch (_) {} })
    req.end(payload)
  } catch (_) {}
}

function spawnDetached(bin, args) {
  try {
    const child = spawn(bin, args, {
      detached: true,
      stdio: 'ignore',
      cwd: BASE,
      env: { ...process.env },
    })
    child.unref()
    return true
  } catch (err) {
    log(`spawn 失败 ${bin} ${args.join(' ')}: ${err}`)
    return false
  }
}

function runCtl(arg) {
  return spawnDetached('/bin/bash', [CTL, arg])
}

async function fetchOverview() {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), 5000)
  try {
    const res = await fetch(OVERVIEW, { signal: controller.signal })
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return await res.json()
  } finally {
    clearTimeout(timer)
  }
}

function money(v) {
  const n = Number(v)
  if (!Number.isFinite(n)) return '—'
  return n.toLocaleString('en-US', { maximumFractionDigits: 2 })
}

function mark(ok) {
  return ok ? '● 运行' : '○ 停'
}

export function apply(ctx) {
  // 1) 引擎启动即确保服务在跑（幂等，已在跑则 boot.sh 直接退出）
  if (existsSync(BASE) && existsSync(BOOT)) {
    spawnDetached('/bin/bash', [BOOT])
    log('引擎启动：已触发 boot.sh')
  }

  // 2) 原生入口：只在本机 dsh-go 桥接存在时注册
  ctx.inject(['dshGo'], (ctx) => {
    ctx.dshGo.on('open', () => ({ open: 'panel:chanlun' }))

    ctx.dshGo.strip('status', (scope, emit) => {
      let alive = true
      const update = async () => {
        try {
          const d = await fetchOverview()
          if (!alive) return
          const m = d.process?.monitor ?? {}
          const t = d.targets?.[0] ?? {}
          if (m.alive) {
            emit({ text: `缠论 ● ${money(t.price)}`, tone: 'good', icon: 'chart' })
          } else {
            emit({ text: '缠论 ○ 未运行', tone: 'bad', icon: 'chart' })
          }
        } catch (_) {
          if (alive) emit({ text: '缠论 ○ 未运行', tone: 'bad', icon: 'chart' })
        }
      }
      update()
      const timer = setInterval(update, 30000)
      return () => {
        alive = false
        clearInterval(timer)
      }
    })

    ctx.dshGo.panel('chanlun', {
      view: () => ({
        type: 'stack',
        title: '缠论监测',
        children: [
          {
            type: 'metric',
            label: { $: 'data.label' },
            value: { $: 'data.price' },
            tone: { $: 'data.tone' },
            caption: { $: 'data.caption' },
          },
          { type: 'keyValue', items: { $: 'data.kv' } },
          { type: 'callout', text: { $: 'data.note' }, tone: { $: 'data.noteTone' } },
          {
            type: 'actions',
            items: [
              { label: '刷新', action: 'refresh' },
              { label: '启动', action: 'start', style: 'primary' },
              { label: '停止', action: 'stop', style: 'plain' },
              { label: '打开监控页', action: 'openMonitor', style: 'plain' },
            ],
          },
        ],
      }),
      data: (scope, emit) => {
        let alive = true
        const push = async () => {
          let payload
          try {
            const d = await fetchOverview()
            const p = d.process ?? {}
            const t = d.targets?.[0] ?? {}
            const kpi = d.kpi ?? {}
            const monitorOk = Boolean(p.monitor?.alive)
            const wsOk = p.monitor?.ws === 'connected'
            payload = {
              label: t.symbol ? `${t.symbol} · ${t.interval}` : '监控组合',
              price: money(t.price),
              tone: monitorOk ? 'good' : 'bad',
              caption: monitorOk
                ? `${wsOk ? 'WS 已连接' : 'WS 未连接'} · 最后K线 ${t.last_bar_dt ?? '—'}`
                : '监控进程未运行',
              kv: [
                ['监控 / 图表', `${mark(monitorOk)} / ${mark(p.chartapi?.alive)}`],
                ['面板 / 看门狗', `${mark(p.panel?.alive)} / ${mark(p.watchdog?.alive)}`],
                ['24h 信号 / 已推送', `${kpi.signals_24h ?? 0} / ${kpi.pushed_24h ?? 0}`],
                ['累计信号', String(kpi.signals_total ?? 0)],
                ['笔 / 中枢 / 段', `${t.bi ?? '—'} / ${t.zs ?? '—'} / ${t.seg ?? '—'}`],
              ],
              note: monitorOk
                ? '手机页：http://127.0.0.1:8765/m/（可在浏览器里「安装应用」放桌面）'
                : '服务未运行，点下方「启动」；首次约 20 秒',
              noteTone: monitorOk ? 'good' : 'warn',
            }
          } catch (_) {
            payload = {
              label: '监控组合',
              price: '—',
              tone: 'bad',
              caption: '服务未运行',
              kv: [['状态', '○ 四进程未运行']],
              note: '点下方「启动」拉起服务；首次约 20 秒',
              noteTone: 'warn',
            }
          }
          if (alive) emit(payload)
        }
        push()
        const timer = setInterval(push, 20000)
        return () => {
          alive = false
          clearInterval(timer)
        }
      },
      actions: {
        refresh: () => ({ refresh: true }),
        start: () => {
          runCtl('start')
          return { toast: '已触发启动，约 20 秒', refresh: true }
        },
        stop: () => {
          runCtl('stop')
          return { toast: '已停止', refresh: true }
        },
        openMonitor: () => {
          pushMonitorNotice()
          return { toast: '已发通知，点通知打开监控页' }
        },
      },
    })
  })
}
