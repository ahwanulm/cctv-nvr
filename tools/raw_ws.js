// Decisive: a plain WebSocket in Chromium, NO video element, NO MediaSource.
// If this also dies every ~15 s, the player is innocent and it is Chromium's
// networking in headless mode. If it survives, the player's MediaSource work is
// somehow killing the socket.
// Credentials come from the environment so this file is safe to publish.
//   CCTV_USER=... CCTV_PASS=... PANEL=https://host/ node tool.js
const USER = process.env.CCTV_USER || 'admin';
const PASS = process.env.CCTV_PASS || '';

const puppeteer = require('puppeteer-core');
const DUR = parseInt(process.env.DUR || '120000', 10);
const sleep = ms => new Promise(r => setTimeout(r, ms));

(async () => {
  const browser = await puppeteer.launch({
    executablePath: '/usr/bin/chromium',
    headless: 'new',
    args: ['--no-sandbox', '--disable-dev-shm-usage',
           '--disable-background-timer-throttling',
           '--disable-backgrounding-occluded-windows',
           '--disable-renderer-backgrounding'],
  });
  const page = await browser.newPage();
  await page.authenticate({ username: USER, password: PASS });

  await page.goto(`${process.env.PANEL || 'https://cctv.example.com/'}hls/probe`, { waitUntil: 'domcontentloaded', timeout: 40000 }).catch(() => {});

  const result = await page.evaluate(async (DUR) => {
    const ev = [];
    const t0 = performance.now();
    const T = () => +((performance.now() - t0) / 1000).toFixed(2);
    let n = 0, bytes = 0;

    const ws = new WebSocket(`wss://${(process.env.PANEL || 'https://cctv.example.com/').replace(/^https?:\/\//, '').replace(/\/$/, '')}/go2rtc/api/ws?src=h6c_mse`);
    ws.binaryType = 'arraybuffer';
    ev.push({ t: T(), ev: 'new' });
    ws.onopen = () => { ev.push({ t: T(), ev: 'open' }); ws.send(JSON.stringify({ type: 'mse', value: 'video/mp4; codecs="avc1.640029"' })); };
    ws.onclose = e => ev.push({ t: T(), ev: 'close', code: e.code, reason: e.reason });
    ws.onerror = () => ev.push({ t: T(), ev: 'error' });
    ws.onmessage = e => {
      if (typeof e.data !== 'string') { n++; bytes += e.data.byteLength; }
    };

    const samples = [];
    while (performance.now() - t0 < DUR) {
      await new Promise(r => setTimeout(r, 2000));
      samples.push({ t: T(), n, bytes, state: ws.readyState });
    }
    try { ws.close(); } catch (e) {}
    return { ev, samples, n, bytes };
  }, DUR);

  console.log('=== event ===');
  result.ev.forEach(e => console.log(`  t=${String(e.t).padStart(6)} ${e.ev}${e.code !== undefined ? ' code=' + e.code + ' ' + (e.reason || '') : ''}`));
  console.log(`\nfragmen=${result.n} byte=${result.bytes}`);
  console.log('\n   t      n  state');
  result.samples.filter((_, i) => i % 5 === 0).forEach(s =>
    console.log(`${String(s.t).padStart(5)} ${String(s.n).padStart(6)} ${s.state}`));
  await browser.close();
})();
