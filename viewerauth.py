#!/usr/bin/env python3
"""Sign-in of the viewer: password (argon2id) + TOTP, recovery codes, sessions, the failure limiter and the five
states of an install. Used by webview.py and by `inkmate viewer ...` (mail container only). See docs/login-tls-plan.md.

Everything is in $INKMATE_SECRETS_DIR/viewer/ (mode 600):
  auth.json       {"password": argon2id hash, "totp": {"secret", "last_step"}, "recovery": [sha256, ...]}
  setup-done      written with the first password + TOTP; nothing deletes it
  sessions.json   {sha256 of the session id: {created, expires, last_used, label, ip, method}}
  setup-open      `inkmate viewer setup` touches it to reopen the setup window of a fresh install
There is no password-only state: auth.json is only ever written with a confirmed TOTP secret.
The third-party libraries are imported where used, so importing this module needs only the standard library.
"""
import base64, contextlib, fcntl, hashlib, hmac, ipaddress, json, os, re, secrets, socket, sys, threading, time
from pathlib import Path

import inkmate

SESSION_TTL = 30 * 86400
SESSION_RENEW = 86400        # a used session gets its 30 days back at most once a day (one write a day, not per request)
MIN_PASSWORD = 12
MAX_PASSWORD = 200
ISSUER = "Inkmate"
RECOVERY_CODES = 10
_SESS_CACHE = {}             # (mtime_ns, size) -> sessions, so a check does not read the file on every request


# ---------- files ----------

def auth_dir():
    base = os.environ.get("INKMATE_SECRETS_DIR")
    if not base:
        sys.exit("Viewer sign-in lives in the secrets folder (INKMATE_SECRETS_DIR): run this in the mail container, "
                 "e.g. docker compose exec mail inkmate viewer status")
    d = Path(base) / "viewer"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


