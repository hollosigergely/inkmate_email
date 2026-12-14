#!/bin/sh
# Restore a backup made by stack-backup.sh into the data volumes.
#   ./stack-restore.sh backups/<file>.tar.gz [--force] [--project NAME]
# Refuses if any volume in the archive is not empty unless --force (then every volume in the archive is emptied first).
# Stop the stack first:  docker compose stop
set -eu
cd "$(dirname "$0")"; . container/stack-lib.sh
PROJECT=hte-mail; FORCE=0; FILE=""
while [ $# -gt 0 ]; do case "$1" in
  --force) FORCE=1;; --project) PROJECT=$2; shift;; -*) echo "unknown option $1" >&2; exit 2;; *) FILE=$1;; esac; shift; done
[ -f "$FILE" ] || { echo "usage: $0 backups/<file>.tar.gz [--force]" >&2; exit 2; }
need_image
FILE=$(cd "$(dirname "$FILE")" && pwd)/$(basename "$FILE")
VOLS=$(tar tzf "$FILE" | cut -d/ -f1 | sort -u | tr '\n' ' ')
args=""; for v in $VOLS; do ensure_vol $v; args="$args -v $(vol $v):/v/$v"; done
# shellcheck disable=SC2086
docker run --rm --network none --user root --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER $args \
  -v "$FILE:/backup.tar.gz:ro" -e FORCE=$FORCE -e VOLS="$VOLS" --entrypoint sh "$IMG" -c '
set -eu; cd /v
for v in $VOLS; do
  if [ -n "$(find /v/$v -type f -print -quit)" ] && [ "$FORCE" != 1 ]; then
    echo "REFUSED: volume $v is not empty (use --force to replace its contents)" >&2; exit 1; fi
done
for v in $VOLS; do find "/v/$v" -mindepth 1 -delete; done
tar xzf /backup.tar.gz --numeric-owner
for v in $VOLS; do chown 10001:10001 "/v/$v"; done
echo "restored: $VOLS"'
