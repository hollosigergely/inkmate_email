#!/bin/bash
# End-to-end test of the stack against a fake mail server (GreenMail). Sends mail ONLY inside the test stack
# (project "inkmate-test", own volumes, own port, fake account test@example.test on the greenmail container).
#   tests/greenmail_e2e.sh            run everything, tear down with `down -v`
#   KEEP=1 tests/greenmail_e2e.sh     leave the test stack running afterwards (for the manual Claude test)
set -uo pipefail
cd "$(dirname "$0")/.."
P=inkmate-test; PORT=${TEST_PORT:-8045}; export VIEWER_PORT=$PORT
[ "$P" != inkmate ] || { echo "refusing to run on the real project"; exit 2; }
DC="docker compose -p $P -f docker-compose.yml -f docker-compose.test.yml"
BASE="http://localhost:$PORT"
fails=0
ok()   { echo "  ok    $*"; }
fail() { echo "  FAIL  $*"; fails=$((fails + 1)); }
check() { local d=$1; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else fail "$d"; fi; }
api()  { curl -fsS -H "Origin: $BASE" "$BASE$1"; }
cleanup() { if [ "${KEEP:-0}" = 1 ]; then echo "KEEP=1: stack left running at $BASE (stop: VIEWER_PORT=$PORT $DC down -v)"; else echo "== teardown"; $DC down -v >/dev/null 2>&1 || true; fi; }
trap cleanup EXIT

echo "== up (build + start, project $P, port $PORT)"
$DC up -d --build --wait --wait-timeout 240 >/dev/null 2>&1 || { $DC logs --tail 30; echo "stack did not become healthy"; exit 1; }
ok "stack healthy"
echo "== add the fake account from the command line (into the test stack's own volume), sign in, seed"
printf 'secret\n' | $DC exec -T mail inkmate account add imap --non-interactive --address test@example.test --id test \
  --display-name "Teszt Elek" --imap-host greenmail --imap-port 3143 --imap-security none \
  --smtp-host greenmail --smtp-port 3025 --smtp-security none --login-name test --folders INBOX \
  --signature-text "$(printf 'Teszt Elek\nTest Org\ntest@example.test\nhttps://example.test')" --login 2>&1 | grep -v -i warning | tail -2
check "test is the ONLY account in the stack" sh -c "[ \"\$($DC exec -T mail inkmate account list | wc -l)\" = 1 ]"
check "claude sees the account and signature (read-only config)" sh -c "$DC exec -T -u 10001 claude inkmate account list | grep -q '^test '"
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
    r=urllib.request.Request(f"{base}/api/msg?a=test&f=INBOX&k={k}",headers={"Origin":base}); return json.load(urllib.request.urlopen(r))
a={x["name"] for x in msg("Szerződéstervezet")["attachments"]}; assert a=={"szerzodes.pdf","jegyzet.docx"}, a
a=msg("Ékezetes")["attachments"]; assert a[0]["name"]=="Árvíztűrő tükörfúrógép.pdf", a
a=msg("Nagy")["attachments"]; assert a[0]["name"]=="nagy-adat.bin" and a[0]["size"]==20*1024*1024, a
h=msg("HTML"); assert h["html"] and h["remote_images"], h
print("  ok    8 mails; attachment names/sizes correct; HTML flagged as having remote images")
PYEND
csp=$(curl -fsS -D - -o /dev/null -H "Origin: $BASE" "$BASE/api/body?a=test&f=INBOX&k=$KH&images=0" | grep -i '^content-security-policy')
if echo "$csp" | grep -q "https:"; then fail "remote images NOT blocked: $csp"; else ok "remote tracking pixel blocked by CSP (images=0)"; fi
check "inline cid image referenced" sh -c "curl -fsS -H 'Origin: $BASE' '$BASE/api/body?a=test&f=INBOX&k=$KH' | grep -q '/api/cid'"
check "cid image is image/png" sh -c "curl -fsS -D - -o /dev/null -H 'Origin: $BASE' '$BASE/api/cid?a=test&f=INBOX&k=$KH&c=logo1' | grep -qi 'image/png'"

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
post() { curl -s -o /dev/null -w '%{http_code}' -X POST -H "Origin: $BASE" -H 'Content-Type: application/json' -d "{\"draft\":\"e2e-reply.eml\",\"sha256\":\"$1\"}" "$BASE/api/send"; }
[ "$(post 0000000000000000000000000000000000000000000000000000000000000000)" = 409 ] && ok "wrong hash refused (409)" || fail "wrong hash not refused"
[ "$(post "$SHA")" = 200 ] && ok "right hash sent (200)" || fail "send failed"
[ "$(post "$SHA")" = 404 ] && ok "second click does not send again (404)" || fail "draft still there after send"
sleep 1
echo "== arrival in GreenMail (anna's INBOX) and sync"
cnt=$($DC exec -T -u 10001 mail python3 -c '
import imaplib, email
M=imaplib.IMAP4("greenmail",3143); M.login("anna","x"); M.select("INBOX")
_,d=M.search(None,"SUBJECT","Projekt"); ids=d[0].split(); print(len(ids))
raw=M.fetch(ids[-1],"(RFC822)")[1][0][1]; m=email.message_from_bytes(raw)
print(m["From"], "|", m["In-Reply-To"], "|", [p.get_filename() for p in m.walk() if p.get_filename()])')
echo "$cnt" | sed 's/^/    /'
if echo "$cnt" | head -1 | grep -q '^1$' && echo "$cnt" | grep -q 'seed8@example.test.*szerzodes.pdf'; then ok "reply arrived at anna@example.test with attachment and thread header"; else fail "reply did not arrive correctly"; fi
check "draft moved to sent/" sh -c "$DC exec -T mail ls /app/data/sent | grep -q e2e-reply.eml"
check "sync after sending still ok" $DC exec -T mail inkmate sync

echo
if [ "$fails" -eq 0 ]; then echo "E2E PASSED"; else echo "E2E FAILED ($fails)"; exit 1; fi
