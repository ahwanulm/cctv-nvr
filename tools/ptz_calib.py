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

    CAM_ID=v380 python3 tools/ptz_calib.py 250 500 750   # another camera
    CALIB_SPEED=7 python3 tools/ptz_calib.py               # another speed

Fit shift = a * ms + b over several durations: 1 / a is the motor's ms per
frame width (PTZ_TRACK_FULL_PAN_MS) and b what the picture still moves
after the Stop. Keep each move under half a frame: the phase correlation
cannot tell a shift of more than W/2 from its alias.
"""
import json
import os
import socket
import subprocess
import sys
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
sys.path.insert(0, "/opt/cctv")
import cams  # noqa: E402

CAM = cams.get()
SOCK = os.environ.get("PTZ_SOCK", CAM["ptz_sock"])
LATEST = os.path.join(CAM["motion_dir"], ".latest.jpg")
SPEED = float(os.environ.get("CALIB_SPEED", "5"))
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
    for _ in range(10):
        # .latest.jpg is rewritten twice a second: a copy taken mid-write
        # does not decode, so take another one
        subprocess.run(["cp", LATEST, tmp], check=True)
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", tmp, "-vf", f"scale={W}:{H},format=gray",
                              "-f", "rawvideo", "-"], capture_output=True, timeout=10).stdout
        if len(raw) >= W * H:
            return np.frombuffer(raw[:W * H], np.uint8).reshape(H, W).astype(np.float32)
        time.sleep(0.1)
    raise RuntimeError(f"{LATEST} tidak bisa dibaca")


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


def shift_ncc(a, b, max_dx_frac=0.7, max_dy_frac=0.07):
    """(dx, dy, score): b is a moved by (dx, dy) px, by brute-force search.

    Phase correlation gave peaks of 0.03-0.05 on the V380's night (IR) picture
    and shifts that did not grow with the move (30 Nov): the noise beat the
    scene. This searches every shift up to max_*_frac of the frame on a
    half-size, blurred picture for the best normalised correlation over the
    overlap, which noise does not fool. Same sign as shift(). The score
    drops on big pans of a wide lens (the view warps, it does not just
    slide): read it as "how sure", not as pass/fail.
    """
    def prep(img):
        s = img[: H // 2 * 2, : W // 2 * 2].reshape(H // 2, 2, W // 2, 2).mean(axis=(1, 3))
        k = np.ones(3) / 3                                 # 3x3 box blur
        s = np.apply_along_axis(lambda r: np.convolve(r, k, "same"), 1, s)
        return np.apply_along_axis(lambda c: np.convolve(c, k, "same"), 0, s)
    pa, pb = prep(a), prep(b)
    h, w = pa.shape
    best = (-2.0, 0, 0)
    my, mx = int(h * max_dy_frac), int(w * max_dx_frac)
    for dy in range(-my, my + 1):
        for dx in range(-mx, mx + 1):
            # b(x + dx, y + dy) == a(x, y)
            ax0, ax1 = max(0, -dx), min(w, w - dx)
            ay0, ay1 = max(0, -dy), min(h, h - dy)
            if ax1 - ax0 < w * 0.25 or ay1 - ay0 < h * 0.25:
                continue
            ra = pa[ay0:ay1, ax0:ax1]
            rb = pb[ay0 + dy:ay1 + dy, ax0 + dx:ax1 + dx]
            ra, rb = ra - ra.mean(), rb - rb.mean()
            den = np.sqrt((ra * ra).sum() * (rb * rb).sum())
            if den <= 0:
                continue
            sc = float((ra * rb).sum() / den)
            if sc > best[0]:
                best = (sc, dx, dy)
    return best[1] * 2, best[2] * 2, round(best[0], 3)


LAG_WAIT = 4.5      # the evidence photo trails the motor by ~3.2 s (measured)


def after(t_cmd):
    """The picture once the move is visible AND over."""
    wait = t_cmd + LAG_WAIT - time.time()
    if wait > 0:
        time.sleep(wait)
    return settled()


TILT = os.environ.get("CALIB_AXIS", "pan") == "tilt"
# tilt goes UP first: tracking hits the floor limit far more often (a person
# low in the picture), and a move into a limit measures nothing
GO, BACK = ("up", "down") if TILT else ("right", "left")


def trial(ms):
    base, _ = settled()
    t0 = time.time()
    ptz({"cmd": "move", "dir": GO, "ms": ms, "speed": SPEED})
    lag = None
    while time.time() - t0 < 6:
        if ratio(base, gray()) > 0.05:
            lag = time.time() - t0
            break
        time.sleep(0.1)
    moved, st = after(t0)
    dx, dy, peak = shift(base, moved)
    lim = dict(max_dx_frac=0.04, max_dy_frac=0.7) if TILT else {}
    nx, ny, score = shift_ncc(base, moved, **lim)
    t1 = time.time()
    ptz({"cmd": "move", "dir": BACK, "ms": ms, "speed": SPEED})
    back, _ = after(t1)
    bx, by, bscore = shift_ncc(base, back, **lim)
    # frac: of the frame width (pan) or height (tilt)
    return {"ms": ms, "axis": "tilt" if TILT else "pan",
            "lag_s": round(lag, 2) if lag else None, "settle_s": round(st, 1),
            "ncc_dx": nx, "ncc_dy": ny, "ncc": score,
            "frac": round(ny / H, 3) if TILT else round(nx / W, 3),
            "phase_dx": dx, "phase_dy": dy, "peak": peak,
            "back_dx": bx, "back_dy": by, "back_ncc": bscore, "back_ratio": round(ratio(base, back), 3)}


if __name__ == "__main__":
    for ms in [int(x) for x in sys.argv[1:]] or [400, 800]:
        print(json.dumps(trial(ms)), flush=True)
