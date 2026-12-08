#!/usr/bin/env bash
# Ship The Tower to its container and prove it answers. The release is the committed
# HEAD (never the working tree); deploy/remote.sh does the install with rollback.
# Usage: deploy/deploy.sh
set -euo pipefail
cd "$(dirname "$0")/.."

# Where it goes lives outside the repo: deploy/target.env (gitignored) or the environment.
#   PVE=root@<proxmox-host>  CT=<container id>  KEY=<ssh key>  URL=<public url>
[ -f deploy/target.env ] && . deploy/target.env
: "${PVE:?set PVE in deploy/target.env}" "${CT:?set CT in deploy/target.env}"
KEY=${KEY:-$HOME/.ssh/id_ed25519}
URL=${URL:-https://hanoi.keepanchored.com}

[ -z "$(git status --porcelain --untracked-files=no)" ] || { echo "uncommitted changes: commit first, the release is HEAD" >&2; exit 1; }
make check >/dev/null 2>&1 || { echo "make check failed: not deploying" >&2; exit 1; }

TGZ=$(mktemp -t hanoi.XXXXXX).tgz
git archive --format=tar.gz -o "$TGZ" HEAD
REMOTE=/tmp/hanoi-$(git rev-parse --short HEAD).tgz
scp -q -i "$KEY" "$TGZ" "$PVE:$REMOTE"
ssh -o BatchMode=yes -i "$KEY" "$PVE" "pct push $CT $REMOTE $REMOTE && rm -f $REMOTE && \
  pct exec $CT -- bash -c 'rm -rf /opt/hanoi.new && mkdir -p /opt/hanoi.new && tar xzf $REMOTE -C /opt/hanoi.new && rm -f $REMOTE && bash /opt/hanoi.new/deploy/remote.sh'" \
  2>&1 | grep -v -i 'perl: warning\|locale\|LANGUAGE\|LC_ALL\|LC_CTYPE\|LANG =\|are supported\|fallback\|ssl_stapling'
rm -f "$TGZ"

echo; curl -fsS "$URL/healthz" && echo " <- $URL is live at $(git rev-parse --short HEAD)"
