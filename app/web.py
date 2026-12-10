#!/usr/bin/env python3
"""CCTV web/API server on Armbian, for every camera in cams.py.

Every camera-specific endpoint takes ``?cam=<id>`` (default: the first
camera, so old bookmarks and scripts keep working).

Serves:
  /                 -> UI (live view, recordings, PTZ, motion events)
  /api/cameras      -> the configured cameras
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
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cams  # noqa: E402
import health  # noqa: E402

GO2RTC = os.environ.get("GO2RTC_URL", "http://127.0.0.1:1984")
HLS_BASE = GO2RTC + "/api"
_HDD = os.environ.get("HDD_MOUNT", "/mnt/hdd")
SNAP_DIR = os.path.join(_HDD, "cctv/snap")
ENV_FILE = os.environ.get("CCTV_ENV_FILE", "/opt/cctv/web.env")

CAMS = cams.load()
CAM_BY_ID = {c["id"]: c for c in CAMS}
DEFAULT_CAM = CAMS[0]

USER = os.environ.get("CCTV_USER", "admin")
PASSWORD = os.environ.get("CCTV_PASS", "")
# Only for local development: serve without a password.
NO_AUTH = os.environ.get("CCTV_NO_AUTH") == "1"
BRAND = "CCTV"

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


# ----------------------------------------------------------------------------
# Login: a session cookie instead of HTTP Basic.
#
# Basic auth was checked twice -- by web.py for the panel and by nginx (its
# own htpasswd) for the video WebSocket -- and a phone's browser asked again
# for the WebSocket and forgot it all on every restart: "asks for the password
# although it is right". Now /login sets a signed cookie (SESSION_DAYS), web.py
# is the only checker, and nginx asks it (auth_request -> /api/auth/ws).
#
# The cookie is HMAC-signed with a random key kept on the box AND the panel
# password, so changing CCTV_PASS logs every device out.
# ----------------------------------------------------------------------------
SESSION_COOKIE = "cctv_s"
SESSION_DAYS = 60
SESSION_KEY_FILE = os.environ.get("CCTV_SESSION_KEY", os.path.join(cams.STATE_ROOT, "session.key"))
PUBLIC_FILE = os.environ.get("CCTV_PUBLIC_FILE", os.path.join(cams.STATE_ROOT, "public_view.json"))
_session_key = None


def _key():
    global _session_key
    if _session_key is None:
        try:
            with open(SESSION_KEY_FILE, "rb") as fh:
                k = fh.read()
            if len(k) < 32:
                raise OSError
        except OSError:
            k = secrets.token_bytes(32)
            try:
                fd = os.open(SESSION_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(k)
            except OSError:
                pass            # sessions then last until web.py restarts
        _session_key = k
    return _session_key + PASSWORD.encode()


def check_password(user, pw):
    if not PASSWORD:
        return False
    ok_u = hmac.compare_digest(user.encode(), USER.encode())
    ok_p = hmac.compare_digest(pw.encode(), PASSWORD.encode())
    return ok_u and ok_p


def make_session(user):
    body = base64.urlsafe_b64encode(json.dumps(
        {"u": user, "e": int(time.time()) + SESSION_DAYS * 86400}).encode()).decode().rstrip("=")
    sig = hmac.new(_key(), body.encode(), hashlib.sha256).hexdigest()
    return body + "." + sig


def check_session(tok):
    if not tok or "." not in tok or not PASSWORD:
        return False
    body, _, sig = tok.rpartition(".")
    want = hmac.new(_key(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, want):
        return False
    try:
        d = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, TypeError):
        return False
    return d.get("u") == USER and int(d.get("e", 0)) > time.time()


def public_view():
    """Anyone may WATCH the live picture (no PTZ, mic, history, settings)."""
    env = os.environ.get("CCTV_PUBLIC_VIEW")
    if env in ("0", "1"):
        return env == "1"
    try:
        with open(PUBLIC_FILE, "r", encoding="utf-8") as fh:
            return bool(json.load(fh).get("enabled"))
    except (OSError, ValueError, AttributeError):
        return False


def set_public_view(on):
    tmp = PUBLIC_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"enabled": bool(on)}, fh)
    os.replace(tmp, PUBLIC_FILE)
    return bool(on)


# Login attempts: LOGIN_MAX_FAIL wrong passwords from one address in
# LOGIN_WINDOW seconds lock that address out for the rest of the window.
LOGIN_MAX_FAIL, LOGIN_WINDOW = 8, 600
_login_fail = {}
_login_lock = threading.Lock()


def login_blocked(ip):
    now = time.time()
    with _login_lock:
        ts = [t for t in _login_fail.get(ip, []) if now - t < LOGIN_WINDOW]
        _login_fail[ip] = ts
        return int(LOGIN_WINDOW - (now - ts[0])) if len(ts) >= LOGIN_MAX_FAIL else 0


def login_failed(ip):
    with _login_lock:
        _login_fail.setdefault(ip, []).append(time.time())
        if len(_login_fail) > 5000:
            _login_fail.clear()


def login_ok(ip):
    with _login_lock:
        _login_fail.pop(ip, None)


def _safe_next(nxt):
    """Only a path on this site: no //host, no scheme."""
    return nxt if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt else "/"


def _html_esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&#39;"))


LOGIN_HTML = """<!doctype html>
<html lang="id"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Masuk · BRAND</title>
<meta name="theme-color" content="#0E1013">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/icon-192.png">
<style>
:root{--bg:#FFFFFF;--panel:#F1F2F4;--card:#FFFFFF;--ink:#111316;--muted:#5A606A;--line:#D9DCE1;--accent:#F5A524;--rec:#E5484D}
@media (prefers-color-scheme: dark){:root{--bg:#0E1013;--panel:#171A1F;--card:#1D2127;--ink:#E8EAED;--muted:#9AA1AB;--line:#2A2F37}}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;min-height:100dvh;display:flex;align-items:center;justify-content:center;
  background:var(--bg);color:var(--ink);font:15px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;padding:16px}
form{width:100%;max-width:360px;background:var(--panel);border-radius:20px;padding:26px 22px}
h1{margin:0 0 4px;font-size:22px}
p.sub{margin:0 0 18px;color:var(--muted);font-size:13px}
label{display:block;font-size:13px;font-weight:600;margin:12px 0 6px}
.f{display:flex;align-items:center;background:var(--card);border:1px solid var(--line);border-radius:12px}
.f:focus-within{border-color:var(--accent)}
input{flex:1;min-width:0;border:0;background:transparent;color:var(--ink);font:inherit;font-size:16px;padding:12px 14px;outline:0}
.eye{border:0;background:transparent;color:var(--muted);font:inherit;font-size:13px;font-weight:600;padding:0 14px;cursor:pointer}
button.go{width:100%;margin-top:18px;border:0;border-radius:12px;background:var(--accent);color:#111316;font:inherit;font-weight:800;padding:13px;cursor:pointer}
.err{margin:12px 0 0;padding:10px 12px;border-radius:10px;background:color-mix(in srgb,var(--rec) 18%,transparent);color:var(--ink);font-size:13px}
.alt{display:block;text-align:center;margin-top:14px;color:var(--muted);font-size:13px}
.by{display:flex;align-items:center;justify-content:center;gap:6px;margin-top:18px;padding-top:14px;
  border-top:1px solid var(--line);color:var(--muted);font-size:12px;text-decoration:none}
.by:hover{color:var(--ink)}
</style></head><body>
<form method="post" action="/login" autocomplete="on">
  <h1>BRAND</h1>
  <p class="sub">Masuk untuk PTZ, mikrofon, rekaman, dan pengaturan. Perangkat ini diingat 60 hari.</p>
  {{error}}
  <input type="hidden" name="next" value="{{next}}">
  <label for="u">Nama pengguna</label>
  <div class="f"><input id="u" name="user" autocomplete="username" autocapitalize="off" autocorrect="off" spellcheck="false" required></div>
  <label for="p">Kata sandi</label>
  <div class="f"><input id="p" name="pass" type="password" autocomplete="current-password" autocapitalize="off" autocorrect="off" spellcheck="false" required>
    <button type="button" class="eye" onclick="var p=document.getElementById('p');p.type=p.type==='password'?'text':'password';this.textContent=p.type==='password'?'Lihat':'Sembunyi'">Lihat</button></div>
  <button class="go" type="submit">Masuk</button>
  {{guest}}
  <a class="by" href="https://github.com/ahwanulm/cctv-nvr" target="_blank" rel="noopener">
    <svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12 .5A11.5 11.5 0 0 0 8.36 22.9c.58.1.79-.25.79-.56v-2c-3.2.7-3.88-1.37-3.88-1.37-.52-1.33-1.28-1.69-1.28-1.69-1.04-.71.08-.7.08-.7 1.15.08 1.76 1.18 1.76 1.18 1.03 1.76 2.7 1.25 3.36.96.1-.75.4-1.25.73-1.54-2.56-.29-5.25-1.28-5.25-5.7 0-1.26.45-2.29 1.18-3.1-.12-.29-.51-1.46.11-3.05 0 0 .97-.31 3.17 1.18a11 11 0 0 1 5.77 0c2.2-1.49 3.17-1.18 3.17-1.18.63 1.59.23 2.76.11 3.05.74.81 1.18 1.84 1.18 3.1 0 4.43-2.7 5.4-5.27 5.69.41.36.78 1.06.78 2.14v3.17c0 .31.21.67.8.56A11.5 11.5 0 0 0 12 .5z"/></svg>
    by ahwanulm · cctv-nvr</a>
</form>
</body></html>
"""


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
_hls_last_use = {}      # camera id -> last /hls/ request
_hls_lock = threading.Lock()


