#!/bin/sh
# Isolation checks against a RUNNING stack:   tests/stack_smoke.sh [compose project name, default inkmate]
# Proves: Claude container reaches only Anthropic, has no secrets and no capabilities, cannot send;
# the mail container reaches only its mail servers. Sends nothing.
P=${1:-inkmate}; D="docker compose -p $P"
reach='import socket,sys
h,p=sys.argv[1],int(sys.argv[2])
try: socket.create_connection((h,p),timeout=6).close(); print("OPEN   ",h,p)
except Exception: print("blocked",h,p)'
echo "--- claude container (expect: only api.anthropic.com open)"
for t in api.anthropic.com:443 example.com:443 smtp.office365.com:587 outlook.office365.com:993 login.microsoftonline.com:443; do
  $D exec -T -u "10001" claude python3 -c "$reach" "${t%:*}" "${t#*:}"; done
echo "--- claude container: the viewer and its setup wizard (expect: blocked)"
for t in mail:8025 mail:8026; do $D exec -T -u "10001" claude python3 -c "$reach" "${t%:*}" "${t#*:}"; done
echo "--- claude container: secrets and privileges"
$D exec -T -u "10001" claude sh -c 'ls /secrets 2>&1 | head -1; for d in /proc/[0-9]*; do case "$(tr "\\0" " " < $d/cmdline 2>/dev/null)" in ttyd*) grep -E "^(Uid|CapEff|NoNewPrivs)" $d/status | tr "\\n" " "; echo;; esac; done; touch /app/data/Maildir/x 2>&1 | head -1'
$D exec -T -u "10001" claude sh -c 'inkmate send drafts/none.eml 2>&1 | tail -1'
echo "--- mail container (expect: example.com and api.anthropic.com blocked)"
for t in example.com:443 api.anthropic.com:443 login.microsoftonline.com:443; do
  $D exec -T -u "10001" mail python3 -c "$reach" "${t%:*}" "${t#*:}"; done
echo "--- terminal: direct access without credential must be 401; through the viewer without a session also 401"
$D exec -T -u "10001" mail python3 -c "
import urllib.request,urllib.error
try: urllib.request.urlopen('http://claude:7681/term/')
except urllib.error.HTTPError as e: print('direct', e.code)"
curl -s -o /dev/null -w "viewer /term/ without session %{http_code}\n" "http://localhost:${VIEWER_PORT:-8025}/term/"
curl -s -o /dev/null -w "viewer /api/state without session %{http_code}\n" "http://localhost:${VIEWER_PORT:-8025}/api/state"
