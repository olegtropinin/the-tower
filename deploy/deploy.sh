#!/usr/bin/env bash
# Ship The Tower to ct112 (via the Proxmox host) and prove it answers.
# Usage: deploy/deploy.sh            (run `make check` first; this script refuses otherwise)
set -euo pipefail
cd "$(dirname "$0")/.."

# Where it goes lives outside the repo: deploy/target.env (gitignored) or the environment.
#   PVE=root@<proxmox-host>  CT=<container id>  KEY=<ssh key>  URL=<public url>
[ -f deploy/target.env ] && . deploy/target.env
: "${PVE:?set PVE in deploy/target.env}" "${CT:?set CT in deploy/target.env}"
KEY=${KEY:-$HOME/.ssh/id_ed25519}
URL=${URL:-https://hanoi.keepanchored.com}
TGZ=$(mktemp -t hanoi.XXXXXX).tgz
SSH=(ssh -o BatchMode=yes -i "$KEY" "$PVE")

make check >/dev/null || { echo "make check failed: not deploying" >&2; exit 1; }

COPYFILE_DISABLE=1 tar --no-xattrs -czf "$TGZ" server.py tower.py geoip.py movelog.py public/ deploy/hanoi-web.service deploy/nginx-hanoi.conf
scp -q -i "$KEY" "$TGZ" "$PVE:/tmp/hanoi.tgz"
"${SSH[@]}" "pct push $CT /tmp/hanoi.tgz /tmp/hanoi.tgz && pct exec $CT -- bash -ec '
  mkdir -p /opt/hanoi/data && tar xzf /tmp/hanoi.tgz -C /opt/hanoi
  # DB-IP Lite country file (CC BY 4.0): fetch this month once; keep the last good copy on failure.
  F=/opt/hanoi/data/dbip-country-lite-$(date -u +%Y-%m).csv.gz
  if [ ! -s \$F ]; then curl -fsSL -o \$F.tmp https://download.db-ip.com/free/\$(basename \$F) && mv \$F.tmp \$F || rm -f \$F.tmp; fi
  ln -sfn \$(ls -1 /opt/hanoi/data/dbip-country-lite-*.csv.gz | tail -1) /opt/hanoi/data/dbip-country-lite.csv.gz
  install -m 644 /opt/hanoi/deploy/hanoi-web.service /etc/systemd/system/hanoi-web.service
  install -m 644 /opt/hanoi/deploy/nginx-hanoi.conf /etc/nginx/conf.d/hanoi.conf
  systemctl daemon-reload && systemctl enable -q hanoi-web && systemctl restart hanoi-web
  nginx -t -q && systemctl reload nginx
  for i in 1 2 3 4 5 6 7 8 9 10; do curl -fsS http://127.0.0.1:3004/healthz && exit 0; sleep 1; done
  journalctl -u hanoi-web -n 30 --no-pager; exit 1
'" 2>&1 | grep -v -i 'perl\|locale\|LANG\|LC_\|supported\|fallback\|ssl_stapling'

echo; curl -fsS "$URL/healthz" && echo " <- $URL is live"