def hls_touch(cam):
    _hls_last_use[cam["id"]] = time.time()


def hls_running(cam):
    try:
        out = subprocess.run(["systemctl", "is-active", cam["hls_unit"]],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() == "active"
    except Exception:
        return os.path.exists(os.path.join(cam["hls_dir"], "index.m3u8"))


def hls_start(cam):
    """Start the muxer once; concurrent callers do not stack up."""
    with _hls_lock:
        if hls_running(cam):
            return
        try:
            subprocess.run(["systemctl", "start", cam["hls_unit"]],
                           capture_output=True, timeout=20)
        except Exception:
            pass


def hls_stop_if_idle():
    for cam in CAMS:
        last = _hls_last_use.get(cam["id"], 0.0)
        if not last:
            # Nothing used HLS since this process started -- but a muxer may
            # still be running from before a restart, and with no timestamp it
            # was never stopped (found running on the box after a deploy).
            # Give it one idle period from now, then stop it like any other.
            if hls_running(cam):
                _hls_last_use[cam["id"]] = time.time()
            continue
        if time.time() - last < HLS_IDLE_SECS:
            continue
        with _hls_lock:
            try:
                subprocess.run(["systemctl", "stop", cam["hls_unit"]],
                               capture_output=True, timeout=20)
            except Exception:
                pass


_MOOV_CACHE = {}


def mp4_closed(path, size, mtime):
    """An MP4 is playable only once its moov atom is written (file closed)."""
    key = (path, size, mtime)
    if key in _MOOV_CACHE:
        return _MOOV_CACHE[key]
    # Read the atom headers at the START of the file instead of scanning the
    # tail for b"moov". The scan read the last 2 MB of every file: listing one
    # day (~570 segments) pulled over 1 GB off the HDD and took > 60 s; walking
    # to the moov at the end still cost a random seek per file (18 s cold).
    #
    # Measured on this recorder: a closed segment is ftyp, free, mdat(<size>),
    # moov. One still being written -- or cut off by a power loss -- has
    # mdat with size 0, because ffmpeg only fills the mdat size in when it
    # writes the trailer. So the first ~64 bytes decide it.
    closed = False
    try:
        with open(path, "rb") as fh:
            head = fh.read(256)
        off = 0
        while off + 8 <= len(head):
            n = int.from_bytes(head[off:off + 4], "big")
            kind = head[off + 4:off + 8]
            if n == 1 and off + 16 <= len(head):
                n = int.from_bytes(head[off + 8:off + 16], "big")
            if kind == b"moov":            # faststart layout: moov up front
                closed = True
                break
            if kind == b"mdat":
                # 0 = "runs to end of file", i.e. no trailer written yet
                closed = n >= 8 and off + n < size
                break
            if n < 8:
                break
            off += n
    except OSError:
        closed = False
    if len(_MOOV_CACHE) > 4000:
        _MOOV_CACHE.clear()
    _MOOV_CACHE[key] = closed
    return closed


# --- playback cache ------------------------------------------------------
# Browsers cannot decode HEVC, so a clip is transcoded once and cached.
#
# Measured on this S905X with live view running: the 2304x1296 main stream
# transcodes at ~0.85x real time (a 2-minute clip ~2.5 min), and every click
# used to start its own job that was never cancelled -- four ran at once (load
# 7.9) and none finished. Hence:
#   * the source is the substream recording when there is one (~7x real
#     time, ~17 s per clip), the main stream only for older clips;
#   * at most PLAY_JOBS conversions at a time;
#   * a job nobody has polled for PLAY_STALE seconds (the viewer clicked
#     another clip or closed the tab) is killed.
PLAY_CACHE = os.path.join(_HDD, "cctv/playcache")
PLAY_JOBS = 1
PLAY_STALE = 12.0
_play_lock = threading.Lock()
_play_jobs = {}     # cached path -> {"proc", "seen", "dur", "prog", "part"}


def playback_key(full):
    """Stable cache name from path + size + mtime (changes when re-recorded)."""
    st = os.stat(full)
    raw = f"{os.path.realpath(full)}|{st.st_size}|{int(st.st_mtime)}"
    import hashlib
    return hashlib.sha1(raw.encode()).hexdigest()[:20]


def playback_source(full):
    """The file to convert for ``full``: its substream twin if usable.

    The twin lives in the camera's rec-sub/, the sibling of the rec/ that
    holds ``full`` (rec/<day>/<name> -> rec-sub/<day>/...).
    """
    rec_sub_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(full))), "rec-sub")
    # The two recorders cut on their own keyframes, so a segment's name can
    # differ by a few seconds between streams (main 13:00:02, sub 13:00:00).
    # Match the sub segment whose start is nearest, within SUB_MATCH seconds.
    m = _SEG_RE.fullmatch(os.path.basename(full))
    if not m:
        return full, False
    t0 = datetime.datetime.strptime(m.group(1), "%Y%m%d-%H%M%S")
    day = os.path.basename(os.path.dirname(full))
    best = None
    for p in glob.glob(os.path.join(rec_sub_dir, day, t0.strftime("%Y%m%d-%H") + "*.mp4")) + \
            glob.glob(os.path.join(rec_sub_dir, day, (t0 - datetime.timedelta(minutes=1)).strftime("%Y%m%d-%H%M") + "*.mp4")):
        sm = _SEG_RE.fullmatch(os.path.basename(p))
        if not sm:
            continue
        dt = abs((datetime.datetime.strptime(sm.group(1), "%Y%m%d-%H%M%S") - t0).total_seconds())
        if dt <= SUB_MATCH and (best is None or dt < best[0]):
            best = (dt, p)
    if best:
        sub = best[1]
        try:
            st = os.stat(sub)
            if st.st_size > 1024 and mp4_closed(sub, st.st_size, int(st.st_mtime)):
                return sub, True
        except OSError:
            pass
    return full, False


SUB_MATCH = 10


def _clip_seconds(path):
    m = _SEG_RE.fullmatch(os.path.basename(path))
    try:
        start = datetime.datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").timestamp()
        d = os.path.getmtime(path) - start
        return d if 5 <= d <= 900 else 120.0
    except Exception:
        return 120.0


def _job_progress(job):
    """0..99 from ffmpeg's -progress file (out_time_us of the last block)."""
    try:
        with open(job["prog"], "r", encoding="utf-8") as fh:
            txt = fh.read()[-2000:]
        us = [int(x) for x in re.findall(r"out_time_us=(\d+)", txt)]
        if us:
            return max(0, min(99, int(us[-1] / 1e6 / job["dur"] * 100)))
    except (OSError, ValueError):
        pass
    return 0


def _kill_job(cached, job):
    try:
        job["proc"].kill()
    except Exception:
        pass
    for p in (job["part"], job["prog"]):
        try:
            os.remove(p)
        except OSError:
            pass
    _play_jobs.pop(cached, None)


def reap_play_jobs():
    """Finish completed jobs and kill abandoned ones. Called often."""
    now = time.time()
    with _play_lock:
        for cached, job in list(_play_jobs.items()):
            rc = job["proc"].poll()
            if rc is not None:
                if rc == 0 and os.path.isfile(job["part"]) and os.path.getsize(job["part"]) > 10000:
                    os.replace(job["part"], cached)
                _kill_job(cached, job)
            elif now - job["seen"] > PLAY_STALE:
                _kill_job(cached, job)


