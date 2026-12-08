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

# Ship every tracked runtime module (never a hand-kept list: a new module once took the site down).
APP=$(git ls-files '*.py' | grep -v '^test_')
COPYFILE_DISABLE=1 tar --no-xattrs -czf "$TGZ" $APP public/ deploy/hanoi-web.service deploy/nginx-hanoi.conf
scp -q -i "$KEY" "$TGZ" "$PVE:/tmp/hanoi.tgz"
"${SSH[@]}" "pct push $CT /tmp/hanoi.tgz /tmp/hanoi.tgz && pct exec $CT -- bash -ec '
  mkdir -p /opt/hanoi/data && tar xzf /tmp/hanoi.tgz -C /opt/hanoi
  # DB-IP Lite country file (CC BY 4.0). Fetch this month once, verify it loads, and only
  # then switch the link; a bad or failed download keeps the last good copy serving.
  D=/opt/hanoi/data; F=\$D/dbip-country-lite-\$(date -u +%Y-%m).csv.gz
  if [ ! -s \$F ]; then
    if curl -fsSL -o \$F.tmp https://download.db-ip.com/free/\$(basename \$F) && python3 /opt/hanoi/geoip.py verify \$F.tmp; then
      mv \$F.tmp \$F
    else
      rm -f \$F.tmp; echo \"WARN: DB-IP download or verify failed; keeping the previous file\" >&2
    fi
  fi
  L=\$(ls -1 \$D/dbip-country-lite-20*.csv.gz 2>/dev/null | tail -1)
  if [ -n \"\$L\" ]; then ln -sfn \"\$L\" \$D/dbip-country-lite.csv.gz; else echo \"WARN: no GeoIP file; countries will be null\" >&2; fi
  install -m 644 /opt/hanoi/deploy/hanoi-web.service /etc/systemd/system/hanoi-web.service
  install -m 644 /opt/hanoi/deploy/nginx-hanoi.conf /etc/nginx/conf.d/hanoi.conf
  # Refuse to restart into code that cannot even import: the running process keeps serving.
  (cd /opt/hanoi && python3 -c \"import server\") || { echo \"ABORT: new code does not import; service not restarted\" >&2; exit 1; }
  systemctl daemon-reload && systemctl enable -q hanoi-web && systemctl restart hanoi-web
  nginx -t -q && systemctl reload nginx
  for i in 1 2 3 4 5 6 7 8 9 10; do curl -fsS http://127.0.0.1:3004/healthz && exit 0; sleep 1; done
  journalctl -u hanoi-web -n 30 --no-pager; exit 1
'" 2>&1 | grep -v -i 'perl\|locale\|LANG\|LC_\|supported\|fallback\|ssl_stapling'

echo; curl -fsS "$URL/healthz" && echo " <- $URL is live"
