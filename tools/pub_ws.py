#!/usr/bin/env python3
"""Is the PUBLIC path (Cloudflare -> nginx -> go2rtc) closing the WebSocket?

The local WebSocket survived 900 s. If the public one is cut every minute, the
tunnel/proxy is at fault, and every reconnect restarts the video timeline -- which
is what the user perceives as a freeze.

Usage: pub_ws.py [seconds]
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
import ssl
import struct
import sys
import time

HOST = os.environ.get("CCTV_HOST", "cctv.example.com")
AUTH = base64.b64encode(f"{USER}:{PASS}".encode()).decode()
DUR = float(sys.argv[1]) if len(sys.argv) > 1 else 180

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

ctx = ssl.create_default_context()
raw = socket.create_connection((HOST, 443), timeout=30)
sock = ctx.wrap_socket(raw, server_hostname=HOST)

sock.sendall((
    f"GET /go2rtc/api/ws?src=h6c_mse HTTP/1.1\r\nHost: {HOST}\r\n"
    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
    "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
    "Sec-WebSocket-Version: 13\r\n"
    f"Authorization: Basic {AUTH}\r\n\r\n").encode())
head = sock.recv(4096)
print("handshake:", head.split(b"\r\n")[0].decode())

ws_send(sock, json.dumps({"type": "mse",
                          "value": 'video/mp4; codecs="avc1.640029"'}))
sock.settimeout(30)

t0 = time.time()
buf = b""
n = 0
last = None
maxgap = 0.0
try:
    while time.time() - t0 < DUR:
        op, payload, buf = recv_frame(sock, buf)
        if op is None:
            print(f"EOF: server menutup koneksi pada t={time.time()-t0:.1f}s")
            break
        if op == 8:
            code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else -1
            print(f"CLOSE frame code={code} pada t={time.time()-t0:.1f}s")
            break
        if op != 2:
            continue
        now = time.time() - t0
        if last is not None:
            g = now - last
            if g > maxgap:
                maxgap = g
            if g > 3:
                print(f"  jeda {g:.1f}s pada t={now:.1f}s")
        last = now
        n += 1
except socket.timeout:
    print("timeout 30s tanpa data")
except OSError as e:
    print(f"OSError pada t={time.time()-t0:.1f}s: {e}")

el = time.time() - t0
print(f"\nselesai t={el:.1f}s, {n} fragmen ({n/max(el,.01):.1f}/s), jeda maks {maxgap:.2f}s")
try:
    sock.close()
except Exception:
    pass
