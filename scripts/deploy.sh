#!/usr/bin/env bash
# Deploy code changes to the running STB and verify nothing regressed.
#
#   ./scripts/deploy.sh            # uses the host from .env (DEPLOY_HOST)
#   DEPLOY_HOST=root@1.2.3.4 ./scripts/deploy.sh
#
# Only code is copied; secrets on the box are left alone.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="${DEST:-/opt/cctv}"

if [[ -f "$REPO_DIR/.env" ]]; then
  # shellcheck disable=SC1091
  set -a; . "$REPO_DIR/.env"; set +a
fi
HOST="${DEPLOY_HOST:-${STB_HOST:-}}"
[[ -n "$HOST" ]] || { echo "set DEPLOY_HOST=root@<stb-ip> in .env" >&2; exit 1; }

log() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }

log "syntax check"
for f in "$REPO_DIR"/app/*.py; do
  python3 -m py_compile "$f"
done

log "backing up current web.py on $HOST"
ssh -o StrictHostKeyChecking=no "$HOST" \
  "cp -a $DEST/web.py $DEST/backup/web.py.\$(date +%Y%m%d-%H%M%S) 2>/dev/null || true"

log "copying files"
scp -o StrictHostKeyChecking=no "$REPO_DIR"/app/*.py "$REPO_DIR"/app/*.sh \
    "$REPO_DIR"/app/panel.html "$HOST:$DEST/" >/dev/null

log "installing systemd units"
scp -o StrictHostKeyChecking=no "$REPO_DIR"/systemd/*.service "$HOST:/tmp/" >/dev/null
ssh -o StrictHostKeyChecking=no "$HOST" \
  "install -m 0644 /tmp/*.service /etc/systemd/system/ && systemctl daemon-reload"

log "restarting"
ssh -o StrictHostKeyChecking=no "$HOST" \
  "systemctl restart cctv-web cctv-recorder cctv-motion cctv-ptzd; sleep 3;
   for s in go2rtc cctv-web cctv-recorder cctv-motion cctv-ptzd nginx; do
     printf '  %-14s %s\n' \$s \$(systemctl is-active \$s);
   done"

log "deployed"
