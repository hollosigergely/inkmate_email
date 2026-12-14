#!/bin/sh
# Mail container entry: firewall (root, NET_ADMIN) -> drop every privilege -> run mailtool as HOST_UID.
set -eu
: "${HOST_UID:=1000}" "${HOST_GID:=1000}"
# Only the mail servers of the configured accounts (+ their login endpoint) and the Claude terminal.
FW_ALLOW=$(python3 - <<'PY'
import json, glob
out = ["claude:7681"]
for f in sorted(glob.glob("/app/config/accounts/*.json")):
    d = json.load(open(f))
    prov = d.get("provider", "imap")
    pre = {"microsoft": ("outlook.office365.com", "smtp.office365.com", 587), "gmail": ("imap.gmail.com", "smtp.gmail.com", 587)}.get(prov, (None, None, 587))
    imap, smtp, port = d.get("imap_host") or pre[0], d.get("smtp_host") or pre[1], int(d.get("smtp_port", pre[2]))
    out += [f"{imap}:993", f"{smtp}:{port}"]
    if prov == "microsoft":
        out += ["login.microsoftonline.com:443"]
print(" ".join(dict.fromkeys(out)))
PY
)
export FW_ALLOW="$FW_ALLOW ${FW_EXTRA:-}"
/opt/firewall.sh start
mkdir -p /secrets && chown "$HOST_UID:$HOST_GID" /secrets && setpriv --reuid="$HOST_UID" --regid="$HOST_GID" --clear-groups --inh-caps=-all --bounding-set=-all --no-new-privs chmod 700 /secrets
exec setpriv --reuid="$HOST_UID" --regid="$HOST_GID" --clear-groups --inh-caps=-all --bounding-set=-all \
  --no-new-privs env HOME=/tmp PYTHONDONTWRITEBYTECODE=1 python3 /app/mailtool.py "$@"
