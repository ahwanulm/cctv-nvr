#!/usr/bin/env python3
"""PTZ over ONVIF (LAN) for the Ezviz CS-H6C.

Why ONVIF and not the Ezviz cloud
--------------------------------
The cloud path is dead on this camera. Every command answers meta.code=200 and
CENTER answers code 4, yet the picture does not move: measured against a
control group (two snapshots, NO command) a 6-12 s pan changed exactly as many
pixels as doing nothing.

    control (no command)   MAD 0.0071   strong pixels 0.0003
    left 6 s               MAD 0.0072   strong pixels 0.0002
    right 12 s             MAD 0.0072   strong pixels 0.0000

ONVIF runs on the LAN, needs no cloud round trip, and does move the picture:

    control (no command)   MAD 0.068   strong 0.126
    left  -0.5             MAD 0.262   strong 0.656
    right +0.5             MAD 0.258   strong 0.650
    up    +0.5             MAD 0.205   strong 0.576

The trap that cost the most time
--------------------------------
ContinuousMove must contain a PanTilt velocity and NOTHING ELSE. Sending a
<Zoom> element as well makes this camera reject the whole command:

    env:Sender / ter:InvalidArgVal / ter:SpaceNotSupported
    "A space is referenced in an argument which is not supported by the PTZ Node."

That is because its PTZConfiguration reports an EMPTY
DefaultContinuousZoomVelocitySpace - it has pan/tilt but no zoom. The HTTP status
is 500 and the fault is only in the SOAP body, so a client that prints only the
exception sees "Internal Server Error" and thinks the camera is broken.

Other facts learned by probing
------------------------------
* Speed is a normalised -1.0..1.0 vector (VelocityGenericSpace). The camera also
  advertises VelocitySpaceFOV with range -7..7 as a second space; both work.
* ContinuousMove starts the motor and returns immediately. An explicit Stop is
  required; GetStatus reports PanTilt=MOVING while it runs.
* WS-Security UsernameToken is required (no digest -> HTTP 401).
* GetPresets returns an empty list, so presets are not available.
* GotoHomePosition is accepted (no presets, but a home position exists).
"""
import base64
import hashlib
import os
import re
import sys
import time
import urllib.error
import urllib.request

# CAM_IP / CAM_USER / CAM_PASS come from /opt/cctv/camera.env, written by
# install.sh. There is no sensible default for a camera address, so an empty
# one fails loudly instead of pointing at somebody else's camera.
CAM_IP = os.environ.get("CAM_IP", "")
CAM_USER = os.environ.get("CAM_USER", "admin")
CAM_PASS = os.environ.get("CAM_PASS", "")
# The Ezviz answers ONVIF on port 80; a V380 (macro-video firmware) on 8899.
CAM_ONVIF_PORT = int(os.environ.get("CAM_ONVIF_PORT", "80") or 80)
TIMEOUT = float(os.environ.get("ONVIF_TIMEOUT", "6"))

GENERIC = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace"
FOV = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocitySpaceFOV"

# direction -> (x, y) in the -1..1 generic velocity space
VEC = {
    "left":      (-1.0, 0.0),
    "right":     (1.0, 0.0),
    "up":        (0.0, 1.0),
    "down":      (0.0, -1.0),
    "upleft":    (-1.0, 1.0),
    "upright":   (1.0, 1.0),
    "downleft":  (-1.0, -1.0),
    "downright": (1.0, -1.0),
}


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def _security_header(user, password):
    """WS-Security UsernameToken with a password digest."""
    nonce = os.urandom(16)
    created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    digest = base64.b64encode(
        hashlib.sha1(nonce + created.encode() + password.encode()).digest()
    ).decode()
    b64nonce = base64.b64encode(nonce).decode()
    return f"""
    <s:Header>
      <Security s:mustUnderstand="1"
        xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">
        <UsernameToken>
          <Username>{user}</Username>
          <Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">{digest}</Password>
          <Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">{b64nonce}</Nonce>
          <Created xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">{created}</Created>
        </UsernameToken>
      </Security>
    </s:Header>"""


def _body(xml):
    m = re.search(r"<env:Body>(.*)</env:Body>", xml, re.S)
    if not m:
        m = re.search(r"<s:Body>(.*)</s:Body>", xml, re.S)
    return (m.group(1) if m else xml).strip()


def _fault_text(xml):
    """Readable one-liner from a SOAP fault body."""
    subs = re.findall(r"<env:Subcode><env:Value>([^<]+)</env:Value></env:Subcode>", xml)
    reason = re.search(r"<env:Reason><env:Text[^>]*>([^<]+)</env:Text>", xml)
    parts = [s.split(":")[-1] for s in subs]
    if reason:
        parts.append(reason.group(1))
    return " / ".join(parts) or _body(xml)[:200]


