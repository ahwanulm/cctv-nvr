#!/usr/bin/env bash
# Deploy code changes to the running STB and verify nothing regressed.
#
#   ./scripts/deploy.sh            # uses the host from .env (DEPLOY_HOST)
#   DEPLOY_HOST=root@1.2.3.4 ./scripts/deploy.sh
#
# Code, systemd units and the nginx vhost are copied; secrets on the box
# (web.env, camera.env, go2rtc.yaml, htpasswd) are left alone.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="${DEST:-/opt/cctv}"

if [[ -f "$REPO_DIR/.env" ]]; then
  # shellcheck disable=SC1091
  set -a; . "$REPO_DIR/.env"; set +a
fi
HOST="${DEPLOY_HOST:-${STB_HOST:-}}"
[[ -n "$HOST" ]] || { echo "set DEPLOY_HOST=root@<stb-ip> in .env" >&2; exit 1; }

# accept-new trusts a box the first time and refuses if its key ever changes,
# instead of `no`, which would hand root to anyone who answers on that IP.
SSH_OPTS=(-o StrictHostKeyChecking=accept-new)

log() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }

log "syntax check"
for f in "$REPO_DIR"/app/*.py; do
  python3 -m py_compile "$f"
done

log "backing up current web.py and panel.html on $HOST"
ssh "${SSH_OPTS[@]}" "$HOST" \
  "ts=\$(date +%Y%m%d-%H%M%S); mkdir -p $DEST/backup;
   cp -a $DEST/web.py $DEST/backup/web.py.\$ts 2>/dev/null || true;
   cp -a $DEST/panel.html $DEST/backup/panel.html.\$ts 2>/dev/null || true"

log "copying files"
scp "${SSH_OPTS[@]}" "$REPO_DIR"/app/*.py "$REPO_DIR"/app/*.sh \
    "$REPO_DIR"/app/panel.html "$REPO_DIR"/app/lab3d.html "$REPO_DIR"/app/sw.js "$REPO_DIR"/app/manifest.webmanifest \
    "$REPO_DIR"/app/icon-*.png "$HOST:$DEST/" >/dev/null
scp -r "${SSH_OPTS[@]}" "$REPO_DIR"/app/three "$HOST:$DEST/" >/dev/null   # three.js for /lab3d

if [[ -n "${HDD_MOUNT:-}" ]]; then
  log "writing $DEST/cctv.env (HDD_MOUNT=$HDD_MOUNT)"
  printf 'HDD_MOUNT=%s\n' "$HDD_MOUNT" | ssh "${SSH_OPTS[@]}" "$HOST" "cat > $DEST/cctv.env"
fi

log "installing systemd units"
tmp=$(ssh "${SSH_OPTS[@]}" "$HOST" "mktemp -d")
scp "${SSH_OPTS[@]}" "$REPO_DIR"/systemd/*.service "$HOST:$tmp/" >/dev/null
ssh "${SSH_OPTS[@]}" "$HOST" \
  "install -m 0644 $tmp/*.service /etc/systemd/system/ && rm -rf $tmp && systemctl daemon-reload"

if [[ -n "${PUBLIC_HOST:-}" ]]; then
  log "updating nginx vhost for $PUBLIC_HOST"
  sed "s|cctv.example.com|$PUBLIC_HOST|" "$REPO_DIR/conf/nginx-cctv.conf" |
    ssh "${SSH_OPTS[@]}" "$HOST" \
      "f=/etc/nginx/sites-available/$PUBLIC_HOST.conf;
       # an older install named it without .conf: update that one, the enabled one
       [ -e /etc/nginx/sites-available/$PUBLIC_HOST ] && f=/etc/nginx/sites-available/$PUBLIC_HOST;
       cp -a \$f \$f.bak 2>/dev/null || true;
       cat > \$f && if nginx -t 2>/dev/null; then systemctl reload nginx;
       else echo '  nginx -t FAILED, restoring the old vhost' >&2; cp -a \$f.bak \$f; fi"
fi

# Lab 3D on its own hostname (conf/nginx-lab3d.conf), e.g. LAB_HOST=simulasi.example.com.
# The hostname also needs an ingress rule in cloudflared (see README, "Lab 3D").
if [[ -n "${LAB_HOST:-}" ]]; then
  log "updating nginx vhost for $LAB_HOST (Lab 3D)"
  sed "s|simulasi.example.com|$LAB_HOST|" "$REPO_DIR/conf/nginx-lab3d.conf" |
    ssh "${SSH_OPTS[@]}" "$HOST" \
      "f=/etc/nginx/sites-available/$LAB_HOST.conf; l=/etc/nginx/sites-enabled/$LAB_HOST.conf;
       had=0; [ -e \$f ] && had=1 && cp -a \$f \$f.bak;
       cat > \$f && ln -sf \$f \$l;
       if nginx -t 2>/dev/null; then systemctl reload nginx;
       else echo '  nginx -t FAILED, restoring' >&2;
         if [ \$had = 1 ]; then cp -a \$f.bak \$f; else rm -f \$f \$l; fi; fi"
fi

log "restarting"
# cctv-motion@<id> / cctv-ptzd@<id> are the extra cameras (app/cams.py); the
# globs restart only instances that are loaded, i.e. cameras actually set up.
ssh "${SSH_OPTS[@]}" "$HOST" \
  "systemctl restart cctv-web cctv-recorder cctv-motion cctv-ptzd 'cctv-motion@*' 'cctv-ptzd@*' 'cctv-warm@*'; sleep 3;
   extra=\$(systemctl list-units --plain --no-legend 'cctv-motion@*' 'cctv-ptzd@*' 'cctv-warm@*' | awk '{print \$1}');
   for s in go2rtc cctv-web cctv-recorder cctv-motion cctv-ptzd \$extra nginx; do
     printf '  %-24s %s\n' \$s \$(systemctl is-active \$s);
   done"

log "deployed"
