/* 缠论监测 手机页 Service Worker —— 网络优先，离线时回退缓存；数据接口不缓存 */
const CACHE = 'chanlun-shell-v48';
const SHELL = [
  '/m/',
  '/m/index.html',
  '/m/style.css',
  '/m/app.js',
  '/m/chart.js',
  '/m/manifest.webmanifest',
  '/m/icon-192.png',
  '/m/icon-512.png',
  '/m/vendor/lightweight-charts.standalone.production.js',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE)
      .then((cache) => cache.addAll(SHELL))
      .catch(() => {})
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  // 数据接口永远走网络（实时行情 / 信号）
  if (url.pathname.startsWith('/api/')) return;
  // 外壳：网络优先（避免改版后还拿旧缓存），失败才回退缓存
  // 外壳必须绕开 HTTP 缓存，避免 WebView 里改版后仍拿旧 JS/CSS
  event.respondWith(
    fetch(req, { cache: 'no-store' })
      .then((res) => {
        if (res && res.ok && res.type === 'basic') {
          const copy = res.clone();
          caches.open(CACHE).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return res;
      })
      .catch(() => caches.match(req, { ignoreSearch: true }).then((hit) => hit || caches.match('/m/')))
  );
});
