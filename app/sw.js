// Service worker for the installed panel (PWA).
//
// Deliberately caches NOTHING of the panel itself: a CCTV view must never be
// an old copy, and the API, recordings and live WebSocket are behind the
// panel login. Its only jobs are to make the panel installable and to show a
// clear "not connected" page instead of the browser's error when the box is
// unreachable (no internet, box off, tunnel down).
const OFFLINE = `<!doctype html><html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>CCTV</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#0E1013;color:#E8EAED;font:15px/1.5 system-ui,sans-serif;text-align:center;padding:24px}
button{margin-top:16px;padding:12px 20px;border-radius:12px;border:0;background:#E8EAED;color:#111316;
font-weight:700;font-size:15px}</style></head><body><div>
<div style="font-size:20px;font-weight:800">Tidak terhubung ke CCTV</div>
<div style="color:#9AA1AB;margin-top:6px">Periksa koneksi internet, atau box CCTV sedang mati.</div>
<button onclick="location.reload()">Coba lagi</button></div></body></html>`;

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', e => {
  if (e.request.mode !== 'navigate') return;          // everything else: straight to the network
  e.respondWith(fetch(e.request).catch(() =>
    new Response(OFFLINE, {status: 503, headers: {'Content-Type': 'text/html; charset=utf-8'}})));
});
