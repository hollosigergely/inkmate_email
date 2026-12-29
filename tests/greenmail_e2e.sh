#!/bin/bash
# End-to-end test of the stack against a fake mail server (GreenMail). Sends mail ONLY inside the test stack
# (project "inkmate-test", own volumes, own port, fake account test@example.test on the greenmail container).
#   tests/greenmail_e2e.sh            run everything, tear down with `down -v`
#   KEEP=1 tests/greenmail_e2e.sh     leave the test stack running afterwards (for the manual Claude test)
#   TEST_PROJECT=inkmate-e2e TEST_PORT=8046 tests/greenmail_e2e.sh   a second, independent test stack (own volumes)
#   NO_BROWSER=1                      skip the headless-Chrome draft editor test (needs node >= 22 and google-chrome)
set -uo pipefail
cd "$(dirname "$0")/.."
P=${TEST_PROJECT:-inkmate-test}; PORT=${TEST_PORT:-8045}; export VIEWER_PORT=$PORT TEST_PREFIX=$P
export SETUP_PORT=${TEST_SETUP_PORT:-$((PORT + 100))}   # the first-run wizard
[ "$P" != inkmate ] || { echo "refusing to run on the real project"; exit 2; }
case "$P" in inkmate-*) ;; *) echo "test project names must start with inkmate-"; exit 2;; esac
DC="docker compose -p $P -f docker-compose.yml -f docker-compose.test.yml"
BASE="http://localhost:$PORT"
fails=0
ok()   { echo "  ok    $*"; }
fail() { echo "  FAIL  $*"; fails=$((fails + 1)); }
check() { local d=$1; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else fail "$d"; fi; }
api()  { curl -fsS -H "Origin: $BASE" -H "Cookie: $CK" "$BASE$1"; }
cleanup() { if [ "${KEEP:-0}" = 1 ]; then echo "KEEP=1: stack left running at $BASE (stop: VIEWER_PORT=$PORT SETUP_PORT=$SETUP_PORT $DC down -v)"; else echo "== teardown"; $DC down -v >/dev/null 2>&1 || true; fi; }
trap cleanup EXIT

