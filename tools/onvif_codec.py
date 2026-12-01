"""Switch the camera's two encoders between H.265 and H.264 over ONVIF Media2.

Run on the box (it reads CAM_IP/CAM_USER/CAM_PASS from the environment):

    set -a; . /opt/cctv/camera.env; set +a
    python3 onvif_codec.py show            # current settings + H264 profiles offered
    python3 onvif_codec.py set H264        # back up current XML, then switch
    python3 onvif_codec.py restore         # put the backed-up XML back
    python3 onvif_codec.py gop 2           # keyframe every 2 s on both encoders
    python3 onvif_codec.py tune VideoEncoderToken_1 quality=5 fps=20   # one encoder
    python3 onvif_codec.py tune VideoEncoderToken_1 cbr=1 bitrate=1536 # constant bitrate
    python3 onvif_codec.py imaging sharpness=60 nr=0.5                 # sensor picture
    python3 onvif_codec.py restore /opt/cctv/backup/encoder-config-<ts>.xml

``set`` changes only Encoding (and the H.264 profile); size, rate, bitrate and
GOP are kept exactly as the camera had them.

``gop`` changes only GovLength, to <seconds> x the encoder's frame rate, after
saving the current XML to a timestamped backup. Why: a browser can start a
live picture only at a keyframe, and at the camera's default (one every 4 s,
measured) switching to this camera in the panel waited 2 s on average and up
to 4 s for the first picture. More keyframes cost bitrate at the same quality.
"""
import os
import re
import sys
import time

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
    gov = re.search(r'GovLength="(\d+)"', blk) or re.search(r"<tt:GovLength>(\d+)", blk)
    fps = re.search(r'FrameRateLimit="([\d.]+)"', blk) or re.search(r"<tt:FrameRateLimit>([\d.]+)", blk)
    br = re.search(r'BitrateLimit="(\d+)"', blk) or re.search(r"<tt:BitrateLimit>(\d+)", blk)
    return (f"{g('Encoding')} {g('Width')}x{g('Height')} profile={prof.group(1) if prof else '-'} "
            f"fps={fps.group(1) if fps else '?'} gop={gov.group(1) if gov else '?'} "
            f"bitrate={br.group(1) if br else '?'}")


def gov_ranges():
    """[(min, max)] per encoder option set, as the camera advertises them."""
    y = o.soap(URL, f"<tr2:GetVideoEncoderConfigurationOptions {NS}/>")
    out = []
    for blk in re.findall(r"<tr2:Options[^>]*>.*?</tr2:Options>", y, re.S):
        m = re.search(r'GovLengthRange="([^"]+)"', blk) or re.search(r"<tt:GovLengthRange>([^<]+)", blk)
        enc = re.search(r"<tt:Encoding>([^<]+)", blk)
        out.append((enc.group(1) if enc else "?", m.group(1) if m else "?"))
    return out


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
    print("GovLength ranges:", gov_ranges())
