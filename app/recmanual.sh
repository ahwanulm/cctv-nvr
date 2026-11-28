#!/bin/sh
# Manual record on/off toggle for cctv-web
set -e
MODE="$1"
MARK="/opt/cctv/manual-record"
case "$MODE" in
  on)
    touch "$MARK"
    systemctl restart cctv-recorder
    echo "manual record ON"
    ;;
  off)
    rm -f "$MARK"
    systemctl restart cctv-recorder
    echo "manual record OFF (scheduled recording)"
    ;;
  *)
    echo "usage: $0 on|off" >&2
    exit 2
    ;;
esac
