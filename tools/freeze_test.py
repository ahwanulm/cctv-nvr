#!/usr/bin/env python3
"""Does the MSE live view FREEZE after a few minutes?

Holds a single WebSocket session open for several minutes, exactly like a browser
tab left on the panel, and logs the gap between fragments. If the gap exceeds a
second the picture would visibly stop, and if fragments stop entirely the player
freezes. Also records whether the socket is closed by the server.

Usage: freeze_test.py [seconds]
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
import sys
import time

HOST = os.environ.get("CCTV_HOST", "127.0.0.1")
PORT = int(os.environ.get("GO2RTC_PORT", "1984"))
PATH = "/api/ws?src=h6c_mse"
AUTH = base64.b64encode(f"{USER}:{PASS}".encode()).decode()
DUR = float(sys.argv[1]) if len(sys.argv) > 1 else 360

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
sock.settimeout(15)

buf = b""
t0 = time.time()
last = None
nfrag = 0
max_gap = 0.0
max_gap_at = 0.0
freezes = []          # (start, duration)
slow_windows = []     # gaps > 1s
reason = "selesai normal"

print(f"{'t':>7} {'gap':>7} {'frag':>6}  status")
try:
    while time.time() - t0 < DUR:
        op, payload, buf = recv_frame(sock, buf)
        if op is None:
            reason = "server menutup koneksi (EOF)"
            break
        if op == 8:
            reason = f"server mengirim CLOSE frame (code={payload[:2].hex()})"
            break
        if op != 2:
            continue
        now = time.time() - t0
        nfrag += 1
        gap = 0.0 if last is None else now - last
        last = now
        if gap > max_gap:
            max_gap, max_gap_at = gap, now
        if gap > 1.0:
            slow_windows.append((round(now, 1), round(gap, 2)))
            print(f"{now:>7.1f} {gap:>7.2f} {nfrag:>6}  JEDA >1s")
        elif nfrag % 600 == 0:
            print(f"{now:>7.1f} {gap:>7.2f} {nfrag:>6}  ok")
except socket.timeout:
    reason = f"TIMEOUT: tidak ada data {15} detik -> player akan FREEZE"
except OSError as e:
    reason = f"socket error: {e}"

elapsed = time.time() - t0
try:
    sock.close()
except Exception:
    pass

print(f"\nselesai pada t={elapsed:.1f}s, {nfrag} fragmen ({nfrag/elapsed:.1f}/detik)")
print(f"gap terbesar = {max_gap:.2f}s pada t={max_gap_at:.1f}s")
print(f"jeda >1s: {len(slow_windows)} -> {slow_windows[:12]}")
print(f"alasan berhenti: {reason}")
print("\nKESIMPULAN: " + ("ADA FREEZE/JEDA" if (max_gap > 1.5 or reason != "selesai normal")
                          else "stabil, tidak freeze"))
