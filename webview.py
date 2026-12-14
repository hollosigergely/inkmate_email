#!/usr/bin/env python3
"""Local, read-only web viewer for the downloaded mail. Start it with ./mailtool.py serve.

- Listens on 127.0.0.1 only and accepts only localhost Host headers.
- Runs `mailtool.py sync` every --interval seconds (that sync is read-only on the server).
- Never sends mail and never changes anything on the server; read/unread marks made in
  the browser stay in the browser.
"""
import email, email.utils, hashlib, json, os, re, subprocess, sys, threading, time
from email import policy
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import mailtool

ROOT = mailtool.ROOT
MAILDIR = ROOT / "Maildir"
DRAFTS = "Drafts"
FOLDERS = [f.replace("/", "_") for f in mailtool.CFG["folders"]]
INDEX = ROOT / "web" / "index.html"
REMOTE = re.compile(r"""(?:src|background)\s*=\s*["']?\s*(?:https?:)?//|url\(\s*["']?\s*(?:https?:)?//""", re.I)
URL = re.compile(r"https?://[^\s<>&\"']+")

_cache, _lock = {}, threading.Lock()


# ---------- reading the local folders ----------

def files_of(folder):
    """[(key, path, flags)] of one folder, straight from disk. Keys match mailbox.Maildir's."""
    if folder == DRAFTS:
        return [(p.name, p, "S") for p in sorted((ROOT / "drafts").glob("*.eml"))]
    if folder not in FOLDERS:
        raise KeyError(folder)
    out = []
    for sub in ("new", "cur"):
        d = MAILDIR / folder / sub
        if d.is_dir():
            for e in os.scandir(d):
                if e.is_file() and not e.name.startswith("."):
                    key, _, info = e.name.partition(":")
                    out.append((key, Path(e.path), info[2:] if info.startswith("2,") else ""))
    return out


def find(folder, key):
    for k, p, f in files_of(folder):
        if k == key:
            return p, f
    raise KeyError(key)


def parse(path):
    return email.message_from_bytes(path.read_bytes(), policy=policy.default)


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


def body_text(m):
    try:
        b = m.get_body(preferencelist=("plain", "html"))
    except Exception:
        return ""
    if b is None:
        return ""
    c = content(b)
    return mailtool.html_to_text(c) if b.get_content_type() == "text/html" else c


def summary(folder, key, path, flags):
    st = path.stat()
    ck = (str(path), st.st_mtime_ns)
    with _lock:
        if ck in _cache:
            return _cache[ck]
    s = {"key": key, "ts": 0, "from": "", "to": "", "subject": "", "snippet": "",
         "unread": "S" not in flags, "att": False, "_text": ""}
    try:
        m = parse(path)
        try:  # same date logic as mailtool.load, so the numbers match `show NUM`
            s["ts"] = email.utils.parsedate_to_datetime(m["Date"]).timestamp()
        except (TypeError, ValueError):
            pass
        if not s["ts"] and folder == DRAFTS:
            s["ts"] = st.st_mtime
        name, addr = email.utils.parseaddr(hdr(m, "From"))
        tname, taddr = email.utils.parseaddr(hdr(m, "To"))
        text = body_text(m)
        s.update({"from": name or addr, "to": tname or taddr, "subject": hdr(m, "Subject"),
                  "snippet": " ".join(text.split())[:180],
                  "att": any(True for _ in m.iter_attachments()),
                  "_text": " ".join([hdr(m, h) for h in ("From", "To", "Cc", "Subject")]
                                    + [text]).lower()})
    except Exception as e:
        s["subject"] = f"(cannot read: {e})"
    with _lock:
        _cache[ck] = s
    return s


def listing(folder, q=""):
    """Messages oldest first with their 1-based number (the same NUM as mailtool.py show)."""
    items = sorted((summary(folder, k, p, f) for k, p, f in files_of(folder)),
                   key=lambda s: (s["ts"], s["key"]))
    words = q.lower().split()
    out = []
    for n, s in enumerate(items, 1):
        if all(w in s["_text"] for w in words):
            out.append({**{k: v for k, v in s.items() if k != "_text"}, "num": n})
    return out


def message(folder, key):
    path, flags = find(folder, key)
    m = parse(path)
    num = next(s["num"] for s in listing(folder) if s["key"] == key)
    atts = []
    for i, part in enumerate(m.iter_attachments()):
        atts.append({"i": i, "name": part.get_filename() or f"attachment-{i + 1}",
                     "type": part.get_content_type(), "size": len(part.get_payload(decode=True) or b"")})
    try:
        b = m.get_body(preferencelist=("html", "plain"))
    except Exception:
        b = None
    is_html = b is not None and b.get_content_type() == "text/html"
    return {"key": key, "num": num, "folder": folder, "unread": "S" not in flags,
            "headers": {h: hdr(m, h) for h in ("Subject", "From", "To", "Cc", "Date",
                                                 "In-Reply-To") if hdr(m, h)},
            "attachments": atts, "html": is_html,
            "remote_images": bool(is_html and REMOTE.search(content(b)))}


def render(folder, key):
    """The message body as a standalone HTML document (served sandboxed, scripts off)."""
    m = parse(find(folder, key)[0])
    try:
        b = m.get_body(preferencelist=("html", "plain"))
    except Exception:
        b = None
    head = '<meta charset="utf-8"><meta name="referrer" content="no-referrer"><base target="_blank">'
    if b is None:
        return head + "<p><i>(no text body)</i></p>"
    if b.get_content_type() == "text/html":
        doc = re.sub(r"(?<=[\"'=(])\s*cid:([^\"'\s)>]+)",
                     lambda x: f"/api/cid?f={quote(folder)}&k={quote(key)}&c={quote(x.group(1))}",
                     content(b), flags=re.I)
        return head + doc
    text = URL.sub(lambda x: f'<a href="{x.group(0)}">{x.group(0)}</a>', escape(content(b), quote=False))
    return (head + '<pre style="white-space:pre-wrap;word-wrap:break-word;margin:0;'
            'font:14px/1.55 system-ui,sans-serif;color:#1f2328">' + text + "</pre>")


