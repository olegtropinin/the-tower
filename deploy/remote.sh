#!/usr/bin/env bash
# Runs inside the container. Installs the release unpacked in /opt/hanoi.new without ever
# leaving the live site on code or config that was not proven first; rolls back on failure.
set -euo pipefail
NEW=/opt/hanoi.new; CUR=/opt/hanoi; PREV=/opt/hanoi.prev; DATA=/opt/hanoi-data
CONF=/etc/nginx/conf.d/hanoi.conf; UNIT=/etc/systemd/system/hanoi-web.service

healthy() { for _ in $(seq 1 15); do curl -fsS http://127.0.0.1:3004/healthz && return 0; sleep 1; done; return 1; }

# 1. The new code must import before anything live changes.
(cd "$NEW" && python3 -c "import server") || { echo "ABORT: new code does not import; nothing changed" >&2; exit 1; }

# 2. nginx: test the new site config in place, restore the old one if the test fails.
cp -a "$CONF" "$CONF.prev" 2>/dev/null || true
install -m 644 "$NEW/deploy/nginx-hanoi.conf" "$CONF"
if ! nginx -t -q; then
  [ -f "$CONF.prev" ] && mv "$CONF.prev" "$CONF" || rm -f "$CONF"
  echo "ABORT: new nginx config fails nginx -t; old config restored, nothing changed" >&2; exit 1
fi

# 3. DB-IP Lite country file (CC BY 4.0), kept outside releases. Fetch this month once,
#    verify it loads, only then switch the link; a failed download keeps the last good copy.
mkdir -p "$DATA"
# One-time move from the old in-release location.
cp -n "$CUR"/data/dbip-country-lite-20*.csv.gz "$DATA"/ 2>/dev/null || true
F="$DATA/dbip-country-lite-$(date -u +%Y-%m).csv.gz"
if [ ! -s "$F" ]; then
  if curl -fsSL -o "$F.tmp" "https://download.db-ip.com/free/$(basename "$F")" \
     && python3 "$NEW/geoip.py" verify "$F.tmp"; then mv "$F.tmp" "$F"
  else rm -f "$F.tmp"; echo "WARN: DB-IP download or verify failed; keeping the previous file" >&2; fi
fi
L=$(ls -1 "$DATA"/dbip-country-lite-20*.csv.gz 2>/dev/null | tail -1 || true)
if [ -n "$L" ]; then ln -sfn "$L" "$DATA/dbip-country-lite.csv.gz"; else echo "WARN: no GeoIP file; countries will be null" >&2; fi

# 4. Swap releases, restart, prove it; on failure put the previous release back.
rm -rf "$PREV"; [ -d "$CUR" ] && mv "$CUR" "$PREV"; mv "$NEW" "$CUR"
cp -a "$UNIT" "$UNIT.prev" 2>/dev/null || true
install -m 644 "$CUR/deploy/hanoi-web.service" "$UNIT"
systemctl daemon-reload && systemctl enable -q hanoi-web && systemctl restart hanoi-web
if healthy; then
  systemctl reload nginx; rm -f "$CONF.prev" "$UNIT.prev"; exit 0
fi
echo "ROLLBACK: new release failed its health check" >&2
journalctl -u hanoi-web -n 20 --no-pager >&2 || true
rm -rf "$CUR"; mv "$PREV" "$CUR"
[ -f "$UNIT.prev" ] && mv "$UNIT.prev" "$UNIT"
[ -f "$CONF.prev" ] && mv "$CONF.prev" "$CONF"
systemctl daemon-reload && systemctl restart hanoi-web; healthy >/dev/null && echo "previous release restored" >&2
exit 1
