#!/bin/bash
# Mode 3 on a TEST stack: our Caddy (compose profile "proxy", `tls internal`, a test name, loopback high ports) in
# front of the viewer. Own project and volumes, torn down afterwards (KEEP=1 leaves it). Sends nothing.
set -uo pipefail
cd "$(dirname "$0")/.."
P=${TEST_PROJECT:-inkmate-proxytest}
case "$P" in inkmate-*) ;; *) echo "test project names must start with inkmate-"; exit 2;; esac
export TEST_PREFIX=$P VIEWER_PORT=8047 SETUP_PORT=8147 COMPOSE_PROFILES=proxy INKMATE_DOMAIN=inkmate.test \
  INKMATE_TLS=internal PROXY_BIND=127.0.0.1 PROXY_HTTP_PORT=8180 PROXY_HTTPS_PORT=8443 INKMATE_ALLOWED_HOSTS=inkmate.test:8443
DC="docker compose -p $P -f docker-compose.yml -f docker-compose.test.yml"
BASE="http://localhost:$VIEWER_PORT"; S="https://inkmate.test:8443"
C=(curl -sk --resolve inkmate.test:8443:127.0.0.1 --max-time 30)
fails=0
ok()   { echo "  ok    $*"; }
fail() { echo "  FAIL  $*"; fails=$((fails + 1)); }
is()   { [ "$2" = "$3" ] && ok "$1" || fail "$1 (got '$2', expected '$3')"; }
ERR=$(mktemp)
cleanup() { rm -f "$ERR"; if [ "${KEEP:-0}" = 1 ]; then echo "KEEP=1: stack left running"; else $DC down -v >/dev/null 2>&1 || true; fi; }
trap cleanup EXIT

$DC up -d --build --wait --wait-timeout 240 >/dev/null 2>&1 || { $DC logs --tail 30; echo "stack did not start"; exit 1; }
for i in $(seq 1 30); do [ "$("${C[@]}" -o /dev/null -w '%{http_code}' "$S/healthz")" = 200 ] && break; sleep 1; done
is "HTTPS reaches the viewer" "$("${C[@]}" "$S/healthz")" ok
"${C[@]}" "$S/" | grep -qi "setup pending" && ok "fresh install: the public side only says setup is pending" || fail "no pending page"
reply=$($DC exec -T caddy wget -S -O /dev/null --header "Host: localhost:$SETUP_PORT" http://mail:8026/ 2>&1)  # fails: 403
case "$reply" in *" 403 "*) ok "the proxy container cannot use the setup wizard";; *) fail "the proxy container and the wizard: $reply";; esac

CK=$(python3 tests/setup_and_login.py "$BASE" "http://localhost:$SETUP_PORT" 2>"$ERR")
case "$CK" in inkmate=*) ok "set up on the loopback port";; *) cat "$ERR"; fail "setup failed"; exit 1;; esac
PW=$(sed -n 's/.*test sign-in: password \([^ ]*\) .*/\1/p' "$ERR"); RC=$(sed -n 's/.*recovery code \(.*\)$/\1/p' "$ERR")

H=$("${C[@]}" -D - -o /dev/null -H "Origin: $S" --data-urlencode "password=$PW" --data-urlencode "recovery=$RC" "$S/login" | tr -d '\r')
echo "$H" | grep -q "^HTTP.* 303" && ok "sign-in over HTTPS" || fail "sign-in over HTTPS: $(echo "$H" | head -1)"
echo "$H" | grep -i "^set-cookie:" | grep -q "; Secure" && ok "the cookie is Secure" || fail "cookie without Secure"
echo "$H" | grep -qi "^strict-transport-security:" && ok "HSTS" || fail "no HSTS"
code() { "${C[@]}" -o /dev/null -w '%{http_code}' "$@"; }
is "/api/state with the session" "$(code -H "Cookie: $CK" "$S/api/state")" 200
is "/api/state without" "$(code "$S/api/state")" 401
is "/agent/ through the proxy" "$(code -X POST -H 'Content-Type: application/json' -d '{}' "$S/agent/v1/drafts")" 404
is "/agent/ locally still answers (no token)" "$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}' "$BASE/agent/v1/drafts")" 401
for i in $(seq 1 30); do [ "$(code -H "Cookie: $CK" "$S/term/")" = 200 ] && break; sleep 2; done
is "/term/ through the proxy" "$(code -H "Cookie: $CK" "$S/term/")" 200
ws=$("${C[@]}" --http1.1 --max-time 5 -D - -o /dev/null -H "Cookie: $CK" -H "Origin: $S" -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
  -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' -H 'Sec-WebSocket-Protocol: tty' "$S/term/ws" | head -1)
case "$ws" in *101*) ok "the terminal's WebSocket upgrades";; *) fail "WebSocket: $ws";; esac
t=$SECONDS; c=$(code -H "Cookie: $CK" "$S/api/ui?wait=8&since=none")
[ "$c" = 200 ] && [ $((SECONDS - t)) -ge 7 ] && ok "the long poll is not cut off" || fail "long poll: $c after $((SECONDS - t))s"
"${C[@]}" -o /dev/null -H "Origin: $S" -H 'X-Forwarded-For: 6.6.6.6' -d password=wrong -d code=000000 "$S/login"
CADDY=$($DC exec -T caddy hostname -i | tr -d '\r')
seen=$($DC logs mail 2>&1 | sed -n 's/.*failed sign-in attempt from \([0-9.a-f:]*\).*/\1/p' | tail -1)
[ -n "$seen" ] && [ "$seen" != 6.6.6.6 ] && [ "$seen" != "$CADDY" ] && ok "the limiter sees the client ($seen), not the proxy or a forged header" \
  || fail "client address seen: '$seen' (proxy $CADDY)"

echo
if [ "$fails" -eq 0 ]; then echo "PROXY SMOKE PASSED"; else echo "PROXY SMOKE FAILED ($fails)"; exit 1; fi
