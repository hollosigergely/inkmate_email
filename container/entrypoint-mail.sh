#!/bin/sh
# Mail container entry: firewall (root, NET_ADMIN) -> drop every privilege -> run inkmate as HOST_UID.
set -eu
HOST_UID=10001; HOST_GID=10001   # fixed unprivileged user that owns the data volumes
# chown only what is not already ours (cheap on later starts; fresh volumes already inherit the image's owner).
# Never inside a mount point below the folder: a host folder mounted as files/ (docker-compose.files.yml) keeps its owner.
fix_owner() { for d in "$@"; do [ -d "$d" ] || continue
  prune=""; for m in $(awk '{print $5}' /proc/self/mountinfo); do case "$m" in "$d"/*) prune="$prune -path $m -prune -o";; esac; done
  # shellcheck disable=SC2086
  find "$d" $prune ! -user "$HOST_UID" -exec chown -h "$HOST_UID:$HOST_GID" {} + 2>/dev/null || true; done; }
# Outbound: the Claude terminal, FW_EXTRA, and the mail servers of the accounts in the data volume. The account list
# is re-read at every firewall refresh, so `inkmate account add ...` needs no restart (takes effect within ~20 s).
export INKMATE_ROOT=/app/data
export FW_ALLOW="claude:7681 ${FW_EXTRA:-}"
export FW_ALLOW_CMD="PYTHONDONTWRITEBYTECODE=1 python3 /app/inkmate.py firewall-hosts"
/opt/firewall.sh start
AU="setpriv --reuid=$HOST_UID --regid=$HOST_GID --clear-groups --inh-caps=-all --bounding-set=-all --no-new-privs"
# first start: top-level volume dirs -> uid 10001 (root has only CHOWN), then create the subfolders AS uid 10001
chown "$HOST_UID:$HOST_GID" /data-ro /data-rw /secrets /claude-secrets
# claude can write data-rw: a link it left in place of one of these names goes, so nothing below follows it
for p in signatures drafts attachments files ui .ttyd .claude-theme .claude-theme/inkmate.json; do
  [ ! -L "/data-rw/$p" ] || $AU rm -f "/data-rw/$p"
done
$AU mkdir -p /data-ro/maildir /data-ro/sent /data-ro/state /data-ro/config/accounts /data-rw/signatures /data-rw/drafts /data-rw/attachments /data-rw/files /data-rw/ui /data-rw/.ttyd /data-rw/.claude-theme
# files/ used to live in data-ro (read-only for claude): move old uploads once into data-rw/files (never overwrites)
if [ -d /data-ro/files ]; then
  $AU sh -c 'cd /data-ro/files && for f in * .[!.]*; do [ -e "$f" ] || continue; [ -e "/data-rw/files/$f" ] || cp -a "$f" /data-rw/files/; done' \
    && $AU rm -rf /data-ro/files && echo "moved files/ to the read-write volume"
fi
# signatures used to live in data-ro/config (read-only for claude): move them once into data-rw (never overwrites)
if [ -d /data-ro/config/signatures ]; then
  $AU sh -c 'cd /data-ro/config/signatures && for f in *.txt; do [ -f "$f" ] || continue; [ -e "/data-rw/signatures/$f" ] || [ -L "/data-rw/signatures/$f" ] || cp "$f" /data-rw/signatures/ || exit 1; done' \
    && $AU rm -rf /data-ro/config/signatures && echo "moved signatures to the read-write volume"
fi
$AU chmod 700 /secrets /claude-secrets /data-rw/.ttyd
# Claude Code's theme in the terminal pane: the viewer rewrites it in its palette and light/dark mode (POST
# /api/term-theme); until a browser has done that, a start value in the default palette
[ -e /data-rw/.claude-theme/inkmate.json ] || $AU sh -c 'printf "%s\n" "$1" > /data-rw/.claude-theme/inkmate.json' sh \
  '{"name": "Inkmate (follows the viewer)", "base": "dark", "overrides": {"claude": "#34d399"}}'
fix_owner /secrets /claude-secrets /data-ro /data-rw
exec setpriv --reuid="$HOST_UID" --regid="$HOST_GID" --clear-groups --inh-caps=-all --bounding-set=-all \
  --no-new-privs env HOME=/tmp PYTHONDONTWRITEBYTECODE=1 python3 /app/inkmate.py "$@"
