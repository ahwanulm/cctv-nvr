#!/usr/bin/env python3
"""Measure what auto-tracking needs, on the real camera (run on the box).

    python3 tools/ptz_calib.py [ms ...]        default: 400 800

For each duration it pans RIGHT, measures, then pans LEFT by the same
duration (equal-and-opposite long moves cancel on this motor, README #20),
so the camera ends where it started. Reports:

  * lag      seconds from the command until the evidence photo starts to
             change (motor dead time + ring/decoder latency)
  * settle   seconds until two photos in a row agree again
  * shift    horizontal image shift in pixels of a 320-px-wide frame, from
             the correlation of column-gradient profiles -> px per ms of pan

Needs the PTZ daemon and the motion detector (for .latest.jpg) running.
"""
import json
import os
import socket
import subprocess
import sys
import time

import numpy as np

SOCK = os.environ.get("PTZ_SOCK", "/run/cctv-ptz/ptzd.sock")
LATEST = os.path.join(os.environ.get("HDD_MOUNT", "/mnt/hdd"), "cctv/motion/.latest.jpg")
W, H = 320, 180


def ptz(req):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(15)
        s.connect(SOCK)
        s.sendall((json.dumps(req) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            c = s.recv(4096)
            if not c:
                break
            buf += c
    return json.loads(buf or b"{}")


def gray():
    tmp = "/tmp/.calib.jpg"
    subprocess.run(["cp", LATEST, tmp], check=True)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", tmp, "-vf", f"scale={W}:{H},format=gray",
                          "-f", "rawvideo", "-"], capture_output=True, timeout=10).stdout
    return np.frombuffer(raw[:W * H], np.uint8).reshape(H, W).astype(np.float32)


def ratio(a, b):
    return float((np.abs(a - b) > 18).mean())


def settled(max_s=10):
    t0 = time.time()
    prev = gray()
    while time.time() - t0 < max_s:
        time.sleep(0.5)
        cur = gray()
        if ratio(prev, cur) < 0.01:
            return cur, time.time() - t0
        prev = cur
    return prev, time.time() - t0


def shift(a, b):
    """(dx, dy, peak) by phase correlation: b is a moved by (dx, dy) pixels.

    Positive dx = the scene moved RIGHT in the image. The peak height says how
    much to trust it (a pure translation gives a sharp, high peak).
    """
    win = np.outer(np.hanning(H), np.hanning(W))
    fa, fb = np.fft.fft2((a - a.mean()) * win), np.fft.fft2((b - b.mean()) * win)
    r = fb * np.conj(fa)
    r /= np.abs(r) + 1e-9
    c = np.real(np.fft.ifft2(r))
    y, x = np.unravel_index(np.argmax(c), c.shape)
    dy = y - H if y > H // 2 else y
    dx = x - W if x > W // 2 else x
    return int(dx), int(dy), round(float(c.max()), 3)


LAG_WAIT = 4.5      # the evidence photo trails the motor by ~3.2 s (measured)


def after(t_cmd):
    """The picture once the move is visible AND over."""
    wait = t_cmd + LAG_WAIT - time.time()
    if wait > 0:
        time.sleep(wait)
    return settled()


def trial(ms):
    base, _ = settled()
    t0 = time.time()
    ptz({"cmd": "move", "dir": "right", "ms": ms, "speed": 5})
    lag = None
    while time.time() - t0 < 6:
        if ratio(base, gray()) > 0.05:
            lag = time.time() - t0
            break
        time.sleep(0.1)
    moved, st = after(t0)
    dx, dy, peak = shift(base, moved)
    t1 = time.time()
    ptz({"cmd": "move", "dir": "left", "ms": ms, "speed": 5})
    back, _ = after(t1)
    bx, by, bpeak = shift(base, back)
    return {"ms": ms, "lag_s": round(lag, 2) if lag else None, "settle_s": round(st, 1),
            "dx": dx, "dy": dy, "peak": peak, "px_per_ms": round(dx / ms, 4) if ms else 0,
            "back_dx": bx, "back_ratio": round(ratio(base, back), 3)}


if __name__ == "__main__":
    for ms in [int(x) for x in sys.argv[1:]] or [400, 800]:
        print(json.dumps(trial(ms)), flush=True)
