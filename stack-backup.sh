#!/bin/sh
# Back up the data volumes to backups/hte-mail-<timestamp>.tar.gz (git-ignored): mail-data-ro and mail-data-rw.
#   ./stack-backup.sh [--with-secrets] [--project NAME]
# --with-secrets also stores the secrets and claude-secrets volumes: the archive then CONTAINS PASSWORDS/TOKENS.
set -eu
cd "$(dirname "$0")"; . container/stack-lib.sh
PROJECT=hte-mail; SECRETS=0
while [ $# -gt 0 ]; do case "$1" in
  --with-secrets) SECRETS=1;; --project) PROJECT=$2; shift;; *) echo "unknown option $1" >&2; exit 2;; esac; shift; done
need_image
VOLS="mail-data-ro mail-data-rw"
[ $SECRETS = 1 ] && { VOLS="$VOLS secrets claude-secrets"; echo "WARNING: this archive will contain mail passwords/tokens. Keep it private."; }
mkdir -p backups; chmod 700 backups
OUT="hte-mail-$(date +%Y%m%d-%H%M%S).tar.gz"
args=""; for v in $VOLS; do ensure_vol $v; args="$args -v $(vol $v):/v/$v:ro"; done
# shellcheck disable=SC2086
docker run --rm --network none --user root --cap-drop ALL --cap-add DAC_OVERRIDE --cap-add CHOWN $args \
  -v "$PWD/backups:/b" -e OUT="$OUT" -e U="$(id -u):$(id -g)" -e VOLS="$VOLS" --entrypoint sh "$IMG" -c '
set -eu; cd /v; umask 077
tar czf "/b/$OUT" --numeric-owner $VOLS; chown "$U" "/b/$OUT"'
echo "Wrote backups/$OUT ($(du -h "backups/$OUT" | cut -f1))"