_codec_cache = {}


def clip_codec(path):
    """'h264' | 'hevc' | None, from the sample description in the moov.

    The recorder writes moov at the END of each segment (measured layout: ftyp,
    free, mdat, moov ~9 kB), so the last 64 kB always hold the stsd entry. A
    closed segment never changes, hence the cache.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_size, int(st.st_mtime))
    if key in _codec_cache:
        return _codec_cache[key]
    codec = None
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, st.st_size - 65536))
            tail = fh.read()
        if b"avc1" in tail or b"avc3" in tail:
            codec = "h264"
        elif b"hvc1" in tail or b"hev1" in tail:
            codec = "hevc"
    except OSError:
        pass
    if len(_codec_cache) > 20000:
        _codec_cache.clear()
    _codec_cache[key] = codec
    return codec


def playback_state(full):
    """("ready", path) | ("working", pct) | ("queued", 0) for one clip."""
    # The camera records H.264 since 29 Nov (switched over ONVIF from H.265):
    # every browser decodes that, so the recording itself is the playback file
    # -- no conversion, instant, seekable, and the next clip can be preloaded
    # for gapless play. Only older HEVC clips still go through the converter.
    if clip_codec(full) == "h264":
        return "ready", full
    src, is_sub = playback_source(full)
    cached = os.path.join(PLAY_CACHE, playback_key(src) + ".mp4")
    if os.path.isfile(cached) and os.path.getsize(cached) > 10000:
        return "ready", cached
    reap_play_jobs()
    with _play_lock:
        job = _play_jobs.get(cached)
        if job:
            job["seen"] = time.time()
            return "working", _job_progress(job)
        if len(_play_jobs) >= PLAY_JOBS:
            return "queued", 0
        os.makedirs(PLAY_CACHE, exist_ok=True)
        part = cached + ".part.mp4"
        prog = cached + ".progress"
        cmd = [
            "nice", "-n", "19", "ionice", "-c", "3",
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-threads", "2",
            "-i", src, "-an",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
            "-vf", "scale='min(854,iw)':-2",
            "-movflags", "+faststart",
            "-progress", prog,
            "-f", "mp4", part,
        ]
        if not is_sub:
            # main stream only: the cheaper HEVC decode modes buy ~20 %
            cmd[cmd.index("-i"):cmd.index("-i")] = ["-flags2", "+fast", "-skip_loop_filter", "all"]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _play_jobs[cached] = {"proc": proc, "seen": time.time(), "part": part,
                              "prog": prog, "dur": _clip_seconds(src)}
        return "working", 0


def _play_reaper():
    # Leftovers of jobs killed by a restart can never complete.
    for p in glob.glob(os.path.join(PLAY_CACHE, "*.part.mp4")) + \
            glob.glob(os.path.join(PLAY_CACHE, "*.progress")):
        try:
            os.remove(p)
        except OSError:
            pass
    while True:
        try:
            reap_play_jobs()
        except Exception:
            pass
        time.sleep(3)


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


def rec_list(cam, limit=200):
    rec_dir = cam["rec_dir"]
    items = []
    for p in glob.glob(os.path.join(rec_dir, "**", "*.mp4"), recursive=True):
        try:
            st = os.stat(p)
        except OSError:
            continue
        if st.st_size < 1024:
            continue
        rel = os.path.relpath(p, rec_dir)
        items.append({
            "file": rel,
            "size": st.st_size,
            "mtime": int(st.st_mtime),
            "when": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            "active": not mp4_closed(p, st.st_size, int(st.st_mtime)),
        })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items[:limit]


_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_SEG_RE = re.compile(r"(\d{8}-\d{6})\.mp4")


def rec_day(cam, day):
    """Every segment of one day, oldest first, with its real START time.

    The recorder names each segment after the moment it began
    (``%Y%m%d-%H%M%S.mp4``), while mtime is when it was last written, i.e. its
    end. The timeline needs the start, so it comes from the name.

    Fast path: a segment that is finished (closed, or given up on as broken)
    never changes again, so its entry is kept in _SEG_DONE and the file is not
    even stat()ed on the next call. Measured on the box with 708 segments in
    a day: stat() on this HDD costs ~0.6 ms per file, and the whole call took
    0.7-0.8 s with the moov cache warm (1.8 s cold) -- 1.4 s through the
    tunnel, every 30 s per open panel, and the panel showed "belum ada
    rekaman" until it answered. Now only new and still-growing files are
    looked at.
    """
    items = []
    now = time.time()
    rec_dir = cam["rec_dir"]
    for p in _day_files(cam, day):
        done = _SEG_DONE.get(p)
        if done is not None:
            items.append(done)
            continue
        name = os.path.basename(p)
        try:
            st = os.stat(p)
        except OSError:
            continue
        if st.st_size < 1024:
            continue
        s = name[:15]                              # YYYYMMDD-HHMMSS
        start_ts = int(time.mktime((int(s[0:4]), int(s[4:6]), int(s[6:8]),
                                    int(s[9:11]), int(s[11:13]), int(s[13:15]), 0, 0, -1)))
        closed = mp4_closed(p, st.st_size, int(st.st_mtime))
        # An unclosed file is "being recorded" only while ffmpeg still writes
        # it. One that stopped growing minutes ago lost its trailer (power cut,
        # killed ffmpeg) and will never become playable -- say so instead of
        # showing "sedang direkam" forever.
        live = not closed and now - st.st_mtime < STALE_SECS
        item = {
            "file": os.path.basename(os.path.dirname(p)) + "/" + name,
            "size": st.st_size,
            "start": f"{s[9:11]}:{s[11:13]}:{s[13:15]}",
            "start_ts": start_ts,
            "end_ts": int(st.st_mtime),
            "active": live,
            "broken": not closed and not live,
        }
        if os.path.dirname(os.path.dirname(p)) != rec_dir.rstrip("/"):
            item["file"] = os.path.relpath(p, rec_dir)          # not <day>/<name>
        if not live:
            if len(_SEG_DONE) > 40000:      # 2 cameras x 14 days is ~14 000
                _SEG_DONE.clear()
            _SEG_DONE[p] = item
        items.append(item)
    items.sort(key=lambda x: x["start_ts"])
    return items


# path -> rec_day() entry of a segment that will not change any more
_SEG_DONE = {}


STALE_SECS = 180   # a segment is 120 s; no write for longer means ffmpeg is gone


def _day_files(cam, day):
    """Segments that BELONG to ``day``, wherever they were filed.

    The recorder used to keep writing into the previous day's folder after
    midnight, so a day's morning can sit in yesterday's folder. The segment
    name carries the real date, so select by name across both folders.
    """
    stamp = day.replace("-", "")
    prev = (datetime.date.fromisoformat(day) - datetime.timedelta(days=1)).isoformat()
    out = []
    for d in (prev, day):
        for p in glob.glob(os.path.join(cam["rec_dir"], d, stamp + "-*.mp4")):
            if _SEG_RE.fullmatch(os.path.basename(p)):
                out.append(p)
    return out


_ev_cache = {}     # camera id -> {"key", "items"}


def _read_events(cam):
    """All local events of one camera, parsed once per change of the file.

    The file now holds 14 days (thousands of lines) and the panel polls it
    every 30 s, so parsing it on every request would be wasted CPU on the STB.
    """
    path = os.path.join(cam["motion_dir"], "events.jsonl")
    side = os.path.join(cam["motion_dir"], "persons.jsonl")
    cache = _ev_cache.setdefault(cam["id"], {"key": None, "items": []})
    try:
        st = os.stat(path)
    except OSError:
        return []
    try:
        ss = os.stat(side)
        skey = (ss.st_mtime_ns, ss.st_size)
    except OSError:
        skey = None
    key = (st.st_mtime_ns, st.st_size, skey)
    if cache["key"] == key:
        return cache["items"]
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return []
    # person labels added later by `person.py --backfill` for events that
    # predate the person check (kept in a sidecar, see person.backfill)
    labels = {}
    if skey:
        try:
            with open(side, "r", encoding="utf-8") as fh:
                for l in fh:
                    try:
                        r = json.loads(l)
                        labels[r["img"]] = r
                    except (ValueError, KeyError):
                        continue
        except OSError:
            pass
    cache["key"] = key
    cache["items"] = out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except Exception:
            continue
        r = labels.get(e.get("img"))
        # backfill labels fill gaps; "override" records (person.py
        # --relabel-ir: night photos re-checked with the IR threshold) win
        if r and ("person" not in e or r.get("override")):
            e["person"], e["boxes"] = r.get("person"), r.get("boxes", [])
        out.append(e)
    return out


PERSON_CONF = float(os.environ.get("PERSON_CONF", "0.18"))   # same as person.py


def is_person(e):
    p = e.get("person")
    return p is not None and p >= PERSON_CONF


def days_list(cam, limit=14):
    """Days that have recordings or motion, newest first, with counts."""
    counts = {}
    rec_dir = cam["rec_dir"]
    try:
        for d in os.listdir(rec_dir):
            if not _DAY_RE.fullmatch(d):
                continue
            # count by the date in the segment NAME (see _day_files)
            for p in glob.glob(os.path.join(rec_dir, d, "*.mp4")):
                m = _SEG_RE.fullmatch(os.path.basename(p))
                if m:
                    s = m.group(1)
                    k = f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
                    counts.setdefault(k, [0, 0])[0] += 1
    except OSError:
        pass
    persons = {}
    for e in _read_events(cam):
        d = str(e.get("time", ""))[:10]
        if _DAY_RE.fullmatch(d):
            counts.setdefault(d, [0, 0])[1] += 1
            if is_person(e):
                persons[d] = persons.get(d, 0) + 1
    days = sorted(counts, reverse=True)[:limit]
    return [{"day": d, "clips": counts[d][0], "events": counts[d][1],
             "persons": persons.get(d, 0)} for d in days]


def unit_active(unit):
    try:
        r = subprocess.run(["systemctl", "is-active", unit],
                           capture_output=True, text=True, timeout=5)
        return r.stdout.strip() == "active"
    except Exception:
        return False


def motion_info(cam):
    """Motion service status + counters for one camera."""
    out = {"active": unit_active(cam["motion_unit"]), "events": 0, "last": None}
    events = _read_events(cam)
    out["events"] = len(events)
    if events:
        out["last"] = events[-1].get("time")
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


def take_snapshot(cam):
    """Grab a JPEG via go2rtc instead of spawning a new ffmpeg + RTSP session.

    The camera allows only 2 RTSP sessions, and go2rtc already holds both, so
    opening another connection from here used to break the live stream and the
    motion detector.
    """
    os.makedirs(SNAP_DIR, exist_ok=True)
    tag = "" if cam["legacy"] else cam["id"] + "-"
    name = datetime.datetime.now().strftime(f"snap-{tag}%Y%m%d-%H%M%S.jpg")
    path = os.path.join(SNAP_DIR, name)
    url = f"{GO2RTC}/api/frame.jpeg?src={cam['streams']['main']}"
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            data = r.read()
        if len(data) < 1000:
            return None
        if cams.rotation(cam) == 180:
            # mounted upside down: the snapshot opens in a plain tab, so turn
            # the file itself; keep the original if ffmpeg fails
            turned = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", "pipe:0", "-vf", "hflip,vflip",
                 "-q:v", "2", "-f", "mjpeg", "pipe:1"],
                input=data, capture_output=True, timeout=15).stdout
            if len(turned) >= 1000:
                data = turned
        with open(path, "wb") as fh:
            fh.write(data)
    except Exception:
        return None
    return name


PTZ_DIRS = ("up", "down", "left", "right")


def ptz_sock(cam):
    # PTZ_SOCK overrides only the first camera's socket (local development)
    if cam is DEFAULT_CAM and os.environ.get("PTZ_SOCK"):
        return os.environ["PTZ_SOCK"]
    return cam["ptz_sock"]


def ptz_raw(cam, req, timeout=6.0):
    """Send one request to this camera's PTZ daemon."""
    sock = ptz_sock(cam)
    if not cam.get("ptz"):
        return {"ok": False, "error": f"{cam['name']} tidak punya PTZ"}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(sock)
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
                "error": f"daemon PTZ tidak berjalan ({sock})"}


