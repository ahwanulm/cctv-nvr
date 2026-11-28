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


def run():
    day_dir = os.path.join(OUTROOT, datetime.date.today().isoformat())
    os.makedirs(day_dir, exist_ok=True)

    while True:
        if free_gb(OUTROOT) < MIN_FREE_GB:
            log(f"WARNING: low disk space ({free_gb(OUTROOT):.1f} GB free), emergency cleanup")
            cleanup()

        day_dir = os.path.join(OUTROOT, datetime.date.today().isoformat())
        os.makedirs(day_dir, exist_ok=True)
        pattern = os.path.join(day_dir, "%Y%m%d-%H%M%S.mp4")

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
        cleanup()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log(f"recorder service starting, out={OUTROOT} seg={SEG_SECONDS}s keep={KEEP_DAYS}d")
    run()


if __name__ == "__main__":
    main()
