#!/bin/sh
# Claude container entry: firewall (Anthropic only) -> prepare state as root -> drop all privileges.
#   (no args) / serve   start ttyd with Claude Code inside tmux (what compose runs)
#   set-token           save the token from `claude setup-token` (hidden prompt) into /claude-secrets
#   anything else       run that command as the unprivileged user (e.g. bash, claude)
set -eu
HOST_UID=10001; HOST_GID=10001   # fixed unprivileged user that owns the data volumes
# chown only what is not already ours (cheap on later starts; fresh volumes already inherit the image's owner).
# Never inside a mount point below the folder: a host folder mounted as files/ (docker-compose.files.yml) keeps its owner.
fix_owner() { for d in "$@"; do [ -d "$d" ] || continue
  prune=""; for m in $(awk '{print $5}' /proc/self/mountinfo); do case "$m" in "$d"/*) prune="$prune -path $m -prune -o";; esac; done
  # shellcheck disable=SC2086
  find "$d" $prune ! -user "$HOST_UID" -exec chown -h "$HOST_UID:$HOST_GID" {} + 2>/dev/null || true; done; }
FW_ALLOW="${FW_ALLOW:-api.anthropic.com:443 console.anthropic.com:443 claude.ai:443 statsig.anthropic.com:443 platform.claude.com:443}"
export FW_ALLOW
/opt/firewall.sh start
as_user() { setpriv --reuid="$HOST_UID" --regid="$HOST_GID" --clear-groups --inh-caps=-all --bounding-set=-all --no-new-privs "$@"; }
mkdir -p /home/claude /claude-secrets
fix_owner /home/claude /claude-secrets   # /data-ro is read-only here; /data-rw is prepared by the mail container
as_user chmod 700 /claude-secrets
as_user mkdir -p /home/claude/.claude   # permissions come from /etc/claude-code/managed-settings.json (image)
# The terminal follows the viewer's palette and light/dark mode: the viewer writes Claude Code's custom theme
# "inkmate" into data-rw/.claude-theme, and Claude Code reloads ~/.claude/themes while it runs. Your own themes in an
# existing ~/.claude/themes folder stay: then only inkmate.json is linked into it.
as_user mkdir -p /data-rw/.claude-theme
if [ ! -e /home/claude/.claude/themes ] && [ ! -L /home/claude/.claude/themes ]; then
  as_user ln -s /data-rw/.claude-theme /home/claude/.claude/themes
elif [ -d /home/claude/.claude/themes ] && [ ! -L /home/claude/.claude/themes ]; then
  as_user ln -sfn /data-rw/.claude-theme/inkmate.json /home/claude/.claude/themes/inkmate.json
fi
# Use that theme unless one was chosen already (picked with /theme: that choice stays).
as_user env HOME=/home/claude python3 - <<'EOF'
import json, os
p = os.path.expanduser("~/.claude.json")
try:
    d = json.load(open(p))
except (OSError, ValueError):
    d = {}
if "theme" not in d:
    d["theme"] = "custom:inkmate"
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(d, f, indent=2)
EOF

drop() {
  exec setpriv --reuid="$HOST_UID" --regid="$HOST_GID" --clear-groups --inh-caps=-all --bounding-set=-all \
    --no-new-privs env HOME=/home/claude PYTHONDONTWRITEBYTECODE=1 DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 INKMATE_NO_SEND=1 TERM=xterm-256color \
    ${TOKEN:+CLAUDE_CODE_OAUTH_TOKEN="$TOKEN"} "$@"
}
# Read the token as the unprivileged user: root here has no CAP_DAC_OVERRIDE, so it cannot read the 700 folder
# (reading it as root silently gave an empty TOKEN and Claude Code fell back to its login menu).
TOKEN=$(as_user sh -c 'cat /claude-secrets/oauth-token 2>/dev/null' || true)
# With a token, skip Claude Code's first-run onboarding (else it can still show the login-method menu).
[ -z "$TOKEN" ] || as_user env HOME=/home/claude python3 - <<'EOF'
import json, os
p = os.path.expanduser("~/.claude.json")
try:
    d = json.load(open(p))
except (OSError, ValueError):
    d = {}
if not d.get("hasCompletedOnboarding"):
    d["hasCompletedOnboarding"] = True
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(d, f, indent=2)
EOF

case "${1:-serve}" in
  set-token)
    printf 'Paste the token from `claude setup-token` (input hidden): '
    stty -echo 2>/dev/null || true; read -r t; stty echo 2>/dev/null || true; echo
    [ -n "$t" ] || { echo "Empty, nothing saved"; exit 1; }
    printf '%s' "$t" | setpriv --reuid="$HOST_UID" --regid="$HOST_GID" --clear-groups --inh-caps=-all \
      --bounding-set=-all --no-new-privs sh -c 'umask 077; cat > /claude-secrets/oauth-token'
    echo "Saved. Restart the stack: docker compose up -d claude" ;;
  serve)
    # random credential per start, shared (read-only) with the mail container which proxies /term/ for the viewer
    cred="viewer:$(head -c 24 /dev/urandom | base64 | tr -d '/+=\n')"
    as_user sh -c 'umask 077; printf "%s" "$1" > /data-rw/.ttyd/cred' sh "$cred"
    cd /app/data
    drop ttyd -p 7681 -i 0.0.0.0 -W -b /term --check-origin -c "$cred" \
      tmux -u new-session -A -s claude -c /app/data inkmate-claude-start ;;
  *) cd /app/data; drop "$@" ;;
esac
