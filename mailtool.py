#!/usr/bin/env python3
"""Microsoft (Outlook.com / Microsoft 365) mail helper.

  ./mailtool.py login              one-time OAuth2 sign-in in your browser (device code)
  ./mailtool.py sync [--days N]    download-only IMAP sync into ./Maildir (never changes the server)
  ./mailtool.py send drafts/x.eml  send one prepared message via SMTP, then move it to ./sent
  ./mailtool.py list [FOLDER] [-n N]   list the newest mails of a local folder (default INBOX)
  ./mailtool.py show NUM [FOLDER]      read one mail as plain text (NUM from list)
  ./mailtool.py serve [--port 8025]    local read-only web viewer, syncs every 2 minutes

The OAuth2 refresh token is kept only in the system keyring (secret-tool), never in a file.
"""
import argparse, email, email.utils, fcntl, imaplib, json, mailbox, smtplib, ssl, subprocess, sys, time
import urllib.error, urllib.parse, urllib.request
from email import policy
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CFG = json.loads((ROOT / "config" / "account.json").read_text())
SCOPES = ("offline_access https://outlook.office.com/IMAP.AccessAsUser.All "
          "https://outlook.office.com/SMTP.Send")
AUTH = f"https://login.microsoftonline.com/{CFG['tenant']}/oauth2/v2.0"
KEY = ["service", "hte-mail", "user", CFG["email"]]
TLS = ssl.create_default_context()
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def post(url, data):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode())
    try:
        with urllib.request.urlopen(req, context=TLS) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return json.load(e)


def store_refresh(token):
    subprocess.run(["secret-tool", "store", "--label=HTE mail (Microsoft OAuth2 token)", *KEY],
                   input=token.encode(), check=True)


def load_refresh():
    r = subprocess.run(["secret-tool", "lookup", *KEY], capture_output=True)
    if r.returncode or not r.stdout:
        sys.exit("No token in keyring: run ./mailtool.py login first")
    return r.stdout.decode().strip()


