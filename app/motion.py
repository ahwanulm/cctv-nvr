#!/usr/bin/env python3
"""Local motion detection for CCTV.

Runs on the Armbian box, NOT in the Ezviz cloud (cloud switch returns 2004).

Key constraints learned the hard way:

1. The camera accepts only TWO concurrent RTSP sessions. go2rtc already holds
   both (h6c_main = ch101 for recording, h6c_sub = ch102 for live+motion), so
   this process must NEVER open its own RTSP connection to the camera.
   Snapshots therefore come from go2rtc's /api/frame.jpeg endpoint.

2. A long-lived ffmpeg consumer of go2rtc's RTSP relay eventually wedges: the
   process stays alive burning CPU but sits in futex/do_sys_poll waiting for
   packets that never arrive (observed after ~2-5 minutes). While wedged it
   silently detects nothing, which looks like "motion detection stopped".

   Rather than fight that, this detector uses SHORT BURSTS: it analyses ~20 s
   of video, exits, and reconnects. A stuck connection can therefore only lose
   at most one burst, and the stall watchdog kills a burst early if the decoded
   frame counter stops advancing.
"""
import datetime
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request

RTSP = os.environ.get("MOTION_RTSP", "rtsp://127.0.0.1:8554/h6c_sub")
SNAP_URL = os.environ.get("MOTION_SNAP_URL",
                          "http://127.0.0.1:1984/api/frame.jpeg?src=h6c_sub")
_HDD = os.environ.get("HDD_MOUNT", "/mnt/hdd")
OUTDIR = os.path.join(_HDD, "cctv/motion")
EVENTS = os.path.join(OUTDIR, "events.jsonl")

THRESH = 0.08        # scene-change threshold (0-1)
COOLDOWN = 20        # seconds between saved events
MAX_EVENTS = 500
BURST_SECS = 20      # length of one analysis burst before reconnecting
STALL_SECS = 8       # kill a burst if the frame counter stops advancing
# ffmpeg reports scene=1.0 for the very first frame of every connection, so new
# bursts used to fire a fake "motion" event every ~44 s. Ignore the opening
# frames of each burst, and additionally require a real pixel change before
# saving a snapshot.
WARMUP_SECS = 4
MIN_CHANGED = 40     # of 2304 downscaled pixels (64x36) must differ
PIXEL_DELTA = 25     # channel difference that counts as "changed"


