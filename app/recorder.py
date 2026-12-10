#!/usr/bin/env python3
"""CCTV recorder: every camera in cams.py, via go2rtc -> $HDD_MOUNT

Writes segmented MP4 (2 min) continuously, per camera (see cams.py for where
each camera's folders are; the original camera keeps $HDD_MOUNT/cctv/rec):

* ``rec/``     the main stream, the evidence copy, downloads.
* ``rec-sub/`` optionally (REC_SUB=1) the substream, ~90 kbit/s.

One process records all cameras so that retention and the low-disk cleanup
see every camera's files at once and delete the oldest of them, instead of
two janitors each emptying only their own camera.

Why the second copy: browsers cannot decode HEVC, so every clip has to be
transcoded on this S905X before it plays. From the main stream that runs at
~0.85x real time (a 2-minute clip took ~2.5 min, measured with live view
running), and the box's hardware HEVC decoder hangs ffmpeg in the kernel. The
substream transcodes at ~7x real time (20 s in 2.7 s), so a clip is ready in
~17 s, at the same size the main stream was being scaled down to anyway. It
costs ~1 GB a day and no camera session: both come from go2rtc's own RTSP
server.

Designed to run as a systemd service with KillMode=mixed: only this process is
signalled, and it stops each ffmpeg cleanly so the open segment gets its
trailer.
"""
import datetime
import glob
import os
import signal
import subprocess
import threading
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cams  # noqa: E402
import health  # noqa: E402

_HDD = os.environ.get("HDD_MOUNT", "/mnt/hdd")
CAMS = cams.load()
RELAY = os.environ.get("REC_RELAY", "rtsp://127.0.0.1:8554")
# Off by default since the cameras record H.264 (playable as is); set
# REC_SUB=1 to keep a small copy for slow links or HEVC cameras.
REC_SUB = os.environ.get("REC_SUB", "0") == "1"
STREAMS = []
for _c in CAMS:
    # (name, source, output root)
    STREAMS.append((f"{_c['id']}:main", f"{RELAY}/{_c['streams']['main']}", _c["rec_dir"]))
    if REC_SUB:
        STREAMS.append((f"{_c['id']}:sub", f"{RELAY}/{_c['streams']['sub']}", _c["rec_sub_dir"]))
SEG_SECONDS = 120
KEEP_DAYS = 14
MIN_FREE_GB = 15

# ffmpeg repeats these for every packet of this camera; they say nothing new
NOISE = ("Timestamps are unset", "Non-monotonic DTS", "PPS id out of range",
         "Last message repeated")


def log(msg):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def free_gb(path):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize / (1024 ** 3)


# Every folder that holds recordings, whether or not it is recorded right now
# (a disabled substream still has old files that must expire).
REC_ROOTS = [p for c in CAMS for p in (c["rec_dir"], c["rec_sub_dir"])]
PLAY_CACHE = os.path.join(_HDD, "cctv/playcache")
# Emergency cleanup frees space until this much is free, not just MIN_FREE_GB,
# so it does not run again on the very next segment.
FREE_TARGET_GB = MIN_FREE_GB + 10
JANITOR_SECS = 600


def _protected_dirs():
    """Today's and tomorrow's folders: never removed, even when empty."""
    now = datetime.datetime.now()
    return {d.date().isoformat() for d in (now, now + datetime.timedelta(days=1))}


def cleanup():
    """Delete recordings older than KEEP_DAYS, then empty day folders.

    This used to run only when ffmpeg (re)started or the service stopped --
    and ffmpeg runs for days -- so retention was effectively never applied.
    It now runs from janitor() every JANITOR_SECS.
    """
    cutoff = time.time() - KEEP_DAYS * 86400
    deleted = 0
    keep_dirs = _protected_dirs()
    for root in REC_ROOTS:
        for path in glob.glob(os.path.join(root, "**", "*.mp4"), recursive=True):
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
                    deleted += 1
            except OSError:
                pass
        for d in glob.glob(os.path.join(root, "*")):
            # Removing the pre-made folder for tomorrow made the first
            # segment after midnight fail to open (ffmpeg cannot mkdir).
            if os.path.basename(d) in keep_dirs:
                continue
            try:
                os.rmdir(d)          # only succeeds when empty
            except OSError:
                pass
    if deleted:
        log(f"cleanup: removed {deleted} files older than {KEEP_DAYS} days")


