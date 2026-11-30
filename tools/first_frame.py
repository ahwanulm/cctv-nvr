#!/usr/bin/env python3
"""How long until a NEW live viewer gets a picture? (run on the box)

    python3 tools/first_frame.py h6c_mse v380_sub ...      [-n 3]
    PUBLIC=https://cctv.example.com python3 tools/first_frame.py h6c_mse   # through the tunnel

Opens go2rtc's MSE WebSocket the way the panel does -- straight to
127.0.0.1:1984 by default, or with PUBLIC= through Cloudflare + nginx (needs
the public view on, or COOKIE=cctv_s=... of a login) -- and reports, per
stream:

  init_s   the init segment (codec answer) arrived
  media_s  the first media fragment arrived -- the earliest the browser can
           show a frame, since go2rtc starts every viewer on a keyframe
  gap_s    media_s - init_s: the wait for the next keyframe
  first_kb size of that first fragment (the keyframe): what has to cross the
           network before anything shows
  frags/s  fragments in the next 2 s (is it flowing at all)

and whether go2rtc already had a consumer for that stream (warm) or had to
start its source first (cold: an ffmpeg: source is spawned per viewer).
"""
import base64
import json
import os
import socket
import ssl
import struct
import sys
import time
import urllib.parse
import urllib.request

GO2RTC = os.environ.get("GO2RTC", "127.0.0.1:1984")
PUBLIC = os.environ.get("PUBLIC", "")
COOKIE = os.environ.get("COOKIE", "")
# What the viewer offers. The panel offers video only unless "Dengar" is on;
# NO_AUDIO=1 measures that case.
CODECS = "avc1.640029,avc1.64002A,avc1.640033,avc1.4D0029,avc1.4D4032,avc1.42E01E,hvc1.1.6.L153.B0"
if os.environ.get("NO_AUDIO") != "1":
    CODECS += ",mp4a.40.2,mp4a.40.5,opus"


def consumers(src):
    try:
        with urllib.request.urlopen(f"http://{GO2RTC}/api/streams?src={src}", timeout=3) as r:
            return len(json.load(r).get("consumers") or [])
    except Exception:
        return -1


def ws_send(sock, text):
    data = text.encode()
    hdr = bytearray([0x81])
    hdr += bytes([0x80 | len(data)]) if len(data) < 126 else bytes([0x80 | 126]) + struct.pack(">H", len(data))
    mask = os.urandom(4)
    sock.sendall(bytes(hdr) + mask + bytes(b ^ mask[i & 3] for i, b in enumerate(data)))


def read_exact(sock, n):
    buf = b""
    while len(buf) < n:
        c = sock.recv(n - len(buf))
        if not c:
            raise EOFError
        buf += c
    return buf


def ws_frame(sock):
    h = read_exact(sock, 2)
    op, n = h[0] & 0x0F, h[1] & 0x7F
    if n == 126:
        n = struct.unpack(">H", read_exact(sock, 2))[0]
    elif n == 127:
        n = struct.unpack(">Q", read_exact(sock, 8))[0]
    return op, read_exact(sock, n)


def open_ws(src):
    key = base64.b64encode(os.urandom(16)).decode()
    if PUBLIC:
        u = urllib.parse.urlparse(PUBLIC)
        raw = socket.create_connection((u.hostname, u.port or 443), timeout=15)
        s = ssl.create_default_context().wrap_socket(raw, server_hostname=u.hostname)
        host, path = u.hostname, f"/go2rtc/api/ws?src={src}"
        extra = f"Origin: {PUBLIC}\r\n" + (f"Cookie: {COOKIE}\r\n" if COOKIE else "")
    else:
        host, port = GO2RTC.split(":")
        s = socket.create_connection((host, int(port)), timeout=15)
        host, path, extra = GO2RTC, f"/api/ws?src={src}", ""
    s.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
               f"{extra}\r\n").encode())
    resp = b""
    while b"\r\n\r\n" not in resp:
        c = s.recv(1)
        if not c:
            raise EOFError("closed during handshake")
        resp += c
    status = resp.split(b"\r\n", 1)[0].decode()
    if " 101 " not in status:
        raise EOFError(status)
    return s


def measure(src):
    warm = consumers(src)
    t_conn = time.time()
    s = open_ws(src)
    t0 = time.time()
    ws_send(s, json.dumps({"type": "mse", "value": CODECS}))
    init_s = media_s = None
    frags = 0
    first_kb = None
    codecs = None
    try:
        while True:
            op, data = ws_frame(s)
            now = time.time() - t0
            if op == 1 and codecs is None:
                try:
                    codecs = json.loads(data).get("value")
                except ValueError:
                    pass
            if op == 2:
                if init_s is None:
                    init_s = now
                elif media_s is None:
                    media_s = now
                    first_kb = round(len(data) / 1024)
                else:
                    frags += 1
                if media_s is not None and now - media_s >= 2.0:
                    break
            if now > 20:
                break
    except (EOFError, socket.timeout, OSError):
        pass
    s.close()
    r = lambda v: round(v, 2) if v is not None else None  # noqa: E731
    return {"src": src, "warm_consumers": warm, "connect_s": r(t0 - t_conn), "init_s": r(init_s),
            "media_s": r(media_s),
            "gap_s": r(media_s - init_s) if init_s is not None and media_s is not None else None,
            "first_kb": first_kb, "frags_per_s": round(frags / 2.0, 1), "codecs": codecs}


if __name__ == "__main__":
    args = sys.argv[1:]
    n = 1
    if "-n" in args:
        i = args.index("-n")
        n = int(args[i + 1])
        del args[i:i + 2]
    for src in args or ["h6c_mse"]:
        for _ in range(n):
            try:
                print(json.dumps(measure(src)), flush=True)
            except (EOFError, OSError) as e:
                print(json.dumps({"src": src, "error": str(e)}), flush=True)
            time.sleep(1.5)
