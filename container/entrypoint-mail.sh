#!/bin/sh
# Mail container entry: firewall (root, NET_ADMIN) -> drop every privilege -> run mailtool as HOST_UID.
set -eu
HOST_UID=10001; HOST_GID=10001   # fixed unprivileged user that owns the data volumes
# chown only what is not already ours (cheap on later starts; fresh volumes already inherit the image's owner)
fix_owner() { for d in "$@"; do [ -d "$d" ] || continue
  [ -z "$(find "$d" ! -user "$HOST_UID" -print -quit 2>/dev/null)" ] || chown -R "$HOST_UID:$HOST_GID" "$d"; done; }
# Only the mail servers of the configured accounts (+ their login endpoint) and the Claude terminal.
FW_ALLOW=$(python3 - <<'PY'
import json, glob
out = ["claude:7681"]
for f in sorted(glob.glob("/app/config/accounts/*.json")):
    d = json.load(open(f))
    prov = d.get("provider", "imap")
    pre = {"microsoft": ("outlook.office365.com", "smtp.office365.com", 587), "gmail": ("imap.gmail.com", "smtp.gmail.com", 587)}.get(prov, (None, None, 587))
    imap, smtp, port = d.get("imap_host") or pre[0], d.get("smtp_host") or pre[1], int(d.get("smtp_port", pre[2]))
    out += [f"{imap}:{int(d.get('imap_port', 993))}", f"{smtp}:{port}"]
    if prov == "microsoft":
        out += ["login.microsoftonline.com:443"]
print(" ".join(dict.fromkeys(out)))
PY
)
export FW_ALLOW="$FW_ALLOW ${FW_EXTRA:-}"
/opt/firewall.sh start
AU="setpriv --reuid=$HOST_UID --regid=$HOST_GID --clear-groups --inh-caps=-all --bounding-set=-all --no-new-privs"
# first start: top-level volume dirs -> uid 10001 (root has only CHOWN), then create the subfolders AS uid 10001
chown "$HOST_UID:$HOST_GID" /data-ro /data-rw /secrets
$AU mkdir -p /data-ro/maildir /data-ro/sent /data-ro/files /data-ro/state /data-rw/drafts /data-rw/attachments /data-rw/.ttyd
$AU chmod 700 /secrets /data-rw/.ttyd
fix_owner /secrets /data-ro /data-rw
exec setpriv --reuid="$HOST_UID" --regid="$HOST_GID" --clear-groups --inh-caps=-all --bounding-set=-all \
  --no-new-privs env HOME=/tmp PYTHONDONTWRITEBYTECODE=1 python3 /app/mailtool.py "$@"
