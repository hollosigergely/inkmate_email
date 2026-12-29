#!/bin/sh
# What the terminal's tmux session runs (as the unprivileged user). It reads the token at every start, so a token saved
# or replaced in the viewer applies to the next session without restarting the container. With no token and no sign-in
# of Claude Code's own, it waits for one and then starts Claude by itself (Enter: sign in here instead).
# INKMATE_CLAUDE_BIN / INKMATE_CLAUDE_TOKEN_FILE: for tests.
set -u
TOKEN_FILE=${INKMATE_CLAUDE_TOKEN_FILE:-/claude-secrets/oauth-token}
own_login=/data-rw/.ttyd/own-login   # tells the viewer not to ask for a token
token() { cat "$TOKEN_FILE" 2>/dev/null || true; }

if [ -s "$HOME/.claude/.credentials.json" ]; then : > "$own_login"; else rm -f "$own_login"; fi
if [ -z "$(token)" ] && [ ! -e "$own_login" ]; then
  printf '\nClaude is not connected.\nPaste your token in the viewer ("Connect Claude"): Claude then starts by itself.\nOr press Enter to sign in here.\n'
  while [ -z "$(token)" ]; do
    # `timeout` ends the wait for Enter every 2 s (status 124), to look for the token again
    timeout --foreground 2 head -n 1 >/dev/null 2>&1; [ $? = 124 ] || break
  done
fi

TOKEN=$(token)
unset CLAUDE_CODE_OAUTH_TOKEN
if [ -n "$TOKEN" ]; then
  export CLAUDE_CODE_OAUTH_TOKEN="$TOKEN"
  # skip Claude Code's first-run onboarding (else it can still show the login-method menu)
  python3 - <<'PY'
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
PY
fi
exec ${INKMATE_CLAUDE_BIN:-claude}