@contextlib.contextmanager
def lock():
    """Between processes (the server and `inkmate viewer ...`) and threads. Not reentrant."""
    with open(auth_dir() / ".lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _load(name):
    try:
        d = json.loads((auth_dir() / name).read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _write(name, text):
    p = auth_dir() / name
    tmp = p.with_name(f".{name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, p)


def _save(name, data):
    _write(name, json.dumps(data))


def _h(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def public_url():
    """The viewer's address as the browser sees it: INKMATE_PUBLIC_URL, else the first allowed host."""
    url = os.environ.get("INKMATE_PUBLIC_URL", "").rstrip("/")
    if url:
        return url
    hosts = [h for h in os.environ.get("INKMATE_ALLOWED_HOSTS", "").split(",") if h]
    return f"http://{hosts[0] if hosts else 'localhost:8025'}"


def setup_port():
    return int(os.environ.get("INKMATE_SETUP_PORT") or 8026)


def setup_window():
    return int(os.environ.get("INKMATE_SETUP_WINDOW") or 600)


def setup_hosts(port=None):
    port = port or setup_port()
    extra = [h for h in os.environ.get("INKMATE_SETUP_HOSTS", "").split(",") if h]  # the published port, from compose
    return {f"localhost:{port}", f"127.0.0.1:{port}", *extra}


def setup_url():
    extra = [h for h in os.environ.get("INKMATE_SETUP_HOSTS", "").split(",") if h]
    return f"http://{extra[0] if extra else f'localhost:{setup_port()}'}"


# ---------- state of the install ----------

def load_auth():
    """auth.json, or None if there is none or it is not complete (then nobody can sign in: it fails closed)."""
    d = _load("auth.json")
    t = d.get("totp")
    if not (isinstance(d.get("password"), str) and isinstance(t, dict) and isinstance(t.get("secret"), str)
            and t["secret"] and isinstance(d.get("recovery"), list)):
        return None
    return d


def _has_data():
    """True if this install has been used: any account config or any mail folder."""
    root = inkmate.ROOT
    try:
        if any((root / "config" / "accounts").iterdir()):
            return True
    except FileNotFoundError:
        pass
    try:
        return any(p.is_dir() for p in (root / "Maildir").iterdir())
    except FileNotFoundError:
        return False


def is_fresh():
    """Nothing says this install was ever used. Only then may the setup wizard be offered. Each of these alone says
    it was: auth.json (also a broken one), setup-done, a session, an account config, a mail folder."""
    d = auth_dir()
    return not ((d / "auth.json").exists() or (d / "setup-done").exists() or _load("sessions.json") or _has_data())


def state():
    """'normal' (password set), 'fresh' (setup wizard), 'legacy' (no password, someone still signed in), 'locked'
    (no password, nobody signed in: only `viewer password` on the host helps)."""
    if load_auth():
        return "normal"
    if is_fresh():
        return "fresh"
    return "legacy" if sessions_valid() else "locked"


def secured_on():
    try:
        return (auth_dir() / "setup-done").read_text().strip() or None
    except FileNotFoundError:
        return None


def cleanup():
    """At start: the one-time sign-in links are gone."""
    (auth_dir() / "codes.json").unlink(missing_ok=True)


# ---------- password, TOTP, recovery codes ----------

def _hasher():
    from argon2 import PasswordHasher
    return PasswordHasher()


def password_problem(pw):
    if len(pw) < MIN_PASSWORD:
        return f"The password needs at least {MIN_PASSWORD} characters."
    if len(pw) > MAX_PASSWORD:
        return f"The password can have at most {MAX_PASSWORD} characters."
    return None


def hash_password(pw):
    problem = password_problem(pw)
    if problem:
        raise ValueError(problem)
    return _hasher().hash(pw)


def generate_password():
    return secrets.token_urlsafe(18)  # 24 characters


def check_password(encoded, pw):
    from argon2.exceptions import Argon2Error, InvalidHashError
    try:
        return _hasher().verify(encoded, pw[:MAX_PASSWORD + 1])
    except (Argon2Error, InvalidHashError):
        return False


def new_totp_secret():
    import pyotp
    return pyotp.random_base32()


def totp_uri(secret):
    import pyotp
    host = re.sub(r"^https?://", "", public_url())
    return pyotp.TOTP(secret).provisioning_uri(name=host, issuer_name=ISSUER)


def totp_step(secret, code, last_step=0, now=None):
    """The 30 s time step `code` belongs to (the current one or a neighbour, newer than last_step), else None."""
    import pyotp
    code = re.sub(r"\s", "", code or "")
    if not re.fullmatch(r"[0-9]{6}", code):
        return None
    totp, step = pyotp.TOTP(secret), int((now or time.time()) // 30)
    found = None
    for s in (step - 1, step, step + 1):
        if hmac.compare_digest(totp.at(s * 30), code) and s > last_step:
            found = s
    return found


def qr_svg(uri):
    import io, segno
    out = io.BytesIO()
    segno.make(uri, error="m").save(out, kind="svg", scale=5, border=3, dark="#000", light="#fff", xmldecl=False,
                                    svgns=True, nl=False)
    return out.getvalue().decode()


def qr_terminal(uri, out=None):
    import segno
    segno.make(uri, error="m").terminal(out=out, compact=True, border=2)


def _norm_recovery(code):
    return re.sub(r"[\s-]", "", code or "").lower()


def new_recovery_codes():
    """RECOVERY_CODES codes like 'abcd-efgh-ijkl' (60 bits each)."""
    codes = []
    for _ in range(RECOVERY_CODES):
        s = base64.b32encode(secrets.token_bytes(8)).decode().lower()[:12]
        codes.append("-".join(s[i:i + 4] for i in (0, 4, 8)))
    return codes


def recovery_hashes(codes):
    return [_h(_norm_recovery(c)) for c in codes]


def write_auth(password_hash, secret, last_step, codes, only_if=None):
    """The first password + TOTP (or a whole new set): auth.json and setup-done. only_if: states in which this may
    happen, checked under the lock (the wizard must not overwrite what was set up meanwhile)."""
    with lock():
        if only_if and state() not in only_if:
            return False
        _save("auth.json", {"password": password_hash, "totp": {"secret": secret, "last_step": last_step},
                            "recovery": recovery_hashes(codes)})
        if not secured_on():
            _write("setup-done", time.strftime("%Y-%m-%d %H:%M") + "\n")
    return True


def set_password(password_hash):
    """A new password for an install that has TOTP already."""
    with lock():
        auth = load_auth()
        if not auth:
            return False
        auth["password"] = password_hash
        _save("auth.json", auth)
    return True


def reset_auth():
    """Delete password, TOTP and recovery codes and end all sessions. setup-done stays: no wizard after this."""
    with lock():
        if not secured_on() and load_auth():
            _write("setup-done", time.strftime("%Y-%m-%d %H:%M") + "\n")
        (auth_dir() / "auth.json").unlink(missing_ok=True)
        _save("sessions.json", {})


def verify_login(password, code):
    """True if the password is right AND the code is a fresh TOTP code or an unused recovery code (spent by this).
    Both are always checked, so neither the answer nor the time tells which one was wrong."""
    with lock():
        auth = load_auth()
        if not auth:
            return False
        pw_ok = check_password(auth["password"], password or "")
        step = totp_step(auth["totp"]["secret"], code, auth["totp"].get("last_step", 0))
        rec = _h(_norm_recovery(code))
        rec_ok = rec in auth["recovery"]
        if not (pw_ok and (step is not None or rec_ok)):
            return False
        if step is not None:
            auth["totp"]["last_step"] = step
        else:
            auth["recovery"].remove(rec)
        if _hasher().check_needs_rehash(auth["password"]):
            auth["password"] = _hasher().hash(password)
        _save("auth.json", auth)
    return True


# ---------- sessions ----------

def device_label(ua):
    """'Firefox on Android' from a User-Agent header (only for the list of sessions)."""
    ua = ua or ""
    browser = next((n for k, n in (("Edg", "Edge"), ("OPR/", "Opera"), ("Firefox", "Firefox"), ("FxiOS", "Firefox"),
                                   ("CriOS", "Chrome"), ("Chrome", "Chrome"), ("Safari", "Safari"), ("curl", "curl"),
                                   ("Python", "script")) if k in ua), "Unknown browser")
    system = next((n for k, n in (("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"), ("Windows", "Windows"),
                                  ("Mac OS", "macOS"), ("CrOS", "ChromeOS"), ("Linux", "Linux")) if k in ua), None)
    return f"{browser} on {system}" if system else browser


def session_new(label="", ip="", method="password"):
    sid, now = secrets.token_urlsafe(32), time.time()
    with lock():
        sess = {k: v for k, v in _load("sessions.json").items() if v.get("expires", 0) > now}
        sess[_h(sid)] = {"created": now, "expires": now + SESSION_TTL, "last_used": now, "label": label[:80],
                         "ip": ip[:64], "method": method}
        _save("sessions.json", sess)
    return sid


def session_check(sid):
    """None if sid is no valid session; else True when it was renewed now (the caller re-sends the cookie), or False."""
    if not isinstance(sid, str) or not 10 < len(sid) < 200:
        return None
    p, now = auth_dir() / "sessions.json", time.time()
    try:
        st = p.stat()
    except FileNotFoundError:
        return None
    ck = (str(p), st.st_mtime_ns, st.st_size, st.st_ino)
    sess = _SESS_CACHE.get(ck)
    if sess is None:
        sess = _load("sessions.json")
        _SESS_CACHE.clear()
        _SESS_CACHE[ck] = sess
    e = sess.get(_h(sid))
    if not e or e.get("expires", 0) <= now:
        return None
    if e["expires"] - now > SESSION_TTL - SESSION_RENEW:
        return False
    with lock():
        cur = _load("sessions.json")
        if _h(sid) not in cur:  # signed out meanwhile
            return None
        cur[_h(sid)].update(expires=now + SESSION_TTL, last_used=now)
        _save("sessions.json", {k: v for k, v in cur.items() if v.get("expires", 0) > now})
    return True


def _live_sessions():
    now = time.time()
    return {k: v for k, v in _load("sessions.json").items() if v.get("expires", 0) > now}


def sessions_valid():
    return len(_live_sessions())


def sessions_list(current_sid=None):
    """Newest use first. The id is a prefix of the stored hash, never the cookie value. Entries from before this
    version have no label and were made with a sign-in link."""
    cur = _h(current_sid) if current_sid else None
    out = [{"id": k[:12], "label": v.get("label") or "Unknown device", "ip": v.get("ip") or "",
            "created": v.get("created"), "last_used": v.get("last_used") or v.get("created"),
            "method": v.get("method") or "link", "current": k == cur} for k, v in _live_sessions().items()]
    return sorted(out, key=lambda s: s["last_used"] or 0, reverse=True)


def session_revoke(prefix):
    """End the session with this 12-character id. True if there was one."""
    if not isinstance(prefix, str) or not re.fullmatch(r"[0-9a-f]{12}", prefix):
        return False
    with lock():
        sess = _live_sessions()
        keep = {k: v for k, v in sess.items() if not k.startswith(prefix)}
        _save("sessions.json", keep)
    return len(keep) < len(sess)


def session_end(sid):
    return session_revoke(_h(sid)[:12]) if sid else False


def sessions_clear():
    with lock():
        n = sessions_valid()
        _save("sessions.json", {})
    return n


# ---------- the Claude token (entered in the viewer, read by the claude container) ----------
# Write-only for the viewer: it can be saved and replaced, never read back or logged.

def _claude_token_file():
    d = os.environ.get("INKMATE_CLAUDE_SECRETS_DIR")  # the claude-secrets volume (mail container)
    return Path(d) / "oauth-token" if d else None


def claude_token_status():
    """None if this viewer cannot set a token; else {"set": a token is saved, "connected": Claude has one, or was
    signed in inside its terminal (the claude container says so with a marker file)}."""
    f = _claude_token_file()
    if f is None:
        return None
    try:
        have = f.stat().st_size > 0
    except OSError:
        have = False
    marker = os.environ.get("INKMATE_CLAUDE_OWN_LOGIN", "")
    return {"set": have, "connected": have or bool(marker and Path(marker).exists())}


def save_claude_token(token):
    f = _claude_token_file()
    if f is None:
        raise ValueError("no folder for the Claude token in this setup")
    token = re.sub(r"\s+", "", token) if isinstance(token, str) else ""  # a long token is often pasted wrapped
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,1000}", token):
        raise ValueError("That does not look like a token from `claude setup-token`.")
    tmp = f.with_name(f".oauth-token.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(token)
    os.replace(tmp, f)


# ---------- client address, failure limiter ----------

_PROXY_CACHE = {}  # host name -> (looked up at, networks)


def trusted_proxy():
    """Whose X-Forwarded-For is believed (INKMATE_TRUSTED_PROXY): an address, a CIDR, a host name, or "" (nobody).
    Raises ValueError for something that is none of these."""
    v = os.environ.get("INKMATE_TRUSTED_PROXY", "").strip()
    if not v:
        return None
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", v):
        return v  # a container name such as "caddy": looked up when needed, its address changes
    return ipaddress.ip_network(v, strict=False)


def proxy_networks(proxy):
    """The networks a trusted_proxy() value stands for now; a name that does not resolve stands for none."""
    if proxy is None or not isinstance(proxy, str):
        return [] if proxy is None else [proxy]
    at, nets = _PROXY_CACHE.get(proxy, (None, []))
    if at is None or time.monotonic() - at > 10:
        try:
            nets = [ipaddress.ip_network(i[4][0]) for i in socket.getaddrinfo(proxy, None)]
        except (OSError, ValueError):
            nets = []
        _PROXY_CACHE[proxy] = (time.monotonic(), nets)
    return nets


def _address(addr):
    try:
        a = ipaddress.ip_address(addr)
    except ValueError:
        return None
    return getattr(a, "ipv4_mapped", None) or a


def from_proxy(peer, proxy):
    a = _address(peer)
    return a is not None and any(a.version == n.version and a in n for n in proxy_networks(proxy))


def gateways(routes):
    """The addresses through which the host reaches this container, from the text of /proc/net/route: the default
    gateway, and the first address of every directly connected network (Docker's bridge gateway)."""
    out = set()
    for line in routes.splitlines()[1:]:
        f = line.split()
        if len(f) < 8 or f[0] == "lo":
            continue
        dest, gw, mask = (int.from_bytes(int(x, 16).to_bytes(4, "little"), "big") for x in (f[1], f[2], f[7]))
        if gw:
            out.add(ipaddress.ip_address(gw))
        elif 0 < mask < 0xfffffffe:
            out.add(ipaddress.ip_address(dest + 1))
    return out


def setup_peer_ok(peer):
    """Who may talk to the setup wizard: this container itself and the host (which arrives from the Docker gateway),
    never another container on a shared network. INKMATE_SETUP_PEERS adds addresses or CIDRs, for Docker set-ups
    where the host shows up differently."""
    a = _address(peer)
    if a is None:
        return False
    try:
        routes = Path("/proc/net/route").read_text()
    except OSError:
        routes = ""
    if a.is_loopback or a in gateways(routes):
        return True
    for v in os.environ.get("INKMATE_SETUP_PEERS", "").split(","):
        with contextlib.suppress(ValueError):
            if v.strip() and a in ipaddress.ip_network(v.strip(), strict=False):
                return True
    return False


def client_ip(peer, forwarded_for, proxy):
    """The browser's address. Behind the trusted proxy: the LAST X-Forwarded-For entry, the one that proxy added.
    Earlier entries are whatever the client sent (nginx appends to them), so they must not choose the limiter bucket."""
    if not forwarded_for or not from_proxy(peer, proxy):
        return peer
    last = forwarded_for.split(",")[-1].strip()
    try:
        return str(ipaddress.ip_address(last))
    except ValueError:
        return peer


class Limiter:
    """Failed sign-in attempts, in memory. Per client: FREE failures in WINDOW seconds, then a lock that doubles from
    30 s to 15 minutes. From anywhere: after more than GLOBAL failures in WINDOW, one attempt per minute.
    Callers hold `guard` around check, verify and record, so parallel requests cannot all pass the check first."""
    WINDOW, FREE, FIRST_LOCK, MAX_LOCK, GLOBAL, SLOW = 900, 3, 30, 900, 20, 60

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.guard = threading.Lock()
        self.clients = {}  # ip -> [failure times, locks so far, locked until]
        self.failures = []
        self.last_attempt = None

    def _prune(self, now):
        old = now - self.WINDOW
        self.failures = [t for t in self.failures if t > old]
        for ip, c in list(self.clients.items()):
            c[0] = [t for t in c[0] if t > old]
            if not c[0] and c[2] <= now:
                del self.clients[ip]

    def wait(self, ip):
        """Seconds this client has to wait before the next attempt (0 = go on)."""
        now = self.clock()
        self._prune(now)
        c = self.clients.get(ip)
        w = max(0.0, c[2] - now) if c else 0.0
        if len(self.failures) > self.GLOBAL and self.last_attempt is not None:
            w = max(w, self.last_attempt + self.SLOW - now)
        return int(w) + 1 if w > 0 else 0

    def record(self, ip, ok):
        now = self.clock()
        self.last_attempt = now
        if ok:
            self.clients.pop(ip, None)
            return
        self.failures.append(now)
        c = self.clients.setdefault(ip, [[], 0, 0.0])
        c[0].append(now)
        print(time.strftime("%H:%M:%S"), f"viewer: failed sign-in attempt from {ip}", flush=True)
        if len(c[0]) > self.FREE:
            seconds = min(self.FIRST_LOCK * 2 ** c[1], self.MAX_LOCK)
            c[1] += 1
            c[2] = now + seconds
            print(time.strftime("%H:%M:%S"), f"viewer: {ip} has to wait {seconds}s", flush=True)


# ---------- the setup wizard (setup listener, and "Set password and TOTP" of a signed-in Legacy session) ----------

PAGE_STYLE = (
    "body{font:15px/1.55 system-ui,sans-serif;max-width:560px;margin:8vh auto;padding:0 20px;color:#1d2733}"
    "h1{font-size:20px}.m{color:#5a6b7d}.e{color:#b00020;font-weight:600}"
    "code,pre{background:#eef2f6;border-radius:5px}code{padding:2px 6px;word-break:break-all}pre{padding:10px 14px}"
    "label{display:block;margin:12px 0 4px}input[type=password],input[type=text]{font:inherit;width:100%;"
    "box-sizing:border-box;padding:8px 10px;border:1px solid #c4ccd4;border-radius:8px}"
    "button{font:inherit;margin:16px 8px 0 0;padding:8px 18px;border-radius:8px;border:1px solid #c4ccd4;"
    "background:#fff;cursor:pointer}button.go{background:#1d4f91;border-color:#1d4f91;color:#fff}")
PAGE_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'")


def page(title, body):
    """A small self-contained page without scripts and without any data."""
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Inkmate: {title}</title>'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><link rel="icon" href="/favicon.svg">'
            f"<style>{PAGE_STYLE}</style></head><body><h1>Inkmate: {title}</h1>{body}</body></html>")


class Wizard:
    """Password -> authenticator + one code -> recovery codes -> saved. Nothing is written before the last step. What
    is entered waits in memory under a random id carried in a hidden field (no cookie). One per listener."""
    TTL, MAX = 900, 8

    def __init__(self, action, states, limiter):
        self.action, self.states, self.limiter = action, states, limiter  # states: in which it may save
        self.flows, self.guard = {}, threading.Lock()

    def _form(self, inner):
        return f'<form method="post" action="{self.action}" autocomplete="off">{inner}</form>'

    def start(self, error=""):
        body = (error and f'<p class="e">{error}</p>') + (
            "<p>Sign-in to the viewer needs a password and a code from an authenticator app (Microsoft or Google "
            "Authenticator, Aegis, 2FAS, Bitwarden, ...). Step 1 of 3: the password.</p>") + self._form(
            f'<label for="p1">Password (at least {MIN_PASSWORD} characters)</label>'
            '<input id="p1" type="password" name="password" autocomplete="new-password">'
            '<label for="p2">The same again</label>'
            '<input id="p2" type="password" name="password2" autocomplete="new-password">'
            '<button class="go" name="step" value="password">Continue</button>'
            '<button name="step" value="generate">Generate one for me</button>')
        return page("set up sign-in", body)

    def _authenticator(self, fid, flow, error=""):
        pw = flow.get("show")
        body = (error and f'<p class="e">{error}</p>') + (
            (f"<p><b>Your password</b> (shown only now, save it): <br><code>{pw}</code></p>" if pw else "")
            + "<p>Step 2 of 3: scan this with your authenticator app, then type the 6-digit code it shows.</p>"
            + qr_svg(totp_uri(flow["secret"]))
            + f'<p class="m">Cannot scan? Enter this key by hand: <code>{flow["secret"]}</code></p>'
            + self._form(f'<input type="hidden" name="flow" value="{fid}">'
                         '<label for="c">Code</label><input id="c" type="text" name="code" inputmode="numeric" '
                         'autocomplete="one-time-code" autofocus>'
                         '<button class="go" name="step" value="code">Confirm</button>'))
        return page("authenticator app", body)

    def _recovery(self, fid, flow, error=""):
        body = (error and f'<p class="e">{error}</p>') + (
            "<p>Step 3 of 3: <b>recovery codes</b>. Each works once instead of an authenticator code, for when your "
            "phone is lost. They are shown only now.</p><pre>" + "\n".join(flow["codes"]) + "</pre>"
            + self._form(f'<input type="hidden" name="flow" value="{fid}">'
                         '<label><input type="checkbox" name="saved" value="1"> I saved these codes</label>'
                         '<button class="go" name="step" value="finish">Finish</button>'))
        return page("recovery codes", body)

    def post(self, form, ip):
        """One submitted step: (HTTP status, page), or (303, None) when the password and TOTP are saved."""
        with self.guard:
            now = time.time()
            self.flows = {k: v for k, v in self.flows.items() if v["expires"] > now}
            step = form.get("step", "")
            if step in ("password", "generate"):
                if step == "generate":
                    pw = show = generate_password()
                else:
                    pw, show = form.get("password", ""), None
                    problem = password_problem(pw) or (pw != form.get("password2", "") and "The two passwords differ.")
                    if problem:
                        return 400, self.start(problem)
                while len(self.flows) >= self.MAX:
                    del self.flows[next(iter(self.flows))]
                fid = secrets.token_urlsafe(18)
                flow = self.flows[fid] = {"hash": hash_password(pw), "show": show, "secret": new_totp_secret(),
                                          "expires": now + self.TTL, "codes": None}
                return 200, self._authenticator(fid, flow)
            fid = form.get("flow", "")
            flow = self.flows.get(fid)
            if flow is None:
                return 400, self.start("That took too long. Please start again.")
            if step == "code":
                with self.limiter.guard:
                    wait = self.limiter.wait(ip)
                    if wait:
                        return 429, self._authenticator(fid, flow, f"Too many wrong codes. Wait {wait} seconds.")
                    found = totp_step(flow["secret"], form.get("code", ""))
                    self.limiter.record(ip, found is not None)
                if found is None:
                    return 403, self._authenticator(fid, flow, "Wrong code. Check the clock of your phone and try the "
                                                              "current one.")
                flow.update(step=found, codes=new_recovery_codes(), show=None)
                return 200, self._recovery(fid, flow)
            if step == "finish" and flow["codes"]:
                if form.get("saved") != "1":
                    return 400, self._recovery(fid, flow, "Save the codes first, then tick the box.")
                ok = write_auth(flow["hash"], flow["secret"], flow["step"], flow["codes"], only_if=self.states)
                self.flows.clear()
                if not ok:
                    return 409, page("set up sign-in", "<p>Sign-in was set up (or this install changed) meanwhile; "
                                                       "nothing was saved here.</p>")
                print(time.strftime("%H:%M:%S"), "viewer: password and TOTP set", flush=True)
                return 303, None
            return 400, self.start("Please start again.")
