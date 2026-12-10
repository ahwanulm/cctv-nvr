#!/usr/bin/env bash
# Install the CCTV stack onto an Armbian/Ubuntu box (the STB).
#
# Run from the repo root, as root:
#   cp .env.example .env && $EDITOR .env && sudo ./install.sh
#
# It is idempotent: re-running redeploys the code and restarts the services.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="${DEST:-/opt/cctv}"

log() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "must run as root"

# ---------------------------------------------------------------- .env ------
[[ -f "$REPO_DIR/.env" ]] || die "missing $REPO_DIR/.env (copy .env.example)"
# shellcheck disable=SC1091
set -a; . "$REPO_DIR/.env"; set +a

for v in CAM_IP CAM_USER CAM_PASS CCTV_USER CCTV_PASS HDD_MOUNT PUBLIC_HOST; do
  [[ -n "${!v:-}" ]] || die "$v is empty in .env"
done

# ------------------------------------------------------- dependencies ------
log "installing dependencies"
if command -v apt-get >/dev/null; then
  apt-get update -qq
  apt-get install -y --no-install-recommends \
    ffmpeg python3 nginx apache2-utils curl
fi
command -v ffmpeg  >/dev/null || die "ffmpeg not installed"
command -v python3 >/dev/null || die "python3 not installed"

# ------------------------------------------- person detection (optional) ----
# YOLOX-nano on each motion photo (app/person.py). numpy speeds the motion
# detector up too. Skip with PERSON=0; motion detection works without it.
if [[ "${PERSON:-1}" == "1" ]]; then
  log "person detection: numpy + onnxruntime + yolox_nano.onnx"
  pip3 install --break-system-packages --no-cache-dir -q numpy >/dev/null 2>&1 || true
  # --no-deps: onnxruntime's optional extras (sympy, coloredlogs, ...) are not
  # needed for inference and would cost space on a small root fs
  pip3 install --break-system-packages --no-cache-dir -q --no-deps onnxruntime \
    >/dev/null 2>&1 || log "  onnxruntime not installed; person detection stays off"
  mkdir -p "$DEST/models"
  model="$DEST/models/yolox_nano.onnx"
  sum=c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d
  if ! echo "$sum  $model" | sha256sum -c --quiet 2>/dev/null; then
    curl -fsSL -o "$model.part" \
      https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_nano.onnx \
      && echo "$sum  $model.part" | sha256sum -c --quiet \
      && mv "$model.part" "$model" \
      || { rm -f "$model.part"; log "  model download/checksum failed; person detection stays off"; }
  fi
fi

# ------------------------------------------------------------ go2rtc -------
if [[ ! -x "$DEST/go2rtc" ]]; then
  log "go2rtc binary not found at $DEST/go2rtc"
  arch="$(uname -m)"
  case "$arch" in
    aarch64|arm64) gz="go2rtc_linux_arm64" ;;
    armv7l|armv6l) gz="go2rtc_linux_arm"   ;;
    x86_64)        gz="go2rtc_linux_amd64" ;;
    *) die "unsupported arch $arch" ;;
  esac
  mkdir -p "$DEST"
  log "downloading $gz"
  curl -fsSL "https://github.com/AlexxIT/go2rtc/releases/latest/download/$gz" \
    -o "$DEST/go2rtc" || die "go2rtc download failed; place the binary manually"
  chmod +x "$DEST/go2rtc"
fi

