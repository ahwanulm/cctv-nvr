#!/usr/bin/env python3
"""CCTV web/API server for Ezviz CS-H6C on Armbian.

Serves:
  /                 -> UI (live view, recordings, PTZ, motion events)
  /api/status       -> service & camera status
  /api/recordings   -> list recorded segments
  /api/snapshot     -> fresh JPEG snapshot
  /api/ptz/<dir>    -> PTZ move (POST)
  /api/events       -> motion events from Ezviz cloud
  /hls/<name>.m3u8  -> HLS proxy to go2rtc
  /snap/<file>      -> snapshot files
  /rec/<file>       -> recorded video files (Range supported)

Auth: HTTP Basic, user/pass from /opt/cctv/web.env
"""
import base64
import datetime
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GO2RTC = os.environ.get("GO2RTC_URL", "http://127.0.0.1:1984")
HLS_BASE = GO2RTC + "/api"
_HDD = os.environ.get("HDD_MOUNT", "/mnt/hdd")
REC_DIR = os.path.join(_HDD, "cctv/rec")
SNAP_DIR = os.path.join(_HDD, "cctv/snap")
HLS_DIR = os.environ.get("HLS_DIR", "/run/cctv-hls")
ENV_FILE = os.environ.get("CCTV_ENV_FILE", "/opt/cctv/web.env")

USER = os.environ.get("CCTV_USER", "admin")
PASSWORD = os.environ.get("CCTV_PASS", "")
BRAND = "CCTV H6C"