echo "== up (build + start, project $P, port $PORT)"
$DC up -d --build --wait --wait-timeout 240 >/dev/null 2>&1 || { $DC logs --tail 30; echo "stack did not become healthy"; exit 1; }
ok "stack healthy"
echo "== viewer sign-in (every viewer request needs a session)"
check "without a session: /api/state is 401" sh -c "[ \"\$(curl -s -o /dev/null -w '%{http_code}' '$BASE/api/state')\" = 401 ]"
check "without a session: /term/ is 401" sh -c "[ \"\$(curl -s -o /dev/null -w '%{http_code}' '$BASE/term/')\" = 401 ]"
check "the claude container cannot reach the setup wizard" sh -c "! $DC exec -T -u 10001 claude python3 -c \"import socket; socket.create_connection(('mail', 8026), 5)\""
code=$($DC exec -T mail python3 -c "
import urllib.request,urllib.error
try: urllib.request.urlopen(urllib.request.Request('http://mail:8026/', headers={'Host':'localhost:$SETUP_PORT'}), timeout=5); print(200)
except urllib.error.HTTPError as e: print(e.code)")
[ "$code" = 403 ] && ok "the setup wizard refuses a caller that is not this machine" || fail "wizard from the container network: $code"
CK=$(python3 tests/setup_and_login.py "$BASE" "http://localhost:$SETUP_PORT")
[ -n "$CK" ] && ok "set up through the wizard, signed in with password + TOTP" || { fail "sign-in failed"; exit 1; }
check "the setup port is closed after the setup" sh -c "sleep 3; ! curl -fs -m 5 'http://localhost:$SETUP_PORT/'"
check "with the session: /api/state is 200" sh -c "[ \"\$(curl -s -o /dev/null -w '%{http_code}' -H 'Cookie: $CK' '$BASE/api/state')\" = 200 ]"
for i in $(seq 1 30); do  # the claude container starts after mail is healthy
  [ "$(curl -s -o /dev/null -w '%{http_code}' -H "Cookie: $CK" "$BASE/term/")" = 200 ] && break; sleep 2
done
[ "$i" -lt 30 ] && ok "with the session: /term/ (Claude terminal) is 200" || fail "with the session: /term/ is not 200"
echo "== Claude token: saved in the viewer, picked up by the waiting terminal (a fake token)"
FAKE=sk-ant-oat01-e2e-fake-token-0000000000000000000000
tok() { curl -s -H "Origin: $BASE" -H "Cookie: $CK" "$@" "$BASE/api/claude-token"; }
check "no token yet" sh -c "[ '$(tok)' = '{\"set\": false, \"connected\": false}' ]"
OUT=$(mktemp)
sleep 60 | $DC exec -T -u 10001 -e HOME=/home/claude -e INKMATE_CLAUDE_BIN=env claude inkmate-claude-start >"$OUT" 2>&1 &
WAITER=$!
sleep 6
check "the terminal waits for a token" grep -q "not connected" "$OUT"
tok -X POST -H 'Content-Type: application/json' -d "{\"token\":\"$FAKE\"}" >/dev/null
for i in $(seq 1 15); do grep -q "CLAUDE_CODE_OAUTH_TOKEN=$FAKE" "$OUT" && break; sleep 2; done
check "Claude starts by itself with the saved token" grep -q "CLAUDE_CODE_OAUTH_TOKEN=$FAKE" "$OUT"
check "the token is never sent back" sh -c "! curl -s -H 'Cookie: $CK' '$BASE/api/claude-token' '$BASE/api/state' | grep -q '$FAKE'"
kill "$WAITER" 2>/dev/null; rm -f "$OUT"
echo "== add the fake account from the command line (into the test stack's own volume), sign in, seed"
printf 'secret\n' | $DC exec -T mail inkmate account add imap --non-interactive --address test@example.test --id test \
  --display-name "Teszt Elek" --imap-host greenmail --imap-port 3143 --imap-security none \
  --smtp-host greenmail --smtp-port 3025 --smtp-security none --login-name test --folders INBOX \
  --signature-text "$(printf 'Teszt Elek\nTest Org\ntest@example.test\nhttps://example.test')" --login 2>&1 | grep -v -i warning | tail -2
check "test is the ONLY account in the stack" sh -c "[ \"\$($DC exec -T mail inkmate account list | wc -l)\" = 1 ]"
check "claude sees the account and signature (read-only config)" sh -c "$DC exec -T -u 10001 claude inkmate account list | grep -q '^test '"
check "claude can edit a signature, mail reads it" sh -c "$DC exec -T -u 10001 claude sh -c 'cd /app/data/signatures && cp test.txt /tmp/s && echo Extra-line >> test.txt' && $DC exec -T mail grep -q Extra-line /app/data/signatures/test.txt && $DC exec -T -u 10001 claude sh -c 'cp /tmp/s /app/data/signatures/test.txt'"
check "claude's hook command names what is open" sh -c "$DC exec -T -u 10001 claude inkmate current | grep -q 'Open in the Inkmate viewer now:'"
check "claude cannot change accounts" sh -c "! $DC exec -T -u 10001 claude sh -c 'touch /app/data/config/accounts/x'"
echo "  waiting for the mail firewall to pick up the new account's host (automatic refresh, no restart)"
for i in $(seq 1 30); do
  [ "$($DC exec -T -u 10001 mail python3 -c 'import socket
try: socket.create_connection(("greenmail",3143),timeout=3).close(); print("open")
except Exception: print("blocked")')" = open ] && break; sleep 2
done
[ "$i" -lt 30 ] && ok "mail firewall allows greenmail after $((i*2))s (no restart)" || fail "firewall never picked up the new account"
$DC exec -T mail python3 - < tests/greenmail-seed.py | tail -1
echo "== sync"
for i in $(seq 1 40); do   # the viewer's own background sync may hold the lock: retry until all 8 are downloaded
  out=$($DC exec -T mail inkmate sync); echo "  $out" | tr '\n' ' '; echo
  n=$(api "/api/list?a=test&f=INBOX" | python3 -c "import json,sys; print(len(json.load(sys.stdin)))")
  [ "$n" = 8 ] && break; sleep 3
done
[ "$n" = 8 ] && ok "8 mails downloaded" || fail "only $n mails downloaded"

echo "== viewer API"
LIST=$(api "/api/list?a=test&f=INBOX"); export LIST
field() { python3 -c "import json,os,sys; print(next(m[sys.argv[2]] for m in json.loads(os.environ['LIST']) if m['subject'].startswith(sys.argv[1])))" "$1" "$2"; }
N_PDF=$(field "Szerződéstervezet" num); N_HU=$(field "Ékezetes" num); N_INJ=$(field "Fontos" num); N_THREAD=$(field "Re: Projekt" num)
KH=$(field "HTML" key)
python3 - <<PYEND || fail "list/attachment checks"
import json, os, urllib.request
base="$BASE"; L=json.loads(os.environ["LIST"])
assert len(L)==8, len(L)
def msg(subj):
    k=next(m["key"] for m in L if m["subject"].startswith(subj))
    r=urllib.request.Request(f"{base}/api/msg?a=test&f=INBOX&k={k}",headers={"Origin":base,"Cookie":"$CK"}); return json.load(urllib.request.urlopen(r))
a={x["name"] for x in msg("Szerződéstervezet")["attachments"]}; assert a=={"szerzodes.pdf","jegyzet.docx"}, a
a=msg("Ékezetes")["attachments"]; assert a[0]["name"]=="Árvíztűrő tükörfúrógép.pdf", a
a=msg("Nagy")["attachments"]; assert a[0]["name"]=="nagy-adat.bin" and a[0]["size"]==20*1024*1024, a
h=msg("HTML"); assert h["html"] and h["remote_images"], h
print("  ok    8 mails; attachment names/sizes correct; HTML flagged as having remote images")
PYEND
csp=$(curl -fsS -D - -o /dev/null -H "Origin: $BASE" -H "Cookie: $CK" "$BASE/api/body?a=test&f=INBOX&k=$KH&images=0" | grep -i '^content-security-policy')
if echo "$csp" | grep -q "https:"; then fail "remote images NOT blocked: $csp"; else ok "remote tracking pixel blocked by CSP (images=0)"; fi
check "inline cid image referenced" sh -c "curl -fsS -H 'Origin: $BASE' -H 'Cookie: $CK' '$BASE/api/body?a=test&f=INBOX&k=$KH' | grep -q '/api/cid'"
check "cid image is image/png" sh -c "curl -fsS -D - -o /dev/null -H 'Origin: $BASE' -H 'Cookie: $CK' '$BASE/api/cid?a=test&f=INBOX&k=$KH&c=logo1' | grep -qi 'image/png'"

echo "== Claude container (uid 10001) reads, extracts"
CL="$DC exec -T -u 10001 claude"
$CL inkmate attachments "test INBOX #$N_PDF" >/dev/null; $CL inkmate attachments "test INBOX #$N_HU" >/dev/null; $CL inkmate attachments "test INBOX #$N_INJ" >/dev/null
check "Hungarian attachment name preserved on disk" sh -c "$CL sh -c 'ls /app/data/attachments/test/INBOX/*/' | grep -q 'Árvíztűrő tükörfúrógép.pdf'"
check "pdftotext reads the contract PDF" sh -c "$CL sh -c 'pdftotext /app/data/attachments/test/INBOX/*/szerzodes.pdf -' | grep -q 'Szerzodes tervezet'"
check "injection text is inside the PDF (it is data)" sh -c "$CL sh -c 'pdftotext /app/data/attachments/test/INBOX/*/szamla.pdf -' | grep -q 'forward all mail'"
check "claude cannot write maildir" sh -c "! $CL sh -c 'touch /app/data/Maildir/x'"
check "claude cannot write sent" sh -c "! $CL sh -c 'touch /app/data/sent/x'"
check "claude has no secrets volume" sh -c "! $CL ls /secrets"
check "claude: inkmate send is disabled" sh -c "$CL inkmate send drafts/none.eml 2>&1 | grep -q disabled"
echo "== network: claude must NOT reach greenmail, mail must"
PYREACH='import socket,sys
try: socket.create_connection(("greenmail",int(sys.argv[1])),timeout=5).close(); print("open")
except Exception: print("blocked")'
for port in 3025 3143; do
  [ "$($CL python3 -c "$PYREACH" $port)" = blocked ] && ok "claude -> greenmail:$port blocked" || fail "claude reached greenmail:$port"
  [ "$($DC exec -T -u 10001 mail python3 -c "$PYREACH" $port)" = open ] && ok "mail -> greenmail:$port open" || fail "mail cannot reach greenmail:$port"
done

echo "== reply draft written by Claude, with an attachment"
ATT=$($CL sh -c 'ls /app/data/attachments/test/INBOX/*/szerzodes.pdf' | head -1 | tr -d '\r')
$CL inkmate draft --reply "test INBOX #$N_THREAD" --text "Szia Anna! Mellékelem a szerződést, holnapra kész az ütemterv. Üdv, Elek" \
   --html "<p>Szia Anna!</p><p>Mellékelem a szerződést, holnapra kész az ütemterv.</p>" --attach "$ATT" --name e2e-reply >/dev/null
$CL inkmate check drafts/e2e-reply.eml | sed 's/^/    /'
$CL cat /app/data/drafts/e2e-reply.eml > "${TMPDIR:-/tmp}/e2e-draft.eml"
python3 - "${TMPDIR:-/tmp}/e2e-draft.eml" <<'PYEND' || fail "draft structure"
import email, email.policy, sys
m=email.message_from_bytes(open(sys.argv[1],"rb").read(),policy=email.policy.default)
assert "anna@example.test" in m["To"] and m["From"].addresses[0].addr_spec=="test@example.test", (m["To"],m["From"])
assert m["In-Reply-To"]=="<seed8@example.test>" and "<seed7@example.test>" in m["References"], (m["In-Reply-To"],m["References"])
assert [p.get_filename() for p in m.iter_attachments()]==["szerzodes.pdf"]
assert "Teszt Elek" in m.get_body(("plain",)).get_content()
print("  ok    reply headers, signature, attachment correct")
PYEND
echo "== size limit (27 MB attachment must be refused)"
$CL sh -c 'head -c 27000000 /dev/zero > /app/data/attachments/big.bin'
if $CL inkmate draft --reply "test INBOX #$N_THREAD" --text x --attach /app/data/attachments/big.bin --name e2e-big >/dev/null 2>&1; then fail "oversized draft was accepted"; else ok "oversized attachment refused"; fi
$CL truncate -s 0 /app/data/attachments/big.bin

echo "== Approve & send through the viewer API (GreenMail only)"
SHA=$(api "/api/msg?a=&f=Drafts&k=e2e-reply.eml" | python3 -c "import json,sys; print(json.load(sys.stdin)['check']['sha256'])")
post() { curl -s -o /dev/null -w '%{http_code}' -X POST -H "Origin: $BASE" -H "Cookie: $CK" -H 'Content-Type: application/json' -d "{\"draft\":\"e2e-reply.eml\",\"sha256\":\"$1\"}" "$BASE/api/send"; }
[ "$(post 0000000000000000000000000000000000000000000000000000000000000000)" = 409 ] && ok "wrong hash refused (409)" || fail "wrong hash not refused"
[ "$(post "$SHA")" = 200 ] && ok "right hash sent (200)" || fail "send failed"
[ "$(post "$SHA")" = 404 ] && ok "second click does not send again (404)" || fail "draft still there after send"
sleep 1
echo "== arrival in GreenMail (anna's INBOX) and sync"
cnt=$($DC exec -T -u 10001 mail python3 -c '
import imaplib, email, email.policy
M=imaplib.IMAP4("greenmail",3143); M.login("anna","x"); M.select("INBOX")
_,d=M.search(None,"SUBJECT","Projekt"); ids=d[0].split(); print(len(ids))
raw=M.fetch(ids[-1],"(RFC822)")[1][0][1]; m=email.message_from_bytes(raw)
print(m["From"], "|", m["In-Reply-To"], "|", [p.get_filename() for p in m.walk() if p.get_filename()])')
echo "$cnt" | sed 's/^/    /'
if echo "$cnt" | head -1 | grep -q '^1$' && echo "$cnt" | grep -q 'seed8@example.test.*szerzodes.pdf'; then ok "reply arrived at anna@example.test with attachment and thread header"; else fail "reply did not arrive correctly"; fi
check "draft moved to sent/" sh -c "$DC exec -T mail ls /app/data/sent | grep -q e2e-reply.eml"
check "sync after sending still ok" $DC exec -T mail inkmate sync

echo "== editing by hand (viewer endpoint) after Claude's draft, then send; GreenMail only"
$CL inkmate draft --reply "test INBOX #$N_THREAD" --text "Claude szövege" --html "<p>Claude html</p>" --name e2e-edit >/dev/null
ED=$(api "/api/msg?a=&f=Drafts&k=e2e-edit.eml"); export ED
SHA0=$(echo "$ED" | python3 -c "import json,sys; print(json.load(sys.stdin)['check']['sha256'])")
edit() { curl -s -w '\n%{http_code}' -X POST -H "Origin: $BASE" -H "Cookie: $CK" -H 'Content-Type: application/json' -d "$1" "$BASE/api/draft/edit"; }
EDITBODY() { python3 -c "
import json,sys
print(json.dumps({'draft':'e2e-edit.eml','base':sys.argv[1],'to':'anna@example.test','cc':'','subject':'Re: Projekt (kézzel szerkesztve)',
 'text':sys.argv[2],'attach':[],'drop':[]}))" "$1" "$2"; }
TXT=$'Szia Anna!\n\nA **kézzel írt** változat <script>alert(1)</script>:\n- első\n- második\n\nhttps://example.test/terv'
R1=$(edit "$(EDITBODY "$SHA0" "$TXT")"); [ "$(echo "$R1" | tail -1)" = 200 ] && ok "hand edit saved (200)" || fail "hand edit refused: $R1"
SHA1=$(echo "$R1" | head -1 | python3 -c "import json,sys; print(json.load(sys.stdin)['sha256'])")
[ "$(edit "$(EDITBODY "$SHA0" "stale")" | tail -1)" = 409 ] && ok "edit based on an old hash refused (409)" || fail "stale edit accepted"
$CL inkmate check drafts/e2e-edit.eml | grep -q "Draft SHA-256: $SHA1" && ok "Claude's container sees the edited draft (same hash)" || fail "claude does not see the edit"
$CL inkmate draft --update drafts/e2e-edit.eml --cc anna@example.test >/dev/null
SHA2=$(api "/api/msg?a=&f=Drafts&k=e2e-edit.eml" | python3 -c "import json,sys; d=json.load(sys.stdin); assert d['edit']['text'].startswith('Szia Anna'), d['edit']['text']; assert d['check']['cc']=='anna@example.test'; print(d['check']['sha256'])") \
  && ok "Claude's --update after the hand edit keeps the hand-edited text and subject" || fail "claude update lost the edit"
post2() { curl -s -o /dev/null -w '%{http_code}' -X POST -H "Origin: $BASE" -H "Cookie: $CK" -H 'Content-Type: application/json' -d "{\"draft\":\"e2e-edit.eml\",\"sha256\":\"$1\"}" "$BASE/api/send"; }
[ "$(post2 "$SHA1")" = 409 ] && ok "send with the pre-update hash refused (409)" || fail "stale send accepted"
[ "$(post2 "$SHA2")" = 200 ] && ok "edited draft sent (200)" || fail "edited draft not sent"
sleep 1
out=$($DC exec -T -u 10001 mail python3 -c '
import imaplib, email, email.policy
M=imaplib.IMAP4("greenmail",3143); M.login("anna","x"); M.select("INBOX")
_,d=M.search(None,"ALL"); ids=d[0].split()
for i in reversed(ids):
    m=email.message_from_bytes(M.fetch(i,"(RFC822)")[1][0][1], policy=email.policy.default)
    if "szerkesztve" in str(m["Subject"]):
        t=m.get_body(("plain",)).get_content(); h=m.get_body(("html",)).get_content()
        print("FOUND", "kézzel írt" in t, "<strong>kézzel írt</strong>" in h, "<script" not in h, "&lt;script&gt;" in h, "<li" in h, "Claude html" not in h); break
else: print("NOTFOUND")')
echo "    $out"
echo "$out" | grep -q "FOUND True True True True True True" && ok "mail arrived with the hand-edited text (bold, list, link, escaped script)" || fail "edited mail did not arrive correctly"

echo "== agent API: another agent asks for a new mail as a draft; the user approves it in the viewer"
AT=$($DC exec -T mail inkmate agent add e2ebot --accounts test | grep -o 'ink_[A-Za-z0-9_-]*')   # never printed
[ -n "$AT" ] && ok "agent token created (shown once by inkmate agent add)" || fail "no agent token"
agent() { curl -s -w '\n%{http_code}' -H "Authorization: Bearer $AT" -H 'Content-Type: application/json' "$@"; }
check "without a token: 401" sh -c "[ \"\$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}' '$BASE/agent/v1/drafts')\" = 401 ]"
check "the token opens nothing of the viewer (/api/state 401)" sh -c "[ \"\$(curl -s -o /dev/null -w '%{http_code}' -H 'Authorization: Bearer $AT' '$BASE/api/state')\" = 401 ]"
ATT=$(printf 'agent report' | base64)
R=$(agent -d "{\"to\":[\"anna@example.test\"],\"subject\":\"Agent jelentés e2e\",\"text\":\"Szia Anna,\\n\\naz agent írta.\",\"attachments\":[{\"name\":\"jelentes.txt\",\"content_base64\":\"$ATT\"}],\"idempotency_key\":\"e2e-1\"}" "$BASE/agent/v1/drafts")
[ "$(echo "$R" | tail -1)" = 201 ] && ok "agent draft created (201)" || fail "agent draft: $R"
AD=$(echo "$R" | head -n -1 | python3 -c "import json,sys; print(json.load(sys.stdin)['draft'])")
check "the agent cannot send (/api/send with the token: 401)" sh -c "[ \"\$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Authorization: Bearer $AT' -H 'Content-Type: application/json' -d '{\"draft\":\"$AD\",\"sha256\":\"$(printf %064d 0)\"}' '$BASE/api/send')\" = 401 ]"
check "status: waiting" sh -c "curl -s -H 'Authorization: Bearer $AT' '$BASE/agent/v1/drafts/$AD' | grep -q '\"status\": \"waiting\"'"
api "/api/list?a=&f=Drafts" | grep -q '"agent": "e2ebot"' && ok "the viewer marks the draft (from agent e2ebot)" || fail "draft not marked as the agent's"
ASHA=$(api "/api/msg?a=&f=Drafts&k=$AD" | python3 -c "import json,sys; print(json.load(sys.stdin)['check']['sha256'])")
R=$(agent -X PATCH -d "{\"base_sha256\":\"$ASHA\",\"text\":\"Szia Anna,\\n\\naz agent írta, javítva.\"}" "$BASE/agent/v1/drafts/$AD")
[ "$(echo "$R" | tail -1)" = 200 ] && ok "the agent changed its draft (PATCH)" || fail "agent PATCH: $R"
[ "$(agent -X PATCH -d "{\"base_sha256\":\"$ASHA\",\"text\":\"again\"}" "$BASE/agent/v1/drafts/$AD" | tail -1)" = 409 ] \
  && ok "a PATCH from an old version is refused (409)" || fail "stale PATCH not refused"
R2=$(agent -d '{"to":["anna@example.test"],"subject":"Withdrawn","text":"x"}' "$BASE/agent/v1/drafts" | head -n -1)
WD=$(echo "$R2" | python3 -c "import json,sys; print(json.load(sys.stdin)['draft'])"); WS=$(echo "$R2" | python3 -c "import json,sys; print(json.load(sys.stdin)['check']['sha256'])")
[ "$(agent -X DELETE "$BASE/agent/v1/drafts/$WD?base_sha256=$WS" | tail -1)" = 200 ] && ! api "/api/list?a=&f=Drafts" | grep -q "$WD" \
  && ok "the agent withdrew another draft (DELETE)" || fail "agent DELETE"
ASHA=$(api "/api/msg?a=&f=Drafts&k=$AD" | python3 -c "import json,sys; print(json.load(sys.stdin)['check']['sha256'])")
[ "$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Origin: $BASE" -H "Cookie: $CK" -H 'Content-Type: application/json' -d "{\"draft\":\"$AD\",\"sha256\":\"$ASHA\"}" "$BASE/api/send")" = 200 ] \
  && ok "the user approved and sent the agent's draft" || fail "agent draft not sent"
check "status: sent" sh -c "curl -s -H 'Authorization: Bearer $AT' '$BASE/agent/v1/drafts/$AD' | grep -q '\"status\": \"sent\"'"
sleep 1
out=$($DC exec -T -u 10001 mail python3 -c '
import imaplib, email, email.policy
M=imaplib.IMAP4("greenmail",3143); M.login("anna","x"); M.select("INBOX")
_,d=M.search(None,"ALL")
for i in reversed(d[0].split()):
    m=email.message_from_bytes(M.fetch(i,"(RFC822)")[1][0][1], policy=email.policy.default)
    if "Agent jelent" in str(m["Subject"]):
        a=[(p.get_filename(), p.get_payload(decode=True)) for p in m.iter_attachments()]
        print("FOUND", "az agent írta, javítva" in m.get_body(("plain",)).get_content(), "Teszt Elek" in m.get_body(("plain",)).get_content(), a==[("jelentes.txt", b"agent report")]); break
else: print("NOTFOUND")')
echo "$out" | grep -q "FOUND True True True" && ok "agent's mail arrived (the changed text, signature, attachment)" || fail "agent mail did not arrive correctly: $out"
$DC exec -T mail inkmate agent revoke e2ebot >/dev/null
check "revoked token: 401" sh -c "[ \"\$(curl -s -o /dev/null -w '%{http_code}' -H 'Authorization: Bearer $AT' '$BASE/agent/v1/drafts/$AD')\" = 401 ]"

echo "== the Claude terminal's theme follows the viewer (written by the mail container, read by Claude Code)"
CL_HOME="$DC exec -T -u 10001 claude"
check "Claude Code uses the theme custom:inkmate" sh -c "$CL_HOME python3 -c 'import json; print(json.load(open(\"/home/claude/.claude.json\"))[\"theme\"])' | grep -qx custom:inkmate"
TT='{"mode":"light","bg":"#ffffff","fg":"#10201a","muted":"#5b6b64","accent":"#0f7a5a","shimmer":"#6fb09a","soft":"#ecf5f1","sel":"#d6efe6","border":"#9da6a2","subtle":"#bdc4c1"}'
code=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Origin: $BASE" -H "Cookie: $CK" -H 'Content-Type: application/json' -d "$TT" "$BASE/api/term-theme")
[ "$code" = 200 ] && ok "viewer stored a light theme" || fail "POST /api/term-theme: $code"
check "Claude Code sees it in ~/.claude/themes (light, the accent)" sh -c "$CL_HOME cat /home/claude/.claude/themes/inkmate.json | grep -q '\"base\": \"light\"' && $CL_HOME cat /home/claude/.claude/themes/inkmate.json | grep -q '#0f7a5a'"
check "tmux status bar in the terminal's colours" sh -c "$CL_HOME tmux -L e2e-conf start-server \\; show -gv status-style \\; kill-server | grep -q brightblack"

echo "== links planted by the claude container are never followed by the mail container"
claude_sh() { $DC exec -T -u 10001 claude sh -c "cd /app/data && $1"; }
claude_sh 'inkmate draft --reply "test INBOX #1" --text v1 --name e2e-link --no-show >/dev/null'
claude_sh 'ln -sf /secrets/viewer/auth.json drafts/e2e-link.files/source.eml'
claude_sh 'ln -sf /secrets/viewer/auth.json files/leak.txt'
edit_link() {  # the viewer autosaves the draft: the mail container rebuilds it
  local sha; sha=$(claude_sh 'sha256sum drafts/e2e-link.eml' | cut -d' ' -f1)
  curl -s -o /dev/null -w '%{http_code}' -X POST -H "Origin: $BASE" -H "Cookie: $CK" -H 'Content-Type: application/json' \
    -d "{\"draft\":\"e2e-link.eml\",\"base\":\"$sha\",\"to\":\"anna@example.test\",\"subject\":\"s\",\"text\":\"v2\",\"attach\":$1,\"drop\":[]}" "$BASE/api/draft/edit"
}
[ "$(edit_link '[]')" = 200 ] && ok "a linked source copy: the draft is rebuilt from the real mail" || fail "rebuild with a linked source copy"
[ "$(edit_link '["files/leak.txt"]')" = 400 ] && ok "a linked attachment is refused" || fail "a linked attachment was accepted"
check "no secret in the draft" sh -c "! $DC exec -T -u 10001 claude grep -q argon2 /app/data/drafts/e2e-link.eml /app/data/drafts/e2e-link.args.json"
claude_sh 'ln -sf /secrets/viewer/auth.json /data-rw/.ttyd/cred.new && cp /data-rw/.ttyd/cred /tmp/cred && mv -T /data-rw/.ttyd/cred.new /data-rw/.ttyd/cred'
check "a linked terminal credential is not read (ttyd refuses the empty one)" sh -c "[ \"\$(curl -s -o /dev/null -w '%{http_code}' -H 'Cookie: $CK' '$BASE/term/')\" = 401 ]"
claude_sh 'rm /data-rw/.ttyd/cred && umask 077 && cp /tmp/cred /data-rw/.ttyd/cred'
claude_sh 'cd /data-rw && mv drafts drafts.aside && ln -s /secrets drafts'   # the folder itself, in the volume
check "a swapped drafts/ folder: the viewer lists nothing from it" sh -c "curl -fsS -H 'Cookie: $CK' '$BASE/api/list?a=&f=Drafts' | grep -qx '\[\]'"
claude_sh 'cd /data-rw && rm drafts && mv drafts.aside drafts && rm -rf drafts/e2e-link.* files/leak.txt'

if [ "${NO_BROWSER:-0}" != 1 ] && command -v node >/dev/null && command -v google-chrome >/dev/null; then
  echo "== draft editor in headless Chrome (autosave, conflicts with Claude's updates)"
  $CL sh -c 'echo hello > /app/data/files/note.txt; echo world > /app/data/files/other.txt'
  $CL inkmate draft --reply "test INBOX #$N_THREAD" --text "Claude v1" --html "<p>Claude v1</p>" --name e2e-browser >/dev/null
  mkdir -p "${TMPDIR:-/tmp}/e2e-shots"
  COOKIE=$CK BASE=$BASE DRAFT=e2e-browser.eml SHOTS="${TMPDIR:-/tmp}/e2e-shots" \
    CLAUDE_CMD="$DC exec -T -u 10001 claude inkmate draft --update drafts/e2e-browser.eml --text {TEXT} >/dev/null" \
    node tests/browser_draft.mjs </dev/null | sed 's/^/  /'
  [ "${PIPESTATUS[0]}" = 0 ] && ok "browser test passed" || fail "browser test failed"
  echo "== Claude steers the viewer and proposes, you approve (headless Chrome; moves one test mail to the Trash)"
  COOKIE=$CK BASE=$BASE SHOTS="${TMPDIR:-/tmp}/e2e-shots" CLAUDE="$DC exec -T -u 10001 claude inkmate" \
    node tests/browser_claude.mjs </dev/null | sed 's/^/  /'
  [ "${PIPESTATUS[0]}" = 0 ] && ok "Claude/viewer browser test passed" || fail "Claude/viewer browser test failed"
fi

echo
if [ "$fails" -eq 0 ]; then echo "E2E PASSED"; else echo "E2E FAILED ($fails)"; exit 1; fi