# --------------------------------------------------------------- code ------
log "installing application files into $DEST"
mkdir -p "$DEST/backup"
for f in "$REPO_DIR"/app/*; do
  [[ -f "$f" ]] || continue
  case "$f" in
    *.py|*.sh) install -m 0755 "$f" "$DEST/$(basename "$f")" ;;
    *)         install -m 0644 "$f" "$DEST/$(basename "$f")" ;;   # panel.html, lab3d.html
  esac
done
# three.js for the Lab 3D page (/lab3d), kept local so it works without internet
rm -rf "$DEST/three" && cp -r "$REPO_DIR/app/three" "$DEST/three" && chmod -R a+rX "$DEST/three"
mkdir -p "$DEST/static"

# ----------------------------------------------------------- secrets -------
umask 077
cat > "$DEST/web.env" <<ENV
CCTV_USER=$CCTV_USER
CCTV_PASS=$CCTV_PASS
ENV

cat > "$DEST/ezviz.env" <<ENV
EZVIZ_USER=${EZVIZ_USER:-}
EZVIZ_PASS=${EZVIZ_PASS:-}
EZVIZ_SN=${EZVIZ_SN:-}
ENV

# PTZ runs over ONVIF on the LAN and needs the camera credentials too.
# Kept in its own file so the service unit never carries a password.
cat > "$DEST/camera.env" <<ENV
CAM_IP=$CAM_IP
CAM_USER=$CAM_USER
CAM_PASS=$CAM_PASS
ENV

# Optional motion notifications (motion.py does nothing without both values).
cat > "$DEST/notify.env" <<ENV
TELEGRAM_BOT_TOKEN=${TELEGRAM_BOT_TOKEN:-}
TELEGRAM_CHAT_ID=${TELEGRAM_CHAT_ID:-}
NOTIFY_GAP=${NOTIFY_GAP:-120}
ENV

# Non-secret settings every service needs. Without this, HDD_MOUNT from .env
# never reached recorder/motion/web/ptzd and they all silently used /mnt/hdd.
umask 022
cat > "$DEST/cctv.env" <<ENV
HDD_MOUNT=$HDD_MOUNT
ENV
umask 077

# ------------------------------------------------------- go2rtc config ------
log "rendering go2rtc.yaml"
# The password goes into an RTSP URL, so it is percent-encoded (an @ or : in
# it would otherwise end the userinfo), then escaped for sed's replacement
# side (| and & are special there).
urlenc() { python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"; }
sedrep() { printf '%s' "$1" | sed -e 's/[|&\\]/\\&/g'; }
sed -e "s|CAM_USER|$(sedrep "$(urlenc "$CAM_USER")")|g" \
    -e "s|CAM_PASS|$(sedrep "$(urlenc "$CAM_PASS")")|g" \
    -e "s|CAM_IP|$(sedrep "$CAM_IP")|g" \
    "$REPO_DIR/conf/go2rtc.yaml" > "$DEST/go2rtc.yaml"
chmod 600 "$DEST/go2rtc.yaml"

# ---------------------------------------------------------- nginx ----------
log "configuring nginx for $PUBLIC_HOST"
install -d /etc/nginx/sites-available /etc/nginx/sites-enabled
# -i reads the password from stdin, so it never shows up in `ps`.
printf '%s\n' "$CCTV_PASS" | htpasswd -ic /etc/nginx/cctv.htpasswd "$CCTV_USER" >/dev/null 2>&1
chmod 640 /etc/nginx/cctv.htpasswd
chgrp www-data /etc/nginx/cctv.htpasswd 2>/dev/null || true

sed "s|cctv.example.com|$PUBLIC_HOST|" \
  "$REPO_DIR/conf/nginx-cctv.conf" > "/etc/nginx/sites-available/$PUBLIC_HOST.conf"
ln -sf "/etc/nginx/sites-available/$PUBLIC_HOST.conf" \
       "/etc/nginx/sites-enabled/$PUBLIC_HOST.conf"
nginx -t
systemctl reload nginx

# --------------------------------------------------------- systemd ---------
log "installing systemd units"
for u in "$REPO_DIR"/systemd/*.service; do
  install -m 0644 "$u" "/etc/systemd/system/$(basename "$u")"
done
systemctl daemon-reload

log "enabling services"
# cctv-hls stays disabled: web.py starts it on demand. See systemd/cctv-hls.service
for s in go2rtc cctv-web cctv-recorder cctv-motion cctv-ptzd; do
  systemctl enable "$s" >/dev/null 2>&1 || true
  systemctl restart "$s"
done
systemctl disable --now cctv-hls >/dev/null 2>&1 || true
# HD live (the panel's default) otherwise starts from nothing for every first
# viewer: 4+ s of black. See systemd/cctv-warm@.service
systemctl enable --now cctv-warm@h6c_hd >/dev/null 2>&1 || true
# the SD stream too: nobody else holds it, and a cold start through the tunnel
# took 5 s -- long enough for phones to give up and retry from cold again
systemctl enable --now cctv-warm@h6c_mse >/dev/null 2>&1 || true

# ------------------------------------------------------------- check -------
sleep 3
log "service status"
for s in go2rtc cctv-web cctv-recorder cctv-motion cctv-ptzd nginx; do
  printf '  %-14s %s\n' "$s" "$(systemctl is-active "$s")"
done

log "camera RTSP sessions (must be exactly 2)"
ss -tn 2>/dev/null | grep -c "$CAM_IP:554" || true

log "local panel"
curl -s -o /dev/null -w '  http://127.0.0.1:8090/ -> %{http_code}\n' \
  -u "$CCTV_USER:$CCTV_PASS" http://127.0.0.1:8090/ || true

log "done. Panel: http://$PUBLIC_HOST/  (login $CCTV_USER)"
