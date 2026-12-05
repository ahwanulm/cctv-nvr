#!/usr/bin/env python3
"""Person detection on motion evidence photos: YOLOX-nano on onnxruntime.

Why: the pixel-difference detector cannot tell a person from a light change,
a shadow, a fan or a curtain, so a busy day logged 60-120 "motion" events an
hour. Running a small object detector on each event's photo -- not on the
live stream -- answers "is there a person?" for a few hundred ms of CPU per
event, which this S905X can afford.

Choices, both forced by the box:
  * onnxruntime from PyPI (~20 MB) instead of OpenCV from apt: apt wanted 117
    packages on a root fs with 795 MB free, and its cv2 is built against
    numpy 1.26 while the box runs numpy 2.x.
  * JPEG decode, resize and letterbox by ffmpeg, which is already installed;
    there is no PIL/cv2 here.

Model: yolox_nano.onnx from the official YOLOX release 0.1.1rc0 (Apache-2.0),
416x416, COCO classes; only class 0 (person) is used.

    python3 person.py photo.jpg [...]     # prints the persons found
"""
import json
import os
import subprocess
import sys
import threading
import time

import numpy as np

MODEL = os.environ.get("PERSON_MODEL", "/opt/cctv/models/yolox_nano.onnx")
SIZE = 416
# Calibrated on 32 real event photos from this camera: every frame scoring
# 0.18-0.30 showed a real but partial person (an arm on the chair, legs at the
# edge, someone backlit in the doorway), while the empty frames -- a swivelling
# chair, a motorbike outside -- scored 0. 0.40 missed a third of the people.
CONF = float(os.environ.get("PERSON_CONF", "0.18"))
# At night the camera switches to IR (a black-and-white picture), and there
# 0.18 is not safe: of the first 8 IR event photos (29 Nov), the two that
# scored were both false -- a lens-filling blur at 0.195 (box = whole frame)
# and window grilles read as three small "people" at 0.238. No real person
# was in any of them, so CONF_IR is a cautious guess to revisit with real
# night detections.
CONF_IR = float(os.environ.get("PERSON_CONF_IR", "0.35"))
IR_CHROMA = 6.0          # mean |R-G|+|G-B| below this = IR picture (IR: 0.0)
# A box over most of the frame is never a person to report here (seen: the
# 22:28 IR blur, box 0.01-0.98 x 0.00-1.00).
MAX_AREA = 0.7
NMS_IOU = 0.45
THREADS = int(os.environ.get("PERSON_THREADS", "2"))

_sess = None
_lock = threading.Lock()


def available():
    try:
        import onnxruntime  # noqa: F401
    except ImportError:
        return False
    return os.path.isfile(MODEL)


def _session():
    global _sess
    with _lock:
        if _sess is None:
            import onnxruntime as ort
            so = ort.SessionOptions()
            so.intra_op_num_threads = THREADS
            so.inter_op_num_threads = 1
            _sess = ort.InferenceSession(MODEL, so, providers=["CPUExecutionProvider"])
        return _sess


def _probe_size(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                          "-show_entries", "stream=width,height", "-of", "csv=p=0", path],
                         capture_output=True, text=True, timeout=10).stdout.strip()
    w, h = out.split(",")[:2]
    return int(w), int(h)


def _load(path):
    """Letterboxed BGR uint8 (SIZE x SIZE x 3) the way YOLOX's preproc makes it
    (keep aspect, top-left aligned, pad with 114), plus the content size.

    ONE ffmpeg call: it scales to fit and writes a PPM, whose header carries
    the scaled size, so no ffprobe is needed. The old ffprobe + ffmpeg pair
    cost 1.07 s per photo against 0.32 s for the model itself (measured).
    Boxes are normalised by the content size, so the original size is not
    needed either.

    A ``.ppm`` path is read as it is, with no ffmpeg at all: motion.py's own
    decoder writes each evidence frame already scaled to fit SIZE. Merely
    starting ffmpeg costs ~0.55 s on this S905X (measured 4 Dec, more than the
    model), and one event checks up to three photos.
    """
    if path.endswith(".ppm"):
        with open(path, "rb") as fh:
            raw = fh.read()
    else:
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-frames:v", "1",
                              "-vf", f"scale={SIZE}:{SIZE}:force_original_aspect_ratio=decrease:flags=bilinear",
                              "-pix_fmt", "rgb24", "-f", "image2pipe", "-c:v", "ppm", "-"],
                             capture_output=True, timeout=15).stdout
    # P6\n<w> <h>\n<max>\n<data>
    parts = raw.split(b"\n", 3)
    if len(parts) < 4 or parts[0] != b"P6":
        raise ValueError("decode failed")
    nw, nh = (int(v) for v in parts[1].split())
    data = parts[3][:nw * nh * 3]
    if len(data) < nw * nh * 3:
        raise ValueError("decode failed")
    img = np.full((SIZE, SIZE, 3), 114, np.uint8)
    img[:nh, :nw] = np.frombuffer(data, np.uint8).reshape(nh, nw, 3)[:, :, ::-1]   # RGB -> BGR
    return img, 1.0, nw, nh