def login(_args):
    d = post(f"{AUTH}/devicecode", {"client_id": CFG["client_id"], "scope": SCOPES})
    if "device_code" not in d:
        sys.exit(f"Error: {d.get('error_description', d)}")
    print(d["message"], flush=True)
    interval = d.get("interval", 5)
    while True:
        time.sleep(interval)
        t = post(f"{AUTH}/token", {"grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                                   "client_id": CFG["client_id"], "device_code": d["device_code"]})
        if "access_token" in t:
            break
        if t.get("error") == "slow_down":
            interval += 5
        elif t.get("error") != "authorization_pending":
            sys.exit(f"Login failed: {t.get('error_description', t)}")
    store_refresh(t["refresh_token"])
    print("Logged in; token saved in the keyring.")


def access_token():
    t = post(f"{AUTH}/token", {"grant_type": "refresh_token", "client_id": CFG["client_id"],
                               "refresh_token": load_refresh(), "scope": SCOPES})
    if "access_token" not in t:
        sys.exit(f"Token refresh failed, run login again: {t.get('error_description', t)}")
    if t.get("refresh_token"):
        store_refresh(t["refresh_token"])
    return t["access_token"]


def xoauth2(token):
    return f"user={CFG['email']}\x01auth=Bearer {token}\x01\x01"


def sync(args):
    (ROOT / "Maildir").mkdir(exist_ok=True)
    lock = open(ROOT / "Maildir" / ".sync.lock", "w")  # one sync at a time (CLI and web viewer)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Another sync is running; skipped")
        return
    token = access_token()
    M = imaplib.IMAP4_SSL(CFG["imap_host"], ssl_context=TLS)
    M.authenticate("XOAUTH2", lambda _: xoauth2(token).encode())
    state_file = ROOT / "Maildir" / ".state.json"
    state_file.parent.mkdir(exist_ok=True)
    state = json.loads(state_file.read_text()) if state_file.exists() else {}

    def save():
        state_file.write_text(json.dumps(state, indent=1))

    for folder in CFG["folders"]:
        typ, _ = M.select(f'"{folder}"', readonly=True)  # read-only: nothing is changed on the server
        if typ != "OK":
            print(f"{folder}: cannot open, skipped")
            continue
        uidv = M.response("UIDVALIDITY")[1][0].decode()
        st = state.get(folder)
        if not st or st["uidvalidity"] != uidv:
            st = {"uidvalidity": uidv, "last_uid": 0}
        if st["last_uid"]:
            _, data = M.uid("SEARCH", None, f"UID {st['last_uid'] + 1}:*")
        elif args.days:
            t = time.gmtime(time.time() - args.days * 86400)
            _, data = M.uid("SEARCH", None, "SINCE", f"{t.tm_mday}-{MONTHS[t.tm_mon - 1]}-{t.tm_year}")
        else:
            _, data = M.uid("SEARCH", None, "ALL")
        uids = sorted(int(u) for u in data[0].split() if int(u) > st["last_uid"])
        box = mailbox.Maildir(ROOT / "Maildir" / folder.replace("/", "_"), create=True)
        for i, uid in enumerate(uids, 1):
            _, resp = M.uid("FETCH", str(uid), "(FLAGS BODY.PEEK[])")
            part = next(p for p in resp if isinstance(p, tuple))
            msg = mailbox.MaildirMessage(part[1])
            if b"\\Seen" in imaplib.ParseFlags(part[0]):
                msg.set_subdir("cur")
                msg.add_flag("S")
            box.add(msg)
            st["last_uid"] = uid
            state[folder] = st
            if i % 50 == 0:
                save()
                print(f"{folder}: {i}/{len(uids)}", flush=True)
        state[folder] = st
        save()
        print(f"{folder}: {len(uids)} new")
    M.logout()


def send(args):
    path = Path(args.file)
    msg = email.message_from_bytes(path.read_bytes(), policy=policy.default)
    name, addr = email.utils.parseaddr(str(msg["From"] or ""))
    if not msg["From"] or (not name and addr.lower() == CFG["email"].lower()):
        del msg["From"]  # add the display name from the config to a bare address
        msg["From"] = email.utils.formataddr((CFG.get("name", ""), CFG["email"]))
    if "Content-Type" not in msg:  # plain draft: declare UTF-8 so accents arrive intact
        msg.set_content(msg.get_payload(decode=True).decode("utf-8"))
    if not msg["Date"]:
        msg["Date"] = email.utils.formatdate(localtime=True)
    if not msg["Message-ID"]:
        msg["Message-ID"] = email.utils.make_msgid(domain=CFG["email"].split("@")[1])
    token = access_token()
    import base64
    with smtplib.SMTP(CFG["smtp_host"], 587) as s:
        s.ehlo()
        s.starttls(context=TLS)
        s.ehlo()  # re-identify after TLS, or the session is not treated as authenticated
        code, resp = s.docmd("AUTH", "XOAUTH2 " + base64.b64encode(xoauth2(token).encode()).decode())
        if code == 334:  # error challenge; send an empty line to get the final status
            code, resp = s.docmd("")
        if code != 235:
            sys.exit(f"SMTP auth failed: {code} {resp.decode(errors='replace')}")
        s.send_message(msg)
    (ROOT / "sent" / path.name).write_bytes(msg.as_bytes())
    path.unlink()
    print(f"Sent: {msg['Subject']} -> {msg['To']}")


p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
sub = p.add_subparsers(dest="cmd", required=True)
sub.add_parser("login").set_defaults(fn=login)
s = sub.add_parser("sync")
s.add_argument("--days", type=int, help="first sync only: download just the last N days")
s.set_defaults(fn=sync)
s = sub.add_parser("send")
s.add_argument("file")
s.set_defaults(fn=send)


def scopes(_args):
    import base64
    tok = access_token()
    payload = tok.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    claims = json.loads(base64.urlsafe_b64decode(payload))
    print("scopes in token (scp):", claims.get("scp", "<none>"))
    print("audience (aud):", claims.get("aud", "<none>"))


sub.add_parser("scopes").set_defaults(fn=scopes)


def load(folder):
    """Messages of a local folder, oldest first: [(key, flags, parsed message)]."""
    box = mailbox.Maildir(ROOT / "Maildir" / folder, create=False)
    items = []
    for key in box.iterkeys():
        msg = email.message_from_bytes(box.get_bytes(key), policy=policy.default)
        try:
            ts = email.utils.parsedate_to_datetime(msg["Date"]).timestamp()
        except (TypeError, ValueError):
            ts = 0
        items.append((ts, key, box.get_flags(key), msg))
    items.sort(key=lambda i: (i[0], i[1]))  # same order (and numbers) as the web viewer
    return [(k, f, m) for _, k, f, m in items]


def html_to_text(html):
    from html.parser import HTMLParser

    class P(HTMLParser):
        def __init__(self):
            super().__init__()
            self.out, self.skip = [], 0  # per instance: a class-level list would grow across calls

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style"):
                self.skip += 1
            elif tag in ("br", "p", "div", "tr", "li", "h1", "h2", "h3", "table"):
                self.out.append("\n")

        def handle_endtag(self, tag):
            if tag in ("script", "style"):
                self.skip -= 1

        def handle_data(self, data):
            if not self.skip:
                self.out.append(data)

    p = P()
    p.feed(html)
    lines = [" ".join(l.split()) for l in "".join(p.out).splitlines()]
    text = "\n".join(lines)
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text.strip()


def list_cmd(args):
    items = load(args.folder)
    start = max(0, len(items) - args.n)
    for i, (_, flags, m) in enumerate(items[start:], start + 1):
        when = email.utils.parsedate_to_datetime(m["Date"]).strftime("%Y-%m-%d %H:%M") if m["Date"] else "?"
        name, addr = email.utils.parseaddr(str(m["From"] or ""))
        mark = " " if "S" in flags else "*"
        print(f"{i:>4} {mark} {when}  {(name or addr)[:26]:<26}  {str(m['Subject'] or '')[:70]}")
    print(f"({len(items)} in {args.folder}; * = unread at download time)")


def show(args):
    items = load(args.folder)
    if not 1 <= args.num <= len(items):
        sys.exit(f"No message {args.num} in {args.folder} (1..{len(items)})")
    m = items[args.num - 1][2]
    for h in ("Date", "From", "To", "Cc", "Subject"):
        if m[h]:
            print(f"{h}: {m[h]}")
    print()
    body = m.get_body(preferencelist=("plain", "html"))
    if body is None:
        print("(no text body)")
    elif body.get_content_type() == "text/html":
        print(html_to_text(body.get_content()))
    else:
        print(body.get_content().strip())
    files = [p.get_filename() for p in m.iter_attachments() if p.get_filename()]
    if files:
        print("\nAttachments:", ", ".join(files))


def serve(args):
    import webview
    webview.main(args.port, args.interval)


s = sub.add_parser("serve", help="local read-only web viewer with automatic sync")
s.add_argument("--port", type=int, default=8025)
s.add_argument("--interval", type=int, default=120, help="seconds between syncs (default 120)")
s.set_defaults(fn=serve)
s = sub.add_parser("list", help="list mails in a local folder")
s.add_argument("folder", nargs="?", default="INBOX")
s.add_argument("-n", type=int, default=20, help="how many of the newest (default 20)")
s.set_defaults(fn=list_cmd)
s = sub.add_parser("show", help="read one mail as text")
s.add_argument("num", type=int, help="number from the list")
s.add_argument("folder", nargs="?", default="INBOX")
s.set_defaults(fn=show)
if __name__ == "__main__":  # importable by webview.py without running a command
    a = p.parse_args()
    a.fn(a)
