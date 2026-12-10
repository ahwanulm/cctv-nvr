#!/usr/bin/env python3
"""Keep one go2rtc stream running with nobody watching: cctv-warm@<stream>.

The viewer that never leaves (see systemd/cctv-warm@.service for why), plus
one check: the ffmpeg relay must carry every track it is meant to copy.

h6c_mse / h6c_hd are ffmpeg copies of go2rtc's own h6c_sub / h6c_main.
ffmpeg reads the source's track list once, at start, and never again. When
it starts while the camera is still coming back, it can catch a partial
list and then relay that partial stream for as long as anyone watches --
and this warm viewer means someone always watches:

- 1 Dec 22:30: the H6C rebooted, h6c_mse came back with audio only, and for
  17 h nothing reading it got a picture (live person boxes, following, the
  panel's SD view).
- 4 Dec 13:45: a burst of camera reconnects, and both relays came back with
  video only; "Dengar" in the panel then had no sound to play.

Since 6 Dec the ffmpeg copies video only (-an) and the sound is a second,
plain go2rtc source (go2rtc.yaml: one ffmpeg muxing both held video up to
10 s behind). So the check looks at the ffmpeg producer alone and expects
of it only the kinds its command does not drop (-an / -vn).

Every CHECK_S this compares those with the source's tracks. When the
relay lacks one for BAD_CHECKS checks in a row, the relay's ffmpeg is
stopped. go2rtc sees it end and, since
viewers are still attached (this one at least), starts it again at once,
now with the full track list. Viewers stay connected. Simply leaving, as
this used to, restarted nothing while a browser was still watching.

The ffmpeg is found by its exact command line, which go2rtc reports as the
producer's "source" and which ends in an output path unique to that relay,
so no other process can match.

  warm.py h6c_mse
"""
import json
import os
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request

API = "http://127.0.0.1:1984/api"
CHECK_S = 20
BAD_CHECKS = 3          # ~1 min: a reconnect normally has every track in seconds
RESTREAM = "rtsp://127.0.0.1:8554/"


def log(msg):
    print(msg, flush=True)


def stream_info(name):
    url = f"{API}/streams?src={urllib.parse.quote(name)}"
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.load(r) or {}


def kinds(producers):
    """Track kinds a stream receives: {"video", "audio"} (backchannel left out)."""
    out = set()
    for p in producers:
        for m in p.get("medias") or []:
            parts = [s.strip() for s in str(m).split(",")]
            if len(parts) >= 2 and parts[1] == "recvonly":
                out.add(parts[0])
    return out


def missing_tracks(src):
    """(kinds the relay lacks but its source has, the relay's ffmpeg command).

    Only the ffmpeg producer counts, and only for the kinds it copies: the
    stream's other sources (the plain ?audio one) are go2rtc's own and
    start only when a viewer asks for that track. Empty set when there is
    no verdict: relay or source still connecting, or a stream that is not
    a relay of go2rtc's own restream.
    """
    for p in stream_info(src).get("producers") or []:
        cmd = str(p.get("source") or "")
        up = str(p.get("url") or "")
        if not (cmd.startswith("exec:") and up.startswith(RESTREAM)):
            continue
        have = kinds([p])
        if not have:
            return set(), None             # still connecting: not stuck
        argv = cmd.split()
        want = kinds(stream_info(up[len(RESTREAM):]).get("producers") or [])
        if "-an" in argv:
            want.discard("audio")
        if "-vn" in argv:
            want.discard("video")
        return want - have, cmd[len("exec:"):]
    return set(), None


def relay_pids(cmd):
    """PIDs whose command line is exactly `cmd` (go2rtc splits it on spaces)."""
    argv = cmd.split()
    pids = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/cmdline", "rb") as f:
                got = f.read().rstrip(b"\0").split(b"\0")
        except OSError:
            continue
        if [a.decode(errors="replace") for a in got] == argv:
            pids.append(int(d))
    return pids


def restart_relay(src, cmd):
    """Stop the relay's ffmpeg so go2rtc starts it afresh. False if not found."""
    pids = relay_pids(cmd) if cmd else []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as e:
            log(f"{src}: tidak bisa menghentikan ffmpeg {pid}: {e}")
            return False
    return bool(pids)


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
                lack, cmd = missing_tracks(src)
            except Exception:
                lack, cmd = set(), None    # go2rtc busy or restarting: no verdict
            bad = bad + 1 if lack else 0
            if bad < BAD_CHECKS:
                continue
            what = "/".join(sorted(lack))
            if restart_relay(src, cmd):
                log(f"{src}: relay tanpa {what} selama ±{bad * CHECK_S} s, "
                    "ffmpeg-nya dihentikan agar go2rtc membukanya ulang")
                bad = 0
                continue
            # relay process not found: fall back to leaving, so go2rtc
            # restarts it once nobody else is watching either
            log(f"{src}: relay tanpa {what} dan ffmpeg-nya tidak ditemukan, melepas")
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
