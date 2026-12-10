#!/usr/bin/env python3
"""Is each camera actually working? Shared by recorder.py (alerts) and web.py.

Why this exists
---------------
The V380 stopped serving RTSP on 7 Dec 18:40 and nobody noticed for two
days: no recording, no motion, and the panel still said "Kamera online".
That flag was ``bool(streams.get(name))`` on go2rtc's /api/streams, which
lists every CONFIGURED stream whether or not its camera answers -- so it was
true for any camera in go2rtc.yaml. And the panel's "rekaman berhenti"
warning looked only at today's and yesterday's folders, so after two days
without a file it had nothing to compare and said nothing.

What "online" means here
------------------------
A camera is online when go2rtc holds a live connection to it (its producer
has a ``remote_addr``) OR its newest recording was written in the last
STALE_SECS. Either alone is not enough: go2rtc connects only while someone
consumes the stream, and a recording can stop for reasons that are not the
camera (the HDD, the recorder). The recorder consumes every camera's main
stream around the clock, so on this box the two agree within seconds.

When a camera is offline, ``probe()`` says WHY, from the camera's own
address: off the network, or up but refusing RTSP (the V380 does this after
a firmware update or a reset in its app turns RTSP off). That sentence is
what the alert and the panel show, because it is what tells the owner where
to look.

State
-----
recorder.py writes what it concluded to STATE_FILE (persistent, so a reboot
neither repeats an alert nor forgets how long a camera has been down);
web.py reads it for the reason and the "since" time.
"""
import datetime
import json
import os
import socket
import time
import urllib.parse
import urllib.request

GO2RTC = os.environ.get("GO2RTC_URL", "http://127.0.0.1:1984")
STATE_ROOT = os.environ.get("CCTV_STATE", "/opt/cctv")
STATE_FILE = os.environ.get("HEALTH_FILE", os.path.join(STATE_ROOT, "health.json"))
# A segment is 120 s and ffmpeg writes into it continuously; 5 min without
# a write is no longer a slow segment boundary.
STALE_SECS = int(os.environ.get("HEALTH_STALE_SECS", "300"))

TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")


def streams():
    """go2rtc's /api/streams, or {} when go2rtc does not answer."""
    try:
        with urllib.request.urlopen(GO2RTC + "/api/streams", timeout=4) as r:
            return json.loads(r.read().decode())
    except Exception:
        return {}


def producer_up(all_streams, name):
    """Does go2rtc hold a live connection for this stream right now?"""
    for p in (all_streams.get(name) or {}).get("producers") or []:
        if p.get("remote_addr"):
            return True
    return False


def camera_addr(all_streams, name):
    """(host, port) of the camera behind a go2rtc stream, or None.

    go2rtc masks the credentials in the URL it reports ("rtsp://***@host"),
    which is all this needs: only the host and port are used.
    """
    for p in (all_streams.get(name) or {}).get("producers") or []:
        url = p.get("url") or ""
        if url.startswith("ffmpeg:"):
            url = url[len("ffmpeg:"):]
        try:
            u = urllib.parse.urlsplit(url)
            if u.scheme.startswith("rtsp") and u.hostname:
                if u.hostname in ("127.0.0.1", "localhost"):
                    continue          # a relay of another stream, not a camera
                return u.hostname, u.port or 554
        except ValueError:
            continue
    return None


def _day_dirs(root):
    try:
        names = [e.name for e in os.scandir(root) if e.is_dir()]
    except OSError:
        return []
    return sorted((n for n in names if len(n) == 10 and n[4] == "-"), reverse=True)


def newest_recording(cam):
    """mtime of the camera's newest segment, 0.0 when it has none.

    Walks day folders newest first and stops at the first one with a file,
    so a camera that has been down for days still reports when it last
    recorded instead of "nothing today".
    """
    root = cam["rec_dir"]
    for d in _day_dirs(root):
        newest = 0.0
        try:
            for e in os.scandir(os.path.join(root, d)):
                if e.name.endswith(".mp4"):
                    try:
                        newest = max(newest, e.stat().st_mtime)
                    except OSError:
                        pass
        except OSError:
            continue
        if newest:
            return newest
    return 0.0


def probe(addr, timeout=3.0):
    """Why is the camera not streaming? One short Indonesian sentence."""
    if not addr:
        return "alamat kamera tidak diketahui"
    host, port = addr
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
        return (f"kamera terjangkau di {host}:{port}, tetapi tidak mengirim gambar "
                f"(coba matikan-nyalakan kamera)")
    except ConnectionRefusedError:
        return (f"kamera menyala di {host}, tetapi RTSP (port {port}) menolak; "
                f"cek apakah RTSP/ONVIF masih aktif di aplikasi kamera")
    except (socket.timeout, TimeoutError, OSError):
        return (f"kamera tidak terjangkau di {host} "
                f"(mati, Wi-Fi putus, atau alamat IP-nya berubah)")


def check(cam, all_streams=None, now=None):
    """{"online", "last_rec", "age"} for one camera. Never raises."""
    now = now or time.time()
    all_streams = streams() if all_streams is None else all_streams
    last = newest_recording(cam)
    age = round(now - last) if last else None
    up = producer_up(all_streams, cam["streams"]["main"])
    return {"online": up or (age is not None and age <= STALE_SECS),
            "last_rec": last or None, "age": age}


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state):
    try:
        os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def fmt_time(ts, now=None):
    """'18:40' today, 'kemarin 18:40', else '7 Des 18:40'."""
    if not ts:
        return "-"
    t = datetime.datetime.fromtimestamp(ts)
    today = datetime.datetime.fromtimestamp(now or time.time()).date()
    if t.date() == today:
        return f"{t:%H:%M}"
    if t.date() == today - datetime.timedelta(days=1):
        return f"kemarin {t:%H:%M}"
    bulan = ("Jan", "Feb", "Mar", "Apr", "Mei", "Jun",
             "Jul", "Agu", "Sep", "Okt", "Nov", "Des")[t.month - 1]
    return f"{t.day} {bulan} {t:%H:%M}"


def fmt_span(secs):
    """'45 menit', '2 jam 15 menit', '2 hari 3 jam'."""
    m = max(0, int(secs)) // 60
    if m < 60:
        return f"{m} menit"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h} jam" + (f" {m} menit" if m else "")
    d, h = divmod(h, 24)
    return f"{d} hari" + (f" {h} jam" if h else "")


def telegram_text(text):
    """Send a plain message to the notify chat. True when Telegram took it.

    Off (False) unless TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set, the
    same /opt/cctv/notify.env motion.py uses. Deliberately NOT silenced by
    the motion "pause" file: pausing person alerts while at home must not
    also hide a camera that stopped recording.
    """
    if not (TG_TOKEN and TG_CHAT):
        return False
    try:
        body = urllib.parse.urlencode({"chat_id": TG_CHAT, "text": text}).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", data=body)
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
        return True
    except Exception:
        return False
