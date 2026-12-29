#!/usr/bin/env python3
"""Local web viewer for the downloaded mail of all accounts. Started by the mail container (`inkmate serve`).

- Binds 127.0.0.1 by default (0.0.0.0 only inside the container, where compose publishes it on
  127.0.0.1) and accepts only the allowed Host headers (DNS-rebinding protection).
- Runs `inkmate.py sync` every --interval seconds (that sync is read-only on the server), and keeps one read-only
  IMAP IDLE connection per account to its INBOX (push): a new mail there is synced within seconds.
- Every request needs a session: password + TOTP (viewerauth.py). A fresh install is set up by a wizard on a second,
  time-limited port that compose publishes on the host's loopback only.
- The ONLY way to send from here is the "Approve & send" button: POST /api/send with the SHA-256
  of the draft the browser was shown; the server re-hashes the draft and sends only if identical.
- Opening a mail marks it read, here and on the mail server. A mail Claude asks the viewer to show stays unread.
- Claude steers what the viewer shows (inkmate ui: GET /api/ui waits for its requests) and proposes changes to mails
  (inkmate propose); only the signed-in user's Approve (POST /api/proposal/approve with the proposal's SHA-256 and the
  ticked mails) carries a proposal out.
- /term/ proxies the Claude terminal (ttyd in the other container) and adds its credential.
"""
import email, email.utils, fcntl, hashlib, hmac, json, os, re, secrets, select, socket, stat, subprocess, sys, threading, time, unicodedata
from email import policy
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import inkmate
import viewerauth

ROOT, CODE = inkmate.ROOT, inkmate.CODE
DRAFTS = "Drafts"
STARRED = "Starred"  # the viewer's list of every starred mail (all accounts and folders), not a mail folder
INDEX = CODE / "web" / "index.html"
# icons served from web/ (fixed list, nothing else from the folder is reachable)
STATIC = {"/favicon.svg": "image/svg+xml", "/favicon-32.png": "image/png", "/icon-180.png": "image/png",
          "/icon-512.png": "image/png"}
MAX_UPLOAD = inkmate.MAX_ATTACH
REMOTE = re.compile(r"""(?:src|background)\s*=\s*["']?\s*(?:https?:)?//|url\(\s*["']?\s*(?:https?:)?//""", re.I)
URL = re.compile(r"https?://[^\s<>&\"']+")
SEND_LOCK = threading.Lock()  # one send at a time: a double click cannot send twice
PROPOSAL_LOCK = threading.Lock()  # one decision on a proposal at a time
SELECTION = "Selection"  # the viewer's list of the mails of one selection or proposal of Claude's (not a mail folder)
DRAFT_LOCK = threading.Lock()  # an edit and a send of drafts never run at the same time

_cache, _lock = {}, threading.Lock()


def accts():
    return inkmate.accounts()


def acct_of(a):
    try:
        return accts()[a]
    except KeyError:
        raise KeyError(a)


# ---------- reading the local folders ----------

def files_of(a, folder):
    """[(key, path, flags)] of one folder, straight from disk. Keys match mailbox.Maildir's."""
    if folder == DRAFTS:
        return [(p.name, p, "S") for p in inkmate.list_files(ROOT / "drafts", ".eml")]
    acct = acct_of(a)
    if folder not in acct.local_folders:
        raise KeyError(folder)
    return inkmate.maildir_entries(acct.dir / folder)


def find(a, folder, key):
    if folder != DRAFTS:
        acct = acct_of(a)
        if folder not in acct.local_folders:
            raise KeyError(folder)
        r = inkmate.Folder(acct, folder).find(key)  # from the index, no directory scan
        if r is None:
            raise KeyError(key)
        return r
    for k, p, f in files_of(a, folder):
        if k == key:
            return p, f
    raise KeyError(key)


def parse(path):
    return email.message_from_bytes(inkmate.read_file(path), policy=policy.default)


def hdr(m, name):
    try:
        return str(m[name] or "")
    except Exception:
        return ""


def content(part):
    try:
        return part.get_content()
    except Exception:  # unknown charset or broken encoding
        return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")


def draft_summary(key, path):
    """A draft's list entry (drafts change, so they are cached by mtime, not in the folder index)."""
    st = inkmate.file_stat(path)
    if st is None:
        raise FileNotFoundError(path)
    ck = (str(path), st.st_mtime_ns)
    with _lock:
        if ck in _cache:
            return _cache[ck]
    s = inkmate.summarize(path)
    try:
        agent = json.loads(inkmate.read_text(path.with_suffix(".args.json"))).get("agent")
    except (OSError, ValueError):
        agent = None
    s.update(key=key, unread=False, ts=s["ts"] or st.st_mtime, agent=agent,
             text=fold(" ".join([s["frm_all"], s["rcpt_all"], s["subject"], s["body"]])))
    with _lock:
        _cache[ck] = s
    return s


def numbered(a, folder, q=""):
    """Messages oldest first with their 1-based number (the same NUM as `inkmate show`), only those matching q.
    Account folders come from inkmate's SQLite index (each mail parsed once) and its full-text search; drafts (few,
    they change) are read directly."""
    if folder == DRAFTS:
        items = sorted((draft_summary(k, p) for k, p, _ in files_of(a, folder)), key=lambda s: (s["ts"], s["key"]))
        items = [{**s, "num": n} for n, s in enumerate(items, 1)]
        words = fold(q).split()
        items = [s for s in items if all(w in s["text"] for w in words)]
    else:
        acct = acct_of(a)
        if folder not in acct.local_folders:
            raise KeyError(folder)
        items = [{**i, "unread": "S" not in i["flags"], "starred": "F" in i["flags"]}
                 for i in inkmate.folder_rows(acct, folder)]
        if q.strip():
            try:
                keys = inkmate.search_keys(acct, folder, q)
            except ValueError:  # e.g. a half-typed date in after:
                keys = set()
            items = [i for i in items if i["key"] in keys]
    return [{"key": s["key"], "ts": s["ts"], "from": s["from"], "to": s["to"], "subject": s["subject"],
             "snippet": s["snippet"], "unread": s["unread"], "starred": s.get("starred", False), "att": s["att"],
             "num": s["num"], "agent": s.get("agent")} for s in items]


def num_of(a, folder, key):
    """NUM of one mail (0 if gone), without building the whole list."""
    if folder == DRAFTS:
        return next((s["num"] for s in numbered(a, folder) if s["key"] == key), 0)
    acct = acct_of(a)
    if folder not in acct.local_folders:
        raise KeyError(folder)
    return inkmate.Folder(acct, folder).num_of(key)


def thread_of(a, folder, key):
    """The conversation of one mail (oldest first), for the reader's small "Conversation" box; [] if it is alone."""
    if folder == DRAFTS:
        return []
    acct = acct_of(a)
    if folder not in acct.local_folders:
        raise KeyError(folder)
    return [{"account": i["account"], "folder": i["folder"], "key": i["key"], "num": i["num"], "ts": i["ts"],
             "from": i["from"], "to": i["to"], "subject": i["subject"], "snippet": i["snippet"][:140], "att": i["att"],
             "unread": "S" not in i["flags"], "current": i["current"]} for i in inkmate.thread(acct, folder, key)]


_contacts = {"key": None, "list": []}


def fold(s):
    """Lowercase without accents: 'Kovács' -> 'kovacs', so typing without accents finds it too."""
    return "".join(c for c in unicodedata.normalize("NFKD", s.lower()) if not unicodedata.combining(c))


def contact_list():
    """Everyone in the downloaded mail (From/To/Cc), except my own accounts, ranked: people I wrote to count most,
    then people who wrote to me; recent before old. From the account indexes; cached until they change."""
    accs = list(accts().values())
    key = []
    for acct in accs:
        try:
            st = (acct.dir / inkmate.INDEX_DB).stat()
            key.append((acct.id, st.st_mtime_ns, st.st_size))
        except OSError:
            key.append((acct.id, None, None))
    with _lock:
        if _contacts["key"] == key:
            return _contacts["list"]
    out = inkmate.address_book(accs)
    for c in out:
        c["words"] = [fold(w) for w in re.split(r"[\s.@_+-]+", f"{c['name']} {c['addr']}") if w]
        c["full"] = fold(f"{c['name']} {c['addr']}")
    with _lock:
        _contacts.update(key=key, list=out)
    return out


def contacts(q, limit=8):
    """Address suggestions for what was typed: a word of the name or address starts with it (accents ignored)."""
    q = fold(q.strip())
    if len(q) < 2:
        return []
    hits = [c for c in contact_list() if c["full"].startswith(q) or c["addr"].startswith(q)
            or any(w.startswith(q) for w in c["words"]) or (" " in q and q in c["full"])]
    return [{"name": c["name"], "addr": c["addr"], "display": readable_addr(c["name"], c["addr"])} for c in hits[:limit]]