elif cmd == "gop":
    secs = float(sys.argv[2])
    blks = configs()
    path = time.strftime("/opt/cctv/backup/encoder-config-%Y%m%d-%H%M%S.xml")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write("\n<!--split-->\n".join(blks))
    print("backup ->", path)
    for b in blks:
        fps = re.search(r'FrameRateLimit="([\d.]+)"', b) or re.search(r"<tt:FrameRateLimit>([\d.]+)", b)
        if not fps:
            print("skip (no frame rate):", summary(b))
            continue
        gov = max(1, int(round(float(fps.group(1)) * secs)))
        if 'GovLength="' in b:
            nb = re.sub(r'GovLength="\d+"', f'GovLength="{gov}"', b)
        else:
            nb = re.sub(r"<tt:GovLength>\d+</tt:GovLength>", f"<tt:GovLength>{gov}</tt:GovLength>", b)
        put(nb)
    for b in configs():
        print("now", re.search(r'token="([^"]+)"', b).group(1), summary(b))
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
elif cmd == "tune":
    # tune <token> [quality=N] [fps=N] [bitrate=KBPS] [gop_s=SECONDS]
    # Only the given values change. A new fps keeps the keyframe interval in
    # SECONDS (GovLength scaled), so a live view still starts as soon.
    tok = sys.argv[2]
    kv = dict(a.split("=", 1) for a in sys.argv[3:])
    blks = configs()
    path = time.strftime("/opt/cctv/backup/encoder-config-%Y%m%d-%H%M%S.xml")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write("\n<!--split-->\n".join(blks))
    print("backup ->", path)
    for b in blks:
        if f'token="{tok}"' not in b:
            continue
        nb = b

        def setel(tag, val):
            global nb
            if f"<tt:{tag}>" not in nb:
                raise SystemExit(f"{tag} tidak ada di konfigurasi {tok}")
            nb = re.sub(rf"<tt:{tag}>[^<]*</tt:{tag}>", f"<tt:{tag}>{val}</tt:{tag}>", nb)

        old_fps = float(re.search(r"<tt:FrameRateLimit>([\d.]+)", b).group(1))
        old_gov = int(re.search(r'GovLength="(\d+)"', b).group(1))
        if "quality" in kv:
            setel("Quality", kv["quality"])
        if "bitrate" in kv:
            setel("BitrateLimit", int(kv["bitrate"]))
        if "cbr" in kv:
            cbr = "true" if kv["cbr"] in ("1", "true", "on") else "false"
            nb = re.sub(r'ConstantBitRate="[^"]*"', f'ConstantBitRate="{cbr}"', nb)
        fps =float(kv.get("fps", old_fps))
        if "fps" in kv:
            setel("FrameRateLimit", int(fps))
        secs = float(kv.get("gop_s", old_gov / old_fps))
        nb = re.sub(r'GovLength="\d+"', f'GovLength="{max(1, int(round(fps * secs)))}"', nb)
        put(nb)
        break
    else:
        raise SystemExit(f"tidak ada encoder {tok}")
    for b in configs():
        print("now", re.search(r'token="([^"]+)"', b).group(1), summary(b),
              "quality=" + (re.search(r"<tt:Quality>([\d.]+)", b) or [None, "?"])[1],
              "cbr=" + (re.search(r'ConstantBitRate="([^"]+)"', b) or [None, "?"])[1])
elif cmd == "imaging":
    # imaging [sharpness=0..100] [nr=0..1]   (no values: just print)
    # The sensor's picture before the encoder. Sharpness and noise reduction
    # are shared by both streams (one VideoSource).
    IMG = f"http://{o.ip}/onvif/Imaging"
    NI = 'xmlns:timg="http://www.onvif.org/ver20/imaging/wsdl"'
    SRC = "VideoSource_1"
    kv = dict(a.split("=", 1) for a in sys.argv[2:])
    cur = o.soap(IMG, f"<timg:GetImagingSettings {NI}><timg:VideoSourceToken>{SRC}"
                      f"</timg:VideoSourceToken></timg:GetImagingSettings>")
    st = re.search(r"<timg:ImagingSettings>(.*?)</timg:ImagingSettings>", cur, re.S).group(1)
    if kv:
        path = time.strftime("/opt/cctv/backup/imaging-%Y%m%d-%H%M%S.xml")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(st)
        print("backup ->", path)
        if "sharpness" in kv:
            st = re.sub(r"<tt:Sharpness>[^<]*", f"<tt:Sharpness>{int(kv['sharpness'])}", st)
        if "nr" in kv:
            st = re.sub(r"(<tt:NoiseReduction>\s*<tt:Level>)[^<]*", rf"\g<1>{float(kv['nr']):f}", st)
        o.soap(IMG, f"<timg:SetImagingSettings {NI}><timg:VideoSourceToken>{SRC}</timg:VideoSourceToken>"
                    f"<timg:ImagingSettings>{st}</timg:ImagingSettings>"
                    f"<timg:ForcePersistence>true</timg:ForcePersistence></timg:SetImagingSettings>")
        cur = o.soap(IMG, f"<timg:GetImagingSettings {NI}><timg:VideoSourceToken>{SRC}"
                          f"</timg:VideoSourceToken></timg:GetImagingSettings>")
    sh = re.search(r"<tt:Sharpness>([^<]+)", cur)
    nr = re.search(r"<tt:NoiseReduction>\s*<tt:Level>([^<]+)", cur)
    print("sharpness=" + (sh.group(1) if sh else "?"), "nr=" + (nr.group(1) if nr else "?"))
elif cmd == "restore":
    src = sys.argv[2] if len(sys.argv) > 2 else BACKUP
    for b in open(src).read().split("\n<!--split-->\n"):
        put(b)
    for b in configs():
        print("restored", re.search(r'token="([^"]+)"', b).group(1), summary(b))
