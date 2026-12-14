#!/bin/sh
# One-time import of host data (./data) into the stack's data volumes. COPIES only: host files are mounted
# read-only and never modified. Refuses to touch non-empty destinations unless --force.
#   ./stack-import.sh [--account ID] [--drafts] [--sent] [--no-config] [--src-root DIR] [--prefix NAME] [--force]
# Copies: Maildir/<account> (all accounts, or --account), config/ (accounts, signatures; NOT secrets: sign in again
# with `docker compose exec mail inkmate login ID`), and with --drafts / --sent also drafts/ and sent/.
set -eu
cd "$(dirname "$0")"; . container/stack-lib.sh
PREFIX=inkmate; ACCOUNT=""; ROOTSRC=$PWD/data; DRAFTS=0; SENT=0; CONFIG=1; FORCE=0
while [ $# -gt 0 ]; do case "$1" in
  --account) ACCOUNT=$2; shift;; --prefix) PREFIX=$2; shift;; --src-root) ROOTSRC=$(cd "$2" && pwd); shift;;
  --drafts) DRAFTS=1;; --sent) SENT=1;; --no-config) CONFIG=0;; --force) FORCE=1;; -h|--help) sed -n 2,7p "$0"; exit 0;;
  *) echo "unknown option $1" >&2; exit 2;; esac; shift; done
[ -d "$ROOTSRC/Maildir" ] || [ -d "$ROOTSRC/config" ] || { echo "Nothing to import: no $ROOTSRC/Maildir or $ROOTSRC/config" >&2; exit 1; }
need_image
for v in data-ro data-rw; do ensure_vol $v; done
mounts=""
for d in Maildir config drafts sent; do [ -d "$ROOTSRC/$d" ] && mounts="$mounts -v $ROOTSRC/$d:/in/$d:ro"; done
# root + DAC_OVERRIDE only to read the host's 0700 folders; no network; host side mounted read-only
# shellcheck disable=SC2086
docker run --rm --network none --user root --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER \
  --entrypoint sh -e ACCOUNT="$ACCOUNT" -e FORCE=$FORCE -e DRAFTS=$DRAFTS -e SENT=$SENT -e CONFIG=$CONFIG $mounts \
  -v "$(vol data-ro):/out/ro" -v "$(vol data-rw):/out/rw" "$IMG" -c '
set -eu
copy() { # source destination
  [ -d "$1" ] || return 0
  if [ -n "$(find "$2" -type f -print -quit 2>/dev/null)" ] && [ "$FORCE" != 1 ]; then
    echo "REFUSED: $2 (volume) is not empty (use --force to merge over it)" >&2; return 1; fi
  mkdir -p "$2"; cp -a "$1/." "$2/"
  chown -R 10001:10001 "$2" "$(dirname "$2")"
  echo "imported $1 -> $2 ($(find "$2" -type f | wc -l) files)"
}
mkdir -p /out/ro /out/rw; chown 10001:10001 /out/ro /out/rw
if [ -d /in/Maildir ]; then
  for a in $(ls /in/Maildir); do
    [ -z "$ACCOUNT" ] || [ "$a" = "$ACCOUNT" ] || continue
    [ -d "/in/Maildir/$a" ] && copy "/in/Maildir/$a" "/out/ro/maildir/$a"
  done
fi
[ "$CONFIG" = 1 ] && copy /in/config /out/ro/config
[ "$DRAFTS" = 1 ] && copy /in/drafts /out/rw/drafts
[ "$SENT" = 1 ] && copy /in/sent /out/ro/sent
exit 0'
echo "Done. Start the stack: docker compose up -d, then sign in: docker compose exec mail inkmate login <account>"