def readable_addr(name, addr):
    """'Kovács Anna <anna@x>' as a person types it (formataddr would encode the accents); quoted if needed."""
    name = " ".join(name.replace('"', "").replace("\\", "").split())
    if not name:
        return addr
    return f'"{name}" <{addr}>' if re.search(r'[,;:<>@()\[\]]', name) else f"{name} <{addr}>"


def listing(a, folder, q=""):
    if a == "*" and folder == STARRED:  # every starred mail, all accounts and folders, merged by date
        out = []
        for acct in accts().values():
            for f in acct.local_folders:
                if (acct.dir / f).is_dir():
                    out += [{**s, "account": acct.id, "folder": f} for s in numbered(acct.id, f, q) if s["starred"]]
        out.sort(key=lambda s: (s["ts"], s["key"]))
        return out
    if a == "*":  # all inboxes: every account's INBOX, merged by date
        out = []
        for acct in accts().values():
            if "INBOX" in acct.local_folders and (acct.dir / "INBOX").is_dir():
                out += [{**s, "account": acct.id, "folder": "INBOX"} for s in numbered(acct.id, "INBOX", q)]
        out.sort(key=lambda s: (s["ts"], s["key"]))
        return out
    return [{**s, "account": a, "folder": folder} for s in numbered(a, folder, q)]


