#!/usr/bin/env python3
"""Measure end-to-end latency of the EXACT browser path, honestly.

The previous WebSocket measurements were invalid: they accumulated all fragments
first and only then decoded, so they could not tell when a pixel was *displayed*.
This one streams fragments straight into a live ffmpeg decoder as they arrive,
timestamping each decoded frame at the moment it emerges -- which is the closest
thing to "when the browser shows this picture".

A PTZ move at t=TRIGGER_AT produces an unmistakable change; the gap between the
camera's own RTSP and this path is the delay we actually add.
"""

import os
# Credentials come from the environment so this file is safe to publish.
#   CCTV_USER=... CCTV_PASS=... CCTV_HOST=... python3 tool.py
USER = os.environ.get("CCTV_USER", "admin")
PASS = os.environ.get("CCTV_PASS", "")
HOST = os.environ.get("CCTV_HOST", "127.0.0.1")
import base64
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time

HOST = os.environ.get("CCTV_HOST", "127.0.0.1")
PORT = int(os.environ.get("GO2RTC_PORT", "1984"))
PATH = "/api/ws?src=h6c_mse"
AUTH = base64.b64encode(f"{USER}:{PASS}".encode()).decode()
DUR = 30
TRIGGER_AT = 12.0
W, H = 80, 45
FSIZE = W * H
PIPE = "/tmp/mse_fifo"

src_frames = []   # (wall_t, bytes) from camera RTSP  -- baseline
ws_frames = []    # (wall_t, bytes) from WS -> live decode

def ws_send(sock, payload):
    data = payload.encode()
    hdr = bytearray([0x81])
    ln = len(data)
    if ln < 126:
        hdr.append(0x80 | ln)
    else:
        hdr.append(0x80 | 126)
        hdr += struct.pack(">H", ln)
    sock.sendall(bytes(hdr) + b"\x00\x00\x00\x00" + data)

def recv_frame(sock, buf):
    while len(buf) < 2:
        d = sock.recv(65536)
        if not d:
            return None, None, buf
        buf += d
    b0, b1 = buf[0], buf[1]
    opcode = b0 & 0x0F
    masked = b1 & 0x80
    ln = b1 & 0x7F
    pos = 2
    if ln == 126:
        while len(buf) < 4:
            buf += sock.recv(65536)
        ln = struct.unpack(">H", buf[2:4])[0]
        pos = 4
    elif ln == 127:
        while len(buf) < 10:
            buf += sock.recv(65536)
        ln = struct.unpack(">Q", buf[2:10])[0]
        pos = 10
    if masked:
        while len(buf) < pos + 4:
            buf += sock.recv(65536)
        pos += 4
    while len(buf) < pos + ln:
        d = sock.recv(65536)
        if not d:
            return None, None, buf
        buf += d
    return opcode, buf[pos:pos + ln], buf[pos + ln:]

def capture_source():
    args = ["ffmpeg", "-v", "error", "-rtsp_transport", "tcp",
            "-i", "rtsp://127.0.0.1:8554/h6c_sub", "-an",
            "-vf", f"scale={W}:{H},fps=10", "-t", str(DUR),
            "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    p = subprocess.Popen(args, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, bufsize=FSIZE * 8)
    try:
        while True:
            b = p.stdout.read(FSIZE)
            if not b or len(b) < FSIZE:
                break
            src_frames.append((time.time(), b))
    finally:
        p.kill(); p.wait()

def decode_live():
    """Read fragments from FIFO and decode; stamp each frame as it emerges."""
    args = ["ffmpeg", "-v", "error", "-fflags", "nobuffer",
            "-f", "mp4", "-i", PIPE, "-an",
            "-vf", f"scale={W}:{H},fps=10",
            "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    p = subprocess.Popen(args, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, bufsize=FSIZE * 8)
    try:
        while True:
            b = p.stdout.read(FSIZE)
            if not b or len(b) < FSIZE:
                break
            ws_frames.append((time.time(), b))
    finally:
        p.kill(); p.wait()

if os.path.exists(PIPE):
    os.unlink(PIPE)
os.mkfifo(PIPE)

t0 = time.time()
threading.Thread(target=capture_source, daemon=True).start()
threading.Thread(target=decode_live, daemon=True).start()

# the FIFO writer must open after the reader exists
fifo = open(PIPE, "wb", buffering=0)

sock = socket.create_connection((HOST, PORT), timeout=30)
sock.sendall((
    f"GET {PATH} HTTP/1.1\r\nHost: {HOST}:{PORT}\r\n"
    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
    "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
    "Sec-WebSocket-Version: 13\r\n"
    f"Authorization: Basic {AUTH}\r\n\r\n"
).encode())
if b"101" not in sock.recv(4096).split(b"\r\n")[0]:
    raise SystemExit("handshake gagal")
ws_send(sock, json.dumps({"type": "mse", "value": 'video/mp4; codecs="avc1.42E01E"'}))
sock.settimeout(20)

def trigger():
    time.sleep(TRIGGER_AT)
    for d in ("left", "right"):
        subprocess.run(["curl", "-s", "-u", f"{USER}:{PASS}", "-X", "POST",
                        f"http://127.0.0.1:8090/api/ptz/{d}?ms=2200&speed=7"],
                       capture_output=True, timeout=40)
        time.sleep(3.5)

print(f"rekam sumber + WebSocket {DUR}s, gerak kamera t={TRIGGER_AT}s")
threading.Thread(target=trigger, daemon=True).start()

buf = b""
nfrag = 0
try:
    while time.time() - t0 < DUR:
        op, payload, buf = recv_frame(sock, buf)
        if op is None:
            break
        if op == 2:
            nfrag += 1
            try:
                fifo.write(payload)
            except (BrokenPipeError, OSError):
                break
except socket.timeout:
    pass
sock.close()
try:
    fifo.close()
except Exception:
    pass

time.sleep(3)
print(f"fragmen={nfrag}  frame sumber={len(src_frames)}  frame WS-ter-decode={len(ws_frames)}")

if not src_frames or not ws_frames:
    raise SystemExit("data tidak cukup")

def diff(a, b):
    return sum(abs(x - y) for x, y in zip(a, b)) / FSIZE

def change_time(fr, t_trig, t0):
    pre = [f for t, f in fr if t0 + 4 <= t < t_trig]
    if not pre:
        return None
    ref = pre[-1]
    hits = 0
    for t, f in fr:
        if t < t_trig:
            continue
        if diff(ref, f) > 6.0:
            hits += 1
            if hits >= 2:
                return t - t0
        else:
            hits = 0
    return None

c_src = change_time(src_frames, t0 + TRIGGER_AT, t0)
c_ws = change_time(ws_frames, t0 + TRIGGER_AT, t0)
print(f"\nperubahan: sumber t={c_src}  browser-path t={c_ws}")
if c_src and c_ws:
    print(f">>> DELAY end-to-end jalur MSE = {c_ws - c_src:.2f} detik")
else:
    print("perubahan tidak terdeteksi di salah satu jalur")