def ensure_space():
    """Free disk space when it runs low, oldest material first.

    The old "emergency cleanup" only called cleanup(), which deletes nothing
    younger than KEEP_DAYS: a disk that filled up sooner (the HDD also holds
    ~228 GB of other data) simply stopped recording. Now, below MIN_FREE_GB:
      1. the playback cache (regenerated on demand),
      2. then the oldest recordings, one by one,
    until FREE_TARGET_GB is free. Segments written in the last 10 minutes are
    never touched -- one of them is the file ffmpeg has open.
    """
    try:
        if free_gb(_HDD) >= MIN_FREE_GB:
            return 0
    except OSError:
        return 0
    log(f"WARNING: disk {free_gb(_HDD):.1f} GB free (< {MIN_FREE_GB}), freeing space")
    removed = 0
    young = time.time() - 600
    groups = [
        ("cache", glob.glob(os.path.join(PLAY_CACHE, "*.mp4"))),
        ("rekaman", [p for root in REC_ROOTS
                     for p in glob.glob(os.path.join(root, "**", "*.mp4"), recursive=True)]),
    ]
    for label, paths in groups:
        aged = []
        for p in paths:
            try:
                m = os.path.getmtime(p)
            except OSError:
                continue
            if m < young:
                aged.append((m, p))
        aged.sort()
        n = 0
        for _, p in aged:
            # statvfs is cheap; checking before every file deletes no more
            # recordings than needed
            if free_gb(_HDD) >= FREE_TARGET_GB:
                break
            try:
                os.remove(p)
                n += 1
            except OSError:
                pass
        if n:
            log(f"ensure_space: {n} file {label} terlama dihapus")
        removed += n
        if free_gb(_HDD) >= FREE_TARGET_GB:
            break
    log(f"ensure_space: sekarang {free_gb(_HDD):.1f} GB bebas")
    return removed


def janitor():
    """Retention and disk space, every JANITOR_SECS while recording runs."""
    while True:
        try:
            ensure_space()
            cleanup()
        except Exception as e:
            log(f"janitor error: {str(e)[:120]}")
        time.sleep(JANITOR_SECS)


def ensure_day_dirs():
    """Keep today's and tomorrow's folders in existence.

    The day folder used to be picked once, when ffmpeg started -- and ffmpeg
    runs for days. Every segment after midnight therefore landed in the
    previous day's folder (measured: the morning of 29 Nov sat in 2026-11-28).
    Now the folder is part of the strftime pattern, but ffmpeg cannot create
    directories, so they are made ahead of time.
    """
    while True:
        now = datetime.datetime.now()
        for _, _, root in STREAMS:
            for d in (now, now + datetime.timedelta(days=1)):
                try:
                    os.makedirs(os.path.join(root, d.date().isoformat()), exist_ok=True)
                except OSError:
                    pass
        time.sleep(60)


def wait_for_clock(limit=90):
    """Do not name segments after a clock that is still wrong.

    This box has no battery-backed RTC: after a power cut the kernel starts at
    1970 and systemd advances it to the last saved time, which can be minutes
    behind. Recording at once produced segments whose names overlapped the
    ones written before the cut (two "14:00" clips, measured). Wait for NTP,
    but never longer than ``limit`` seconds -- a recording with a slightly
    wrong name beats no recording.
    """
    deadline = time.time() + limit
    while time.time() < deadline:
        try:
            out = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized",
                                  "--value"], capture_output=True, text=True, timeout=5)
            if out.stdout.strip() == "yes":
                return True
        except Exception:
            return False
        time.sleep(3)
    log(f"WARNING: clock not NTP-synchronised after {limit}s, recording anyway")
    return False


_procs = {}
_stopping = threading.Event()

# A camera that is down made ffmpeg fail within a second, every 5 s, with
# five log lines each time: ~90 % of the box's 20 MB volatile journal in an
# hour, which pushed out everything older than ~3 hours -- including when
# and how the V380 went down. A failing stream now backs off 5 -> 10 -> 20
# -> 30 s and says so once, then once per REPORT_SECS.
RETRY_MAX = 30
REPORT_SECS = 600
HEALTHY_RUN = 60        # an ffmpeg that ran this long was a working stream


