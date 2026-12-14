#!/bin/sh
# One-time import of the host's mail into the stack's data volumes. COPIES only: host files are mounted
# read-only and never modified. Refuses to touch a non-empty maildir volume unless --force.
#   ./stack-import.sh [--account hte] [--drafts] [--sent] [--src-root DIR] [--project NAME] [--force]
# --src-root DIR   take Maildir/<account>, drafts, sent from DIR instead of this folder
set -eu
cd "$(dirname "$0")"; . container/stack-lib.sh
PROJECT=hte-mail; ACCOUNT=hte; ROOTSRC=$PWD; DRAFTS=0; SENT=0; FORCE=0
while [ $# -gt 0 ]; do case "$1" in
  --account) ACCOUNT=$2; shift;; --project) PROJECT=$2; shift;; --src-root) ROOTSRC=$(cd "$2" && pwd); shift;;
  --drafts) DRAFTS=1;; --sent) SENT=1;; --force) FORCE=1;; -h|--help) sed -n 2,6p "$0"; exit 0;;
  *) echo "unknown option $1" >&2; exit 2;; esac; shift; done
SRC="$ROOTSRC/Maildir/$ACCOUNT"
[ -d "$SRC" ] || { echo "No $SRC (nothing to import)" >&2; exit 1; }
need_image
for v in mail-data-ro mail-data-rw; do ensure_vol $v; done
# root + DAC_OVERRIDE only to read the host's 0700 folders; no network; host side mounted read-only
docker run --rm --network none --user root --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER \
  --entrypoint sh -e ACCOUNT="$ACCOUNT" -e FORCE=$FORCE -e DRAFTS=$DRAFTS -e SENT=$SENT \
  -v "$SRC:/in/maildir:ro" -v "$ROOTSRC/drafts:/in/drafts:ro" -v "$ROOTSRC/sent:/in/sent:ro" \
  -v "$(vol mail-data-ro):/out/ro" -v "$(vol mail-data-rw):/out/rw" "$IMG" -c '
set -eu
copy() { # name destination
  [ -d /in/$1 ] || return 0
  if [ -n "$(find "$2" -type f -print -quit 2>/dev/null)" ] && [ "$FORCE" != 1 ]; then
    echo "REFUSED: $2 (volume) is not empty (use --force to merge over it)" >&2; return 1; fi
  mkdir -p "$2"; cp -a /in/$1/. "$2/"
  chown -R 10001:10001 "$2" "$(dirname "$2")"
  echo "imported $1 -> $2 ($(find "$2" -type f | wc -l) files)"
}
mkdir -p /out/ro /out/rw; chown 10001:10001 /out/ro /out/rw
copy maildir /out/ro/maildir/$ACCOUNT
[ "$DRAFTS" = 1 ] && copy drafts /out/rw/drafts
[ "$SENT" = 1 ] && copy sent /out/ro/sent
exit 0'
echo "Done. Start the stack: docker compose up -d   (the first sync should report ~0 new mails)"
