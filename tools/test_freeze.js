// Detect a FROZEN PICTURE in a real browser.
//
// currentTime can keep advancing while the rendered picture is stuck (decoder
// starved, buffer empty). The only honest test is to screenshot the video
// element and compare: identical consecutive frames = frozen image.
//
// Motion is generated through SSH to the STB so PTZ really moves the camera.
// Credentials come from the environment so this file is safe to publish.
//   CCTV_USER=... CCTV_PASS=... PANEL=https://host/ node tool.js
const USER = process.env.CCTV_USER || 'admin';
const PASS = process.env.CCTV_PASS || '';

const puppeteer = require('puppeteer-core');
const { execSync } = require('child_process');
const crypto = require('crypto');

const PANEL = process.env.PANEL || (process.env.PANEL || 'https://cctv.example.com/');
const SSH = process.env.STB_SSH || 'root@192.168.1.50';
const DUR = parseInt(process.env.DUR || '80000', 10);
const PAN_AT = parseInt(process.env.PAN_AT || '20000', 10);
const STEP = 1000;

const sleep = ms => new Promise(r => setTimeout(r, ms));

function ptz(dir) {
  try {
    execSync(`ssh -o StrictHostKeyChecking=no -o ConnectTimeout=8 ${SSH} "curl -s -o /dev/null -u ${USER}:${PASS} -X POST 'http://127.0.0.1:8090/api/ptz/${dir}?ms=2000&speed=6'"`, { timeout: 25000 });
    return true;
  } catch (e) { return false; }
}

(async () => {
  const browser = await puppeteer.launch({
    executablePath: '/usr/bin/chromium',
    headless: 'new',
    args: ['--no-sandbox', '--disable-dev-shm-usage',
           '--autoplay-policy=no-user-gesture-required'],
    defaultViewport: { width: 1200, height: 1000 },
  });
  const page = await browser.newPage();
  await page.authenticate({ username: USER, password: PASS });

  const logs = [];
  page.on('console', m => logs.push(`[${m.type()}] ${m.text()}`));
  page.on('pageerror', e => logs.push(`[pageerror] ${e.message}`));

  await page.evaluateOnNewDocument(() => {
    window.__mse = { errors: [], appends: 0, mime: null, sb: null };
    const patch = MS => {
      if (!MS || !MS.prototype) return;
      const orig = MS.prototype.addSourceBuffer;
      MS.prototype.addSourceBuffer = function (m) {
        window.__mse.mime = m;
        const sb = orig.call(this, m);
        window.__mse.sb = sb;
        sb.addEventListener('error', () => window.__mse.errors.push('sb-error'));
        sb.addEventListener('updateend', () => window.__mse.appends++);
        return sb;
      };
    };
    patch(window.MediaSource);
    patch(window.ManagedMediaSource);
  });

  await page.goto(PANEL, { waitUntil: 'domcontentloaded', timeout: 40000 });
  await sleep(5000);

  const info = await page.evaluate(() => ({
    mime: window.__mse?.mime,
    hasVideo: !!document.querySelector('video'),
  }));
  console.log('mime diumumkan:', info.mime);

  const vh = await page.evaluate(() => {
    const v = document.querySelector('video');
    if (!v) return null;
    const r = v.getBoundingClientRect();
    return { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) };
  });
  if (!vh || vh.w < 20) throw new Error('video element tidak ditemukan');
  console.log('area video:', JSON.stringify(vh));

  const clip = { x: Math.max(0, vh.x), y: Math.max(0, vh.y),
                 width: Math.min(vh.w, 1200), height: Math.min(vh.h, 1000) };

  const rows = [];
  const t0 = Date.now();
  let panned = false;
  let prevHash = null;
  let frozenRun = 0, maxFrozenRun = 0;

  while (Date.now() - t0 < DUR) {
    const t = Math.round((Date.now() - t0) / 100) / 10;

    const st = await page.evaluate(() => {
      const v = document.querySelector('video');
      const m = window.__mse || {};
      let buffered = 0;
      try {
        const sb = m.sb;
        if (sb && sb.buffered.length) buffered = sb.buffered.end(sb.buffered.length - 1) - sb.buffered.start(0);
      } catch (e) {}
      const q = v && v.getVideoPlaybackQuality ? v.getVideoPlaybackQuality() : {};
      return {
        cur: v ? Math.round(v.currentTime * 100) / 100 : null,
        paused: v ? v.paused : null,
        ready: v ? v.readyState : null,
        buffered: Math.round(buffered * 100) / 100,
        appends: m.appends || 0,
        sbErrors: (m.errors || []).length,
        frames: q.totalVideoFrames, dropped: q.droppedVideoFrames,
        msg: (document.getElementById('msg') || {}).textContent || '',
      };
    });

    // screenshot just the video area -> hash -> identical means frozen picture
    const buf = await page.screenshot({ clip, encoding: 'binary' });
    const hash = crypto.createHash('md5').update(buf).digest('hex').slice(0, 8);
    const same = prevHash === hash;
    prevHash = hash;

    if (!panned && Date.now() - t0 >= PAN_AT) {
      panned = true;
      console.log('--- GERAKKAN KAMERA ---');
      for (let i = 0; i < 10; i++) ptz(i % 2 ? 'left' : 'right');
      ptz('stop');
      console.log('--- gerakan selesai ---');
    }

    // a frozen picture is only "frozen" if it repeats many times in a row
    if (same) frozenRun++; else frozenRun = 0;
    maxFrozenRun = Math.max(maxFrozenRun, frozenRun);

    rows.push({ t, ...st, hash, same, frozenRun });
    await sleep(STEP);
  }

  console.log('\n   t  cur paused rdy buf appends frames drop  hash      beku  msg');
  for (const r of rows) {
    console.log(`${String(r.t).padStart(5)} ${String(r.cur).padStart(6)} ${String(r.paused).padStart(6)} ${String(r.ready).padStart(3)} ${String(r.buffered).padStart(4)} ${String(r.appends).padStart(7)} ${String(r.frames).padStart(6)} ${String(r.dropped).padStart(4)}  ${r.hash} ${String(r.frozenRun).padStart(4)}  ${r.msg}`);
  }

  const moving = rows.filter(r => r.t > PAN_AT / 1000 && r.t < (PAN_AT + 30000) / 1000);
  const stillPart = rows.filter(r => r.t < PAN_AT / 1000 - 2);
  const stat = arr => {
    const fr = arr.map(r => r.frozenRun);
    return `n=${arr.length} beku_maks=${Math.max(0, ...fr)} sampel_identik=${arr.filter(r => r.same).length}`;
  };
  console.log('\ndiam :', stat(stillPart));
  console.log('gerak:', stat(moving));
  console.log(`\nrun beku terpanjang: ${maxFrozenRun} sampel (~${maxFrozenRun}s)`);
  console.log(`error SourceBuffer: ${rows[rows.length - 1].sbErrors}`);
  console.log('log:', logs.slice(0, 15).join('\n') || '(bersih)');

  await browser.close();
})();