def record(name, rtsp, root):
    """Keep one segmenting ffmpeg alive for one stream."""
    fails = 0               # consecutive short runs
    streak_since = 0.0
    next_report = 0.0
    while not _stopping.is_set():
        ensure_space()
        day_dir = os.path.join(root, datetime.date.today().isoformat())
        os.makedirs(day_dir, exist_ok=True)
        pattern = os.path.join(root, "%Y-%m-%d", "%Y%m%d-%H%M%S.mp4")
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-rtsp_transport", "tcp",
            "-i", rtsp,
            "-c:v", "copy",
            "-an",
            "-f", "segment",
            "-segment_time", str(SEG_SECONDS),
            "-segment_format", "mp4",
            "-segment_atclocktime", "1",
            "-reset_timestamps", "1",
            "-strftime", "1",
            "-movflags", "+faststart",
            pattern,
        ]
        if not fails:
            log(f"[{name}] starting recorder: " + " ".join(cmd))
        started = time.time()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
        _procs[name] = proc
        last_err = ""
        # Reading the log is also what keeps ffmpeg from blocking on a full
        # pipe, including while it writes its trailer at shutdown.
        for line in proc.stdout:
            line = line.rstrip()
            if line and not any(n in line for n in NOISE):
                last_err = line
                # inside a failure streak the same "404 Not Found" comes
                # every retry; it goes into the periodic summary instead
                if not fails or time.time() - started > HEALTHY_RUN:
                    log(f"[{name}] ffmpeg: " + line[:300])
        proc.wait()
        if _stopping.is_set():
            return
        now = time.time()
        ran = now - started
        if ran >= HEALTHY_RUN:
            if fails:
                log(f"[{name}] tersambung lagi setelah {fails} percobaan gagal "
                    f"sejak {datetime.datetime.fromtimestamp(streak_since):%H:%M:%S}")
            fails = 0
        else:
            if not fails:
                streak_since = started
            fails += 1
        delay = 5 if not fails else min(RETRY_MAX, 5 * 2 ** (fails - 1))
        if fails <= 1 or now >= next_report:
            more = (f"; gagal {fails}x sejak "
                    f"{datetime.datetime.fromtimestamp(streak_since):%H:%M:%S}, "
                    f"terakhir: {last_err[:160]}") if fails > 1 else ""
            log(f"[{name}] recorder exited after {ran:.0f}s "
                f"(code {proc.returncode}), restarting in {delay}s{more}")
            if fails:
                next_report = now + REPORT_SECS
        for f in glob.glob(os.path.join(day_dir, "*.mp4")):
            try:
                if os.path.getsize(f) < 1024:
                    os.remove(f)
            except OSError:
                pass
        _stopping.wait(delay)


# --- camera health -------------------------------------------------------------
# The V380 was down for two days before anyone noticed. This watches every
# camera (health.py says what "online" means) and tells the notify chat when
# one goes down, every REMIND_SECS while it stays down, and when it is back.
HEALTH_EVERY = 60
HEALTH_GRACE = 120          # after start: let ffmpeg connect first
CONFIRM_CHECKS = 2          # same verdict twice in a row before it counts
REMIND_SECS = int(os.environ.get("HEALTH_REMIND_SECS", str(6 * 3600)))


def _down_text(cam, since, reason, now, again=False):
    head = (f"⚠️ {cam['name']} masih offline" if again
            else f"⚠️ {cam['name']} offline")
    if since:
        when = (f"Rekaman terakhir: {health.fmt_time(since, now)} "
                f"({health.fmt_span(now - since)} lalu).")
    else:
        when = "Belum ada rekaman sama sekali."
    return f"{head}\n{when}\n{reason[:1].upper()}{reason[1:]}."


