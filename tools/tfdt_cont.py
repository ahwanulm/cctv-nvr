#!/usr/bin/env python3
"""Is the media TIMELINE continuous, or does go2rtc restart/jump it?

Fragment arrival can look perfectly steady (10/s) while the timestamps inside
the fragments jump backwards or leap forward. When that happens the browser's
buffer becomes discontinuous, MediaSource stalls, and playback restarts -- the
"freezes for a fraction of a second" symptom.

Reports, for 60 s: every tfdt (media time), the delta between consecutive
fragments, and flags anything that is not a small forward step.
"""

import os
# Credentials come from the environment so this file is safe to publish.
#   CCTV_USER=... CCTV_PASS=... CCTV_HOST=... python3 tool.py
USER = os.environ.get("CCTV_USER", "admin")
PASS = os.environ.get("CCTV_PASS", "")
HOST = os.environ.get("CCTV_HOST", "127.0.0.1")
import base64
import json
import socket
import struct
import time

HOST = os.environ.get("CCTV_HOST", "127.0.0.1")
PORT = int(os.environ.get("GO2RTC_PORT", "1984"))
PATH = "/api/ws?src=h6c_mse"
AUTH = base64.b64encode(f"{USER}:{PASS}".encode()).decode()
DUR = 60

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

def tfdts(payload):
    out = []
    pos = payload.find(b"tfdt")
    while pos != -1 and len(payload) > pos + 12:
        ver = payload[pos + 4]
        try:
            if ver == 1:
                v = struct.unpack(">Q", payload[pos + 8:pos + 16])[0]
            else:
                v = struct.unpack(">I", payload[pos + 8:pos + 12])[0]
            out.append(v / 90000.0)
        except struct.error:
            pass
        pos = payload.find(b"tfdt", pos + 4)
    return out

sock = socket.create_connection((HOST, PORT), timeout=30)
sock.sendall((
    f"GET {PATH} HTTP/1.1\r\nHost: {HOST}:{PORT}\r\n"
    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
    "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
    "Sec-WebSocket-Version: 13\r\n"
    f"Authorization: Basic {AUTH}\r\n\r\n").encode())
if b"101" not in sock.recv(4096).split(b"\r\n")[0]:
    raise SystemExit("handshake gagal")
ws_send(sock, json.dumps({"type": "mse", "value": 'video/mp4; codecs="avc1.640029"'}))
sock.settimeout(20)

t0 = time.time()
buf = b""
prev = None
prev_arrival = None
n = 0
jumps = []
steps = []
rows = []

try:
    while time.time() - t0 < DUR:
        op, payload, buf = recv_frame(sock, buf)
        if op is None:
            print("KONEKSI DITUTUP server")
            break
        if op != 2:
            continue
        n += 1
        arr = time.time() - t0
        ts = tfdts(payload)
        if not ts:
            continue
        mt = ts[0]
        if prev is not None:
            d = mt - prev
            steps.append(d)
            if d < -0.001 or d > 0.5:
                jumps.append((round(arr, 2), round(prev, 3), round(mt, 3), round(d, 3)))
                rows.append((arr, prev, mt, d))
        prev = mt
        prev_arrival = arr
except socket.timeout:
    print("timeout")
sock.close()

steps.sort()
print(f"fragmen={n}  durasi={time.time()-t0:.1f}s")
if steps:
    print(f"langkah media: median={steps[len(steps)//2]:.3f}s "
          f"p95={steps[int(len(steps)*0.95)]:.3f}s min={steps[0]:.3f} max={steps[-1]:.3f}")
print(f"lonjakan/kemunduran (di luar 0..0.5s): {len(jumps)}")
for j in jumps[:15]:
    print(f"  t={j[0]:>7.2f}s  media {j[1]:.3f} -> {j[2]:.3f}  ({j[3]:+.3f}s)")
if jumps:
    back = [j for j in jumps if j[3] < 0]
    print(f"  kemunduran (RESET timeline): {len(back)}")
else:
    print("KESIMPULAN: timeline kontinu, tidak ada reset")