def ptz(cam, dirname, action="start", speed=5, ms=900):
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
    return ptz_raw(cam, req, timeout=timeout)


def motion_events(cam, limit=20, day=None):
    """Local motion events (preferred), fallback to Ezviz cloud alarms.

    With ``day`` only that day's local events are returned and there is no
    cloud fallback: an empty day is a real answer, not a missing detector.
    The cloud fallback exists only for the original (Ezviz) camera.
    """
    items = []
    events = _read_events(cam)
    if day:
        events = [e for e in events if str(e.get("time", "")).startswith(day)]
    q = "?cam=" + urllib.parse.quote(cam["id"])
    for e in reversed(events[-limit:]):
        items.append({"time": e.get("time"), "ts": e.get("ts"),
                      "pic": "/motion/" + urllib.parse.quote(e.get("img", "")) + q,
                      "detail": e.get("detail"), "src": "lokal",
                      # None = not checked (no model / not backfilled yet)
                      "person": e.get("person"), "boxes": e.get("boxes") or [],
                      "is_person": is_person(e)})
    if items or day or not cam["legacy"]:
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


# The panel lives in its own file next to this one so it can be edited as HTML.
# Re-read when its mtime changes, so a deploy needs no restart for UI tweaks.
APP_DIR = os.path.dirname(os.path.abspath(__file__))
PANEL_FILE = os.path.join(APP_DIR, "panel.html")
# installable panel (see app/manifest.webmanifest, app/sw.js)
PWA_FILES = {
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/icon-maskable-512.png": ("icon-maskable-512.png", "image/png"),
}
_panel_cache = {"mtime": None, "html": ""}
# Lab 3D: a 3D model of the house that shows the cameras, recorder and HDD live
# (app/lab3d.html). three.js r170 (MIT) is kept in app/three/ so it works on the
# LAN without internet.
LAB3D_FILE = os.path.join(APP_DIR, "lab3d.html")
THREE_DIR = os.path.join(APP_DIR, "three")


def lab3d_html():
    try:
        with open(LAB3D_FILE, "r", encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return "<!doctype html><title>Lab 3D</title><p>lab3d.html tidak ditemukan</p>"


def panel_html():
    try:
        mtime = os.path.getmtime(PANEL_FILE)
        if mtime != _panel_cache["mtime"]:
            with open(PANEL_FILE, "r", encoding="utf-8") as fh:
                _panel_cache["html"] = fh.read().replace("BRAND", BRAND)
            _panel_cache["mtime"] = mtime
    except OSError:
        return "<!doctype html><title>CCTV</title><p>panel.html tidak ditemukan</p>"
    return _panel_cache["html"]


MANUAL_MARK = "/opt/cctv/manual-record"

# Areas the motion detector ignores; motion.py re-reads the file on change.
MAX_ZONES = 20


def zones_file(cam):
    # MOTION_ZONES overrides only the first camera's file (local development)
    if cam is DEFAULT_CAM and os.environ.get("MOTION_ZONES"):
        return os.environ["MOTION_ZONES"]
    return cam["zones"]


def read_zones(cam):
    try:
        with open(zones_file(cam), "r", encoding="utf-8") as fh:
            return json.load(fh).get("ignore", [])
    except (OSError, ValueError):
        return []


def write_zones(cam, rects):
    """Validate [[x0,y0,x1,y1], ...] in 0..1 and store them atomically."""
    if not isinstance(rects, list) or len(rects) > MAX_ZONES:
        raise ValueError(f"maksimal {MAX_ZONES} zona")
    out = []
    for r in rects:
        if not isinstance(r, list) or len(r) != 4:
            raise ValueError("setiap zona harus [x0, y0, x1, y1]")
        x0, y0, x1, y1 = (round(min(1.0, max(0.0, float(v))), 4) for v in r)
        if x1 - x0 < 0.01 or y1 - y0 < 0.01:
            continue                       # a click, not a rectangle
        out.append([x0, y0, x1, y1])
    path = zones_file(cam)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"ignore": out}, fh)
    os.replace(tmp, path)
    return out