_grid = None


def _decode(out):
    """YOLOX export without decode: add the grid, scale by stride, exp(wh)."""
    global _grid
    if _grid is None:
        grids, strides = [], []
        for s in (8, 16, 32):
            n = SIZE // s
            yv, xv = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
            grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
            strides.append(np.full((n * n, 1), s))
        _grid = (np.concatenate(grids).astype(np.float32), np.concatenate(strides).astype(np.float32))
    g, s = _grid
    out = out.copy()
    out[:, :2] = (out[:, :2] + g) * s
    out[:, 2:4] = np.exp(out[:, 2:4]) * s
    return out


def _nms(boxes, scores):
    order = scores.argsort()[::-1]
    keep = []
    while order.size:
        i = order[0]
        keep.append(i)
        xx1 = np.maximum(boxes[i, 0], boxes[order[1:], 0])
        yy1 = np.maximum(boxes[i, 1], boxes[order[1:], 1])
        xx2 = np.minimum(boxes[i, 2], boxes[order[1:], 2])
        yy2 = np.minimum(boxes[i, 3], boxes[order[1:], 3])
        inter = np.clip(xx2 - xx1, 0, None) * np.clip(yy2 - yy1, 0, None)
        a = (boxes[i, 2] - boxes[i, 0]) * (boxes[i, 3] - boxes[i, 1])
        b = (boxes[order[1:], 2] - boxes[order[1:], 0]) * (boxes[order[1:], 3] - boxes[order[1:], 1])
        iou = inter / np.maximum(a + b - inter, 1e-6)
        order = order[1:][iou < NMS_IOU]
    return keep


def is_ir(content):
    """True for the camera's black-and-white night (IR) picture."""
    a = content[::8, ::8].reshape(-1, 3).astype(np.int16)
    return float((np.abs(a[:, 0] - a[:, 1]) + np.abs(a[:, 1] - a[:, 2])).mean()) < IR_CHROMA


_rot = {"at": -1e9, "flip": False}


def _flipped():
    """Is this process's camera mounted upside down (cams.rotation)?

    YOLOX is trained on upright people and misses most upside-down ones, so
    the picture is turned before the model and the boxes turned back: every
    box stays in the stream's own coordinates, like the stream itself.
    Re-read at most every 5 s, so the panel's rotate button takes effect
    without a restart.
    """
    now = time.monotonic()
    if now - _rot["at"] > 5:
        _rot["at"] = now
        try:
            import cams
            _rot["flip"] = cams.rotation(cams.get()) == 180
        except Exception:
            _rot["flip"] = False
    return _rot["flip"]


def _unflip(res):
    for p in res:
        x0, y0, x1, y1 = p["box"]
        p["box"] = [round(1 - x1, 4), round(1 - y1, 4), round(1 - x0, 4), round(1 - y0, 4)]
    return res


def detect_ex(path, conf=None):
    """(persons, ir) for a JPEG. conf None = CONF by day, CONF_IR at night."""
    img, r, w, h = _load(path)
    ir = is_ir(img[:h, :w])
    flip = _flipped()
    if flip:
        img[:h, :w] = img[:h, :w][::-1, ::-1].copy()
    res = _infer(img, r, w, h, conf if conf is not None else (CONF_IR if ir else CONF))
    return (_unflip(res) if flip else res), ir


def detect(path, conf=None):
    """Persons in a JPEG: [{"score", "box": [x0, y0, x1, y1] in 0..1}], best first."""
    return detect_ex(path, conf)[0]


def detect_bgr(frame, conf=None):
    """Same for a raw BGR frame (h x w x 3, already scaled to fit SIZE).

    For the PTZ tracker, which reads decoded frames straight from the relay:
    no JPEG, no ffmpeg process per check -- the model alone, ~0.3 s.
    """
    nh, nw = frame.shape[:2]
    flip = _flipped()
    img = np.full((SIZE, SIZE, 3), 114, np.uint8)
    img[:nh, :nw] = frame[::-1, ::-1] if flip else frame
    if conf is None:
        conf = CONF_IR if is_ir(frame) else CONF
    res = _infer(img, 1.0, nw, nh, conf)
    return _unflip(res) if flip else res


