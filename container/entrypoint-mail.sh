#!/bin/sh
# Mail container entry: firewall (root, NET_ADMIN) -> drop every privilege -> run inkmate as HOST_UID.
set -eu
HOST_UID=10001; HOST_GID=10001   # fixed unprivileged user that owns the data volumes
# chown only what is not already ours (cheap on later starts; fresh volumes already inherit the image's owner)
fix_owner() { for d in "$@"; do [ -d "$d" ] || continue
  [ -z "$(find "$d" ! -user "$HOST_UID" -print -quit 2>/dev/null)" ] || chown -R "$HOST_UID:$HOST_GID" "$d"; done; }
# Outbound: the Claude terminal, FW_EXTRA, and the mail servers of the accounts in the data volume. The account list
# is re-read at every firewall refresh, so `inkmate account add ...` needs no restart (takes effect within ~20 s).
export INKMATE_ROOT=/app/data
export FW_ALLOW="claude:7681 ${FW_EXTRA:-}"
export FW_ALLOW_CMD="PYTHONDONTWRITEBYTECODE=1 python3 /app/inkmate.py firewall-hosts"
/opt/firewall.sh start
AU="setpriv --reuid=$HOST_UID --regid=$HOST_GID --clear-groups --inh-caps=-all --bounding-set=-all --no-new-privs"
# first start: top-level volume dirs -> uid 10001 (root has only CHOWN), then create the subfolders AS uid 10001
chown "$HOST_UID:$HOST_GID" /data-ro /data-rw /secrets
$AU mkdir -p /data-ro/maildir /data-ro/sent /data-ro/files /data-ro/state /data-ro/config/accounts /data-ro/config/signatures /data-rw/drafts /data-rw/attachments /data-rw/.ttyd
$AU chmod 700 /secrets /data-rw/.ttyd
fix_owner /secrets /data-ro /data-rw
exec setpriv --reuid="$HOST_UID" --regid="$HOST_GID" --clear-groups --inh-caps=-all --bounding-set=-all \
  --no-new-privs env HOME=/tmp PYTHONDONTWRITEBYTECODE=1 python3 /app/inkmate.py "$@"