# ----------------------------------------------------------------------------
# Talk: the viewer's microphone to the camera's speaker ("Bicara").
#
#   browser mic --WebSocket /api/talk (PCM s16le 16 kHz)--> web.py
#     --streaming WAV /talk/feed/<token>--> ffmpeg (spawned by go2rtc)
#     --> go2rtc --> the camera's two-way audio backchannel
#
# go2rtc "plays" a source into a stream that has a backchannel when asked
# POST /api/streams?dst=<stream>&src=<source>, and stops on an empty src. The
# backchannel rides on the RTSP session go2rtc already holds (<id>_main), so
# no third session is opened to the camera. WebRTC is not used: the panel is
# reached through a Cloudflare tunnel that carries HTTP/WebSocket only.
# A camera whose RTSP has no backchannel can name another go2rtc stream that
# has one (e.g. isapi://) as "talk_stream" in cameras.json.
# ----------------------------------------------------------------------------
TALK_RATE = 16000
TALK_CHUNKS = 15              # ~0.6 s of 40 ms chunks; older ones are dropped
_talk_sessions = {}           # token -> TalkSession
_talk_busy = {}               # camera id -> TalkSession
_talk_lock = threading.Lock()
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def talk_stream(cam):
    return cam.get("talk_stream") or cam["streams"]["main"]


def _talk_codec_arg(codec):
    """go2rtc's ``#audio=`` value for a backchannel codec like PCMA/8000."""
    parts = codec.split("/")
    name = parts[0].upper()
    try:
        rate = int(parts[1]) if len(parts) > 1 else 8000
    except ValueError:
        rate = 8000
    if name in ("PCMA", "PCMU"):
        n = name.lower()
        return n if rate == 8000 else f"{n}/{rate}" if rate in (16000, 48000) else None
    if name == "L16":
        return f"pcm/{rate}" if rate in (8000, 16000, 48000) else None
    if name in ("MPEG4-GENERIC", "AAC"):
        return "aac"
    if name == "OPUS":
        return "opus"
    return None


def talk_info(cam):
    """{"ok": True, "codec": ..} when the camera can be spoken to, else a reason."""
    if not cam.get("talk", True):
        return {"ok": False, "reason": "bicara dimatikan untuk kamera ini (cameras.json)"}
    name = talk_stream(cam)
    try:
        _, body, _ = http_get(GO2RTC + "/api/streams?src=" + urllib.parse.quote(name), timeout=4)
        info = json.loads(body.decode() or "{}")
    except Exception:
        return {"ok": False, "reason": "go2rtc tidak menjawab"}
    seen = []
    for p in (info or {}).get("producers") or []:
        for m in p.get("medias") or []:
            parts = [s.strip() for s in str(m).split(",")]
            if len(parts) < 3 or parts[0] != "audio" or parts[1] != "sendonly":
                continue
            for codec in parts[2:]:
                arg = _talk_codec_arg(codec)
                if arg:
                    return {"ok": True, "codec": codec, "arg": arg, "stream": name}
                seen.append(codec)
    if seen:
        return {"ok": False, "reason": "codec audio kamera belum didukung: " + ", ".join(seen)}
    if not (info or {}).get("producers"):
        return {"ok": False, "reason": f"stream {name} tidak aktif di go2rtc"}
    return {"ok": False, "reason": "kamera tidak menawarkan audio dua arah (backchannel) "
                                   f"di stream {name}"}


def listen_info(cam):
    """Does the live stream carry the camera's microphone? None = cannot tell.

    The panel's "Dengar" asks go2rtc for an audio codec; this says whether
    there is one to get. The H6C's mic comes through h6c_hd / h6c_mse
    (their second, ?audio source in go2rtc.yaml); the V380 puts no audio in its RTSP at all
    (DESCRIBE: one video track), though its ONVIF lists an AAC encoder.
    go2rtc lists a stream's tracks only while it runs, hence None.
    """
    seen = False
    for name in (cam["streams"]["hd"], cam["streams"]["sd"]):
        try:
            _, body, _ = http_get(GO2RTC + "/api/streams?src=" + urllib.parse.quote(name), timeout=3)
            info = json.loads(body.decode() or "{}") or {}
        except Exception:
            continue
        for p in info.get("producers") or []:
            medias = [str(m) for m in p.get("medias") or []]
            seen = seen or bool(medias)
            if any(m.startswith("audio, recvonly") for m in medias):
                return True
    return False if seen else None


def _go2rtc_play(stream, src, timeout):
    q = urllib.parse.urlencode({"dst": stream, "src": src})
    req = urllib.request.Request(GO2RTC + "/api/streams?" + q, data=b"", method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


class TalkSession:
    def __init__(self, cam, info):
        self.cam, self.info = cam, info
        self.token = secrets.token_urlsafe(18)
        self.q = queue.Queue(maxsize=TALK_CHUNKS)
        self.closed = threading.Event()
        self.fed = threading.Event()        # ffmpeg is pulling the feed

    def push(self, data):
        # Never let a backlog build up: late speech is worse than lost speech.
        while True:
            try:
                self.q.put_nowait(data)
                return
            except queue.Full:
                try:
                    self.q.get_nowait()
                except queue.Empty:
                    pass

    def close(self):
        self.closed.set()
        try:
            self.q.put_nowait(None)
        except queue.Full:
            pass


def _wav_header(rate):
    # Lengths of 0xFFFFFFFF: a live stream, ffmpeg reads it until EOF.
    return (b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16) +
            b"data" + struct.pack("<I", 0xFFFFFFFF))


def _ws_frame(op, payload):
    n = len(payload)
    if n < 126:
        head = bytes([0x80 | op, n])
    elif n < 65536:
        head = bytes([0x80 | op, 126]) + struct.pack(">H", n)
    else:
        head = bytes([0x80 | op, 127]) + struct.pack(">Q", n)
    return head + payload


