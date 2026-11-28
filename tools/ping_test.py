#!/usr/bin/env python3
"""Does go2rtc /api/ws answer a ping, and is it what keeps a connection alive?

Some proxies (Cloudflare, nginx) drop a WebSocket that carries no traffic in a
direction. If the viewer only receives, nothing is sent upward, so a keepalive
matters. This checks what go2rtc accepts.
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
AUTH = base64.b64encode(f"{USER}:{PASS}".encode()).decode()

def ws_send(sock, payload, opcode=0x81):
    data = payload.encode() if isinstance(payload, str) else payload
    hdr = bytearray([opcode])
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
    payload = buf[pos:pos + ln]
    if masked:
        mask = buf[pos - 4:pos]
        payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
    return opcode, payload, buf[pos + ln:]

sock = socket.create_connection((HOST, PORT), timeout=20)
sock.sendall((
    f"GET /api/ws?src=h6c_mse HTTP/1.1\r\nHost: {HOST}:{PORT}\r\n"
    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
    "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
    "Sec-WebSocket-Version: 13\r\n"
    f"Authorization: Basic {AUTH}\r\n\r\n").encode())
print(sock.recv(4096).split(b"\r\n")[0].decode())
ws_send(sock, json.dumps({"type": "mse", "value": 'video/mp4; codecs="avc1.640029"'}))
sock.settimeout(10)

buf = b""
# drain a bit
end = time.time() + 3
bins = 0
while time.time() < end:
    op, p, buf = recv_frame(sock, buf)
    if op == 2:
        bins += 1
print(f"fragmen awal: {bins}")

# Try a JSON ping
for msg in ({"type": "ping"}, {"type": "pong"}):
    ws_send(sock, json.dumps(msg))
    try:
        got = None
        t0 = time.time()
        while time.time() - t0 < 3:
            op, p, buf = recv_frame(sock, buf)
            if op == 1:
                got = p.decode("utf-8", "replace")
                break
            if op == 2:
                continue
        print(f"kirim {msg} -> balasan: {got!r}")
    except socket.timeout:
        print(f"kirim {msg} -> (tidak ada balasan teks)")

# WebSocket-level ping (opcode 0x9)
ws_send(sock, b"ping", opcode=0x89)
try:
    t0 = time.time()
    while time.time() - t0 < 3:
        op, p, buf = recv_frame(sock, buf)
        if op == 0xA:
            print(f"WS-level ping -> PONG diterima ({p!r})")
            break
except socket.timeout:
    print("WS-level ping -> tidak dibalas (proxy bisa memutus koneksi sepi)")

sock.close()
