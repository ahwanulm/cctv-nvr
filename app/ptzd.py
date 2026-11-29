#!/usr/bin/env python3
"""PTZ daemon for the Ezviz CS-H6C: ONVIF over the LAN, run over a unix socket.

Two separate problems were fixed here.

1. Latency. The old path was a one-shot script that imported pyezviz, logged in
   to the Ezviz cloud and sent one command, every time a button was pressed:

       import pyezviz   1.19 s
       login()          1.87 s
       PTZ START        0.13 s
       PTZ STOP         0.13 s

   Only 0.26 s of that was the camera command; the motor started moving ~3.2 s
   after the click. Now the daemon holds a discovered ONVIF session and a move
   costs one HTTP round trip on the LAN (~15 ms).

2. It did not move at all. The cloud API answers meta.code=200 to every command
   while the picture stays identical, and rejects CENTER with code 4. ONVIF does
   move it. See ptz_onvif.py for the evidence and for the SpaceNotSupported trap
   that made ContinuousMove look broken.

Protocol: one line of JSON per request on the unix socket.

    {"cmd": "move", "dir": "left", "speed": 5, "ms": 400}
        Start the motor, auto-stop after ms. Returns immediately.
    {"cmd": "move", "dir": "left", "hold": true}
        Start the motor and leave it running (panel press-and-hold).
    {"cmd": "stop"}
    {"cmd": "center"}
    {"cmd": "status"}
    {"cmd": "ping"}

Auto-stop matters: if a STOP is lost mid-network-twitch the camera would pan
into its end stop and sit there.
"""
import json
import os
import socketserver
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ptz_onvif  # noqa: E402

SOCK = os.environ.get("PTZ_SOCK", "/run/cctv-ptz/ptzd.sock")
SPEED_MAX = 7.0
# A hold is force-stopped after this even if the release never arrives.
MAX_MOVE_MS = 8000
RECONNECT_SECS = 5.0


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


class Ptz:
    def __init__(self):
        self.client = None
        self.error = None
        self.lock = threading.Lock()      # serialises SOAP calls
        self.timer = None                 # pending auto-stop
        self.started_at = 0.0
        self.direction = None

    # ------------------------------------------------------------- session
    def ensure(self):
        with self.lock:
            if self.client is not None:
                return self.client
            c = ptz_onvif.Onvif()
            info = c.discover()
            self.client = c
            self.error = None
            log(f"ONVIF siap: ptz={info['ptz']} profile={info['profile']}")
            return c

    def drop(self, why):
        log(f"sesi ONVIF dibuang ({why}), akan discovery ulang")
        self.client = None
        self.error = why

    def call(self, fn, *a, **kw):
        """Run one ONVIF call, rediscovering once if the session went stale."""
        for attempt in (1, 2):
            try:
                c = self.ensure()
                with self.lock:
                    return fn(c, *a, **kw)
            except ptz_onvif.OnvifError as e:
                if attempt == 1:
                    self.drop(str(e)[:120])
                    continue
                self.error = str(e)[:200]
                raise
        raise RuntimeError("unreachable")

    # ------------------------------------------------------------ stopping
    def _cancel_timer(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None

    def _arm(self, ms):
        self._cancel_timer()

        def fire():
            self.timer = None
            try:
                self.call(lambda c: c.stop())
                log("auto-stop")
            except Exception as e:
                log(f"auto-stop gagal: {str(e)[:120]}")
        t = threading.Timer(max(0.05, ms / 1000.0), fire)
        t.daemon = True
        self.timer = t
        t.start()

    def stop(self):
        self._cancel_timer()
        err = None
        for _ in range(2):
            try:
                self.call(lambda c: c.stop())
                self.direction = None
                return {"ok": True, "stopped": True}
            except Exception as e:
                err = str(e)[:160]
        return {"ok": False, "error": err}

    def center(self):
        self._cancel_timer()
        try:
            self.call(lambda c: c.goto_home())
            return {"ok": True, "dir": "center"}
        except Exception as e:
            # No presets on this camera; a stop is the safe fallback.
            self.call(lambda c: c.stop())
            return {"ok": True, "dir": "center", "note": "home ditolak, dihentikan",
                    "detail": str(e)[:120]}

    def move(self, direction, speed=5.0, ms=None, hold=False):
        speed = max(0.5, min(float(speed), SPEED_MAX))
        t0 = time.time()
        try:
            self.call(lambda c: c.move_dir(direction, speed))
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}
        took = (time.time() - t0) * 1000
        self.direction = direction
        self.started_at = time.time()

        if hold:
            self._arm(MAX_MOVE_MS)
            return {"ok": True, "dir": direction, "hold": True,
                    "backend": "onvif", "took_ms": round(took)}
        if ms is None:
            ms = 400
        ms = max(50, min(int(ms), MAX_MOVE_MS))
        self._arm(ms)
        return {"ok": True, "dir": direction, "ms": ms,
                "backend": "onvif", "took_ms": round(took)}


ptz = Ptz()


def handle(req):
    cmd = (req.get("cmd") or "").lower()

    if cmd == "ping":
        return {"ok": True, "ready": ptz.client is not None,
                "error": ptz.error, "backend": "onvif"}

    if cmd == "discover":
        try:
            ptz.ensure()
            return {"ok": True, "ready": True}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    if cmd == "status":
        try:
            return {"ok": True, "pan_tilt": ptz.call(lambda c: c.status()),
                    "direction": ptz.direction}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    if cmd == "stop":
        return ptz.stop()

    if cmd == "center":
        return ptz.center()

    if cmd == "move":
        key = (req.get("dir") or "").lower()
        if key not in ptz_onvif.VEC:
            return {"ok": False, "error": f"arah tidak dikenal: {key}",
                    "valid": sorted(ptz_onvif.VEC)}
        return ptz.move(key, req.get("speed", 5), req.get("ms"),
                        bool(req.get("hold")))

    return {"ok": False, "error": f"cmd tidak dikenal: {cmd}"}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            line = self.rfile.readline(4096)
            if not line:
                return
            req = json.loads(line.decode("utf-8", "replace"))
        except Exception as e:
            self.wfile.write((json.dumps({"ok": False,
                                          "error": f"bad request: {e}"}) + "\n").encode())
            return
        try:
            out = handle(req)
        except Exception as e:
            out = {"ok": False, "error": str(e)[:200]}
        try:
            self.wfile.write((json.dumps(out) + "\n").encode())
        except BrokenPipeError:
            pass


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    d = os.path.dirname(SOCK)
    if d:
        os.makedirs(d, exist_ok=True)
    try:
        os.unlink(SOCK)
    except FileNotFoundError:
        pass

    # Warm up so the first button press does not pay for discovery.
    def warm():
        while True:
            try:
                ptz.ensure()
                return
            except Exception as e:
                log(f"discovery gagal ({str(e)[:110]}), coba lagi dalam "
                    f"{RECONNECT_SECS:.0f}s")
                time.sleep(RECONNECT_SECS)

    threading.Thread(target=warm, daemon=True).start()

    srv = Server(SOCK, Handler)
    os.chmod(SOCK, 0o660)
    log(f"PTZ daemon listening on {SOCK}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        try:
            os.unlink(SOCK)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
