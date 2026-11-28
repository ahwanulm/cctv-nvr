#!/usr/bin/env python3
"""PTZ helper for Ezviz CS-H6C.

Usage:
  ptz.py <direction> [speed] [duration_ms]
  ptz.py preset <index>
  ptz.py stop

Ezviz cloud PTZ protocol requires:
  command = UPPERCASE   (UP/DOWN/LEFT/RIGHT/UP_LEFT/UP_RIGHT/DOWN_LEFT/DOWN_RIGHT/CENTER/...)
  action  = "START" | "STOP"   (NOT 1/0)
Sending lowercase or action="1" yields meta.code=4 (silently ignored).
"""
import json
import os
import sys
import time
import uuid

CREDS = os.environ.get("EZVIZ_ENV_FILE", "/opt/cctv/ezviz.env")

# name -> Ezviz command token
DIRS = {
    "up": "UP",
    "down": "DOWN",
    "left": "LEFT",
    "right": "RIGHT",
    "upleft": "UP_LEFT",
    "upright": "UP_RIGHT",
    "downleft": "DOWN_LEFT",
    "downright": "DOWN_RIGHT",
    "center": "CENTER",
    "zoom_in": "ZOOM_IN",
    "zoom_out": "ZOOM_OUT",
    "focus_near": "FOCUS_NEAR",
    "focus_far": "FOCUS_FAR",
}


def load():
    d = {}
    with open(CREDS, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            d[k.strip()] = v.strip().strip('"').strip("'")
    return d


def call(client, sn, command, action, speed):
    r = client._session.put(
        f"https://{client._token['api_url']}/v3/devices/{sn}/ptzControl",
        data={
            "command": command,
            "action": action,
            "channelNo": "1",
            "speed": speed,
            "uuid": str(uuid.uuid4()),
            "serial": sn,
        },
        timeout=20,
    )
    try:
        j = r.json()
    except Exception:
        return {"ok": False, "http": r.status_code, "body": r.text[:200]}
    code = (j.get("meta") or {}).get("code")
    msg = (j.get("meta") or {}).get("message")
    LIMITS = {
        1310735: "kamera sudah di batas atas (tidak bisa naik lagi)",
        1310736: "kamera sudah di batas bawah (tidak bisa turun lagi)",
        1310729: "perintah tidak didukung kamera",
        4: "perintah ditolak kamera",
    }
    out = {"ok": code == 200, "code": code, "msg": msg}
    if code in LIMITS:
        out["error"] = LIMITS[code]
    return out


def main():
    args = sys.argv[1:]
    if not args:
        print(json.dumps({"ok": False, "error": "usage: ptz.py <dir> [speed] [ms]"}))
        return 1

    cfg = load()
    from pyezviz import EzvizClient

    c = EzvizClient(cfg["EZVIZ_USER"], cfg["EZVIZ_PASS"])
    c.login()
    sn = cfg["EZVIZ_SN"]

    if args[0] == "stop":
        # stop every axis to be safe
        for cmd in ("UP", "DOWN", "LEFT", "RIGHT"):
            call(c, sn, cmd, "STOP", 5)
        print(json.dumps({"ok": True, "stopped": True}))
        return 0

    if args[0] == "preset":
        idx = int(args[1]) if len(args) > 1 else 1
        # preset move uses the same endpoint with GOTO + index
        r = c._session.put(
            f"https://{c._token['api_url']}/v3/devices/{sn}/ptzControl",
            data={"command": "GOTO", "action": "START", "channelNo": "1",
                  "speed": 5, "presetIndex": idx, "uuid": str(uuid.uuid4()),
                  "serial": sn},
            timeout=20,
        )
        j = r.json()
        code = (j.get("meta") or {}).get("code")
        print(json.dumps({"ok": code == 200, "code": code, "preset": idx}))
        return 0

    key = args[0].lower()
    if key not in DIRS:
        print(json.dumps({"ok": False, "error": f"arah tidak dikenal: {args[0]}",
                          "valid": sorted(DIRS)}))
        return 1

    speed = int(args[1]) if len(args) > 1 else 5
    speed = max(0, min(speed, 7))   # Ezviz rejects speed > 7
    duration = int(args[2]) if len(args) > 2 else 900
    command = DIRS[key]

    start = call(c, sn, command, "START", speed)
    if not start.get("ok"):
        print(json.dumps({"ok": False, "stage": "start", **start}))
        return 1
    if key == "center":
        print(json.dumps({"ok": True, "dir": key, "code": start["code"]}))
        return 0

    time.sleep(max(0.1, duration / 1000.0))
    stop = call(c, sn, command, "STOP", speed)
    print(json.dumps({"ok": stop.get("ok", False), "dir": key,
                      "code": stop.get("code"), "ms": duration}))
    return 0 if stop.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
