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


def record(name, rtsp, root):
    """Keep one segmenting ffmpeg alive for one stream."""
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
        log(f"[{name}] starting recorder: " + " ".join(cmd))
        started = time.time()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
        _procs[name] = proc
        # Reading the log is also what keeps ffmpeg from blocking on a full
        # pipe, including while it writes its trailer at shutdown.
        for line in proc.stdout:
            line = line.rstrip()
            if line and not any(n in line for n in NOISE):
                log(f"[{name}] ffmpeg: " + line[:300])
        proc.wait()
        if _stopping.is_set():
            return
        log(f"[{name}] recorder exited after {time.time() - started:.0f}s "
            f"(code {proc.returncode}), restarting in 5s")
        for f in glob.glob(os.path.join(day_dir, "*.mp4")):
            try:
                if os.path.getsize(f) < 1024:
                    os.remove(f)
            except OSError:
                pass
        time.sleep(5)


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
        cleanup()
        os._exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log(f"recorder service starting, streams={[s[0] for s in STREAMS]} "
        f"seg={SEG_SECONDS}s keep={KEEP_DAYS}d")
    wait_for_clock()
    threading.Thread(target=ensure_day_dirs, daemon=True).start()
    threading.Thread(target=janitor, daemon=True).start()
    for name, rtsp, root in STREAMS:
        threading.Thread(target=record, args=(name, rtsp, root), daemon=True).start()
    while True:
        signal.pause()


if __name__ == "__main__":
    main()
