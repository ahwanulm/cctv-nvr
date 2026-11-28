// Long, UNINSTRUMENTED run of the real panel: no wrapping of WebSocket or
// MediaSource, just sample the video element. Any stutter seen here is real.
// Credentials come from the environment so this file is safe to publish.
//   CCTV_USER=... CCTV_PASS=... PANEL=https://host/ node tool.js
const USER = process.env.CCTV_USER || 'admin';
const PASS = process.env.CCTV_PASS || '';

const puppeteer = require('puppeteer-core');
const DUR = parseInt(process.env.DUR || '300000', 10);
const sleep = ms => new Promise(r => setTimeout(r, ms));

(async () => {
  const browser = await puppeteer.launch({
    executablePath: '/usr/bin/chromium',
    headless: 'new',
    args: ['--no-sandbox', '--disable-dev-shm-usage',
           '--autoplay-policy=no-user-gesture-required',
           '--disable-background-timer-throttling',
           '--disable-backgrounding-occluded-windows',
           '--disable-renderer-backgrounding'],
    defaultViewport: { width: 900, height: 700 },
  });
  const page = await browser.newPage();
  await page.authenticate({ username: USER, password: PASS });

  const pageErrs = [];
  page.on('pageerror', e => pageErrs.push(e.message));
  page.on('console', m => { if (m.type() === 'error') pageErrs.push('console: ' + m.text()); });

  await page.goto(process.env.PANEL || (process.env.PANEL || 'https://cctv.example.com/'),
                  { waitUntil: 'domcontentloaded', timeout: 40000 });

  const samples = [];
  const t0 = Date.now();
  while (Date.now() - t0 < DUR) {
    const s = await page.evaluate(() => {
      const v = document.querySelector('video');
      const q = v && v.getVideoPlaybackQuality ? v.getVideoPlaybackQuality() : {};
      return {
        cur: v ? +v.currentTime.toFixed(2) : null,
        ready: v ? v.readyState : null,
        paused: v ? v.paused : null,
        drop: q.droppedVideoFrames ?? null,
        frames: q.totalVideoFrames ?? null,
        msg: (document.getElementById('msg') || {}).textContent || '',
      };
    });
    s.t = +((Date.now() - t0) / 1000).toFixed(1);
    samples.push(s);
    await sleep(1000);
  }

  // Analysis
  let resets = 0, stalls = 0, maxStall = 0, curStall = 0;
  for (let i = 1; i < samples.length; i++) {
    const d = samples[i].cur - samples[i - 1].cur;
    if (d < -1.0) resets++;
    if (Math.abs(d) < 0.05) { stalls++; curStall++; maxStall = Math.max(maxStall, curStall); }
    else curStall = 0;
  }

  console.log(`durasi ${(DUR / 1000).toFixed(0)}s, ${samples.length} sampel (1/detik)`);
  console.log(`currentTime mundur tajam (kemungkinan reconnect): ${resets}`);
  console.log(`detik tanpa gambar bergerak: ${stalls}, beruntun terpanjang: ${maxStall}s`);
  console.log(`readyState<3: ${samples.filter(s => s.ready < 3).length}/${samples.length}`);
  const msgs = [...new Set(samples.map(s => s.msg).filter(Boolean))];
  console.log(`pesan unik: ${msgs.join(' | ')}`);

  console.log('\n  t    cur rdy drop frames  msg');
  for (const s of samples.filter((_, i) => i % 10 === 0))
    console.log(`${String(s.t).padStart(4)} ${String(s.cur).padStart(6)} ${String(s.ready).padStart(3)} ${String(s.drop).padStart(4)} ${String(s.frames).padStart(6)}  ${s.msg}`);

  if (pageErrs.length) console.log('\npage errors:', pageErrs.slice(0, 5).join(' | '));
  await browser.close();
})();
