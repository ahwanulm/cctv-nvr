#!/usr/bin/env python3
"""PTZ client for the panel and the shell.

Talks to the always-on ptzd daemon over its unix socket. The daemon keeps an
ONVIF session warm, so a move is one LAN round trip instead of a cloud login.

Usage:
  ptz.py <direction> [speed] [duration_ms]
  ptz.py <direction> --hold      (start moving, stays until stop)
  ptz.py stop | center | status | ping
"""
import json
import os
import socket
import sys

SOCK = os.environ.get("PTZ_SOCK", "/run/cctv-ptz/ptzd.sock")


def ask(req, timeout=6.0):
    """One JSON line in, one JSON line out. None if the daemon is unreachable."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(SOCK)
            s.sendall((json.dumps(req) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
        return json.loads(buf.decode("utf-8", "replace") or "{}")
    except Exception:
        return None


def main():
    args = sys.argv[1:]
    if not args:
        print(json.dumps({"ok": False,
                          "error": "usage: ptz.py <dir|stop|center|status> [speed] [ms]"}))
        return 1

    key = args[0].lower()
    if key in ("stop", "center", "status", "ping"):
        res = ask({"cmd": key})
        if res is None:
            print(json.dumps({"ok": False,
                              "error": f"daemon PTZ tidak berjalan ({SOCK})"}))
            return 1
        print(json.dumps(res))
        return 0 if res.get("ok") else 1

    speed = float(args[1]) if len(args) > 1 and args[1].lstrip("-").isdigit() else 5
    hold = "--hold" in args
    ms = 400
    if not hold and len(args) > 2 and args[2].isdigit():
        ms = int(args[2])

    req = {"cmd": "move", "dir": key, "speed": speed}
    if hold:
        req["hold"] = True
    else:
        req["ms"] = ms

    res = ask(req)
    if res is None:
        print(json.dumps({"ok": False,
                          "error": f"daemon PTZ tidak berjalan ({SOCK})"}))
        return 1
    print(json.dumps(res))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