def load_env():
    global USER, PASSWORD
    if not os.path.exists(ENV_FILE):
        return
    with open(ENV_FILE, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            v = v.strip().strip('"').strip("'")
            if k.strip() == "CCTV_USER":
                USER = v
            elif k.strip() == "CCTV_PASS":
                PASSWORD = v

load_env()


def http_get(url, timeout=8, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read(), dict(r.headers)


def go2rtc_streams():
    try:
        _, body, _ = http_get(GO2RTC + "/api/streams")
        return json.loads(body.decode())
    except Exception:
        return {}


# ----------------------------------------------------------------------------
# On-demand HLS muxer.
#
# Keeping a libx264 HLS muxer alive 24/7 costs ~50% of one core on this S905x
# even with zero viewers. With the MSE transcode and the motion detector also
# running, the 4 cores get oversubscribed and live view stutters or freezes.
# So the muxer is started by the first HLS request and stopped by the janitor
# once nobody has touched HLS for HLS_IDLE_SECS.
# ----------------------------------------------------------------------------
HLS_IDLE_SECS = 120
_hls_last_use = 0.0
_hls_lock = threading.Lock()


def hls_touch():
    global _hls_last_use
    _hls_last_use = time.time()


def hls_running():
    try:
        out = subprocess.run(["systemctl", "is-active", "cctv-hls"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() == "active"
    except Exception:
        return os.path.exists(os.path.join(HLS_DIR, "index.m3u8"))


def hls_start():
    """Start the muxer once; concurrent callers do not stack up."""
    with _hls_lock:
        if hls_running():
            return
        try:
            subprocess.run(["systemctl", "start", "cctv-hls"],
                           capture_output=True, timeout=20)
        except Exception:
            pass


def hls_stop_if_idle():
    if not _hls_last_use or time.time() - _hls_last_use < HLS_IDLE_SECS:
        return
    with _hls_lock:
        try:
            subprocess.run(["systemctl", "stop", "cctv-hls"],
                           capture_output=True, timeout=20)
        except Exception:
            pass


_MOOV_CACHE = {}


def mp4_closed(path, size, mtime):
    """An MP4 is playable only once its moov atom is written (file closed)."""
    key = (path, size, mtime)
    if key in _MOOV_CACHE:
        return _MOOV_CACHE[key]
    closed = False
    try:
        with open(path, "rb") as fh:
            tail = max(0, size - 2_000_000)
            fh.seek(tail)
            closed = b"moov" in fh.read()
    except OSError:
        closed = False
    if len(_MOOV_CACHE) > 4000:
        _MOOV_CACHE.clear()
    _MOOV_CACHE[key] = closed
    return closed


# --- playback cache ------------------------------------------------------
# Transcoding HEVC on this S905x costs minutes of CPU per 2-minute clip. Cache
# the result so a clip is converted once, and cap the work so live video is
# never starved.
PLAY_CACHE = os.path.join(_HDD, "cctv/playcache")
_play_lock = threading.Lock()
_play_busy = set()


def playback_key(full):
    """Stable cache name from path + size + mtime (changes when re-recorded)."""
    st = os.stat(full)
    raw = f"{os.path.realpath(full)}|{st.st_size}|{int(st.st_mtime)}"
    import hashlib
    return hashlib.sha1(raw.encode()).hexdigest()[:20]


def _ensure_playback_cache(full, cached):
    """Build the H.264 cache exactly once; return False if already running."""
    os.makedirs(PLAY_CACHE, exist_ok=True)
    with _play_lock:
        if cached in _play_busy:
            return False
        _play_busy.add(cached)

    part = cached + ".part.mp4"
    cmd = [
        "nice", "-n", "19", "ionice", "-c", "3",
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-threads", "2",
        "-i", full, "-an",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
        "-vf", "scale='min(854,iw)':-2",
        "-movflags", "+faststart",
        "-f", "mp4", part,
    ]

    def work():
        try:
            subprocess.run(cmd, timeout=1800,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if os.path.isfile(part) and os.path.getsize(part) > 10000:
                os.replace(part, cached)
        except Exception:
            pass
        finally:
            try:
                if os.path.isfile(part):
                    os.remove(part)
            except OSError:
                pass
            with _play_lock:
                _play_busy.discard(cached)

    threading.Thread(target=work, daemon=True).start()
    return True


def prune_play_cache(max_gb=8):
    """Keep the cache bounded; oldest files go first."""
    try:
        files = []
        for p in glob.glob(os.path.join(PLAY_CACHE, "*.mp4")):
            try:
                files.append((os.path.getmtime(p), os.path.getsize(p), p))
            except OSError:
                continue
        total = sum(f[1] for f in files)
        limit = max_gb * 1024 ** 3
        for _, size, p in sorted(files):
            if total <= limit:
                break
            try:
                os.remove(p)
                total -= size
            except OSError:
                pass
    except Exception:
        pass


def rec_list(limit=200):
    items = []
    for p in glob.glob(os.path.join(REC_DIR, "**", "*.mp4"), recursive=True):
        try:
            st = os.stat(p)
        except OSError:
            continue
        if st.st_size < 1024:
            continue
        rel = os.path.relpath(p, REC_DIR)
        items.append({
            "file": rel,
            "size": st.st_size,
            "mtime": int(st.st_mtime),
            "when": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            "active": not mp4_closed(p, st.st_size, int(st.st_mtime)),
        })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items[:limit]


def motion_info():
    """Motion service status + counters."""
    out = {"active": False, "events": 0, "last": None}
    try:
        r = subprocess.run(["systemctl", "is-active", "cctv-motion"],
                           capture_output=True, text=True, timeout=5)
        out["active"] = r.stdout.strip() == "active"
    except Exception:
        pass
    try:
        with open(os.path.join(_HDD, "cctv/motion/events.jsonl"), "r", encoding="utf-8") as fh:
            lines = [ln for ln in fh if ln.strip()]
        out["events"] = len(lines)
        if lines:
            out["last"] = json.loads(lines[-1]).get("time")
    except Exception:
        pass
    return out


def disk_info():
    # The HDD may not be mounted yet (e.g. right after boot). Report it instead
    # of raising: a missing mount must not take down the whole status endpoint.
    try:
        st = os.statvfs(_HDD)
    except OSError:
        return {"total_gb": 0, "free_gb": 0, "mounted": False}
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    return {"total_gb": round(total / 1024**3, 1),
            "free_gb": round(free / 1024**3, 1),
            "mounted": True}


def take_snapshot():
    """Grab a JPEG via go2rtc instead of spawning a new ffmpeg + RTSP session.

    The camera allows only 2 RTSP sessions, and go2rtc already holds both, so
    opening another connection from here used to break the live stream and the
    motion detector.
    """
    os.makedirs(SNAP_DIR, exist_ok=True)
    name = datetime.datetime.now().strftime("snap-%Y%m%d-%H%M%S.jpg")
    path = os.path.join(SNAP_DIR, name)
    url = f"{GO2RTC}/api/frame.jpeg?src=h6c_main"
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            data = r.read()
        if len(data) < 1000:
            return None
        with open(path, "wb") as fh:
            fh.write(data)
    except Exception:
        return None
    return name


PTZ_DIRS = ("up", "down", "left", "right")
PTZ_SOCK = os.environ.get("PTZ_SOCK", "/run/cctv-ptz/ptzd.sock")


def ptz_raw(req, timeout=6.0):
    """Send one request to the PTZ daemon. None if it is unreachable."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(PTZ_SOCK)
            s.sendall((json.dumps(req) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
        return json.loads(buf.decode("utf-8", "replace") or "{}")
    except Exception:
        return {"ok": False,
                "error": f"daemon PTZ tidak berjalan ({PTZ_SOCK})"}


def ptz(dirname, action="start", speed=5, ms=900):
    """PTZ through the always-on ONVIF daemon.

    Two things had to change here:

    * The old helper logged in to the Ezviz cloud on every press (~3.2 s before
      the camera moved) and, worse, the cloud API answers 200 whether or not the
      motor actually runs -- and on this camera it never runs. Measured against
      a no-command control group, a 12 s cloud pan changed exactly as many
      pixels as doing nothing.
    * ONVIF over the LAN does move it, in one round trip. ``action="hold"``
      starts the motor and leaves it running until a stop arrives, so the panel
      can move while the button is held instead of only on release.

    ``home`` (and its legacy name ``center``) is not a single command: the
    camera has no absolute position, so the daemon steers on the picture.
    """
    if dirname == "stop":
        req = {"cmd": "stop"}
    elif dirname in ("center", "home"):
        req = {"cmd": "home"}
    elif action == "hold":
        req = {"cmd": "move", "dir": dirname, "speed": speed, "hold": True}
    else:
        req = {"cmd": "move", "dir": dirname, "speed": speed, "ms": ms}

    timeout = 300.0 if req["cmd"] == "home" else 6.0
    res = ptz_raw(req, timeout=timeout)
    if res is not None:
        return res
    return {"ok": False,
            "error": f"daemon PTZ tidak berjalan ({PTZ_SOCK})"}


def motion_events(limit=20):
    """Local motion events (preferred), fallback to Ezviz cloud alarms."""
    ev_file = os.path.join(_HDD, "cctv/motion/events.jsonl")
    items = []
    try:
        with open(ev_file, "r", encoding="utf-8") as fh:
            lines = fh.readlines()[-limit:]
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except Exception:
                continue
            items.append({"time": e.get("time"), "pic": "/motion/" + e.get("img", ""),
                          "src": "lokal"})
    except FileNotFoundError:
        pass
    if items:
        return items

    script = "/opt/cctv/events.py"
    if not os.path.exists(script):
        return []
    try:
        r = subprocess.run(["python3", script, str(limit)],
                           capture_output=True, text=True, timeout=40)
        cloud = json.loads(r.stdout or "[]")
        for c in cloud:
            c["src"] = "cloud"
        return cloud
    except Exception:
        return []


INDEX_HTML = """<!doctype html>
<html lang="id"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>BRAND</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#0b0f14;color:#e6edf3;font:14px/1.5 system-ui,sans-serif}
header{display:flex;align-items:center;gap:12px;padding:12px 16px;background:#111820;border-bottom:1px solid #1f2a36}
h1{font-size:16px;margin:0;font-weight:600;letter-spacing:.3px}
.badge{margin-left:auto;font-size:12px;padding:4px 10px;border-radius:99px;background:#1b2733;color:#8b98a5}
.badge.on{background:#12321f;color:#4ade80}
.wrap{display:grid;grid-template-columns:1fr 340px;gap:16px;padding:16px;max-width:1500px;margin:0 auto}
@media(max-width:960px){.wrap{grid-template-columns:1fr}}
.card{background:#111820;border:1px solid #1f2a36;border-radius:10px;padding:12px}
video{width:100%;background:#000;border-radius:8px;display:block;aspect-ratio:16/9}
/* Crop for a camera mounted too high: only the LIVE picture is clipped, the
 * recording keeps the full frame. Policy: opt-in, remembered in localStorage. */
#vclip{width:100%;height:100%;overflow:hidden}
#vclip video{width:100%;height:100%;object-fit:contain}
.lower-btn{background:#1b2733;color:#e6edf3;border:1px solid #2b3a49;border-radius:7px;padding:8px 12px;cursor:pointer;font-size:13px}
.lower-btn.on{background:#12321f;border-color:#1f5f3a;color:#4ade80}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.8px;color:#8b98a5;margin:0 0 10px}
.row{display:flex;gap:8px;flex-wrap:wrap}
button{background:#1b2733;color:#e6edf3;border:1px solid #2b3a49;border-radius:7px;padding:8px 12px;cursor:pointer;font-size:13px}
button:hover{background:#243244}
button.rec{background:#3a1d1d;border-color:#5a2a2a;color:#fca5a5}
.ptz{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;max-width:220px;margin:8px auto 0}
.ptz button{padding:12px 0;font-size:16px}
.stat{display:flex;justify-content:space-between;padding:5px 0;border-bottom:1px dashed #1f2a36;font-size:13px}
.stat span:last-child{color:#9fb0c0}
ul{list-style:none;margin:0;padding:0;max-height:300px;overflow:auto}
li{padding:7px 0;border-bottom:1px solid #182430;font-size:12.5px;display:flex;gap:8px}
li a{color:#7dd3fc;text-decoration:none}
li a:hover{text-decoration:underline}
.small{color:#7d8b99;font-size:11.5px}
</style></head>
<body>
<header><h1>BRAND</h1><span class="badge" id="st">memuat…</span></header>
<div class="wrap">
  <div>
    <div class="card">
      <div id="vwrap" style="position:relative;width:100%;aspect-ratio:16/9;background:#000;border-radius:8px;overflow:hidden">
        <div id="vclip"><video id="v" controls autoplay muted playsinline style="width:100%;height:100%;object-fit:contain;background:#000"></video></div>
      </div>
      <div class="row" style="margin-top:10px">
        <button onclick="snap()">📷 Snapshot</button>
        <button class="rec" onclick="toggleRec()">⏺ Rekaman</button>
        <button onclick="switchToHls()" title="pakai HLS kalau video tidak muncul">HLS</button>
        <button id="cropBtn" class="lower-btn" onclick="toggleCrop()"
                title="potong bagian atas gambar di layar (rekaman tetap utuh)">⬓ Potong atas</button>
        <button onclick="loadRec()">🔄 Muat ulang</button>
      </div>
      <div class="small" id="msg" style="margin-top:8px"></div>
    </div>
    <div class="card" style="margin-top:16px">
      <h2>Rekaman</h2>
      <ul id="recs"><li class="small">memuat…</li></ul>
    </div>
  </div>
  <div>
    <div class="card">
      <h2>PTZ</h2>
      <div class="ptz">
        <span></span>
        <button onclick="ptz('up')" title="atas">↑</button>
        <span></span>
        <button onclick="ptz('left')" title="kiri">←</button>
        <button onclick="ptzStop()" title="berhenti">■</button>
        <button onclick="ptz('right')" title="kanan">→</button>
        <span></span>
        <button onclick="ptz('down')" title="bawah">↓</button>
        <span></span>
      </div>
      <div class="row" style="margin-top:10px">
        <button onclick="ptzStop()" style="flex:1">Berhenti</button>
      </div>
      <div class="row" style="margin-top:8px">
        <button id="homeBtn" onclick="ptzHome()" style="flex:2"
                title="kembali menghadap depan">⟲ Depan</button>
        <button onclick="homeSave()" style="flex:1"
                title="simpan posisi sekarang sebagai 'depan'">Simpan</button>
      </div>
      <div id="homeState" class="small" style="margin-top:6px"></div>
      <div class="small" style="margin-top:8px">Tahan tombol arah untuk gerak lebih jauh.</div>
    </div>
    <div class="card" style="margin-top:16px">
      <h2>Status</h2>
      <div id="stats"><div class="small">memuat…</div></div>
    </div>
    <div class="card" style="margin-top:16px">
      <h2>Deteksi Gerak</h2>
      <ul id="evts"><li class="small">memuat…</li></ul>
    </div>
  </div>
</div>
<script src="https://cdn.jsdelivr.net/npm/hls.js@1.5.17/dist/hls.min.js"></script>
<script>
const $ = s => document.querySelector(s);
function msg(t){ $('#msg').textContent = t; }
async function api(p, opt){ const r = await fetch(p, opt); return r.json().catch(()=>({})); }
async function status(){
  const s = await api('/api/status');
  const b = $('#st');
  b.textContent = s.camera ? 'Kamera online' : 'Kamera offline';
  b.className = 'badge' + (s.camera ? ' on' : '');
  const m = s.motion || {};
  $('#stats').innerHTML =
    `<div class="stat"><span>Kamera</span><span>${s.camera?'online':'offline'}</span></div>
     <div class="stat"><span>Rekaman</span><span>${s.recorder?'aktif':'mati'}</span></div>
     <div class="stat"><span>Deteksi gerak</span><span>${m.active?'aktif':'mati'}</span></div>
     <div class="stat"><span>Total gerakan</span><span>${m.events ?? 0}</span></div>
     <div class="stat"><span>Gerakan terakhir</span><span>${m.last ?? '-'}</span></div>
     <div class="stat"><span>File hari ini</span><span>${s.files_today??'-'}</span></div>
     <div class="stat"><span>Disk bebas</span><span>${s.disk?.free_gb??'-'} GB</span></div>
     <div class="stat"><span>Total disk</span><span>${s.disk?.total_gb??'-'} GB</span></div>`;
}
async function loadRec(){
  const j = await api('/api/recordings');
  const ul = $('#recs');
  if(!j.items || !j.items.length){ ul.innerHTML = '<li class="small">belum ada rekaman</li>'; return; }
  ul.innerHTML = j.items.map(i =>
    i.active
      ? `<li><span>${i.when}</span><span class="small">● sedang direkam (${(i.size/1048576).toFixed(1)} MB)</span></li>`
      : `<li><span>${i.when}</span><a href="#" onclick="playRec('${i.file}');return false">▶ putar</a><a href="/rec/${i.file}" target="_blank">⬇ ${(i.size/1048576).toFixed(1)} MB</a></li>`).join('');
}

// Playback: the first view of a clip needs a one-time HEVC->H.264 conversion
// (the camera only records HEVC). Show that honestly instead of a broken video.
let playTimer = null;
function playRec(file){
  let box = document.getElementById('playerBox');
  if(!box){
    box = document.createElement('div');
    box.id = 'playerBox';
    box.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.85);z-index:50;display:flex;align-items:center;justify-content:center;flex-direction:column;padding:20px';
    box.innerHTML = '<div id="playerMsg" style="color:#fff;font-family:sans-serif;margin-bottom:10px"></div>' +
      '<video id="playerVid" controls autoplay playsinline style="max-width:96vw;max-height:78vh;background:#000;border-radius:8px"></video>' +
      '<button onclick="closePlayer()" style="margin-top:14px;padding:8px 18px;border-radius:8px;border:0;background:#444;color:#fff;cursor:pointer">Tutup</button>';
    document.body.appendChild(box);
  }
  document.getElementById('playerBox').style.display = 'flex';
  const v = document.getElementById('playerVid');
  const m = document.getElementById('playerMsg');
  v.removeAttribute('src'); v.load();
  const url = '/play/' + file;
  m.textContent = 'memuat video…';

  const attempt = async (n)=>{
    try{
      const r = await fetch(url, {method:'HEAD'});
      if(r.status === 503){
        const j = await r.clone().json().catch(()=>({}));
        m.textContent = 'video sedang disiapkan (perlu dikonversi sekali)… ' + (n*4) + ' detik';
        playTimer = setTimeout(()=>attempt(n+1), 4000);
        return;
      }
      if(!r.ok){
        m.textContent = 'gagal memuat video (' + r.status + ')';
        return;
      }
      m.textContent = '';
      v.src = url;
      v.play().catch(()=>{});
    }catch(e){
      m.textContent = 'gagal memuat video: jaringan';
    }
  };
  attempt(1);
}
function closePlayer(){
  if(playTimer){ clearTimeout(playTimer); playTimer = null; }
  const b = document.getElementById('playerBox');
  if(b){ const v = document.getElementById('playerVid'); v.pause(); v.removeAttribute('src'); v.load(); b.style.display='none'; }
}
async function ptz(d, ms){
  msg('PTZ '+d+'…');
  const q = ms ? ('?ms='+ms+'&speed=5') : '?speed=5';
  try{
    const r = await api('/api/ptz/'+d+q, {method:'POST'});
    if(r.ok){ msg('PTZ '+d+' ok'); }
    else if(r.code === 1310735){ msg('⚠ Kamera sudah di batas atas — pakai ↓ dulu'); }
    else if(r.code === 1310736){ msg('⚠ Kamera sudah di batas bawah — pakai ↑ dulu'); }
    else { msg('PTZ gagal: '+(r.error || r.msg || ('kode '+r.code) || 'tidak diketahui')); }
  }catch(e){ msg('PTZ gagal: jaringan'); }
}
async function ptzStop(){
  const r = await api('/api/ptz/stop', {method:'POST'});
  msg(r.ok ? 'PTZ berhenti' : 'gagal berhenti');
}
// "Look forward" cannot be one camera command on this model: it reports no
// absolute position, rejects AbsoluteMove and its own home/preset do not land.
// The daemon therefore steers on the picture and may need several seconds, so
// the button reports progress instead of hanging silently.
async function ptzHome(){
  const btn = document.getElementById('homeBtn');
  const state = document.getElementById('homeState');
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = '⏳ menuju depan…';
  if(state) state.textContent = 'menggerakkan kamera, mengukur, mengulang…';
  msg('PTZ: menuju posisi depan…');
  try{
    const r = await api('/api/ptz/home', {method:'POST'});
    if(r.ok){
      msg('PTZ: sudah menghadap depan');
      if(state) state.textContent = 'di posisi depan ✓';
    }else if((r.error || '').indexOf('belum ada posisi') === 0){
      msg('Belum ada posisi depan — arahkan kamera lalu tekan Simpan');
      if(state) state.textContent = 'belum disimpan';
    }else{
      const pct = (typeof r.reached === 'number')
        ? Math.round((1 - r.reached) * 100) : null;
      msg('PTZ: mendekati depan' + (pct !== null ? ' ('+pct+'%)' : '')
          + (r.iterations ? ' setelah '+r.iterations+' langkah' : ''));
      if(state) state.textContent = 'selisih ' + r.reached +
        ' (toleransi ' + r.tolerance + ')';
    }
  }catch(e){
    msg('PTZ: gagal menuju depan (jaringan)');
  }finally{
    btn.disabled = false;
    btn.textContent = label;
  }
}
async function homeSave(){
  const state = document.getElementById('homeState');
  msg('Menyimpan posisi depan…');
  try{
    const r = await api('/api/ptz/home/save', {method:'POST'});
    if(r.ok){
      msg('Posisi depan disimpan ' + (r.saved_at || ''));
      if(state) state.textContent = 'tersimpan ' + (r.saved_at || '');
    }else{
      msg('Gagal menyimpan: ' + (r.error || 'tidak diketahui'));
    }
  }catch(e){ msg('Gagal menyimpan (jaringan)'); }
}
async function homeRefresh(){
  const state = document.getElementById('homeState');
  if(!state) return;
  try{
    const r = await api('/api/ptz/home/status');
    if(!r || !r.ok) return;
    if(!r.saved){ state.textContent = 'posisi depan belum disimpan'; return; }
    state.textContent = 'selisih dari depan ' + r.ratio +
        (r.at_home ? ' ✓' : '');
  }catch(e){}
}
// Press and hold to pan: the camera starts moving the moment the button goes
// down and stops when it comes up. The old version sent one command on release,
// so nothing happened until you let go, and then it moved for a canned 0.9 s.
function bindHold(btn, dir){
  // A tap must still move the camera. Each ONVIF command has ~130 ms of dead
  // time before the motor starts, so a press that lasted less than that sends
  // hold+stop back to back and the picture never changes -- which reads as "the
  // button did nothing" or "it does not follow". Hold every press at least
  // MIN_HOLD_MS so a tap always produces a visible move.
  const MIN_HOLD_MS = 450;
  let armed = false;
  let pressAt = 0;
  const start = async (ev)=>{
    if(ev && ev.preventDefault) ev.preventDefault();
    if(armed) return;
    armed = true;
    pressAt = Date.now();
    btn.style.background = '#2b6cb0';
    const r = await api('/api/ptz/'+dir+'?speed=5&hold=1', {method:'POST'});
    if(!r || !r.ok){
      armed = false;
      btn.style.background = '';
      msg('PTZ gagal: '+((r && r.error) || 'tidak diketahui'));
    }else{
      msg('PTZ '+dir+' bergerak…');
    }
  };
  const end = async ()=>{
    if(!armed) return;
    armed = false;
    btn.style.background = '';
    const held = Date.now() - pressAt;
    if(held < MIN_HOLD_MS){
      // let the move actually happen before cancelling it
      await new Promise(r=>setTimeout(r, MIN_HOLD_MS - held));
    }
    await api('/api/ptz/stop', {method:'POST'});
    msg('PTZ berhenti');
  };
  btn.addEventListener('pointerdown', start);
  // Stop only when the press genuinely ends. 'pointerleave' was here before and
  // made the camera stop the moment a finger drifted a few pixels off the small
  // arrow button, which felt like the pan kept dying mid-move.
  btn.addEventListener('pointerup', end);
  btn.addEventListener('pointercancel', end);
  window.addEventListener('pointerup', end);
  btn.addEventListener('contextmenu', e=>e.preventDefault());
  btn.addEventListener('dragstart', e=>e.preventDefault());
}
async function snap(){
  msg('mengambil snapshot…');
  const r = await api('/api/snapshot', {method:'POST'});
  if(r.url){ msg('snapshot: '+r.url); window.open(r.url,'_blank'); } else { msg('gagal snapshot'); }
}
let recOn=false;
async function toggleRec(){
  recOn=!recOn;
  const r = await api('/api/record/'+(recOn?'on':'off'), {method:'POST'});
  msg(r.ok ? ('rekaman '+(recOn?'manual ON':'kembali otomatis')) : 'gagal');
}
async function events(){
  const j = await api('/api/events');
  const ul = $('#evts');
  if(!j.items || !j.items.length){
    ul.innerHTML = '<li class="small">belum ada gerakan terdeteksi</li>';
    return;
  }
  ul.innerHTML = j.items.slice(0,12).map(e =>
    `<li><a href="${e.pic||'#'}" target="_blank"><img src="${e.pic||''}" style="width:64px;height:36px;object-fit:cover;border-radius:4px;vertical-align:middle"></a>
     <span>${e.time||'?'}</span><span class="small">${e.src||''}</span></li>`).join('');
}
// ---------------------------------------------------------------------------
// Live view.
//
// HLS was the original approach, but HLS has a latency floor of ~1.5 s because
// the player can only start on a finished segment. Ezviz's app feels instant
// because it does NOT use HLS - it streams over WebRTC/P2P.
//
// So the primary player here is go2rtc's MSE (Media Source Extensions) over a
// WebSocket, which measured ~0.05 s median latency on this box. If the browser
// can't do MSE (iOS Safari), fall back to HLS.
// ---------------------------------------------------------------------------
let livePlayer = null;

// Minimal MSE client for go2rtc: WebSocket -> MediaSource.
// Written inline so the page's Basic auth applies (an iframe would trigger a
// second login prompt and can't send the Authorization header itself).
// Minimal MSE client for go2rtc: WebSocket -> MediaSource.
// Written inline so the page's Basic auth applies (an iframe would trigger a
// second login prompt and can't send the Authorization header itself).
//
// Design rules, each one learned from a real misdiagnosed bug:
//
//  1. NEVER drop a WebSocket fragment. Every fragment is a slice of one
//     continuous fMP4 timeline; dropping one leaves a hole and the decoder
//     stalls with a full buffer and never recovers ("freezes for a moment").
//  2. Retry play(). Autoplay is refused while the element has no data, and a
//     single play() at sourceopen leaves the clock parked at 0s forever while
//     the buffer grows normally.
//  3. Trim only data the player has already passed, and only when a LOT of it
//     has piled up. Trimming near the playback position makes the browser jump.
//  4. Correct latency with playbackRate, never with a seek. A seek is visible.
//     Only a genuine multi-second lag (backgrounded tab) justifies a jump.
//  5. If the backlog becomes absurd, reconnect cleanly instead of corrupting
//     the timeline.
function startMse(){
  const holder = document.getElementById('vwrap');
  if(!holder) return false;
  const MS = window.ManagedMediaSource || window.MediaSource;
  if(!MS) return false;

  holder.innerHTML = '<div id="vclip"><video id="v" autoplay muted playsinline style="width:100%;height:100%;object-fit:contain;background:#000"></video></div>';
  applyCrop();
  const v = $('#v');

  // go2rtc encodes H.264 High profile level 4.1 = avc1.640029. Announcing a
  // Baseline string here makes the decoder reject slices exactly when the
  // bitrate rises (movement), which froze the picture.
  const MIMES = [
    'video/mp4; codecs="avc1.640029"',
    'video/mp4; codecs="avc1.64002A"',
    'video/mp4; codecs="avc1.640032"',
    'video/mp4; codecs="avc1.64001F"',
    'video/mp4; codecs="avc1.640028"',
    'video/mp4; codecs="avc1.42E01E"',
  ];
  const mime = MIMES.find(m => MS.isTypeSupported(m)) || MIMES[0];

  const ms = new MS();
  let sb = null;
  let ws = null;
  let closed = false;
  const queue = [];              // fragments waiting for the SourceBuffer
  let lastData = Date.now();     // last fragment arrival
  let lastAdv = Date.now();      // last time the clock advanced
  let lastPos = 0;
  let pingTimer = null;

  // ---- buffer -> SourceBuffer pump -----------------------------------------
  function pump(){
    if(closed || !sb || sb.updating || !queue.length) return;
    const frag = queue[0];
    try{
      sb.appendBuffer(frag);
      queue.shift();
    }catch(e){
      if(e && e.name === 'QuotaExceededError'){
        // Buffer full: free space behind the playhead and retry once. Dropping
        // the fragment would break the timeline, so it stays queued.
        try{ trimOld(true); }catch(_){}
        try{ sb.appendBuffer(frag); queue.shift(); }catch(_){}
      }else{
        queue.shift();   // genuinely undecodable
      }
    }
  }

  function ranges(){
    const out = [];
    if(!sb) return out;
    try{
      for(let i=0;i<sb.buffered.length;i++) out.push([sb.buffered.start(i), sb.buffered.end(i)]);
    }catch(e){}
    return out;
  }

  function edge(){
    const r = ranges();
    return r.length ? r[r.length - 1][1] : null;
  }

  function bufferedSize(){
    const r = ranges();
    if(!r.length) return 0;
    return r[r.length - 1][1] - r[0][0];
  }

  // Remove only what lies well behind the playhead.
  //
  // Works on the CONTINUOUS timeline too (one range): that is now the normal
  // case, and without handling it the buffer grows without limit -- a CCTV tab
  // left open for hours would eat all memory.
  // Guard against a buffer collapse, measured on this exact stream.
  //
  // This used to trim whenever more than MAX_BUFFER was buffered, cutting only
  // TRIM_BEHIND behind the playhead. Instrumented in Chrome: with ranges
  // [[0, 8.8]] and currentTime 8.61, remove(0, 6.61) left the SourceBuffer with
  // NO ranges at all. The clock then sat at 8.77 with readyState 2 forever,
  // fragments kept arriving at 9.9+, and the watchdog restarted the player --
  // which is the black-then-grey picture the user saw. A trim this close behind
  // the playhead is what triggers it.
  //
  // So: only trim when the backlog is genuinely huge (a backgrounded tab), cut
  // well behind the playhead, and afterwards verify the clock is still inside a
  // buffered range. If it is not, jump it to the surviving range instead of
  // leaving it stranded in a hole.
  function rescuePlayhead(){
    if(!sb) return;
    const r = ranges();
    if(!r.length) return;
    const ct = v.currentTime;
    for(const [s0, e0] of r){
      if(ct >= s0 - 0.25 && ct <= e0) return;    // already fine
    }
    // Stranded: resume at the closest range instead of stalling forever.
    let target = null;
    for(const [s0, e0] of r){
      if(e0 > ct){ target = s0 + 0.05; break; }
    }
    if(target === null) target = r[r.length - 1][0] + 0.05;
    try{
      v.currentTime = Math.max(0, target);
      v.play().catch(()=>{});
    }catch(e){}
  }

  function trimOld(force){
    if(!sb || sb.updating) return;
    const r = ranges();
    if(!r.length) return;
    const first = r[0];
    if(!force && bufferedSize() < MAX_BUFFER) return;
    const keepUntil = v.currentTime - TRIM_BEHIND;   // never touch recent video
    const cutTo = Math.min(keepUntil, first[1]);
    if(cutTo <= first[0] + 5.0) return;              // nothing worth cutting
    const once = ()=>{ sb.removeEventListener('updateend', once); rescuePlayhead(); };
    try{
      sb.addEventListener('updateend', once);
      sb.remove(first[0], cutTo);
    }catch(e){
      try{ sb.removeEventListener('updateend', once); }catch(_){}
    }
  }

  // ---- MediaSource ---------------------------------------------------------
  ms.addEventListener('sourceopen', ()=>{
    try{
      sb = ms.addSourceBuffer(mime);
      sb.mode = 'segments';
      sb.addEventListener('updateend', ()=>{ pump(); });
      sb.addEventListener('error', ()=>{
        if(closed) return;
        msg('decode error, memulihkan…');
        closeMse();
        setTimeout(()=>{ if(!livePlayer) startMse(); }, 800);
      });
    }catch(e){ msg('codec tidak didukung browser'); return; }

    connect();
  });

  function connect(){
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    ws = new WebSocket(proto + '://' + location.host + '/go2rtc/api/ws?src=h6c_mse');
    ws.binaryType = 'arraybuffer';

    ws.onopen = ()=>{
      ws.send(JSON.stringify({type:'mse', value: mime}));
      msg('');
    };

    ws.onmessage = (ev)=>{
      if(typeof ev.data === 'string'){
        // go2rtc's codec confirmation; nothing to do
        return;
      }
      lastData = Date.now();

      // ~60 s of backlog means the tab was suspended or the network died hard.
      // Reconnecting is the only sane recovery; dropping fragments would leave
      // a hole in the timeline.
      if(queue.length > 600){
        if(!closed){
          msg('stream tertinggal jauh, menyambung ulang…');
          closeMse();
          setTimeout(()=>{ if(!livePlayer) startMse(); }, 1000);
        }
        return;
      }
      queue.push(new Uint8Array(ev.data));
      pump();
    };

    ws.onclose = ()=>{
      socketDied();
    };
    ws.onerror = ()=>{};

    // ------------------------------------------------------------------
    // Keepalive.
    //
    // A viewer only RECEIVES data, so nothing travels upstream and a proxy (or
    // the browser) may consider the socket idle and drop it. go2rtc answers
    // WebSocket-level PING with PONG (verified), so send one every 15 s. This
    // is what stops the periodic "reconnect" that restarted the video timeline
    // and looked like a freeze.
    // ------------------------------------------------------------------
    clearInterval(pingTimer);
    pingTimer = setInterval(()=>{
      if(closed || !ws || ws.readyState !== 1) return;
      try{ ws.send('{"type":"ping"}'); }catch(e){}
    }, 15000);
  }

  // One place that decides what to do when the socket dies, so the watchdog and
  // onclose cannot both restart the player at the same time.
  let restarting = false;
  function socketDied(){
    if(closed || restarting) return;
    restarting = true;
    msg('menyambung ulang stream…');
    setTimeout(()=>{
      if(closed) return;
      closeMse();
      if(!livePlayer) startMse();
    }, 1500);
  }

  // ---- make the picture actually run --------------------------------------
  // Autoplay is refused while there is no data yet, which is exactly the state
  // at sourceopen. Keep asking until the clock moves.
  let playTries = 0;
  function ensurePlaying(){
    if(closed) return;
    if(!v.paused && v.currentTime > 0) return;
    try{ v.play().catch(()=>{}); }catch(e){}
    if(++playTries < 60) setTimeout(ensurePlaying, 500);
  }
  v.addEventListener('loadeddata', ()=>{ playTries = 0; ensurePlaying(); });
  v.addEventListener('canplay', ()=>{ playTries = 0; ensurePlaying(); });
  v.addEventListener('stalled', ()=>{ playTries = 0; ensurePlaying(); });

  // ---- latency control -----------------------------------------------------
  // Only correct real lag. Small drift is absorbed by the buffer on purpose:
  // chasing it constantly is what makes a stream look like it stutters.
  const NUDGE_AT = 3.0;      // seconds of lag before playing faster
  const JUMP_AT = 12.0;      // seconds of lag before jumping to the edge
  const MAX_BUFFER = 30.0;   // trim only past this much backlog (backgrounded tab)
  const TRIM_BEHIND = 12.0;  // and cut well behind the playhead, never 2 s

  const chase = setInterval(()=>{
    if(closed || !sb) return;
    const e = edge();
    if(e === null) return;

    const left = e - v.currentTime;

    if(left > JUMP_AT){
      // Genuinely far behind (backgrounded tab, long network stall).
      try{ v.currentTime = Math.max(e - 1.0, 0); }catch(_){}
      return;
    }
    if(left > NUDGE_AT){
      if(v.playbackRate !== 1.05) v.playbackRate = 1.05;
    }else if(left < NUDGE_AT - 1.0){
      if(v.playbackRate !== 1.0) v.playbackRate = 1.0;
    }
    if(bufferedSize() > MAX_BUFFER) trimOld();
  }, 2000);

  // ---- stall watchdog ------------------------------------------------------
  // The camera drops its RTSP session a few times an hour; the socket can stay
  // open with no data. Without this the picture would sit frozen forever.
  const STALL_MS = 8000;
  let reconnects = 0;
  const wd = setInterval(()=>{
    if(closed) return;
    const now = Date.now();
    if(Math.abs(v.currentTime - lastPos) >= 0.05){
      lastPos = v.currentTime;
      lastAdv = now;
    }
    const noData = now - lastData > STALL_MS;
    const stuck = now - lastAdv > STALL_MS;
    if(noData || stuck){
      // A stuck clock in front of buffered data is not a dead socket: the
      // playhead is stranded in a hole. Rescue it in place; reconnecting throws
      // away the timeline and shows black, which is a much worse outcome.
      if(bufferedSize() > 0.5){
        rescuePlayhead();
        lastAdv = now;
        return;
      }
      if(reconnects >= 8){ msg('stream tidak stabil, muat ulang halaman'); return; }
      reconnects++;
      socketDied();
    }
  }, 1000);

  // ---- start ---------------------------------------------------------------
  if('ManagedMediaSource' in window){
    v.disableRemotePlayback = true;
    v.srcObject = ms;
  }else{
    v.src = URL.createObjectURL(ms);
  }
  ensurePlaying();

  livePlayer = {kind:'mse', video:v, ws, close(){
    closed = true;
    try{ clearInterval(chase); }catch(e){}
    try{ clearInterval(wd); }catch(e){}
    try{ clearInterval(pingTimer); }catch(e){}
    try{ if(sb && ms.readyState === 'open'){ ms.endOfStream(); } }catch(e){}
    try{ if(ws) ws.close(); }catch(e){}
  }};
  msg('live: MSE (latency rendah)');
  return true;
}

function closeMse(){
  if(livePlayer && livePlayer.close) livePlayer.close();
  livePlayer = null;
}

function startHls(){
  closeMse();
  const v = $('#v');
  const holder = document.getElementById('vwrap');
  if(holder && !holder.querySelector('video')){
    holder.innerHTML = '<div id="vclip"><video id="v" autoplay muted playsinline style="width:100%;height:100%;object-fit:contain;background:#000"></video></div>';
  applyCrop();
  }
  const vid = $('#v');
  const url = '/hls/stream.m3u8';
  if(vid.canPlayType('application/vnd.apple.mpegurl')){
    vid.src = url; vid.play().catch(()=>{}); return;
  }
  if(window.Hls && Hls.isSupported()){
    const hls = new Hls({
      liveDurationInfinity:true,
      lowLatencyMode:false,
      liveSyncDurationCount:1,
      liveMaxLatencyDurationCount:3,
      maxLiveSyncPlaybackRate:1.2,
      manifestLoadingMaxRetry:10,
      manifestLoadingRetryDelay:1000,
      levelLoadingMaxRetry:10,
      fragLoadingMaxRetry:10,
      fragLoadingRetryDelay:500,
      maxBufferLength:3,
      maxMaxBufferLength:4,
      backBufferLength:0
    });
    hls.loadSource(url);
    hls.attachMedia(vid);
    let recovered = 0;
    hls.on(Hls.Events.ERROR, (e, d)=>{
      if(!d.fatal) return;
      if(d.type === Hls.ErrorTypes.NETWORK_ERROR && recovered < 20){
        recovered++; msg('menyambung ulang stream… ('+recovered+')');
        setTimeout(()=>hls.startLoad(), 1500);
      } else if(d.type === Hls.ErrorTypes.MEDIA_ERROR && recovered < 20){
        recovered++; msg('memulihkan decoder…');
        hls.recoverMediaError();
      } else {
        msg('stream terputus, muat ulang halaman');
      }
    });
    hls.on(Hls.Events.MANIFEST_PARSED, ()=>{ msg(''); vid.play().catch(()=>{}); });
  } else {
    vid.src = url; vid.play().catch(()=>{});
  }
}

function startLive(){
  // MSE needs MediaSource; iOS Safari doesn't have it, so use HLS there.
  const canMse = typeof window.MediaSource !== 'undefined' ||
                 typeof window.ManagedMediaSource !== 'undefined';
  if(canMse && startMse()) return;
  startHls();
  msg('live: HLS (mode kompatibel)');
}

function switchToHls(){
  startHls();
  msg('live: beralih ke HLS');
}

// ---- crop the top of the LIVE picture -------------------------------------
// The H6C is mounted high on a wall: measured vertical brightness (8 bands,
// top->bottom) 142 166 167 154 142 131 121 112, so the bright empty ceiling
// fills the upper half and the room is squeezed into the bottom. Tilting the
// motor down for 3.2 s only moved that bias from 37 to 25 -- the motor is
// already at its bottom limit -- so the mount, not PTZ, is the cause.
//
// Therefore the fix is presentation only: clip the top of the live element.
// Recording is a separate ffmpeg pipeline and keeps the full frame.
let cropPct = 0;

function applyCrop(){
  const clip = document.getElementById('vclip');
  const btn = document.getElementById('cropBtn');
  if(!clip) return;
  if(cropPct <= 0){
    clip.style.clipPath = '';
    clip.style.transform = '';
    clip.style.transformOrigin = '';
  }else{
    // Anchor the BOTTOM (where the room is) and zoom in, so the ceiling leaves
    // the frame. A uniform scale keeps the picture undistorted; overflow on
    // #vwrap hides whatever spills out.
    const keep = 1 - cropPct / 100;
    clip.style.transformOrigin = 'bottom center';
    clip.style.transform = `scale(${(1 / keep).toFixed(4)})`;
    clip.style.clipPath = '';
  }
  if(btn){
    btn.classList.toggle('on', cropPct > 0);
    btn.textContent = cropPct > 0 ? `⬓ Potong atas ${cropPct}%` : '⬓ Potong atas';
  }
}

function toggleCrop(){
  const steps = [0, 15, 25, 35, 50];
  const i = steps.indexOf(cropPct);
  cropPct = steps[(i + 1) % steps.length];
  try{ localStorage.setItem('cctv.crop', String(cropPct)); }catch(e){}
  applyCrop();
  msg(cropPct > 0 ? `tampilan: atas dipotong ${cropPct}%` : 'tampilan: penuh');
}
status(); loadRec(); events();
startLive();
setInterval(status, 15000); setInterval(loadRec, 30000); setInterval(events, 20000);
setInterval(homeRefresh, 30000);
homeRefresh();
try{
  const c = parseInt(localStorage.getItem('cctv.crop') || '0', 10);
  if([0,15,25,35,50].indexOf(c) >= 0) cropPct = c;
}catch(e){}
applyCrop();
document.querySelectorAll('.ptz button[title="atas"], .ptz button[title="bawah"], .ptz button[title="kiri"], .ptz button[title="kanan"]').forEach(b=>{
  const map = {atas:'up', bawah:'down', kiri:'left', kanan:'right'};
  b.removeAttribute('onclick');
  bindHold(b, map[b.getAttribute('title')]);
});
</script>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "cctv"

    def log_message(self, fmt, *args):
        pass

    def _auth_ok(self):
        if not PASSWORD:
            return True
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(hdr[6:]).decode()
        except Exception:
            return False
        u, _, p = raw.partition(":")
        return u == USER and p == PASSWORD

    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _need_auth(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="CCTV"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _serve_file(self, path, ctype=None):
        if not os.path.isfile(path):
            return self._send(404, json.dumps({"error": "not found"}))
        size = os.path.getsize(path)
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = int(m.group(2))
                end = min(end, size - 1)
        length = end - start + 1
        self.send_response(206 if rng else 200)
        if ctype is None:
            ctype = "video/mp4" if path.endswith(".mp4") else (
                "image/jpeg" if path.endswith(".jpg") else
                "application/vnd.apple.mpegurl" if path.endswith(".m3u8") else
                "application/octet-stream")
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                remaining -= len(chunk)

    def _stream_transcode(self, full):
        """Play a HEVC recording in the browser.

        The camera only records HEVC, which browsers cannot decode, so a
        transcode is unavoidable. Doing it *per request* was the bug: every
        play started a fresh multiprocess libx264 job that saturated all four
        cores for minutes (2 min of 1080p HEVC ≈ 3 min of CPU), which starved
        the live HLS muxer.

        Instead the result is cached once on disk, and the transcode itself is
        capped to 1-2 threads at low priority so live streaming keeps running.
        Repeat views become a plain Range-served file with no CPU at all.
        """
        if not os.path.isfile(full):
            return self._send(404, json.dumps({"error": "not found"}))

        cached = os.path.join(PLAY_CACHE, playback_key(full) + ".mp4")
        if not (os.path.isfile(cached) and os.path.getsize(cached) > 10000):
            started = _ensure_playback_cache(full, cached)
            # Either we just started the conversion, or another request is
            # already doing it. Both mean "not ready yet" -> tell the client to
            # poll, rather than failing with a 500.
            if started or not os.path.isfile(cached):
                return self._send(503, json.dumps({
                    "error": "sedang menyiapkan video, coba lagi sebentar",
                    "retry": 10,
                }), extra={"Retry-After": "10"})
        if not os.path.isfile(cached):
            return self._send(500, json.dumps({"error": "cache gagal dibuat"}))
        return self._serve_file(cached, ctype="video/mp4")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path

        if path.startswith(("/hls/", "/snap/", "/rec/", "/motion/", "/play/")):
            if not self._auth_ok():
                return self._need_auth()
        elif not self._auth_ok():
            return self._need_auth()

        if path == "/":
            html = INDEX_HTML.replace("BRAND", BRAND)
            return self._send(200, html, "text/html; charset=utf-8")

        if path == "/api/status":
            streams = go2rtc_streams()
            cam = bool(streams.get("h6c_main"))
            rec_active = False
            try:
                out = subprocess.run(["systemctl", "is-active", "cctv-recorder"],
                                     capture_output=True, text=True, timeout=5)
                rec_active = out.stdout.strip() == "active"
            except Exception:
                pass
            today_dir = os.path.join(REC_DIR, datetime.date.today().isoformat())
            files_today = len(glob.glob(os.path.join(today_dir, "*.mp4")))
            return self._send(200, json.dumps({
                "camera": cam, "recorder": rec_active,
                "files_today": files_today, "disk": disk_info(),
                "motion": motion_info(),
            }))

        if path == "/api/ptz/home/status":
            return self._send(200, json.dumps(
                ptz_raw({"cmd": "home/status"}, timeout=30.0)))

        if path == "/api/recordings":
            limit = int(urllib.parse.parse_qs(u.query).get("limit", ["200"])[0])
            return self._send(200, json.dumps({"items": rec_list(limit)}))

        if path == "/api/events":
            return self._send(200, json.dumps({"items": motion_events()}))

        if path.startswith("/motion/"):
            name = os.path.basename(path[8:])
            return self._serve_file(os.path.join(_HDD, "cctv/motion", name))

        if path.startswith("/snap/"):
            name = os.path.basename(path[6:])
            return self._serve_file(os.path.join(SNAP_DIR, name))

        if path.startswith("/rec/"):
            rel = path[5:]
            full = os.path.normpath(os.path.join(REC_DIR, rel))
            if not full.startswith(os.path.realpath(REC_DIR)):
                return self._send(403, json.dumps({"error": "forbidden"}))
            return self._serve_file(full)

        if path.startswith("/play/"):
            rel = path[6:]
            full = os.path.normpath(os.path.join(REC_DIR, rel))
            if not full.startswith(os.path.realpath(REC_DIR)):
                return self._send(403, json.dumps({"error": "forbidden"}))
            if os.path.isfile(full) and not mp4_closed(
                    full, os.path.getsize(full), int(os.path.getmtime(full))):
                return self._send(409, json.dumps(
                    {"error": "segmen masih direkam, coba lagi nanti"}))
            return self._stream_transcode(full)

        if path.startswith("/hls/"):
            name = os.path.basename(path[5:])
            if name == "stream.m3u8":
                name = "index.m3u8"

            # ------------------------------------------------------------------
            # On-demand HLS.
            #
            # The HLS muxer used to run 24/7: a second libx264 transcode eating
            # ~50% of a core even with nobody watching, on top of the MSE
            # transcode and the motion detector. On this 4-core S905x that
            # oversubscribed the CPU and the live view would stutter/freeze.
            #
            # Now the muxer only runs while somebody actually uses the HLS
            # fallback (iOS Safari, or the manual "HLS" button): first request
            # starts it, and the janitor stops it after HLS_IDLE_SECS of no use.
            # ------------------------------------------------------------------
            hls_touch()
            if not hls_running():
                hls_start()
                return self._send(503, json.dumps({
                    "error": "stream belum siap", "retry": 3,
                }), extra={"Retry-After": "3"})

            full = os.path.join(HLS_DIR, name)
            if not re.fullmatch(r"(index\.m3u8|seg\d+\.ts)", name):
                return self._send(404, json.dumps({"error": "not found"}))
            if not os.path.isfile(full):
                return self._send(503, json.dumps({"error": "stream belum siap"}))
            if name.endswith(".m3u8"):
                try:
                    with open(full, "r", encoding="utf-8") as fh:
                        txt = fh.read()
                except OSError as e:
                    return self._send(503, json.dumps({"error": str(e)[:120]}))
                txt = re.sub(r"^(seg\d+\.ts)$", r"/hls/\1", txt, flags=re.M)
                return self._send(200, txt, "application/vnd.apple.mpegurl")
            return self._serve_file(full)

        return self._send(404, json.dumps({"error": "not found", "path": path}))

    def do_POST(self):
        if not self._auth_ok():
            return self._need_auth()
        u = urllib.parse.urlparse(self.path)
        path = u.path

        if path.startswith("/api/ptz/"):
            d = path[len("/api/ptz/"):].strip("/")
            qs = urllib.parse.parse_qs(u.query)
            try:
                speed = int(qs.get("speed", ["5"])[0])
            except ValueError:
                speed = 5
            try:
                ms = int(qs.get("ms", ["900"])[0])
            except ValueError:
                ms = 900
            ms = max(150, min(ms, 4000))
            speed = max(0.5, min(float(speed), 7))   # 0..7 scale -> ONVIF 0..1
            hold = qs.get("hold", ["0"])[0] in ("1", "true", "yes")

            # Drive back to the saved "front" view. This camera cannot report
            # or accept an absolute position, so the daemon closes the loop on
            # the picture; it takes several seconds, hence the long timeout.
            if d == "home":
                return self._send(200, json.dumps(ptz_raw({"cmd": "home"},
                                                          timeout=300.0)))
            if d == "home/save":
                return self._send(200, json.dumps(
                    ptz_raw({"cmd": "home/save"}, timeout=30.0)))
            if d == "home/status":
                return self._send(200, json.dumps(
                    ptz_raw({"cmd": "home/status"}, timeout=30.0)))
            if d == "home/clear":
                return self._send(200, json.dumps(
                    ptz_raw({"cmd": "home/clear"}, timeout=15.0)))

            if d == "stop":
                return self._send(200, json.dumps(ptz("stop")))
            if d == "center":
                # Legacy alias. GotoHomePosition is a no-op on this camera,
                # so this now runs the picture-feedback version.
                return self._send(200, json.dumps(ptz("center")))
            if d not in PTZ_DIRS:
                return self._send(400, json.dumps({
                    "ok": False, "error": f"arah tidak didukung: {d}",
                    "valid": list(PTZ_DIRS) + ["stop", "center", "home",
                                               "home/save", "home/status"]}))
            return self._send(200, json.dumps(
                ptz(d, action="hold" if hold else "start", speed=speed, ms=ms)))

        if path == "/api/snapshot":
            name = take_snapshot()
            if not name:
                return self._send(500, json.dumps({"ok": False, "error": "snapshot failed"}))
            return self._send(200, json.dumps({"ok": True, "url": "/snap/" + name}))

        if path.startswith("/api/record/"):
            mode = path[len("/api/record/"):]
            if not os.path.exists("/opt/cctv/recmanual.sh"):
                return self._send(500, json.dumps({"ok": False, "error": "helper missing"}))
            r = subprocess.run(["/opt/cctv/recmanual.sh", mode],
                              capture_output=True, text=True, timeout=25)
            return self._send(200, json.dumps({"ok": r.returncode == 0,
                                              "out": (r.stdout or "")[:300]}))

        return self._send(404, json.dumps({"error": "not found"}))


def _cache_janitor():
    """Trim the playback cache on start and every 30 minutes."""
    while True:
        prune_play_cache()
        hls_stop_if_idle()
        time.sleep(1800)


def _hls_janitor():
    """Stop the HLS muxer shortly after the last viewer goes away."""
    time.sleep(20)
    while True:
        try:
            hls_stop_if_idle()
        except Exception:
            pass
        time.sleep(30)


def main():
    port = int(os.environ.get("CCTV_PORT", "8090"))
    threading.Thread(target=_cache_janitor, daemon=True).start()
    threading.Thread(target=_hls_janitor, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"cctv web server on 127.0.0.1:{port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