VIEWABLE = ((b"%PDF-", "application/pdf"), (b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
            (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"))


def viewable_type(data):
    """The type an attachment may be shown as in a browser tab, judged ONLY by its first bytes (never by its name or
    the type the sender declared): PDF, PNG, JPEG, GIF, WebP. Anything else (also SVG, HTML) -> None = download only."""
    for magic, ctype in VIEWABLE:
        if data.startswith(magic):
            return ctype
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def message(a, folder, key):
    path, flags = find(a, folder, key)
    m = parse(path)
    num = num_of(a, folder, key)
    atts = []
    for i, part in enumerate(m.iter_attachments()):
        data = part.get_payload(decode=True) or b""
        atts.append({"i": i, "name": part.get_filename() or f"attachment-{i + 1}",
                     "type": part.get_content_type(), "size": len(data), "view": viewable_type(data) is not None})
    try:
        b = m.get_body(preferencelist=("html", "plain"))
    except Exception:
        b = None
    is_html = b is not None and b.get_content_type() == "text/html"
    out = {"key": key, "num": num, "account": a, "folder": folder, "unread": "S" not in flags,
           "headers": {h: hdr(m, h) for h in ("Subject", "From", "To", "Cc", "Date", "In-Reply-To")
                       if hdr(m, h)},
           "attachments": atts, "html": is_html, "starred": "F" in flags,
           "remote_images": bool(is_html and REMOTE.search(content(b)))}
    if folder == DRAFTS:
        data = inkmate.read_file(path)
        out["check"] = inkmate.check_data(data, path.name)
        out["edit"] = inkmate.draft_view(path)
    return out


# Inline images (cid:) of a mail body. The body is shown in a sandboxed iframe: a document without an origin of its
# own, so its image requests are cross-site and the browser does not send the SameSite=Strict session cookie. The
# body (served only with a session) therefore links each inline image with a signature that opens exactly that one
# image of that one mail, for CID_TTL seconds; the key is new at every start (an open mail reloads its body).
CID_KEY = secrets.token_bytes(32)
CID_TTL = 12 * 3600


def cid_sig(a, folder, key, cid, exp):
    return hmac.new(CID_KEY, "\n".join((a, folder, key, cid, str(exp))).encode(), hashlib.sha256).hexdigest()


def cid_url(a, folder, key, cid):
    exp = int(time.time()) + CID_TTL
    return (f"/api/cid?a={quote(a)}&f={quote(folder)}&k={quote(key)}&c={quote(cid)}"
            f"&e={exp}&t={cid_sig(a, folder, key, cid, exp)}")


def cid_signed(q):
    """True for an /api/cid request with a valid, unexpired signature (made by render for a signed-in browser)."""
    try:
        exp = int(q.get("e", "0"))
    except ValueError:
        return False
    if exp < time.time():
        return False
    want = cid_sig(q.get("a", ""), q.get("f", ""), q.get("k", ""), q.get("c", ""), exp)
    return hmac.compare_digest(want, q.get("t", ""))


# plain-text mail body per palette of the viewer: light (text, link), dark (background, text, link); web/index.html
PALETTES = {
    "a": (("#1f2328", None), ("#151c19", "#dfe8e4", "#5eead4")),
    "b": (("#111b2b", "#1d4f91"), ("#141b28", "#e3e9f4", "#7fb0ff")),
    "c": (("#17171c", "#5a3fd1"), ("#18181d", "#e9e9ee", "#a996ff")),
    "d": (("#2a211a", "#a2481c"), ("#1e1914", "#eee6dc", "#f0a071")),
    "e": (("#111111", "#000000"), ("#141414", "#e8e8e8", "#ffffff")),
    "f": (("#2b2208", "#855b00"), ("#1c1910", "#f1e9d2", "#ffc933")),
    "g": (("#10200f", "#176b1a"), ("#070d07", "#c4f5c4", "#39ff5a")),
    "j": (("#1c1c1b", "#a94e2c"), ("#2b2b2b", "#e6e6e3", "#e58b68")),
    "h": (("#2a1522", "#9d2463"), ("#1d131a", "#f2e6ee", "#ff8cc6")),
}


def render(a, folder, key, dark=False, pal="a"):
    """The message body as a standalone HTML document (served sandboxed, scripts off). dark: the viewer's dark mode:
    plain text in dark colors; an HTML mail inverted with its hues kept (white -> dark, black -> light, blue stays
    blue-ish) and its pictures inverted back. The viewer offers "original colors" for a mail that looks wrong so."""
    m = parse(find(a, folder, key)[0])
    try:
        b = m.get_body(preferencelist=("html", "plain"))
    except Exception:
        b = None
    head = '<meta charset="utf-8"><meta name="referrer" content="no-referrer"><base target="_blank">'
    if b is None:
        return head + "<p><i>(no text body)</i></p>"
    if b.get_content_type() == "text/html":
        doc = re.sub(r"(?<=[\"'=(])\s*cid:([^\"'\s)>]+)",
                     lambda x: cid_url(a, folder, key, x.group(1)),
                     content(b), flags=re.I)
        if dark:
            head += ("<style>html{background:#e9e9e9;filter:invert(1) hue-rotate(180deg)}"
                     "img,picture,video,svg,canvas,[background],[style*='url(']"
                     "{filter:invert(1) hue-rotate(180deg)}</style>")
        return head + doc
    text = URL.sub(lambda x: f'<a href="{x.group(0)}">{x.group(0)}</a>', escape(content(b), quote=False))
    (ink, link), (back, light_ink, dark_link) = PALETTES.get(pal, PALETTES["a"])
    font = "ui-monospace,Menlo,Consolas,monospace" if pal == "g" else "system-ui,sans-serif"
    if dark:
        head += (f'<style>:root{{color-scheme:dark}}body{{background:{back};margin:8px}}'
                 f'a{{color:{dark_link}}}</style>')
    elif link:
        head += f'<style>a{{color:{link}}}</style>'
    return (head + '<pre style="white-space:pre-wrap;word-wrap:break-word;margin:0;'
            f'font:14px/1.55 {font};color:{light_ink if dark else ink}">' + text + "</pre>")


def part_bytes(a, folder, key, i=None, cid=None):
    m = parse(find(a, folder, key)[0])
    if i is not None:
        part = list(m.iter_attachments())[int(i)]
    else:
        part = next(p for p in m.walk() if (p.get("Content-ID") or "").strip("<> ") == cid)
    return part, part.get_payload(decode=True) or b""


# ---------- background sync ----------

class Syncer:
    """A full sync (all accounts, all folders) every `interval` seconds and on the Sync button (request()); between
    them, a sync of one account when its push watcher reports a change in its INBOX (request(account))."""

    def __init__(self, interval):
        self.interval = interval
        self.wake = threading.Event()
        self.want, self.want_lock = set(), threading.Lock()
        self.st = {"running": False, "last": None, "ok": None, "msg": "", "next": None,
                   "interval": interval, "push": {}}

    def request(self, account=None):
        """Sync soon: one account, or (None) a full sync."""
        with self.want_lock:
            self.want.add(account or "*")
        self.wake.set()

    def loop(self):
        next_full = time.monotonic()  # the first sync is a full one, at once
        while True:
            self.wake.wait(max(0.0, next_full - time.monotonic()))
            self.wake.clear()
            with self.want_lock:
                want, self.want = self.want, set()
            if "*" in want or time.monotonic() >= next_full or len(want) > 1:
                self.run_once()
                next_full = time.monotonic() + self.interval
            elif want:
                self.run_once(next(iter(want)))
            else:
                continue
            self.st["next"] = time.time() + max(0.0, next_full - time.monotonic())

    def run_once(self, account=None):
        self.st.update(running=True, next=None)
        try:
            # stops by itself after ~12 minutes (saved, continued by the next sync); the timeout is only a backstop
            r = subprocess.run([sys.executable, str(CODE / "inkmate.py"), "sync", *([account] if account else []),
                                "--max-time", "720"], cwd=ROOT, capture_output=True, text=True, timeout=900)
            ok, out = r.returncode == 0, (r.stdout + r.stderr).strip()
        except subprocess.TimeoutExpired:
            ok, out = False, "sync timed out after 15 minutes"
        except Exception as e:
            ok, out = False, str(e)
        if not ok and "login" in out.lower():
            out += "\n-> sign in: docker compose exec mail inkmate login <account>"
        self.st.update(running=False, last=time.time(), ok=ok, msg=out[-600:])
        print(time.strftime("%H:%M:%S"), "sync" + (f" {account}" if account else ""), "ok" if ok else "FAILED", "|",
              out.replace("\n", "; ")[:300], flush=True)


SYNC = None


class PushWatch:
    """Push: one read-only connection per account to its INBOX (inkmate.watch_inbox, IMAP IDLE), so a new mail is
    synced within seconds instead of at the next full sync. It only asks the Syncer to sync that account; it changes
    nothing on the server. Reconnects with a growing pause after errors; follows added, removed and changed accounts."""

    CHECK = 30  # seconds between looks at the account list

    def __init__(self, syncer):
        self.syncer = syncer
        self.running = {}  # account id -> (connection settings, stop event)

    @staticmethod
    def settings(a):
        return (a.kind, a.imap_host, a.imap_port, a.imap_security, a.login_name, a.tenant, a.client_id, "INBOX" in a.folders)

    def loop(self):
        while True:
            try:
                accs = accts()
            except BaseException as e:  # a broken account file: keep what runs, look again later
                print(time.strftime("%H:%M:%S"), "push: cannot read the accounts:", e, flush=True)
                accs = None
            if accs is not None:
                for id, (sig, stop) in list(self.running.items()):
                    if id not in accs or self.settings(accs[id]) != sig:
                        stop.set()
                        del self.running[id]
                        self.syncer.st["push"] = {k: v for k, v in self.syncer.st["push"].items() if k != id}
                for id, a in accs.items():
                    if id not in self.running and "INBOX" in a.folders:
                        stop = threading.Event()
                        self.running[id] = (self.settings(a), stop)
                        threading.Thread(target=self.watch, args=(a, stop), daemon=True).start()
            time.sleep(self.CHECK)

    def set_state(self, acct, stop, mode, msg=""):
        if self.running.get(acct.id, (None, None))[1] is not stop:  # an old watcher of a changed account
            return
        st = self.syncer.st["push"]
        old = st.get(acct.id, {}).get("mode")
        # a new dict, never changed in place: /api/state serializes it in another thread
        self.syncer.st["push"] = {**st, acct.id: {"mode": mode, "msg": msg[-300:], "since": time.time()}}
        if mode != old:
            print(time.strftime("%H:%M:%S"), f"push {acct.id}:", {"idle": "live (IMAP IDLE)", "poll": "checking every minute",
                  "down": "lost"}.get(mode, mode), f"| {msg[:200]}" if msg else "", flush=True)
        if mode in ("idle", "poll") and old == "down":
            self.syncer.request(acct.id)  # mail may have come while the connection was down

    def watch(self, acct, stop):
        pause = 15
        while not stop.is_set():
            started = time.monotonic()
            try:
                inkmate.watch_inbox(acct, lambda: self.syncer.request(acct.id), stop,
                                    lambda mode, msg: self.set_state(acct, stop, mode, msg))
                continue  # returns only when stopped
            except BaseException as e:  # also SystemExit (e.g. a missing sign-in) from inkmate
                msg = str(e) or e.__class__.__name__
            if time.monotonic() - started > 300:
                pause = 15  # it worked for a while: a fresh problem, retry soon
            self.set_state(acct, stop, "down", f"{msg} (retry in {pause}s)")
            stop.wait(pause)
            pause = min(pause * 2, 600)


class SeenPusher:
    """Pushes my changes to the mail servers in the background: read marks of the mails opened in the viewer
    (inkmate.push_seen) and deleted mails, moved to the Trash (inkmate.push_deletes). Waits for a running sync (one
    IMAP writer at a time); if the server cannot be reached, the queues stay for the next sync."""

    def __init__(self):
        self.wake = threading.Event()

    def loop(self):
        while True:
            self.wake.wait()
            self.wake.clear()
            for acct in accts().values():
                todo = [(name, fn, msg) for name, fn, msg in (
                    (inkmate.PENDING_FILE, inkmate.push_seen, "marked {n} read on the server"),
                    (inkmate.FLAG_FILE, inkmate.push_flags, "changed {n} stars on the server"),
                    (inkmate.DELETE_FILE, inkmate.push_deletes, "moved {n} deleted to the Trash on the server"),
                    (inkmate.SENT_FILE, inkmate.push_sent, "saved {n} sent mail in the Sent folder"))
                    if (acct.dir / name).exists()]
                if not todo:
                    continue
                try:
                    with open(inkmate.MAILDIR / ".sync.lock", "w") as lock:
                        for _ in range(60):  # a running sync: wait for it (up to ~5 minutes), it may push them itself
                            try:
                                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                break
                            except BlockingIOError:
                                time.sleep(5)
                        else:
                            continue
                        for _, fn, msg in todo:
                            try:
                                n = fn(acct)
                            except (Exception, SystemExit) as e:
                                print(time.strftime("%H:%M:%S"), f"could not change the server ({acct.id}): {e}; "
                                      "the next sync retries", flush=True)
                                continue
                            if n:
                                print(time.strftime("%H:%M:%S"), msg.format(n=n), f"({acct.id})", flush=True)
                                if fn is inkmate.push_sent and SYNC:
                                    SYNC.request(acct.id)  # bring the copy into the viewer's Sent folder now
                except (Exception, SystemExit) as e:
                    print(time.strftime("%H:%M:%S"), f"could not change the server ({acct.id}): {e}; "
                          "the next sync retries", flush=True)


SEEN = SeenPusher()


def warm_indexes():
    """Build / refresh every folder index once at start (a big mailbox takes a while the first time), so neither the
    viewer nor Claude's read-only container ever waits for it later. The sync keeps them up to date afterwards."""
    t = time.time()
    for acct in accts().values():
        for f in acct.local_folders:
            try:
                if (acct.dir / f).is_dir():
                    inkmate.index_update(acct, f)
            except (SystemExit, Exception) as e:
                print(f"index {acct.id}/{f}: {e}", flush=True)
    print(time.strftime("%H:%M:%S"), f"folder indexes ready ({time.time() - t:.1f}s)", flush=True)




def state():
    h, accounts_out, drafts, starred = hashlib.sha1(), [], 0, 0
    for acct in accts().values():
        unread = {}
        for f in acct.local_folders:
            try:
                fs = sorted(files_of(acct.id, f), key=lambda x: x[0])
            except KeyError:
                fs = []
            for k, p, fl in fs:
                h.update(f"{acct.id}/{f}/{k}/{fl}\n".encode())
            unread[f] = [k for k, p, fl in fs if "S" not in fl]
            starred += sum(1 for k, p, fl in fs if "F" in fl)
        pend = [{"subject": x.get("subject", ""), "error": x.get("error"), "tries": x.get("tries", 0)}
                for x in inkmate.sent_pending(acct)]
        h.update(json.dumps(pend, sort_keys=True).encode())
        accounts_out.append({"id": acct.id, "address": acct.address, "name": acct.name,
                             "folders": acct.local_folders, "unread": unread, "sent_pending": pend})
    dr = files_of("", DRAFTS)
    drafts = len(dr)
    agent_drafts = [{"key": k, "agent": a} for k, p, _ in dr if (a := draft_summary(k, p).get("agent"))]
    for k, p, fl in dr:
        h.update(f"drafts/{p.name}/{getattr(inkmate.file_stat(p), 'st_mtime_ns', 0)}\n".encode())
    files = [(n, st.st_size, stat.S_ISREG(st.st_mode)) for n, st in sorted(inkmate.list_dir(ROOT / "files"))
             if not n.startswith(".")]
    for n, size, _ in files:
        h.update(f"files/{n}/{size}\n".encode())
    sels = inkmate.ui_selections()  # Claude's selections and proposals (and the user's decisions on them)
    for n, st in sorted(inkmate.list_dir(ROOT / "ui" / "selections")):
        if n.endswith(".json"):
            h.update(f"ui/{n}/{st.st_mtime_ns}\n".encode())
    h.update(json.dumps([(x["id"], x["status"]) for x in sels]).encode())
    return {"version": h.hexdigest(), "auth": viewerauth.state(), "claude_token": viewerauth.claude_token_status(), "accounts": accounts_out, "drafts": drafts, "starred": starred, "agent_drafts": agent_drafts,
            "default_account": inkmate.settings().get("default_account"),
            "files": [{"name": n, "size": size} for n, size, regular in files if regular],
            "sync": SYNC.st, "now": time.time(), "terminal": bool(os.environ.get("INKMATE_TTYD")),
            "max_upload": MAX_UPLOAD, "claude": sels}


def selection_view(sid):
    """One selection or proposal of Claude's for the viewer: title, Claude's reason, status (and the decision), the
    SHA-256 an approval must name, and its mails as list rows in Claude's order. The rows come from the folder
    indexes, never from Claude's file (it names only account, folder and key); a mail gone meanwhile stays as a row
    marked gone."""
    d, sha = inkmate.selection_load(sid)
    want = {}
    for i in d["items"]:
        want.setdefault((i["account"], i["folder"]), set()).add(i["key"])
    found = {}
    for (a, f), keys in want.items():
        acct = accts().get(a)
        if acct is None or f not in acct.local_folders or not (acct.dir / f).is_dir():
            continue
        for r in inkmate.folder_rows(acct, f):
            if r["key"] in keys:
                found[(a, f, r["key"])] = r
    rows = []
    for i in d["items"]:
        r = found.get((i["account"], i["folder"], i["key"]))
        base = {"account": i["account"], "folder": i["folder"], "key": i["key"]}
        if r is None:
            rows.append({**base, "gone": True, "ts": 0, "from": "", "to": "", "subject": "", "snippet": "", "unread": False,
                         "starred": False, "att": False, "num": 0})
        else:
            rows.append({**base, "ts": r["ts"], "from": r["from"], "to": r["to"], "subject": r["subject"],
                         "snippet": r["snippet"], "unread": "S" not in r["flags"], "starred": "F" in r["flags"],
                         "att": r["att"], "num": r["num"]})
    prop = d["kind"] == "proposal"
    return {"id": sid, "kind": d["kind"], "action": d["action"], "title": d["title"], "reason": d["reason"], "ts": d["ts"],
            "status": inkmate.proposal_status(d), "decision": inkmate.decisions().get(sid) if prop else None,
            "expires": d["ts"] + inkmate.PROPOSAL_TTL if prop else None, "sha256": sha, "rows": rows}


def ui_wait(since, wait):
    """The latest request of Claude's to the viewer (or None), as soon as it differs from `since` (the id the browser
    already has), waiting up to `wait` seconds for one (long poll: a request reaches the viewer within ~0.3 s)."""
    path = ROOT / "ui" / "request.json"
    mtime = lambda: getattr(inkmate.file_stat(path), "st_mtime_ns", None)
    end, seen = time.monotonic() + max(0.0, min(wait, 25.0)), mtime()
    r = inkmate.ui_request()
    while not (r and r["id"] != since) and time.monotonic() < end:
        time.sleep(0.3)
        if mtime() != seen:
            seen = mtime()
            r = inkmate.ui_request()
    return r


LIST_SORTS = ("newest", "oldest", "unread", "starred", "name")  # the viewer's sort menu (web/index.html SORTS)


def write_view(a, folder, q, sel, sort="newest"):
    """state/view.json: what the viewer shows now (folder or Claude's selection, the search, and for a folder the
    list's sort), so "the mails I am looking at" and "the first one" mean the same to Claude."""
    if folder == SELECTION:
        s, _ = inkmate.selection_load(sel)
        view = {"selection": s["id"], "title": s["title"], "kind": s["kind"]}
    elif inkmate._view_ok(a, folder):
        view = {"account": a or None, "folder": folder,
                "place": "All inboxes" if (a, folder) == ("*", "INBOX") else folder if a in ("*", "") else f"{a} {folder}",
                "sort": sort if sort in LIST_SORTS else "newest"}
    else:
        raise ValueError("unknown place")
    view["search"] = str(q or "")[:500] or None
    view["at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    d = ROOT / "state"
    d.mkdir(exist_ok=True)
    tmp = d / ".view.tmp"
    tmp.write_text(json.dumps(view, ensure_ascii=False, indent=1))
    tmp.replace(d / "view.json")
    return view


def write_current(a, folder, key):
    """state/current.json: the mail open in the viewer, so "reply to this one" works. No key: nothing is open."""
    if not key:
        (ROOT / "state" / "current.json").unlink(missing_ok=True)
        return {}
    if folder == DRAFTS:
        cur = {"kind": "draft", "draft": f"drafts/{key}"}
        path, _ = find(a, folder, key)
        cur["subject"] = hdr(parse(path), "Subject")
    else:
        msg = message(a, folder, key)
        cur = {"kind": "mail", "account": a, "folder": folder, "num": msg["num"], "key": key,
               "ref": f"{a} {folder} #{msg['num']}", "subject": msg["headers"].get("Subject", ""),
               "from": msg["headers"].get("From", ""), "date": msg["headers"].get("Date", "")}
    cur["opened"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    d = ROOT / "state"
    d.mkdir(exist_ok=True)
    tmp = d / ".current.tmp"
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=1))
    tmp.replace(d / "current.json")
    return cur


# ---------- HTTP ----------

# an attachment opened in a tab (PDF / image only, see viewable_type): no scripts, no requests, no framing
VIEW_CSP = "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'"
PAGE_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; "
            "img-src 'self' data:; frame-src 'self'; frame-ancestors 'none'; connect-src 'self'")


# ---------- pages for a browser without a session (no scripts, no mail data) ----------

def signin_page(error=""):
    return viewerauth.page("sign in", (error and f'<p class="e">{escape(error)}</p>') + (
        '<form method="post" action="/login">'
        '<label for="p">Password</label><input id="p" type="password" name="password" autocomplete="current-password" autofocus>'
        '<label for="c">Code from your authenticator app</label>'
        '<input id="c" type="text" name="code" inputmode="numeric" autocomplete="one-time-code">'
        '<details><summary class="m">Use a recovery code instead</summary><label for="r">Recovery code</label>'
        '<input id="r" type="text" name="recovery" autocomplete="off"></details>'
        '<button class="go">Sign in</button></form>'))


def closed_page(st, setup_open):
    """Why nobody can sign in: fresh install (wizard open or closed) or no password set."""
    if st == "fresh" and setup_open:
        return viewerauth.page("setup pending", "<p>Open the setup address on the machine Inkmate runs on:</p>"
                               f"<p><code>{escape(viewerauth.setup_url())}</code></p>")
    if st == "fresh":
        return viewerauth.page("setup window closed", "<p>Reopen it on the host:</p>"
                               "<p><code>docker compose exec mail inkmate viewer setup</code></p>")
    return viewerauth.page("no password set", "<p>Set one on the host, then sign in here:</p>"
                           "<p><code>docker compose exec mail inkmate viewer password</code></p>")


class SetupGate:
    """The setup listener: runs only while the install is fresh and inside the window, which starts with the server
    and again with `inkmate viewer setup`."""

    def __init__(self, host, limiter):
        self.host, self.limiter = host, limiter
        self.started, self.srv, self.complained = time.time(), None, False

    @property
    def open(self):
        return self.srv is not None

    def until(self):
        try:
            asked = (viewerauth.auth_dir() / "setup-open").stat().st_mtime
        except FileNotFoundError:
            asked = 0
        return max(self.started, asked) + viewerauth.setup_window()

    def tick(self):
        until = self.until()
        want = time.time() < until and viewerauth.state() == "fresh"
        mark = viewerauth.auth_dir() / "setup-until"  # for `inkmate viewer status`
        if want and not self.srv:
            port = viewerauth.setup_port()
            try:
                srv = ThreadingHTTPServer((self.host, port), SetupHandler)
            except OSError as e:
                if not self.complained:
                    print(f"cannot open the setup port {port}: {e}", flush=True)
                    self.complained = True
                return
            srv.daemon_threads = True
            srv.hosts = viewerauth.setup_hosts(port)
            srv.wizard = viewerauth.Wizard("/", ("fresh",), self.limiter)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.srv = srv
            mark.write_text(str(int(until)))
            print(f"First-run setup: open {viewerauth.setup_url()} on this machine (open until "
                  f"{time.strftime('%H:%M', time.localtime(until))}).", flush=True)
        elif not want and self.srv:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None
            mark.unlink(missing_ok=True)
            print(time.strftime("%H:%M:%S"), "setup port closed", flush=True)

    def loop(self):
        while True:
            time.sleep(1)
            try:
                self.tick()
            except (Exception, SystemExit) as e:
                print("setup port:", e, flush=True)


def ttyd_target():
    t = os.environ.get("INKMATE_TTYD", "")  # host:port of ttyd in the claude container
    if not t:
        return None
    host, _, port = t.rpartition(":")
    cred = ""
    cf = os.environ.get("INKMATE_TTYD_CRED")
    if cf:
        try:  # written by the claude container: a link there would send it a secret of ours
            cred = inkmate.read_text(cf).strip()
        except (OSError, UnicodeError):
            pass
    return host, int(port), cred


# ----- the Claude terminal's colours follow the viewer's palette and light/dark mode -----
# The page resolves its colours (CSS variables) and posts them; the server builds Claude Code's custom theme from known
# fields only and writes it where the claude container reads it (~/.claude/themes -> data-rw/.claude-theme), and
# Claude Code reloads it while running. The terminal's own colours (xterm) are set by the page itself.
TERM_COLORS = ("bg", "fg", "muted", "accent", "shimmer", "soft", "sel", "border", "subtle")
HEX_COLOR = re.compile(r"#[0-9a-f]{6}")


def claude_theme(d):
    """Claude Code's custom theme for the colours the page sent: {"mode": dark|light, <TERM_COLORS>: "#rrggbb"}."""
    if set(d) != {"mode", *TERM_COLORS}:
        raise ValueError("expected mode and the colours " + ", ".join(TERM_COLORS))
    if d["mode"] not in ("dark", "light"):
        raise ValueError("mode: dark or light")
    c = {}
    for k in TERM_COLORS:
        v = d[k].lower() if isinstance(d[k], str) else ""
        if not HEX_COLOR.fullmatch(v):
            raise ValueError(f"{k}: a colour as #rrggbb")
        c[k] = v
    return {"name": "Inkmate (follows the viewer)", "base": d["mode"], "overrides": {
        "claude": c["accent"], "claudeShimmer": c["shimmer"], "suggestion": c["accent"],
        "text": c["fg"], "inverseText": c["bg"], "inactive": c["muted"], "subtle": c["subtle"],
        "promptBorder": c["border"], "promptBorderShimmer": c["muted"],
        "userMessageBackground": c["soft"], "selectionBg": c["sel"]}}


def claude_theme_file():
    d = os.environ.get("INKMATE_CLAUDE_THEMES", "")  # the folder the claude container links as ~/.claude/themes
    if not d:
        raise FileNotFoundError("no folder for the Claude terminal theme (INKMATE_CLAUDE_THEMES)")
    return Path(d) / "inkmate.json"


def write_claude_theme(d):
    """Write the theme if it changed (Claude Code reloads the file on every change). True if written."""
    text = json.dumps(claude_theme(d), indent=2) + "\n"
    p = claude_theme_file()
    try:
        if inkmate.read_text(p) == text:
            return False
    except (OSError, UnicodeError):
        pass
    inkmate.write_atomic(p, text.encode())
    return True


class PageHandler(BaseHTTPRequestHandler):
    """What both listeners share."""
    server_version = "mailview"

    def log_message(self, *a):
        pass

    def reply(self, code, body, ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode()
            ctype += "; charset=utf-8" if "charset" not in ctype else ""
        headers = {"Referrer-Policy": "no-referrer", **(headers or {})}
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if getattr(self, "_cookie", None):  # the session was renewed: the browser gets 30 more days
            self.send_header("Set-Cookie", self.set_cookie_header(self._cookie))
            self._cookie = None
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def page(self, code, html, headers=None):
        # same-origin, not no-referrer: with that a browser sends "Origin: null" with a form, and it would be refused
        return self.reply(code, html, "text/html", {"Content-Security-Policy": viewerauth.PAGE_CSP,
                                                    "Referrer-Policy": "same-origin", **(headers or {})})

    def redirect(self, cookie=None):
        self._cookie = None
        self.send_response(303)
        self.send_header("Location", "/")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def local(self):
        # Only the allowed Host headers: blocks DNS-rebinding pages from reading the mail.
        return self.headers.get("Host", "") in self.server.hosts

    def origin_ok(self, required=False):
        origin = self.headers.get("Origin")
        if required and not origin:
            return False
        return not origin or urlsplit(origin).netloc in self.server.hosts

    def body_bytes(self, limit):
        n = int(self.headers.get("Content-Length") or 0)
        if n < 0 or n > limit:
            raise OverflowError
        return self.rfile.read(n)

    def form(self):
        """The fields of a submitted form, or None after an error reply. Needs the page's Origin."""
        if (self.headers.get("Content-Type", "").split(";")[0] != "application/x-www-form-urlencoded"
                or not self.origin_ok(required=True)):
            self.reply(403, {"error": "forbidden"})
            return None
        try:
            data = self.body_bytes(4000).decode()
            return {k: v[0] for k, v in parse_qs(data, max_num_fields=10).items()}
        except (OverflowError, ValueError):
            self.reply(400, {"error": "bad request"})
            return None

    def client_ip(self):
        return viewerauth.client_ip(self.client_address[0], self.headers.get("X-Forwarded-For"),
                                    getattr(self.server, "proxy", None))


class SetupHandler(PageHandler):
    """The setup listener (published on the host's loopback only): the wizard of a fresh install, nothing else."""
    timeout = 60

    def local(self):
        ok = viewerauth.setup_peer_ok(self.client_address[0])
        if not ok:
            print(f"setup port: refused {self.client_address[0]} (not this machine; see INKMATE_SETUP_PEERS)", flush=True)
        return ok and super().local()

    def do_GET(self):
        if not self.local():
            return self.reply(403, "forbidden", "text/plain")
        if self.path == "/favicon.svg":
            return self.reply(200, (CODE / "web" / "favicon.svg").read_bytes(), STATIC["/favicon.svg"])
        if self.path != "/" or viewerauth.state() != "fresh":
            return self.reply(404, "not found", "text/plain")
        return self.page(200, self.server.wizard.start())

    def do_POST(self):
        if not self.local():
            return self.reply(403, "forbidden", "text/plain")
        if self.path != "/" or viewerauth.state() != "fresh":
            return self.reply(404, "not found", "text/plain")
        d = self.form()
        if d is None:
            return
        code, html = self.server.wizard.post(d, self.client_ip())
        if code == 303:  # no redirect: the form's CSP (form-action 'self') would block one to the viewer's port
            url = escape(viewerauth.public_url())
            return self.page(200, viewerauth.page("ready", f'<p>Password and authenticator are set.</p>'
                             f'<p><a href="{url}/">Sign in at {url}</a></p>'))
        return self.page(code, html)


class Handler(PageHandler):
    # ----- sign-in (a session cookie; viewerauth.py) -----
    def cookie_name(self):
        name = os.environ.get("INKMATE_COOKIE_NAME")
        if name:
            return name
        # per published port: two stacks on one machine (e.g. a test stack) do not sign each other out
        port = self.headers.get("Host", "").rpartition(":")[2]
        return "inkmate_" + (port if port.isdigit() else "80")

    def session_id(self):
        sid = None
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == self.cookie_name():
                sid = v
        return sid

    def session_ok(self):
        """True if the request carries a valid session. A renewed session gets its cookie again (with the reply)."""
        sid = self.session_id()
        r = viewerauth.session_check(sid)
        if r:
            self._cookie = sid
        return r is not None

    def set_cookie_header(self, sid, max_age=viewerauth.SESSION_TTL):
        secure = "; Secure" if os.environ.get("INKMATE_COOKIE_SECURE") == "1" else ""  # behind TLS (remote use)
        return f"{self.cookie_name()}={sid}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict{secure}"

    def signed_out(self, st=None, code=200):
        """What a browser without a session sees."""
        st = st or viewerauth.state()
        if st == "normal":
            return self.page(code, signin_page())
        gate = self.server.gate
        return self.page(code, closed_page(st, gate is not None and gate.open))

    def login(self):
        """POST /login: password and code (or recovery code) in one request; one answer for every wrong part."""
        d = self.form()
        if d is None:
            return
        if viewerauth.state() != "normal":
            return self.signed_out(code=403)
        ip, limiter = self.client_ip(), self.server.limiter
        with limiter.guard:
            wait = limiter.wait(ip)
            if not wait:
                ok = viewerauth.verify_login(d.get("password", ""), d.get("recovery", "").strip() or d.get("code", ""))
                limiter.record(ip, ok)
        if wait:
            return self.page(429, signin_page(f"Too many failed attempts. Try again in {wait} seconds."),
                             {"Retry-After": str(wait)})
        if not ok:
            return self.page(403, signin_page("Wrong password or code."))
        sid = viewerauth.session_new(viewerauth.device_label(self.headers.get("User-Agent")), ip)
        print(time.strftime("%H:%M:%S"), f"viewer: signed in from {ip} (new session)", flush=True)
        return self.redirect(self.set_cookie_header(sid))

    def logout(self):
        if not self.origin_ok(required=True):
            return self.reply(403, {"error": "forbidden"})
        viewerauth.session_end(self.session_id())
        return self.redirect(self.set_cookie_header("", 0))

    def revoke_sessions(self):
        """Sign out one session of the Sessions dialog, or all of them."""
        d = self.json_body()
        if d is None:
            return
        if d.get("all") is True:
            viewerauth.sessions_clear()
        elif not viewerauth.session_revoke(d.get("id")):
            return self.reply(404, {"error": "no such session"})
        return self.reply(200, {"ok": True})

    def set_claude_token(self):
        """Save the token from `claude setup-token` for the claude container. Never returned or logged."""
        d = self.json_body()
        if d is None:
            return
        viewerauth.save_claude_token(d.get("token"))
        print(time.strftime("%H:%M:%S"), "viewer: Claude token saved", flush=True)
        return self.reply(200, viewerauth.claude_token_status())

    def set_password(self):
        """"Set password and TOTP" of an install from before passwords (state Legacy): the wizard's steps."""
        d = self.form()
        if d is None:
            return
        if viewerauth.state() != "legacy":
            return self.reply(409, {"error": "a password is set already"})
        code, html = self.server.wizard.post(d, self.client_ip())
        return self.redirect() if code == 303 else self.page(code, html)

    # ----- terminal proxy (ttyd in the claude container) -----
    def proxy_term(self):
        t = ttyd_target()
        if not t:
            return self.reply(404, {"error": "terminal not configured"})
        host, port, cred = t
        if not self.origin_ok():
            return self.reply(403, {"error": "forbidden"})
        try:
            up = socket.create_connection((host, port), timeout=10)
        except OSError as e:
            return self.reply(502, f"Claude terminal is not reachable: {e}", "text/plain")
        import base64
        skip = {"authorization", "connection", "cookie"}  # the viewer's session never reaches the Claude container
        upgrade = "upgrade" in self.headers.get("Connection", "").lower()
        lines = [f"{self.command} {self.path} HTTP/1.1"]
        lines += [f"{k}: {v}" for k, v in self.headers.items() if k.lower() not in skip]
        lines.append("Connection: " + ("Upgrade" if upgrade else "close"))
        if cred:
            lines.append("Authorization: Basic " + base64.b64encode(cred.encode()).decode())
        up.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            up.sendall(self.rfile.read(n))
        self.close_connection = True
        self.wfile.flush()
        cli = self.connection
        up.settimeout(None)
        try:
            socks = [cli, up]
            while True:
                r, _, _ = select.select(socks, [], [], 3600)
                if not r:
                    break
                for s in r:
                    data = s.recv(65536)
                    if not data:
                        return
                    (up if s is cli else cli).sendall(data)
        except OSError:
            pass
        finally:
            up.close()

    # ----- agent API (drafts from other agents; a bearer token, never the browser session) -----
    def agent_api(self, u):
        self.close_connection = True  # a refused request may leave its body unread
        # (a proxy says whom it forwards for; a proxy on this machine shares its address with local agents)
        if (self.headers.get("X-Forwarded-For")
                and viewerauth.from_proxy(self.client_address[0], getattr(self.server, "proxy", None))):
            return self.reply(404, {"error": "not found"})  # this machine only, also if a proxy forwards /agent/
        if not self.origin_ok():  # agents send no Origin; a web page that tries gets nothing
            return self.reply(403, {"error": "forbidden"})
        agent = inkmate.agent_auth(self.headers.get("Authorization"))
        if not agent:
            return self.reply(401, {"error": "missing or invalid agent token"}, headers={"WWW-Authenticate": "Bearer"})
        try:
            if self.command == "POST" and u.path == "/agent/v1/drafts":
                if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                    return self.reply(415, {"error": "send application/json"})
                d = json.loads(self.body_bytes(inkmate.AGENT_MAX_BODY) or b"null")
                with DRAFT_LOCK:
                    code, out = inkmate.agent_draft(agent, d)
                if code == 201:
                    print(time.strftime("%H:%M:%S"), f"agent {agent}: new draft {out['draft']} (waiting for approval)", flush=True)
                return self.reply(code, out)
            m = re.fullmatch(r"/agent/v1/drafts/([^/]+)", u.path)
            if self.command in ("GET", "HEAD") and m:
                out = inkmate.agent_status(agent, unquote(m.group(1)))
                return self.reply(404, {"error": "no such draft of this agent"}) if out is None else self.reply(200, out)
            if self.command == "PATCH" and m:
                if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                    return self.reply(415, {"error": "send application/json"})
                d = json.loads(self.body_bytes(inkmate.AGENT_MAX_BODY) or b"null")
                with DRAFT_LOCK:
                    out = inkmate.agent_patch(agent, unquote(m.group(1)), d)
                print(time.strftime("%H:%M:%S"), f"agent {agent}: changed draft {out['draft']}", flush=True)
                return self.reply(200, out)
            if self.command == "DELETE" and m:
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                with DRAFT_LOCK:
                    out = inkmate.agent_delete(agent, unquote(m.group(1)), q.get("base_sha256"))
                print(time.strftime("%H:%M:%S"), f"agent {agent}: withdrew draft {out['draft']}", flush=True)
                return self.reply(200, out)
        except OverflowError:
            return self.reply(413, {"error": "request too large"})
        except inkmate.AgentError as e:
            return self.reply(e.code, {"error": str(e)})
        except ValueError as e:  # bad JSON
            return self.reply(400, {"error": f"bad request: {e}"})
        except Exception as e:
            return self.reply(500, {"error": str(e)})
        return self.reply(404, {"error": "not found"})

    def do_POST(self):
        u = urlsplit(self.path)
        if not self.local():
            return self.reply(403, {"error": "forbidden"})
        if u.path.startswith("/agent/"):
            return self.agent_api(u)
        if not self.origin_ok():
            return self.reply(403, {"error": "forbidden"})
        if u.path == "/login":
            return self.login()
        if not self.session_ok():
            return self.reply(401, {"error": "not signed in", "signin": True})
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/logout":
                return self.logout()
            if u.path == "/api/claude-token":
                return self.set_claude_token()
            if u.path == "/api/sessions/revoke":
                return self.revoke_sessions()
            if u.path == "/api/auth/password":
                return self.set_password()
            if u.path == "/api/sync":
                SYNC.request()
                return self.reply(200, {"ok": True})
            if u.path == "/api/current":
                d = json.loads(self.body_bytes(10000) or b"{}")
                return self.reply(200, write_current(d.get("a", ""), d.get("f", ""), d.get("k", "")))
            if u.path == "/api/upload":
                return self.upload(q)
            if u.path == "/api/send":
                return self.approve_and_send()
            if u.path == "/api/draft/edit":
                return self.edit_draft()
            if u.path == "/api/draft/new":
                return self.new_draft()
            if u.path == "/api/draft/attach":
                return self.attach_to_draft(q)
            if u.path == "/api/draft/delete":
                return self.delete_draft()
            if u.path == "/api/seen":
                return self.seen()
            if u.path == "/api/delete":
                return self.delete_mail()
            if u.path == "/api/star":
                return self.star()
            if u.path == "/api/sent-copy/retry":
                return self.retry_sent_copy()
            if u.path in ("/api/proposal/approve", "/api/proposal/decline"):
                return self.decide(u.path.endswith("approve"))
            if u.path == "/api/selection/dismiss":
                return self.dismiss()
            if u.path == "/api/term-theme":
                d = self.json_body()
                return d is not None and self.reply(200, {"ok": True, "changed": write_claude_theme(d)})
            if u.path == "/api/view":
                d = self.json_body()
                return d is not None and self.reply(200, write_view(str(d.get("a", "")), str(d.get("f", "")), d.get("q"),
                                                                    str(d.get("sel", "")), str(d.get("sort", ""))))
        except inkmate.ProposalRefused as e:
            return self.reply(409, {"error": str(e), "sha256": e.sha})
        except OverflowError:
            return self.reply(413, {"error": "too large"})
        except inkmate.DraftStale as e:
            return self.reply(409, {"error": str(e), "stale": True, "sha256": e.sha})
        except ValueError as e:  # bad input (also json errors)
            return self.reply(400, {"error": str(e)})
        except (KeyError, StopIteration, FileNotFoundError):
            return self.reply(404, {"error": "not found"})
        except Exception as e:
            return self.reply(500, {"error": str(e)})
        self.reply(404, {"error": "not found"})

    def json_body(self, limit=10_000):
        """The JSON object of a POST from the viewer page: needs the JSON content type and the page's Origin (a foreign
        page cannot send both without a CORS preflight). None after a 403 reply."""
        if (self.headers.get("Content-Type", "").split(";")[0] != "application/json"
                or not self.origin_ok(required=True)):
            self.reply(403, {"error": "forbidden"})
            return None
        d = json.loads(self.body_bytes(limit) or b"{}")
        if not isinstance(d, dict):
            raise ValueError("bad request")
        return d

    def decide(self, approve):
        """Approve / Decline of one of Claude's proposals: the user's decision (only a signed-in viewer request gets
        here). Approve names the SHA-256 of the version the user saw and the mails left ticked; the server carries out
        exactly that (inkmate.proposal_decide), or refuses (409) if the proposal changed or was decided meanwhile."""
        d = self.json_body(400_000)
        if d is None:
            return
        sha, keys = str(d.get("sha256", "")), d.get("keys", [])
        if approve and (not re.fullmatch(r"[0-9a-f]{64}", sha) or not isinstance(keys, list)
                        or not all(isinstance(k, str) for k in keys)):
            return self.reply(400, {"error": "missing sha256 or keys"})
        with PROPOSAL_LOCK:
            out = inkmate.proposal_decide(str(d.get("id", "")), approve, sha, keys)
        print(time.strftime("%H:%M:%S"), f"proposal {d.get('id')}: {out['status']}" + (
            f" ({out['action']}: {out['done']} done, {len(out['skipped'])} skipped)" if approve else ""), flush=True)
        if approve:
            SEEN.wake.set()  # the changes go to the mail servers in the background, like the user's own clicks
        return self.reply(200, out)

    def dismiss(self):
        """The close button of a selection (its file is removed; a waiting proposal is declined instead)."""
        d = self.json_body()
        if d is None:
            return
        with PROPOSAL_LOCK:
            out = inkmate.selection_dismiss(str(d.get("id", "")))
        return self.reply(200, out)

    def upload(self, q):
        # needs the custom header (forces a CORS preflight for foreign pages) and an Origin
        if self.headers.get("X-Mail-Upload") != "1" or not self.origin_ok(required=True):
            return self.reply(403, {"error": "forbidden"})
        name = inkmate.safe_name(q.get("name"), "upload")
        data = self.body_bytes(MAX_UPLOAD)
        d = ROOT / "files"
        inkmate.make_dirs(d)
        name = inkmate.unique({n for n, _ in inkmate.list_dir(d)}, name)
        inkmate.write_atomic(d / name, data, mode=0o664)  # group-writable: keeps a host folder's ACL (docker-compose.files.yml) writable for you
        self.reply(200, {"name": name, "size": len(data)})

    def attach_to_draft(self, q):
        """"Attach file" in the draft editor: stores the file for that draft only (drafts/NAME.files/, not files/) and
        returns its path; the editor then adds it to the draft's attachments and autosaves. Never sends. Same checks
        as /api/upload."""
        if self.headers.get("X-Mail-Upload") != "1" or not self.origin_ok(required=True):
            return self.reply(403, {"error": "forbidden"})
        data = self.body_bytes(MAX_UPLOAD)
        with DRAFT_LOCK:
            try:
                out = inkmate.draft_add_file(q.get("draft"), q.get("name"), data)
            except ValueError as e:
                return self.reply(400, {"error": str(e)})
        self.reply(200, out)

    def edit_draft(self):
        """Autosave of the draft editor. Only rewrites a draft in drafts/ (same builder as `draft --update`); it can
        never send. Needs the JSON content type and an Origin like /api/send. Refuses (409) if the draft changed on
        disk since the version the browser based its edit on."""
        if (self.headers.get("Content-Type", "").split(";")[0] != "application/json"
                or not self.origin_ok(required=True)):
            return self.reply(403, {"error": "forbidden"})
        d = json.loads(self.body_bytes(1_000_000) or b"{}")
        if not isinstance(d, dict):
            raise ValueError("bad request")
        base = str(d.get("base", ""))
        if not re.fullmatch(r"[0-9a-f]{64}", base):
            return self.reply(400, {"error": "missing base sha256"})
        with DRAFT_LOCK:
            try:
                sha = inkmate.draft_edit(d.get("draft"), base, d.get("to", ""), d.get("cc", ""), d.get("subject", ""),
                                         d.get("text", ""), d.get("attach", []), d.get("drop", []), d.get("bcc", ""),
                                         d.get("account") or None)
            except ValueError as e:
                return self.reply(400, {"error": str(e)})
            path = inkmate.draft_file(d["draft"])
            out = {"ok": True, "sha256": sha, "check": inkmate.check_data(inkmate.read_file(path), path.name),
                   "edit": inkmate.draft_view(path)}
        self.reply(200, out)

    def seen(self):
        """The user opened a mail: read here at once, and marked read on the mail server in the background."""
        if (self.headers.get("Content-Type", "").split(";")[0] != "application/json"
                or not self.origin_ok(required=True)):
            return self.reply(403, {"error": "forbidden"})
        d = json.loads(self.body_bytes(10_000) or b"{}")
        if not isinstance(d, dict):
            raise ValueError("bad request")
        a, f, k = str(d.get("a", "")), str(d.get("f", "")), str(d.get("k", ""))
        if f == DRAFTS:
            return self.reply(200, {"ok": True})
        changed = inkmate.mark_seen(acct_of(a), f, k)
        SEEN.wake.set()
        return self.reply(200, {"ok": True, "changed": changed})

    def star(self):
        """Star button / s key: the mail is starred (or not) here at once, and on the mail server (\\Flagged) in the
        background. Same checks as /api/seen."""
        if (self.headers.get("Content-Type", "").split(";")[0] != "application/json"
                or not self.origin_ok(required=True)):
            return self.reply(403, {"error": "forbidden"})
        d = json.loads(self.body_bytes(10_000) or b"{}")
        if not isinstance(d, dict):
            raise ValueError("bad request")
        a, f, k = str(d.get("a", "")), str(d.get("f", "")), str(d.get("k", ""))
        if f == DRAFTS:
            raise ValueError("drafts cannot be starred")
        changed = inkmate.set_star(acct_of(a), f, k, bool(d.get("on")))
        SEEN.wake.set()
        return self.reply(200, {"ok": True, "changed": changed})

    def delete_mail(self):
        """Delete button / Del key of a mail (the browser asked first): removed here at once, moved to the Trash on the
        mail server in the background. Never a draft (those have /api/draft/delete). Same checks as /api/seen."""
        if (self.headers.get("Content-Type", "").split(";")[0] != "application/json"
                or not self.origin_ok(required=True)):
            return self.reply(403, {"error": "forbidden"})
        d = json.loads(self.body_bytes(10_000) or b"{}")
        if not isinstance(d, dict):
            raise ValueError("bad request")
        a, f, k = str(d.get("a", "")), str(d.get("f", "")), str(d.get("k", ""))
        if f == DRAFTS:
            raise ValueError("drafts are deleted with /api/draft/delete")
        on_server = inkmate.delete_mail(acct_of(a), f, k)
        print(time.strftime("%H:%M:%S"), f"deleted a mail ({a} {f})", flush=True)
        SEEN.wake.set()
        return self.reply(200, {"ok": True, "server": on_server})

    def new_draft(self):
        """Reply / Reply all / Forward buttons: start a new draft from a downloaded mail. Creates a file in drafts/
        only; it can never send. Same checks as /api/draft/edit."""
        if (self.headers.get("Content-Type", "").split(";")[0] != "application/json"
                or not self.origin_ok(required=True)):
            return self.reply(403, {"error": "forbidden"})
        d = json.loads(self.body_bytes(10_000) or b"{}")
        if not isinstance(d, dict):
            raise ValueError("bad request")
        a, f, k = str(d.get("a", "")), str(d.get("f", "")), str(d.get("k", ""))
        if d.get("mode") == "new":  # New mail: an empty draft from account a (or the default account)
            with DRAFT_LOCK:
                name = inkmate.draft_blank(a)
            return self.reply(200, {"ok": True, "draft": name})
        num = num_of(a, f, k)
        if not num:
            return self.reply(404, {"error": "message not found"})
        with DRAFT_LOCK:
            name = inkmate.draft_new(a, f, num, str(d.get("mode", "")), k)
        self.reply(200, {"ok": True, "draft": name})

    def delete_draft(self):
        """Delete button of the draft view: removes one draft from drafts/ (never sends, never touches anything else).
        Same checks as /api/draft/edit; 409 if the draft changed since the version the browser shows."""
        if (self.headers.get("Content-Type", "").split(";")[0] != "application/json"
                or not self.origin_ok(required=True)):
            return self.reply(403, {"error": "forbidden"})
        d = json.loads(self.body_bytes(10_000) or b"{}")
        if not isinstance(d, dict):
            raise ValueError("bad request")
        base = str(d.get("base", ""))
        if not re.fullmatch(r"[0-9a-f]{64}", base):
            return self.reply(400, {"error": "missing base sha256"})
        with DRAFT_LOCK:  # never while an edit or a send of a draft is running
            inkmate.draft_delete(d.get("draft"), base)
        self.reply(200, {"ok": True})

    def retry_sent_copy(self):
        """Retry button for a copy of a sent mail that could not be saved in the server's Sent folder. It only wakes
        the background pusher (push_sent); it never sends. Same checks as /api/seen."""
        if (self.headers.get("Content-Type", "").split(";")[0] != "application/json"
                or not self.origin_ok(required=True)):
            return self.reply(403, {"error": "forbidden"})
        SEEN.wake.set()
        self.reply(200, {"ok": True})

    def approve_and_send(self):
        """D1: the browser sends the SHA-256 it was shown; the server sends only if the draft is identical."""
        if (self.headers.get("Content-Type", "").split(";")[0] != "application/json"
                or not self.origin_ok(required=True)):
            return self.reply(403, {"error": "forbidden"})
        d = json.loads(self.body_bytes(10000) or b"{}")
        key, sha = str(d.get("draft", "")), str(d.get("sha256", ""))
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            return self.reply(400, {"error": "missing sha256"})
        path, _ = find("", DRAFTS, key)  # KeyError -> 404 (e.g. already sent)
        if not SEND_LOCK.acquire(blocking=False):
            return self.reply(409, {"error": "another send is in progress"})
        try:
            try:
                with DRAFT_LOCK:
                    r = inkmate.send_draft(path, sha)
            except inkmate.SendRefused as e:
                return self.reply(409, {"error": str(e)})
            except SystemExit as e:  # inkmate reports login/auth problems via sys.exit
                return self.reply(502, {"error": str(e)})
            except Exception as e:
                return self.reply(502, {"error": f"send failed: {e}"})
        finally:
            SEND_LOCK.release()
        print(time.strftime("%H:%M:%S"), "SENT via", r["account"], "|", r["subject"], flush=True)
        if r.get("sent_copy"):
            SEEN.wake.set()  # push_sent: the copy into the server's Sent folder, then a sync of that account
        elif SYNC:
            threading.Timer(10, SYNC.request, args=(r["account"],)).start()  # copy off: a server that files its own
        self.reply(200, {"ok": True, **r})

    def do_GET(self):
        if not self.local():
            return self.reply(403, "forbidden", "text/plain")
        u = urlsplit(self.path)
        if u.path.startswith("/agent/"):
            return self.agent_api(u)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path in STATIC:  # icons only: no data
            return self.reply(200, (CODE / "web" / u.path[1:]).read_bytes(), STATIC[u.path],
                              {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})
        if u.path == "/healthz":  # Docker's health check: no sign-in, no data
            return self.reply(200, "ok", "text/plain")
        if not (u.path == "/api/cid" and cid_signed(q)) and not self.session_ok():  # signed inline image: see CID_KEY
            if u.path in ("/", "/login"):
                return self.signed_out()
            return self.reply(401, {"error": "not signed in", "signin": True})
        if u.path == "/login":
            return self.redirect()
        if u.path.startswith("/term"):
            return self.proxy_term()
        a, f, k = q.get("a", ""), q.get("f", ""), q.get("k", "")
        try:
            if u.path == "/":
                return self.reply(200, INDEX.read_text(), "text/html",
                                  {"Content-Security-Policy": PAGE_CSP})
            if u.path == "/api/state":
                return self.reply(200, state())
            if u.path == "/api/sessions":
                return self.reply(200, {"sessions": viewerauth.sessions_list(self.session_id())})
            if u.path == "/api/claude-token":
                return self.reply(200, viewerauth.claude_token_status() or {"set": False, "connected": False})
            if u.path == "/setup-password":
                if viewerauth.state() != "legacy":
                    return self.redirect()
                return self.page(200, self.server.wizard.start())
            if u.path == "/api/term-theme":
                return self.reply(200, json.loads(inkmate.read_text(claude_theme_file())))
            if u.path == "/api/ui":
                try:
                    wait = float(q.get("wait", "0"))
                except ValueError:
                    wait = 0.0
                return self.reply(200, {"request": ui_wait(q.get("since", ""), wait), "now": time.time(),
                                        "ttl": inkmate.UI_REQUEST_TTL})
            if u.path == "/api/selection":
                return self.reply(200, selection_view(q.get("id", "")))
            if u.path == "/api/list":
                return self.reply(200, listing(a, f, q.get("q", ""))[::-1])
            if u.path == "/api/thread":
                return self.reply(200, thread_of(a, f, k))
            if u.path == "/api/contacts":
                return self.reply(200, contacts(q.get("q", "")))
            if u.path == "/api/msg":
                return self.reply(200, message(a, f, k))
            if u.path == "/api/body":
                host = f"http://{self.headers['Host']}"
                remote = " https: http:" if q.get("images") == "1" else ""
                csp = ("sandbox allow-popups allow-popups-to-escape-sandbox; default-src 'none'; "
                       f"style-src 'unsafe-inline'{remote}; font-src data:{remote}; "
                       f"img-src {host} data:{remote}")
                return self.reply(200, render(a, f, k, q.get("theme") == "dark", q.get("pal", "a")), "text/html",
                                  {"Content-Security-Policy": csp})
            if u.path in ("/api/att", "/api/cid"):
                part, data = part_bytes(a, f, k, q.get("i"), q.get("c"))
                ctype = part.get_content_type()
                if u.path == "/api/cid" and ctype.startswith("image/") and ctype != "image/svg+xml":
                    return self.reply(200, data, ctype)
                name = part.get_filename() or "attachment"
                vtype = viewable_type(data) if u.path == "/api/att" and q.get("view") == "1" else None
                if vtype:  # open in a tab: the exact sniffed type, nosniff (reply), no scripts, no framing, no opener
                    return self.reply(200, data, vtype, {
                        "Content-Disposition": f"inline; filename*=UTF-8''{quote(name)}",
                        "Content-Security-Policy": VIEW_CSP, "Cross-Origin-Opener-Policy": "same-origin"})
                return self.reply(200, data, "application/octet-stream", {
                    "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})
        except (KeyError, IndexError, StopIteration, FileNotFoundError):
            return self.reply(404, {"error": "not found"})
        except Exception as e:
            return self.reply(500, {"error": str(e)})
        self.reply(404, {"error": "not found"})

    do_HEAD = do_GET

    def do_PATCH(self):  # only the agent API
        u = urlsplit(self.path)
        if not self.local():
            return self.reply(403, {"error": "forbidden"})
        return self.agent_api(u) if u.path.startswith("/agent/") else self.reply(405, {"error": "method not allowed"})

    do_DELETE = do_PATCH


def main(port=8025, interval=600, host="127.0.0.1", push=True):
    global SYNC
    inkmate.ensure_dirs()
    SYNC = Syncer(interval)
    threading.Thread(target=SEEN.loop, daemon=True).start()
    SEEN.wake.set()  # marks queued before a restart
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    try:
        srv.proxy = viewerauth.trusted_proxy()
    except ValueError as e:
        sys.exit(f"INKMATE_TRUSTED_PROXY: {e}")
    viewerauth.cleanup()
    srv.limiter = viewerauth.Limiter()
    srv.wizard = viewerauth.Wizard("/api/auth/password", ("legacy",), srv.limiter)
    srv.gate = SetupGate(host, srv.limiter)
    extra = os.environ.get("INKMATE_ALLOWED_HOSTS", "")  # e.g. localhost:8025 when published by docker
    srv.hosts = {f"127.0.0.1:{port}", f"localhost:{port}", *[h for h in extra.split(",") if h]}
    threading.Thread(target=warm_indexes, daemon=True).start()
    threading.Thread(target=SYNC.loop, daemon=True).start()
    if push:
        threading.Thread(target=PushWatch(SYNC).loop, daemon=True).start()
    print(f"Mail viewer on {host}:{port}  allowed hosts {sorted(srv.hosts)}  "
          f"(full sync every {interval}s{', new mail by push' if push else ''}; Ctrl+C stops)", flush=True)
    st = viewerauth.state()
    if st == "legacy":
        print("No viewer password yet: signed-in browsers keep working; set a password and TOTP in the viewer, or with: "
              "docker compose exec mail inkmate viewer password", flush=True)
    elif st == "locked":
        print("No viewer password and nobody signed in: docker compose exec mail inkmate viewer password", flush=True)
    srv.gate.tick()
    threading.Thread(target=srv.gate.loop, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print()
