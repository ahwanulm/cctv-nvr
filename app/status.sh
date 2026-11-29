#!/bin/bash
# CCTV NVR status & health check.
#
# Credentials come from /opt/cctv/web.env so this script carries no secrets.
set -u

ENVF=/opt/cctv/web.env
USER=$(sed -n 's/^CCTV_USER=//p' "$ENVF" 2>/dev/null | tr -d '"'"'"' ' | head -1)
PASS=$(sed -n 's/^CCTV_PASS=//p' "$ENVF" 2>/dev/null | tr -d '"'"'"' ' | head -1)
USER=${USER:-admin}
[ -f /opt/cctv/cctv.env ] && . /opt/cctv/cctv.env
HDD=${HDD_MOUNT:-/mnt/hdd}

echo "===== SERVICES ====="
for s in go2rtc cctv-recorder cctv-web cctv-motion cctv-ptzd nginx cloudflared; do
    printf "%-16s %s\n" "$s" "$(systemctl is-active $s 2>/dev/null) / $(systemctl is-enabled $s 2>/dev/null)"
done

echo
echo "===== PORTS ====="
ss -ltnp 2>/dev/null | grep -E ":(1984|8554|8555|8090|80|443) " | awk '{print $4, $6}'

echo
echo "===== API ====="
curl -s -u "$USER:$PASS" --max-time 10 http://127.0.0.1:8090/api/status
echo

echo "===== STORAGE ====="
df -h "$HDD" | tail -1
echo "segments today: $(find "$HDD"/cctv/rec/"$(date +%F)" -name '*.mp4' 2>/dev/null | wc -l)"
echo "total recordings: $(find "$HDD"/cctv/rec -name '*.mp4' 2>/dev/null | wc -l)"
du -sh "$HDD"/cctv 2>/dev/null

echo
echo "===== RECORDER ====="
journalctl -u cctv-recorder -n 3 --no-pager 2>/dev/null | tail -3

echo
echo "===== MOTION ====="
tail -3 "$HDD"/cctv/motion/events.jsonl 2>/dev/null || echo "no events"

echo
echo "===== PTZ ====="
python3 /opt/cctv/ptz.py status 2>&1 | head -3