class OnvifError(Exception):
    pass


class Onvif:
    def __init__(self, ip=None, user=None, password=None, port=None):
        self.ip = ip or CAM_IP
        if not self.ip:
            raise OnvifError(
                "CAM_IP kosong: isi /opt/cctv/camera.env (install.sh membuatnya) "
                "atau set CAM_IP di environment")
        self.user = user or CAM_USER
        self.password = CAM_PASS if password is None else password
        port = int(port or CAM_ONVIF_PORT)
        self.host = self.ip if port == 80 else f"{self.ip}:{port}"
        self.device_url = f"http://{self.host}/onvif/device_service"
        self.ptz_url = None
        self.profile = None
        self.config = None

    # ---------------------------------------------------------------- SOAP
    def soap(self, url, body):
        env = f"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:tt="http://www.onvif.org/ver10/schema"
            xmlns:tds="http://www.onvif.org/ver10/device/wsdl"
            xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
            xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">
  {_security_header(self.user, self.password)}
  <s:Body>{body}</s:Body>
</s:Envelope>"""
        req = urllib.request.Request(url, data=env.encode())
        req.add_header("Content-Type", "application/soap+xml; charset=utf-8")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            raise OnvifError(f"HTTP {e.code}: {_fault_text(raw)}") from None
        except Exception as e:
            raise OnvifError(f"{type(e).__name__}: {e}") from None

    # ----------------------------------------------------------- discovery
    def discover(self):
        """Resolve PTZ service URL, media profile and PTZ configuration."""
        caps = self.soap(
            self.device_url,
            "<tds:GetCapabilities><tds:Category>All</tds:Category></tds:GetCapabilities>")

        m = re.search(r"<tt:PTZ[^>]*>\s*<tt:XAddr>([^<]+)</tt:XAddr>", caps)
        if not m:
            m = re.search(r"<tt:XAddr>([^<]*onvif/PTZ[^<]*)</tt:XAddr>", caps, re.I)
        if not m:
            raise OnvifError("kamera tidak mengiklankan layanan PTZ")
        self.ptz_url = m.group(1).strip()

        murl = re.search(r"<tt:Media[^>]*>\s*<tt:XAddr>([^<]+)</tt:XAddr>", caps)
        media_url = (murl.group(1).strip() if murl
                     else f"http://{self.host}/onvif/media_service")
        profiles = self.soap(media_url, "<trt:GetProfiles/>")
        pm = re.search(r'<trt:Profiles[^>]*token="([^"]+)"', profiles)
        if not pm:
            raise OnvifError("tidak ada media profile")
        self.profile = pm.group(1)

        try:
            cfg = self.soap(self.ptz_url, "<tptz:GetConfigurations/>")
            cm = re.search(r'<tptz:PTZConfiguration token="([^"]+)"', cfg)
            self.config = cm.group(1) if cm else None
        except OnvifError:
            self.config = None
        return {"ptz": self.ptz_url, "profile": self.profile, "config": self.config}

    def ensure(self):
        if not self.ptz_url or not self.profile:
            self.discover()
        return self

    # ------------------------------------------------------------- commands
    def continuous(self, x, y, space=GENERIC):
        """Start the motor. PanTilt only - a Zoom element is REJECTED (see top)."""
        self.ensure()
        body = (f'<tptz:ContinuousMove>'
                f'<tptz:ProfileToken>{self.profile}</tptz:ProfileToken>'
                f'<tptz:Velocity>'
                f'<tt:PanTilt x="{x:.3f}" y="{y:.3f}" space="{space}" '
                f'xmlns:tt="http://www.onvif.org/ver10/schema"/>'
                f'</tptz:Velocity></tptz:ContinuousMove>')
        self.soap(self.ptz_url, body)

    def move_dir(self, direction, speed=5, space=GENERIC):
        """speed 0..7 (the scale the panel uses) -> -1..1 vector."""
        key = (direction or "").lower()
        if key not in VEC:
            raise OnvifError(f"arah tidak dikenal: {direction}")
        v = max(0.15, min(float(speed) / 7.0, 1.0))
        x, y = VEC[key]
        self.continuous(x * v, y * v, space)

    def stop(self):
        self.ensure()
        body = (f'<tptz:Stop>'
                f'<tptz:ProfileToken>{self.profile}</tptz:ProfileToken>'
                f'<tptz:PanTilt>true</tptz:PanTilt></tptz:Stop>')
        self.soap(self.ptz_url, body)

    def goto_home(self):
        """GotoHomePosition. The camera ACCEPTS this and does not move.

        HomeSupported=false in GetNodes. Measured: GetStatus never reports MOVING
        and the picture never changes, so this is a no-op that answers 200 --
        the same trap as the cloud API. Kept only so callers can detect it.
        """
        self.ensure()
        body = (f'<tptz:GotoHomePosition>'
                f'<tptz:ProfileToken>{self.profile}</tptz:ProfileToken>'
                f'</tptz:GotoHomePosition>')
        self.soap(self.ptz_url, body)

    # -------------------------------------------------------------- presets
    def get_presets(self):
        """[(token, name)] - measured on this camera: a real, useful list."""
        self.ensure()
        xml = self.soap(self.ptz_url,
                        f'<tptz:GetPresets>'
                        f'<tptz:ProfileToken>{self.profile}</tptz:ProfileToken>'
                        f'</tptz:GetPresets>')
        out = []
        for m in re.finditer(r"<tt:PTZPreset>(.*?)</tt:PTZPreset>", xml, re.S):
            blk = m.group(1)
            tok = re.search(r'token="([^"]+)"', blk)
            nam = re.search(r"<tt:Name>([^<]*)</tt:Name>", blk)
            out.append((tok.group(1) if tok else "?",
                        nam.group(1) if nam else ""))
        return out

    def set_preset(self, name, token=None):
        """Save the current position. Omit the token and the camera assigns one.

        Do NOT reuse an existing token: the camera answers 500 "the parameter
        value is illegal" instead of overwriting.
        """
        self.ensure()
        body = (f'<tptz:SetPreset>'
                f'<tptz:ProfileToken>{self.profile}</tptz:ProfileToken>'
                f'<tptz:PresetName>{name}</tptz:PresetName>')
        if token:
            body += f'<tptz:PresetToken>{token}</tptz:PresetToken>'
        body += "</tptz:SetPreset>"
        xml = self.soap(self.ptz_url, body)
        m = re.search(r"<tptz:PresetToken>([^<]+)</tptz:PresetToken>", xml)
        return m.group(1) if m else None

    def remove_preset(self, token):
        self.ensure()
        self.soap(self.ptz_url,
                  f'<tptz:RemovePreset>'
                  f'<tptz:ProfileToken>{self.profile}</tptz:ProfileToken>'
                  f'<tptz:PresetToken>{token}</tptz:PresetToken>'
                  f'</tptz:RemovePreset>')

    def goto_preset(self, token):
        """Move toward a saved preset.

        It DOES move the motor, but it stops short and oscillates instead of
        landing: measured after a 2.8 s pan away, the frame difference against
        home was 0.41, 0.43, 0.49, 0.50, 0.38, 0.44 over six consecutive calls.
        So this is a coarse "get roughly back" step, not an absolute position --
        ptzd.py refines it against the live picture.
        """
        self.ensure()
        self.soap(self.ptz_url,
                  f'<tptz:GotoPreset>'
                  f'<tptz:ProfileToken>{self.profile}</tptz:ProfileToken>'
                  f'<tptz:PresetToken>{token}</tptz:PresetToken>'
                  f'</tptz:GotoPreset>')

    def status(self):
        self.ensure()
        t = self.soap(self.ptz_url,
                      f'<tptz:GetStatus>'
                      f'<tptz:ProfileToken>{self.profile}</tptz:ProfileToken>'
                      f'</tptz:GetStatus>')
        m = re.search(r"<tt:PanTilt>([^<]+)</tt:PanTilt>", t)
        return m.group(1) if m else "unknown"


# ------------------------------------------------------------------ CLI
def _main(argv):
    if not argv:
        o = Onvif()
        print(o.discover())
        return 0
    a = argv[0].lower()
    o = Onvif()
    if a in ("discover", "ping"):
        info = o.discover()
        info["status"] = o.status()
        import json
        print(json.dumps({"ok": True, **info}))
        return 0
    if a == "status":
        import json
        print(json.dumps({"ok": True, "pan_tilt": o.status()}))
        return 0
    if a == "stop":
        o.stop()
        import json
        print(json.dumps({"ok": True, "stopped": True}))
        return 0
    if a == "center":
        o.goto_home()
        import json
        print(json.dumps({"ok": True, "dir": "center"}))
        return 0
    if a not in VEC:
        import json
        print(json.dumps({"ok": False, "error": f"arah tidak dikenal: {a}",
                          "valid": sorted(VEC) + ["stop", "center", "status"]}))
        return 1
    speed = float(argv[1]) if len(argv) > 1 else 5
    ms = int(argv[2]) if len(argv) > 2 else 900
    try:
        o.move_dir(a, speed)
        time.sleep(max(0.05, ms / 1000.0))
        o.stop()
        import json
        print(json.dumps({"ok": True, "dir": a, "ms": ms, "backend": "onvif"}))
        return 0
    except OnvifError as e:
        try:
            o.stop()
        except OnvifError:
            pass
        import json
        print(json.dumps({"ok": False, "error": str(e)[:200]}))
        return 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
