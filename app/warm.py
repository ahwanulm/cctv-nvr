#!/usr/bin/env python3
"""Keep one go2rtc stream running with nobody watching: cctv-warm@<stream>.

The viewer that never leaves (see systemd/cctv-warm@.service for why), plus
one check: the stream's source must carry VIDEO.

Why the check: on 1 Dec 22:30 the H6C rebooted, and the h6c_mse relay
(ffmpeg copy of h6c_sub) reconnected while the camera offered only its
audio. ffmpeg then relayed audio and nothing else -- and kept doing so for
17 hours, because this warm viewer never left, so go2rtc never had a reason
to restart it. Everything reading h6c_mse lost its picture: the live person
boxes, following, the panel's SD view.

So every CHECK_S this asks go2rtc what the source delivers; when it has
media but no video for BAD_CHECKS checks in a row, the viewer leaves (exit
1). With no viewer left go2rtc stops the relay, and systemd brings this
back RestartSec later, which starts it afresh with video. A source still
connecting (no media yet) is not counted: that is a camera rebooting, not a
stuck relay.

  warm.py h6c_mse
"""
import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request

API = "http://127.0.0.1:1984/api"
CHECK_S = 20
BAD_CHECKS = 3          # ~1 min: a reconnect normally has video in seconds


def log(msg):
    print(msg, flush=True)


def has_audio_only(src):
    """True when the source is up but carries no video track."""
    url = f"{API}/streams?src={urllib.parse.quote(src)}"
    with urllib.request.urlopen(url, timeout=5) as r:
        info = json.load(r)
    medias = [m for p in info.get("producers") or [] for m in p.get("medias") or []]
    return bool(medias) and not any(m.startswith("video") for m in medias)


def main():
    src = sys.argv[1]
    viewer = subprocess.Popen(
        ["curl", "-sSN", "--no-buffer", "-o", "/dev/null",
         f"{API}/stream.mp4?src={urllib.parse.quote(src)}"])
    bad = 0
    try:
        while viewer.poll() is None:
            time.sleep(CHECK_S)
            try:
                bad = bad + 1 if has_audio_only(src) else 0
            except Exception:
                bad = 0                    # go2rtc busy or restarting: no verdict
            if bad >= BAD_CHECKS:
                log(f"{src}: sumber tanpa video selama ±{bad * CHECK_S} s, "
                    "melepas agar go2rtc membuka ulang relay")
                return 1
        return viewer.returncode or 1      # curl ended: systemd restarts us
    finally:
        if viewer.poll() is None:
            viewer.terminate()
            try:
                viewer.wait(timeout=5)
            except subprocess.TimeoutExpired:
                viewer.kill()


if __name__ == "__main__":
    sys.exit(main())
