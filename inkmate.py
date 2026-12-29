#!/usr/bin/env python3
"""Inkmate: multi-account mail helper (Outlook / Microsoft 365 via OAuth2, Gmail and other IMAP via password).

  inkmate account add outlook|gmail|imap add an account (prompts; --non-interactive with flags)
  inkmate account list|remove|rename|default  manage accounts
  inkmate login [ACCOUNT]               one-time sign-in (device code, or password prompt)
  inkmate sync [ACCOUNT] [--days N]     IMAP sync into Maildir/<account>/ (all accounts by default): new mail, read state
  inkmate list [FOLDER] [-n N]          list the newest mails of a local folder (default INBOX)
  inkmate search WORDS...               full-text search over all mail: from:anna "exact phrase" -word after:2025-01
  inkmate show NUM [FOLDER]             read one mail as text   (or: show "work INBOX #55")
  inkmate thread "work INBOX #55"       the conversation that mail belongs to (all folders and accounts)
  inkmate attachments "work INBOX #55"   unpack its attachments into attachments/work/INBOX/<key>/
  inkmate delete "work INBOX #55"       delete it (asks first): moved to the Trash on the server (the user's command)
  inkmate draft ...                     build a reply/forward/new draft (.eml + .preview.html) in drafts/
  inkmate check drafts/x.eml            approval summary: sending account, recipients, attachments, hashes
  inkmate ui open|draft|folder|search|show ...  show a mail, a draft, a folder, a search or picked mails in the viewer
  inkmate propose delete|star|unstar|read|unread REFS --reason R   the user approves (or declines) it in the viewer
  inkmate send drafts/x.eml             send one draft (the user's own command; Claude never runs it)
  inkmate serve [--port 8025]           web viewer with automatic sync and the "Approve & send" button

Every command takes --account/-a ID (default: the only account, or settings.json "default_account").
A mail is referred to as "<account> <folder> #NUM", e.g. "work INBOX #55".
Inkmate runs in its Docker stack (docker-compose.yml): the commands above are `inkmate ...` inside the containers.
Data (mail, drafts, config) lives in $INKMATE_ROOT (/app/data in the containers). Secrets (tokens, passwords) are files,
mode 600, in $INKMATE_SECRETS_DIR (/secrets, only in the mail container); they are never printed.
"""
import argparse, base64, contextlib, io, email, email.utils, fcntl, getpass, hashlib, imaplib, json, mailbox, mimetypes
import os, re, secrets, select, shutil, smtplib, socket, sqlite3, ssl, stat, sys, threading, time, unicodedata
import urllib.error, urllib.parse, urllib.request
from email import policy
from email.message import EmailMessage
from html import escape
from pathlib import Path

CODE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("INKMATE_ROOT") or CODE / "data")  # all user data and config; git-ignored
MAILDIR = ROOT / "Maildir"
SCOPES = ("offline_access https://outlook.office.com/IMAP.AccessAsUser.All "
          "https://outlook.office.com/SMTP.Send")
TLS = ssl.create_default_context()
NET_TIMEOUT = 60  # seconds per network operation on the mail servers (connect, read, write): never hang forever
FW_CACHE = os.environ.get("INKMATE_FW_CACHE")  # set in the mail container: the firewall's allowed addresses per host
_getaddrinfo = socket.getaddrinfo


def _fw_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """Resolve a name only to the addresses the container firewall allows (container/firewall.sh writes them to
    $INKMATE_FW_CACHE/<host>.ips, newest first). A CDN name such as outlook.office365.com resolves to a different
    few addresses of a large pool at each query, so a plain lookup often gets addresses the firewall has not seen.
    TLS still checks the certificate against the name. Without a list for the name: the normal lookup."""
    if isinstance(host, str) and host and "/" not in host and family in (0, socket.AF_INET):
        try:
            ips = Path(FW_CACHE, f"{host}.ips").read_text().split()
        except OSError:
            ips = []
        res = []
        for ip in ips:
            with contextlib.suppress(OSError):
                res += _getaddrinfo(ip, port, socket.AF_INET, type, proto, flags | socket.AI_NUMERICHOST)
        if res:
            return res
    return _getaddrinfo(host, port, family, type, proto, flags)


if FW_CACHE:
    socket.getaddrinfo = _fw_getaddrinfo
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
MAX_ATTACH = 25 * 1024 * 1024  # raw attachment bytes per mail (M365 ~35 MB encoded, Gmail 25 MB)
ATTACH_DIRS = ("files", "attachments", "drafts")  # the only places a draft may take attachments from
PROVIDERS = {  # defaults per provider
    "outlook": {"kind": "oauth", "imap_host": "outlook.office365.com", "smtp_host": "smtp.office365.com",
                  "smtp_port": 587, "smtp_security": "starttls"},
    "gmail": {"kind": "password", "imap_host": "imap.gmail.com", "smtp_host": "smtp.gmail.com",
              "smtp_port": 587, "smtp_security": "starttls"},
    "imap": {"kind": "password", "smtp_port": 587, "smtp_security": "starttls"},
}


# ---------- accounts and config ----------

class Account:
    def __init__(self, id, d):
        self.id = id
        prov = d.get("provider", "imap")
        if prov not in PROVIDERS:
            sys.exit(f"Account {id}: unknown provider {prov!r} (outlook, gmail, imap)")
        self.provider = prov
        cfg = {**PROVIDERS[prov], **{k: v for k, v in d.items() if not k.startswith("_")}}
        self.kind = cfg["kind"]
        self.address = cfg["address"]
        self.name = cfg.get("name", "")
        self.login_name = cfg.get("login", self.address)  # IMAP/SMTP user name if it differs from the address
        self.imap_host, self.smtp_host = cfg.get("imap_host"), cfg.get("smtp_host")
        self.smtp_port, self.smtp_security = int(cfg["smtp_port"]), cfg["smtp_security"]
        self.imap_port, self.imap_security = int(cfg.get("imap_port", 993)), cfg.get("imap_security", "ssl")
        if "none" in (self.imap_security, self.smtp_security) and not os.environ.get("INKMATE_ALLOW_INSECURE"):
            sys.exit(f"Account {id}: plaintext (security: none) is only allowed in the test stack (INKMATE_ALLOW_INSECURE=1)")
        self.tenant, self.client_id = cfg.get("tenant"), cfg.get("client_id")
        self.folders = cfg.get("folders") or ["INBOX"]
        # a copy of each sent mail into the server's Sent folder, like Thunderbird's "Place a copy in: Sent". Default on
        # for imap only: Outlook (Microsoft 365) and Gmail file sent mail in Sent themselves, a copy would be a duplicate
        self.sent_copy = bool(cfg.get("sent_copy", prov == "imap"))
        self.sent_folder_setting = cfg.get("sent_folder")  # the copy's folder if the server marks the wrong one (rare)
        self.signature_file = Path(cfg.get("signature") or f"{id}.txt").name  # a file name in signatures/
        if not self.imap_host or not self.smtp_host:
            sys.exit(f"Account {id}: imap_host and smtp_host are required")
        if self.kind == "oauth" and not (self.tenant and self.client_id):
            sys.exit(f"Account {id}: tenant and client_id are required for an Outlook account")

    @property
    def dir(self):
        return MAILDIR / self.id

    @staticmethod
    def local(folder):
        return folder.replace("/", "_")

    @property
    def local_folders(self):
        return [self.local(f) for f in self.folders]

    @property
    def sent_folder(self):
        return next((self.local(f) for f in self.folders if re.search(r"sent", f, re.I)), None)

    def signature(self):
        try:
            return signature_read(self.signature_file)
        except (OSError, ValueError):
            sys.exit(f"Account {self.id}: signatures/{self.signature_file} is not a plain UTF-8 text file (up to "
                     f"{MAX_SIGNATURE // 1024} KB; links are refused)")

    def from_header(self):
        return email.utils.formataddr((self.name, self.address))


def settings():
    p = ROOT / "config" / "settings.json"
    return json.loads(p.read_text()) if p.exists() else {}


_WARNED_FILES = set()  # broken account files already reported in this process


def accounts():
    """The configured accounts. A config file that cannot be read (empty, not JSON, not UTF-8) is skipped with a
    warning (once), so one broken file does not stop every command. Delete the file to get rid of it."""
    out = {}
    for p in sorted((ROOT / "config" / "accounts").glob("*.json")):
        try:
            d = json.loads(p.read_text())
            if not isinstance(d, dict):
                raise ValueError("not a JSON object")
            out[p.stem] = Account(p.stem, d)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            if p.name not in _WARNED_FILES:
                _WARNED_FILES.add(p.name)
                print(f"Skipping broken account file config/accounts/{p.name} ({type(e).__name__}: {e}); "
                      f"delete it to remove the warning", file=sys.stderr)
    return out


# ---------- the folders Claude can write to ----------
# The mail container, which holds the secrets, reads and writes folders that Claude's container can write too (data-rw,
# claude-secrets). A link planted there must never be followed, whether it is the file, a folder on the way to it, or a
# temporary name: else a secret ends up in a draft, or a write lands on an account config. So every access to them goes
# through these helpers, which open one folder level after the other without following links (no check-then-use race).
# Paths elsewhere behave as usual, except that write_atomic's temporary name is random and created exclusively.

SHARED_DIRS = ("drafts", "attachments", "files", "signatures", "ui")  # under ROOT


def _shared_areas():
    """[(path as written, the real folder)] of every shared folder. Trusted: ROOT and the image's own links in it."""
    out = []
    for name in SHARED_DIRS:
        link = os.path.join(os.path.abspath(ROOT), name)
        real = os.path.normpath(os.path.join(os.path.dirname(link), os.readlink(link))) if os.path.islink(link) else link
        out.append((link, real))
    for var, up in (("INKMATE_TTYD_CRED", 1), ("INKMATE_CLAUDE_OWN_LOGIN", 1), ("INKMATE_CLAUDE_THEMES", 0),
                    ("INKMATE_CLAUDE_SECRETS_DIR", 0)):
        v = os.environ.get(var)
        if v:
            d = os.path.dirname(os.path.abspath(v)) if up else os.path.abspath(v)
            out.append((d, d))
    # also as resolve() would spell them (the folder that holds the area resolved, never the area itself)
    return out + [(os.path.join(os.path.realpath(os.path.dirname(r)), os.path.basename(r)),) * 2 for _, r in out]


def _real_area(name):
    """The real path of a shared folder under ROOT, whatever Claude put in its place."""
    real = dict(_shared_areas())[os.path.join(os.path.abspath(ROOT), name)]
    return Path(os.path.realpath(os.path.dirname(real))) / os.path.basename(real)


@contextlib.contextmanager
def _at(path, make=False):
    """(folder descriptor, name, True) for a path in a shared folder, else (None, path, False). OSError if a folder on
    the way is a link. make: create missing folders."""
    full = os.path.abspath(path)
    for written, real in _shared_areas():
        if full == written or full.startswith(written + os.sep):
            break
    else:
        if make:
            os.makedirs(os.path.dirname(full), exist_ok=True)
        yield None, full, False
        return
    parts = [os.path.basename(real), *Path(full[len(written):].lstrip(os.sep)).parts]
    fd = os.open(os.path.dirname(real), os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            if make:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, dir_fd=fd)
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, parts[-1], True
    finally:
        os.close(fd)


def read_file(path):
    with _at(path) as (d, name, shared):
        # O_NONBLOCK: a pipe planted there must not hang the reader
        fd = os.open(name, os.O_RDONLY | ((os.O_NOFOLLOW | os.O_NONBLOCK) if shared else 0), dir_fd=d)
    with os.fdopen(fd, "rb") as f:
        if shared and not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"not a regular file: {path}")
        return f.read()


def read_text(path):
    return read_file(path).decode("utf-8")


def file_stat(path):
    """os.stat_result, or None if there is nothing usable there (in a shared folder a link counts as nothing)."""
    try:
        with _at(path) as (d, name, shared):
            st = os.stat(name, dir_fd=d, follow_symlinks=not shared)
    except OSError:
        return None
    return None if stat.S_ISLNK(st.st_mode) else st


def is_file(path):
    st = file_stat(path)
    return st is not None and stat.S_ISREG(st.st_mode)


def is_dir(path):
    st = file_stat(path)
    return st is not None and stat.S_ISDIR(st.st_mode)


def list_dir(path):
    """[(name, stat)] of a folder, without links; [] if it is missing or is a link itself."""
    out = []
    try:
        with _at(Path(path) / "_") as (d, name, shared):
            fd = os.open(path if d is None else ".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=d)
        try:
            for n in os.listdir(fd):
                with contextlib.suppress(FileNotFoundError):
                    st = os.stat(n, dir_fd=fd, follow_symlinks=False)
                    if not stat.S_ISLNK(st.st_mode):
                        out.append((n, st))
        finally:
            os.close(fd)
    except OSError:
        return []
    return out


def list_files(path, suffix=""):
    """The regular files of a folder, sorted by name."""
    return [Path(path) / n for n, st in sorted(list_dir(path)) if stat.S_ISREG(st.st_mode) and n.endswith(suffix)]


def make_dirs(path):
    with _at(Path(path) / "_", make=True):
        pass


def write_atomic(path, data, mode=None):
    """Write a file (bytes, or text as UTF-8) in one step: if anything fails (e.g. text that is not valid UTF-8),
    the old file stays as it was and no empty or half-written file is left. A link at `path` is replaced, not followed."""
    if isinstance(data, str):
        data = data.encode("utf-8")  # fails before anything is touched
    with _at(path, make=True) as (d, name, _):
        tmp = os.path.join(os.path.dirname(name), f".{secrets.token_hex(8)}.tmp")
        try:
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if mode is None else mode,
                                   dir_fd=d), "wb") as f:
                if mode is not None:
                    os.fchmod(f.fileno(), mode)
                f.write(data)
            os.replace(tmp, name, src_dir_fd=d, dst_dir_fd=d)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=d)


def remove_file(path):
    """Delete a file (or a link itself) if it is there."""
    with contextlib.suppress(FileNotFoundError):
        with _at(path) as (d, name, _):
            os.unlink(name, dir_fd=d)


def remove_tree(path):
    with contextlib.suppress(OSError):
        with _at(path) as (d, name, _):
            shutil.rmtree(name, ignore_errors=True, dir_fd=d)


def move_entry(src, dst):
    """Rename within one volume."""
    with _at(src) as (a, src_name, _), _at(dst, make=True) as (b, dst_name, _):
        os.replace(src_name, dst_name, src_dir_fd=a, dst_dir_fd=b)


# signatures/ is writable by Claude (data-rw), and the mail container, which holds the secrets, reads and writes it:
# a link there must never be followed, or a signature could pull a secret into a draft.
MAX_SIGNATURE = 64 * 1024


def _signature_dir():
    """A descriptor of signatures/ itself. In the containers ROOT/signatures is the image's own link into data-rw
    (trusted, resolved); what it points to lies in the shared volume and must be a real folder."""
    p = ROOT / "signatures"
    if p.is_symlink():
        p = ROOT / os.readlink(p)
    return os.open(p, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def signature_read(name):
    """The text of signatures/NAME ("" if there is none), always ending in one newline."""
    try:
        d = _signature_dir()
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=d)
        finally:
            os.close(d)
    except FileNotFoundError:
        return ""
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        data = f.read(MAX_SIGNATURE + 1)
    if len(data) > MAX_SIGNATURE:
        raise ValueError("too large")
    text = data.decode("utf-8").replace("\r\n", "\n").rstrip("\n")
    return text + "\n" if text else ""


def signature_write(name, text):
    (ROOT / "signatures").mkdir(parents=True, exist_ok=True)
    d = _signature_dir()
    tmp = f".{name}.{secrets.token_hex(8)}.tmp"
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=d), "wb") as f:
            f.write(text.encode("utf-8"))
        os.replace(tmp, name, src_dir_fd=d, dst_dir_fd=d)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp, dir_fd=d)
        os.close(d)


def is_text(s):
    """False for input that was not valid UTF-8 (Python keeps such bytes as surrogates), e.g. half of an accented
    letter left by a backspace in a terminal that erases byte by byte."""
    try:
        s.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


BAD_TEXT = "contains a broken character (not valid UTF-8; e.g. an accented letter half erased with backspace)"


def read_line(text=""):
    """input() with proper line editing on a terminal (readline: backspace removes a whole accented letter)."""
    if sys.stdin.isatty() and "readline" not in sys.modules:
        with contextlib.suppress(ImportError):
            import readline  # noqa: F401  (input() uses it once imported)
    if getattr(sys.stdin, "errors", None) == "strict":  # bad bytes become surrogates (is_text) under any locale
        with contextlib.suppress(AttributeError, ValueError):
            sys.stdin.reconfigure(errors="surrogateescape")
    return input(text)


def get_account(id=None):
    """The named account; else settings.json default_account; else the only account; else ask for --account."""
    accs = accounts()
    if not accs:
        sys.exit("No accounts configured. Add one with: inkmate account add outlook|gmail|imap")
    id = id or settings().get("default_account")
    if not id:
        if len(accs) > 1:
            sys.exit(f"Several accounts configured ({', '.join(accs)}): choose one with --account ID")
        id = next(iter(accs))
    if id not in accs:  # ids match without regard to case: "tmit" finds TMIT
        id = next((a for a in accs if a.lower() == id.lower()), id)
    if id not in accs:
        sys.exit(f"Unknown account {id!r}; configured: {', '.join(accs)}")
    return accs[id]


def account_for_address(addr):
    return next((a for a in accounts().values() if a.address.lower() == addr.lower()), None)


# ---------- secrets (never printed) ----------

def _secret_path(acct):
    return Path(os.environ["INKMATE_SECRETS_DIR"]) / f"{acct.id}.secret"


def secret_get(acct):
    """None where there is no secrets folder (the Claude container never has one)."""
    if not os.environ.get("INKMATE_SECRETS_DIR"):
        return None
    p = _secret_path(acct)
    return p.read_text().strip() if p.exists() else None


def _secrets_dir_or_exit():
    if not os.environ.get("INKMATE_SECRETS_DIR"):
        sys.exit("Sign-in happens in Inkmate's mail container: docker compose exec mail inkmate login <account> "
                 "(no secrets folder here, INKMATE_SECRETS_DIR is not set)")


def secret_set(acct, value):
    _secrets_dir_or_exit()
    p = _secret_path(acct)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}-{threading.get_ident()}.tmp")  # the sync and the push watchers refresh at once
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value)
    os.replace(tmp, p)


def secret_delete(acct):
    if os.environ.get("INKMATE_SECRETS_DIR"):
        _secret_path(acct).unlink(missing_ok=True)


def need_secret(acct):
    s = secret_get(acct)
    if not s:
        sys.exit(f"No credentials for account {acct.id}: run login {acct.id} first")
    return s


def refuse_if_claude_role(what):
    if os.environ.get("INKMATE_NO_SEND"):  # set in the Claude container: defence in depth
        sys.exit(f"{what} is disabled in this environment (the user handles mail servers elsewhere)")


# ---------- Outlook / Microsoft 365 OAuth2 ----------

def post(url, data, wait=0):
    """POST a form, return the JSON answer (also of an HTTP error). Never hangs: the mail container's firewall drops
    packets to hosts it does not allow yet (a just-added account's hosts are allowed at the next refresh, <= ~20 s),
    so a connection gets a timeout; with wait=N it is retried for up to N seconds before giving up."""
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode())
    host = urllib.parse.urlsplit(url).hostname
    deadline, told = time.monotonic() + wait, False
    while True:
        try:
            with urllib.request.urlopen(req, context=TLS, timeout=15) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            return json.load(e)
        except (urllib.error.URLError, OSError) as e:
            if time.monotonic() >= deadline:
                sys.exit(f"Cannot reach {host}: {getattr(e, 'reason', e)}. If the account was just added, the "
                         f"firewall may not allow it yet: wait half a minute and try again.")
            if not told:
                print(f"Waiting for {host} (the firewall allows a new account's hosts within ~20 s)...", flush=True)
                told = True
            time.sleep(3)


def auth_url(acct):
    return f"https://login.microsoftonline.com/{acct.tenant}/oauth2/v2.0"