def check_health(state, pending, now=None):
    """One pass over every camera. Returns True when ``state`` changed.

    ``state``: what was concluded (and persisted), per camera id.
    ``pending``: per camera id, (verdict, how many checks in a row).
    """
    now = now or time.time()
    st = health.streams()
    changed = False
    for c in CAMS:
        cid = c["id"]
        h = health.check(c, st, now)
        prev = state.get(cid)
        if prev is None:
            # first sight: assume it was fine, so a camera already down when
            # this starts watching is reported like any other
            prev = state[cid] = {"online": True, "since": now}
            changed = True
        v, n = pending.get(cid, (h["online"], 0))
        n = n + 1 if v == h["online"] else 1
        pending[cid] = (h["online"], n)
        if not h["online"]:
            # the reason can change while it is down (refused -> unreachable)
            reason = health.probe(health.camera_addr(st, c["streams"]["main"]))
            if prev.get("online", True):
                if n < CONFIRM_CHECKS:
                    continue
                since = h["last_rec"] or now
                prev = state[cid] = {"online": False, "since": since,
                                     "reason": reason, "told": 0}
                log(f"[{cid}] OFFLINE sejak {health.fmt_time(since, now)}: {reason}")
                changed = True
            elif prev.get("reason") != reason:
                log(f"[{cid}] masih offline: {reason}")
                prev["reason"] = reason
                changed = True
            told = prev.get("told") or 0
            if not told or now - told >= REMIND_SECS:
                if health.telegram_text(_down_text(c, prev.get("since"), reason,
                                                   now, again=bool(told))):
                    prev["told"] = now
                    changed = True
        elif not prev.get("online", True):
            if n < CONFIRM_CHECKS:
                continue
            down = now - (prev.get("since") or now)
            log(f"[{cid}] ONLINE lagi setelah {health.fmt_span(down)}")
            if prev.get("told"):
                health.telegram_text(f"✅ {c['name']} kembali online "
                                     f"(offline {health.fmt_span(down)}).")
            state[cid] = {"online": True, "since": now}
            changed = True
    return changed


def watch_health():
    state = health.load_state()
    pending = {}
    log("pemantau kamera: notifikasi Telegram "
        + ("aktif" if health.TG_TOKEN and health.TG_CHAT else
           "NONAKTIF (TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID kosong), hanya panel"))
    if _stopping.wait(HEALTH_GRACE):
        return
    while not _stopping.is_set():
        try:
            if check_health(state, pending):
                health.save_state(state)
        except Exception as e:
            log(f"pemantau kamera error: {str(e)[:160]}")
        _stopping.wait(HEALTH_EVERY)


def main():
    for _, _, root in STREAMS:
        os.makedirs(root, exist_ok=True)

    def shutdown(signum, frame):
        log(f"signal {signum}, stopping")
        _stopping.set()
        # Let each ffmpeg write the trailer (moov) of its open segment; without
        # it that file can never be played. SIGINT is ffmpeg's clean stop.
        live = [(n, p) for n, p in _procs.items() if p.poll() is None]
        for _, p in live:
            try:
                p.send_signal(signal.SIGINT)
            except Exception:
                pass
        deadline = time.time() + 10
        for n, p in live:
            try:
                p.wait(timeout=max(0.1, deadline - time.time()))
                log(f"[{n}] ffmpeg stopped cleanly (code {p.returncode})")
            except Exception:
                log(f"[{n}] ffmpeg did not stop in 10 s, killing it")
                try:
                    p.kill()
                except Exception:
                    pass
        # No cleanup() here: walking 14 days of segments on the NTFS (fuse)
        # HDD took longer than TimeoutStopSec, so systemd SIGKILLed the
        # service and every restart lost ~26 s of recording (measured 9 Dec,
        # 21:05:07 -> 21:05:33). The janitor applies retention every 10 min.
        os._exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log(f"recorder service starting, streams={[s[0] for s in STREAMS]} "
        f"seg={SEG_SECONDS}s keep={KEEP_DAYS}d")
    wait_for_clock()
    threading.Thread(target=ensure_day_dirs, daemon=True).start()
    threading.Thread(target=janitor, daemon=True).start()
    threading.Thread(target=watch_health, daemon=True).start()
    for name, rtsp, root in STREAMS:
        threading.Thread(target=record, args=(name, rtsp, root), daemon=True).start()
    while True:
        signal.pause()


if __name__ == "__main__":
    main()
