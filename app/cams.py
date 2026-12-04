#!/usr/bin/env python3
"""The cameras this box serves, shared by recorder, motion, ptzd and web.

The list lives in /opt/cctv/cameras.json (no secrets in it: RTSP URLs are in
go2rtc.yaml, ONVIF credentials in each camera's env file). Without that file
the box serves the single original camera exactly as before, so an install
that never added a second camera keeps every path it had.

    [
      {"id": "h6c",  "name": "Ezviz H6C", "legacy": true},
      {"id": "v380", "name": "V380",
       "streams": {"sd": "v380_sub", "hd": "v380_main"},
       "hd_label": "1280×720", "sd_label": "640×360"}
    ]

Everything not given is derived from the id:

* the "legacy" camera keeps the original layout -- recordings in
  $HDD_MOUNT/cctv/rec, events in cctv/motion, state files in /opt/cctv, the
  services cctv-motion / cctv-ptzd -- so its 14 days of history stay put;
* any other camera gets its own corner -- $HDD_MOUNT/cctv/cams/<id>/...,
  /opt/cctv/cams/<id>/, and the template instances cctv-motion@<id> /
  cctv-ptzd@<id> / cctv-hls@<id>.

"talk": false hides the panel's "Bicara" button for a camera; "talk_stream"
names the go2rtc stream that carries its two-way audio backchannel (default
the <id>_main stream, i.e. the camera's own RTSP session).

go2rtc stream names default to <id>_main, <id>_sub (both from the camera)
and <id>_mse / <id>_hd (what the browser plays). A camera whose SDP carries
its SPS can play <id>_sub / <id>_main directly; see go2rtc.yaml. A guest
plays "sd_guest" / "hd_guest" instead, default <sd>_video / <hd>_video:
go2rtc streams that must carry no audio (rtsp://127.0.0.1:8554/<sd>?video).
"""
import json
import os
import re

CAMS_FILE = os.environ.get("CCTV_CAMERAS", "/opt/cctv/cameras.json")
STATE_ROOT = os.environ.get("CCTV_STATE", "/opt/cctv")
_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_LEGACY = {"id": "h6c", "name": "Ezviz H6C", "legacy": True}


def _hdd():
    return os.environ.get("HDD_MOUNT", "/mnt/hdd")


def _fill(c):
    cid = str(c.get("id", ""))
    if not _ID_RE.fullmatch(cid):
        raise ValueError(f"id kamera tidak valid: {cid!r}")
    legacy = bool(c.get("legacy"))
    d = dict(c)
    d["id"], d["legacy"] = cid, legacy
    d.setdefault("name", cid)
    d.setdefault("dir", "cctv" if legacy else f"cctv/cams/{cid}")
    given = d.get("streams") or {}
    d["streams"] = {k: given.get(k, f"{cid}_{suffix}")
                    for k, suffix in (("main", "main"), ("sub", "sub"),
                                      ("sd", "mse"), ("hd", "hd"))}
    # What a guest (public view-only) plays: the same picture with no audio
    # track, <sd>_video / <hd>_video in go2rtc.yaml. Hiding the speaker
    # button was not enough: go2rtc hands audio to any viewer that asks.
    for k in ("sd", "hd"):
        d["streams"][k + "_guest"] = given.get(k + "_guest", d["streams"][k] + "_video")
    d.setdefault("ptz", True)
    d.setdefault("hide_logo", legacy)           # the EZVIZ logo; others have none
    d.setdefault("hd_label", "2304×1296" if legacy else "")
    d.setdefault("sd_label", "768×432" if legacy else "")
    if legacy:
        d.setdefault("state_dir", STATE_ROOT)
        d.setdefault("ptz_sock", "/run/cctv-ptz/ptzd.sock")
        d.setdefault("zones", os.path.join(STATE_ROOT, "motion_zones.json"))
        d.setdefault("motion_unit", "cctv-motion")
        d.setdefault("ptz_unit", "cctv-ptzd")
        d.setdefault("hls_unit", "cctv-hls")
        d.setdefault("hls_dir", "/run/cctv-hls")
    else:
        d.setdefault("state_dir", os.path.join(STATE_ROOT, "cams", cid))
        d.setdefault("ptz_sock", f"/run/cctv-ptz-{cid}/ptzd.sock")
        d.setdefault("zones", os.path.join(d["state_dir"], "motion_zones.json"))
        d.setdefault("motion_unit", f"cctv-motion@{cid}")
        d.setdefault("ptz_unit", f"cctv-ptzd@{cid}")
        d.setdefault("hls_unit", f"cctv-hls@{cid}")
        d.setdefault("hls_dir", f"/run/cctv-hls-{cid}")
    root = os.path.join(_hdd(), d["dir"])
    d["rec_dir"] = os.path.join(root, "rec")
    d["rec_sub_dir"] = os.path.join(root, "rec-sub")
    d["motion_dir"] = os.path.join(root, "motion")
    return d


def load(path=None):
    """Every configured camera, filled in. Never empty, never raises."""
    path = path or CAMS_FILE
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            raw = raw.get("cameras", [])
        out, seen = [], set()
        for c in raw:
            d = _fill(c)
            if d["id"] in seen:
                continue
            seen.add(d["id"])
            out.append(d)
        if out:
            return out
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, AttributeError) as e:
        print(f"cams: {path} tidak bisa dibaca ({e}), pakai kamera bawaan", flush=True)
    return [_fill(_LEGACY)]


def get(cid=None, path=None):
    """One camera: ``cid``, else $CAM_ID, else the first one.

    An unknown id raises: a service started for a camera that is not in the
    list must fail loudly instead of quietly watching another camera.
    """
    cid = cid or os.environ.get("CAM_ID") or None
    all_ = load(path)
    if cid is None:
        return all_[0]
    for c in all_:
        if c["id"] == cid:
            return c
    raise KeyError(f"kamera {cid!r} tidak ada di {path or CAMS_FILE}")


def view_file(cam):
    return os.path.join(cam["state_dir"], "view.json")


def rotation(cam):
    """0, or 180 for a camera mounted upside down.

    Set from the panel (``/api/view``), stored in the camera's state dir. The
    camera cannot flip its own picture (the H6C's ONVIF video source offers no
    Rotate), so the stream and the recordings stay as the sensor sees them:
    the panel turns what it shows, person.py turns what it gives the model.
    """
    try:
        with open(view_file(cam), "r", encoding="utf-8") as fh:
            deg = int(json.load(fh).get("rotate", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        deg = int(cam.get("rotate") or 0)
    return 180 if deg == 180 else 0


def set_rotation(cam, deg):
    deg = 180 if int(deg) == 180 else 0
    path = view_file(cam)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"rotate": deg}, fh)
    os.replace(tmp, path)
    return deg


def label(cam, all_=None):
    """Prefix for notifications: the camera's name, but only with >1 camera."""
    all_ = all_ if all_ is not None else load()
    return f"{cam['name']}: " if len(all_) > 1 else ""


if __name__ == "__main__":
    print(json.dumps(load(), indent=2, ensure_ascii=False))