def log(msg):
    print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def trim_events():
    try:
        with open(EVENTS, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
        if len(lines) > MAX_EVENTS:
            with open(EVENTS, "w", encoding="utf-8") as fh:
                fh.writelines(lines[-MAX_EVENTS:])
    except FileNotFoundError:
        pass


def grab_snapshot(path):
    """Fetch one JPEG from go2rtc - opens no new camera connection."""
    try:
        with urllib.request.urlopen(SNAP_URL, timeout=15) as r:
            data = r.read()
        if len(data) < 1000:
            log(f"snapshot terlalu kecil ({len(data)} B), dilewati")
            return False
        tmp = path + ".part"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
        return True
    except Exception as e:
        log(f"snapshot gagal: {str(e)[:120]}")
        return False


def pixel_changed(a, b):
    """Count how many of 2304 downscaled pixels differ meaningfully.

    Returns None if the comparison itself fails.
    """
    cmd = [
        "ffmpeg", "-v", "error", "-i", a, "-i", b,
        "-filter_complex",
        "[0][1]blend=all_mode=difference,scale=64:36,format=gray",
        "-f", "rawvideo", "-",
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=20).stdout
    except Exception:
        return None
    if len(out) < 64 * 36:
        return None
    return sum(1 for v in out[:64 * 36] if v > PIXEL_DELTA)


def run_burst(last_good):
    """Analyse BURST_SECS of video; return (frames, last_good_path)."""
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "info",
        "-rtsp_transport", "tcp",
        "-i", RTSP,
        "-an",
        "-t", str(BURST_SECS),
        # gte(scene,0) passes EVERY frame (so the frame counter and watchdog
        # keep working) while still computing a scene score per frame, which is
        # what we parse below. Using gt(scene,THRESH) here would drop all frames
        # on a still scene and look like a dead pipeline.
        "-vf", "select='gte(scene,0)',metadata=print",
        "-progress", "pipe:1", "-stats_period", "1",
        "-f", "null", "-",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, bufsize=1)

    state = {"frames": 0, "last": time.time(), "stop": False}

    def progress_reader():
        try:
            for line in proc.stdout:
                line = line.strip()
                if line.startswith("frame="):
                    try:
                        n = int(line.split("=", 1)[1])
                    except ValueError:
                        continue
                    if n != state["frames"]:
                        state["frames"] = n
                        state["last"] = time.time()
        except Exception:
            pass

    def watchdog():
        while not state["stop"]:
            time.sleep(2)
            if state["stop"]:
                return
            idle = time.time() - state["last"]
            if idle > STALL_SECS:
                log(f"burst macet ({idle:.0f}s tanpa frame), potong")
                try:
                    proc.kill()
                except Exception:
                    pass
                return

    threading.Thread(target=progress_reader, daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()

    started = time.time()
    last_event = 0.0
    score_re = re.compile(r"scene_score=([0-9.]+)")
    try:
        for line in proc.stderr:
            m = score_re.search(line)
            if not m:
                continue
            try:
                score = float(m.group(1))
            except ValueError:
                continue
            if score < THRESH:
                continue
            if time.time() - started < WARMUP_SECS:
                continue       # first frames of a burst always score high
            now = time.time()
            if now - last_event < COOLDOWN:
                continue
            last_event = now
            os.makedirs(OUTDIR, exist_ok=True)
            cand = os.path.join(OUTDIR, ".candidate.jpg")
            if not grab_snapshot(cand):
                continue

            # A high scene score can also come from sensor noise / auto-exposure.
            # Only keep the event if a meaningful number of pixels actually
            # changed compared with the previous saved frame.
            changed = None
            if last_good and os.path.isfile(last_good):
                changed = pixel_changed(last_good, cand)
                if changed is not None and changed < MIN_CHANGED:
                    continue
            elif last_good is None:
                # Nothing to compare against yet. Look at the previous frame
                # within this burst via the candidate file itself next time.
                pass

            name = datetime.datetime.now().strftime("motion-%Y%m%d-%H%M%S.jpg")
            path = os.path.join(OUTDIR, name)
            os.replace(cand, path)
            ev = {
                "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "ts": int(now),
                "img": name,
                "score": round(score, 3),
                "changed": changed,
            }
            with open(EVENTS, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(ev) + "\n")
            log(f"motion detected -> {name} "
                f"(score {score:.2f}, piksel berubah {changed})")
            trim_events()
            last_good = path
    except KeyboardInterrupt:
        pass
    finally:
        state["stop"] = True
        for fn in (proc.kill, lambda: proc.wait(timeout=5)):
            try:
                fn()
            except Exception:
                pass
    return state["frames"], last_good


def main():
    os.makedirs(OUTDIR, exist_ok=True)
    log(f"motion detector starting (burst={BURST_SECS}s), rtsp={RTSP} thresh={THRESH}")

    # Seed the reference frame from the newest saved event, if any, so the first
    # motion of a fresh start is compared against real history.
    last_good = None
    try:
        import glob
        saved = sorted(glob.glob(os.path.join(OUTDIR, "motion-*.jpg")))
        if saved:
            last_good = saved[-1]
            log(f"frame pembanding: {os.path.basename(last_good)}")
    except Exception:
        pass

    while True:
        try:
            frames, last_good = run_burst(last_good)
            # A burst that decoded almost nothing means the relay was dead;
            # back off a little so we don't spin.
            delay = 1 if frames > 20 else 5
        except KeyboardInterrupt:
            return 0
        except Exception as e:
            log(f"burst error: {str(e)[:120]}")
            delay = 5
        time.sleep(delay)


if __name__ == "__main__":
    sys.exit(main())
