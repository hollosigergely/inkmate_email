#!/bin/sh
# `docker compose exec mail mailtool list` : always runs as the unprivileged data owner, never as root.
if [ "$(id -u)" = 0 ]; then
  exec setpriv --reuid=10001 --regid=10001 --clear-groups --inh-caps=-all --bounding-set=-all --no-new-privs \
    env HOME=/tmp PYTHONDONTWRITEBYTECODE=1 python3 /app/mailtool.py "$@"
fi
exec python3 /app/mailtool.py "$@"