def part_bytes(folder, key, i=None, cid=None):
    m = parse(find(folder, key)[0])
    if i is not None:
        part = list(m.iter_attachments())[int(i)]
    else:
        part = next(p for p in m.walk() if (p.get("Content-ID") or "").strip("<> ") == cid)
    return part, part.get_payload(decode=True) or b""


# ---------- background sync ----------

class Syncer:
    def __init__(self, interval):
        self.interval = interval
        self.wake = threading.Event()
        self.st = {"running": False, "last": None, "ok": None, "msg": "", "next": None,
                   "interval": interval}

    def loop(self):
        while True:
            self.run_once()
            self.st["next"] = time.time() + self.interval
            self.wake.wait(self.interval)
            self.wake.clear()

    def run_once(self):
        self.st.update(running=True, next=None)
        try:
            r = subprocess.run([sys.executable, str(ROOT / "mailtool.py"), "sync"], cwd=ROOT,
                               capture_output=True, text=True, timeout=900)
            ok, out = r.returncode == 0, (r.stdout + r.stderr).strip()
        except subprocess.TimeoutExpired:
            ok, out = False, "sync timed out after 15 minutes"
        except Exception as e:
            ok, out = False, str(e)
        if not ok and "login" in out.lower():
            out += "\n→ run ./mailtool.py login in a terminal"
        self.st.update(running=False, last=time.time(), ok=ok, msg=out[-600:])
        print(time.strftime("%H:%M:%S"), "sync", "ok" if ok else "FAILED", "|",
              out.replace("\n", "; ")[:300], flush=True)


SYNC = None


def state():
    h, unread, drafts = hashlib.sha1(), {}, 0
    for f in FOLDERS + [DRAFTS]:
        fs = sorted(files_of(f), key=lambda x: x[0])
        for k, p, fl in fs:
            h.update(f"{f}/{p.name}/{p.stat().st_mtime_ns if f == DRAFTS else ''}\n".encode())
        if f == DRAFTS:
            drafts = len(fs)
        else:
            unread[f] = [k for k, p, fl in fs if "S" not in fl]
    return {"version": h.hexdigest(), "folders": FOLDERS, "unread": unread, "drafts": drafts,
            "sync": SYNC.st, "now": time.time()}


# ---------- HTTP ----------

PAGE_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; "
            "img-src 'self' data:; frame-src 'self'; frame-ancestors 'none'")


class Handler(BaseHTTPRequestHandler):
    server_version = "mailview"

    def log_message(self, *a):
        pass

    def reply(self, code, body, ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode()
            ctype += "; charset=utf-8" if "charset" not in ctype else ""
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def local(self):
        # Only localhost Host headers: blocks DNS-rebinding pages from reading the mail.
        return self.headers.get("Host", "") in self.server.hosts

    def do_POST(self):
        origin = self.headers.get("Origin")
        if not self.local() or (origin and urlsplit(origin).netloc not in self.server.hosts):
            return self.reply(403, {"error": "forbidden"})
        if urlsplit(self.path).path == "/api/sync":
            SYNC.wake.set()
            return self.reply(200, {"ok": True})
        self.reply(404, {"error": "not found"})

    def do_GET(self):
        if not self.local():
            return self.reply(403, "forbidden", "text/plain")
        u = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        f, k = q.get("f", ""), q.get("k", "")
        try:
            if u.path == "/":
                return self.reply(200, INDEX.read_text(), "text/html",
                                  {"Content-Security-Policy": PAGE_CSP})
            if u.path == "/api/state":
                return self.reply(200, state())
            if u.path == "/api/list":
                return self.reply(200, listing(f, q.get("q", ""))[::-1])
            if u.path == "/api/msg":
                return self.reply(200, message(f, k))
            if u.path == "/api/body":
                host = f"http://{self.headers['Host']}"
                remote = " https: http:" if q.get("images") == "1" else ""
                csp = ("sandbox allow-popups allow-popups-to-escape-sandbox; default-src 'none'; "
                       f"style-src 'unsafe-inline'{remote}; font-src data:{remote}; "
                       f"img-src {host} data:{remote}")
                return self.reply(200, render(f, k), "text/html", {"Content-Security-Policy": csp})
            if u.path in ("/api/att", "/api/cid"):
                part, data = part_bytes(f, k, q.get("i"), q.get("c"))
                ctype = part.get_content_type()
                if u.path == "/api/cid" and ctype.startswith("image/") and ctype != "image/svg+xml":
                    return self.reply(200, data, ctype)
                name = part.get_filename() or "attachment"
                return self.reply(200, data, "application/octet-stream", {
                    "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})
        except (KeyError, IndexError, StopIteration, FileNotFoundError):
            return self.reply(404, {"error": "not found"})
        except Exception as e:
            return self.reply(500, {"error": str(e)})
        self.reply(404, {"error": "not found"})


def main(port=8025, interval=120):
    global SYNC
    SYNC = Syncer(interval)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    srv.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    threading.Thread(target=SYNC.loop, daemon=True).start()
    print(f"Mail viewer: http://localhost:{port}  (sync every {interval}s; Ctrl+C stops)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print()
