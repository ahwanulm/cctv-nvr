#!/usr/bin/env python3
"""Attribute the 2.9 s WebSocket gap: camera or tunnel?

Run one WebSocket to nginx on the LAN (127.0.0.1) and one through
cctv.ahwanulm.me at the same time. Both read the same go2rtc stream, so if the
camera stalls they gap at the SAME wall-clock instant. If only the public one
gaps, the tunnel is at fault.

Both sockets are opened by this process, so the arrival times share one clock.
"""
import base64
import json
import os
import socket
import ssl
import struct
import sys
import threading
import time

# Credentials and hostname come from the environment so this file is safe to
# publish.   CCTV_USER=... CCTV_PASS=... CCTV_HOST=... python3 gap_attrib.py 300
USER = os.environ.get("CCTV_USER", "admin")
PASS = os.environ.get("CCTV_PASS", "")
PUB = os.environ.get("CCTV_HOST", "cctv.example.com")
LAN = os.environ.get("CCTV_LAN", "127.0.0.1")
DUR = float(sys.argv[1]) if len(sys.argv) > 1 else 180
AUTH = base64.b64encode(f"{USER}:{PASS}".encode()).decode()

gaps = {"local": [], "public": []}
counts = {"local": 0, "public": 0}
end = {"local": None, "public": None}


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


def run(name, host, tls, port):
    try:
        raw = socket.create_connection((host, port), timeout=30)
        if tls:
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw, server_hostname=host)
        else:
            sock = raw
        hdr = (f"GET /go2rtc/api/ws?src=h6c_mse HTTP/1.1\r\nHost: {PUB}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
               "Sec-WebSocket-Version: 13\r\n"
               f"Authorization: Basic {AUTH}\r\n\r\n")
        sock.sendall(hdr.encode())
        head = sock.recv(4096)
        status = head.split(b"\r\n")[0].decode()
        if "101" not in status:
            print(f"[{name}] handshake gagal: {status}")
            end[name] = ("handshake", status)
            return
        ws_send(sock, json.dumps({"type": "mse",
                                  "value": 'video/mp4; codecs="avc1.640029"'}))
        sock.settimeout(30)
        t0 = time.time()
        buf = b""
        last = None
        while time.time() - t0 < DUR:
            op, payload, buf = recv_frame(sock, buf)
            if op is None:
                end[name] = ("EOF", time.time())
                break
            if op == 8:
                end[name] = ("CLOSE", time.time())
                break
            if op != 2:
                continue
            now = time.time()
            if last is not None:
                g = now - last
                if g > 1.0:
                    gaps[name].append((now - t0, g))
            last = now
            counts[name] += 1
        else:
            end[name] = ("timer", time.time())
    except Exception as e:
        end[name] = ("exc", f"{type(e).__name__}: {e}")


threads = [
    threading.Thread(target=run, args=("local", LAN, False, 80)),
    threading.Thread(target=run, args=("public", PUB, True, 443)),
]
for t in threads:
    t.start()
for t in threads:
    t.join()

print()
for name in ("local", "public"):
    g = gaps[name]
    mx = max((x[1] for x in g), default=0.0)
    print(f"{name:7s} fragmen={counts[name]:5d}  "
          f"jeda>1s={len(g):2d}  jeda maks={mx:.2f}s  akhir={end[name]}")

# same-instant comparison
print()
if gaps["local"] and gaps["public"]:
    for t_off, g in gaps["local"]:
        near = [x for x in gaps["public"] if abs(x[0] - t_off) < 4.0]
        tag = "KAMERA (keduanya jeda)" if near else "hanya lokal"
        print(f"  lokal jeda {g:.2f}s @ {t_off:.1f}s -> {tag}")
    for t_off, g in gaps["public"]:
        near = [x for x in gaps["local"] if abs(x[0] - t_off) < 4.0]
        if not near:
            print(f"  publik jeda {g:.2f}s @ {t_off:.1f}s -> HANYA PUBLIK (tunnel)")
elif gaps["local"]:
    print("  hanya jalur lokal yang jeda -> kamera tidak masalah, cek nginx/tunnel")
elif gaps["public"]:
    print("  hanya jalur publik yang jeda -> TUNNEL yang memutus")
else:
    print("  tidak ada jeda >1s di kedua jalur")
