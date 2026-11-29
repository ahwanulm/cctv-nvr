#!/usr/bin/env python3
"""CCTV recorder for Ezviz CS-H6C via go2rtc -> $HDD_MOUNT/cctv

Writes segmented MP4 (2 min) continuously:

* ``rec/``     the main stream (2304x1296 HEVC), the evidence copy, downloads.
* ``rec-sub/`` optionally (REC_SUB=1) the substream, ~90 kbit/s.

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
import time

_HDD = os.environ.get("HDD_MOUNT", "/mnt/hdd")
STREAMS = [
    # (name, source, output root)
    ("main", os.environ.get("REC_RTSP", "rtsp://127.0.0.1:8554/h6c_main"),
     os.path.join(_HDD, "cctv/rec")),
    ("sub", os.environ.get("REC_SUB_RTSP", "rtsp://127.0.0.1:8554/h6c_sub"),
     os.path.join(_HDD, "cctv/rec-sub")),
]
# Off by default since the camera records H.264 (playable as is); set
# REC_SUB=1 to keep a small copy for slow links or HEVC cameras.
if os.environ.get("REC_SUB", "0") != "1":
    STREAMS = STREAMS[:1]
OUTROOT = STREAMS[0][2]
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


def cleanup():
    cutoff = time.time() - KEEP_DAYS * 86400
    deleted = 0
    for _, _, root in STREAMS:
        for path in glob.glob(os.path.join(root, "**", "*.mp4"), recursive=True):
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
                    deleted += 1
            except OSError:
                pass
        for d in glob.glob(os.path.join(root, "*")):
            try:
                os.rmdir(d)          # only succeeds when empty
            except OSError:
                pass
    if deleted:
        log(f"cleanup: removed {deleted} files older than {KEEP_DAYS} days")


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
        if free_gb(root if os.path.isdir(root) else _HDD) < MIN_FREE_GB:
            log(f"WARNING: low disk space ({free_gb(_HDD):.1f} GB free), emergency cleanup")
            cleanup()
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
    for name, rtsp, root in STREAMS:
        threading.Thread(target=record, args=(name, rtsp, root), daemon=True).start()
    while True:
        signal.pause()


if __name__ == "__main__":
    main()