def _infer(img, r, w, h, conf):
    x = img.transpose(2, 0, 1)[None].astype(np.float32)
    sess = _session()
    out = sess.run(None, {sess.get_inputs()[0].name: x})[0][0]
    out = _decode(out)
    scores = out[:, 4] * out[:, 5]            # objectness x P(person)
    m = scores >= conf
    if not m.any():
        return []
    b, sc = out[m, :4], scores[m]
    boxes = np.stack([b[:, 0] - b[:, 2] / 2, b[:, 1] - b[:, 3] / 2,
                      b[:, 0] + b[:, 2] / 2, b[:, 1] + b[:, 3] / 2], 1) / r
    res = []
    for i in _nms(boxes, sc):
        x0, y0, x1, y1 = (float(v) for v in boxes[i])
        box = [round(max(0.0, x0 / w), 4), round(max(0.0, y0 / h), 4),
               round(min(1.0, x1 / w), 4), round(min(1.0, y1 / h), 4)]
        if (box[2] - box[0]) * (box[3] - box[1]) > MAX_AREA:
            continue
        res.append({"score": round(float(sc[i]), 3), "box": box})
    return res


def relabel_ir(motion_dir):
    """Re-check IR event photos labelled with the day threshold.

    Writes OVERRIDE records to the sidecar; web.py applies them over the
    label stored in events.jsonl.
    """
    side = os.path.join(motion_dir, "persons.jsonl")
    labels = {}
    try:
        with open(side, "r", encoding="utf-8") as fh:
            for l in fh:
                try:
                    r = json.loads(l)
                    labels[r["img"]] = r
                except (ValueError, KeyError):
                    pass
    except OSError:
        pass
    n = 0
    with open(os.path.join(motion_dir, "events.jsonl"), "r", encoding="utf-8") as fh:
        events = [json.loads(l) for l in fh if l.strip()]
    for e in events:
        img = e.get("img")
        score = labels.get(img, e).get("person")
        if not img or not score:
            continue                              # nothing labelled as a person
        p = os.path.join(motion_dir, img)
        if not os.path.isfile(p):
            continue
        found, ir = detect_ex(p)
        if not ir:
            continue
        rec = {"img": img, "person": found[0]["score"] if found else 0.0,
               "boxes": [f["box"] for f in found[:5]], "override": True, "ir": True}
        with open(side, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        n += 1
        print(f"  {img}: {score} -> {rec['person']}", flush=True)
    print(f"relabel IR: {n} foto", flush=True)


def backfill(motion_dir):
    """Label old events that predate the person check.

    Results go to a SIDECAR, persons.jsonl, never into events.jsonl: motion.py
    appends to events.jsonl at any moment and a rewrite here could lose an
    event. web.py merges the two by image name.
    """
    events = os.path.join(motion_dir, "events.jsonl")
    side = os.path.join(motion_dir, "persons.jsonl")
    done = set()
    try:
        with open(side, "r", encoding="utf-8") as fh:
            done = {json.loads(l)["img"] for l in fh if l.strip()}
    except (OSError, ValueError, KeyError):
        pass
    todo = []
    with open(events, "r", encoding="utf-8") as fh:
        for line in fh:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if "person" not in e and e.get("img") and e["img"] not in done:
                todo.append(e["img"])
    print(f"backfill: {len(todo)} foto", flush=True)
    for i, img in enumerate(reversed(todo)):        # newest first: most useful
        p = os.path.join(motion_dir, img)
        if not os.path.isfile(p):
            continue
        try:
            found = detect(p)
        except Exception as e:
            print(f"  {img}: {e}", flush=True)
            continue
        rec = {"img": img, "person": found[0]["score"] if found else 0.0,
               "boxes": [f["box"] for f in found[:5]]}
        with open(side, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        if i % 50 == 0:
            print(f"  {i}/{len(todo)}", flush=True)
    print("backfill selesai", flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--relabel-ir"]:
        relabel_ir(sys.argv[2] if len(sys.argv) > 2 else
                   os.path.join(os.environ.get("HDD_MOUNT", "/mnt/hdd"), "cctv/motion"))
        sys.exit(0)
    if sys.argv[1:2] == ["--backfill"]:
        backfill(sys.argv[2] if len(sys.argv) > 2 else
                 os.path.join(os.environ.get("HDD_MOUNT", "/mnt/hdd"), "cctv/motion"))
        sys.exit(0)
    for p in sys.argv[1:]:
        t = time.time()
        try:
            r = detect(p)
        except Exception as e:
            r = f"error: {e}"
        print(json.dumps({"file": os.path.basename(p), "ms": round((time.time() - t) * 1000), "persons": r}))