def _ws_read(rf):
    """One frame from a browser: (opcode, payload), or None when it hung up."""
    h = rf.read(2)
    if len(h) < 2:
        return None
    op, n = h[0] & 0x0F, h[1] & 0x7F
    if n == 126:
        n = struct.unpack(">H", rf.read(2))[0]
    elif n == 127:
        n = struct.unpack(">Q", rf.read(8))[0]
    if n > 1 << 20:
        raise ValueError("frame terlalu besar")
    mask = rf.read(4) if h[1] & 0x80 else b""
    data = rf.read(n)
    if len(data) < n:
        return None
    if mask and n:
        m = (mask * (n // 4 + 1))[:n]
        data = (int.from_bytes(data, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big")
    return op, data


def cam_from(qs):
    """The camera a request is about: ?cam=<id>, default the first one.

    None for an unknown id (-> 404), never a silent fallback: a viewer who
    asked for one camera must not be shown another camera's recordings.
    """
    cid = (qs.get("cam") or [""])[0]
    if not cid:
        return DEFAULT_CAM
    return CAM_BY_ID.get(cid)


def live_streams(c, guest):
    """The go2rtc streams this viewer may play: {"sd": ..., "hd": ...}.

    A guest gets the video-only copies, because the speaker button being
    hidden does not stop a viewer from asking go2rtc for the audio.
    """
    s = c["streams"]
    return ({"sd": s["sd_guest"], "hd": s["hd_guest"]} if guest
            else {"sd": s["sd"], "hd": s["hd"]})


def public_cam(c, guest=False):
    """What the panel needs to know about a camera. No paths, no secrets."""
    live = live_streams(c, guest)
    return {"id": c["id"], "name": c["name"], "ptz": bool(c.get("ptz")),
            "talk": bool(c.get("talk", True)),
            "hide_logo": bool(c.get("hide_logo")), "rotate": cams.rotation(c),
            "sd": live["sd"], "hd": live["hd"],
            "sd_label": c.get("sd_label") or "", "hd_label": c.get("hd_label") or ""}


def cam_online(cams_list, streams):
    """Per camera: {"id", "name", "camera", "since", "reason"} for the panel.

    "camera" used to be ``bool(streams.get(name))``, true for every stream in
    go2rtc.yaml whether or not its camera answered: the V380 showed "online"
    for two days without a picture. health.check() asks whether go2rtc is
    really connected or the recording is fresh; the recorder's watchdog adds
    since when it is down and why (health.json).
    """
    hs = health.load_state()
    now = time.time()
    out = []
    for c in cams_list:
        on = health.check(c, streams, now)["online"]
        d = {"id": c["id"], "name": c["name"], "camera": on}
        h = hs.get(c["id"]) or {}
        if not on and h.get("online") is False:
            d["since"] = health.fmt_time(h.get("since"), now)
            d["reason"] = h.get("reason") or ""
        out.append(d)
    return out


def cam_status(cam, streams):
    """Is this camera's recording still being written?"""
    today = datetime.date.today()
    today_files = _day_files(cam, today.isoformat())
    # "recorder: active" only says the python process runs. What the viewer
    # needs to know is whether segments are still being written: the age of
    # the newest file says that -- the newest of ANY day: looking only at
    # today and yesterday left a camera down for two days with no age at all,
    # and so with no "rekaman berhenti" warning.
    newest = health.newest_recording(cam)
    return {"files_today": len(today_files),
            "last_write_age": round(time.time() - newest) if newest else None}


def safe_join(base, rel):
    """``base/rel`` if it really lies inside ``base`` (symlinks resolved).

    A plain ``startswith`` on the string let ``/rec/../rec_x`` through to a
    sibling directory, and comparing a normpath with a realpath refused every
    file when the HDD mount point was itself a symlink.
    """
    root = os.path.realpath(base)
    full = os.path.realpath(os.path.join(root, rel.lstrip("/")))
    if full == root or os.path.commonpath([root, full]) != root:
        return None
    return full


class Handler(BaseHTTPRequestHandler):
    server_version = "cctv"

    def log_message(self, fmt, *args):
        pass

    def _basic_ok(self):
        """HTTP Basic, for scripts and tools only (curl, tools/*.py).

        A browser is never let in this way any more, even with a valid
        header: it sends cached Basic credentials until it is closed, so
        "Keluar" could not work, and a browser is recognised by the
        Sec-Fetch-* headers every current one sends.
        """
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Basic ") or self.headers.get("Sec-Fetch-Site"):
            return False
        try:
            raw = base64.b64decode(hdr[6:]).decode()
        except Exception:
            return False
        u, _, p = raw.partition(":")
        return check_password(u, p)

    def _cookie(self, name):
        # Split by hand: http.cookies.SimpleCookie stops at the first cookie
        # it finds illegal and drops everything after it -- a JSON-valued
        # cookie of another app on the same host (seen: g_state={"i_l":0})
        # hid the session cookie, and a correct login looked like no login.
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v.strip().strip('"')
        return ""

    def _role(self):
        """'admin', 'guest' (public view-only, if switched on) or None."""
        # Fail closed. This panel is published through the tunnel, so a missing
        # web.env or an empty CCTV_PASS must lock it, not open it to everyone.
        # Local development opts out explicitly with CCTV_NO_AUTH=1.
        if not PASSWORD:
            return "admin" if NO_AUTH else None
        if check_session(self._cookie(SESSION_COOKIE)) or self._basic_ok():
            return "admin"
        return "guest" if public_view() else None

    def _gate(self, need="admin"):
        """True when the request may proceed; otherwise the reply is sent.

        No WWW-Authenticate challenge is sent any more: the browser's own
        Basic-auth box was the "asks for the password again and again" (the
        page and nginx's WebSocket check each prompted, measured 30 Nov: 56
        WebSocket 401s and 7 "password mismatch" in one evening). A page
        shows its login popup instead, an API call gets a 401 it handles.
        """
        self.role = self._role()
        if self.role == "admin" or (need == "guest" and self.role == "guest"):
            return True
        if not PASSWORD and not NO_AUTH:
            self._send(503, json.dumps({
                "error": "CCTV_PASS belum diset di /opt/cctv/web.env"}))
            return False
        self._send(401 if self.role is None else 403,
                   json.dumps({"error": "perlu login", "login": True}))
        return False

    def _https(self):
        return (self.headers.get("X-Forwarded-Proto", "") == "https"
                or '"https"' in self.headers.get("CF-Visitor", ""))

    def _client_ip(self):
        return (self.headers.get("CF-Connecting-IP") or self.headers.get("X-Real-IP")
                or self.client_address[0])

    def _login_page(self, error="", code=200):
        nxt = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("next", ["/"])[0]
        html = (LOGIN_HTML.replace("BRAND", BRAND)
                .replace("{{error}}", f'<p class="err" role="alert">{_html_esc(error)}</p>' if error else "")
                .replace("{{next}}", _html_esc(_safe_next(nxt)))
                .replace("{{guest}}", '<a class="alt" href="/">Lihat tanpa login</a>' if public_view() else ""))
        return self._send(code, html, "text/html; charset=utf-8")

    def _do_login(self):
        # The panel's login popup posts with Accept: application/json and gets
        # {"ok": ...} back (no page change); the plain /login form gets pages.
        as_json = "application/json" in self.headers.get("Accept", "")

        def fail(text, code):
            if as_json:
                return self._send(code, json.dumps({"ok": False, "error": text}))
            return self._login_page(text, code)

        ip = self._client_ip()
        if not self._same_origin():
            return fail("permintaan lintas situs ditolak", 403)
        wait = login_blocked(ip)
        if wait:
            return fail(f"terlalu banyak percobaan, coba lagi dalam {wait // 60 + 1} menit", 429)
        n = int(self.headers.get("Content-Length") or 0)
        form = urllib.parse.parse_qs(self.rfile.read(min(n, 4096)).decode("utf-8", "replace"))
        user = (form.get("user") or [""])[0].strip()
        pw = (form.get("pass") or [""])[0]
        nxt = _safe_next((form.get("next") or ["/"])[0])
        if not check_password(user, pw):
            login_failed(ip)
            return fail("nama pengguna atau kata sandi salah", 401)
        login_ok(ip)
        cookie = (f"{SESSION_COOKIE}={make_session(USER)}; Path=/; Max-Age={SESSION_DAYS * 86400}; "
                  "HttpOnly; SameSite=Lax" + ("; Secure" if self._https() else ""))
        if as_json:
            return self._send(200, json.dumps({"ok": True}), extra={"Set-Cookie": cookie})
        self.send_response(303)
        self.send_header("Location", nxt)
        self.send_header("Set-Cookie", cookie)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _do_logout(self):
        if not self._same_origin():
            return self._send(403, json.dumps({"error": "permintaan lintas situs ditolak"}))
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Set-Cookie", f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
                         + ("; Secure" if self._https() else ""))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _ws_auth(self):
        """nginx auth_request for /go2rtc/api/ws: may this viewer play `src`?

        Replaces nginx's own Basic auth on the WebSocket, which checked a
        password file of its own, separately from the panel. Only the
        browser streams of configured cameras are allowed: an arbitrary src
        would let go2rtc open a source of the caller's choice. A guest only
        the video-only ones (live_streams): which tracks go2rtc sends is
        chosen by the viewer inside the WebSocket, out of reach here.
        """
        role = self._role()
        uri = self.headers.get("X-Original-URI", "")
        src = (urllib.parse.parse_qs(urllib.parse.urlparse(uri).query).get("src") or [""])[0]
        if role is None:
            return self._send(401, b"")
        allowed = {s for c in CAMS for s in live_streams(c, role != "admin").values()}
        if src not in allowed:
            return self._send(403, b"")
        return self._send(204, b"")

    def _same_origin(self):
        """Reject cross-site POSTs (CSRF).

        The browser re-sends cached Basic credentials on a form POST from any
        site, so without this a page the viewer opens could pan the camera or
        switch recording off. A request with no Origin/Referer is not a
        browser form (curl, ptz.py) and is allowed.
        """
        if self.headers.get("Sec-Fetch-Site", "") == "cross-site":
            return False
        src = self.headers.get("Origin") or self.headers.get("Referer")
        if not src or src == "null":
            return not src
        want = urllib.parse.urlparse("//" + (self.headers.get("Host") or "")).hostname
        got = urllib.parse.urlparse(src).hostname
        return bool(got) and got == want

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

    def _serve_file(self, path, ctype=None):
        if not os.path.isfile(path):
            return self._send(404, json.dumps({"error": "not found"}))
        size = os.path.getsize(path)
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        partial = False
        if rng:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = min(int(m.group(2)), size - 1)
                else:
                    # suffix form "bytes=-N": the last N bytes
                    start = max(0, size - int(m.group(2)))
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                partial = True
            # anything else (multi-range, garbage) -> ignore it, send it all
        length = end - start + 1
        self.send_response(206 if partial else 200)
        if ctype is None:
            ctype = "video/mp4" if path.endswith(".mp4") else (
                "image/jpeg" if path.endswith(".jpg") else
                "application/vnd.apple.mpegurl" if path.endswith(".m3u8") else
                "application/octet-stream")
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if partial:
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
        See playback_state() for the source choice, queue and cancellation.

        While not ready the reply is 503 with X-Play-State (working|queued)
        and X-Play-Progress (0-99) headers, so a HEAD poll can show progress.
        """
        if not os.path.isfile(full):
            return self._send(404, json.dumps({"error": "not found"}))

        state, info = playback_state(full)
        if state == "ready":
            return self._serve_file(info, ctype="video/mp4")
        return self._send(503, json.dumps({
            "error": "sedang menyiapkan video, coba lagi sebentar",
            "state": state, "progress": info, "retry": 3,
        }), extra={"Retry-After": "3", "X-Play-State": state,
                   "X-Play-Progress": str(info)})

    # ---- talk ----------------------------------------------------------
    def _talk_feed(self, token):
        """The live WAV go2rtc's ffmpeg pulls. Loopback only, no login.

        ffmpeg has no panel password, so this path is open -- but only to a
        direct connection from this box (anything through nginx carries
        X-Real-IP, and nginx also 404s /talk/), and only with the random
        token of a session that is talking right now.
        """
        with _talk_lock:
            s = _talk_sessions.get(token)
        direct = (self.client_address[0] in ("127.0.0.1", "::1")
                  and not self.headers.get("X-Real-IP")
                  and not self.headers.get("X-Forwarded-For"))
        if not s or not direct or s.closed.is_set():
            return self._send(404, json.dumps({"error": "not found"}))
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        # drop what queued up while go2rtc was starting ffmpeg
        while True:
            try:
                if s.q.get_nowait() is None:
                    return
            except queue.Empty:
                break
        s.fed.set()
        try:
            self.wfile.write(_wav_header(TALK_RATE))
            while not s.closed.is_set():
                try:
                    chunk = s.q.get(timeout=1.0)
                except queue.Empty:
                    continue
                if chunk is None:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _talk_ws(self, cam):
        if self.headers.get("Upgrade", "").lower() != "websocket" or not self.headers.get("Sec-WebSocket-Key"):
            return self._send(400, json.dumps({"error": "butuh WebSocket"}))
        if not self._same_origin():
            return self._send(403, json.dumps({"error": "permintaan lintas situs ditolak"}))
        key = self.headers["Sec-WebSocket-Key"].strip()
        accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
        self.close_connection = True
        # Written by hand: BaseHTTPRequestHandler would answer "HTTP/1.0 101".
        self.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                          "Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + "\r\n\r\n").encode())
        wlock = threading.Lock()

        def say(obj):
            try:
                with wlock:
                    self.wfile.write(_ws_frame(1, json.dumps(obj).encode()))
            except OSError:
                pass

        info = talk_info(cam)
        if not info["ok"]:
            say({"type": "error", "error": info["reason"]})
            with wlock:
                try:
                    self.wfile.write(_ws_frame(8, struct.pack(">H", 1000)))
                except OSError:
                    pass
            return
        with _talk_lock:
            if cam["id"] in _talk_busy:
                busy = True
            else:
                busy = False
                s = TalkSession(cam, info)
                _talk_sessions[s.token] = s
                _talk_busy[cam["id"]] = s
        if busy:
            say({"type": "error", "error": "perangkat lain sedang bicara ke kamera ini"})
            return

        port = self.server.server_address[1]
        src = (f"ffmpeg:http://127.0.0.1:{port}/talk/feed/{s.token}"
               f"#audio={info['arg']}")

        def start():
            err = None
            try:
                _go2rtc_play(info["stream"], src, timeout=15)
            except urllib.error.HTTPError as e:
                err = f"go2rtc menolak ({e.code}): " + e.read().decode(errors="replace").strip()[:200]
            except Exception as e:  # noqa: BLE001 -- a timeout may still be playing
                if not s.fed.wait(1.0):
                    err = f"go2rtc tidak memulai audio ({e})"
            if err:
                say({"type": "error", "error": err})
                s.close()
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return
            if s.fed.wait(8.0):
                say({"type": "ready", "codec": info["codec"]})
            elif not s.closed.is_set():
                say({"type": "error", "error": "go2rtc tidak mengambil audio dari panel"})

        threading.Thread(target=start, daemon=True).start()
        say({"type": "starting", "codec": info["codec"]})
        try:
            # the panel streams continuously; 15 s of nothing = it is gone
            self.connection.settimeout(15)
            while not s.closed.is_set():
                fr = _ws_read(self.rfile)
                if fr is None:
                    break
                op, data = fr
                if op in (0, 2) and data:
                    s.push(data)
                elif op == 8:
                    with wlock:
                        self.wfile.write(_ws_frame(8, data[:2]))
                    break
                elif op == 9:
                    with wlock:
                        self.wfile.write(_ws_frame(10, data))
        except (OSError, ValueError):
            pass
        finally:
            s.close()
            try:
                # stop the playback on the camera (an empty src)
                _go2rtc_play(info["stream"], "", timeout=4)
            except Exception:
                pass
            with _talk_lock:
                _talk_sessions.pop(s.token, None)
                if _talk_busy.get(cam["id"]) is s:
                    del _talk_busy[cam["id"]]

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path

        # PWA files are served WITHOUT the login: browsers fetch the manifest's
        # icons (and check installability) without sending Basic credentials,
        # so behind auth the panel could not be installed. They hold nothing
        # private -- a name, colours, three icons and a service worker that
        # caches nothing.
        if path in PWA_FILES:
            name, ctype = PWA_FILES[path]
            try:
                with open(os.path.join(APP_DIR, name), "rb") as fh:
                    data = fh.read()
            except OSError:
                return self._send(404, json.dumps({"error": "not found"}))
            extra = {"Cache-Control": "no-cache"} if name == "sw.js" else {"Cache-Control": "max-age=86400"}
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            return

        if path.startswith("/talk/feed/"):
            return self._talk_feed(path[len("/talk/feed/"):])

        if path == "/login":
            if self._role() == "admin":
                return self._send(303, b"", extra={"Location": "/"})
            return self._login_page()

        if path == "/api/auth/ws":
            return self._ws_auth()

        # three.js for the Lab 3D page: plain library code, served without the
        # login like the PWA files above.
        if path.startswith("/three/"):
            full = safe_join(THREE_DIR, path[len("/three/"):])
            if not full or not (full.endswith(".js") or full.endswith("LICENSE")):
                return self._send(404, json.dumps({"error": "not found"}))
            return self._serve_file(full, "text/javascript; charset=utf-8" if full.endswith(".js")
                                    else "text/plain; charset=utf-8")

        if path == "/lab3d":
            # The 3D page shows the house plan and where every camera looks
            # (and where it does not), so it is for the owner only, even when
            # "lihat tanpa login" is on: anyone else goes to the login and back.
            if self._role() != "admin":
                return self._send(303, b"", extra={"Location": "/login?next=/lab3d"})
            return self._send(200, lab3d_html(), "text/html; charset=utf-8")

        if path == "/":
            # The panel page holds no data, only code: without a login it
            # shows its own login popup over a blurred, empty panel, and asks
            # for nothing else (every data endpoint below is gated).
            if not PASSWORD and not NO_AUTH:
                return self._send(503, json.dumps({"error": "CCTV_PASS belum diset di /opt/cctv/web.env"}))
            return self._send(200, panel_html(), "text/html; charset=utf-8")

        # What a guest (public view-only, see public_view()) may fetch: the
        # camera list without PTZ/talk, a reduced status, the live picture
        # (HLS fallback, and the poster shown until the first frame).
        # Recordings, events and photos, PTZ, talk and every setting stay
        # behind the login.
        guest_ok = (path in ("/api/cameras", "/api/status", "/api/me")
                    or path.startswith("/hls/") or path == "/motion/.latest.jpg")
        if not self._gate("guest" if guest_ok else "admin"):
            return
        guest = self.role != "admin"

        if path == "/api/me":
            return self._send(200, json.dumps({"role": self.role, "public_view": public_view(),
                                               "user": USER if not guest else None}))

        qs = urllib.parse.parse_qs(u.query)
        cam = cam_from(qs)
        if cam is None:
            return self._send(404, json.dumps({"error": "kamera tidak dikenal",
                                               "cameras": [c["id"] for c in CAMS]}))

        if path == "/api/cameras":
            items = [public_cam(c, guest) for c in CAMS]
            if guest:
                for c in items:
                    c["ptz"] = c["talk"] = False
            return self._send(200, json.dumps({"items": items}))

        if path == "/api/status" and guest:
            streams = go2rtc_streams()
            # a guest sees online/offline only, not the reason (it names the
            # camera's LAN address)
            cl = [{k: c[k] for k in ("id", "name", "camera")}
                  for c in cam_online(CAMS, streams)]
            return self._send(200, json.dumps({
                "guest": True, "cam": cam["id"],
                "now": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "camera": next((c["camera"] for c in cl if c["id"] == cam["id"]), True),
                "cameras": cl,
            }))

        if path == "/api/status":
            streams = go2rtc_streams()
            rec_active = unit_active("cctv-recorder")
            st = cam_status(cam, streams)
            others = cam_online(CAMS, streams)
            mine = next((c for c in others if c["id"] == cam["id"]), {"camera": True})
            return self._send(200, json.dumps({
                **st,
                "camera": mine["camera"],
                "offline_since": mine.get("since"),
                "offline_reason": mine.get("reason"),
                "cam": cam["id"],
                # The box's own clock and date: the panel draws "now" and picks
                # "today" from this, not from the viewer's device, which may be
                # in another time zone or simply wrong.
                "now": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "recorder": rec_active,
                "disk": disk_info(),
                "motion": motion_info(cam),
                "manual_record": os.path.exists(MANUAL_MARK),
                "cameras": others,
            }))

        if path == "/api/talk":
            return self._talk_ws(cam)

        if path == "/api/talk/status":
            info = talk_info(cam)
            out = {k: info[k] for k in ("ok", "reason", "codec") if k in info}
            out["listen"] = listen_info(cam)
            return self._send(200, json.dumps(out))

        if path == "/api/ptz/home/status":
            return self._send(200, json.dumps(
                ptz_raw(cam, {"cmd": "home/status"}, timeout=30.0)))

        if path == "/api/live/persons":
            # person boxes for the live picture; asking keeps detection on
            return self._send(200, json.dumps(
                ptz_raw(cam, {"cmd": "live/persons"}, timeout=3.0)))

        if path == "/api/ptz/track/status":
            return self._send(200, json.dumps(
                ptz_raw(cam, {"cmd": "track/status"}, timeout=5.0)))

        def qint(name, default, lo, hi):
            try:
                return max(lo, min(int(qs.get(name, [default])[0]), hi))
            except ValueError:
                return default

        day = qs.get("day", [""])[0]
        if day and not _DAY_RE.fullmatch(day):
            return self._send(400, json.dumps({"error": "day harus YYYY-MM-DD"}))

        if path == "/api/recordings":
            if day:
                return self._send(200, json.dumps({"items": rec_day(cam, day)}))
            limit = qint("limit", 200, 1, 2000)
            return self._send(200, json.dumps({"items": rec_list(cam, limit)}))

        if path == "/api/days":
            return self._send(200, json.dumps({"items": days_list(cam)}))

        if path == "/api/motion/zones":
            return self._send(200, json.dumps({"ignore": read_zones(cam)}))

        if path == "/api/events":
            limit = qint("limit", 20, 1, 2000)
            return self._send(200, json.dumps(
                {"items": motion_events(cam, limit, day or None)}))

        if path.startswith("/motion/"):
            name = os.path.basename(urllib.parse.unquote(path[8:]))
            return self._serve_file(os.path.join(cam["motion_dir"], name))

        if path.startswith("/snap/"):
            name = os.path.basename(path[6:])
            return self._serve_file(os.path.join(SNAP_DIR, name))

        if path.startswith("/rec/"):
            full = safe_join(cam["rec_dir"], path[5:])
            if not full:
                return self._send(403, json.dumps({"error": "forbidden"}))
            return self._serve_file(full)

        if path.startswith("/play/"):
            full = safe_join(cam["rec_dir"], path[6:])
            if not full:
                return self._send(403, json.dumps({"error": "forbidden"}))
            if os.path.isfile(full) and not mp4_closed(
                    full, os.path.getsize(full), int(os.path.getmtime(full))):
                if time.time() - os.path.getmtime(full) >= STALE_SECS:
                    return self._send(410, json.dumps(
                        {"error": "segmen tidak lengkap: perekaman terputus "
                                  "sebelum file ditutup"}))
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
            hls_touch(cam)
            if not hls_running(cam):
                hls_start(cam)
                return self._send(503, json.dumps({
                    "error": "stream belum siap", "retry": 3,
                }), extra={"Retry-After": "3"})

            full = os.path.join(cam["hls_dir"], name)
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
                q = "?cam=" + urllib.parse.quote(cam["id"])
                txt = re.sub(r"^(seg\d+\.ts)$", r"/hls/\1" + q, txt, flags=re.M)
                return self._send(200, txt, "application/vnd.apple.mpegurl")
            return self._serve_file(full)

        return self._send(404, json.dumps({"error": "not found", "path": path}))

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path
        if path == "/login":
            return self._do_login()
        if path == "/logout":
            return self._do_logout()
        # everything else that changes something is for the owner only
        if not self._gate("admin"):
            return
        if not self._same_origin():
            return self._send(403, json.dumps({"error": "permintaan lintas situs ditolak"}))
        qs = urllib.parse.parse_qs(u.query)
        cam = cam_from(qs)
        if cam is None:
            return self._send(404, json.dumps({"error": "kamera tidak dikenal"}))

        if path == "/api/public":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                want = bool(json.loads(self.rfile.read(min(n, 1024)) or b"{}").get("enabled"))
                return self._send(200, json.dumps({"ok": True, "public_view": set_public_view(want)}))
            except (ValueError, OSError) as e:
                return self._send(400, json.dumps({"error": str(e)[:120]}))

        if path.startswith("/api/ptz/"):
            d = path[len("/api/ptz/"):].strip("/")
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
                return self._send(200, json.dumps(ptz_raw(cam, {"cmd": "home"},
                                                          timeout=300.0)))
            if d == "home/save":
                return self._send(200, json.dumps(
                    ptz_raw(cam, {"cmd": "home/save"}, timeout=30.0)))
            if d == "home/status":
                return self._send(200, json.dumps(
                    ptz_raw(cam, {"cmd": "home/status"}, timeout=30.0)))
            if d == "home/clear":
                return self._send(200, json.dumps(
                    ptz_raw(cam, {"cmd": "home/clear"}, timeout=15.0)))
            if d in ("track/on", "track/off"):
                return self._send(200, json.dumps(ptz_raw(cam, {"cmd": d}, timeout=5.0)))

            if d == "stop":
                return self._send(200, json.dumps(ptz(cam, "stop")))
            if d == "center":
                # Legacy alias. GotoHomePosition is a no-op on this camera,
                # so this now runs the picture-feedback version.
                return self._send(200, json.dumps(ptz(cam, "center")))
            if d not in PTZ_DIRS:
                return self._send(400, json.dumps({
                    "ok": False, "error": f"arah tidak didukung: {d}",
                    "valid": list(PTZ_DIRS) + ["stop", "center", "home",
                                               "home/save", "home/status"]}))
            return self._send(200, json.dumps(
                ptz(cam, d, action="hold" if hold else "start", speed=speed, ms=ms)))

        if path == "/api/motion/zones":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 16384:
                    raise ValueError("terlalu besar")
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                zones = write_zones(cam, body.get("ignore", []))
            except (ValueError, TypeError, AttributeError) as e:
                return self._send(400, json.dumps({"ok": False, "error": f"zona tidak valid: {e}"}))
            except OSError as e:
                return self._send(500, json.dumps({"ok": False, "error": str(e)[:120]}))
            return self._send(200, json.dumps({"ok": True, "ignore": zones}))

        if path == "/api/view":
            # {"rotate": 0 | 180}: the camera is mounted upside down
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 1024:
                    raise ValueError("terlalu besar")
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                deg = int(body.get("rotate", 0))
                if deg not in (0, 180):
                    raise ValueError("rotate harus 0 atau 180")
                deg = cams.set_rotation(cam, deg)
            except (ValueError, TypeError, AttributeError) as e:
                return self._send(400, json.dumps({"ok": False, "error": str(e)[:120]}))
            except OSError as e:
                return self._send(500, json.dumps({"ok": False, "error": str(e)[:120]}))
            return self._send(200, json.dumps({"ok": True, "rotate": deg}))

        if path == "/api/snapshot":
            name = take_snapshot(cam)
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


def _warm_rec_cache():
    """Fill _SEG_DONE for today and yesterday right after a (re)start, so the
    first panel to ask does not pay the ~1 s of stat() per camera."""
    today = datetime.date.today()
    for c in CAMS:
        for d in (today, today - datetime.timedelta(days=1)):
            try:
                rec_day(c, d.isoformat())
            except Exception:
                pass


def main():
    port = int(os.environ.get("CCTV_PORT", "8090"))
    threading.Thread(target=_cache_janitor, daemon=True).start()
    threading.Thread(target=_hls_janitor, daemon=True).start()
    threading.Thread(target=_play_reaper, daemon=True).start()
    threading.Thread(target=_warm_rec_cache, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"cctv web server on 127.0.0.1:{port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
