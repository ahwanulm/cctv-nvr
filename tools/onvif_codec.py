"""Switch the camera's two encoders between H.265 and H.264 over ONVIF Media2.

Run on the box (it reads CAM_IP/CAM_USER/CAM_PASS from the environment):

    set -a; . /opt/cctv/camera.env; set +a
    python3 onvif_codec.py show            # current settings + H264 profiles offered
    python3 onvif_codec.py set H264        # back up current XML, then switch
    python3 onvif_codec.py restore         # put the backed-up XML back

Only Encoding (and the H.264 profile) changes; size, rate, bitrate and GOP are
kept exactly as the camera had them.
"""
import os
import re
import sys

sys.path.insert(0, "/opt/cctv")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import ptz_onvif as po  # noqa: E402

BACKUP = "/opt/cctv/backup/encoder-config.xml"
NS = 'xmlns:tr2="http://www.onvif.org/ver20/media/wsdl"'
o = po.Onvif()
URL = f"http://{o.ip}/onvif/Media2"


def configs():
    x = o.soap(URL, f"<tr2:GetVideoEncoderConfigurations {NS}/>")
    return re.findall(r"<tr2:Configurations[^>]*>.*?</tr2:Configurations>", x, re.S)


def summary(blk):
    g = lambda t: (re.search(rf"<tt:{t}>([^<]+)", blk) or [None, "?"])[1]
    prof = re.search(r'Profile="([^"]+)"', blk)
    return f"{g('Encoding')} {g('Width')}x{g('Height')} profile={prof.group(1) if prof else '-'}"


def h264_profiles():
    y = o.soap(URL, f"<tr2:GetVideoEncoderConfigurationOptions {NS}/>")
    for blk in re.findall(r"<tr2:Options[^>]*>.*?</tr2:Options>", y, re.S):
        if "<tt:Encoding>H264" in blk:
            m = re.search(r'ProfilesSupported="([^"]+)"', blk)
            return m.group(1).split() if m else []
    return []


def put(blk):
    body = blk.replace("<tr2:Configurations", "<tr2:Configuration", 1)
    body = body[: body.rfind("</tr2:Configurations>")] + "</tr2:Configuration>"
    o.soap(URL, f"<tr2:SetVideoEncoderConfiguration {NS}>{body}</tr2:SetVideoEncoderConfiguration>")


cmd = sys.argv[1] if len(sys.argv) > 1 else "show"
if cmd == "show":
    for b in configs():
        print(re.search(r'token="([^"]+)"', b).group(1), summary(b))
    print("H264 profiles offered:", h264_profiles())
elif cmd == "set":
    want = sys.argv[2]
    blks = configs()
    if not os.path.exists(BACKUP):
        os.makedirs(os.path.dirname(BACKUP), exist_ok=True)
        with open(BACKUP, "w") as fh:
            fh.write("\n<!--split-->\n".join(blks))
        print("backup ->", BACKUP)
    profs = h264_profiles()
    prof = "High" if "High" in profs else ("Main" if "Main" in profs else (profs[0] if profs else None))
    for b in blks:
        nb = re.sub(r"<tt:Encoding>[^<]+</tt:Encoding>", f"<tt:Encoding>{want}</tt:Encoding>", b)
        if want == "H264" and prof:
            nb = re.sub(r'Profile="[^"]*"', f'Profile="{prof}"', nb) if 'Profile="' in nb else \
                nb.replace("<tr2:Configurations ", f'<tr2:Configurations Profile="{prof}" ', 1)
        put(nb)
    for b in configs():
        print("now", re.search(r'token="([^"]+)"', b).group(1), summary(b))
elif cmd == "restore":
    for b in open(BACKUP).read().split("\n<!--split-->\n"):
        put(b)
    for b in configs():
        print("restored", re.search(r'token="([^"]+)"', b).group(1), summary(b))