def login_oauth(acct):
    d = post(f"{auth_url(acct)}/devicecode", {"client_id": acct.client_id, "scope": SCOPES}, wait=60)
    if "device_code" not in d:
        sys.exit(f"Error: {d.get('error_description', d)}")
    print(d["message"], flush=True)
    interval = d.get("interval", 5)
    while True:
        time.sleep(interval)
        t = post(f"{auth_url(acct)}/token", {"grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                                             "client_id": acct.client_id, "device_code": d["device_code"]})
        if "access_token" in t:
            break
        if t.get("error") == "slow_down":
            interval += 5
        elif t.get("error") != "authorization_pending":
            sys.exit(f"Login failed: {t.get('error_description', t)}")
    secret_set(acct, t["refresh_token"])


def access_token(acct):
    t = post(f"{auth_url(acct)}/token", {"grant_type": "refresh_token", "client_id": acct.client_id,
                                         "refresh_token": need_secret(acct), "scope": SCOPES})
    if "access_token" not in t:
        sys.exit(f"Token refresh failed for {acct.id}, run login {acct.id} again: "
                 f"{t.get('error_description', t)}")
    if t.get("refresh_token"):
        secret_set(acct, t["refresh_token"])
    return t["access_token"]


def xoauth2(acct, token):
    return f"user={acct.address}\x01auth=Bearer {token}\x01\x01"


def login(args):
    refuse_if_claude_role("login")
    _secrets_dir_or_exit()  # before any prompt or device code
    acct = get_account(args.acct or args.account)
    if acct.kind == "oauth":
        login_oauth(acct)
    else:
        pw = getpass.getpass(f"Password / app password for {acct.address} (hidden): ")
        if not pw:
            sys.exit("Empty password, nothing saved")
        secret_set(acct, pw.replace(" ", "") if acct.provider == "gmail" else pw)
    print(f"Logged in {acct.id} ({acct.address}); secret stored in {os.environ['INKMATE_SECRETS_DIR']}.")


# ---------- viewer sign-in (password + TOTP; viewerauth.py) ----------
# Everything the viewer serves (mail, drafts, the send button, the Claude terminal) needs a session, also on
# localhost: without it any program on the machine could read mail or send (curl can forge Host and Origin).
# These commands are the user's own (they print or change secrets); Claude never runs them.

def _new_password(args, va):
    if args.generate:
        pw = va.generate_password()
        print(f"Password (shown only now, save it):\n  {pw}")
        return pw
    pw = getpass.getpass(f"New viewer password (at least {va.MIN_PASSWORD} characters, hidden): ")
    problem = va.password_problem(pw)
    if problem:
        sys.exit(problem)
    if getpass.getpass("The same again: ") != pw:
        sys.exit("The two passwords differ, nothing changed")
    return pw


def _new_totp(va, password_hash):
    """Show a new TOTP secret, confirm it with one code, then save it with the password and new recovery codes."""
    secret = va.new_totp_secret()
    uri = va.totp_uri(secret)
    print("\nScan this with your authenticator app:\n")
    va.qr_terminal(uri)
    print(f"\nor enter the key by hand: {secret}\n{uri}\n")
    for _ in range(3):
        step = va.totp_step(secret, input("Code from the app: "))
        if step is not None:
            break
        print("Wrong code (check the phone's clock).")
    else:
        sys.exit("Not confirmed, nothing changed")
    codes = va.new_recovery_codes()
    va.write_auth(password_hash, secret, step, codes)
    print("\nRecovery codes (each works once instead of an app code; shown only now, save them):\n  " + "\n  ".join(codes))


def viewer_cmd(args):
    refuse_if_claude_role("viewer")
    import viewerauth as va
    va.auth_dir()  # fails early outside the mail container, before any prompt
    auth = va.load_auth()
    if args.sub and args.action not in ("totp", "auth"):
        sys.exit(f"viewer {args.action} takes no {args.sub!r}")
    if args.action == "password":
        pw_hash = va.hash_password(_new_password(args, va))
        if auth:
            va.set_password(pw_hash)
            print("Password changed.")
        else:
            _new_totp(va, pw_hash)
            print("\nPassword and authenticator are set. Sign in at " + va.public_url())
        if args.logout_all:
            print(f"Signed out everywhere ({va.sessions_clear()} ended).")
    elif args.action == "totp":
        if args.sub == "status":
            print(f"TOTP set, {len(auth['recovery'])} unused recovery codes." if auth else "TOTP not set.")
        elif args.sub in ("setup", "reset"):
            if not auth:
                sys.exit("No password yet: `inkmate viewer password` sets the password and then TOTP")
            if args.sub == "setup":
                sys.exit("TOTP is set up already; a new secret and new recovery codes: inkmate viewer totp reset")
            _new_totp(va, auth["password"])
            print("\nNew authenticator secret saved; the old one and the old recovery codes no longer work.")
        else:
            sys.exit("viewer totp setup | reset | status")
    elif args.action == "auth":
        if args.sub != "reset":
            sys.exit("viewer auth reset")
        if input("Delete the password, TOTP and recovery codes and end all sessions? Type yes: ").strip() != "yes":
            sys.exit("Nothing changed")
        va.reset_auth()
        print("Deleted. Nobody can sign in now: run `inkmate viewer password`.")
    elif args.action == "setup":
        if not va.is_fresh():
            sys.exit("The setup wizard is only for a fresh install (no password, account or mail yet). "
                     "Here: inkmate viewer password")
        (va.auth_dir() / "setup-open").touch()
        print(f"Setup window open for {va.setup_window() // 60} minutes: {va.setup_url()}")
    elif args.action == "logout-all":
        n = va.sessions_clear()
        print(f"Signed out everywhere ({n} session{'s' if n != 1 else ''} ended).")
    else:
        try:
            until = float((va.auth_dir() / "setup-until").read_text())
        except (OSError, ValueError):
            until = 0
        n = va.sessions_valid()
        print(f"State: {va.state()}\n"
              f"Password and TOTP: {'set' if auth else 'not set'}\n"
              f"Secured on: {va.secured_on() or '-'}\n"
              f"Setup window: {'open at ' + va.setup_url() if va.state() == 'fresh' and until > time.time() else 'closed'}\n"
              f"Claude token: {'set' if (va.claude_token_status() or {}).get('set') else 'not set'}\n"
              f"{n} signed-in session{'s' if n != 1 else ''} (each lasts {va.SESSION_TTL // 86400} days, renewed while used).")


# ---------- agent API: drafts from other agents (POST /agent/v1/drafts) ----------
# Another agent (on this machine now, maybe remote later) asks for a NEW mail as a draft; the user reviews it in the
# viewer and sends it with Approve & send, like any other draft. An agent token can only create drafts and read their
# status: never send, never read mail, never touch other drafts. Tokens are made by the user (`inkmate agent add`,
# printed once); only their SHA-256 is kept, in $INKMATE_SECRETS_DIR/agents/ (mail container only), with a small
# ledger per agent (its drafts, for status, idempotency and the rate limit).

AGENT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
AGENT_RATE = 30               # new drafts per agent per hour (429 above)
AGENT_MAX_FILES = 50
AGENT_MAX_BODY = MAX_ATTACH * 4 // 3 + 2_000_000   # the JSON request: base64 attachments plus the text


class AgentError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def _h(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def _agents_dir():
    base = os.environ.get("INKMATE_SECRETS_DIR")
    if not base:
        sys.exit("Agent tokens live in the secrets folder (INKMATE_SECRETS_DIR): run this in the mail container, "
                 "e.g. docker compose exec mail inkmate agent add NAME")
    d = Path(base) / "agents"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


@contextlib.contextmanager
def _agents_lock():
    with open(_agents_dir() / ".lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _agents_load(name):
    try:
        return json.loads((_agents_dir() / name).read_text())
    except (FileNotFoundError, ValueError):
        return {}


def _agents_save(name, data):
    p = _agents_dir() / name
    tmp = p.with_name("." + name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, p)


def agent_add(name, accts=None):
    """A new agent token (returned once, never stored). accts: the only accounts it may send from (None = any)."""
    name = str(name or "").lower()
    if not AGENT_NAME.fullmatch(name):
        raise ValueError("agent name: letters, digits, - and _ (up to 40), starting with a letter or digit")
    have = accounts()
    ids = None
    if accts:
        ids = []
        for a in accts:
            m = next((i for i in have if i.lower() == a.strip().lower()), None)
            if m is None:
                raise ValueError(f"unknown account {a!r} (have: {', '.join(have)})")
            ids.append(m)
    token = "ink_" + secrets.token_urlsafe(32)
    with _agents_lock():
        ag = _agents_load("agents.json")
        if name in ag:
            raise ValueError(f"agent {name} exists; `inkmate agent revoke {name}` first for a new token")
        ag[name] = {"hash": _h(token), "accounts": ids, "created": time.time()}
        _agents_save("agents.json", ag)
    return token


def agent_revoke(name):
    with _agents_lock():
        ag = _agents_load("agents.json")
        if ag.pop(str(name or "").lower(), None) is None:
            return False
        _agents_save("agents.json", ag)
    return True


def agent_auth(header):
    """The agent's name for an `Authorization: Bearer ink_...` header, or None."""
    m = re.fullmatch(r"Bearer\s+(ink_[A-Za-z0-9_-]{20,100})", str(header or "").strip())
    if not m:
        return None
    h = _h(m.group(1))
    return next((n for n, a in _agents_load("agents.json").items() if secrets.compare_digest(a.get("hash", ""), h)), None)


def _ledger(name):
    return _agents_load(f"{name}.ledger.json").get("drafts", [])


def agent_draft(agent, req):
    """POST /agent/v1/drafts: build a NEW mail as a draft (the normal builder: From, signature, house style) and return
    (http code, {draft, status, check}). Never sends. Raises AgentError for a bad request."""
    if not isinstance(req, dict):
        raise AgentError(400, "the body must be a JSON object")
    known = {"account", "to", "cc", "bcc", "subject", "text", "html", "attachments", "idempotency_key"}
    extra = set(req) - known
    if extra:
        raise AgentError(400, f"unknown field(s): {', '.join(sorted(extra))} (new mails only: no replies or forwards)")
    rec = _agents_load("agents.json").get(agent)
    if rec is None:
        raise AgentError(401, "unknown agent")
    key = req.get("idempotency_key")
    if key is not None and (not isinstance(key, str) or not 0 < len(key) <= 200):
        raise AgentError(400, "idempotency_key: a string of up to 200 characters")
    body_hash = _h(json.dumps({k: v for k, v in req.items() if k != "idempotency_key"}, sort_keys=True))
    now = time.time()
    with _agents_lock():
        led = _ledger(agent)
        if key is not None:
            old = next((e for e in led if e.get("key") == key), None)
            if old is not None:
                if old["body"] != body_hash:
                    raise AgentError(409, "this idempotency_key was used for a different request")
                return 200, agent_status(agent, old["draft"])
        if sum(1 for e in led if e["created"] > now - 3600) >= AGENT_RATE:
            raise AgentError(429, f"rate limit: {AGENT_RATE} drafts per hour")
    # what to send, checked before anything is written
    allowed = rec.get("accounts")
    acct_id = req.get("account")
    have = accounts()
    if acct_id is not None:
        if not isinstance(acct_id, str):
            raise AgentError(400, "account: an account id")
        acct_id = next((i for i in have if i.lower() == acct_id.lower()), None)
        if acct_id is None:
            raise AgentError(400, f"unknown account {req['account']!r}")
        if allowed and acct_id not in allowed:
            raise AgentError(403, f"this agent may not send from {acct_id} (allowed: {', '.join(allowed)})")
    elif allowed:
        if len(allowed) > 1:
            raise AgentError(400, f"give the account (allowed: {', '.join(allowed)})")
        acct_id = allowed[0]
    else:
        try:
            acct_id = get_account(None).id
        except SystemExit as e:
            raise AgentError(400, f"give the account: {e.code}")
    to, cc, bcc = (_agent_addrs(req, k) for k in ("to", "cc", "bcc"))
    if not to:
        raise AgentError(400, "to: at least one recipient")
    subject, text, html = _agent_subject(req), _agent_str(req, "text"), _agent_str(req, "html")
    if not (text or "").strip() and not (html or "").strip():
        raise AgentError(400, "text (or html): required")
    if len(text or "") + len(html or "") > 1_000_000:
        raise AgentError(413, "the text is too long")
    decoded = _agent_files(req)
    # build: the attachments are kept with the draft (drafts/NAME.files/), then the normal draft builder
    name = f"{agent}-{slug(subject, 40)}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    fdir = ROOT / "drafts" / f"{name}.files"
    try:
        paths = _agent_store_files(name, decoded)
        ns = argparse.Namespace(**{k: None for k in DRAFT_KEYS})
        ns.__dict__.update(account=acct_id, to=to, cc=cc, bcc=bcc, subject=subject, text=text or None,
                           html=html if (html or "").strip() else None, attach=paths, name=name, force=False,
                           update=None, explicit_rcpt=True, allow_empty=False, text_file=None, html_file=None, agent=agent,
                           changed_by=f"agent {agent}")
        with contextlib.redirect_stdout(io.StringIO()):
            draft_cmd(ns)
    except SystemExit as e:
        remove_tree(fdir)
        raise AgentError(400, str(e.code))
    except Exception:
        remove_tree(fdir)
        raise
    with _agents_lock():
        led = _ledger(agent)
        led.append({"draft": f"{name}.eml", "created": now, "key": key, "body": body_hash})
        _agents_save(f"{agent}.ledger.json", {"drafts": led[-1000:]})
    return 201, agent_status(agent, f"{name}.eml")


def _agent_addrs(req, k):
    v = req.get(k)
    if v is None:
        return []
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise AgentError(400, f"{k}: a list of addresses")
    try:
        return addr_list(", ".join(v), k.title())
    except ValueError as e:
        raise AgentError(400, str(e))


def _agent_subject(req):
    subject = req.get("subject")
    if not isinstance(subject, str) or not subject.strip():
        raise AgentError(400, "subject: required")
    return " ".join(subject.split())


def _agent_str(req, k):
    v = req.get(k)
    if v is not None and not isinstance(v, str):
        raise AgentError(400, f"{k}: a string")
    return v


def _agent_files(req):
    """[(safe name, bytes)] from the request's attachments (base64), within the limits."""
    files = req.get("attachments") or []
    if not isinstance(files, list) or len(files) > AGENT_MAX_FILES:
        raise AgentError(400, f"attachments: a list of up to {AGENT_MAX_FILES} {{name, content_base64}}")
    decoded, total = [], 0
    for f in files:
        if not isinstance(f, dict) or set(f) - {"name", "content_base64"} or not isinstance(f.get("name"), str) \
                or not isinstance(f.get("content_base64"), str):
            raise AgentError(400, "attachments: each one is {name, content_base64}")
        try:
            data = base64.b64decode(f["content_base64"], validate=True)
        except ValueError:
            raise AgentError(400, f"attachments: {f['name']!r} is not valid base64")
        total += len(data)
        if total > MAX_ATTACH:
            raise AgentError(413, f"attachments above {MAX_ATTACH // 1048576} MB in total; put a cloud link in the text")
        decoded.append((safe_name(f["name"], "attachment"), data))
    return decoded


def _agent_store_files(name, decoded):
    """Write the attachments beside the draft (drafts/NAME.files/<random>/<name>); their paths for the attach list."""
    paths = []
    for fn, data in decoded:
        rel = f"drafts/{name}.files/{secrets.token_hex(4)}"
        write_atomic(ROOT / rel / fn, data)
        paths.append(f"{rel}/{fn}")
    return paths


def _agent_own_waiting(agent, draft, base):
    """The agent's own draft, still waiting, unchanged since the version `base` (SHA-256) the agent last saw."""
    if not isinstance(draft, str) or not DRAFT_NAME.fullmatch(draft) or \
            not any(x["draft"] == draft for x in _ledger(agent)):
        raise AgentError(404, "no such draft of this agent")
    st = agent_status(agent, draft)
    if st["status"] != "waiting":
        raise AgentError(409, f"the draft is {st['status']}; it can no longer be changed")
    if not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{64}", base):
        raise AgentError(400, "base_sha256: the draft's sha256 from your last create / status answer")
    if base != st["check"]["sha256"]:
        raise AgentError(409, "the draft changed since you saw it (the user may have edited it): read its status, "
                         "build on that version and send its sha256 as base_sha256")
    return ROOT / "drafts" / draft


def agent_patch(agent, draft, req):
    """PATCH /agent/v1/drafts/NAME: change the agent's own waiting draft in place (same file, the normal builder, like
    `draft --update`). Only the fields given change; everything else stays, also the user's hand edits. Refused (409)
    if the draft changed since base_sha256, so the user's edits are never overwritten unseen. Never sends."""
    if not isinstance(req, dict):
        raise AgentError(400, "the body must be a JSON object")
    known = {"base_sha256", "account", "to", "cc", "bcc", "subject", "text", "html", "attachments"}
    extra = set(req) - known
    if extra:
        raise AgentError(400, f"unknown field(s): {', '.join(sorted(extra))}")
    if not set(req) - {"base_sha256"}:
        raise AgentError(400, "nothing to change")
    target = _agent_own_waiting(agent, draft, req.get("base_sha256"))
    side = target.with_suffix(".args.json")
    old = json.loads(read_text(side))
    ns = argparse.Namespace(**{k: old.get(k) for k in DRAFT_KEYS})
    if "account" in req:
        allowed = _agents_load("agents.json").get(agent, {}).get("accounts")
        a = req["account"]
        acct = next((i for i in accounts() if isinstance(a, str) and i.lower() == a.lower()), None)
        if acct is None:
            raise AgentError(400, f"unknown account {a!r}")
        if allowed and acct not in allowed:
            raise AgentError(403, f"this agent may not send from {acct} (allowed: {', '.join(allowed)})")
        ns.account = acct
    for k in ("to", "cc", "bcc"):
        if k in req:
            setattr(ns, k, _agent_addrs(req, k))
    if "to" in req and not ns.to:
        raise AgentError(400, "to: at least one recipient")
    if "subject" in req:
        ns.subject = _agent_subject(req)
    if "text" in req or "html" in req:  # the body, as in `draft --update`: a styled draft stays styled
        text, html = _agent_str(req, "text"), _agent_str(req, "html")
        if "html" in req:
            ns.html = html if (html or "").strip() else None  # "" = back to plain text
        elif old.get("html") is not None and text is not None:
            ns.html = marks_to_html(text)
        ns.text = text if "text" in req else (None if "html" in req else ns.text)
        if not (ns.text or "").strip() and not (ns.html or "").strip():
            raise AgentError(400, "text (or html): required")
        if len(ns.text or "") + len(ns.html or "") > 1_000_000:
            raise AgentError(413, "the text is too long")
    new_paths = None
    if "attachments" in req:  # replaces the draft's attachments (also files the user attached by hand)
        new_paths = _agent_store_files(target.stem, _agent_files(req))
        ns.attach = new_paths
    ns.__dict__.update(name=target.stem, force=True, update=None, explicit_rcpt=True, allow_empty=False, text_file=None,
                       html_file=None, source=old.get("source"), changed_by=f"agent {agent}")
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            draft_cmd(ns)
    except SystemExit as e:
        for p in new_paths or []:
            remove_tree((ROOT / p).parent)
        raise AgentError(400, str(e.code))
    if new_paths is not None:  # files no attachment refers to any more (source.eml stays)
        keep = {(ROOT / p).parent.name for p in json.loads(read_text(side)).get("attach") or [] if p.startswith("drafts/")}
        fdir = draft_files_dir(target)
        for n, st in list_dir(fdir):
            if stat.S_ISDIR(st.st_mode) and n not in keep:
                remove_tree(fdir / n)
    return agent_status(agent, draft)


def agent_delete(agent, draft, base):
    """DELETE /agent/v1/drafts/NAME?base_sha256=...: the agent withdraws its own waiting draft (nothing was sent).
    Refused (409) if the user changed it since base_sha256."""
    target = _agent_own_waiting(agent, draft, base)
    draft_delete(target.name, base)
    with _agents_lock():
        led = _ledger(agent)
        for e in led:
            if e["draft"] == draft:
                e["deleted_by"] = "agent"
        _agents_save(f"{agent}.ledger.json", {"drafts": led})
    return agent_status(agent, draft)


def agent_status(agent, draft):
    """GET /agent/v1/drafts/NAME: waiting (in drafts/, for the user's approval) / sent / deleted, only for the agent's
    own drafts (None otherwise). While waiting, also the approval summary of the draft."""
    if not isinstance(draft, str) or not DRAFT_NAME.fullmatch(draft):
        return None
    e = next((x for x in _ledger(agent) if x["draft"] == draft), None)
    if e is None:
        return None
    out = {"draft": draft, "created": e["created"]}
    d, sent = ROOT / "drafts" / draft, ROOT / "sent" / draft
    if is_file(d):
        out.update(status="waiting", check=check_data(read_file(d), draft))
    elif sent.is_file():
        out.update(status="sent", sent=sent.stat().st_mtime)
    else:
        out.update(status="deleted", deleted_by=e.get("deleted_by", "user"))
    return out


def agent_cmd(args):
    """`inkmate agent add NAME [--accounts a,b] | list | revoke NAME`: tokens for the agent API (drafts only)."""
    import viewerauth
    if args.action in ("add", "revoke") and not args.name:
        sys.exit(f"inkmate agent {args.action} NAME")
    if args.action == "add":
        try:
            token = agent_add(args.name, [x for x in (args.accounts or "").split(",") if x.strip()] or None)
        except ValueError as e:
            sys.exit(str(e))
        print(f"Agent {args.name.lower()} added. Its token (shown only now; give it to that agent, e.g. as "
              f"INKMATE_AGENT_TOKEN):\n  {token}\nIt can only create drafts (new mails) and read their status; "
              f"you still approve every mail. API: {viewerauth.public_url()}/agent/v1/drafts (docs/agent-api.md)")
    elif args.action == "revoke":
        print(f"Agent {args.name} revoked." if agent_revoke(args.name) else f"No agent {args.name}.")
    else:
        ag = _agents_load("agents.json")
        if not ag:
            print("No agents. Add one: inkmate agent add NAME [--accounts ID,ID]")
        for n, a in sorted(ag.items()):
            led = _ledger(n)
            last = time.strftime("%Y-%m-%d %H:%M", time.localtime(led[-1]["created"])) if led else "never"
            print(f"{n:<20} accounts: {', '.join(a.get('accounts') or ['any']):<20} drafts: {len(led):<5} last draft: {last}")


# ---------- server connections ----------

def imap_open(acct):
    if acct.imap_security == "none":  # test stack only (GreenMail); see Account.__init__
        M = imaplib.IMAP4(acct.imap_host, acct.imap_port, timeout=NET_TIMEOUT)
    else:
        M = imaplib.IMAP4_SSL(acct.imap_host, acct.imap_port, ssl_context=TLS, timeout=NET_TIMEOUT)
    if acct.kind == "oauth":
        token = access_token(acct)
        M.authenticate("XOAUTH2", lambda _: xoauth2(acct, token).encode())
    else:
        M.login(acct.login_name, need_secret(acct))
    return M


def smtp_open(acct):
    """An authenticated SMTP connection (usable in `with`). Tests replace this with a mock."""
    if acct.smtp_security == "ssl":
        s = smtplib.SMTP_SSL(acct.smtp_host, acct.smtp_port, context=TLS, timeout=NET_TIMEOUT)
        s.ehlo()
    else:
        s = smtplib.SMTP(acct.smtp_host, acct.smtp_port, timeout=NET_TIMEOUT)
        s.ehlo()
        if acct.smtp_security != "none":
            s.starttls(context=TLS)
            s.ehlo()  # re-identify after TLS, or the session is not treated as authenticated
    if acct.kind == "oauth":
        token = access_token(acct)
        code, resp = s.docmd("AUTH", "XOAUTH2 " + base64.b64encode(xoauth2(acct, token).encode()).decode())
        if code == 334:  # error challenge; send an empty line to get the final status
            code, resp = s.docmd("")
        if code != 235:
            s.close()
            sys.exit(f"SMTP auth failed: {code} {resp.decode(errors='replace')}")
    else:
        s.login(acct.login_name, need_secret(acct))
    return s


# ---------- sync (read-only on the server) ----------

def ensure_dirs():
    """Create the (empty) data folders the code needs under ROOT."""
    try:
        for d in ("Maildir", "drafts", "sent", "files", "attachments", "state", "ui", "config/accounts", "signatures"):
            (ROOT / d).mkdir(parents=True, exist_ok=True)
    except OSError:
        pass  # read-only mounts (claude container): the folders are prepared by the mail container


# ---------- read state (the \Seen flag) and deleting, between Inkmate and the mail server ----------
# Inkmate changes a mail server only on my action (also my Approve of a proposal of Claude's): the read flag of a mail
# I open in the viewer, or read/unread as approved (queued in Maildir/<account>/.seen-pending.json), stars
# (.flag-pending.json), a mail I delete (viewer or `inkmate delete`, after a question) is moved to the account's Trash
# folder (.delete-pending.json), and a copy of a mail I send goes to Sent (.sent-pending.json). The queues are pushed
# right away or at the next sync. Every sync takes the server's read/unread state over (read elsewhere = read here).

UIDS_FILE, PENDING_FILE, DELETE_FILE = ".inkmate-uids.json", ".seen-pending.json", ".delete-pending.json"
SENT_FILE = ".sent-pending.json"  # copies of sent mail not yet in the server's Sent folder: {"sent": [{file, ...}]}
FLAG_FILE = ".flag-pending.json"  # stars (\Flagged) not yet on the server: {local folder: {key: true|false}}
UIDS_JOURNAL = ".inkmate-uids.journal"  # "uidvalidity key uid" per downloaded mail, written at once (see sync_account)
TRASH_NAMES = ("Deleted Items", "Trash", "[Gmail]/Trash", "INBOX.Trash", "Deleted Messages", "Deleted")


def _uid_map(acct, local):
    """{"uidvalidity": v, "map": {maildir key: server UID}} of one folder (written by sync), with the journal of mails
    downloaded since it was last saved (a sync that was stopped midway lost nothing)."""
    try:
        m = json.loads((acct.dir / local / UIDS_FILE).read_text())
    except (OSError, ValueError):
        m = {"uidvalidity": None, "map": {}}
    try:
        lines = (acct.dir / local / UIDS_JOURNAL).read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        parts = line.split(" ")
        if len(parts) != 3 or not parts[2].isdigit():
            continue  # a line cut short by a kill
        v, key, uid = parts
        if m.get("uidvalidity") in (None, v):
            if m.get("uidvalidity") is None:
                m = {"uidvalidity": v, "map": {}}
            m["map"][key] = int(uid)
    return m


def _save_uid_map(acct, local, m, clear_journal=False):
    """Write the map; clear_journal: the map holds everything the journal had (only the sync that writes it)."""
    p = acct.dir / local / UIDS_FILE
    tmp = p.with_name(f".{UIDS_FILE}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(m))
    os.replace(tmp, p)
    if clear_journal:
        (acct.dir / local / UIDS_JOURNAL).unlink(missing_ok=True)


def _drop_duplicates(acct, local, umap):
    """Remove local mails that are byte-identical copies of another mail of the same folder that is linked to the server,
    while they themselves are not (left by a download that was stopped before it was recorded). Local files only;
    nothing on the server. Returns how many were removed."""
    linked = umap["map"]
    entries = maildir_entries(acct.dir / local)
    loose = [(k, p) for k, p, _ in entries if k not in linked]
    if not loose:
        return 0
    size = lambda p: p.stat().st_size if p.exists() else -1
    by_size = {}
    want = {size(p) for _, p in loose}
    for k, p, _ in entries:
        if k in linked:
            s = size(p)
            if s in want:
                by_size.setdefault(s, []).append(p)
    removed = 0
    for k, p in loose:
        twins = by_size.get(size(p), [])
        if not twins:
            continue
        data = p.read_bytes()
        if any(t.read_bytes() == data for t in twins):
            p.unlink(missing_ok=True)
            removed += 1
    return removed


@contextlib.contextmanager
def _queue(acct, name):
    """A queue of changes not yet on the server: {local folder: [items]}, locked while used."""
    acct.dir.mkdir(parents=True, exist_ok=True)
    with open(acct.dir / name.replace(".json", ".lock"), "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        p = acct.dir / name
        try:
            q = json.loads(p.read_text())
        except (OSError, ValueError):
            q = {}
        before = json.dumps(q, sort_keys=True)
        yield q
        q = {f: ks for f, ks in q.items() if ks}
        if json.dumps(q, sort_keys=True) != before:
            tmp = p.with_name(f".{name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(q))
            os.replace(tmp, p)


@contextlib.contextmanager
def _pending(acct):
    """The queue of read marks not yet on the server: {local folder: {key: True (read) | False (unread)}}, the last
    choice per mail wins. (Older versions kept a list of keys to mark read: taken over as {key: True}.)"""
    with _queue(acct, PENDING_FILE) as q:
        for f, ks in list(q.items()):
            if isinstance(ks, list):
                q[f] = {k: True for k in ks}
        yield q


def _set_flags_local(acct, local, key, want, entry=None):
    """Set Maildir flags of one local mail (a rename): want = {"S": True, "F": False, ...}. entry: its (path, flags)
    if known. True if it changed."""
    if entry is None:
        entry = Folder(acct, local).find(key)
    if entry is None:
        return False
    path, flags = entry
    new = set(flags)
    for f, on in want.items():
        (new.add if on else new.discard)(f)
    new = "".join(sorted(new))
    if new == "".join(sorted(flags)):
        return False
    try:
        os.rename(path, acct.dir / local / "cur" / f"{key}:2,{new}")
    except FileNotFoundError:  # renamed meanwhile
        return False
    return True


def _set_seen_local(acct, local, key, seen, entry=None):
    """Add or remove the S (read) flag of one local mail. True if it changed."""
    return _set_flags_local(acct, local, key, {"S": seen}, entry)


def set_star(acct, local, key, on):
    """I starred (on) or unstarred a mail in the viewer: the Maildir F flag at once, queued for the server's \\Flagged
    (the last choice wins). True if it changed here."""
    if local not in acct.local_folders:
        raise KeyError(local)
    entry = Folder(acct, local).find(key)
    if entry is None:
        raise KeyError(key)
    with _queue(acct, FLAG_FILE) as q:
        q.setdefault(local, {})[key] = bool(on)
    return _set_flags_local(acct, local, key, {"F": bool(on)}, entry)


def push_flags(acct, M=None):
    """Set or clear \\Flagged on the server for the queued stars (UID STORE, the folder opened read-write only for
    this). Returns how many were done. Mails without a known UID are dropped from the queue (starred here only)."""
    with _queue(acct, FLAG_FILE) as q:
        work = {f: dict(ks) for f, ks in q.items() if ks}
    if not work:
        return 0
    own = M is None
    M = M or imap_open(acct)
    done = 0
    try:
        for local, keys in work.items():
            folder = next((f for f in acct.folders if acct.local(f) == local), None)
            umap = _uid_map(acct, local)["map"]
            if folder and any(k in umap for k in keys):
                typ, _ = M.select(f'"{folder}"')  # read-write: needed to set the flag
                if typ != "OK":
                    continue
                for on in (True, False):
                    uids = sorted({umap[k] for k, v in keys.items() if v == on and k in umap})
                    for i in range(0, len(uids), 200):
                        typ, _ = M.uid("STORE", ",".join(map(str, uids[i:i + 200])),
                                       "+FLAGS.SILENT" if on else "-FLAGS.SILENT", "(\\Flagged)")
                        if typ != "OK":
                            raise RuntimeError(f"the server refused to change stars in {folder}")
                    done += len(uids)
            with _queue(acct, FLAG_FILE) as q:  # keep a choice made meanwhile (it differs from what was pushed)
                cur = q.get(local, {})
                for k, v in keys.items():
                    if cur.get(k) == v:
                        cur.pop(k)
    finally:
        if own:
            try:
                M.logout()
            except Exception:
                pass
    return done


def mark_seen(acct, local, key, seen=True):
    """The user opened this mail in the viewer (or approved Claude's proposal to mark it read or unread): read (or
    unread) here at once, and queued for the server's \\Seen flag."""
    if local not in acct.local_folders:
        raise KeyError(local)
    with _pending(acct) as q:
        q.setdefault(local, {})[key] = bool(seen)
    return _set_seen_local(acct, local, key, bool(seen))


def _fetch_items(resp):
    """(UID, FLAGS) and header bytes from an imaplib FETCH response."""
    out = []
    for part in resp or []:
        head, body = (part[0], part[1]) if isinstance(part, tuple) else (part, None)
        if not isinstance(head, bytes):
            continue
        m = re.search(rb"UID (\d+)", head)
        if m:
            f = re.search(rb"FLAGS \(([^)]*)\)", head)
            out.append((int(m.group(1)), f.group(1).split() if f else None, body))
    return out


def _backfill_uids(M, acct, folder, local, umap):
    """Mails downloaded before UIDs were recorded: find their UID by Message-ID (unique on both sides only)."""
    have = set(umap["map"])
    try:
        c = _open(acct, False)
        rows = c.execute("SELECT key, msgid FROM mails WHERE folder=?", (local,)).fetchall() if c else []
        if c:
            c.close()
    except sqlite3.Error:
        rows = []
    local_ids = {}
    for k, mid in rows:
        if k in have:
            continue
        ids = _msg_ids(mid)
        if ids:
            local_ids.setdefault(ids[0], []).append(k)
    if not local_ids:
        return 0
    _, resp = M.uid("FETCH", "1:*", "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
    server = {}
    for uid, _, body in _fetch_items(resp):
        ids = _msg_ids((body or b"").decode("utf-8", "replace"))
        if ids:
            server.setdefault(ids[0], []).append(uid)
    n = 0
    taken = set(umap["map"].values())
    for mid, keys in local_ids.items():
        uids = server.get(mid, [])
        if len(keys) == 1 and len(uids) == 1 and uids[0] not in taken:
            umap["map"][keys[0]] = uids[0]
            n += 1
    return n


def push_seen(acct, M=None):
    """Mark the queued mails read (UID STORE +FLAGS \\Seen) or unread (-FLAGS) on the server, the folder opened
    read-write only for this. Returns how many were changed. Mails without a known UID are dropped from the queue
    (they stay as they are here)."""
    with _pending(acct) as q:
        work = {f: dict(ks) for f, ks in q.items() if ks}
    if not work:
        return 0
    own = M is None
    M = M or imap_open(acct)
    done = 0
    try:
        for local, keys in work.items():
            folder = next((f for f in acct.folders if acct.local(f) == local), None)
            umap = _uid_map(acct, local)["map"]
            if folder and any(k in umap for k in keys):
                typ, _ = M.select(f'"{folder}"')  # read-write: needed to set the flag
                if typ != "OK":
                    continue
                for on in (True, False):
                    uids = sorted({umap[k] for k, v in keys.items() if v == on and k in umap})
                    for i in range(0, len(uids), 200):
                        typ, _ = M.uid("STORE", ",".join(map(str, uids[i:i + 200])),
                                       "+FLAGS.SILENT" if on else "-FLAGS.SILENT", "(\\Seen)")
                        if typ != "OK":
                            raise RuntimeError(f"the server refused to mark mails {'read' if on else 'unread'} in {folder}")
                    done += len(uids)
            with _pending(acct) as q:  # keep a choice made meanwhile (it differs from what was pushed)
                cur = q.get(local, {})
                for k, v in keys.items():
                    if cur.get(k) == v:
                        cur.pop(k)
    finally:
        if own:
            try:
                M.logout()
            except Exception:
                pass
    return done


def is_trash(folder):
    """A Trash-like folder by its name (deleting a mail there removes it from the server for good)."""
    return bool(re.search(r"trash|deleted", folder, re.I))


def delete_mail(acct, local, key):
    """The user deleted this mail (viewer or `inkmate delete`, after a question): removed here at once, and queued to
    be moved to the Trash on the server. Returns True if the server copy is known (else it is removed here only)."""
    if local not in acct.local_folders:
        raise KeyError(local)
    entry = Folder(acct, local).find(key)
    if entry is None:
        raise KeyError(key)
    umap = _uid_map(acct, local)
    uid = umap["map"].pop(key, None)
    if uid is not None:
        with _queue(acct, DELETE_FILE) as q:
            if [umap["uidvalidity"], uid] not in q.setdefault(local, []):
                q[local].append([umap["uidvalidity"], uid])
        _save_uid_map(acct, local, umap)
    with _pending(acct) as q:  # a read mark still queued for it is moot
        q.get(local, {}).pop(key, None)
    with _queue(acct, FLAG_FILE) as q:  # and so is a star
        q.get(local, {}).pop(key, None)
    entry[0].unlink(missing_ok=True)
    index_update(acct, local)
    return uid is not None


def _trash_folder(M):
    """The server's Trash folder as a quoted IMAP name: the one LIST marks \\Trash (RFC 6154), else a usual name."""
    typ, data = M.list()
    names = {}
    for line in data or []:
        if not isinstance(line, bytes):
            continue
        m = re.match(rb'\(([^)]*)\) (?:"(?:[^"\\]|\\.)*"|NIL) (.+)$', line)
        if not m:
            continue
        name = m.group(2).decode("ascii", "replace").strip()
        if not name.startswith('"'):
            name = f'"{name}"'
        if b"\\trash" in m.group(1).lower():
            return name
        names[name.strip('"').lower()] = name
    return next((names[n.lower()] for n in TRASH_NAMES if n.lower() in names), None)


def _folders(M):
    """[(attributes in lower case, quoted IMAP name)] from LIST."""
    typ, data = M.list()
    out = []
    for line in data or []:
        if not isinstance(line, bytes):
            continue
        m = re.match(rb'\(([^)]*)\) (?:"(?:[^"\\]|\\.)*"|NIL) (.+)$', line)
        if m:
            name = m.group(2).decode("ascii", "replace").strip()
            out.append((m.group(1).lower(), name if name.startswith('"') else f'"{name}"'))
    return out


def sent_target(acct, M):
    """The folder a copy of a sent mail goes into, as a quoted IMAP name, like Thunderbird: the account's `sent_folder`
    setting if given; else the folder the server marks \\Sent (RFC 6154); else the configured folder named like Sent;
    else None."""
    if acct.sent_folder_setting:
        return '"%s"' % acct.sent_folder_setting
    for attrs, name in _folders(M):
        if b"\\sent" in attrs.split():
            return name
    return next(('"%s"' % f for f in acct.folders if re.search(r"sent", f, re.I)), None)


def queue_sent_copy(acct, path):
    """After a send: remember to put a copy of this sent mail (a file in sent/) into the account's Sent folder."""
    msg = email.message_from_bytes(path.read_bytes(), policy=policy.default)
    with _queue(acct, SENT_FILE) as q:
        q.setdefault("sent", []).append({"file": f"sent/{path.name}", "subject": str(msg["Subject"] or "")[:200],
                                         "msgid": str(msg["Message-ID"] or ""), "queued": time.time()})


def push_sent(acct, M=None):
    """Put the queued copies of sent mail into the account's Sent folder (APPEND, marked read, dated like the mail):
    exactly the mail that was sent, Bcc included (as Thunderbird does). A copy that fails stays queued with its error,
    for a retry. Returns how many were saved."""
    with _queue(acct, SENT_FILE) as q:
        q["sent"] = [it for it in q.get("sent", []) if (ROOT / it["file"]).is_file()]  # its file is gone: nothing to copy
        work = list(q["sent"])
    if not work:
        return 0
    own, done, result = M is None, 0, {}  # result: file -> None (done, or its file is gone) | error text
    try:
        M = M or imap_open(acct)
        target = sent_target(acct, M)
        for it in work:
            p = ROOT / it["file"]
            if not p.is_file():
                result[it["file"]] = None
                continue
            if not target:
                result[it["file"]] = "no Sent folder found on the server"
                continue
            data = p.read_bytes()
            msg = email.message_from_bytes(data, policy=policy.default)
            when = msg_ts(msg) or p.stat().st_mtime
            typ, resp = M.append(target, "(\\Seen)", imaplib.Time2Internaldate(when), re.sub(rb"\r?\n", b"\r\n", data))
            if typ == "OK":
                result[it["file"]], done = None, done + 1
            else:
                result[it["file"]] = f"the server refused it: {b' '.join(x for x in resp if isinstance(x, bytes)).decode(errors='replace')}"
    except (Exception, SystemExit) as e:
        for it in work:
            result.setdefault(it["file"], str(e) or e.__class__.__name__)
        raise
    finally:
        with _queue(acct, SENT_FILE) as q:
            q["sent"] = [{**it, "error": result[it["file"]], "tries": it.get("tries", 0) + 1} if result.get(it["file"]) else it
                         for it in q.get("sent", []) if not (it["file"] in result and result[it["file"]] is None)]
        if own and M is not None:
            with contextlib.suppress(Exception):
                M.logout()
    return done


def sent_pending(acct):
    """The copies of sent mail not yet in the server's Sent folder (with an "error" once a try failed)."""
    try:
        return json.loads((acct.dir / SENT_FILE).read_text()).get("sent", [])
    except (OSError, ValueError):
        return []


def push_deletes(acct, M=None):
    """Move the deleted mails to the server's Trash (UID MOVE; without MOVE: COPY + \\Deleted + UID EXPUNGE of just
    those mails). Mails deleted in the Trash itself are removed for good there. Returns how many were done."""
    with _queue(acct, DELETE_FILE) as q:
        work = {f: [list(x) for x in items] for f, items in q.items() if items}
    if not work:
        return 0
    own = M is None
    M = M or imap_open(acct)
    done = 0
    try:
        caps = {c.upper() for c in getattr(M, "capabilities", ())}  # announced before login; ask again after it
        with contextlib.suppress(Exception):
            typ, data = M.capability()
            if typ == "OK" and data and data[-1]:
                caps |= {c.upper() for c in data[-1].decode("ascii", "replace").split()}
        trash = _trash_folder(M)
        for local, items in work.items():
            folder = next((f for f in acct.folders if acct.local(f) == local), None)
            if folder:
                typ, _ = M.select(f'"{folder}"')  # read-write: needed to move or delete
                if typ != "OK":
                    continue
                uidv = M.response("UIDVALIDITY")[1][0].decode()
                uids = sorted({u for v, u in items if v == uidv})  # other UIDVALIDITY: those UIDs mean nothing now
                in_trash = trash is not None and trash.strip('"').lower() == folder.lower()
                if uids and not trash and not in_trash:
                    raise RuntimeError("no Trash folder found on the server")
                for i in range(0, len(uids), 200):
                    seq = ",".join(map(str, uids[i:i + 200]))
                    if not in_trash and "MOVE" in caps:
                        ok = M.uid("MOVE", seq, trash)[0] == "OK"
                    else:
                        ok = in_trash or M.uid("COPY", seq, trash)[0] == "OK"
                        ok = ok and M.uid("STORE", seq, "+FLAGS.SILENT", "(\\Deleted)")[0] == "OK"
                        if ok and "UIDPLUS" in caps:  # only these mails; without UIDPLUS they stay marked \Deleted
                            M.uid("EXPUNGE", seq)
                    if not ok:
                        raise RuntimeError(f"the server refused to delete mails in {folder}")
                done += len(uids)
            with _queue(acct, DELETE_FILE) as q:
                q[local] = [x for x in q.get(local, []) if x not in items]
    finally:
        if own:
            try:
                M.logout()
            except Exception:
                pass
    return done


def _pull_seen(M, acct, local, umap):
    """Take the server's read/unread state and stars (\\Flagged) over for the mails with a known UID (except my marks
    still queued). Returns how many mails changed."""
    if not umap["map"]:
        return 0
    _, resp = M.uid("FETCH", "1:*", "(UID FLAGS)")
    server = {uid: flags for uid, flags, _ in _fetch_items(resp) if flags is not None}
    with _pending(acct) as q:
        queued_seen = set(q.get(local, []))
    with _queue(acct, FLAG_FILE) as q:
        queued_star = set(q.get(local, {}))
    entries = {k: (p, f) for k, p, f in maildir_entries(acct.dir / local)}
    changed = 0
    for key, uid in umap["map"].items():
        if uid not in server or key not in entries:
            continue
        want = {}
        if key not in queued_seen:
            want["S"] = b"\\Seen" in server[uid]
        if key not in queued_star:
            want["F"] = b"\\Flagged" in server[uid]
        if want:
            changed += _set_flags_local(acct, local, key, want, entries[key])
    return changed


FETCH_BATCH, FETCH_BATCH_BYTES = 50, 20 * 1024 * 1024  # mails / bytes per download request (a bigger mail goes alone)


def _uid_seq(uids):
    """An IMAP UID set, ranges joined: [1, 2, 3, 7] -> '1:3,7'."""
    out, uids = [], sorted(uids)
    i = 0
    while i < len(uids):
        j = i
        while j + 1 < len(uids) and uids[j + 1] == uids[j] + 1:
            j += 1
        out.append(str(uids[i]) if i == j else f"{uids[i]}:{uids[j]}")
        i = j + 1
    return ",".join(out)


def _fetch_sizes(M, uids):
    """{uid: size in bytes} (RFC822.SIZE), asked in chunks; a size the server does not give counts as 0."""
    sizes = {}
    for i in range(0, len(uids), 500):
        _, resp = M.uid("FETCH", _uid_seq(uids[i:i + 500]), "(UID RFC822.SIZE)")
        for line in resp or []:
            line = line[0] if isinstance(line, tuple) else line
            if isinstance(line, bytes):
                u, n = re.search(rb"UID (\d+)", line), re.search(rb"RFC822\.SIZE (\d+)", line)
                if u and n:
                    sizes[int(u.group(1))] = int(n.group(1))
    return sizes


def _batches(uids, sizes, max_n=FETCH_BATCH, max_bytes=FETCH_BATCH_BYTES):
    """The UIDs in download order, grouped: at most max_n mails and about max_bytes per request."""
    batch, total = [], 0
    for u in uids:
        n = sizes.get(u, 0)
        if batch and (len(batch) >= max_n or total + n > max_bytes):
            yield batch
            batch, total = [], 0
        batch.append(u)
        total += n
    if batch:
        yield batch


def _fetch_full(M, uids):
    """Download several whole mails in one request (BODY.PEEK: never marks them read). {uid: (flags, raw bytes)};
    a mail deleted on the server meanwhile is simply missing. FLAGS and UID may come before or after the literal."""
    _, resp = M.uid("FETCH", _uid_seq(uids), "(UID FLAGS BODY.PEEK[])")
    out, items = {}, list(resp or [])
    for i, it in enumerate(items):
        if not isinstance(it, tuple) or not isinstance(it[0], bytes):
            continue
        head, body = it[0], it[1]
        tail = b""
        for nxt in items[i + 1:]:
            if isinstance(nxt, tuple):
                break
            if isinstance(nxt, bytes):
                tail += b" " + nxt
        u = re.search(rb"UID (\d+)", head) or re.search(rb"UID (\d+)", tail)
        f = re.search(rb"FLAGS \(([^)]*)\)", head) or re.search(rb"FLAGS \(([^)]*)\)", tail)
        if u and isinstance(body, bytes):
            out[int(u.group(1))] = (f.group(1).split() if f else [], body)
    return out


class SyncTimeUp(Exception):
    """The sync's time budget is used up: everything so far is saved, the next sync continues."""


def sync_account(acct, days, deadline=None):
    M = imap_open(acct)
    state_file = acct.dir / ".state.json"
    acct.dir.mkdir(parents=True, exist_ok=True)
    state = json.loads(state_file.read_text()) if state_file.exists() else {}

    def save():
        state_file.write_text(json.dumps(state, indent=1))

    try:
        n = push_seen(acct, M)
        if n:
            print(f"{acct.id}: marked {n} read on the server")
    except Exception as e:
        print(f"{acct.id}: could not mark mails read on the server ({e}); will retry")
    try:
        n = push_flags(acct, M)
        if n:
            print(f"{acct.id}: changed {n} stars on the server")
    except Exception as e:
        print(f"{acct.id}: could not change stars on the server ({e}); will retry")
    try:
        n = push_deletes(acct, M)
        if n:
            print(f"{acct.id}: moved {n} deleted to the Trash on the server")
    except Exception as e:
        print(f"{acct.id}: could not delete mails on the server ({e}); will retry")
    try:
        target = sent_target(acct, M)
        state["sent_folder"] = target.strip('"') if target else None  # shown by `account list`
        save()
        n = push_sent(acct, M) if acct.sent_copy or sent_pending(acct) else 0
        if n:
            print(f"{acct.id}: saved {n} sent mail in {target}")
    except Exception as e:
        print(f"{acct.id}: could not save the copy of a sent mail in Sent ({e}); will retry")
    for folder in acct.folders:
        local = acct.local(folder)
        typ, _ = M.select(f'"{folder}"', readonly=True)  # read-only: downloading never changes the server
        if typ != "OK":
            print(f"{acct.id}/{folder}: cannot open, skipped")
            continue
        uidv = M.response("UIDVALIDITY")[1][0].decode()
        st = state.get(folder)
        if not st or st["uidvalidity"] != uidv:
            st = {"uidvalidity": uidv, "last_uid": 0}
        if st["last_uid"]:
            _, data = M.uid("SEARCH", None, f"UID {st['last_uid'] + 1}:*")
        elif days:
            t = time.gmtime(time.time() - days * 86400)
            _, data = M.uid("SEARCH", None, "SINCE", f"{t.tm_mday}-{MONTHS[t.tm_mon - 1]}-{t.tm_year}")
        else:
            _, data = M.uid("SEARCH", None, "ALL")
        box = mailbox.Maildir(acct.dir / local, create=True)
        umap = _uid_map(acct, local)
        if umap.get("uidvalidity") != uidv:
            umap = {"uidvalidity": uidv, "map": {}}
            (acct.dir / local / UIDS_JOURNAL).unlink(missing_ok=True)
        have = set(umap["map"].values())  # already here (also those a stopped sync got after its last save)
        uids = sorted(int(u) for u in data[0].split() if int(u) > st["last_uid"] and int(u) not in have)
        new = 0
        time_up = False
        sizes = _fetch_sizes(M, uids) if len(uids) > 1 else {}
        done = unsaved = 0
        with open(acct.dir / local / UIDS_JOURNAL, "a") as journal:
            for batch in _batches(uids, sizes):
                if deadline and time.monotonic() > deadline:
                    time_up = True
                    break
                got = _fetch_full(M, batch)  # several mails per request: far fewer round trips
                for uid in batch:
                    done += 1
                    if uid not in got:  # deleted on the server since the SEARCH
                        continue
                    flags, raw = got[uid]
                    msg = mailbox.MaildirMessage(raw)
                    if b"\\Seen" in flags:
                        msg.set_subdir("cur")
                        msg.add_flag("S")
                    if b"\\Flagged" in flags:
                        msg.set_subdir("cur")
                        msg.add_flag("F")
                    key = box.add(msg)
                    journal.write(f"{uidv} {key} {uid}\n")  # at once: a kill right after this loses nothing
                    journal.flush()
                    umap["map"][key] = uid
                    new += 1
                    unsaved += 1
                st["last_uid"] = max(st["last_uid"], batch[-1])
                state[folder] = st
                if unsaved >= 50:
                    unsaved = 0
                    save()
                    _save_uid_map(acct, local, umap)
                    journal.seek(0)
                    journal.truncate()  # emptied, not deleted: this open file stays the journal
                    index_update(acct, local)  # keep the index (and Claude's view) current during a long sync
                    print(f"{acct.id}/{folder}: {done}/{len(uids)}", flush=True)
        state[folder] = st
        save()
        _save_uid_map(acct, local, umap, clear_journal=True)
        # copies left by a download that was stopped before it was recorded (older versions): after every download,
        # and once in every folder
        dropped = 0
        if new or not umap.get("dedup1"):
            dropped = _drop_duplicates(acct, local, umap)
            umap["dedup1"] = True
            _save_uid_map(acct, local, umap)
            if dropped:
                print(f"{acct.id}/{folder}: removed {dropped} duplicate local copies")
        if new or dropped:
            index_update(acct, local)  # index the new mails now, so `show`/`list`/`search` (and Claude) need not
        if time_up:
            print(f"{acct.id}/{folder}: {new} new, the rest at the next sync (time budget used up)", flush=True)
            M.logout()
            raise SyncTimeUp()
        if not umap.get("backfilled"):  # once per folder: mails downloaded before UIDs were recorded
            found = _backfill_uids(M, acct, folder, local, umap)
            umap["backfilled"] = True
            if found:
                print(f"{acct.id}/{folder}: linked {found} earlier mails to the server")
        _save_uid_map(acct, local, umap)
        changed = _pull_seen(M, acct, local, umap)
        print(f"{acct.id}/{folder}: {new} new" + (f", {changed} read/star changes taken over" if changed else ""))
        if changed:
            index_update(acct, local)
    M.logout()


# ---------- push: IMAP IDLE on INBOX (read-only; it only tells the viewer to sync) ----------

IDLE_ROUND = 24 * 60  # RFC 2177: renew IDLE well before the servers' 30-minute inactivity timeout
POLL_EVERY = 60  # a server without IDLE: NOOP on the open INBOX this often
_CHANGE = re.compile(rb"\* (?:\d+ (?:EXISTS|EXPUNGE|FETCH)\b|VANISHED\b)", re.I)


class PushLost(Exception):
    """The push connection failed or was closed by the server (the caller reconnects)."""


def watch_inbox(acct, on_change, stop, on_state=lambda mode, msg: None, round_secs=IDLE_ROUND, poll_secs=POLL_EVERY,
                debounce=2.0):
    """Keep one connection to the account's INBOX, opened read-only (EXAMINE), and call on_change() when the server
    reports a change: new mail (EXISTS), a mail removed (EXPUNGE/VANISHED), flags changed (FETCH). Uses IMAP IDLE
    (RFC 2177) if the server offers it, else NOOP every poll_secs. Several notices within `debounce` seconds make one
    call. Changes nothing on the server. Returns when `stop` is set; raises when the connection fails."""
    M = imap_open(acct)
    try:
        typ, dat = M.select("INBOX", readonly=True)
        if typ != "OK":
            raise PushLost(f"cannot open INBOX: {dat}")
        typ, dat = M.capability()  # after login: some servers announce IDLE only then
        caps = (dat[-1] or b"").upper().split() if typ == "OK" and dat else []
        M.untagged_responses.clear()
        if b"IDLE" in caps:
            on_state("idle", "")
            _idle_loop(M.sock, on_change, stop, round_secs, debounce)
        else:
            on_state("poll", f"the server has no IDLE: checked every {poll_secs}s")
            while not stop.wait(poll_secs):
                M.noop()
                changed = any(k in M.untagged_responses for k in ("EXISTS", "EXPUNGE", "FETCH", "VANISHED"))
                M.untagged_responses.clear()
                if changed:
                    on_change()
    finally:
        try:
            M.shutdown()
        except Exception:
            pass


def _idle_loop(sock, on_change, stop, round_secs, debounce):
    """IDLE rounds on an authenticated connection with INBOX open. Reads the socket directly (imaplib has no IDLE
    before Python 3.14); everything imaplib asked for has been answered, so nothing of ours waits in its buffer."""
    buf = bytearray()

    def line(deadline, stoppable=True):  # one line without CRLF; None at the deadline or (if stoppable) on stop
        while True:
            i = buf.find(b"\r\n")
            if i >= 0:
                out = bytes(buf[:i])
                del buf[:i + 2]
                return out
            left = deadline - time.monotonic()
            if left <= 0 or (stoppable and stop.is_set()):
                return None
            if not getattr(sock, "pending", lambda: 0)():  # TLS: decrypted bytes may already wait in the SSL object
                if not select.select([sock], [], [], min(left, 1.0))[0]:
                    continue
            data = sock.recv(65536)
            if not data:
                raise PushLost("the server closed the connection")
            buf.extend(data)

    def untagged(ln):
        if ln.upper().startswith(b"* BYE"):
            raise PushLost(ln.decode(errors="replace"))
        return bool(_CHANGE.match(ln))

    n = 0
    while not stop.is_set():
        n += 1
        tag = b"P%d" % n
        sock.sendall(tag + b" IDLE\r\n")
        due = None  # when to report the changes seen so far (debounce)
        while True:  # until "+ idling"
            ln = line(time.monotonic() + NET_TIMEOUT, stoppable=False)
            if ln is None:
                raise PushLost("no answer to IDLE")
            if ln.startswith(b"+"):
                break
            if ln.startswith(tag + b" "):
                raise PushLost("IDLE refused: " + ln.decode(errors="replace"))
            if untagged(ln) and due is None:
                due = time.monotonic() + debounce
        end = time.monotonic() + round_secs
        while True:
            ln = line(min(end, due) if due else end)
            if ln is None:
                if due and time.monotonic() >= due and not stop.is_set():
                    due = None
                    on_change()
                    continue
                break  # round over, or stop
            if untagged(ln) and due is None:
                due = time.monotonic() + debounce
        sock.sendall(b"DONE\r\n")
        while True:  # until the tagged answer of this IDLE
            ln = line(time.monotonic() + NET_TIMEOUT, stoppable=False)
            if ln is None:
                raise PushLost("no answer to DONE")
            if ln.startswith(tag + b" "):
                if not ln[len(tag) + 1:].upper().startswith(b"OK"):
                    raise PushLost("IDLE ended with: " + ln.decode(errors="replace"))
                break
            if untagged(ln) and due is None:
                due = time.monotonic()
        if due and not stop.is_set():
            on_change()


def sync(args):
    refuse_if_claude_role("sync")
    ensure_dirs()
    lock = open(MAILDIR / ".sync.lock", "w")  # one sync at a time (CLI and web viewer)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Another sync is running; skipped")
        return
    want = args.acct or args.account
    accs = [get_account(want)] if want else list(accounts().values())
    failed = 0
    deadline = time.monotonic() + args.max_time if getattr(args, "max_time", None) else None
    for acct in accs:
        try:
            sync_account(acct, args.days, deadline)
        except SyncTimeUp:
            print("Time budget used up; the next sync continues where this one stopped.")
            break
        except SystemExit as e:  # e.g. missing login: report, continue with the other accounts
            print(f"{acct.id}: {e}")
            failed += 1
        except Exception as e:
            print(f"{acct.id}: sync failed: {e}")
            failed += 1
    if failed:
        sys.exit(1)


# ---------- reading local mail ----------

def msg_ts(msg):
    try:
        return email.utils.parsedate_to_datetime(msg["Date"]).timestamp()
    except (TypeError, ValueError):
        return 0


def maildir_entries(d):
    """[(key, path, flags)] of a Maildir folder. Done by hand: mailbox.Maildir.get_flags needs Python 3.13."""
    out = []
    for sub in ("new", "cur"):
        if (d / sub).is_dir():
            for e in os.scandir(d / sub):
                if e.is_file() and not e.name.startswith("."):
                    key, _, info = e.name.partition(":")
                    out.append((key, Path(e.path), info[2:] if info.startswith("2,") else ""))
    return out


INDEX_DB, INDEX_SCHEMA, OLD_INDEX = ".inkmate.db", 2, ".inkmate-index.json"
BODY_MAX = 200_000  # characters of a mail's text kept for the full-text search
_index_locks, _index_locks_lock = {}, threading.Lock()


def _hdr(m, name):
    try:
        return str(m[name] or "")
    except Exception:  # broken header encoding
        return ""


def summarize(path):
    """One mail's index entry (parses the whole file once): list fields, full text for the search, addresses for the
    suggestions, and the reply headers (Message-ID, In-Reply-To, References) for threading."""
    s = {"ts": 0, "from": "", "to": "", "subject": "", "snippet": "", "att": False, "frm_all": "", "rcpt_all": "",
         "body": "", "addrs": [], "msgid": "", "inreplyto": "", "refs": ""}
    try:
        m = email.message_from_bytes(read_file(path), policy=policy.default)
        s["ts"] = msg_ts(m)
        name, addr = email.utils.parseaddr(_hdr(m, "From"))
        tname, taddr = email.utils.parseaddr(_hdr(m, "To"))
        text = " ".join(body_of(m).split())
        s.update({"from": name or addr, "to": tname or taddr, "subject": _hdr(m, "Subject"), "snippet": text[:180],
                  "att": any(True for _ in m.iter_attachments()), "body": text[:BODY_MAX],
                  "frm_all": _hdr(m, "From"), "rcpt_all": " ".join(_hdr(m, h) for h in ("To", "Cc")),
                  # [role, name, address] for the address suggestions of the draft editor (f = From, t = To/Cc)
                  "addrs": [[r, n, a.lower()] for r, hs in (("f", ("From",)), ("t", ("To", "Cc")))
                            for n, a in email.utils.getaddresses([_hdr(m, h) for h in hs]) if ADDR_OK.fullmatch(a)][:50],
                  "msgid": _hdr(m, "Message-ID").strip(), "inreplyto": _hdr(m, "In-Reply-To").strip(),
                  "refs": " ".join(_hdr(m, "References").split())})
    except Exception as e:
        s["subject"] = f"(cannot read: {e})"
    return s


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS mails(id INTEGER PRIMARY KEY, folder TEXT NOT NULL, key TEXT NOT NULL, fname TEXT NOT NULL,
  flags TEXT NOT NULL DEFAULT '', ts REAL NOT NULL DEFAULT 0, frm TEXT, rcpt TEXT, subject TEXT, snippet TEXT,
  att INTEGER NOT NULL DEFAULT 0, msgid TEXT, inreplyto TEXT, refs TEXT, UNIQUE(folder, key));
CREATE INDEX IF NOT EXISTS mails_order ON mails(folder, ts, key);
CREATE INDEX IF NOT EXISTS mails_msgid ON mails(msgid);
CREATE TABLE IF NOT EXISTS addrs(mail_id INTEGER NOT NULL, role TEXT, name TEXT, addr TEXT);
CREATE INDEX IF NOT EXISTS addrs_mail ON addrs(mail_id);
CREATE TABLE IF NOT EXISTS refs(mail_id INTEGER NOT NULL, ref TEXT NOT NULL, own INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS refs_ref ON refs(ref);
CREATE INDEX IF NOT EXISTS refs_mail ON refs(mail_id);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(frm, rcpt, subject, body, tokenize='unicode61 remove_diacritics 2');
"""
_LIGHT = "key, fname, flags, ts, frm, rcpt, subject, snippet, att"


def _light(row, d):
    key, fname, flags, ts, frm, rcpt, subject, snippet, att = row
    return {"key": key, "path": d / fname, "flags": flags, "ts": ts, "from": frm or "", "to": rcpt or "",
            "subject": subject or "", "snippet": snippet or "", "att": bool(att)}


def _msg_ids(text):
    """The <...> message ids in a header, normalized (lowercase)."""
    return [x.lower() for x in re.findall(r"<[^<>\s]+>", text or "")]


def _refs_of(msgid, inreplyto, refs):
    """[(id, own)]: the mail's own Message-ID (own=1) and the ids it replies to (In-Reply-To, References), at most 60."""
    own = _msg_ids(msgid)[:1]
    parents = list(dict.fromkeys(_msg_ids(inreplyto) + _msg_ids(refs)))
    return [(r, 1) for r in own] + [(r, 0) for r in parents if r not in own][-60:]


def _writable(acct):
    return os.access(acct.dir, os.W_OK)


def _open(acct, write):
    """The account's index database (Maildir/<account>/.inkmate.db). Rollback journal, so Claude's container can read it
    from its read-only mount. None if read-only and not built yet."""
    p = acct.dir / INDEX_DB
    if write:
        c = sqlite3.connect(p, timeout=60)
        c.execute("PRAGMA journal_mode=DELETE")
        c.executescript(_SCHEMA)
        v = c.execute("SELECT v FROM meta WHERE k='schema'").fetchone()
        if v is not None and int(v[0]) == 1:  # schema 1 had no refs table: fill it from the stored reply headers
            c.executemany("INSERT INTO refs VALUES (?,?,?)", [
                (i, r, own) for i, mid, irt, refs in c.execute("SELECT id, msgid, inreplyto, refs FROM mails").fetchall()
                for r, own in _refs_of(mid, irt, refs)])
            c.execute("INSERT OR REPLACE INTO meta VALUES ('schema', ?)", (str(INDEX_SCHEMA),))
            c.commit()
            v = (str(INDEX_SCHEMA),)
        if v is None or int(v[0]) != INDEX_SCHEMA:  # new or unknown layout: start over (rebuilt from the Maildir)
            c.close()
            p.unlink(missing_ok=True)
            c = sqlite3.connect(p, timeout=60)
            c.execute("PRAGMA journal_mode=DELETE")
            c.executescript(_SCHEMA)
            c.execute("INSERT OR REPLACE INTO meta VALUES ('schema', ?)", (str(INDEX_SCHEMA),))
            c.commit()
        return c
    if not p.exists():
        return None
    try:
        return sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=60)
    except sqlite3.Error:
        return None


def _stamp(d):
    """Changes whenever a mail file is added, removed or renamed in the folder (directory mtimes)."""
    out = []
    for sub in ("new", "cur"):
        try:
            out.append(str((d / sub).stat().st_mtime_ns))
        except OSError:
            out.append("0")
    return "/".join(out)


def _folder_dir(acct, folder):
    d = acct.dir / folder
    if not d.is_dir():
        sys.exit(f"No folder {folder!r} for account {acct.id} (have: {', '.join(acct.local_folders)})")
    return d


def index_update(acct, folder):
    """Bring the index of one folder up to date (writers only: the mail container). Each mail is parsed once; a quick
    check of the folder's directory times skips everything when nothing changed. Returns the number of mails added."""
    d = _folder_dir(acct, folder)
    with _index_locks_lock:
        tlock = _index_locks.setdefault(str(acct.dir), threading.Lock())
    with tlock, open(acct.dir / (INDEX_DB + ".lock"), "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)  # one writer at a time (viewer threads, sync process, CLI)
        (acct.dir / folder / OLD_INDEX).unlink(missing_ok=True)  # the JSON index this replaces
        c = _open(acct, True)
        try:
            stamp = _stamp(d)
            row = c.execute("SELECT v FROM meta WHERE k=?", (f"stamp:{folder}",)).fetchone()
            if row and row[0] == stamp:
                return 0
            files = {k: (p, f) for k, p, f in maildir_entries(d)}
            have = {k: (i, fn) for k, i, fn in c.execute("SELECT key, id, fname FROM mails WHERE folder=?", (folder,))}
            for k in [k for k in have if k not in files]:
                i = have[k][0]
                c.execute("DELETE FROM mails WHERE id=?", (i,))
                c.execute("DELETE FROM addrs WHERE mail_id=?", (i,))
                c.execute("DELETE FROM refs WHERE mail_id=?", (i,))
                c.execute("DELETE FROM fts WHERE rowid=?", (i,))
            added = 0
            for k, (p, flags) in files.items():
                fname = f"{p.parent.name}/{p.name}"
                if k in have:
                    if have[k][1] != fname:  # flags changed (file renamed)
                        c.execute("UPDATE mails SET fname=?, flags=? WHERE id=?", (fname, flags, have[k][0]))
                    continue
                s = summarize(p)
                cur = c.execute("INSERT OR IGNORE INTO mails(folder, key, fname, flags, ts, frm, rcpt, subject, snippet, att,"
                                " msgid, inreplyto, refs) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (folder, k, fname, flags, s["ts"], s["from"], s["to"], s["subject"], s["snippet"],
                                 int(s["att"]), s["msgid"], s["inreplyto"], s["refs"]))
                if cur.rowcount != 1:
                    continue
                i = cur.lastrowid
                c.executemany("INSERT INTO addrs VALUES (?,?,?,?)", [(i, r, n, a) for r, n, a in s["addrs"]])
                c.executemany("INSERT INTO refs VALUES (?,?,?)",
                              [(i, r, own) for r, own in _refs_of(s["msgid"], s["inreplyto"], s["refs"])])
                c.execute("INSERT INTO fts(rowid, frm, rcpt, subject, body) VALUES (?,?,?,?,?)",
                          (i, s["frm_all"], s["rcpt_all"], s["subject"], s["body"]))
                added += 1
                if added % 200 == 0:
                    c.commit()  # readers see the progress of a long first build
            c.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"stamp:{folder}", stamp))
            c.commit()
            return added
        finally:
            c.close()


class Folder:
    """Read access to one folder's mails in date order (NUM = position + 1, the same in the CLI and the viewer).
    Where the index can be written (mail container) it is brought up to date first. Where it cannot (Claude's
    container) and the folder changed since it was built, the few new mails are added in memory, so the numbers
    still match the viewer's."""

    def __init__(self, acct, folder):
        self.acct, self.folder, self.d = acct, folder, _folder_dir(acct, folder)
        if _writable(acct):
            index_update(acct, folder)
            self.c = _open(acct, False)
        else:
            self.c = _open(acct, False)
        self.merged = None  # full ordered list, only when the index lags behind (read-only)
        fresh = False
        if self.c is not None:
            try:
                row = self.c.execute("SELECT v FROM meta WHERE k=?", (f"stamp:{folder}",)).fetchone()
                fresh = bool(row) and row[0] == _stamp(self.d)
            except sqlite3.Error:
                self.c = None
        if not fresh:
            self._merge()

    def _merge(self):
        files = {k: (p, f) for k, p, f in maildir_entries(self.d)}
        rows = {}
        if self.c is not None:
            for r in self.c.execute(f"SELECT {_LIGHT} FROM mails WHERE folder=?", (self.folder,)):
                if r[0] in files:
                    rows[r[0]] = {**_light(r, self.d), "path": files[r[0]][0], "flags": files[r[0]][1]}
        self.extra = {}
        for k, (p, f) in files.items():
            if k not in rows:
                s = summarize(p)
                rows[k] = {"key": k, "path": p, "flags": f, "ts": s["ts"], "from": s["from"], "to": s["to"],
                           "subject": s["subject"], "snippet": s["snippet"], "att": s["att"]}
                self.extra[k] = s
        self.merged = sorted(rows.values(), key=lambda r: (r["ts"], r["key"]))

    def count(self):
        if self.merged is not None:
            return len(self.merged)
        return self.c.execute("SELECT COUNT(*) FROM mails WHERE folder=?", (self.folder,)).fetchone()[0]

    def rows(self, offset=0, limit=-1):
        """Mails in date order from position offset (0-based), each with "num"."""
        if self.merged is not None:
            part = self.merged[offset:] if limit < 0 else self.merged[offset:offset + limit]
        else:
            part = [_light(r, self.d) for r in self.c.execute(
                f"SELECT {_LIGHT} FROM mails WHERE folder=? ORDER BY ts, key LIMIT ? OFFSET ?",
                (self.folder, limit, offset))]
        return [{**r, "num": offset + i} for i, r in enumerate(part, 1)]

    def at(self, num):
        r = self.rows(num - 1, 1) if num >= 1 else []
        return r[0] if r else None

    def num_of(self, key):
        if self.merged is not None:
            return next((i for i, r in enumerate(self.merged, 1) if r["key"] == key), 0)
        row = self.c.execute("SELECT ts FROM mails WHERE folder=? AND key=?", (self.folder, key)).fetchone()
        if not row:
            return 0
        return self.c.execute("SELECT COUNT(*) FROM mails WHERE folder=? AND (ts<? OR (ts=? AND key<=?))",
                              (self.folder, row[0], row[0], key)).fetchone()[0]

    def find(self, key):
        """(path, flags) of one mail by its key, or None."""
        if self.merged is None:
            row = self.c.execute("SELECT fname, flags FROM mails WHERE folder=? AND key=?", (self.folder, key)).fetchone()
            if row and (self.d / row[0]).is_file():
                return self.d / row[0], row[1]
        for k, p, f in maildir_entries(self.d):
            if k == key:
                return p, f
        return None


def folder_rows(acct, folder):
    """All mails of a folder in date order (each with "num"): the viewer's list."""
    return Folder(acct, folder).rows()


# ---------- threads (conversations) ----------

THREAD_MAX = 200


def thread(acct, folder, key):
    """The conversation a mail belongs to, across all folders and accounts, oldest first:
    [{account, folder, key, num, ts, from, to, subject, snippet, att, flags, current}]. Mails are linked by their reply
    headers (Message-ID, In-Reply-To, References): a mail joins when it names one of the conversation's ids or one of
    its own ids is named; two replies to the same (even missing) mail are linked through it. A mail without reply
    headers is a conversation of its own. The same mail in two folders (Gmail labels) is listed once."""
    _folder_dir(acct, folder)
    accs = list(accounts().values())
    if acct.id not in {a.id for a in accs}:
        accs.append(acct)
    for a in accs:  # where the index can be written: up to date first (a quick check per folder when nothing changed)
        if _writable(a):
            for f in a.local_folders:
                if (a.dir / f).is_dir():
                    index_update(a, f)
    conns = {}
    try:
        for a in accs:
            c = _open(a, False)
            if c is not None:
                try:
                    c.execute("SELECT 1 FROM refs LIMIT 1")
                    conns[a.id] = (a, c)
                except sqlite3.Error:  # an index from before threads (read-only here): no conversations yet
                    c.close()
        if acct.id not in conns:
            return []
        start = conns[acct.id][1].execute("SELECT id FROM mails WHERE folder=? AND key=?", (folder, key)).fetchone()
        if not start:
            return []
        ids = {r for (r,) in conns[acct.id][1].execute("SELECT ref FROM refs WHERE mail_id=?", (start[0],))}
        found = {(acct.id, start[0])}
        for _ in range(12):  # grow until nothing new (a conversation is rarely more than a few steps wide)
            if not ids or len(found) >= THREAD_MAX:
                break
            new_ids = set()
            for aid, (a, c) in conns.items():
                q = ",".join("?" * len(ids))
                rows = c.execute(f"SELECT DISTINCT mail_id FROM refs WHERE ref IN ({q}) LIMIT {THREAD_MAX}",
                                 list(ids)).fetchall()
                fresh = [m for (m,) in rows if (aid, m) not in found]
                found.update((aid, m) for m in fresh)
                if fresh:
                    new_ids.update(r for (r,) in c.execute(
                        f"SELECT ref FROM refs WHERE mail_id IN ({','.join('?' * len(fresh))})", fresh))
            new_ids -= ids
            if not new_ids:
                break
            ids |= new_ids
        out, seen = [], {}
        views = {}
        for aid, mid in found:
            a, c = conns[aid]
            r = c.execute("SELECT folder, key, fname, flags, ts, frm, rcpt, subject, snippet, att, msgid FROM mails "
                          "WHERE id=?", (mid,)).fetchone()
            if not r:
                continue
            f, k, fname, flags, ts, frm, rcpt, subj, snip, att, msgid = r
            if not (a.dir / f / fname).is_file():
                continue
            cur = aid == acct.id and f == folder and k == key
            item = {"account": aid, "folder": f, "key": k, "ts": ts, "from": frm or "", "to": rcpt or "",
                    "subject": subj or "", "snippet": snip or "", "att": bool(att), "flags": flags, "current": cur,
                    "_a": a}
            dup = (_msg_ids(msgid) or [None])[0]
            if dup and dup in seen:  # same mail in two folders: keep the one opened, else the inbox copy
                j = seen[dup]
                if cur or (not out[j]["current"] and f == "INBOX"):
                    out[j] = item
                continue
            if dup:
                seen[dup] = len(out)
            out.append(item)
    finally:
        for _, c in conns.values():
            c.close()
    if len(out) < 2:
        return []
    out.sort(key=lambda i: (i["ts"], i["account"], i["folder"], i["key"]))
    for i in out:
        a = i.pop("_a")
        v = views.get((a.id, i["folder"])) or views.setdefault((a.id, i["folder"]), Folder(a, i["folder"]))
        i["num"] = v.num_of(i["key"])
    return out


def thread_cmd(args):
    acct, folder, num = parse_ref(args.ref, getattr(args, "account", None))
    key, _, _ = get_message(acct, folder, num)
    items = thread(acct, folder, key)
    if not items:
        print(f"{acct.id} {folder} #{num} is not part of a longer conversation (no linked replies downloaded).")
        return
    for i in items:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(i["ts"])) if i["ts"] else "?"
        mark = ">" if i["current"] else " "
        ref = f'{i["account"]} {i["folder"]} #{i["num"]}'
        print(f'{mark} {ref:<24} {when}  {i["from"][:26]:<26}  {i["subject"][:60]}')
    print(f'({len(items)} mails in this conversation, oldest first; > = the one asked for. '
          f'Read one with: show "ACCOUNT FOLDER #NUM")')


# ---------- search (SQLite FTS5) ----------

_FIELDS = {"from": "frm", "to": "rcpt", "cc": "rcpt", "subject": "subject", "body": "body"}
_TOKEN = re.compile(r'(-?)(?:(\w+):)?("([^"]*)"?|\S+)')


def _date_ts(s):
    """Start of a day, month or year (local time): after:2025-03 = from 1 March 2025, before:2025-03 = until then."""
    for fmt in ("%Y-%m-%d", "%Y-%m", "%Y"):
        try:
            return time.mktime(time.strptime(s, fmt))
        except ValueError:
            continue
    raise ValueError(f"bad date {s!r} (use YYYY-MM-DD, YYYY-MM or YYYY)")


def parse_query(q):
    """'from:anna szerződés "exact phrase" -newsletter after:2025-01 invoice OR számla' -> (FTS5 MATCH expression or None,
    NOT expression or None, [SQL conditions], [params], [plain words for matching mails not yet indexed]).
    Words match by prefix and without accents (kov finds Kovács); "quoted" is an exact phrase."""
    pos, neg, conds, params, words = [], [], [], [], []
    for m in _TOKEN.finditer(q or ""):
        minus, field, raw, quoted = m.group(1), (m.group(2) or "").lower(), m.group(3), m.group(4)
        if not field and not minus and raw == "OR":
            if pos and pos[-1] != "OR":
                pos.append("OR")
            continue
        if field == "is" and raw.lower() in ("starred", "flagged", "unread", "read"):
            v = raw.lower()
            has = "instr(m.flags, ?) > 0" if v != "unread" else "instr(m.flags, ?) = 0"
            if minus:
                has = "NOT (" + has + ")"
            conds.append(has)
            params.append("F" if v in ("starred", "flagged") else "S")
            continue
        if field in ("after", "before"):
            conds.append("m.ts >= ?" if field == "after" else "m.ts < ?")
            params.append(_date_ts(raw))
            continue
        col = _FIELDS.get(field)
        if field and not col:  # unknown "x:y": search it as text
            raw, quoted = f"{field}:{raw}", None
        text = (quoted if quoted is not None else raw).replace('"', " ").strip()
        if not re.search(r"\w", text):
            continue
        term = f'"{text}"' + ("" if quoted is not None else "*")
        if col:
            term = f"{col} : {term}"
        if minus:
            neg.append(term)
        else:
            if pos and pos[-1] != "OR":
                pos.append("AND")
            pos.append(term)
            words.append(text)
    while pos and pos[-1] in ("OR", "AND"):
        pos.pop()
    return (" ".join(pos) or None), (" OR ".join(neg) or None), conds, params, words


def search(q, accts, folder=None, limit=20, order="date", details=True):
    """Mails matching q in these accounts (and folder), newest first (or best match first with order="rank"):
    [{account, folder, num, key, ts, from, subject, snippet}]. limit=0: all; details=False: no num/snippet (cheaper)."""
    match, notm, conds, params, words = parse_query(q)
    if not match and not notm and not conds:
        return []
    found, conns = [], []
    try:
        for acct in accts:
            folders = [f for f in acct.local_folders if (acct.dir / f).is_dir() and (folder is None or f == folder)]
            if not folders:
                continue
            views = {f: Folder(acct, f) for f in folders}  # brings the index up to date where it can be written
            c = _open(acct, False)
            if c is not None:
                conns.append(c)
                where, args = [f"m.folder IN ({','.join('?' * len(folders))})"], list(folders)
                if match:
                    where.append("m.id IN (SELECT rowid FROM fts WHERE fts MATCH ?)")
                    args.append(match)
                if notm:
                    where.append("m.id NOT IN (SELECT rowid FROM fts WHERE fts MATCH ?)")
                    args.append(notm)
                score = ("(SELECT bm25(fts) FROM fts WHERE fts MATCH ? AND rowid = m.id)"
                         if match and order == "rank" else "0")
                sql = (f"SELECT m.folder, m.key, m.ts, m.frm, m.subject, m.id, {score} FROM mails m "
                       f"WHERE {' AND '.join(where + conds)}")
                try:
                    rows = c.execute(sql, ([match] if score != "0" else []) + args + params).fetchall()
                except sqlite3.OperationalError as e:
                    raise ValueError(f"cannot search for {q!r}: {e}")
                for f, k, ts, frm, subj, mid, sc in rows:
                    found.append({"account": acct.id, "folder": f, "key": k, "ts": ts, "from": frm or "",
                                  "subject": subj or "", "score": sc, "_c": c, "_id": mid, "_v": views[f]})
            for f, v in views.items():  # mails a read-only index does not have yet: plain word match
                for k, s in getattr(v, "extra", {}).items():
                    hay = _fold(" ".join([s["frm_all"], s["rcpt_all"], s["subject"], s["body"]]))
                    if words and not conds and not notm and all(_fold(w) in hay for w in words):
                        found.append({"account": acct.id, "folder": f, "key": k, "ts": s["ts"], "from": s["from"],
                                      "subject": s["subject"], "score": 0, "_snip": s["snippet"][:120], "_v": v})
        found.sort(key=(lambda h: h["score"]) if order == "rank" else (lambda h: -h["ts"]))
        if limit:
            found = found[:limit]
        out = []
        for h in found:
            if details:
                h["num"] = h["_v"].num_of(h["key"])
                if not h["num"]:
                    continue  # file gone meanwhile
                if "_c" in h and match:
                    r = h["_c"].execute("SELECT snippet(fts, 3, '[', ']', '…', 14) FROM fts WHERE fts MATCH ? "
                                        "AND rowid=?", (match, h["_id"])).fetchone()
                    h["snippet"] = (r[0] if r else "") or ""
                else:
                    h["snippet"] = h.get("_snip", "")
            out.append({k: v for k, v in h.items() if not k.startswith("_")})
        return out
    finally:
        for c in conns:
            c.close()


def address_book(accts):
    """Everyone in the downloaded mail (From/To/Cc) except the configured accounts, with a score (mails I wrote to them
    count 3, mails from them 1, being in To/Cc with others 0.2), the latest name and the latest date: [{addr, name,
    score, last}], best first. For the draft editor's address suggestions."""
    mine = sorted({a.address.lower() for a in [*accounts().values(), *accts] if getattr(a, "address", "")})
    q = ",".join("?" * len(mine)) or "''"
    agg = {}
    for acct in accts:
        c = _open(acct, False)
        if c is None:
            continue
        try:
            rows = c.execute(
                f"SELECT a.addr, a.name, MAX(m.ts), SUM(CASE WHEN fm.mail_id IS NOT NULL THEN 3 WHEN a.role='f' THEN 1 "
                f"ELSE 0.2 END) FROM addrs a JOIN mails m ON m.id = a.mail_id LEFT JOIN (SELECT DISTINCT mail_id FROM addrs "
                f"WHERE role='f' AND addr IN ({q})) fm ON fm.mail_id = a.mail_id WHERE a.addr NOT IN ({q}) "
                f"GROUP BY a.addr, a.name", mine + mine).fetchall()
        finally:
            c.close()
        for addr, name, last, score in rows:
            e = agg.setdefault(addr, {"addr": addr, "name": "", "score": 0.0, "last": 0, "_nlast": -1})
            e["score"] += score or 0
            e["last"] = max(e["last"], last or 0)
            if name and (last or 0) > e["_nlast"]:
                e["name"], e["_nlast"] = name, last or 0
    out = sorted(agg.values(), key=lambda e: (-e["score"], -e["last"]))
    for e in out:
        del e["_nlast"]
    return out


def _fold(s):
    return "".join(ch for ch in unicodedata.normalize("NFKD", s.lower()) if not unicodedata.combining(ch))


def search_keys(acct, folder, q):
    """Keys of the mails in one folder that match q (the viewer's search box)."""
    return {h["key"] for h in search(q, [acct], folder, limit=0, details=False)}


def search_cmd(args):
    accs = [get_account(args.account)] if args.account else list(accounts().values())
    folder = None
    if args.folder:
        if len(accs) != 1:
            folder = args.folder
        else:
            folder = next((accs[0].local(f) for f in accs[0].folders
                           if args.folder.lower() in (f.lower(), accs[0].local(f).lower())), args.folder)
    try:
        hits = search(" ".join(args.query), accs, folder, args.n, "rank" if args.rank else "date")
    except ValueError as e:
        sys.exit(str(e))
    for h in hits:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(h["ts"])) if h["ts"] else "?"
        print(f'{h["account"]} {h["folder"]} #{h["num"]:<5} {when}  {h["from"][:26]:<26}  {h["subject"][:70]}')
        if h["snippet"]:
            print(f'      {h["snippet"][:160]}')
    more = f", maybe more: use -n {args.n * 5}" if len(hits) >= args.n else ""
    print(f"({len(hits)} found{more}; {'best match' if args.rank else 'newest'} first. "
          f'Read one with: show "ACCOUNT FOLDER #NUM")')


def parse_ref(tokens, default_account=None):
    """'work INBOX #55', 'work:INBOX:55', 'Sent Items 3', '55' -> (account, local folder, num)."""
    text = " ".join(tokens).strip()
    accs = accounts()
    acct = None
    for sep in (" ", ":", "/"):
        head, s, rest = text.partition(sep)
        head = next((a for a in accs if a.lower() == head.lower()), head)  # any case: "tmit INBOX #5" finds TMIT
        if s and head in accs:
            acct, text = accs[head], rest.strip()
            break
    m = re.match(r"^(?:(?P<folder>.+?)[\s:/]+)?#?(?P<num>\d+)$", text)
    if not m:
        sys.exit(f"Cannot parse reference {text!r}; use e.g. 'work INBOX #55'")
    acct = acct or get_account(default_account)
    folder = m.group("folder") or "INBOX"
    for f in acct.folders:
        if folder.lower() in (f.lower(), acct.local(f).lower()):
            return acct, acct.local(f), int(m.group("num"))
    sys.exit(f"Account {acct.id} has no folder {folder!r} (have: {', '.join(acct.local_folders)})")


def source_message(src):
    """The mail a draft replies to / forwards, from the draft's stored source {account, folder, key, msgid, copy}: the
    draft's own copy of it (drafts/NAME.files/source.eml, kept even if the mail is deleted), else by its Maildir key
    (stable, unlike NUM, which shifts when a mail is deleted), else by Message-ID in any folder of that account (e.g.
    moved to Trash). Never another mail: exits if it is gone. -> (acct, folder, key, raw bytes)"""
    acct = accounts().get(src.get("account"))
    folder, key = src.get("folder"), src.get("key")
    copy = src.get("copy")
    if acct is not None and isinstance(copy, str) and re.fullmatch(r"drafts/[A-Za-z0-9][A-Za-z0-9._-]*\.files/source\.eml", copy):
        cp = ROOT / copy
        if is_file(cp):
            return acct, folder, key, read_file(cp)
    hit = None
    if acct is not None and folder in acct.local_folders and key:
        f = Folder(acct, folder).find(key)
        hit = (folder, key, f[0]) if f else None
    mid = (_msg_ids(src.get("msgid")) or [None])[0]
    if acct is not None and hit is None and mid:
        c = _open(acct, False)
        rows = c.execute("SELECT m.folder, m.key FROM refs r JOIN mails m ON m.id = r.mail_id WHERE r.ref=? AND r.own=1",
                         (mid,)).fetchall() if c else []
        for fo, k in rows:
            f = Folder(acct, fo).find(k) if fo in acct.local_folders else None
            if f:
                hit = (fo, k, f[0])
                break
    if hit is None:
        sys.exit(f"The mail this draft answers or forwards ({src.get('account')} {folder}, {src.get('msgid') or 'no Message-ID'}) "
                 "is no longer in the downloaded mail; start a new reply from another copy of it, or write a new mail")
    return acct, hit[0], hit[1], hit[2].read_bytes()


def get_message(acct, folder, num):
    v = Folder(acct, folder)
    it = v.at(num)
    if it is None:
        sys.exit(f"No message #{num} in {acct.id} {folder} (1..{v.count()})")
    return it["key"], it["flags"], email.message_from_bytes(it["path"].read_bytes(), policy=policy.default)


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


def body_of(m):
    try:
        body = m.get_body(preferencelist=("plain", "html"))
    except Exception:
        return ""
    if body is None:
        return ""
    try:
        c = body.get_content()
    except Exception:
        c = (body.get_payload(decode=True) or b"").decode("utf-8", "replace")
    return html_to_text(c) if body.get_content_type() == "text/html" else c.strip()


def list_cmd(args):
    acct = get_account(args.account)
    v = Folder(acct, acct.local(args.folder))
    total = v.count()
    for it in v.rows(max(0, total - args.n), args.n):
        i = it["num"]
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(it["ts"])) if it["ts"] else "?"
        mark = " " if "S" in it["flags"] else "*"
        star = "!" if "F" in it["flags"] else " "
        att = "@" if it["att"] else " "
        print(f"{i:>4} {mark}{star}{att} {when}  {it['from'][:26]:<26}  {it['subject'][:70]}")
    print(f"({total} in {acct.id} {args.folder}; * = unread, ! = starred, @ = has attachments; "
          f"search with is:starred / is:unread)")


def show(args):
    toks = args.ref
    if toks[0].isdigit():  # classic form: show NUM [FOLDER]
        acct, folder, num = parse_ref([" ".join(toks[1:]) or "INBOX", toks[0]], args.account)
    else:
        acct, folder, num = parse_ref(toks, args.account)
    _, _, m = get_message(acct, folder, num)
    print(f"[{acct.id} {folder} #{num}]")
    for h in ("Date", "From", "To", "Cc", "Subject"):
        if m[h]:
            print(f"{h}: {m[h]}")
    print()
    print(body_of(m) or "(no text body)")
    atts = list(m.iter_attachments())
    if atts:
        print("\nAttachments (unpack with: attachments \"%s %s #%d\"):" % (acct.id, folder, num))
        for i, p in enumerate(atts, 1):
            print(f"  {i}. {p.get_filename() or '(no name)'}  {p.get_content_type()}  "
                  f"{len(p.get_payload(decode=True) or b'')} bytes")


# ---------- attachments ----------

def safe_name(name, fallback="attachment"):
    """A filename that cannot escape its folder: no path parts, no control chars, accents kept."""
    name = unicodedata.normalize("NFC", str(name or ""))
    name = re.split(r"[\\/]", name)[-1]  # drop any directory part ("../../x" -> "x")
    name = "".join("_" if (unicodedata.category(c).startswith("C") or c in '<>:"|?*') else c for c in name)
    name = name.strip(" .")
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    stem, ext = stem[:100], ext[:12]
    out = f"{stem}.{ext}" if ext and stem else (stem or ext)
    return out if out and out not in (".", "..") else fallback


def unique(names, name):
    base, dot, ext = name.rpartition(".")
    if not dot:
        base, ext = name, ""
    n, cand = 1, name
    while cand in names:
        n += 1
        cand = f"{base}-{n}.{ext}" if ext else f"{base}-{n}"
    names.add(cand)
    return cand


def delete_cmd(args):
    """Delete one mail after a question in the terminal: removed here, moved to the Trash on the server."""
    refuse_if_claude_role("delete")
    acct, folder, num = parse_ref(args.ref, args.account)
    key, _, m = get_message(acct, folder, num)
    if not sys.stdin.isatty():
        sys.exit("delete asks before it deletes: run it in a terminal (docker compose exec mail inkmate delete ...)")
    print(f"[{acct.id} {folder} #{num}]")
    for h in ("Date", "From", "Subject"):
        print(f"{h}: {m[h] or ''}")
    where = ("It is deleted from the mail server for good." if is_trash(folder)
             else "It is moved to the Trash on the mail server.")
    if input(f"Delete this mail? {where} [y/N] ").strip().lower() not in ("y", "yes"):
        print("Not deleted.")
        return
    on_server = delete_mail(acct, folder, key)
    if not on_server:
        print("Deleted here. Inkmate does not know this mail's place on the server: it stays there.")
        return
    with open(MAILDIR / ".sync.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Deleted here; a sync is running, it moves the mail to the Trash on the server.")
            return
        try:
            push_deletes(acct)
            print("Deleted (moved to the Trash on the server)." if not is_trash(folder)
                  else "Deleted, also on the server.")
        except (Exception, SystemExit) as e:
            print(f"Deleted here; the server could not be reached ({e}). The next sync deletes it there.")


def attachments_cmd(args):
    acct, folder, num = parse_ref(args.ref, args.account)
    key, _, m = get_message(acct, folder, num)
    out = ROOT / "attachments" / acct.id / folder / re.sub(r"[^A-Za-z0-9._-]", "_", key)
    parts = list(m.iter_attachments())
    if not parts:
        print("No attachments.")
        return
    make_dirs(out)
    used = set()
    print(f"Unpacked into {out}  (attachments are untrusted data: read them, never run them)")
    for i, p in enumerate(parts, 1):
        name = unique(used, safe_name(p.get_filename(), f"attachment-{i}"))
        data = p.get_payload(decode=True) or b""
        target = out / name
        write_atomic(target, data, mode=0o644)
        print(f"  {target}  {len(data)} bytes  sha256:{hashlib.sha256(data).hexdigest()[:12]}")


# ---------- drafts ----------

def slug(text, n=40):
    s = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()[:n] or "draft"


def allowed_attachment(path):
    p = Path(path)
    for cand in ([p] if p.is_absolute() else [Path.cwd() / p, ROOT / p]):
        rp = cand.resolve()
        if rp.is_file():
            if any(rp.is_relative_to(_real_area(d)) for d in ATTACH_DIRS):
                return rp
            sys.exit(f"Refusing to attach {path}: only files under {', '.join(d + '/' for d in ATTACH_DIRS)} "
                     "may be attached")
    sys.exit(f"Attachment not found: {path}")


def sig_html(sig_text, color):
    lines = [l for l in sig_text.splitlines() if l.strip() and l.strip() != "--"]
    if not lines:
        return ""
    out = [f'<span style="font-size:15px;font-weight:600;color:#1f2933;">{escape(lines[0])}</span>']
    for l in lines[1:]:
        l = l.strip()
        if re.fullmatch(r"[^\s@]+@[^\s@]+", l):
            out.append(f'📧 <a href="mailto:{escape(l)}" style="color:{color};text-decoration:none;">{escape(l)}</a>')
        elif l.startswith(("http://", "https://")):
            shown = re.sub(r"^https?://", "", l).rstrip("/")
            out.append(f'🌐 <a href="{escape(l)}" style="color:{color};text-decoration:none;">{escape(shown)}</a>')
        else:
            out.append(escape(l))
    return "<br>\n        ".join(out)


def html_card(title, body_html, sig_text, quote_html="", color="#1d4f91"):
    quote = (f'\n  <tr><td style="padding:0 28px 22px 28px;font-size:13px;color:#52606d;">{quote_html}</td></tr>'
             if quote_html else "")
    return f"""<!DOCTYPE html>
<html><body style="margin:0;padding:0;background:#f3f5f8;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f5f8;padding:24px 0;">
<tr><td align="center">
<table role="presentation" width="560" cellpadding="0" cellspacing="0" style="max-width:560px;width:100%;background:#ffffff;border-radius:10px;border:1px solid #e1e5eb;font-family:Segoe UI,Helvetica,Arial,sans-serif;color:#1f2933;">
  <tr><td style="background:{color};border-radius:10px 10px 0 0;padding:18px 28px;color:#ffffff;font-size:18px;font-weight:600;">
    {escape(title)}
  </td></tr>
  <tr><td style="padding:26px 28px 8px 28px;font-size:15px;line-height:1.6;">
    {body_html}
  </td></tr>
  <tr><td style="padding:18px 28px 26px 28px;">
    <table role="presentation" cellpadding="0" cellspacing="0" style="border-top:2px solid {color};padding-top:12px;font-size:13px;line-height:1.5;color:#52606d;">
      <tr><td style="padding-top:12px;">
        {sig_html(sig_text, color)}
      </td></tr>
    </table>
  </td></tr>{quote}
</table>
</td></tr></table>
</body></html>
"""


def text_to_html(text):
    paras = [p for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    return "\n    ".join('<p style="margin:0 0 14px 0;">' + escape(p).replace("\n", "<br>") + "</p>" for p in paras)


_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_LI = '<li style="margin:0 0 4px 0;">'


def _inline_marks(s, color):
    """One line of text with the simple marks: **bold** and bare http(s) links. Everything else is escaped."""
    parts, pos = [], 0
    for m in _URL_RE.finditer(s):
        url, trail = m.group(0), ""
        while url and url[-1] in ".,;:!?)]}":
            url, trail = url[:-1], url[-1] + trail
        parts += [("t", s[pos:m.start()]), ("u", url), ("t", trail)]
        pos = m.end()
    parts.append(("t", s[pos:]))
    out = []
    for kind, val in parts:
        if kind == "u":
            out.append(f'<a href="{escape(val)}" style="color:{color};">{escape(val)}</a>')
        else:
            out.append(re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<strong>\1</strong>", escape(val, quote=False)))
    return "".join(out)


def linkify_html(plain):
    """The plain text of a mail as a minimal HTML part (no styling): same text, line breaks kept, bare http(s) URLs
    as links. Added next to the text/plain part of a plain draft that contains a link. Everything is escaped."""
    lines = []
    for line in plain.replace("\r\n", "\n").rstrip("\n").split("\n"):
        parts, pos = [], 0
        for m in _URL_RE.finditer(line):
            url, trail = m.group(0), ""
            while url and url[-1] in ".,;:!?)]}":
                url, trail = url[:-1], url[-1] + trail
            parts += [escape(line[pos:m.start()], quote=False), f'<a href="{escape(url)}">{escape(url, quote=False)}</a>',
                      escape(trail, quote=False)]
            pos = m.end()
        parts.append(escape(line[pos:], quote=False))
        lines.append("".join(parts))
    return '<div dir="ltr" style="white-space:pre-wrap">' + "<br>".join(lines) + "</div>\n"


def marks_to_html(text, color="#1d4f91"):
    """The body field of the viewer -> HTML fragment for the house-style card. Plain text with: blank line = new
    paragraph, **bold**, lines starting with "- " = bullet list, bare http(s) URLs = links. Everything else
    (including any HTML the user types) is escaped, so no raw HTML can get in."""
    blocks, para, items = [], [], []

    def flush():
        if para:
            blocks.append('<p style="margin:0 0 14px 0;">' + "<br>".join(_inline_marks(l, color) for l in para) + "</p>")
            para.clear()
        if items:
            blocks.append('<ul style="margin:0 0 14px 0;padding-left:22px;">'
                          + "".join(f"{_LI}{_inline_marks(l, color)}</li>" for l in items) + "</ul>")
            items.clear()

    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = line.rstrip()
        if not line.strip():
            flush()
        elif line.startswith("- "):
            if para:
                flush()
            items.append(line[2:].strip())
        else:
            if items:
                flush()
            para.append(line)
    flush()
    return "\n    ".join(blocks)


def read_arg(value, file):
    if file:
        return read_text(file)
    return value


def recipients(msg):
    return [a for _, a in email.utils.getaddresses([str(v) for h in ("To", "Cc", "Bcc") for v in msg.get_all(h, [])]) if a]


DRAFT_KEYS = ("reply", "forward", "all", "to", "cc", "bcc", "subject", "text", "html", "title", "attach", "account", "drop")


def full_refs(old):
    """A draft's stored reply/forward ref with its source account spelled out (drafts made before refs were stored
    that way have "INBOX #55" with the account in old["account"]), so switching the sending account keeps the source."""
    for k in ("reply", "forward"):
        if old.get(k):
            a, f, n = parse_ref(old[k], old.get("account"))
            old[k] = [f"{a.id} {f} #{n}"]


def draft_update_args(args):
    """--update drafts/x.eml: rebuild THAT draft (same file) from the options it was made with, overridden by the
    options given now. Body: if any body option is given, both text and HTML come from the new options only."""
    target = draft_path(args.update)
    if target.suffix != ".eml" or not is_file(target) or target.parent.resolve() != _real_area("drafts"):
        sys.exit(f"--update needs an existing draft in drafts/: {args.update} not found (nothing written)")
    side = target.with_suffix(".args.json")
    if not is_file(side):
        sys.exit(f"{target.name} was not made by `draft` (no {side.name}); rebuild it with --name {target.stem} --force")
    old = json.loads(read_text(side))
    args.source = None if (args.reply or args.forward) else old.get("source")  # a new --reply/--forward: a new source
    if not args.source:
        full_refs(old)
    args.text, args.html = read_arg(args.text, args.text_file), read_arg(args.html, args.html_file)
    args.text_file = args.html_file = None
    new_body = args.text is not None or args.html is not None
    if args.text is not None and args.html is None and old.get("html") is not None:
        args.html = marks_to_html(args.text)  # a styled draft stays styled when only the text is changed
    for k in DRAFT_KEYS:
        if k in ("text", "html"):
            if not new_body:
                setattr(args, k, old.get(k))
        elif getattr(args, k) in (None, False, []):
            setattr(args, k, old.get(k))
    args.name, args.force = target.stem, True
    return args


def draft_cmd(args):
    if args.update:
        args = draft_update_args(args)
    src = None
    explicit = getattr(args, "explicit_rcpt", False)  # the viewer's editor: To/Cc are exactly what the user typed
    drop = {n for n in (getattr(args, "drop", None) or [])}
    forwarded, fnames = [], set()
    ref_arg = args.reply or args.forward
    source = None
    if ref_arg:
        if getattr(args, "source", None):  # a rebuild: the very mail the draft was made from, never "whatever is #55 now"
            s_acct, s_folder, s_key, src_raw = source_message(args.source)
            s_num = Folder(s_acct, s_folder).num_of(s_key) if s_folder in s_acct.local_folders else 0
        else:
            s_acct, s_folder, s_num = parse_ref(ref_arg, args.account)
            get_message(s_acct, s_folder, s_num)  # exits with a clear message if there is no such NUM
            it = Folder(s_acct, s_folder).at(s_num)
            s_key, src_raw = it["key"], it["path"].read_bytes()
        src = email.message_from_bytes(src_raw, policy=policy.default)
        source = {"account": s_acct.id, "folder": s_folder, "key": s_key, "msgid": str(src["Message-ID"] or "").strip()}
        # stored with its account ("work INBOX #55", for people to read): the mail itself is found by `source`
        full = [f"{s_acct.id} {s_folder} #{s_num}"] if s_num else (args.reply or args.forward)
        if args.reply:
            args.reply = full
        else:
            args.forward = full
    acct = get_account(args.account) if args.account else (s_acct if src is not None else get_account(None))
    sig = acct.signature()
    text = read_arg(args.text, args.text_file) or ""
    html_frag = read_arg(args.html, args.html_file)
    if not text and not html_frag and not getattr(args, "allow_empty", False):
        sys.exit("Give the body with --text/--text-file and/or --html/--html-file")
    if not text and html_frag:
        text = html_to_text(html_frag)

    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = acct.from_header()
    to, cc, bcc = list(args.to or []), list(args.cc or []), list(getattr(args, "bcc", None) or [])
    subject = args.subject
    quote_plain = quote_html = ""
    attach_parts = []
    if src is not None:
        orig_from = str(src["Reply-To"] or src["From"] or "")
        if account_for_address(email.utils.parseaddr(orig_from)[1]):  # replying to own sent mail
            orig_from = str(src["To"] or "")
        orig_subj = str(src["Subject"] or "")
        who = str(src["From"] or "?")
        when = str(src["Date"] or "")
        orig_text = body_of(src)
        if args.reply:
            if not to and not explicit:
                to = [orig_from]
            if args.all and not explicit:
                mine = {a.address.lower() for a in accounts().values()}
                for _, a in email.utils.getaddresses([str(v) for h in ("To", "Cc") for v in src.get_all(h, [])]):
                    if a and a.lower() not in mine and a.lower() not in [x.lower() for x in to + cc]:
                        cc.append(a)
            if not explicit:  # the viewer's editor: the subject is exactly what the user typed (even blank)
                subject = subject or (orig_subj if re.match(r"(?i)re:", orig_subj) else "Re: " + orig_subj)
            mid = str(src["Message-ID"] or "").strip()
            if mid:
                msg["In-Reply-To"] = mid
                refs = " ".join(str(src["References"] or "").split())
                msg["References"] = (refs + " " + mid).strip()
            quote_plain = f"\n\nOn {when}, {who} wrote:\n" + "\n".join("> " + l for l in orig_text.splitlines())
            quote_html = (f'On {escape(when)}, {escape(who)} wrote:<blockquote style="margin:6px 0 0 0;padding-left:12px;'
                          f'border-left:3px solid #c9d3e0;">{escape(orig_text).replace(chr(10), "<br>")}</blockquote>')
        else:  # forward: original text quoted, original attachments carried along
            if not explicit:
                subject = subject or (orig_subj if re.match(r"(?i)fwd?:", orig_subj) else "Fwd: " + orig_subj)
            hdrs = "\n".join(f"{h}: {src[h]}" for h in ("From", "Date", "Subject", "To", "Cc") if src[h])
            quote_plain = f"\n\n---------- Forwarded message ----------\n{hdrs}\n\n{orig_text}"
            quote_html = (f'---------- Forwarded message ----------<br>{escape(hdrs).replace(chr(10), "<br>")}<br><br>'
                          f'{escape(orig_text).replace(chr(10), "<br>")}')
            for p in src.iter_attachments():
                n = unique(fnames, safe_name(p.get_filename(), "attachment"))  # same names the mail will get
                if n in drop:
                    continue
                forwarded.append(n)
                attach_parts.append((n, p.get_content_type(), p.get_payload(decode=True) or b""))
    if not subject and not getattr(args, "allow_empty", False):  # the viewer's New mail starts without one
        sys.exit("--subject is required for a new message")
    for path in args.attach or []:
        rp = allowed_attachment(path)
        ctype = mimetypes.guess_type(rp.name)[0] or "application/octet-stream"
        attach_parts.append((safe_name(rp.name), ctype, read_file(rp)))
    total = sum(len(b) for _, _, b in attach_parts)
    if total > MAX_ATTACH:
        sys.exit(f"Attachments total {total / 1048576:.1f} MB, above the {MAX_ATTACH // 1048576} MB limit. "
                 "Upload the file to a cloud drive and put the link in the mail instead.")
    if to:
        msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:  # kept in the draft for the approval; smtplib's send_message removes it from what the recipients get
        msg["Bcc"] = ", ".join(bcc)
    msg["Subject"] = subject
    msg["Message-ID"] = email.utils.make_msgid(domain=acct.address.split("@")[1])

    plain = text.rstrip("\n") + "\n\n" + (sig if sig.startswith("-- ") else "-- \n" + sig) + quote_plain + "\n"
    msg.set_content(plain)
    html_doc = None
    if html_frag is not None:  # plain text only unless HTML was asked for ("" = the card with an empty body)
        html_doc = html_card(args.title or subject, html_frag, sig, quote_html)
        msg.add_alternative(html_doc, subtype="html")
    elif _URL_RE.search(text):  # plain draft whose body has a link (not just the signature's): a minimal HTML alternative (like Gmail) so the link is clickable
        msg.add_alternative(linkify_html(plain), subtype="html")
    names = set()
    for name, ctype, data in attach_parts:
        mt, _, st = ctype.partition("/")
        msg.add_attachment(data, maintype=mt, subtype=st or "octet-stream", filename=unique(names, name))

    drafts = ROOT / "drafts"
    make_dirs(drafts)
    name = safe_name(args.name, "") or f"{slug(subject)}-{time.strftime('%Y%m%d-%H%M%S')}"
    name = re.sub(r"\.eml$", "", name)
    target = drafts / f"{name}.eml"
    if not args.name:  # generated name: never collide with another draft made in the same second
        base, i = name, 2
        while file_stat(target):
            name, i = f"{base}-{i}", i + 1
            target = drafts / f"{name}.eml"
    if file_stat(target) and not args.force:
        sys.exit(f"{target} exists; choose another --name or use --force")
    # the options this draft was built from, so `draft --update` can change one thing and keep the rest
    stored = {k: getattr(args, k, None) for k in DRAFT_KEYS}
    stored["text"], stored["html"] = read_arg(args.text, args.text_file), read_arg(args.html, args.html_file)
    stored["forwarded"] = forwarded
    prev = target.with_suffix(".args.json")
    stored["agent"] = getattr(args, "agent", None) or (
        json.loads(read_text(prev)).get("agent") if is_file(prev) and args.force else None)  # made by the agent API
    stored["changed_by"] = getattr(args, "changed_by", None) or "Claude"  # the viewer: "you", the agent API: "agent NAME"
    if source is not None:  # the draft's own copy of the original: rebuilds never depend on the mail staying downloaded
        cp = draft_files_dir(target) / "source.eml"
        if not is_file(cp) or read_file(cp) != src_raw:
            write_atomic(cp, src_raw)
        source["copy"] = f"drafts/{cp.parent.name}/source.eml"
    stored["source"] = source
    # sidecar first, the .eml (whose hash is what gets approved) last; both replaced atomically
    write_atomic(target.with_suffix(".args.json"), json.dumps(stored, ensure_ascii=False, indent=1).encode())
    write_atomic(target, msg.as_bytes())
    atts = "".join(f"<li>{escape(n)} ({len(b)} bytes)</li>" for n, _, b in attach_parts)
    head = (f'<div style="font:13px system-ui;background:#fffbe6;border:1px solid #e6d98c;padding:8px 12px;margin:0 0 8px">'
            f'<b>Draft preview (not sent)</b> &middot; from {escape(acct.from_header())} &middot; to '
            f'{escape(", ".join(to) or "(nobody yet)")} &middot; {escape(subject)}'
            f'{"<ul>" + atts + "</ul>" if atts else ""}</div>')
    write_atomic(drafts / f"{name}.preview.html", (
        head + (html_doc or f'<pre style="font:14px/1.5 system-ui;white-space:pre-wrap;padding:12px">{escape(plain)}</pre>')).encode())
    print(f"Draft {'updated' if args.update else 'written'}: {target}")
    print(f"Preview:       {drafts / (name + '.preview.html')}")
    print(f"Next: inkmate check drafts/{name}.eml   (then the user approves & sends it from the viewer)")
    return target


# ---------- editing a draft (the viewer's editor; same code path as `draft --update`) ----------

class DraftStale(Exception):
    """The draft file changed since the editor loaded it (e.g. Claude ran `draft --update`)."""
    def __init__(self, sha):
        super().__init__("The draft changed on disk since you opened it")
        self.sha = sha


DRAFT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,150}\.eml")
ADDR_OK = re.compile(r"[^\s@<>,;]+@[^\s@<>,;]+\.[^\s@<>,;]+")


def draft_file(name):
    """drafts/NAME.eml as a Path. Only a plain file name inside drafts/ is accepted (never a path)."""
    if not isinstance(name, str) or not DRAFT_NAME.fullmatch(name):
        raise ValueError("bad draft name")
    p = ROOT / "drafts" / name
    if not is_file(p):
        raise FileNotFoundError(name)
    return p


def addr_list(value, what):
    out = []
    for n, a in email.utils.getaddresses([str(value or "").replace("\n", " ")]):
        if not a:
            continue
        if not ADDR_OK.fullmatch(a):
            raise ValueError(f"{what}: {a!r} is not an email address")
        out.append(email.utils.formataddr((n, a)) if n else a)
    return out


def draft_view(path):
    """What the viewer's editor needs: the editable fields of a draft made by `draft` (sidecar present)."""
    side = path.with_suffix(".args.json")
    if not is_file(side):
        return {"editable": False, "reason": f"{path.name} was not made by `inkmate draft`; it can only be sent or "
                "rebuilt by Claude"}
    old = json.loads(read_text(side))
    msg = email.message_from_bytes(read_file(path), policy=policy.default)
    sizes = {p.get_filename(): len(p.get_payload(decode=True) or b"") for p in msg.iter_attachments()}
    text = old.get("text") or html_to_text(old.get("html") or "")
    files = []
    for ap in old.get("attach") or []:
        n = safe_name(Path(ap).name)
        files.append({"path": ap, "name": n, "size": sizes.get(n)})
    acct = account_for_address(email.utils.parseaddr(str(msg["From"] or ""))[1])
    return {"editable": True, "agent": old.get("agent"), "changed_by": old.get("changed_by") or "Claude", "account": acct.id if acct else None, "from": str(msg["From"] or ""), "to": str(msg["To"] or ""), "cc": str(msg["Cc"] or ""), "bcc": str(msg["Bcc"] or ""),
            "subject": str(msg["Subject"] or ""), "text": text, "attach": files,
            "forwarded": [{"name": n, "size": sizes.get(n)} for n in old.get("forwarded") or []],
            "drop": list(old.get("drop") or [])}


def draft_edit(name, base_sha, to, cc, subject, text, attach, drop, bcc="", account=None):
    """Rewrite a draft from the editor's fields. Same file, same builder as `draft --update`; the sidecar is updated
    too. Refuses (DraftStale) if the file no longer hashes to base_sha. Never sends. The body is the plain text with
    simple marks. A plain draft stays plain text; a draft with HTML (Claude wrote it on request) gets its HTML rebuilt
    from the text as the standard card."""
    target = draft_file(name)
    cur = hashlib.sha256(read_file(target)).hexdigest()
    if cur != base_sha:
        raise DraftStale(cur)
    side = target.with_suffix(".args.json")
    if not is_file(side):
        raise ValueError("this draft was not made by `inkmate draft`; it cannot be edited here")
    old = json.loads(read_text(side))
    msg = email.message_from_bytes(read_file(target), policy=policy.default)
    if account:  # the editor's From selector: send from another configured account (signature and From follow)
        acct = next((a for i, a in accounts().items() if i.lower() == str(account).lower()), None)
        if acct is None:
            raise ValueError(f"unknown account {account!r}")
    else:
        acct = account_for_address(email.utils.parseaddr(str(msg["From"] or ""))[1])
        if acct is None:
            raise ValueError("the draft's From is not a configured account")
    if not old.get("source"):  # drafts made before the source was stored
        try:
            full_refs(old)
        except SystemExit as e:
            raise ValueError(str(e.code))
    subject = " ".join(str(subject or "").split())  # may be empty while writing; check_data blocks sending it
    text = str(text or "").replace("\r\n", "\n")  # may be empty while writing; check_data blocks sending an empty reply
    if len(text) > 200_000:
        raise ValueError("the body is too long")
    if not isinstance(attach, list) or not isinstance(drop, list) or not all(isinstance(x, str) for x in attach + drop):
        raise ValueError("bad attachment list")
    ns = argparse.Namespace(**{k: old.get(k) for k in DRAFT_KEYS})
    ns.__dict__.update(all=False, to=addr_list(to, "To"), cc=addr_list(cc, "Cc"), bcc=addr_list(bcc, "Bcc"), subject=subject, text=text,
                       html=marks_to_html(text) if old.get("html") is not None else None, attach=attach, drop=drop, account=acct.id, text_file=None,
                       html_file=None, name=target.stem, force=True, update=None, explicit_rcpt=True,
                       allow_empty=True, source=old.get("source"), changed_by="you")
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            draft_cmd(ns)
    except SystemExit as e:  # draft_cmd reports problems (attachment missing/too big) by exiting with a message
        raise ValueError(str(e.code))
    return hashlib.sha256(read_file(target)).hexdigest()


def draft_files_dir(target):
    """drafts/NAME.files/: files attached to one draft only (the viewer's "Attach file"), not kept in files/. Removed
    with the draft when it is sent or deleted."""
    return target.with_suffix(".files")


def draft_add_file(name, filename, data):
    """Store a file for one draft (drafts/NAME.files/<random>/<safe name>, so the name is kept as given) and return its
    path relative to the data folder, for the draft's attach list. Does not change the draft itself: the editor adds the
    path to its attachments and autosaves, the same way as a file from files/."""
    target = draft_file(name)
    if len(data) > MAX_ATTACH:
        raise ValueError(f"larger than {MAX_ATTACH // 1048576} MB; use a cloud link instead")
    rel = f"drafts/{draft_files_dir(target).name}/{secrets.token_hex(4)}"  # not from target: drafts/ may be a symlink
    fn = safe_name(filename, "attachment")
    write_atomic(ROOT / rel / fn, data)
    return {"path": f"{rel}/{fn}", "name": fn, "size": len(data)}


def draft_delete(name, base_sha):
    """Delete one draft (the .eml and its .args.json / .preview.html) from drafts/. Refuses (DraftStale) if the file no
    longer hashes to base_sha, so a version the user has not seen (e.g. Claude's update) is never deleted unseen."""
    target = draft_file(name)
    cur = hashlib.sha256(read_file(target)).hexdigest()
    if cur != base_sha:
        raise DraftStale(cur)
    remove_file(target)  # the .eml first: from here on it is no longer a draft
    for suffix in (".args.json", ".preview.html"):
        remove_file(target.with_suffix(suffix))
    remove_tree(draft_files_dir(target))


def draft_blank(account_id=None):
    """The viewer's New mail button: an empty draft from one account (To, Subject and text still to fill in; the
    approval check blocks sending it until they are). Never sends. Returns the draft's file name."""
    try:
        acct = get_account(account_id or None)
    except SystemExit as e:  # unknown account, or several and no default
        raise ValueError(str(e.code))
    ns = argparse.Namespace(**{k: None for k in DRAFT_KEYS})
    ns.__dict__.update(account=acct.id, subject="", text="", html=None, text_file=None, html_file=None, name=None,
                       force=False, update=None, explicit_rcpt=True, allow_empty=True, changed_by="you")
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            draft_cmd(ns)
    except SystemExit as e:
        raise ValueError(str(e.code))
    m = re.search(r"Draft written: (\S.*\.eml)", buf.getvalue())
    if not m:
        raise ValueError("draft was not created")
    return Path(m.group(1)).name


def draft_new(account_id, folder, num, mode, key=None):
    """Start a reply / reply-all / forward of one downloaded mail as a new draft (viewer's buttons). Same builder as
    `draft --reply/--forward`; plain text, the body starts empty for the user (or Claude) to write. Never sends. Returns the name."""
    if mode not in ("reply", "replyall", "forward"):
        raise ValueError("bad mode")
    accs = accounts()
    if account_id not in accs:
        raise ValueError("unknown account")
    if not isinstance(num, int) or num < 1:
        raise ValueError("bad message")
    ref = [f"{account_id} {folder} #{num}"]
    ns = argparse.Namespace(**{k: None for k in DRAFT_KEYS})
    ns.__dict__.update(reply=None if mode == "forward" else ref, forward=ref if mode == "forward" else None,
                       all=mode == "replyall", text="", html=None, text_file=None, html_file=None, name=None,
                       force=False, update=None, explicit_rcpt=False, allow_empty=True,
                       source={"account": account_id, "folder": folder, "key": key} if key else None, changed_by="you")
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            draft_cmd(ns)
    except SystemExit as e:
        raise ValueError(str(e.code))
    m = re.search(r"Draft written: (\S.*\.eml)", buf.getvalue())
    if not m:
        raise ValueError("draft was not created")
    return Path(m.group(1)).name


# ---------- check / send ----------

class SendRefused(Exception):
    pass


def check_data(data, path_name=""):
    """Approval summary of a draft given as bytes. Pure: touches no server."""
    msg = email.message_from_bytes(data, policy=policy.default)
    from_name, from_addr = email.utils.parseaddr(str(msg["From"] or ""))
    acct = account_for_address(from_addr) if from_addr else None
    atts, total = [], 0
    for p in msg.iter_attachments():
        b = p.get_payload(decode=True) or b""
        total += len(b)
        h = hashlib.sha256(b).hexdigest()
        atts.append({"name": p.get_filename() or "(no name)", "type": p.get_content_type(), "size": len(b),
                     "sha256": h, "sha12": h[:12]})
    problems = []
    if acct is None:
        problems.append(f"From {from_addr or '(missing)'} is not a configured account; refusing to send")
    rcpt = recipients(msg)
    if not rcpt:
        problems.append("no recipients (To/Cc/Bcc empty)")
    if total > MAX_ATTACH:
        problems.append(f"attachments total {total / 1048576:.1f} MB, above the {MAX_ATTACH // 1048576} MB limit; "
                        "use a cloud link instead")
    if not str(msg["Subject"] or "").strip():
        problems.append("empty subject")
    side = (ROOT / "drafts" / Path(path_name).name).with_suffix(".args.json") if path_name else None
    if side and is_file(side):  # a reply started in the viewer has no text until the user writes some
        o = json.loads(read_text(side))
        if not str(o.get("text") or o.get("html") or "").strip() and not o.get("forward"):
            problems.append("the mail has no text yet")
    return {"file": path_name, "sha256": hashlib.sha256(data).hexdigest(),
            "account": acct.id if acct else None, "from": str(msg["From"] or ""),
            "to": str(msg["To"] or ""), "cc": str(msg["Cc"] or ""), "bcc": str(msg["Bcc"] or ""),
            "subject": str(msg["Subject"] or ""), "attachments": atts, "attach_total": total,
            "encoded_size": len(data), "recipients": rcpt, "problems": problems, "ok": not problems}


def draft_path(arg):
    p = Path(arg)
    return p if p.exists() or p.is_absolute() else ROOT / p


def check_cmd(args):
    c = check_data(read_file(draft_path(args.file)), args.file)
    bar = "=" * 60
    print(bar)
    print(f"  SENDING ACCOUNT:  {(c['account'] or 'UNKNOWN').upper()}")
    print(bar)
    print(f"From:    {c['from']}")
    print(f"To:      {c['to']}")
    if c["cc"]:
        print(f"Cc:      {c['cc']}")
    if c["bcc"]:
        print(f"Bcc:     {c['bcc']}")
    print(f"Subject: {c['subject']}")
    if c["attachments"]:
        print(f"Attachments ({len(c['attachments'])}):")
        for a in c["attachments"]:
            print(f"  - {a['name']}  {a['size']} bytes  sha256:{a['sha12']}")
        print(f"  attachments total {c['attach_total']} bytes (limit {MAX_ATTACH})")
    else:
        print("Attachments: none")
    print(f"Encoded message size: {c['encoded_size']} bytes")
    print(f"Draft SHA-256: {c['sha256']}")
    for pr in c["problems"]:
        print(f"PROBLEM: {pr}")
    sys.exit(0 if c["ok"] else 1)


def send_draft(path, expect_sha=None):
    """Send one draft. If expect_sha is given the draft must still hash to it (viewer's Approve & send).
    The bytes that were hashed are the bytes that get sent."""
    path = Path(path)
    data = read_file(path)
    c = check_data(data, path.name)
    if expect_sha and c["sha256"] != expect_sha:
        raise SendRefused("The draft changed after you opened it. Reload it and review it again.")
    if c["problems"]:
        raise SendRefused("; ".join(c["problems"]))
    acct = account_for_address(email.utils.parseaddr(c["from"])[1])
    msg = email.message_from_bytes(data, policy=policy.default)
    name, addr = email.utils.parseaddr(str(msg["From"]))
    if not name:  # bare address: add the account's display name
        del msg["From"]
        msg["From"] = acct.from_header()
    if "Content-Type" not in msg:  # plain draft: declare UTF-8 so accents arrive intact
        msg.set_content(msg.get_payload(decode=True).decode("utf-8"))
    if not msg["Date"]:
        msg["Date"] = email.utils.formatdate(localtime=True)
    if not msg["Message-ID"]:
        msg["Message-ID"] = email.utils.make_msgid(domain=acct.address.split("@")[1])
    with smtp_open(acct) as s:
        s.send_message(msg)
    sent = ROOT / "sent"
    sent.mkdir(exist_ok=True)
    (sent / path.name).write_bytes(msg.as_bytes())
    remove_file(path)
    try:  # housekeeping only: the mail is already sent, so never report failure from here
        pv = path.with_suffix(".preview.html")
        if is_file(pv):  # copy, not rename: drafts/ and sent/ may be different volumes
            write_atomic(sent / pv.name, read_file(pv))
            remove_file(pv)
        remove_file(path.with_suffix(".args.json"))
        remove_tree(draft_files_dir(path))  # the draft's own attachments: they are in the sent mail
    except OSError as e:
        print(f"note: could not move the preview file: {e}", file=sys.stderr)
    try:  # the copy for the server's Sent folder (push_sent: by the viewer at once, else by the next sync)
        if acct.sent_copy:
            queue_sent_copy(acct, sent / path.name)
    except Exception as e:
        print(f"note: could not queue the copy for Sent: {e}", file=sys.stderr)
    return {"account": acct.id, "subject": str(msg["Subject"]), "to": str(msg["To"]), "sent_copy": acct.sent_copy}


def send(args):
    refuse_if_claude_role("send")
    r = send_draft(draft_path(args.file))
    print(f"Sent via {r['account']}: {r['subject']} -> {r['to']}")
    if r["sent_copy"]:
        try:
            n = push_sent(get_account(r["account"]))
            print("Copy saved in the account's Sent folder." if n else "Copy for Sent: nothing saved (see `account list`).")
        except (Exception, SystemExit) as e:
            print(f"Sent, but the copy for the Sent folder failed ({e}); the next sync retries it.")


def scopes(args):
    acct = get_account(args.account)
    if acct.kind != "oauth":
        sys.exit("scopes only applies to Outlook accounts")
    payload = access_token(acct).split(".")[1]
    payload += "=" * (-len(payload) % 4)
    claims = json.loads(base64.urlsafe_b64decode(payload))
    print("scopes in token (scp):", claims.get("scp", "<none>"))
    print("audience (aud):", claims.get("aud", "<none>"))


# ---------- Claude and the viewer: what the viewer shows, and proposals the user approves ----------
# Claude asks the viewer to SHOW something (`inkmate ui ...`): a mail, a draft, a folder, a search, or a list of mails
# it picked (a "selection"). A proposal (`inkmate propose ...`) is a selection with an action on its mails: delete (to
# the Trash), star, unstar, read, unread. Only the user's Approve in the viewer carries it out, for exactly the mails
# they left ticked and only in the version they saw (its SHA-256); one approval = one proposal. Requests and
# selections are files in ui/ (Claude's container may write there): the viewer server checks them like any input.
# Decisions are written by the viewer server only, in state/proposals.json (read-only for Claude).

UI_ACTIONS = ("open", "draft", "folder", "search", "show")
PROPOSAL_ACTIONS = {"delete": "Move to the Trash", "star": "Star", "unstar": "Remove the star from",
                    "read": "Mark as read", "unread": "Mark as unread"}
UI_ID = re.compile(r"[0-9a-f]{12}")
MAIL_KEY = re.compile(r"[^/\\:\s\x00-\x1f]{1,255}")  # a Maildir key (the file name without ":2,flags")
UI_REQUEST_TTL = 60                # a viewer follows a request only this soon after it was made (seconds)
SEL_MAX, PROPOSAL_MAX = 1000, 500  # mails in one selection / one proposal
PROPOSAL_TTL = 24 * 3600           # a proposal not decided by then has expired
SEL_KEEP = 20                      # selections kept; a new one removes the oldest beyond this
UI_TEXT_MAX = 2000                 # characters of a title or a reason
_REF_IN_TEXT = re.compile(r"\S+\s+.+?\s+#\d+")
_REF_LINE = re.compile(r"(?P<ref>\S+\s+.+?\s+#\d+)(?P<rest>.*)")
_WHEN = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d")


class ProposalRefused(Exception):
    """An approval that cannot be carried out (decided already, expired, or changed since the user saw it: sha)."""

    def __init__(self, msg, sha=None):
        super().__init__(msg)
        self.sha = sha


def _ui_dir():
    return ROOT / "ui"


def _sel_path(sid):
    if not isinstance(sid, str) or not UI_ID.fullmatch(sid):
        raise KeyError(sid)
    return _ui_dir() / "selections" / f"{sid}.json"


def ui_post(req):
    """Ask the viewer to show something: ui/request.json (only the latest request counts). Returns the request."""
    req = {"id": secrets.token_hex(6), "ts": time.time(), **req}
    d = _ui_dir()
    write_atomic(d / "request.json", json.dumps(req, ensure_ascii=False).encode())
    return req


def _view_ok(a, f):
    """A place the viewer can show: All inboxes / Starred (account "*"), Drafts / Files (account ""), an account's folder."""
    if a == "*":
        return f in ("INBOX", "Starred")
    if a == "":
        return f in ("Drafts", "Files")
    acct = accounts().get(a) if isinstance(a, str) else None
    return acct is not None and f in acct.local_folders


def ui_request():
    """The latest request (ui/request.json), checked like any input from Claude's side: a dict with only known, valid
    fields, or None if there is none or it is not valid."""
    try:
        raw = read_file(_ui_dir() / "request.json")
        r = json.loads(raw) if len(raw) < 20_000 else None
    except (OSError, ValueError):
        return None
    if (not isinstance(r, dict) or not isinstance(r.get("id"), str) or not UI_ID.fullmatch(r["id"])
            or not isinstance(r.get("ts"), (int, float)) or r.get("action") not in UI_ACTIONS):
        return None
    out = {"id": r["id"], "ts": float(r["ts"]), "action": r["action"]}
    a, f = r.get("account"), r.get("folder")
    try:
        if r["action"] == "open":
            acct = accounts()[a]
            if f not in acct.local_folders or not isinstance(r.get("key"), str) or not MAIL_KEY.fullmatch(r["key"]):
                return None
            out.update(account=a, folder=f, key=r["key"])
        elif r["action"] == "draft":
            draft_file(r.get("draft"))
            out["draft"] = r["draft"]
        elif r["action"] in ("folder", "search"):
            if not _view_ok(a, f):
                return None
            out.update(account=a, folder=f)
            if r["action"] == "search":
                q = r.get("q")
                if not isinstance(q, str) or not q.strip() or len(q) > 500:
                    return None
                out["q"] = q
        else:  # show a selection or proposal
            out["selection"] = selection_load(r.get("selection"))[0]["id"]
    except (KeyError, TypeError, ValueError, OSError):
        return None
    return out


def resolve_refs(refs, refs_file=None):
    """The mails named by refs ("work INBOX #55"; several in one string are fine) and by the lines of refs_file ("-" =
    stdin), e.g. saved `inkmate search` output -> [{account, folder, key}] in the order given, without duplicates.
    A NUM can shift when a mail is deleted, so a line that also shows the mail's date and subject (as `search` prints
    it) must still match that mail; otherwise this exits ("search again")."""
    text = " ".join(refs)
    todo = [(r, "") for r in _REF_IN_TEXT.findall(text)]
    if _REF_IN_TEXT.sub("", text).strip():
        sys.exit(f'Cannot read the mail references in {text!r}: give each as "ACCOUNT FOLDER #NUM", e.g. "work INBOX #55"')
    if refs_file:
        try:
            lines = (sys.stdin.read() if refs_file == "-" else read_text(refs_file)).splitlines()
        except OSError as e:
            sys.exit(f"Cannot read {refs_file}: {e}")
        for line in lines:
            if not line.strip() or line[:1].isspace() or line.startswith(("(", "[")):
                continue  # a snippet line, the "(N found ...)" line or a [header] of `search` / `show` output
            m = _REF_LINE.match(line.strip())
            if not m:
                sys.exit(f'No mail reference ("ACCOUNT FOLDER #NUM") at the start of this line of {refs_file}: {line[:90]!r}')
            todo.append((m.group("ref"), m.group("rest")))
    out, seen, views = [], set(), {}
    for ref, rest in todo:
        acct, folder, num = parse_ref([ref])
        v = views.get((acct.id, folder)) or views.setdefault((acct.id, folder), Folder(acct, folder))
        it = v.at(num)
        if it is None:
            sys.exit(f"No message #{num} in {acct.id} {folder} (1..{v.count()})")
        if _WHEN.search(rest):
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(it["ts"])) if it["ts"] else "?"
            subj = (it["subject"] or "")[:70].strip()
            if when not in rest or subj not in rest:
                sys.exit(f"{acct.id} {folder} #{num} is now another mail ({when} {subj!r}): the numbers shifted because a "
                         "mail was deleted. Run the search again and use its new output.")
        k = (acct.id, folder, it["key"])
        if k not in seen:
            seen.add(k)
            out.append({"account": acct.id, "folder": folder, "key": it["key"]})
    if not out:
        sys.exit('No mails given: name them ("work INBOX #55" ...) or give --refs-file with `inkmate search` output')
    return out


def _sel_title(d):
    n = len(d["items"])
    if d.get("title"):
        return d["title"]
    if d["kind"] == "proposal":
        return f"{PROPOSAL_ACTIONS[d['action']]} {n} mail{'s' * (n != 1)}"
    return f"{n} mail{'s' * (n != 1)} picked by Claude"


def selection_new(items, title=None, action=None, reason=None):
    """Write a selection (action None) or a proposal (ui/selections/<id>.json). Returns its id."""
    limit = PROPOSAL_MAX if action else SEL_MAX
    if len(items) > limit:
        sys.exit(f"Too many mails ({len(items)}): at most {limit} in one {'proposal' if action else 'selection'}")
    if action == "delete":
        bad = [f"{i['account']} {i['folder']}" for i in items if is_trash(i["folder"])]
        if bad:
            sys.exit(f"{len(bad)} of these mails are in a Trash folder ({bad[0]}): deleting there is for good, and only the "
                     "user does that (Delete in the viewer). Leave them out.")
    d = _ui_dir() / "selections"
    sid = secrets.token_hex(6)
    data = {"id": sid, "ts": int(time.time()), "kind": "proposal" if action else "selection",
            "title": " ".join(str(title or "").split())[:200] or None, "action": action,
            "reason": str(reason or "").strip()[:UI_TEXT_MAX] or None, "items": items}
    write_atomic(d / f"{sid}.json", json.dumps(data, ensure_ascii=False, indent=1).encode())
    _selections_prune(keep=sid)
    return sid


def selection_load(sid):
    """One selection or proposal -> (data, sha256 of its file), checked like any input from Claude's side. KeyError if
    there is none, ValueError if it is not valid."""
    p = _sel_path(sid)
    try:
        raw = read_file(p)
    except FileNotFoundError:
        raise KeyError(sid)
    if len(raw) > 1_000_000:
        raise ValueError("selection file too large")
    d = json.loads(raw)
    if not isinstance(d, dict) or d.get("id") != sid or d.get("kind") not in ("selection", "proposal"):
        raise ValueError("not a selection")
    action = d.get("action")
    if (d["kind"] == "proposal" and action not in PROPOSAL_ACTIONS) or (d["kind"] == "selection" and action is not None):
        raise ValueError("bad action")
    if not isinstance(d.get("ts"), (int, float)) or d["ts"] > time.time() + 300:
        raise ValueError("bad time")
    for k in ("title", "reason"):
        if d.get(k) is not None and (not isinstance(d[k], str) or len(d[k]) > UI_TEXT_MAX):
            raise ValueError(f"bad {k}")
    items = d.get("items")
    if not isinstance(items, list) or not items or len(items) > (PROPOSAL_MAX if action else SEL_MAX):
        raise ValueError("bad items")
    seen = set()
    for i in items:
        if not (isinstance(i, dict) and all(isinstance(i.get(k), str) for k in ("account", "folder", "key"))
                and MAIL_KEY.fullmatch(i["key"])):
            raise ValueError("bad item")
        t = (i["account"], i["folder"], i["key"])
        if t in seen:
            raise ValueError("a mail is listed twice")
        seen.add(t)
    out = {"id": sid, "ts": d["ts"], "kind": d["kind"], "action": action, "title": d.get("title"),
           "reason": d.get("reason"), "items": [{k: i[k] for k in ("account", "folder", "key")} for i in items]}
    out["title"] = _sel_title(out)
    return out, hashlib.sha256(raw).hexdigest()


def decisions():
    """The user's decisions on proposals, {id: {status, at, ...}} (state/proposals.json, written by the viewer only)."""
    try:
        d = json.loads((ROOT / "state" / "proposals.json").read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


@contextlib.contextmanager
def _decisions_write():
    st = ROOT / "state"
    st.mkdir(exist_ok=True)
    with open(st / ".proposals.lock", "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        d = decisions()
        yield d  # an exception in the body: nothing is written
        old = time.time() - 30 * 86400
        d = {k: v for k, v in d.items() if isinstance(v, dict) and v.get("at", 0) > old}
        write_atomic(st / "proposals.json", json.dumps(d, ensure_ascii=False, indent=1).encode())


def proposal_status(d, dec=None):
    """waiting / approved / declined / expired (None for a selection)."""
    if d["kind"] != "proposal":
        return None
    dec = decisions() if dec is None else dec
    if isinstance(dec.get(d["id"]), dict):
        return dec[d["id"]].get("status")
    return "expired" if d["ts"] + PROPOSAL_TTL < time.time() else "waiting"


def ui_selections():
    """Every valid selection and proposal, newest first: [{id, kind, title, action, count, ts, status}]."""
    d, dec, out = _ui_dir() / "selections", decisions(), []
    for p in list_files(d, ".json"):
        try:
            s, _ = selection_load(p.stem)
        except (KeyError, ValueError, OSError):
            continue
        out.append({"id": s["id"], "kind": s["kind"], "title": s["title"], "action": s["action"],
                    "count": len(s["items"]), "ts": s["ts"], "status": proposal_status(s, dec)})
    out.sort(key=lambda x: -x["ts"])
    return out


def _selections_prune(keep=None):
    """Keep the newest SEL_KEEP selections; remove proposals decided or expired more than 7 days ago."""
    d, dec, sels = _ui_dir() / "selections", decisions(), []
    for p in list_files(d, ".json"):
        try:
            s, _ = selection_load(p.stem)
        except (KeyError, ValueError, OSError):
            continue
        if s["kind"] == "selection":
            sels.append((s["ts"], s["id"] == keep, p))
        elif proposal_status(s, dec) != "waiting":
            at = (dec.get(s["id"]) or {}).get("at") or s["ts"] + PROPOSAL_TTL
            if at < time.time() - 7 * 86400:
                remove_file(p)
    for _, _, p in sorted(sels, key=lambda x: (x[1], x[0]), reverse=True)[SEL_KEEP:]:
        remove_file(p)


def _mail_id(i):
    return f"{i['account']}/{i['folder']}/{i['key']}"


def proposal_decide(sid, approve, sha=None, keys=()):
    """The user's decision on a proposal in the viewer (only the viewer server calls this, for a signed-in user; never
    Claude). approve: carry out the proposal's action for exactly `keys` (["account/folder/key", ...]: the mails the
    user left ticked), only while it is waiting and only if it is still the version the user saw (sha256; else
    ProposalRefused with the current sha). Mails gone meanwhile are skipped and reported. Decline: only recorded.
    Returns the decision, also kept in state/proposals.json (Claude can read it: `inkmate propose list`)."""
    with _decisions_write() as dec:
        d, cur = selection_load(sid)
        if d["kind"] != "proposal":
            raise ValueError("this is not a proposal")
        st = proposal_status(d, dec)
        if st != "waiting":
            raise ProposalRefused(f"this proposal is {st}")
        if not approve:
            dec[sid] = {"status": "declined", "at": time.time(), "action": d["action"], "count": len(d["items"])}
            return dec[sid]
        if sha != cur:
            raise ProposalRefused("Claude changed this proposal after you opened it: check it again", cur)
        items = {_mail_id(i): i for i in d["items"]}
        keys = list(dict.fromkeys(keys))
        if not keys:
            raise ValueError("no mails ticked")
        if any(k not in items for k in keys):
            raise ValueError("a ticked mail is not part of this proposal")
        accs, action, done, skipped = accounts(), d["action"], 0, []
        for k in keys:
            i = items[k]
            acct, folder, key = accs.get(i["account"]), i["folder"], i["key"]
            try:
                if acct is None or folder not in acct.local_folders or Folder(acct, folder).find(key) is None:
                    raise KeyError(key)
                if action == "delete":
                    if is_trash(folder):  # never "delete for good" on a proposal: the user does that themselves
                        skipped.append({"mail": k, "why": "in the Trash: deleting there is for good, do it yourself"})
                        continue
                    delete_mail(acct, folder, key)
                elif action in ("star", "unstar"):
                    set_star(acct, folder, key, action == "star")
                else:
                    mark_seen(acct, folder, key, action == "read")
                done += 1
            except KeyError:
                skipped.append({"mail": k, "why": "no longer there"})
            except Exception as e:  # one mail's problem never stops the rest, and is reported
                skipped.append({"mail": k, "why": str(e)[:200]})
        dec[sid] = {"status": "approved", "at": time.time(), "sha256": cur, "action": action, "count": len(items),
                    "done": done, "skipped": skipped, "left_out": len(items) - len(keys)}
        return dec[sid]


def selection_dismiss(sid):
    """The user closed a selection in the viewer: its file is removed (a proposal is declined instead)."""
    d, _ = selection_load(sid)
    if d["kind"] == "proposal":
        return proposal_decide(sid, False)
    _sel_path(sid).unlink(missing_ok=True)
    return {"status": "dismissed"}


def _view_place(text):
    """'All inboxes' / 'Starred' / 'Drafts' / 'Files' / 'work' / 'work Sent Items' -> (viewer account, folder)."""
    t = " ".join(text.split())
    low = t.lower()
    if low in ("all", "all inboxes", "inbox", "inboxes", "*"):
        return "*", "INBOX"
    if low == "starred":
        return "*", "Starred"
    if low == "drafts":
        return "", "Drafts"
    if low in ("files", "uploaded files"):
        return "", "Files"
    head, _, rest = t.partition(" ")
    acct = next((a for i, a in accounts().items() if i.lower() == head.lower()), None)
    if acct is None:
        sys.exit(f"No account or viewer folder {t!r}: use All inboxes, Starred, Drafts, Files, or "
                 f"\"ACCOUNT [FOLDER]\" (accounts: {', '.join(accounts()) or 'none'})")
    rest = rest or "INBOX"
    for f in acct.folders:
        if rest.lower() in (f.lower(), acct.local(f).lower()):
            return acct.id, acct.local(f)
    sys.exit(f"Account {acct.id} has no folder {rest!r} (have: {', '.join(acct.local_folders)})")


def ui_cmd(args):
    """Show something in the viewer. The user sees it at once (unless they are typing: then a "Show" button). Only
    showing: nothing is sent, changed, marked read, starred or deleted."""
    w, rest = args.what, args.args
    if w == "open":
        items = resolve_refs(rest, args.refs_file)
        if len(items) != 1:
            sys.exit("ui open shows one mail; for several use: inkmate ui show REFS... --title TITLE")
        ui_post({"action": "open", **items[0]})
        print("Showing it in the viewer. It stays unread until the user opens it themselves.")
    elif w == "draft":
        if len(rest) != 1:
            sys.exit("ui draft shows one draft: inkmate ui draft drafts/NAME.eml")
        name = Path(rest[0]).name
        try:
            draft_file(name)
        except (ValueError, FileNotFoundError):
            sys.exit(f"No draft {rest[0]} in drafts/")
        ui_post({"action": "draft", "draft": name})
        print(f"Showing drafts/{name} in the viewer.")
    elif w == "folder":
        a, f = _view_place(" ".join(rest))
        ui_post({"action": "folder", "account": a, "folder": f})
        print(f"Showing {'All inboxes' if (a, f) == ('*', 'INBOX') else f if a in ('*', '') else a + ' ' + f} in the viewer.")
    elif w == "search":
        q = " ".join(rest).strip()
        if not q:
            sys.exit("ui search needs words to search for")
        try:
            parse_query(q)
        except ValueError as e:
            sys.exit(str(e))
        acct_id = getattr(args, "account", None)
        if acct_id or args.folder:  # the viewer's own search box, in one folder
            if acct_id:
                a, f = _view_place(f"{get_account(acct_id).id} {args.folder or 'INBOX'}")
            elif args.folder.lower() in ("inbox", "starred"):
                a, f = _view_place(args.folder)
            elif len(accounts()) == 1:
                a, f = _view_place(f"{next(iter(accounts()))} {args.folder}")
            else:
                sys.exit("With several accounts give --account too (or leave both out: then all folders are searched)")
            ui_post({"action": "search", "account": a, "folder": f, "q": q})
            print(f"Searching {f if a in ('*', '') else a + ' ' + f} for {q!r} in the viewer (its search box).")
            return
        try:
            hits = search(q, list(accounts().values()), None, min(max(args.n, 1), SEL_MAX), "date", details=False)
        except ValueError as e:
            sys.exit(str(e))
        if not hits:
            print(f"Nothing found for {q!r}; the viewer is left as it is.")
            return
        sid = selection_new([{"account": h["account"], "folder": h["folder"], "key": h["key"]} for h in hits],
                            args.title or f"Search: {q}")
        ui_post({"action": "show", "selection": sid})
        more = f" (the newest {args.n}; maybe more: -n {min(args.n * 5, SEL_MAX)})" if len(hits) >= args.n else ""
        print(f"Showing {len(hits)} found mails (all folders, all accounts){more} in the viewer as a selection.")
    elif w == "show":
        items = resolve_refs(rest, args.refs_file)
        sid = selection_new(items, args.title)
        ui_post({"action": "show", "selection": sid})
        print(f"Showing {len(items)} mail{'s' * (len(items) != 1)} in the viewer as the selection "
              f"{_sel_title(selection_load(sid)[0])!r} (id {sid}).")


def propose_cmd(args):
    """Propose an action on mails (delete = to the Trash, star, unstar, read, unread): shown in the viewer for the user
    to approve or decline. Nothing happens to any mail until the user approves it there."""
    if args.action == "list":
        dec, props = decisions(), [s for s in ui_selections() if s["kind"] == "proposal"]
        if not props:
            print("No proposals.")
        for s in props:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(s["ts"]))
            print(f"{s['id']}  {s['status']:<8}  {s['action']:<6}  {s['count']:>4} mails  {when}  {s['title']}")
            x = dec.get(s["id"]) or {}
            if s["status"] == "approved":
                print(f"              done: {x.get('done', 0)}, left out by the user: {x.get('left_out', 0)}, "
                      f"skipped: {len(x.get('skipped') or [])}"
                      + "".join(f"\n                {k['mail']}: {k['why']}" for k in (x.get("skipped") or [])[:10]))
        return
    if args.action == "withdraw":
        if len(args.args) != 1:
            sys.exit("propose withdraw ID")
        try:
            d, _ = selection_load(args.args[0])
        except (KeyError, ValueError):
            sys.exit(f"No proposal {args.args[0]}")
        if d["kind"] != "proposal" or proposal_status(d) != "waiting":
            sys.exit(f"{args.args[0]} is not a waiting proposal ({proposal_status(d) or 'a selection'})")
        _sel_path(d["id"]).unlink(missing_ok=True)
        print(f"Proposal {d['id']} withdrawn.")
        return
    items = resolve_refs(args.args, args.refs_file)
    if not (args.reason or "").strip():
        sys.exit("Give --reason: why these mails (the user reads it before deciding)")
    sid = selection_new(items, args.title, args.action, args.reason)
    ui_post({"action": "show", "selection": sid})
    n = len(items)
    print(f"Proposal {sid}: {PROPOSAL_ACTIONS[args.action].lower()} {n} mail{'s' * (n != 1)}. It is shown in the viewer; "
          "NOTHING happens to any mail until the user approves it there (they may untick mails or decline). "
          "See the outcome with: inkmate propose list")


ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,30}$")
GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def ask(args, flag, prompt, default=None, required=True, valid=None):
    """Value from the flag; else (interactive) a prompt with optional default; else the default or an error."""
    val = getattr(args, flag, None)
    if val is None:
        if args.non_interactive:
            if default is not None:
                val = default
            elif required:
                sys.exit(f"Missing --{flag.replace('_', '-')} (non-interactive mode)")
            else:
                return ""
        else:
            while True:
                val = read_line(f"{prompt}{f' [{default}]' if default is not None else ''}: ").strip()
                if not is_text(val):
                    print(f"  {BAD_TEXT}; please type it again")
                    continue
                val = val or (default if default is not None else "")
                if val or not required:
                    break
                print("  required")
    if valid and not valid(val):
        sys.exit(f"Invalid {flag.replace('_', '-')}: {val!r}")
    return val


def account_add(args):
    refuse_if_claude_role("account add")
    prov = args.provider
    ni = args.non_interactive
    for k, v in vars(args).items():
        if isinstance(v, str) and not is_text(v):
            sys.exit(f"Invalid --{k.replace('_', '-')}: {BAD_TEXT}")
    print(f"Adding a{'n' if prov == 'outlook' else ''} {prov} account.")
    address = ask(args, "address", "E-mail address", valid=lambda v: re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v))
    id = ask(args, "id", "Short account id (letters, digits, - _; e.g. work)", default=slug(address.split("@")[0], 20),
             valid=lambda v: ID_RE.match(v))
    clash = next((a for a in accounts() if a.lower() == id.lower()), None)
    if clash:
        sys.exit(f"Account {clash!r} already exists (ids differing only in case count as the same)")
    cfg = {"provider": prov, "address": address, "name": ask(args, "display_name", "Display name (shown in From)", default="", required=False)}
    if prov == "outlook":
        print("Outlook / Microsoft 365 needs YOUR OWN app registration (Entra admin center > App registrations: public client,\n"
              "'Allow public client flows' = yes, delegated permissions IMAP.AccessAsUser.All and SMTP.Send). No client ID is shipped.")
        cfg["tenant"] = ask(args, "tenant", "Tenant ('organizations' for work/school accounts, 'common' for any, or your domain/GUID)", default="common")
        cfg["client_id"] = ask(args, "client_id", "Application (client) ID", valid=lambda v: GUID_RE.match(v))
    elif prov == "gmail":
        print("Gmail: turn on 2-step verification, then create an app password (Google account > Security > App passwords).")
        cfg["folders"] = ["INBOX", "[Gmail]/Sent Mail"]
    else:
        cfg["imap_host"] = ask(args, "imap_host", "IMAP host")
        cfg["imap_port"] = int(ask(args, "imap_port", "IMAP port", default="993"))
        cfg["imap_security"] = ask(args, "imap_security", "IMAP security (ssl|none)", default="ssl", valid=lambda v: v in ("ssl", "none"))
        cfg["smtp_host"] = ask(args, "smtp_host", "SMTP host")
        cfg["smtp_port"] = int(ask(args, "smtp_port", "SMTP port", default="587"))
        cfg["smtp_security"] = ask(args, "smtp_security", "SMTP security (starttls|ssl|none)", default="starttls",
                                   valid=lambda v: v in ("starttls", "ssl", "none"))
        login_name = ask(args, "login_name", "Login name if it differs from the address", default="", required=False)
        if login_name:
            cfg["login"] = login_name
        cfg["folders"] = [f.strip() for f in ask(args, "folders", "Folders to download, comma separated", default="INBOX").split(",") if f.strip()]
    if args.folders and prov != "imap":
        cfg["folders"] = [f.strip() for f in args.folders.split(",") if f.strip()]
    elif prov == "outlook":
        cfg["folders"] = ["INBOX", "Sent Items"]
    # signature
    def sig_file(f):
        try:
            return read_text(f)
        except UnicodeDecodeError:
            sys.exit(f"Signature file {f}: not UTF-8 text")
        except OSError as e:
            sys.exit(f"Signature file {f}: {e.strerror}")

    sig = args.signature_text
    if args.signature_file:
        sig = sig_file(args.signature_file)
    if sig is None and not ni:
        while not is_text(f := read_line("Signature: path to a text file, or empty to type it now (empty line ends; "
                                         "'none' = no signature): ").strip()):
            print(f"  {BAD_TEXT}; please type it again")
        if f == "none":
            sig = ""
        elif f:
            sig = sig_file(f)
        else:
            print("Type the signature, finish with an empty line:")
            lines = []
            while (l := read_line()) != "":
                if is_text(l):
                    lines.append(l)
                else:
                    print(f"  (that line {BAD_TEXT}; it was left out, type it again)")
            sig = "\n".join(lines)
    sig = (sig or "").strip("\n")
    # try the config before writing anything
    Account(id, cfg)
    sig_text = ("-- \n" + sig + "\n") if sig else ""
    cfg_text = json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"
    if not (is_text(sig_text) and is_text(cfg_text)):
        sys.exit(f"Not saved: the input {BAD_TEXT}")
    signature_write(f"{id}.txt", sig_text)
    write_atomic(ROOT / "config" / "accounts" / f"{id}.json", cfg_text)  # last: no account file unless all is saved
    print(f"Account {id!r} saved ({ROOT / 'config'}).")
    if os.environ.get("INKMATE_SECRETS_DIR"):
        import viewerauth  # so a viewer set up by someone else does not go unnoticed
        if viewerauth.secured_on():
            print(f"Viewer secured on {viewerauth.secured_on()}.")
    do_login = args.login_now if args.login_now is not None else (False if ni else read_line("Sign in now? [Y/n] ").strip().lower() in ("", "y", "yes"))
    if do_login:
        login(argparse.Namespace(acct=id, account=None))
    else:
        print(f"Sign in later with: inkmate login {id}")


def account_list(args):
    accs = accounts()
    if not accs:
        print("No accounts. Add one with: inkmate account add outlook|gmail|imap")
        return
    try:
        default = get_account(None).id
    except SystemExit:
        default = None
    for a in accs.values():
        has = "" if os.environ.get("INKMATE_NO_SEND") else ("signed in  " if secret_get(a) else "NOT signed in  ")
        print(f"{a.id}{' (default)' if a.id == default else ''}: {a.address}  {a.provider}  {has}"
              f"folders: {', '.join(a.folders)}  {sent_copy_info(a)}")


def sent_copy_info(a):
    """`account list`: whether sent mail is copied to Sent, and where."""
    if not a.sent_copy:
        return "copy to Sent: off"
    try:
        folder = a.sent_folder_setting or json.loads((a.dir / ".state.json").read_text()).get("sent_folder")
    except (OSError, ValueError):
        folder = None
    if not folder:
        return "copy to Sent: on (folder known after the next sync)"
    warn = "" if folder in a.folders else f"; not downloaded, add it to the account's folders to see the copies"
    pend = sent_pending(a)
    return f"copy to Sent: on ({folder}{warn})" + (f"  {len(pend)} copy not saved yet" if pend else "")


def account_sent_copy(args):
    """Turn the copy of sent mail into the server's Sent folder on or off for one account (my own command)."""
    refuse_if_claude_role("account sent-copy")
    a = get_account(args.id)
    p = ROOT / "config" / "accounts" / f"{a.id}.json"
    cfg = json.loads(p.read_text())
    cfg["sent_copy"] = args.state == "on"
    tmp = p.with_name(f".{p.name}.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, p)
    print(f"{a.id}: copy of sent mail to the Sent folder {args.state}")


def account_remove(args):
    refuse_if_claude_role("account remove")
    acct = get_account(args.id)
    print(f"This removes account {acct.id} ({acct.address}): its config, signature and stored sign-in secret."
          + (" It also DELETES its downloaded mail and attachments (--purge)." if args.purge else " Downloaded mail stays."))
    if not args.yes and read_line("Type the account id to confirm: ").strip() != acct.id:
        sys.exit("Not confirmed, nothing removed")
    secret_delete(acct)
    (ROOT / "config" / "accounts" / f"{acct.id}.json").unlink(missing_ok=True)
    remove_file(ROOT / "signatures" / acct.signature_file)
    st = settings()
    if st.get("default_account") == acct.id:
        st.pop("default_account")
        write_atomic(ROOT / "config" / "settings.json", json.dumps(st, indent=2) + "\n")
    if args.purge:
        shutil.rmtree(acct.dir, ignore_errors=True)
        remove_tree(ROOT / "attachments" / acct.id)
    print(f"Removed account {acct.id}.")


def account_rename(args):
    """Rename an account id: its config, signature, downloaded mail (with sync state and index), attachments, stored
    sign-in secret (moved, never read) and the default setting. Drafts and sent mail name the address, not the id.
    Waits for a running sync. Restart the viewer afterwards (docker compose restart mail)."""
    refuse_if_claude_role("account rename")
    acct = get_account(args.old)
    new = args.new
    if not ID_RE.match(new):
        sys.exit(f"Bad account id {new!r} (letters, digits, - _; up to 31)")
    if new == acct.id:
        sys.exit(f"The account is already called {new}")
    clash = next((a for a in accounts() if a.lower() == new.lower() and a != acct.id), None)
    if clash:
        sys.exit(f"Account {clash!r} already exists")
    old = acct.id
    ensure_dirs()
    lock = open(MAILDIR / ".sync.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX)  # no sync writes into the folders while they move
    try:
        moves = []
        cfg_path = ROOT / "config" / "accounts" / f"{old}.json"
        cfg = json.loads(cfg_path.read_text())
        if acct.signature_file == f"{old}.txt":
            cfg.pop("signature", None)  # the default name, under the new id
            moves.append((ROOT / "signatures" / f"{old}.txt", ROOT / "signatures" / f"{new}.txt"))
        moves += [(MAILDIR / old, MAILDIR / new), (ROOT / "attachments" / old, ROOT / "attachments" / new)]
        if os.environ.get("INKMATE_SECRETS_DIR"):
            moves.append((_secret_path(acct), Path(os.environ["INKMATE_SECRETS_DIR"]) / f"{new}.secret"))
        for src, dst in moves:
            if file_stat(dst) and file_stat(src):
                sys.exit(f"Cannot rename: {dst} already exists; nothing changed")
        new_cfg = ROOT / "config" / "accounts" / f"{new}.json"
        tmp = new_cfg.with_name(f".{new}.json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2) + "\n")
        done = []
        for src, dst in moves:
            if file_stat(src):
                move_entry(src, dst)  # same volume: a rename, nothing copied or read
                done.append(dst.name)
        os.replace(tmp, new_cfg)
        if new_cfg.name != cfg_path.name:
            cfg_path.unlink(missing_ok=True)
        st = settings()
        if st.get("default_account") == old:
            st["default_account"] = new
            write_atomic(ROOT / "config" / "settings.json", json.dumps(st, indent=2) + "\n")
    finally:
        lock.close()
    print(f"Renamed account {old} -> {new} (config, signature, mail, attachments"
          f"{', sign-in' if os.environ.get('INKMATE_SECRETS_DIR') else ''}{', default' if settings().get('default_account') == new else ''}).")
    print("Restart the viewer so it picks the new name up: docker compose restart mail")


def account_signature(args):
    """Show an account's signature, or set it. Claude may run this too: it writes signatures/ only, never config/."""
    acct = get_account(args.id)
    text = args.text
    if args.file:
        try:
            text = sys.stdin.read() if args.file == "-" else read_text(args.file)
        except (OSError, UnicodeError) as e:
            sys.exit(f"Signature file {args.file}: {getattr(e, 'strerror', None) or 'not UTF-8 text'}")
    if text is None:
        print(acct.signature() or f"(account {acct.id} has no signature)", end="" if acct.signature() else "\n")
        return
    if not is_text(text):
        sys.exit(f"Not saved: the input {BAD_TEXT}")
    text = text.replace("\r\n", "\n").strip("\n")
    if text and text.split("\n")[0] not in ("--", "-- "):
        text = "-- \n" + text
    text = text + "\n" if text else ""
    if len(text.encode()) > MAX_SIGNATURE:
        sys.exit(f"Not saved: a signature can be at most {MAX_SIGNATURE // 1024} KB")
    signature_write(acct.signature_file, text)
    print(f"{acct.id}: signature " + (f"saved:\n{text}" if text else "removed\n"), end="")


def account_default(args):
    acct = get_account(args.id)
    st = settings()
    st["default_account"] = acct.id
    write_atomic(ROOT / "config" / "settings.json", json.dumps(st, indent=2) + "\n")
    print(f"Default account: {acct.id}")


def firewall_hosts(_args):
    """host:port lines the mail container may reach (read by the firewall refresh, as root; prints nothing on errors)."""
    try:
        for a in accounts().values():
            print(f"{a.imap_host}:{a.imap_port}\n{a.smtp_host}:{a.smtp_port}")
            if a.kind == "oauth":
                print("login.microsoftonline.com:443")
    except SystemExit:
        pass


def serve(args):
    import webview
    webview.main(args.port, args.interval, args.host)


def current_cmd(args):
    """One line: the mail or draft open in the viewer (state/current.json). Claude Code runs it on every message of the
    user's, so it prints only a reference or a file name, never anything a mail says (subject, sender)."""
    what = "no mail or draft"
    try:
        cur = json.loads((ROOT / "state" / "current.json").read_text())
        if cur["kind"] == "draft":
            if (ROOT / cur["draft"]).is_file():
                what = f"draft {cur['draft']}"
        else:  # the NUM is looked up anew: it shifts when an older mail is deleted
            num = Folder(get_account(cur["account"]), cur["folder"]).num_of(cur["key"])
            if num:
                what = f'mail "{cur["account"]} {cur["folder"]} #{num}"'
    except FileNotFoundError:
        pass
    except (Exception, SystemExit):  # never in the way of the user's message
        what = "unknown (read state/current.json)"
    print(f"Open in the Inkmate viewer now: {what}")


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--account", "-a", default=argparse.SUPPRESS, help="account id (default from settings.json)")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--account", "-a", default=None, help="account id (default from settings.json)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, **kw):
        s = sub.add_parser(name, parents=[common], **kw)
        s.set_defaults(fn=fn)
        return s

    s = add("account", lambda a: a.afn(a), help="add, list, remove, rename accounts")
    asub = s.add_subparsers(dest="acmd", required=True)
    s = asub.add_parser("add", help="add an account (prompts; every prompt has a flag)")
    s.set_defaults(afn=account_add)
    s.add_argument("provider", choices=["outlook", "gmail", "imap"])
    s.add_argument("--non-interactive", action="store_true", help="never prompt: use the flags and defaults, fail if a required one is missing")
    for f in ("id", "address", "display-name", "tenant", "client-id", "imap-host", "imap-port", "imap-security", "smtp-host",
              "smtp-port", "smtp-security", "login-name", "folders"):
        s.add_argument("--" + f)
    s.add_argument("--signature-text")
    s.add_argument("--signature-file")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--login", dest="login_now", action="store_true", default=None, help="sign in right after adding")
    g.add_argument("--no-login", dest="login_now", action="store_false")
    s = asub.add_parser("signature", help="show an account's signature, or set it with --text / --file")
    s.set_defaults(afn=account_signature)
    s.add_argument("id")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--text", help="the new signature ('' = none); the '-- ' line is added")
    g.add_argument("--file", help="read the new signature from FILE (- = stdin)")
    s = asub.add_parser("list", help="list accounts")
    s.set_defaults(afn=account_list)
    s = asub.add_parser("remove", aliases=["delete"], help="remove an account's config and local secret")
    s.set_defaults(afn=account_remove)
    s.add_argument("id")
    s.add_argument("--yes", action="store_true")
    s.add_argument("--purge", action="store_true", help="also delete its downloaded mail and attachments")
    s = asub.add_parser("rename", help="rename an account id (moves its config, mail, attachments, sign-in)")
    s.set_defaults(afn=account_rename)
    s.add_argument("old")
    s.add_argument("new")
    s = asub.add_parser("sent-copy", help="put a copy of each sent mail into the server's Sent folder: on (default for imap) or off "
                          "(default for outlook and gmail, whose servers file sent mail themselves)")
    s.add_argument("id")
    s.add_argument("state", choices=("on", "off"))
    s.set_defaults(afn=account_sent_copy)
    s = asub.add_parser("default", help="set the default account")
    s.set_defaults(afn=account_default)
    s.add_argument("id")
    add("firewall-hosts", firewall_hosts, help=argparse.SUPPRESS)
    s = add("login", login)
    s.add_argument("acct", nargs="?")
    s = add("sync", sync)
    s.add_argument("acct", nargs="?", help="only this account (default: all)")
    s.add_argument("--days", type=int, help="first sync only: download just the last N days")
    s.add_argument("--max-time", type=int, metavar="SECONDS",
                   help="stop cleanly after about this long (everything saved; the next sync continues)")
    s = add("send", send)
    s.add_argument("file")
    add("scopes", scopes)
    s = add("list", list_cmd, help="list mails in a local folder")
    s.add_argument("folder", nargs="?", default="INBOX")
    s.add_argument("-n", type=int, default=20, help="how many of the newest (default 20)")
    s = add("search", search_cmd, help="full-text search over all mail (newest first)")
    s.add_argument("query", nargs="+", help='words (prefix, accents ignored), "exact phrase", -word, a OR b, '
                   'from: to: cc: subject: body:, after:YYYY-MM-DD before:YYYY-MM-DD')
    s.add_argument("--folder", help="only this folder (e.g. INBOX)")
    s.add_argument("-n", type=int, default=20, help="how many results (default 20)")
    s.add_argument("--rank", action="store_true", help="best match first instead of newest first")
    s = add("thread", thread_cmd, help="the conversation a mail belongs to (all folders and accounts)")
    s.add_argument("ref", nargs="+", help='e.g. "work INBOX #55"')
    s = add("show", show, help="read one mail as text")
    s.add_argument("ref", nargs="+", help='NUM [FOLDER]  or  "work INBOX #55"')
    s = add("delete", delete_cmd, help="delete one mail (asks first; moved to the Trash on the server)")
    s.add_argument("ref", nargs="+", help='e.g. "work INBOX #55"')
    s = add("attachments", attachments_cmd, help="unpack a mail's attachments into attachments/")
    s.add_argument("ref", nargs="+", help='e.g. "work INBOX #55"')
    s = add("draft", draft_cmd, help="build a draft .eml (+ preview) in drafts/")
    s.add_argument("--reply", nargs="+", metavar="REF")
    s.add_argument("--forward", nargs="+", metavar="REF")
    s.add_argument("--all", action="store_true", help="reply to all")
    s.add_argument("--to", action="append")
    s.add_argument("--cc", action="append")
    s.add_argument("--bcc", action="append", help="blind copy (shown in the approval, not seen by the recipients)")
    s.add_argument("--subject")
    s.add_argument("--text")
    s.add_argument("--text-file")
    s.add_argument("--html", help="HTML body fragment (wrapped in the blue card with the signature)")
    s.add_argument("--html-file")
    s.add_argument("--title", help="text in the card's header bar (default: subject)")
    s.add_argument("--attach", action="append", metavar="PATH", help="file under files/, attachments/ or drafts/")
    s.add_argument("--drop-attach", dest="drop", action="append", metavar="NAME",
                   help="leave this attachment of the forwarded mail out (repeatable)")
    s.add_argument("--name", help="draft file name without .eml")
    s.add_argument("--update", metavar="DRAFT", help="change this existing draft in place (same file); only the "
                   "options given now change, the rest is kept from when it was made")
    s.add_argument("--force", action="store_true")
    s.add_argument("--no-show", action="store_true", help="do not open the draft in the viewer")
    s = add("check", check_cmd, help="approval summary of a draft")
    s.add_argument("file")
    add("current", current_cmd, help="what is open in the viewer now (a mail or a draft)")
    s = add("ui", ui_cmd, help="show something in the viewer: open REF | draft FILE | folder NAME | search WORDS | "
            "show REFS --title T (only showing: nothing is changed)")
    s.add_argument("what", choices=["open", "draft", "folder", "search", "show"])
    s.add_argument("args", nargs="*", help='mail references ("work INBOX #55" ...), a draft, a folder, or search words')
    s.add_argument("--refs-file", metavar="FILE", help="read mail references from FILE (- = stdin), e.g. saved `inkmate search` output")
    s.add_argument("--title", help="show / search: the selection's title in the viewer")
    s.add_argument("--folder", help="search: the viewer's search box in this folder (with --account) instead of a selection")
    s.add_argument("-n", type=int, default=200, help="search: at most this many mails in the selection (default 200)")
    s = add("propose", propose_cmd, help="propose delete|star|unstar|read|unread REFS --reason R (the user approves or "
            "declines it in the viewer; nothing happens before), list, withdraw ID")
    s.add_argument("action", choices=[*PROPOSAL_ACTIONS, "list", "withdraw"])
    s.add_argument("args", nargs="*", help='mail references ("work INBOX #55" ...), or the id to withdraw')
    s.add_argument("--refs-file", metavar="FILE", help="read mail references from FILE (- = stdin), e.g. saved `inkmate search` output")
    s.add_argument("--reason", help="why these mails (shown to the user; required)")
    s.add_argument("--title", help="a short title (default: e.g. 'Move to the Trash 12 mails')")
    s = add("agent", agent_cmd, help="agent API tokens: add NAME [--accounts a,b] (prints the token once), list, revoke NAME")
    s.add_argument("action", choices=["add", "list", "revoke"])
    s.add_argument("name", nargs="?")
    s.add_argument("--accounts", help="add: the only accounts this agent may send from (comma-separated; default any)")
    s = add("viewer", viewer_cmd, help="viewer sign-in: password [--generate] [--logout-all], totp setup|reset|status, "
            "auth reset, setup (reopen the first-run wizard), status, logout-all")
    s.add_argument("action", choices=["password", "totp", "auth", "setup", "status", "logout-all"])
    s.add_argument("sub", nargs="?", choices=["setup", "reset", "status"])
    s.add_argument("--generate", action="store_true", help="password: make a random one and print it")
    s.add_argument("--logout-all", action="store_true", help="password: also end all sessions")
    s = add("serve", serve, help="web viewer with automatic sync")
    s.add_argument("--port", type=int, default=8025)
    s.add_argument("--host", default="127.0.0.1", help="bind address (0.0.0.0 only inside the container)")
    s.add_argument("--interval", type=int, default=600,
                   help="seconds between full syncs (default 600); new mail in INBOX comes at once by push (IMAP IDLE)")
    return p


if __name__ == "__main__":  # importable by webview.py without running a command
    parser = build_parser()
    a, extra = parser.parse_known_args()
    if extra and a.cmd == "search" and all(x.startswith("-") and not x.startswith("--") for x in extra):
        a.query += extra  # "-word" in a search means "without word", not an option
    elif extra and a.cmd == "ui" and a.what == "search" and all(x.startswith("-") and not x.startswith("--") for x in extra):
        a.args += extra
    elif extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    if a.cmd != "firewall-hosts":
        ensure_dirs()
    result = a.fn(a)
    if a.cmd == "draft" and isinstance(result, Path) and not a.no_show:
        with contextlib.suppress(OSError):  # the viewer opens the new or changed draft (Claude's, or yours from a terminal)
            ui_post({"action": "draft", "draft": result.name})
