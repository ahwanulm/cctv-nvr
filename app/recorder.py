#!/usr/bin/env python3
"""CCTV recorder for Ezviz CS-H6C via go2rtc -> $HDD_MOUNT/cctv

Writes segmented MP4 (2 min) continuously and keeps snapshots.
Designed to run as a systemd service; survives reconnect with -rtsp_flags.
"""
import os
import subprocess
import signal
import sys
import time
import glob
import threading
import datetime

RTSP = os.environ.get("REC_RTSP", "rtsp://127.0.0.1:8554/h6c_main")
_HDD = os.environ.get("HDD_MOUNT", "/mnt/hdd")
OUTROOT = os.path.join(_HDD, "cctv/rec")
SEG_SECONDS = 120
KEEP_DAYS = 14
MIN_FREE_GB = 15


def log(msg):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def free_gb(path):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize / (1024 ** 3)


def cleanup():
    cutoff = time.time() - KEEP_DAYS * 86400
    deleted = 0
    for path in glob.glob(os.path.join(OUTROOT, "**", "*.mp4"), recursive=True):
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
                deleted += 1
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
        for d in (now, now + datetime.timedelta(days=1)):
            try:
                os.makedirs(os.path.join(OUTROOT, d.date().isoformat()), exist_ok=True)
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


_proc = None


def run():
    threading.Thread(target=ensure_day_dirs, daemon=True).start()
    global _proc

    while True:
        if free_gb(OUTROOT) < MIN_FREE_GB:
            log(f"WARNING: low disk space ({free_gb(OUTROOT):.1f} GB free), emergency cleanup")
            cleanup()

        day_dir = os.path.join(OUTROOT, datetime.date.today().isoformat())
        os.makedirs(day_dir, exist_ok=True)
        pattern = os.path.join(OUTROOT, "%Y-%m-%d", "%Y%m%d-%H%M%S.mp4")

        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-rtsp_transport", "tcp",
            "-i", RTSP,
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
        log("starting recorder: " + " ".join(cmd))
        started = time.time()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
        _proc = proc
        try:
            for line in proc.stdout:
                line = line.rstrip()
                if line:
                    log("ffmpeg: " + line[:300])
        except KeyboardInterrupt:
            proc.terminate()
            raise
        proc.wait()
        ran = time.time() - started
        log(f"recorder exited after {ran:.0f}s (code {proc.returncode}), restarting in 5s")
        for f in glob.glob(os.path.join(day_dir, "*.mp4")):
            if os.path.getsize(f) < 1024:
                try:
                    os.remove(f)
                except OSError:
                    pass
        time.sleep(5)


def main():
    os.makedirs(OUTROOT, exist_ok=True)

    def shutdown(signum, frame):
        log(f"signal {signum}, stopping")
        # Let ffmpeg write the trailer (moov) of the segment in progress;
        # without it that file can never be played. SIGINT is ffmpeg's clean
        # stop. Waiting is bounded so systemd's TimeoutStopSec is not hit.
        #
        # Two things broke this, measured on the box: systemd signalled ffmpeg
        # directly as well (KillMode=control-group), and nobody read ffmpeg's
        # log pipe while we waited. The unit now uses KillMode=mixed so only
        # this process is signalled, and the pipe is drained here.
        p = _proc
        if p and p.poll() is None:
            def drain():
                try:
                    for line in p.stdout:
                        line = line.rstrip()
                        if line and "Timestamps are unset" not in line:
                            log("ffmpeg: " + line[:300])
                except Exception:
                    pass
            threading.Thread(target=drain, daemon=True).start()
            try:
                p.send_signal(signal.SIGINT)
                p.wait(timeout=10)
                log(f"ffmpeg stopped cleanly (code {p.returncode})")
            except Exception:
                log("ffmpeg did not stop in 10 s, killing it")
                try:
                    p.kill()
                except Exception:
                    pass
        cleanup()
        os._exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log(f"recorder service starting, out={OUTROOT} seg={SEG_SECONDS}s keep={KEEP_DAYS}d")
    wait_for_clock()
    run()


if __name__ == "__main__":
    main()
