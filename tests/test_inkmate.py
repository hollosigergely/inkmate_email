#!/usr/bin/env python3
"""Offline tests (stdlib unittest). Everything runs in a temp INKMATE_ROOT with fake accounts and a MOCK
SMTP; nothing touches real mail or the network.   Run: python3 tests/test_inkmate.py
The sign-in tests need the libraries of requirements.txt (e.g. in a venv: pip install -r requirements.txt)."""
import contextlib, email, email.utils, hashlib, html, imaplib, json, mailbox, os, re, subprocess, sys, tempfile
import threading, time, unittest
import urllib.error, urllib.parse, urllib.request
from email import policy
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="inkmate-test-")
os.environ["INKMATE_ROOT"] = TMP
os.environ["INKMATE_SECRETS_DIR"] = str(Path(TMP) / "secrets")  # viewer sessions (and secrets) like in the mail container
os.environ["INKMATE_SETUP_PORT"] = "8059"  # never 8026: a real stack may be running on this machine
sys.path.insert(0, str(HERE))
import inkmate, viewerauth, webview  # noqa: E402
# the test viewers share this process and its environment: their setup-port supervisors must not react to the
# temporary fresh installs of the tests below (test_wizard drives a SetupGate itself)
webview.SetupGate.loop = lambda self: None

# Every viewer request needs a session (viewer sign-in). The test viewers get one, sent with every urllib request;
# test_viewer_signin checks the refusals with an opener that has no cookie.
SID = viewerauth.session_new("tests")


class _SignedIn(urllib.request.BaseHandler):
    def http_request(self, req):
        if not req.has_header("Cookie"):
            req.add_unredirected_header("Cookie", f"inkmate_{urllib.parse.urlsplit(req.full_url).port}={SID}")
        return req


urllib.request.install_opener(urllib.request.build_opener(_SignedIn()))

R = Path(TMP)
for d in ("config/accounts", "signatures", "drafts", "sent", "files", "attachments", "state"):
    (R / d).mkdir(parents=True)
(R / "config/settings.json").write_text('{"default_account":"alpha"}')
for i, (prov, extra) in enumerate((("imap", {"imap_host": "i.test", "smtp_host": "s.test"}), ("gmail", {}))):
    n = ("alpha", "beta")[i]
    (R / f"config/accounts/{n}.json").write_text(json.dumps({
        "provider": prov, "address": f"{n}@example.test", "name": n.title(),
        "folders": ["INBOX", "Sent Items"] if i == 0 else ["INBOX", "[Gmail]/Sent Mail"],
        "sent_copy": False, **extra}))  # off here (default on for imap) so the tests' sends never reach for a server (test_sent_copy)
    (R / f"signatures/{n}.txt").write_text(f"-- \n{n.title()} Tester\n{n}@example.test\nhttps://{n}.example.test\n")


def add(acct, subj, frm, atts=(), n=1):
    (R / "Maildir" / acct).mkdir(parents=True, exist_ok=True)
    box = mailbox.Maildir(R / "Maildir" / acct / "INBOX", create=True)
    m = EmailMessage(); m["From"] = frm; m["To"] = f"{acct}@example.test"; m["Subject"] = subj
    m["Date"] = email.utils.formatdate(1790000000 + n * 1000); m["Message-ID"] = f"<m{acct}{n}@example.test>"
    m.set_content("Szia árvíztűrő\nsecond")
    for name, data in atts:
        m.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
    box.add(m)


add("alpha", "Plain", "Bob <bob@example.org>", n=1)
add("alpha", "Files", "Carol <carol@example.org>", [("../../evil.txt", b"evil"), ("Árvíztűrő tükörfúrógép.pdf", b"%PDF"),
                                                    ("../../evil.txt", b"two")], n=2)
add("beta", "Beta", "Dave <dave@example.org>", n=1)
add("beta", "Views", "Erin <erin@example.org>", [("doc.pdf", b"%PDF-1.4 x"), ("pic.png", b"\x89PNG\r\n\x1a\n x"),
    ("photo.jpg", b"\xff\xd8\xff\xe0 x"), ("fake.pdf", b"<html><script>alert(1)</script>"),
    ("vector.png", b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>")], n=2)

SENT = []


def uidset(seq):
    """Expand an IMAP UID set like '1:3,7' (what the fake servers below get)."""
    out = []
    for part in seq.split(","):
        a, _, b = part.partition(":")
        out += list(range(int(a), int(b or a) + 1))
    return out


class FakeSMTP:
    def __init__(s, a): s.a = a
    def __enter__(s): return s
    def __exit__(s, *x): pass
    def send_message(s, m): SENT.append((s.a.id, str(m["From"]), str(m["Subject"])))


inkmate.smtp_open = lambda acct: FakeSMTP(acct)


def _offline_imap(acct):  # offline tests never reach a real mail server; tests that need IMAP put in their own fake
    raise OSError(f"offline test: no IMAP connection to {acct.imap_host}")


inkmate.imap_open = _offline_imap
webview.PushWatch.loop = lambda self: None  # the viewers started by the tests never connect to a mail server (PushTests)


def run(*args):
    return subprocess.run([sys.executable, str(HERE / "inkmate.py"), *args], capture_output=True, text=True,
                          input="", env={**os.environ, "INKMATE_ROOT": TMP})


def run_in(root, *args, stdin=""):  # always an explicit (empty) stdin: a prompt must never wait on the caller's terminal
    env = {**os.environ, "INKMATE_ROOT": str(root), "INKMATE_SECRETS_DIR": str(root / "secrets")}
    return subprocess.run([sys.executable, str(HERE / "inkmate.py"), *args], capture_output=True, text=True, input=stdin, env=env)


class AccountTests(unittest.TestCase):
    GUID = "11111111-2222-3333-4444-555555555555"

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="inkmate-acct-"))

    def test_outlook_needs_own_client_id_and_tenant_default(self):
        base = ["account", "add", "outlook", "--non-interactive", "--address", "a@example.test", "--id", "work", "--no-login"]
        r = run_in(self.root, *base)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("client-id", r.stderr + r.stdout)
        self.assertFalse((self.root / "config/accounts/work.json").exists())
        self.assertNotEqual(run_in(self.root, *base, "--client-id", "not-a-guid").returncode, 0)
        r = run_in(self.root, *base, "--client-id", self.GUID, "--signature-text", "Ann\nOrg")
        self.assertEqual(r.returncode, 0, r.stderr)
        cfg = json.loads((self.root / "config/accounts/work.json").read_text())
        self.assertEqual((cfg["provider"], cfg["tenant"], cfg["client_id"]), ("outlook", "common", self.GUID))
        self.assertEqual((self.root / "signatures/work.txt").read_text(), "-- \nAnn\nOrg\n")
        self.assertIn("work (default)", run_in(self.root, "account", "list").stdout)

    def test_imap_default_rules_login_and_remove(self):
        add = lambda i, *x, stdin=None: run_in(self.root, "account", "add", "imap", "--non-interactive", "--address", f"{i}@example.test",
                                               "--id", i, "--imap-host", "imap.example.test", "--smtp-host", "smtp.example.test", *x, stdin=stdin)
        self.assertEqual(add("one", "--login", stdin="s3cret\n").returncode, 0)
        sec = self.root / "secrets/one.secret"
        self.assertTrue(sec.exists() and oct(sec.stat().st_mode & 0o777) == "0o600")
        self.assertNotIn("--account", run_in(self.root, "list").stderr)  # the only account is the default (no mail yet is fine)
        self.assertEqual(add("two", "--no-login").returncode, 0)
        r = run_in(self.root, "list")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--account", r.stderr + r.stdout)  # two accounts and no default: must choose
        self.assertEqual(run_in(self.root, "account", "default", "two").returncode, 0)
        (self.root / "Maildir/one/INBOX").mkdir(parents=True)
        r = run_in(self.root, "account", "remove", "one")  # no --yes and no tty answer: must not remove
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue((self.root / "config/accounts/one.json").exists())
        self.assertEqual(run_in(self.root, "account", "remove", "one", "--yes").returncode, 0)
        self.assertFalse((self.root / "config/accounts/one.json").exists() or sec.exists())
        self.assertTrue((self.root / "Maildir/one").exists())  # mail stays without --purge
        self.assertEqual(run_in(self.root, "account", "remove", "two", "--yes", "--purge").returncode, 0)
        self.assertEqual(json.loads((self.root / "config/settings.json").read_text()), {})

    def test_rename_account(self):  # moves config, signature, mail (state, index), attachments, secret, default
        add = lambda i, *x, stdin="": run_in(self.root, "account", "add", "imap", "--non-interactive", "--address",
                                             f"{i}@example.test", "--id", i, "--imap-host", "imap.example.test",
                                             "--smtp-host", "smtp.example.test", "--signature-text", f"Sig {i}", *x, stdin=stdin)
        self.assertEqual(add("tmit", "--login", stdin="pw\n").returncode, 0)
        self.assertEqual(add("other", "--no-login").returncode, 0)
        run_in(self.root, "account", "default", "tmit")
        (self.root / "Maildir/tmit").mkdir(parents=True, exist_ok=True)
        box = mailbox.Maildir(self.root / "Maildir/tmit/INBOX", create=True)
        m = EmailMessage(); m["From"] = "a@example.org"; m["Subject"] = "kept"; m.set_content("x"); box.add(m)
        (self.root / "Maildir/tmit/.state.json").write_text("{}")
        (self.root / "attachments/tmit/INBOX").mkdir(parents=True)
        self.assertIn("1 in tmit INBOX", run_in(self.root, "list", "-a", "tmit").stdout)
        sec_mode = (self.root / "secrets/tmit.secret").stat().st_mode
        self.assertNotEqual(run_in(self.root, "account", "rename", "tmit", "OTHER").returncode, 0)  # clash, any case
        self.assertNotEqual(run_in(self.root, "account", "rename", "tmit", "bad id").returncode, 0)
        r = run_in(self.root, "account", "rename", "tmit", "TMIT")
        self.assertEqual(r.returncode, 0, r.stderr)
        for gone in ("config/accounts/tmit.json", "signatures/tmit.txt", "Maildir/tmit", "attachments/tmit",
                     "secrets/tmit.secret"):
            self.assertFalse((self.root / gone).exists(), gone)
        for there in ("config/accounts/TMIT.json", "Maildir/TMIT/.state.json", "attachments/TMIT/INBOX"):
            self.assertTrue((self.root / there).exists(), there)
        self.assertEqual((self.root / "signatures/TMIT.txt").read_text(), "-- \nSig tmit\n")
        self.assertEqual((self.root / "secrets/TMIT.secret").stat().st_mode, sec_mode)
        self.assertEqual(json.loads((self.root / "config/settings.json").read_text())["default_account"], "TMIT")
        self.assertIn("1 in TMIT INBOX", run_in(self.root, "list").stdout)
        self.assertIn("kept", run_in(self.root, "show", "tmit INBOX #1").stdout)  # the old spelling still finds it
        self.assertNotEqual(run_in(self.root, "account", "add", "imap", "--non-interactive", "--address", "x@example.test",
                                   "--id", "tmit", "--imap-host", "i.test", "--smtp-host", "s.test", "--no-login").returncode, 0)
        env = {**os.environ, "INKMATE_ROOT": str(self.root), "INKMATE_NO_SEND": "1"}
        r = subprocess.run([sys.executable, str(HERE / "inkmate.py"), "account", "rename", "TMIT", "x"],
                           capture_output=True, text=True, input="", env=env)
        self.assertIn("disabled", r.stderr)  # never from Claude's container

    def test_broken_account_file_is_skipped(self):  # e.g. left empty by a crash: must not stop every command
        add = lambda i: run_in(self.root, "account", "add", "imap", "--non-interactive", "--address", f"{i}@example.test",
                               "--id", i, "--imap-host", "i.test", "--smtp-host", "s.test", "--no-login")
        self.assertEqual(add("good").returncode, 0)
        (self.root / "config/accounts/bad.json").write_text("")
        (self.root / "signatures/bad.txt").write_text("")
        r = run_in(self.root, "account", "list")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("good", r.stdout)
        self.assertIn("bad.json", r.stderr)
        self.assertEqual(sorted(run_in(self.root, "firewall-hosts").stdout.split()), ["i.test:993", "s.test:587"])
        (self.root / "config/accounts/bad.json").unlink()
        self.assertEqual(run_in(self.root, "account", "list").stderr, "")

    def test_broken_characters_are_refused_not_saved(self):  # e.g. half of "ó" left by a backspace in a docker exec terminal
        env = {**os.environ, "INKMATE_ROOT": str(self.root), "INKMATE_SECRETS_DIR": str(self.root / "secrets")}
        base = [sys.executable, str(HERE / "inkmate.py"), "account", "add", "imap"]
        flags = [b"--non-interactive", b"--address", b"f@example.test", b"--id", b"f", b"--imap-host", b"i.test",
                 b"--smtp-host", b"s.test", b"--no-login"]
        r = subprocess.run([*map(os.fsencode, base), *flags, b"--display-name", b"Attila Frank\xc3"], capture_output=True, env=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"display-name", r.stderr)
        self.assertNotIn(b"Traceback", r.stderr)
        self.assertFalse((self.root / "config/accounts/f.json").exists() or (self.root / "signatures/f.txt").exists())
        # interactive: the broken line is asked again, then the name is saved as typed
        answers = [b"f@example.test", b"", b"Attila Frank\xc3\xc3\xb3", "Attila Frankó".encode(), b"i.test", b"", b"", b"s.test",
                   b"", b"", b"", b"", b"", b"Frank\xc3\xb3 \xc3 Attila", "Frankó Attila".encode(), b"", b"n"]
        for lang in ("C.UTF-8", "en_US.UTF-8"):
            for p in (self.root / "config/accounts/f.json", self.root / "signatures/f.txt"):
                p.unlink(missing_ok=True)
            r = subprocess.run(base, input=b"\n".join(answers) + b"\n", capture_output=True, env={**env, "LC_ALL": lang})
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn(b"please type it again", r.stdout)
            cfg = json.loads((self.root / "config/accounts/f.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["name"], "Attila Frankó")
            self.assertEqual((self.root / "signatures/f.txt").read_text(encoding="utf-8"), "-- \nFrankó Attila\n")
        self.assertIn("f (default): f@example.test", run_in(self.root, "account", "list").stdout)

    def test_firewall_hosts_follow_accounts(self):
        run_in(self.root, "account", "add", "outlook", "--non-interactive", "--address", "a@example.test", "--id", "w",
               "--client-id", self.GUID, "--no-login")
        out = run_in(self.root, "firewall-hosts").stdout.split()
        self.assertEqual(sorted(out), ["login.microsoftonline.com:443", "outlook.office365.com:993", "smtp.office365.com:587"])


@contextlib.contextmanager
def env(**values):
    old = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


@contextlib.contextmanager
def fresh_install():
    """An empty data and secrets folder, as on a first start (also for subprocesses)."""
    with tempfile.TemporaryDirectory() as d:
        root, sec, old = Path(d) / "data", Path(d) / "secrets", inkmate.ROOT
        for sub in ("config/accounts", "Maildir"):
            (root / sub).mkdir(parents=True)
        with env(INKMATE_ROOT=str(root), INKMATE_SECRETS_DIR=str(sec)):
            inkmate.ROOT = root
            try:
                yield root, sec
            finally:
                inkmate.ROOT = old


def cli_here(*args):
    """inkmate with the environment of this moment (fresh_install), unlike run()."""
    return subprocess.run([sys.executable, str(HERE / "inkmate.py"), *args], capture_output=True, text=True, input="")


def webview_server(port):
    """The running test viewer on this port."""
    import gc
    return next(o for o in gc.get_objects()
                if isinstance(o, webview.ThreadingHTTPServer) and o.server_address[1] == port)


def inkmate_ttl():
    return viewerauth.SESSION_TTL


class T(unittest.TestCase):
    def test_attachments_sanitized(self):
        r = run("attachments", "alpha INBOX #2")
        self.assertEqual(r.returncode, 0, r.stderr)
        files = sorted(p.name for p in (R / "attachments").rglob("*") if p.is_file())
        self.assertEqual(files, sorted(["Árvíztűrő tükörfúrógép.pdf", "evil-2.txt", "evil.txt"]))
        self.assertFalse((R / "evil.txt").exists())
        self.assertEqual(inkmate.safe_name("../../etc/passwd"), "passwd")
        self.assertEqual(inkmate.safe_name("..\\..\\x.exe"), "x.exe")

    def draft(self, *a):
        r = run("draft", *a, "--force")
        self.assertEqual(r.returncode, 0, r.stderr)

    def parse(self, name):
        return email.message_from_bytes((R / "drafts" / f"{name}.eml").read_bytes(), policy=policy.default)

    def test_reply_forward_signature(self):
        run("attachments", "alpha INBOX #2")
        att = next((R / "attachments").rglob("evil.txt")).relative_to(R)
        self.draft("--reply", "alpha", "INBOX", "2", "--text", "Köszi", "--html", "<p>Köszi</p>", "--attach", str(att), "--name", "r1")
        m = self.parse("r1")
        self.assertEqual(m["From"], "Alpha <alpha@example.test>")
        self.assertEqual(m["In-Reply-To"], "<malpha2@example.test>")
        self.assertEqual(m["Subject"], "Re: Files")
        self.assertEqual([p.get_filename() for p in m.iter_attachments()], ["evil.txt"])
        self.assertIn("Alpha Tester", m.get_body(("plain",)).get_content())
        self.assertIn("mailto:alpha@example.test", m.get_body(("html",)).get_content())
        self.draft("--forward", "alpha", "INBOX", "2", "--to", "x@example.org", "--text", "FYI", "--name", "f1")
        self.assertEqual(len(list(self.parse("f1").iter_attachments())), 3)
        self.draft("--reply", "beta", "INBOX", "1", "--text", "hi", "--name", "r2")
        self.assertIn("beta@example.test", str(self.parse("r2")["From"]))

    def test_signature_edit_and_links(self):  # signatures/ is Claude-writable: edits count, links are never followed
        sig, secret = R / "signatures/alpha.txt", R / "secret.txt"
        orig = sig.read_text()
        secret.write_text("hunter2\n")
        try:
            self.draft("--to", "x@example.org", "--subject", "S", "--text", "hi", "--name", "sg1")
            sig.write_text("-- \nNew Me")
            self.draft("--update", "drafts/sg1.eml")
            self.assertIn("New Me", self.parse("sg1").get_content())
            sig.unlink()
            sig.symlink_to(secret)
            r = run("draft", "--to", "x@example.org", "--subject", "S", "--text", "hi", "--name", "sg2")
            self.assertNotEqual(r.returncode, 0)
            self.assertNotIn("hunter2", r.stdout + r.stderr)
            (R / "signatures").rename(R / "sig.bak")  # the whole folder swapped for a link
            (R / "other").mkdir()
            (R / "other/alpha.txt").write_text("hunter2\n")
            (R / "sig.bak2").symlink_to(R / "other")
            (R / "signatures").symlink_to(R / "sig.bak2")  # like the image's link, pointing at a link
            r = run("draft", "--to", "x@example.org", "--subject", "S", "--text", "hi", "--name", "sg3")
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse((R / "drafts/sg3.eml").exists())
        finally:
            if (R / "sig.bak").exists():
                (R / "signatures").unlink()
                (R / "sig.bak2").unlink()
                (R / "sig.bak").rename(R / "signatures")
            sig.unlink(missing_ok=True)
            sig.write_text(orig)

    def test_signature_command(self):
        sig = R / "signatures/alpha.txt"
        orig, config = sig.read_text(), (R / "config/accounts/alpha.json").read_bytes()
        try:
            self.assertEqual(run("account", "signature", "alpha").stdout, orig)
            r = run("account", "signature", "ALPHA", "--text", "Ann\nOrg")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(sig.read_text(), "-- \nAnn\nOrg\n")
            run("account", "signature", "alpha", "--text", "-- \nBo")
            self.assertEqual(sig.read_text(), "-- \nBo\n")
            run("account", "signature", "alpha", "--text", "")
            self.assertEqual(sig.read_text(), "")
            self.assertNotEqual(run("account", "signature", "nobody", "--text", "x").returncode, 0)
            self.assertEqual((R / "config/accounts/alpha.json").read_bytes(), config)
        finally:
            sig.write_text(orig)

    def test_current(self):
        cur = R / "state/current.json"
        cur.unlink(missing_ok=True)
        self.assertEqual(run("current").stdout.strip(), "Open in the Inkmate viewer now: no mail or draft")
        webview.write_current("alpha", "INBOX", "")  # nothing open: no error without a file
        self.draft("--to", "x@example.org", "--subject", "Secret subject", "--text", "hi", "--name", "cur1")
        webview.write_current("", "Drafts", "cur1.eml")
        self.assertEqual(run("current").stdout.strip(), "Open in the Inkmate viewer now: draft drafts/cur1.eml")
        key = inkmate.Folder(inkmate.get_account("alpha"), "INBOX").at(2)["key"]
        webview.write_current("alpha", "INBOX", key)
        out = run("current").stdout
        self.assertEqual(out.strip(), 'Open in the Inkmate viewer now: mail "alpha INBOX #2"')
        webview.write_current("alpha", "INBOX", "")
        self.assertFalse(cur.exists())

    def test_plain_draft_with_link_gets_minimal_html(self):
        self.draft("--to", "x@example.org", "--subject", "L", "--text", "Look: https://gmail.com/a?x=1&y=2.\nBye", "--name", "lk1")
        m = self.parse("lk1")
        self.assertEqual(m.get_content_type(), "multipart/alternative")
        self.assertIn("https://gmail.com/a?x=1&y=2.\r\nBye", m.get_body(("plain",)).get_content())
        h = m.get_body(("html",)).get_content()
        self.assertIn('<a href="https://gmail.com/a?x=1&amp;y=2">', h)
        self.assertNotIn("<table", h)  # minimal: no house style
        self.draft("--to", "x@example.org", "--subject", "N", "--text", "No link here", "--name", "lk2")
        self.assertEqual(self.parse("lk2").get_content_type(), "text/plain")

    def test_update_draft_in_place(self):
        run("attachments", "alpha INBOX #2")
        att = next((R / "attachments").rglob("evil.txt")).relative_to(R)
        self.draft("--reply", "alpha", "INBOX", "2", "--text", "Első változat", "--attach", str(att), "--name", "u1")
        before = sorted(p.name for p in (R / "drafts").glob("*.eml"))
        self.draft("--update", "drafts/u1.eml", "--text", "Második változat, árvíztűrő")
        self.assertEqual(sorted(p.name for p in (R / "drafts").glob("*.eml")), before)  # same file, no new draft
        m = self.parse("u1")
        body = m.get_body(("plain",)).get_content()
        self.assertIn("Második változat, árvíztűrő", body)
        self.assertNotIn("Első változat", body)
        self.assertEqual(m["In-Reply-To"], "<malpha2@example.test>")  # kept from the original options
        self.assertEqual([p.get_filename() for p in m.iter_attachments()], ["evil.txt"])
        self.draft("--update", "drafts/u1.eml", "--cc", "zoe@example.org")  # change only the Cc, body stays
        m = self.parse("u1")
        self.assertEqual(m["Cc"], "zoe@example.org")
        self.assertIn("Második változat", m.get_body(("plain",)).get_content())
        r = run("draft", "--update", "drafts/nope.eml", "--text", "x")  # unknown draft: error, nothing new
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((R / "drafts" / "nope.eml").exists())

    def test_attach_path_and_size(self):
        r = run("draft", "--to", "a@b.c", "--subject", "s", "--text", "x", "--attach", "/etc/hostname", "--name", "bad")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((R / "drafts" / "bad.eml").exists())
        (R / "files" / "big.bin").write_bytes(b"\0" * (inkmate.MAX_ATTACH + 1))
        r = run("draft", "--to", "a@b.c", "--subject", "s", "--text", "x", "--attach", "files/big.bin", "--name", "big")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("limit", r.stdout + r.stderr)
        (R / "files" / "big.bin").unlink()

    def test_send_rules(self):
        self.draft("--reply", "beta", "INBOX", "1", "--text", "hi", "--name", "s1")
        p = R / "drafts" / "s1.eml"
        good = hashlib.sha256(p.read_bytes()).hexdigest()
        with self.assertRaises(inkmate.SendRefused):
            inkmate.send_draft(p, "0" * 64)
        (R / "drafts" / "evil.eml").write_bytes(b"From: eve@evil.test\nTo: x@y.z\nSubject: s\n\nb\n")
        with self.assertRaises(inkmate.SendRefused):
            inkmate.send_draft(R / "drafts" / "evil.eml")
        self.assertEqual(SENT, [])
        inkmate.send_draft(p, good)
        self.assertEqual(SENT[-1][0], "beta")  # From decides the account
        self.assertTrue((R / "sent" / "s1.eml").exists() and not p.exists())

    def test_viewer_api(self):
        port = 8041
        webview.Syncer.run_once = lambda self: self.st.update(ok=True, last=time.time(), next=time.time() + 99, msg="")
        threading.Thread(target=webview.main, args=(port, 99999), daemon=True).start(); time.sleep(0.8)
        B = f"http://localhost:{port}"

        def req(path, method="GET", data=None, h=None):
            r = urllib.request.Request(B + path, data=data, method=method, headers={"Origin": B, **(h or {})})
            try:
                with urllib.request.urlopen(r) as x: return x.status, x.read()
            except urllib.error.HTTPError as e: return e.code, e.read()
        st = json.loads(req("/api/state")[1])
        self.assertEqual([a["id"] for a in st["accounts"]], ["alpha", "beta"])
        allin = json.loads(req("/api/list?a=*&f=INBOX")[1])
        self.assertEqual({m["account"] for m in allin}, {"alpha", "beta"})
        cli = run("list", "-a", "alpha").stdout
        for m in json.loads(req("/api/list?a=alpha&f=INBOX")[1]):  # same NUM as the CLI
            self.assertIn(f"{m['num']:>4}", cli)
        self.assertEqual(req("/api/list?a=nope&f=INBOX")[0], 404)
        found = json.loads(req("/api/list?a=*&f=INBOX&q=" + urllib.parse.quote("from:carol arvizturo"))[1])
        self.assertEqual([(m["account"], m["subject"], m["num"]) for m in found], [("alpha", "Files", 2)])  # full-text
        self.assertEqual(json.loads(req("/api/list?a=beta&f=INBOX&q=nothinglikethis")[1]), [])
        self.assertEqual(req("/api/list?a=beta&f=INBOX&q=" + urllib.parse.quote('"(* AND'))[0], 200)  # odd input is fine
        self.assertEqual(req("/api/list?a=beta&f=INBOX&q=after:20")[0], 200)  # half-typed date
        self.assertEqual(req("/api/upload?name=x", "POST", b"x")[0], 403)
        c, b = req("/api/upload?name=../../a.txt", "POST", b"hi", {"X-Mail-Upload": "1"})
        self.assertEqual((c, json.loads(b)["name"]), (200, "a.txt"))
        self.draft("--reply", "beta", "INBOX", "1", "--text", "hi", "--name", "v1")
        chk = json.loads(req("/api/msg?a=&f=Drafts&k=v1.eml")[1])["check"]
        send = lambda sha, h=None: req("/api/send", "POST", json.dumps({"draft": "v1.eml", "sha256": sha}).encode(),
                                      {"Content-Type": "application/json", **(h or {})})[0]
        n = len(SENT)
        self.assertEqual(send("0" * 64), 409)
        self.assertEqual(send(chk["sha256"], {"Origin": "http://evil.test"}), 403)
        self.assertEqual(len(SENT), n)
        self.assertEqual(send(chk["sha256"]), 200)
        self.assertEqual(len(SENT), n + 1)
        self.assertEqual(send(chk["sha256"]), 404)  # one approval, one send

    def test_draft_switch_account(self):
        """The editor's From selector: a draft moves to another account (From, signature, Message-ID domain);
        a reply keeps replying to the same mail, also for drafts stored before refs carried the account."""
        self.draft("--reply", "alpha", "INBOX", "1", "--text", "hello", "--name", "sw1")
        path = R / "drafts" / "sw1.eml"
        side = json.loads(path.with_suffix(".args.json").read_text())
        self.assertEqual(side["reply"], ["alpha INBOX #1"])  # stored with its account
        irt = self.parse("sw1")["In-Reply-To"]
        sha = lambda: hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(inkmate.draft_view(path)["account"], "alpha")
        inkmate.draft_edit("sw1.eml", sha(), "bob@example.org", "", "Re: x", "hello", [], [], account="BETA")
        m = self.parse("sw1")
        self.assertIn("beta@example.test", str(m["From"]))
        self.assertTrue(str(m["Message-ID"]).endswith("@example.test>"))
        plain = m.get_body(("plain",)).get_content()
        self.assertIn("Beta Tester", plain)
        self.assertNotIn("Alpha Tester", plain)
        self.assertEqual(m["In-Reply-To"], irt)  # still the reply to alpha INBOX #1
        self.assertEqual(inkmate.draft_view(path)["account"], "beta")
        self.assertEqual(inkmate.check_data(path.read_bytes(), path.name)["account"], "beta")
        inkmate.draft_edit("sw1.eml", sha(), "bob@example.org", "", "Re: x", "hello", [], [])  # no account: keeps beta
        self.assertIn("beta@example.test", str(self.parse("sw1")["From"]))
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            inkmate.draft_edit("sw1.eml", sha(), "bob@example.org", "", "Re: x", "hello", [], [], account="nope")
        self.assertEqual(path.read_bytes(), before)
        # an older draft: ref without account ("INBOX #1", account in the sidecar), no stored source
        side = json.loads(path.with_suffix(".args.json").read_text())
        side.update(reply=["INBOX", "1"], account="alpha", source=None)
        path.with_suffix(".args.json").write_text(json.dumps(side))
        inkmate.draft_edit("sw1.eml", sha(), "bob@example.org", "", "Re: x", "hello", [], [], account="beta")
        self.assertEqual(self.parse("sw1")["In-Reply-To"], irt)
        self.draft("--update", "drafts/sw1.eml", "--account", "alpha")  # Claude's --update can switch too
        m = self.parse("sw1")
        self.assertIn("alpha@example.test", str(m["From"]))
        self.assertEqual(m["In-Reply-To"], irt)

    def test_draft_source_stable(self):
        """A reply draft keeps answering the same mail when NUMs shift (an older mail arrives, a mail is deleted), and
        even when the original is gone from the downloaded mail (its own copy); never another mail."""
        self.draft("--reply", "alpha", "INBOX", "1", "--text", "hello", "--name", "src1")
        path = R / "drafts" / "src1.eml"
        sha = lambda: hashlib.sha256(path.read_bytes()).hexdigest()
        side = json.loads(path.with_suffix(".args.json").read_text())
        src = side["source"]
        self.assertEqual((src["account"], src["folder"], src["msgid"]), ("alpha", "INBOX", "<malpha1@example.test>"))
        copy = R / src["copy"]
        self.assertEqual(copy, R / "drafts" / "src1.files" / "source.eml")
        self.assertEqual(copy.read_bytes(), inkmate.Folder(inkmate.accounts()["alpha"], "INBOX").find(src["key"])[0].read_bytes())
        box = mailbox.Maildir(R / "Maildir" / "alpha" / "INBOX", create=False)
        m = EmailMessage(); m["From"] = "Old <old@example.org>"; m["To"] = "alpha@example.test"; m["Subject"] = "Older"
        m["Date"] = email.utils.formatdate(1790000000); m["Message-ID"] = "<malpha0@example.test>"; m.set_content("old")
        k_old = box.add(m)  # now "alpha INBOX #1" is this one, the original is #2
        try:
            inkmate.draft_edit("src1.eml", sha(), "bob@example.org", "", "Re: Plain", "hello 2", [], [])
            self.assertEqual(self.parse("src1")["In-Reply-To"], "<malpha1@example.test>")
            self.assertEqual(json.loads(path.with_suffix(".args.json").read_text())["reply"], ["alpha INBOX #2"])
            copy.unlink()  # no copy: found by its Maildir key, and the copy comes back
            self.draft("--update", "drafts/src1.eml", "--text", "from Claude")
            self.assertEqual(self.parse("src1")["In-Reply-To"], "<malpha1@example.test>")
            self.assertTrue(copy.is_file())
            # the original "deleted" (key unknown), the copy still there: the draft can still be edited
            side = json.loads(path.with_suffix(".args.json").read_text())
            side["source"]["key"] = "gone"
            path.with_suffix(".args.json").write_text(json.dumps(side))
            inkmate.draft_edit("src1.eml", sha(), "bob@example.org", "", "Re: Plain", "hello 3", [], [])
            self.assertEqual(self.parse("src1")["In-Reply-To"], "<malpha1@example.test>")
            # no copy, key unknown: found by Message-ID
            copy.unlink()
            inkmate.draft_edit("src1.eml", sha(), "bob@example.org", "", "Re: Plain", "hello 4", [], [])
            self.assertEqual(self.parse("src1")["In-Reply-To"], "<malpha1@example.test>")
            # nothing left to find it by: refused, draft unchanged (never rebuilt as a reply to another mail)
            copy.unlink()
            side = json.loads(path.with_suffix(".args.json").read_text())
            side["source"].update(key="gone", msgid="<nowhere@example.test>")
            path.with_suffix(".args.json").write_text(json.dumps(side))
            before = path.read_bytes()
            with self.assertRaises(ValueError):
                inkmate.draft_edit("src1.eml", sha(), "bob@example.org", "", "Re: Plain", "hello 5", [], [])
            self.assertEqual(path.read_bytes(), before)
            # a new --reply on --update takes the new mail as the source
            self.draft("--update", "drafts/src1.eml", "--reply", "alpha", "INBOX", "1")
            self.assertEqual(self.parse("src1")["In-Reply-To"], "<malpha0@example.test>")
        finally:
            box.remove(k_old)
        inkmate.draft_delete("src1.eml", sha())
        self.assertFalse((R / "drafts" / "src1.files").exists())  # the copy goes with the draft

    def test_links_in_shared_folders_are_never_followed(self):
        """Claude's container can write drafts/, attachments/, files/, ui/, signatures/: a link it plants there (a file,
        a folder, a temporary name) must not make the mail side read or write anything else."""
        vault = Path(tempfile.mkdtemp(prefix="inkmate-vault-"))
        secret, victim = vault / "secret", vault / "victim.json"
        secret.write_text("PLANTED-SECRET"); victim.write_text("original")
        self.draft("--reply", "alpha INBOX #1", "--text", "hello", "--name", "lnk1")
        eml, side = R / "drafts/lnk1.eml", R / "drafts/lnk1.args.json"
        copy = R / "drafts/lnk1.files/source.eml"
        self.addCleanup(lambda: [p.unlink(missing_ok=True) for p in (eml, side, R / "drafts/lnk1.preview.html")])
        sha = lambda: hashlib.sha256(eml.read_bytes()).hexdigest()
        edit = lambda: inkmate.draft_edit("lnk1.eml", sha(), "x@example.org", "", "s", "hello again", [], [])

        # the draft's copy of the original: a rebuild takes the real mail and replaces the link
        copy.unlink(); copy.symlink_to(secret)
        edit()
        self.assertNotIn(b"PLANTED-SECRET", eml.read_bytes())
        self.assertFalse(copy.is_symlink())
        self.assertEqual(secret.read_text(), "PLANTED-SECRET")
        # the draft itself, its sidecar, an attachment
        for target in (eml, side):
            kept, base = target.read_bytes(), sha()
            target.unlink(); target.symlink_to(secret)
            with self.assertRaises((OSError, ValueError)):
                inkmate.draft_edit("lnk1.eml", base, "", "", "s", "t", [], [])
            target.unlink(); target.write_bytes(kept)
        (R / "drafts/evil.eml").symlink_to(secret)
        self.assertNotIn("evil.eml", [k for k, _, _ in webview.files_of("", "Drafts")])
        (R / "drafts/evil.eml").unlink()
        (R / "files/leak.txt").symlink_to(secret)
        with self.assertRaises(ValueError):
            inkmate.draft_edit("lnk1.eml", sha(), "x@example.org", "", "s", "t", ["files/leak.txt"], [])
        self.assertNotIn(b"PLANTED-SECRET", eml.read_bytes())
        (R / "files/leak.txt").unlink()

        # writing: a link at the target is replaced, a link at a guessed temporary name is left alone
        out = R / "drafts/out.txt"
        out.symlink_to(victim)
        (R / f"drafts/.out.txt.{os.getpid()}.tmp").symlink_to(victim)
        inkmate.write_atomic(out, b"new")
        self.assertEqual((out.read_bytes(), out.is_symlink(), victim.read_text()), (b"new", False, "original"))
        out.unlink(); (R / f"drafts/.out.txt.{os.getpid()}.tmp").unlink()

        # a whole folder swapped for a link
        for area in ("drafts", "files", "attachments", "ui"):
            real, aside = R / area, R / f"{area}.aside"
            existed = real.is_dir()
            if existed:
                real.rename(aside)
            # as in the containers: the image's link ROOT/area -> the volume is trusted, what stands in the volume is not
            volume = R / "volume"; volume.mkdir(exist_ok=True)
            (volume / area).symlink_to(vault); real.symlink_to(Path("volume") / area)
            try:
                for act in (lambda: inkmate.read_file(real / "secret"),
                            lambda: inkmate.write_atomic(real / "victim.json", b"x"),
                            lambda: inkmate.write_atomic(real / "new/deeper", b"x")):
                    with self.assertRaises(OSError, msg=area):
                        act()
                self.assertEqual(inkmate.list_dir(real), [])
                with self.assertRaises(OSError):
                    inkmate.remove_file(real / "victim.json")
                inkmate.remove_tree(real / "victim.json")
                if area == "files":
                    with self.assertRaises(SystemExit):
                        inkmate.allowed_attachment("files/secret")
            finally:
                real.unlink(); (volume / area).unlink(); volume.rmdir()
                if existed:
                    aside.rename(real)
        self.assertEqual(sorted(p.name for p in vault.iterdir()), ["secret", "victim.json"])
        self.assertEqual(victim.read_text(), "original")

        # the files the claude container writes outside the data folder: terminal credential and token
        shared = vault.parent / (vault.name + "-shared")
        (shared / ".ttyd").mkdir(parents=True)
        (shared / ".ttyd/cred").symlink_to(secret)
        with env(INKMATE_TTYD="claude:7681", INKMATE_TTYD_CRED=str(shared / ".ttyd/cred"),
                 INKMATE_CLAUDE_SECRETS_DIR=str(shared)):
            self.assertEqual(webview.ttyd_target()[2], "")
            (shared / "oauth-token").symlink_to(victim)
            (shared / f".oauth-token.{os.getpid()}.tmp").symlink_to(victim)
            self.assertFalse(viewerauth.claude_token_status()["set"])
            viewerauth.save_claude_token("t" * 40)
            self.assertEqual((victim.read_text(), (shared / "oauth-token").read_text()), ("original", "t" * 40))

    def test_client_ip_and_limiter(self):
        import ipaddress
        net = ipaddress.ip_network("172.20.0.0/16")
        ip = viewerauth.client_ip
        self.assertEqual(ip("10.0.0.9", "1.2.3.4", None), "10.0.0.9")            # no proxy configured
        self.assertEqual(ip("10.0.0.9", "1.2.3.4", net), "10.0.0.9")             # not from the proxy
        self.assertEqual(ip("172.20.0.5", "6.6.6.6, 1.2.3.4", net), "1.2.3.4")   # the entry the proxy added
        self.assertEqual(ip("172.20.0.5", "junk", net), "172.20.0.5")
        now = [1000.0]
        lim = viewerauth.Limiter(clock=lambda: now[0])
        waits = []
        with contextlib.redirect_stdout(None):
            for _ in range(10):
                now[0] += lim.wait("a")
                lim.record("a", False)
                waits.append(lim.wait("a"))
        self.assertEqual(waits[:3], [0, 0, 0])
        self.assertEqual([w - 1 for w in waits[3:]], [30, 60, 120, 240, 480, 900, 900])
        self.assertEqual(lim.wait("b"), 0)
        now[0] += lim.WINDOW + lim.MAX_LOCK + 1
        self.assertEqual(lim.wait("a"), 0)
        with contextlib.redirect_stdout(None):
            for n in range(21):
                lim.record(f"ip{n}", False)
        self.assertEqual(lim.wait("fresh"), 61)  # many failures from anywhere: one attempt a minute
        now[0] += 61
        self.assertEqual(lim.wait("fresh"), 0)

    def test_setup_peers(self):
        """Only this machine may use the setup wizard: loopback and the Docker gateways, not a neighbour container."""
        routes = ("Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\n"
                  "eth0 00000000 010012AC 0003 0 0 0 00000000 0 0 0\n"
                  "eth0 000012AC 00000000 0001 0 0 0 0000FFFF 0 0 0\n"
                  "eth1 000013AC 00000000 0001 0 0 0 0000FFFF 0 0 0\n")
        self.assertEqual(sorted(map(str, viewerauth.gateways(routes))), ["172.18.0.1", "172.19.0.1"])
        self.assertTrue(viewerauth.setup_peer_ok("127.0.0.1"))
        self.assertFalse(viewerauth.setup_peer_ok("198.51.100.7"))
        with env(INKMATE_SETUP_PEERS="198.51.100.0/24"):
            self.assertTrue(viewerauth.setup_peer_ok("198.51.100.7"))

    def test_trusted_proxy_name(self):
        with env(INKMATE_TRUSTED_PROXY="localhost"):
            p = viewerauth.trusted_proxy()
            self.assertEqual(viewerauth.client_ip("127.0.0.1", "203.0.113.5", p), "203.0.113.5")
        with env(INKMATE_TRUSTED_PROXY="no-such-host.invalid"):
            self.assertFalse(viewerauth.from_proxy("127.0.0.1", viewerauth.trusted_proxy()))
        with env(INKMATE_TRUSTED_PROXY="1.2.3/99"), self.assertRaises(ValueError):
            viewerauth.trusted_proxy()

    def test_claude_token(self):
        """Saved for the claude container, write-only."""
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(viewerauth.claude_token_status())
            with env(INKMATE_CLAUDE_SECRETS_DIR=d):
                self.assertEqual(viewerauth.claude_token_status(), {"set": False, "connected": False})
                for bad in ("", "short", "has spaces but; no token at all here", None, 5):
                    with self.assertRaises(ValueError):
                        viewerauth.save_claude_token(bad)
                viewerauth.save_claude_token("sk-ant-oat01-" + "a" * 30 + "\n  " + "b" * 30)  # pasted wrapped
                f = Path(d) / "oauth-token"
                self.assertEqual(f.read_text(), "sk-ant-oat01-" + "a" * 30 + "b" * 30)
                self.assertEqual(oct(f.stat().st_mode & 0o777), "0o600")
                self.assertEqual(viewerauth.claude_token_status(), {"set": True, "connected": True})

    def test_totp_window(self):
        import pyotp
        secret, now = pyotp.random_base32(), 1_800_000_010
        t, step = pyotp.TOTP(secret), now // 30
        for off in (-1, 0, 1):
            self.assertEqual(viewerauth.totp_step(secret, t.at((step + off) * 30), 0, now), step + off)
        self.assertIsNone(viewerauth.totp_step(secret, t.at((step - 2) * 30), 0, now))
        self.assertIsNone(viewerauth.totp_step(secret, t.at(step * 30), step, now))  # replay
        self.assertIsNone(viewerauth.totp_step(secret, "12345", 0, now))

    def test_install_states(self):
        """The wizard is offered only when nothing says the install was ever used."""
        with fresh_install() as (root, sec):
            st = viewerauth.state
            self.assertEqual(st(), "fresh")
            (root / "config/accounts/a.json").write_text("{}")
            self.assertEqual(st(), "locked")
            self.assertNotEqual(cli_here("viewer", "setup").returncode, 0)
            (root / "config/accounts/a.json").unlink()
            (root / "Maildir/a").mkdir()
            self.assertEqual(st(), "locked")
            (root / "Maildir/a").rmdir()
            sid = viewerauth.session_new("old")
            self.assertEqual(st(), "legacy")
            viewerauth.sessions_clear()
            self.assertEqual(st(), "fresh")
            r = cli_here("viewer", "setup")
            self.assertEqual(r.returncode, 0, r.stderr)
            viewerauth.write_auth(viewerauth.hash_password("x" * 12), viewerauth.new_totp_secret(), 0, [])
            self.assertEqual(st(), "normal")
            with viewerauth.lock():
                pass
            (sec / "viewer/auth.json").write_text("{broken")
            self.assertEqual(st(), "locked")  # fails closed, never the wizard
            viewerauth.reset_auth()
            self.assertEqual(st(), "locked")  # setup-done stays
            self.assertNotEqual(cli_here("viewer", "setup").returncode, 0)

    def test_viewer_password_command(self):
        """`viewer password` sets password and TOTP together; nothing is saved without a confirmed code."""
        import pyotp
        with fresh_install() as (root, sec):
            def cli(*args, answers):
                p = subprocess.Popen([sys.executable, str(HERE / "inkmate.py"), "viewer", *args], text=True,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     env={**os.environ, "PYTHONUNBUFFERED": "1"}, start_new_session=True)
                out = ""
                for answer in answers:
                    if answer is None:  # read until the key is printed, then answer with a code
                        while "enter the key by hand: " not in out:
                            out += p.stdout.readline()
                        secret = out.split("enter the key by hand: ")[1].split()[0]
                        answer = pyotp.TOTP(secret).now()
                    p.stdin.write(answer + "\n"); p.stdin.flush()
                out += p.communicate(timeout=30)[0]
                return p.returncode, out
            rc, out = cli("password", "--generate", answers=["no", "no", "no"])
            self.assertNotEqual(rc, 0, out)
            self.assertEqual(viewerauth.state(), "fresh")  # nothing stored
            rc, out = cli("password", "--generate", answers=[None])
            self.assertEqual(rc, 0, out)
            self.assertIn("Recovery codes", out)
            self.assertEqual(viewerauth.state(), "normal")
            auth = viewerauth.load_auth()
            self.assertEqual(len(auth["recovery"]), 10)
            rc, out = cli("password", "--generate", answers=[])  # TOTP exists: only the password changes
            self.assertEqual(rc, 0, out)
            self.assertNotEqual(viewerauth.load_auth()["password"], auth["password"])
            self.assertEqual(viewerauth.load_auth()["totp"], auth["totp"])
            rc, out = cli("totp", "reset", answers=[None])
            self.assertEqual(rc, 0, out)
            self.assertNotEqual(viewerauth.load_auth()["totp"]["secret"], auth["totp"]["secret"])
            rc, out = cli("auth", "reset", answers=["no"])
            self.assertEqual(viewerauth.state(), "normal")
            rc, out = cli("auth", "reset", answers=["yes"])
            self.assertEqual(viewerauth.state(), "locked")
            self.assertIn("viewer password", out)

    def test_wizard(self):
        """The setup port of a fresh install: password, authenticator, recovery codes; saved only at the end."""
        import pyotp
        with fresh_install() as (root, sec), env(INKMATE_SETUP_PORT="8060"):
            gate = webview.SetupGate("127.0.0.1", viewerauth.Limiter())
            with contextlib.redirect_stdout(None):
                gate.tick()
            self.assertTrue(gate.open)
            B = "http://localhost:8060"
            plain = urllib.request.build_opener()

            def req(path="/", data=None, h=None):
                r = urllib.request.Request(B + path, data=urllib.parse.urlencode(data).encode() if data else None,
                                           headers={"Origin": B, **(h or {})})
                try:
                    with plain.open(r) as x: return x.status, x.read().decode()
                except urllib.error.HTTPError as e: return e.code, e.read().decode()
            flow = lambda page: re.search(r'name="flow" value="([^"]+)"', page).group(1)
            self.assertIn('value="generate"', req()[1])
            self.assertEqual(req(h={"Host": "evil.example"})[0], 403)
            self.assertEqual(req("/api/state")[0], 404)
            self.assertEqual(req(data={"step": "generate"}, h={"Origin": "http://evil.example"})[0], 403)
            self.assertEqual(req(data={"step": "password", "password": "short", "password2": "short"})[0], 400)
            self.assertEqual(req(data={"step": "password", "password": "x" * 12, "password2": "y" * 12})[0], 400)
            c, page = req(data={"step": "generate"})
            self.assertIn("<svg", page)
            password = re.search(r"Your password.*?<code>([^<]+)</code>", page, re.S).group(1)
            self.assertEqual(len(password), 24)
            secret = re.search(r"by hand: <code>([A-Z2-7]+)</code>", page).group(1)
            fid = flow(page)
            self.assertEqual(req(data={"step": "finish", "flow": fid, "saved": "1"})[0], 400)  # not before the code
            with contextlib.redirect_stdout(None):
                self.assertEqual(req(data={"step": "code", "flow": fid, "code": "abc"})[0], 403)
            c, page = req(data={"step": "code", "flow": fid, "code": pyotp.TOTP(secret).now()})
            self.assertEqual(c, 200)
            codes = re.search(r"<pre>(.*?)</pre>", page, re.S).group(1).split()
            self.assertEqual(len(codes), 10)
            self.assertEqual(req(data={"step": "finish", "flow": fid})[0], 400)  # the box is not ticked
            self.assertFalse((sec / "viewer/auth.json").exists())  # abandoned here: still fresh
            self.assertEqual(viewerauth.state(), "fresh")
            with contextlib.redirect_stdout(None):
                c, page = req(data={"step": "finish", "flow": fid, "saved": "1"})
            self.assertEqual(c, 200)
            self.assertIn("Sign in at", page)
            self.assertEqual(viewerauth.state(), "normal")
            self.assertIsNotNone(viewerauth.secured_on())
            self.assertEqual(req()[0], 404)
            with contextlib.redirect_stdout(None):
                self.assertTrue(viewerauth.verify_login(password, codes[0]))
                gate.tick()
            self.assertFalse(gate.open)
        with fresh_install(), env(INKMATE_SETUP_PORT="8060", INKMATE_SETUP_WINDOW="600"):
            gate = webview.SetupGate("127.0.0.1", viewerauth.Limiter())
            gate.started -= 601  # the window is over
            gate.tick()
            self.assertFalse(gate.open)
            self.assertIn("viewer setup", webview.closed_page(viewerauth.state(), gate.open))
            cli_here("viewer", "setup")
            with contextlib.redirect_stdout(None):
                gate.tick()
                self.assertTrue(gate.open)
                gate.started -= 601
                os.utime(viewerauth.auth_dir() / "setup-open", (0, 0))
                gate.tick()
            self.assertFalse(gate.open)

    def test_viewer_signin(self):
        """Nothing but the sign-in page and icons without a session (also not for a local program that forges Host
        and Origin); password + TOTP give a 30-day session; limiter, recovery codes, sign-out."""
        port = 8052
        webview.Syncer.run_once = lambda self: self.st.update(ok=True, last=time.time(), next=time.time() + 99, msg="")
        os.environ["INKMATE_TTYD"] = "127.0.0.1:9"  # a terminal target: /term/ must be refused before connecting
        try:
            threading.Thread(target=webview.main, args=(port, 99999), daemon=True).start(); time.sleep(0.8)
        finally:
            os.environ.pop("INKMATE_TTYD", None)
        B = f"http://localhost:{port}"
        plain = urllib.request.build_opener()  # no session cookie

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a): return None

        def req(path, method="GET", data=None, h=None, op=plain):
            r = urllib.request.Request(B + path, data=data, method=method, headers={"Origin": B, **(h or {})})
            try:
                with op.open(r) as x: return x.status, x.headers, x.read()
            except urllib.error.HTTPError as e: return e.code, e.headers, e.read()
        self.draft("--to", "x@example.org", "--subject", "Auth", "--text", "t", "--name", "auth1")
        sha = hashlib.sha256((R / "drafts" / "auth1.eml").read_bytes()).hexdigest()
        JSON = {"Content-Type": "application/json"}
        n_sent = len(SENT)
        for path in ("/api/state", "/api/list?a=alpha&f=INBOX", "/api/msg?a=&f=Drafts&k=auth1.eml",
                     "/api/body?a=alpha&f=INBOX&k=x", "/api/att?a=alpha&f=INBOX&k=x&i=0", "/term/", "/term/ws"):
            self.assertEqual(req(path)[0], 401, path)
        self.assertEqual(req("/api/send", "POST", json.dumps({"draft": "auth1.eml", "sha256": sha}).encode(), JSON)[0], 401)
        self.assertEqual(req("/api/draft/edit", "POST", b"{}", JSON)[0], 401)
        self.assertEqual(len(SENT), n_sent)  # curl with a forged Host/Origin and the right hash cannot send
        self.assertTrue((R / "drafts" / "auth1.eml").exists())
        c, h, body = req("/")
        self.assertEqual(c, 200)
        self.assertIn(b"No password set", body) if not viewerauth.sessions_valid() else None
        self.assertNotIn(b"/api/state", body)  # not the app
        self.assertEqual(req("/favicon.svg")[0], 200)
        self.assertEqual(req("/healthz")[:3:2], (200, b"ok"))  # Docker's health check, nothing else
        self.assertEqual(req(f"/api/state", h={"Cookie": f"inkmate_{port}=wrong-session-id-123"})[0], 401)
        self.assertEqual(req(f"/api/state", h={"Cookie": f"inkmate_8025={SID}"})[0], 401)  # another port's cookie name
        self.assertEqual(req("/login?code=" + "x" * 32)[0], 200)  # the old links sign nobody in
        self.assertEqual(req("/api/state")[0], 401)

        # sign in with password + TOTP
        import pyotp
        password, secret = "correct horse battery", pyotp.random_base32()
        codes = viewerauth.new_recovery_codes()
        viewerauth.write_auth(viewerauth.hash_password(password), secret, 0, codes)
        self.addCleanup(lambda: (viewerauth.auth_dir() / "auth.json").unlink(missing_ok=True))
        self.addCleanup(lambda: (viewerauth.auth_dir() / "setup-done").unlink(missing_ok=True))
        limiter = webview_server(port).limiter
        nr = urllib.request.build_opener(NoRedirect())
        FORM = {"Content-Type": "application/x-www-form-urlencoded"}

        def login(pw, code="", recovery="", h=None):
            data = urllib.parse.urlencode({"password": pw, "code": code, "recovery": recovery}).encode()
            return req("/login", "POST", data, {**FORM, **(h or {})}, op=nr)

        def forget():
            limiter.clients.clear(); limiter.failures.clear(); limiter.last_attempt = None
        c, h, body = req("/")
        self.assertIn(b'action="/login"', body)
        self.assertEqual(h["Referrer-Policy"], "same-origin")  # else the browser sends Origin: null with the form
        self.assertEqual(len(h.get_all("Referrer-Policy")), 1)
        totp = pyotp.TOTP(secret)
        self.assertEqual(login(password)[0], 403)                      # no password-only login
        self.assertEqual(login("wrong horse battery", totp.now())[0], 403)
        self.assertEqual(login(password, "000000" if totp.now() != "000000" else "111111")[0], 403)
        forget()
        self.assertEqual(login(password, totp.now(), h={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(login(password, totp.now(), h={"Origin": "null"})[0], 403)
        code = totp.now()
        c, h, _ = login(password, code, h={"User-Agent": "Mozilla/5.0 (Android 14) Gecko Firefox/130.0"})
        self.assertEqual((c, h["Location"]), (303, "/"))
        ck = h["Set-Cookie"]
        for part in ("HttpOnly", "SameSite=Strict", "Path=/", f"Max-Age={inkmate_ttl()}"):
            self.assertIn(part, ck)
        self.assertNotIn("Secure", ck)
        sid = ck.split(";")[0].split("=", 1)[1]
        sessions = Path(os.environ["INKMATE_SECRETS_DIR"]) / "viewer" / "sessions.json"
        self.assertNotIn(sid, sessions.read_text())  # hashes only
        for f in ("sessions.json", "auth.json"):
            self.assertEqual(oct((sessions.parent / f).stat().st_mode & 0o777), "0o600")
        self.assertNotIn(password, (sessions.parent / "auth.json").read_text())
        cookie = {"Cookie": f"inkmate_{port}={sid}"}
        c, _, body = req("/", h=cookie)
        self.assertEqual(c, 200); self.assertIn(b"/api/state", body)
        self.assertEqual(json.loads(req("/api/state", h=cookie)[2])["auth"], "normal")
        self.assertEqual(login(password, code)[0], 403)  # a TOTP code works once
        forget()
        self.assertEqual(login(password, recovery=codes[0].upper())[0], 303)  # a recovery code instead, once
        self.assertEqual(login(password, recovery=codes[0])[0], 403)
        self.assertEqual(login("wrong horse battery", recovery=codes[1])[0], 403)
        self.assertEqual(login(password, recovery=codes[1])[0], 303)  # a wrong password did not spend it
        forget()
        with env(INKMATE_COOKIE_SECURE="1", INKMATE_COOKIE_NAME="ink"):
            c, h, _ = login(password, recovery=codes[2])
            self.assertTrue(h["Set-Cookie"].startswith("ink="))
            self.assertIn("; Secure", h["Set-Cookie"])

        # the limiter: after 3 free failures a lock, also for the right password
        forget()
        for _ in range(4):
            self.assertEqual(login("nope nope nope", "1")[0], 403)
        c, h, _ = login(password, recovery=codes[3])
        self.assertEqual(c, 429)
        self.assertGreater(int(h["Retry-After"]), 20)
        self.assertEqual(req("/api/state", h=cookie)[0], 200)  # valid sessions are not affected
        forget()

        # the agent API is not for a reverse proxy, but still for a local agent with the same address
        server = webview_server(port)
        server.proxy = viewerauth.ipaddress.ip_network("127.0.0.1")
        try:
            self.assertEqual(req("/agent/v1/drafts", "POST", b"{}", {**JSON, "X-Forwarded-For": "203.0.113.5"})[0], 404)
            self.assertEqual(req("/agent/v1/drafts", "POST", b"{}", JSON)[0], 401)
        finally:
            server.proxy = None

        # the Claude token: session + Origin, write-only
        token = "sk-ant-oat01-" + "t" * 60
        body = json.dumps({"token": token}).encode()
        with tempfile.TemporaryDirectory() as d, env(INKMATE_CLAUDE_SECRETS_DIR=d):
            self.assertEqual(req("/api/claude-token", "POST", body, JSON)[0], 401)
            self.assertEqual(req("/api/claude-token")[0], 401)
            self.assertEqual(req("/api/claude-token", "POST", body,
                                 {**JSON, **cookie, "Origin": "http://evil.example"})[0], 403)
            self.assertFalse((Path(d) / "oauth-token").exists())
            self.assertEqual(req("/api/claude-token", "POST", body, {**JSON, **cookie})[0], 200)
            self.assertEqual((Path(d) / "oauth-token").read_text(), token)
            for path in ("/api/claude-token", "/api/state"):
                c, _, out = req(path, h=cookie)
                self.assertEqual(c, 200)
                self.assertNotIn(token.encode(), out)

        # sessions: list and sign out one, the others stay
        rows = json.loads(req("/api/sessions", h=cookie)[2])["sessions"]
        mine = next(r for r in rows if r["current"])
        self.assertEqual((mine["label"], mine["method"], len(mine["id"])), ("Firefox on Android", "password", 12))
        other = next(r for r in rows if r["label"] == "tests")
        revoke = lambda body: req("/api/sessions/revoke", "POST", json.dumps(body).encode(), {**JSON, **cookie})[0]
        self.assertEqual(revoke({"id": other["id"]}), 200)
        self.assertEqual(req("/api/state", h={"Cookie": f"inkmate_{port}={SID}"})[0], 401)
        self.assertEqual(req("/api/state", h=cookie)[0], 200)
        self.assertEqual(revoke({"id": "nothing"}), 404)

        # renewal: a session older than a day gets its 30 days back, and the cookie again
        h_sid = hashlib.sha256(sid.encode()).hexdigest()
        ss = json.loads(sessions.read_text()); ss[h_sid]["expires"] = time.time() + 3600
        sessions.write_text(json.dumps(ss))
        c, h, _ = req("/api/state", h=cookie)
        self.assertEqual(c, 200)
        self.assertIn(f"inkmate_{port}={sid}", h["Set-Cookie"] or "")
        self.assertGreater(json.loads(sessions.read_text())[h_sid]["expires"], time.time() + 29 * 86400)
        self.assertIsNone(req("/api/state", h=cookie)[1]["Set-Cookie"])  # not again on the next request
        # POST /logout ends this session only, logout-all every one
        second = viewerauth.session_new("second")
        self.assertEqual(req("/logout", "POST", b"", {**FORM, "Cookie": f"inkmate_{port}={second}",
                                                     "Origin": "http://evil.example"})[0], 403)
        c, h, _ = req("/logout", "POST", b"", {**FORM, "Cookie": f"inkmate_{port}={second}"}, op=nr)
        self.assertEqual(c, 303)
        self.assertIn("Max-Age=0", h["Set-Cookie"])
        self.assertEqual(req("/api/state", h={"Cookie": f"inkmate_{port}={second}"})[0], 401)
        self.assertEqual(req("/api/state", h=cookie)[0], 200)
        r = run("viewer", "logout-all")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(req("/api/state", h=cookie)[0], 401)
        globals()["SID"] = viewerauth.session_new("tests")
        self.assertNotEqual(run("viewer", "link").returncode, 0)  # gone
        self.assertEqual(viewerauth.session_check("x" * 40), None)
        # inline images: the body is a sandboxed iframe (its requests carry no cookie), so the signed-in body links
        # each cid: image with a signature for exactly that image; nothing else opens without a session
        box = mailbox.Maildir(R / "Maildir" / "alpha" / "INBOX", create=False)
        m = EmailMessage(); m["From"] = "Org <org@example.org>"; m["To"] = "alpha@example.test"; m["Subject"] = "Inline"
        m["Date"] = email.utils.formatdate(1890000000); m["Message-ID"] = "<inline1@example.org>"; m.set_content("plain")
        m.add_alternative('<p>Logo</p><img src="cid:part1.abc@example.org"><img src="cid:other@example.org">', subtype="html")
        m.get_payload()[1].add_related(b"\x89PNG\r\n\x1a\n img", "image", "png", cid="<part1.abc@example.org>")
        m.get_payload()[1].add_related(b"\x89PNG\r\n\x1a\n two", "image", "png", cid="<other@example.org>")
        kk = box.add(m)
        try:
            c, _, body = req(f"/api/body?a=alpha&f=INBOX&k={kk}", h={"Cookie": f"inkmate_{port}={SID}"})  # signed in again above
            self.assertEqual(c, 200)
            urls = [u.replace("&amp;", "&") for u in re.findall(r'src="(/api/cid\?[^"]+)"', body.decode())]
            self.assertEqual(len(urls), 2)
            c, h, img = req(urls[0])  # no cookie, as from the sandboxed iframe
            self.assertEqual((c, h["Content-Type"], img), (200, "image/png", b"\x89PNG\r\n\x1a\n img"))
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(urls[0]).query))
            bad = lambda **kw: "/api/cid?" + urllib.parse.urlencode({**q, **kw})
            self.assertEqual(req(bad(c="other@example.org"))[0], 401)  # the signature is for one image only
            self.assertEqual(req(bad(k="x"))[0], 401)
            self.assertEqual(req(bad(t="0" * 64))[0], 401)
            self.assertEqual(req(bad(e=str(int(time.time()) - 1)))[0], 401)  # expired
            self.assertEqual(req(f"/api/cid?a=alpha&f=INBOX&k={kk}&c=part1.abc%40example.org")[0], 401)  # unsigned
            self.assertEqual(req(f"/api/att?a=alpha&f=INBOX&k={kk}&i=0&" + urllib.parse.urlencode({x: q[x] for x in ("e", "t")}))[0], 401)
        finally:
            box.remove(kk)

    def test_agent_api(self):
        """Drafts from other agents: a bearer token that can only create new-mail drafts and read their status."""
        import base64
        port = 8053
        webview.Syncer.run_once = lambda self: self.st.update(ok=True, last=time.time(), next=time.time() + 99, msg="")
        threading.Thread(target=webview.main, args=(port, 99999), daemon=True).start(); time.sleep(0.8)
        B = f"http://localhost:{port}"
        plain = urllib.request.build_opener()  # an agent: no browser session
        bot, one = inkmate.agent_add("bot"), inkmate.agent_add("one", ["BETA"])
        with self.assertRaises(ValueError):
            inkmate.agent_add("bot")  # exists
        with self.assertRaises(ValueError):
            inkmate.agent_add("x", ["nope"])

        def call(path, body=None, token=bot, h=None, raw=None):
            data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
            hd = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {}), **(h or {})}
            r = urllib.request.Request(B + path, data=data, method="POST" if data is not None else "GET", headers=hd)
            try:
                with plain.open(r) as x: return x.status, json.loads(x.read() or b"{}")
            except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")
        b64 = lambda b: base64.b64encode(b).decode()
        mail = {"to": ["Anna <anna@example.org>"], "subject": "Weekly report", "text": "Hello Anna,\n\nthe report.",
                "attachments": [{"name": "../../report.txt", "content_base64": b64(b"numbers")}]}
        # who may call
        self.assertEqual(call("/agent/v1/drafts", mail, token=None)[0], 401)
        self.assertEqual(call("/agent/v1/drafts", mail, token="ink_" + "x" * 43)[0], 401)
        self.assertEqual(call("/agent/v1/drafts", mail, token=None, h={"Cookie": f"inkmate_{port}={SID}"})[0], 401)  # not the session
        self.assertEqual(call("/agent/v1/drafts", mail, h={"Origin": "http://evil.test"})[0], 403)
        self.assertEqual(call("/api/state", token=bot)[0], 401)  # the token opens nothing of the viewer (no mail)
        self.assertEqual(call("/agent/v1/drafts", raw=b"to=x", h={"Content-Type": "text/plain"})[0], 415)
        # a draft
        c, d = call("/agent/v1/drafts", mail)
        self.assertEqual(c, 201, d)
        name = d["draft"]
        self.assertTrue(name.startswith("bot-weekly-report-"))
        self.assertEqual((d["status"], d["check"]["account"], d["check"]["problems"]), ("waiting", "alpha", []))
        m = self.parse(name[:-4])
        self.assertEqual((str(m["To"]), str(m["Subject"])), ("Anna <anna@example.org>", "Weekly report"))
        self.assertIn("alpha@example.test", str(m["From"]))
        self.assertEqual(m.get_content_type(), "multipart/mixed")
        self.assertIn("Alpha Tester", m.get_body(("plain",)).get_content())  # the account's signature
        self.assertEqual([(a.get_filename(), a.get_payload(decode=True)) for a in m.iter_attachments()], [("report.txt", b"numbers")])
        side = json.loads((R / "drafts" / name).with_suffix(".args.json").read_text())
        self.assertEqual(side["agent"], "bot")
        lst = json.loads(urllib.request.urlopen(f"{B}/api/list?a=&f=Drafts").read())  # the viewer (signed in) marks it
        self.assertEqual(next(x for x in lst if x["key"] == name)["agent"], "bot")
        self.assertIn({"key": name, "agent": "bot"}, json.loads(urllib.request.urlopen(f"{B}/api/state").read())["agent_drafts"])
        # idempotency
        k = dict(mail, idempotency_key="report-2026-50")
        c, d1 = call("/agent/v1/drafts", k); self.assertEqual(c, 201)
        c, d2 = call("/agent/v1/drafts", k); self.assertEqual((c, d2["draft"]), (200, d1["draft"]))
        self.assertEqual(call("/agent/v1/drafts", dict(k, subject="Other"))[0], 409)
        # accounts
        self.assertEqual(call("/agent/v1/drafts", dict(mail, attachments=[]), token=one)[1]["check"]["account"], "beta")
        self.assertEqual(call("/agent/v1/drafts", dict(mail, account="alpha"), token=one)[0], 403)
        self.assertEqual(call("/agent/v1/drafts", dict(mail, account="nope"))[0], 400)
        self.assertEqual(call("/agent/v1/drafts", dict(mail, account="BETA"))[1]["check"]["account"], "beta")
        # validation: nothing written
        n_drafts = len(list((R / "drafts").glob("*.eml")))
        for bad in (dict(mail, to=[]), dict(mail, to=["not an address"]), dict(mail, subject=" "), dict(mail, text=""),
                    dict(mail, in_reply_to="<x@y>"), dict(mail, attachments=[{"name": "a", "content_base64": "!!"}]),
                    dict(mail, attachments=[{"name": "a"}]), dict(mail, to="anna@example.org; x"), ["a list"]):
            c, e = call("/agent/v1/drafts", bad)
            self.assertEqual(c, 400, (bad, e))
        self.assertEqual(call("/agent/v1/drafts", raw=b"{not json")[0], 400)
        old = inkmate.MAX_ATTACH
        inkmate.MAX_ATTACH = 4
        try:
            self.assertEqual(call("/agent/v1/drafts", mail)[0], 413)
        finally:
            inkmate.MAX_ATTACH = old
        self.assertEqual(len(list((R / "drafts").glob("*.eml"))), n_drafts)
        self.assertEqual([p for p in (R / "drafts").glob("bot-*.files") if not p.with_suffix(".eml").exists()], [])
        c, d = call("/agent/v1/drafts", dict(mail, html="<p>Hello <b>Anna</b></p>", attachments=[]))
        self.assertEqual(c, 201)
        self.assertIn("<b>Anna</b>", self.parse(d["draft"][:-4]).get_body(("html",)).get_content())  # house style on request
        # status: own drafts only; waiting -> edited by the user (still the agent's) -> sent / deleted
        self.assertEqual(call(f"/agent/v1/drafts/{name}", token=one)[0], 404)
        self.assertEqual(call("/agent/v1/drafts/nothing.eml")[0], 404)
        path = R / "drafts" / name
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        inkmate.draft_edit(name, sha, "anna@example.org", "", "Weekly report", "Edited by me", side["attach"], [])
        self.assertEqual(json.loads(path.with_suffix(".args.json").read_text())["agent"], "bot")  # the mark stays
        c, st = call(f"/agent/v1/drafts/{name}")
        self.assertEqual((c, st["status"]), (200, "waiting"))
        self.assertEqual(call("/api/send", {"draft": name, "sha256": st["check"]["sha256"]})[0], 401)  # a token never sends
        n_sent = len(SENT)
        r = urllib.request.Request(f"{B}/api/send", data=json.dumps({"draft": name, "sha256": st["check"]["sha256"]}).encode(),
                                   method="POST", headers={"Content-Type": "application/json", "Origin": B})
        self.assertEqual(urllib.request.urlopen(r).status, 200)  # the user's Approve & send
        self.assertEqual(len(SENT), n_sent + 1)
        del SENT[n_sent:]
        self.assertEqual(call(f"/agent/v1/drafts/{name}")[1]["status"], "sent")
        p2 = R / "drafts" / d1["draft"]
        inkmate.draft_delete(d1["draft"], hashlib.sha256(p2.read_bytes()).hexdigest())
        self.assertEqual(call(f"/agent/v1/drafts/{d1['draft']}")[1]["status"], "deleted")
        # rate limit, then revoke
        old = inkmate.AGENT_RATE
        inkmate.AGENT_RATE = len(inkmate._ledger("bot"))
        try:
            self.assertEqual(call("/agent/v1/drafts", mail)[0], 429)
        finally:
            inkmate.AGENT_RATE = old
        self.assertTrue(inkmate.agent_revoke("bot"))
        self.assertEqual(call("/agent/v1/drafts", mail)[0], 401)
        # CLI
        r = run("agent", "add", "CliBot", "--accounts", "beta")
        self.assertEqual(r.returncode, 0, r.stderr)
        tok = re.search(r"ink_[A-Za-z0-9_-]+", r.stdout).group(0)
        self.assertNotIn(tok, (Path(os.environ["INKMATE_SECRETS_DIR"]) / "agents" / "agents.json").read_text())  # hash only
        self.assertEqual(call("/agent/v1/drafts", dict(mail, attachments=[]), token=tok)[0], 201)
        self.assertRegex(run("agent", "list").stdout, r"clibot\s+accounts: beta\s+drafts: 1")
        self.assertIn("revoked", run("agent", "revoke", "clibot").stdout)
        self.assertEqual(call("/agent/v1/drafts", mail, token=tok)[0], 401)
        self.assertNotEqual(run("agent", "add", "bad name").returncode, 0)

    def test_agent_patch_delete(self):
        """An agent changes or withdraws its own waiting draft, only from the version it saw (never over the user's
        edits unseen), never another agent's, never a sent one."""
        import base64
        port = 8054
        webview.Syncer.run_once = lambda self: self.st.update(ok=True, last=time.time(), next=time.time() + 99, msg="")
        threading.Thread(target=webview.main, args=(port, 99999), daemon=True).start(); time.sleep(0.8)
        B = f"http://localhost:{port}"
        plain = urllib.request.build_opener()
        ed, other = inkmate.agent_add("editor"), inkmate.agent_add("other")

        def call(path, body=None, method=None, token=ed):
            r = urllib.request.Request(B + path, data=json.dumps(body).encode() if body is not None else None,
                                       method=method or ("POST" if body is not None else "GET"),
                                       headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
            try:
                with plain.open(r) as x: return x.status, json.loads(x.read() or b"{}")
            except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")
        b64 = lambda b: base64.b64encode(b).decode()
        c, d = call("/agent/v1/drafts", {"to": ["anna@example.org"], "subject": "Plan", "text": "First version",
                                        "attachments": [{"name": "a.txt", "content_base64": b64(b"A")}]})
        self.assertEqual(c, 201)
        name, sha = d["draft"], d["check"]["sha256"]
        path = R / "drafts" / name
        side = lambda: json.loads(path.with_suffix(".args.json").read_text())
        self.assertEqual(side()["changed_by"], "agent editor")
        # PATCH: only the given fields change
        c, d = call(f"/agent/v1/drafts/{name}", {"base_sha256": sha, "text": "Second version", "cc": ["bob@example.org"]}, "PATCH")
        self.assertEqual(c, 200, d)
        m = self.parse(name[:-4])
        self.assertEqual((str(m["To"]), str(m["Cc"]), str(m["Subject"])), ("anna@example.org", "bob@example.org", "Plan"))
        self.assertIn("Second version", m.get_body(("plain",)).get_content())
        self.assertEqual([a.get_filename() for a in m.iter_attachments()], ["a.txt"])  # kept
        self.assertEqual(d["check"]["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        sha = d["check"]["sha256"]
        self.assertEqual(call(f"/agent/v1/drafts/{name}", {"base_sha256": "0" * 64, "text": "x"}, "PATCH")[0], 409)  # stale base
        self.assertEqual(call(f"/agent/v1/drafts/{name}", {"text": "x"}, "PATCH")[0], 400)  # no base
        self.assertEqual(call(f"/agent/v1/drafts/{name}", {"base_sha256": sha}, "PATCH")[0], 400)  # nothing to change
        self.assertEqual(call(f"/agent/v1/drafts/{name}", {"base_sha256": sha, "in_reply_to": "<x@y>"}, "PATCH")[0], 400)
        self.assertEqual(call(f"/agent/v1/drafts/{name}", {"base_sha256": sha, "to": []}, "PATCH")[0], 400)
        self.assertEqual(call(f"/agent/v1/drafts/{name}", {"base_sha256": sha, "text": "x"}, "PATCH", token=other)[0], 404)
        self.assertEqual(path.read_bytes() and hashlib.sha256(path.read_bytes()).hexdigest(), sha)  # nothing changed
        # attachments replace, the old file goes; html makes it styled, "" plain again
        c, d = call(f"/agent/v1/drafts/{name}", {"base_sha256": sha, "attachments": [{"name": "b.txt", "content_base64": b64(b"B")}],
                                                 "html": "<p>Styled</p>"}, "PATCH")
        self.assertEqual(c, 200, d)
        m = self.parse(name[:-4])
        self.assertEqual([(a.get_filename(), a.get_payload(decode=True)) for a in m.iter_attachments()], [("b.txt", b"B")])
        self.assertIn("Styled", m.get_body(("html",)).get_content())
        self.assertEqual([p.name for p in (R / "drafts" / f"{name[:-4]}.files").rglob("*") if p.is_file()], ["b.txt"])
        c, d = call(f"/agent/v1/drafts/{name}", {"base_sha256": d["check"]["sha256"], "html": "", "text": "Plain again"}, "PATCH")
        self.assertEqual(c, 200, d)
        self.assertEqual(self.parse(name[:-4]).get_content_type(), "multipart/mixed")
        self.assertIsNone(self.parse(name[:-4]).get_body(("html",)))
        sha = d["check"]["sha256"]
        # the user edits it in the viewer: the agent's old base no longer works; it reads the status and builds on that
        inkmate.draft_edit(name, sha, "anna@example.org", "", "Plan (mine)", "My words", side()["attach"], [])
        self.assertEqual(side()["changed_by"], "you")
        self.assertEqual(call(f"/agent/v1/drafts/{name}", {"base_sha256": sha, "text": "over it"}, "PATCH")[0], 409)
        self.assertEqual(call(f"/agent/v1/drafts/{name}?base_sha256={sha}", method="DELETE")[0], 409)
        st = call(f"/agent/v1/drafts/{name}")[1]
        c, d = call(f"/agent/v1/drafts/{name}", {"base_sha256": st["check"]["sha256"], "to": ["anna@example.org", "carl@example.org"]}, "PATCH")
        self.assertEqual(c, 200, d)
        m = self.parse(name[:-4])
        self.assertEqual(str(m["Subject"]), "Plan (mine)")  # the user's edits stay
        self.assertIn("My words", m.get_body(("plain",)).get_content())
        self.assertIn("carl@example.org", str(m["To"]))
        self.assertEqual(json.loads(urllib.request.urlopen(f"{B}/api/msg?a=&f=Drafts&k={name}").read())["edit"]["changed_by"], "agent editor")
        # DELETE: own, current version only; then its status says who
        sha = d["check"]["sha256"]
        self.assertEqual(call(f"/agent/v1/drafts/{name}?base_sha256={sha}", method="DELETE", token=other)[0], 404)
        self.assertEqual(call(f"/agent/v1/drafts/{name}", method="DELETE")[0], 400)  # no base
        c, d = call(f"/agent/v1/drafts/{name}?base_sha256={sha}", method="DELETE")
        self.assertEqual((c, d["status"], d["deleted_by"]), (200, "deleted", "agent"))
        self.assertFalse(path.exists() or (R / "drafts" / f"{name[:-4]}.files").exists())
        self.assertEqual(call(f"/agent/v1/drafts/{name}", {"base_sha256": sha, "text": "x"}, "PATCH")[0], 409)  # deleted
        # a sent draft can no longer be changed or deleted
        c, d = call("/agent/v1/drafts", {"to": ["anna@example.org"], "subject": "Sent one", "text": "t"})
        n_sent = len(SENT)
        inkmate.send_draft(R / "drafts" / d["draft"], d["check"]["sha256"])
        del SENT[n_sent:]
        self.assertEqual(call(f"/agent/v1/drafts/{d['draft']}", {"base_sha256": d["check"]["sha256"], "text": "x"}, "PATCH")[0], 409)
        self.assertEqual(call(f"/agent/v1/drafts/{d['draft']}?base_sha256={d['check']['sha256']}", method="DELETE")[0], 409)
        # PATCH and DELETE open nothing else
        r = urllib.request.Request(f"{B}/api/state", method="DELETE", headers={"Authorization": f"Bearer {ed}"})
        with self.assertRaises(urllib.error.HTTPError) as cm: plain.open(r)
        self.assertEqual(cm.exception.code, 405)

    def test_draft_edit_endpoint(self):
        port = 8042
        webview.Syncer.run_once = lambda self: self.st.update(ok=True, last=time.time(), next=time.time() + 99, msg="")
        threading.Thread(target=webview.main, args=(port, 99999), daemon=True).start(); time.sleep(0.8)
        B = f"http://localhost:{port}"
        JSON = {"Content-Type": "application/json"}

        def req(path, method="GET", data=None, h=None):
            r = urllib.request.Request(B + path, data=data, method=method, headers={"Origin": B, **(h or {})})
            try:
                with urllib.request.urlopen(r) as x: return x.status, json.loads(x.read() or b"{}")
            except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")

        def edit(name, base, h=None, **f):
            body = {"draft": name, "base": base, "to": "bob@example.org", "cc": "", "subject": "Re: Plain",
                    "text": "x", "attach": [], "drop": [], **f}
            return req("/api/draft/edit", "POST", json.dumps(body).encode(), {**JSON, **(h or {})})

        self.draft("--reply", "alpha", "INBOX", "1", "--text", "Claude text", "--html", "<p>Claude html</p>", "--name", "ed1")
        path = R / "drafts" / "ed1.eml"
        sha0 = hashlib.sha256(path.read_bytes()).hexdigest()
        c, d = req("/api/msg?a=&f=Drafts&k=ed1.eml")
        self.assertEqual((d["check"]["sha256"], d["edit"]["text"], d["edit"]["to"]), (sha0, "Claude text", "Bob <bob@example.org>"))
        n_sent, n_drafts = len(SENT), sorted(p.name for p in (R / "drafts").iterdir())
        text = ("Hello **Bob**,\n<script>alert(1)</script> & <b>raw</b>\nsee https://example.org/a?x=1&y=2.\n\n"
                "- one\n- **two**\n\nBye")
        c, d = edit("ed1.eml", sha0, to="Bob <bob@example.org>, carl@example.org", cc="dave@example.org", subject="Re: Plain (edited)", text=text)
        self.assertEqual(c, 200, d)
        self.assertEqual(sorted(p.name for p in (R / "drafts").iterdir()), n_drafts)  # same file, no new draft, no temp left
        self.assertEqual(d["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        m = self.parse("ed1")
        self.assertEqual((str(m["To"]), str(m["Cc"]), str(m["Subject"])),
                         ("Bob <bob@example.org>, carl@example.org", "dave@example.org", "Re: Plain (edited)"))
        self.assertEqual(m["In-Reply-To"], "<malpha1@example.test>")  # reply headers survive
        html = m.get_body(("html",)).get_content()
        self.assertIn("<strong>Bob</strong>", html)
        self.assertIn("<li", html)
        self.assertIn('<a href="https://example.org/a?x=1&amp;y=2"', html)
        self.assertNotIn("<script", html)
        self.assertNotIn("<b>raw", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertNotIn("Claude html", html)  # a hand edit replaces the HTML Claude wrote with the standard card
        self.assertIn("Alpha Tester", html)
        plain = m.get_body(("plain",)).get_content()
        self.assertIn("Hello **Bob**", plain)
        self.assertIn("Alpha Tester", plain)
        side = json.loads(path.with_suffix(".args.json").read_text())
        self.assertEqual((side["text"], side["subject"], side["cc"]), (text, "Re: Plain (edited)", ["dave@example.org"]))
        self.assertTrue(path.with_suffix(".preview.html").exists())
        # claude's --update afterwards keeps the hand-edited recipients/subject
        self.draft("--update", "drafts/ed1.eml", "--text", "Claude again")
        m = self.parse("ed1")
        self.assertEqual((str(m["Cc"]), str(m["Subject"])), ("dave@example.org", "Re: Plain (edited)"))
        # stale base: the file changed since (Claude's update above), so the old hash is refused and nothing is written
        before = path.read_bytes()
        c, d = edit("ed1.eml", d["sha256"], text="late edit")
        self.assertEqual((c, d.get("stale")), (409, True))
        self.assertEqual(d["sha256"], hashlib.sha256(before).hexdigest())
        self.assertEqual(path.read_bytes(), before)
        c, d = edit("ed1.eml", d["sha256"], text="with the new base")  # retry on the current hash works
        self.assertEqual(c, 200)
        # attachments: add from files/, remove again; paths outside the allowed folders are refused
        (R / "files" / "note.txt").write_bytes(b"hello")
        sha = d["sha256"]
        c, d = edit("ed1.eml", sha, attach=["files/note.txt"])
        self.assertEqual(c, 200, d)
        self.assertEqual([p.get_filename() for p in self.parse("ed1").iter_attachments()], ["note.txt"])
        self.assertEqual(d["edit"]["attach"][0]["name"], "note.txt")
        self.assertEqual(d["check"]["attachments"][0]["name"], "note.txt")
        c, d2 = edit("ed1.eml", d["sha256"], attach=["/etc/hostname"])
        self.assertEqual(c, 400)
        c, d2 = edit("ed1.eml", d["sha256"], attach=["files/../../etc/hostname"])
        self.assertEqual(c, 400)
        c, d = edit("ed1.eml", d["sha256"], attach=[])
        self.assertEqual(c, 200)
        self.assertEqual([p.get_filename() for p in self.parse("ed1").iter_attachments()], [], d)
        # forwarded attachments can be dropped one by one
        self.draft("--forward", "alpha", "INBOX", "2", "--to", "x@example.org", "--text", "FYI", "--name", "fw")
        fp = R / "drafts" / "fw.eml"
        c, d = req("/api/msg?a=&f=Drafts&k=fw.eml")
        self.assertEqual(sorted(x["name"] for x in d["edit"]["forwarded"]), ["evil-2.txt", "evil.txt", "Árvíztűrő tükörfúrógép.pdf"])
        c, d = edit("fw.eml", d["check"]["sha256"], to="x@example.org", subject="Fwd: Files", text="FYI", drop=["evil.txt"])
        self.assertEqual(c, 200, d)
        self.assertEqual(sorted(p.get_filename() for p in self.parse("fw").iter_attachments()), ["evil-2.txt", "Árvíztűrő tükörfúrógép.pdf"])
        # validation
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        c, d = edit("ed1.eml", sha, subject="  ")  # a blank subject is saved too (New mail starts so) but blocks sending
        self.assertEqual(c, 200, d)
        self.assertIn("empty subject", d["check"]["problems"])
        sha = d["sha256"]
        c, d = edit("ed1.eml", sha, text="  ")  # a blank body is saved (you may still be writing) but blocks sending
        self.assertEqual(c, 200, d)
        self.assertIn("the mail has no text yet", d["check"]["problems"])
        sha = d["sha256"]
        self.assertEqual(edit("ed1.eml", sha, to="not-an-address")[0], 400)
        self.assertEqual(edit("ed1.eml", "xyz")[0], 400)
        # never outside drafts/: names with paths, dots, other extensions
        outside = R / "outside.eml"
        outside.write_bytes(b"From: alpha@example.test\nTo: a@b.c\nSubject: s\n\nb\n")
        (R / "outside.args.json").write_text("{}")
        for bad in ("../outside.eml", "../../etc/passwd", "sub/x.eml", "/etc/passwd", "..", ".hidden.eml", "ed1.eml/../../outside.eml",
                    "x.txt", "ed1.args.json", "ed1.preview.html"):
            c, _ = edit(bad, "0" * 64)
            self.assertIn(c, (400, 404), bad)
        self.assertEqual(outside.read_bytes(), b"From: alpha@example.test\nTo: a@b.c\nSubject: s\n\nb\n")
        self.assertEqual(edit("nope.eml", "0" * 64)[0], 404)
        os.symlink(outside, R / "drafts" / "link.eml")  # a symlink in drafts/ pointing out is refused too
        self.assertIn(edit("link.eml", "0" * 64)[0], (400, 404))
        (R / "drafts" / "link.eml").unlink()
        # origin / content type
        self.assertEqual(edit("ed1.eml", sha, h={"Origin": "http://evil.test"})[0], 403)
        self.assertEqual(req("/api/draft/edit", "POST", b"{}", {"Content-Type": "text/plain"})[0], 403)
        r = urllib.request.Request(B + "/api/draft/edit", data=b"{}", method="POST", headers=JSON)  # no Origin at all
        with self.assertRaises(urllib.error.HTTPError) as cm: urllib.request.urlopen(r)
        self.assertEqual(cm.exception.code, 403)
        r = urllib.request.Request(B + "/api/draft/edit", data=b"{}", method="POST", headers={**JSON, "Host": "evil.test", "Origin": B})
        with self.assertRaises(urllib.error.HTTPError) as cm: urllib.request.urlopen(r)
        self.assertEqual(cm.exception.code, 403)
        self.assertEqual(len(SENT), n_sent)  # editing never sends

    def test_draft_attach_endpoint(self):  # "Attach file" in the draft editor: a file for that draft only
        port = 8050
        webview.Syncer.run_once = lambda self: self.st.update(ok=True, last=time.time(), next=time.time() + 99, msg="")
        threading.Thread(target=webview.main, args=(port, 99999), daemon=True).start(); time.sleep(0.8)
        B = f"http://localhost:{port}"

        def req(path, method="GET", data=None, h=None):
            r = urllib.request.Request(B + path, data=data, method=method, headers={"Origin": B, **(h or {})})
            try:
                with urllib.request.urlopen(r) as x: return x.status, json.loads(x.read() or b"{}")
            except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")

        UP = {"X-Mail-Upload": "1", "Content-Type": "application/octet-stream"}
        att = lambda draft, name, data, h=UP: req(f"/api/draft/attach?draft={draft}&name={urllib.parse.quote(name)}", "POST", data, h)
        self.draft("--reply", "alpha", "INBOX", "1", "--text", "see attached", "--name", "at1")
        path, n_sent = R / "drafts" / "at1.eml", len(SENT)
        files_before = sorted(p.name for p in (R / "files").iterdir())
        sha0 = hashlib.sha256(path.read_bytes()).hexdigest()
        c, d = att("at1.eml", "../../Árvíz report.pdf", b"%PDF-1 hi")
        self.assertEqual(c, 200, d)
        self.assertEqual((d["name"], d["size"]), ("Árvíz report.pdf", 9))
        self.assertTrue(d["path"].startswith("drafts/at1.files/"), d)
        self.assertEqual((R / d["path"]).read_bytes(), b"%PDF-1 hi")
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), sha0)  # storing alone does not change the draft
        c2, d2 = att("at1.eml", "Árvíz report.pdf", b"second")  # same name again: both kept, name unchanged
        self.assertEqual((c2, d2["name"]), (200, "Árvíz report.pdf"))
        self.assertNotEqual(d2["path"], d["path"])
        self.assertEqual(sorted(p.name for p in (R / "files").iterdir()), files_before)  # files/ is not touched
        # the editor adds the path and autosaves: the file is in the draft, and the CLI's --update keeps it
        body = {"draft": "at1.eml", "base": sha0, "to": "bob@example.org", "cc": "", "subject": "Re: Plain",
                "text": "see attached", "attach": [d["path"]], "drop": []}
        c, e = req("/api/draft/edit", "POST", json.dumps(body).encode(), {"Content-Type": "application/json"})
        self.assertEqual(c, 200, e)
        self.assertEqual([(a["name"], a["size"]) for a in e["edit"]["attach"]], [("Árvíz report.pdf", 9)])
        self.assertEqual([p.get_filename() for p in self.parse("at1").iter_attachments()], ["Árvíz report.pdf"])
        self.draft("--update", "drafts/at1.eml", "--text", "see attached (v2)")
        self.assertEqual([p.get_filename() for p in self.parse("at1").iter_attachments()], ["Árvíz report.pdf"])
        # refused: no header / foreign origin / bad or unknown draft / not a draft name
        self.assertEqual(att("at1.eml", "x", b"x", {})[0], 403)
        self.assertEqual(att("at1.eml", "x", b"x", {**UP, "Origin": "http://evil.test"})[0], 403)
        for bad in ("../outside.eml", "sub/x.eml", "x.txt", "at1.files"):
            self.assertIn(att(bad, "x", b"x")[0], (400, 404), bad)
        self.assertEqual(att("nope.eml", "x", b"x")[0], 404)
        self.assertFalse((R / "drafts" / "nope.files").exists())
        # sending removes the draft's own files (they are in the sent mail)
        inkmate.send_draft(path, hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(len(SENT), n_sent + 1)
        del SENT[n_sent:]  # the mock outbox is shared: test_send_rules expects it empty
        self.assertFalse((R / "drafts" / "at1.files").exists())
        # deleting a draft removes them too
        self.draft("--to", "a@b.c", "--subject", "s", "--text", "x", "--name", "at2")
        self.assertEqual(att("at2.eml", "y.txt", b"y")[0], 200)
        p2 = R / "drafts" / "at2.eml"
        inkmate.draft_delete("at2.eml", hashlib.sha256(p2.read_bytes()).hexdigest())
        self.assertFalse((R / "drafts" / "at2.files").exists())

    def test_draft_add_file_symlinked_drafts(self):  # in the containers drafts/ is a symlink into the rw volume
        real = R / "drafts-real"
        (R / "drafts").rename(real)
        (R / "drafts").symlink_to(real)
        try:
            self.draft("--to", "a@b.c", "--subject", "s", "--text", "x", "--name", "sym1")
            out = inkmate.draft_add_file("sym1.eml", "Árvíz.pdf", b"%PDF")
            self.assertEqual((out["name"], out["size"]), ("Árvíz.pdf", 4))
            self.assertTrue(out["path"].startswith("drafts/sym1.files/"), out)
            self.assertEqual((R / out["path"]).read_bytes(), b"%PDF")
            self.draft("--update", "drafts/sym1.eml", "--attach", out["path"])  # and it can be attached
            self.assertEqual([p.get_filename() for p in self.parse("sym1").iter_attachments()], ["Árvíz.pdf"])
            p = R / "drafts" / "sym1.eml"
            inkmate.draft_delete("sym1.eml", hashlib.sha256(p.read_bytes()).hexdigest())
            self.assertFalse((real / "sym1.files").exists())
        finally:
            (R / "drafts").unlink()
            real.rename(R / "drafts")

    def test_sent_copy(self):  # like Thunderbird's "Place a copy in: Sent folder": on by default for imap
        class FakeAppend:
            def __init__(s, lines=None, ok=True):
                s.lines = lines if lines is not None else [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Sent) "/" "Elk\xc3\xbcld\xc3\xb6tt"'.replace(b"\xc3\xbc", b"u").replace(b"\xc3\xb6", b"o")]
                s.ok, s.appended, s.log = ok, [], []
            def list(s):
                s.log.append("LIST"); return "OK", s.lines
            def append(s, mbox, flags, date, data):
                s.log.append("APPEND")
                if not s.ok:
                    return "NO", [b"quota exceeded"]
                s.appended.append((mbox, flags, date, data)); return "OK", [b"APPEND completed"]
            def logout(s):
                s.log.append("LOGOUT")

        imap = {"provider": "imap", "address": "x@example.org", "imap_host": "imap.example.org", "smtp_host": "smtp.example.org"}
        self.assertTrue(inkmate.Account("x", imap).sent_copy)  # default on for a plain IMAP server
        self.assertFalse(inkmate.Account("x", {**imap, "sent_copy": False}).sent_copy)
        for prov in ("gmail", "outlook"):  # these servers file sent mail in Sent themselves: off by default, no duplicate
            cfg = {"provider": prov, "address": "x@example.org", "tenant": "organizations", "client_id": "c"}
            self.assertFalse(inkmate.Account("x", cfg).sent_copy, prov)
            self.assertTrue(inkmate.Account("x", {**cfg, "sent_copy": True}).sent_copy)
        orig, n_sent = inkmate.imap_open, len(SENT)
        self.assertEqual(run("account", "sent-copy", "beta", "on").returncode, 0)
        beta = inkmate.accounts()["beta"]
        (beta.dir / inkmate.SENT_FILE).unlink(missing_ok=True)
        try:
            fake = FakeAppend()
            inkmate.imap_open = lambda a: fake
            self.draft("--reply", "beta", "INBOX", "1", "--text", "hello", "--bcc", "hidden@example.org", "--name", "sc1")
            p = R / "drafts" / "sc1.eml"
            r = inkmate.send_draft(p, hashlib.sha256(p.read_bytes()).hexdigest())
            self.assertTrue(r["sent_copy"])
            q = inkmate.sent_pending(beta)
            self.assertEqual([(x["file"], x["subject"]) for x in q], [("sent/sc1.eml", "Re: Beta")])
            self.assertEqual(inkmate.push_sent(beta), 1)
            (mbox, flags, date, data), = fake.appended
            self.assertEqual(mbox, '"Elkuldott"')  # the folder the server marks \Sent, whatever its name
            self.assertEqual(flags, "(\\Seen)")
            self.assertNotIn(b"\n", data.replace(b"\r\n", b""))  # CRLF only
            self.assertEqual(data.replace(b"\r\n", b"\n"), (R / "sent" / "sc1.eml").read_bytes())  # exactly what was sent
            self.assertIn(b"Bcc: hidden@example.org", data)  # kept in the Sent copy, like Thunderbird
            sent_date = email.utils.parsedate_to_datetime(email.message_from_bytes(data)["Date"])
            self.assertEqual(date, imaplib.Time2Internaldate(sent_date.timestamp()))
            self.assertEqual(inkmate.sent_pending(beta), [])
            self.assertEqual(inkmate.push_sent(beta), 0)  # nothing left: no connection at all
            self.assertEqual(fake.log, ["LIST", "APPEND", "LOGOUT"])

            # no \Sent mark: the configured folder named like Sent; the account's own sent_folder setting wins
            fake2 = FakeAppend(lines=[b'(\\HasNoChildren) "/" "INBOX"'])
            self.assertEqual(inkmate.sent_target(inkmate.accounts()["alpha"], fake2), '"Sent Items"')
            self.assertEqual(inkmate.sent_target(beta, fake2), '"[Gmail]/Sent Mail"')
            beta.sent_folder_setting = "Mine/Sent"
            self.assertEqual(inkmate.sent_target(beta, fake), '"Mine/Sent"')
            beta.sent_folder_setting = None

            # refused, or no connection: stays queued with the error; a later try saves it
            fake.ok = False
            self.draft("--to", "x@example.org", "--subject", "Two", "--text", "t", "--account", "beta", "--name", "sc2")
            p = R / "drafts" / "sc2.eml"
            inkmate.send_draft(p, hashlib.sha256(p.read_bytes()).hexdigest())
            self.assertEqual(inkmate.push_sent(beta), 0)
            (it,) = inkmate.sent_pending(beta)
            self.assertEqual((it["subject"], it["tries"]), ("Two", 1))
            self.assertIn("quota exceeded", it["error"])
            def down(a):
                raise OSError("network is unreachable")
            inkmate.imap_open = down
            with self.assertRaises(OSError):
                inkmate.push_sent(beta)
            (it,) = inkmate.sent_pending(beta)
            self.assertEqual((it["tries"], it["error"]), (2, "network is unreachable"))
            fake.ok = True
            inkmate.imap_open = lambda a: fake
            self.assertEqual(inkmate.push_sent(beta), 1)
            self.assertEqual(inkmate.sent_pending(beta), [])
            self.assertEqual(len(fake.appended), 2)

            # off: nothing queued, nothing saved
            r = run("account", "sent-copy", "beta", "off")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("beta: copy of sent mail to the Sent folder off", r.stdout)
            self.assertIs(json.loads((R / "config/accounts/beta.json").read_text())["sent_copy"], False)
            self.assertIn("copy to Sent: off", run("account", "list").stdout)
            self.draft("--to", "x@example.org", "--subject", "Three", "--text", "t", "--account", "beta", "--name", "sc3")
            p = R / "drafts" / "sc3.eml"
            self.assertFalse(inkmate.send_draft(p, hashlib.sha256(p.read_bytes()).hexdigest())["sent_copy"])
            self.assertEqual(inkmate.sent_pending(beta), [])
            r = subprocess.run([sys.executable, str(HERE / "inkmate.py"), "account", "sent-copy", "beta", "on"], capture_output=True,
                               text=True, input="", env={**os.environ, "INKMATE_ROOT": TMP, "INKMATE_NO_SEND": "1"})
            self.assertNotEqual(r.returncode, 0)  # Claude's container cannot change it
            self.assertIs(json.loads((R / "config/accounts/beta.json").read_text())["sent_copy"], False)
            self.assertEqual(run("account", "sent-copy", "beta", "on").returncode, 0)
            self.assertIn("copy to Sent: on", run("account", "list").stdout)
        finally:
            run("account", "sent-copy", "beta", "off")
            inkmate.imap_open = orig
            del SENT[n_sent:]  # the mock outbox is shared

    def test_sent_copy_viewer(self):  # a copy that failed is shown with a Retry button; Retry never sends
        port = 8051
        webview.Syncer.run_once = lambda self, account=None: self.st.update(ok=True, last=time.time(), next=time.time() + 99, msg="")
        threading.Thread(target=webview.main, args=(port, 99999), daemon=True).start(); time.sleep(0.8)
        B = f"http://localhost:{port}"

        def req(path, method="GET", data=None, h=None):
            r = urllib.request.Request(B + path, data=data, method=method, headers={"Origin": B, **(h or {})})
            try:
                with urllib.request.urlopen(r) as x: return x.status, json.loads(x.read() or b"{}")
            except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")

        alpha = inkmate.accounts()["alpha"]
        (alpha.dir / inkmate.SENT_FILE).write_text(json.dumps({"sent": [
            {"file": "sent/gone.eml", "subject": "Hello", "error": "no Sent folder found on the server", "tries": 2}]}))
        try:
            st = req("/api/state")[1]
            a = next(x for x in st["accounts"] if x["id"] == "alpha")
            self.assertEqual(a["sent_pending"], [{"subject": "Hello", "error": "no Sent folder found on the server", "tries": 2}])
            JSON = {"Content-Type": "application/json"}
            n = len(SENT)
            self.assertEqual(req("/api/sent-copy/retry", "POST", b"{}", JSON)[0], 200)
            self.assertEqual(req("/api/sent-copy/retry", "POST", b"{}", {"Content-Type": "text/plain"})[0], 403)
            self.assertEqual(req("/api/sent-copy/retry", "POST", b"{}", {**JSON, "Origin": "http://evil.test"})[0], 403)
            self.assertEqual(len(SENT), n)  # never sends
            time.sleep(0.5)  # the pusher drops the entry whose file is gone (nothing to copy)
            self.assertTrue(any(True for _ in range(50) if not inkmate.sent_pending(alpha) or time.sleep(0.1)), inkmate.sent_pending(alpha))
        finally:
            (alpha.dir / inkmate.SENT_FILE).unlink(missing_ok=True)

    def test_draft_new_endpoint(self):  # Reply / Reply all / Forward buttons
        port = 8043
        webview.Syncer.run_once = lambda self: self.st.update(ok=True, last=time.time(), next=time.time() + 99, msg="")
        threading.Thread(target=webview.main, args=(port, 99999), daemon=True).start(); time.sleep(0.8)
        B = f"http://localhost:{port}"
        JSON = {"Content-Type": "application/json"}

        def req(path, method="GET", data=None, h=None):
            r = urllib.request.Request(B + path, data=data, method=method, headers={"Origin": B, **(h or {})})
            try:
                with urllib.request.urlopen(r) as x: return x.status, json.loads(x.read() or b"{}")
            except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")

        def new(k, mode, h=None):
            return req("/api/draft/new", "POST", json.dumps({"a": "alpha", "f": "INBOX", "k": k, "mode": mode}).encode(),
                       {**JSON, **(h or {})})

        n_sent = len(SENT)
        keys = {m["num"]: m["key"] for m in req("/api/list?a=alpha&f=INBOX")[1]}
        c, d = new(keys[1], "reply")
        self.assertEqual(c, 200, d)
        m = self.parse(d["draft"][:-4])
        self.assertEqual((m["Subject"], m["In-Reply-To"]), ("Re: Plain", "<malpha1@example.test>"))
        self.assertIn("bob@example.org", str(m["To"]))
        self.assertEqual(m.get_content_type(), "text/plain")  # basic mail: no HTML unless asked for
        side = json.loads((R / "drafts" / d["draft"]).with_suffix(".args.json").read_text())
        self.assertEqual(side["source"]["key"], keys[1])  # the clicked mail itself, not "whatever is #1"
        c, v = req(f"/api/msg?a=&f=Drafts&k={d['draft']}")
        self.assertIn("the mail has no text yet", v["check"]["problems"])  # an empty reply can't be approved
        c, e = req("/api/draft/edit", "POST", json.dumps({"draft": d["draft"], "base": v["check"]["sha256"],
            "to": v["edit"]["to"], "cc": "", "subject": v["edit"]["subject"], "text": "Köszi!", "attach": [], "drop": []}).encode(), JSON)
        self.assertEqual(c, 200, e)
        self.assertNotIn("the mail has no text yet", e["check"]["problems"])
        self.assertEqual(self.parse(d["draft"][:-4]).get_content_type(), "text/plain")  # a hand edit keeps it plain
        u = run("draft", "--update", f"drafts/{d['draft']}", "--html", "<p>Fancy</p>")  # HTML only when asked for
        self.assertEqual(u.returncode, 0, u.stderr)
        u = run("draft", "--update", f"drafts/{d['draft']}", "--text", "Új **szöveg**")  # ...and then it stays HTML
        self.assertEqual(u.returncode, 0, u.stderr)
        h = self.parse(d["draft"][:-4]).get_body(("html",)).get_content()
        self.assertIn("<strong>szöveg</strong>", h)
        self.assertEqual(new(keys[1], "replyall")[0], 200)
        c, f = new(keys[2], "forward")  # forward carries the attachments, needs a recipient, may have no own text
        self.assertEqual(c, 200, f)
        fm = self.parse(f["draft"][:-4])
        self.assertEqual(len(list(fm.iter_attachments())), 3)
        c, fv = req(f"/api/msg?a=&f=Drafts&k={f['draft']}")
        self.assertIn("no recipients (To/Cc/Bcc empty)", fv["check"]["problems"])
        self.assertNotIn("the mail has no text yet", fv["check"]["problems"])
        self.assertEqual(new(keys[1], "send")[0], 400)
        self.assertEqual(new("no-such-key", "reply")[0], 404)
        self.assertEqual(new(keys[1], "reply", h={"Origin": "http://evil.test"})[0], 403)
        self.assertEqual(req("/api/draft/new", "POST", b"{}", {"Content-Type": "text/plain"})[0], 403)
        # Delete button: only with the hash of the version shown; removes the draft and its sidecars; never sends
        def delete(name, base, h=None):
            return req("/api/draft/delete", "POST", json.dumps({"draft": name, "base": base}).encode(), {**JSON, **(h or {})})
        c, fv = req(f"/api/msg?a=&f=Drafts&k={f['draft']}")
        sha = fv["check"]["sha256"]
        self.assertEqual(delete(f["draft"], "0" * 64)[0], 409)  # changed since shown -> refused
        self.assertEqual(delete(f["draft"], sha, h={"Origin": "http://evil.test"})[0], 403)
        self.assertEqual(delete("../config/x.eml", sha)[0], 400)
        self.assertEqual(delete(f["draft"], sha)[0], 200)
        stem = Path(TMP) / "drafts" / f["draft"][:-4]
        self.assertFalse(any(stem.with_suffix(x).exists() for x in (".eml", ".args.json", ".preview.html")))
        self.assertEqual(delete(f["draft"], sha)[0], 404)
        self.assertEqual(len(SENT), n_sent)  # starting or deleting a draft never sends

    def test_attachment_open_in_tab(self):  # PDFs and images open in a tab; judged by their bytes, not name or type
        port = 8044
        webview.Syncer.run_once = lambda self: self.st.update(ok=True, last=time.time(), next=time.time() + 99, msg="")
        threading.Thread(target=webview.main, args=(port, 99999), daemon=True).start(); time.sleep(0.8)
        B = f"http://localhost:{port}"

        def get(path):
            try:
                with urllib.request.urlopen(B + path) as x: return x.status, x.headers, x.read()
            except urllib.error.HTTPError as e: return e.code, e.headers, e.read()
        key = next(m["key"] for m in json.loads(get("/api/list?a=beta&f=INBOX")[2]) if m["subject"] == "Views")
        atts = json.loads(get(f"/api/msg?a=beta&f=INBOX&k={key}")[2])["attachments"]
        self.assertEqual({a["name"]: a["view"] for a in atts},
                         {"doc.pdf": True, "pic.png": True, "photo.jpg": True, "fake.pdf": False, "vector.png": False})
        want = {"doc.pdf": "application/pdf", "pic.png": "image/png", "photo.jpg": "image/jpeg"}
        for a in atts:
            c, h, body = get(f"/api/att?a=beta&f=INBOX&k={key}&i={a['i']}&view=1")
            self.assertEqual(c, 200)
            if a["name"] in want:
                self.assertEqual(h["Content-Type"], want[a["name"]])
                self.assertTrue(h["Content-Disposition"].startswith("inline"))
                self.assertIn("default-src 'none'", h["Content-Security-Policy"])
            else:  # disguised HTML/SVG: still only a download, never shown
                self.assertEqual(h["Content-Type"], "application/octet-stream")
                self.assertTrue(h["Content-Disposition"].startswith("attachment"))
            self.assertEqual(h["X-Content-Type-Options"], "nosniff")
            c, h, _ = get(f"/api/att?a=beta&f=INBOX&k={key}&i={a['i']}")  # without view=1: always a download
            self.assertEqual((h["Content-Type"], h["Content-Disposition"][:10]), ("application/octet-stream", "attachment"))

    def test_new_mail_and_contacts(self):  # New mail button + address suggestions in To/Cc
        port = 8046
        webview.Syncer.run_once = lambda self: self.st.update(ok=True, last=time.time(), next=time.time() + 99, msg="")
        threading.Thread(target=webview.main, args=(port, 99999), daemon=True).start(); time.sleep(0.8)
        B = f"http://localhost:{port}"
        JSON = {"Content-Type": "application/json"}

        def req(path, method="GET", data=None, h=None):
            r = urllib.request.Request(B + path, data=data, method=method, headers={"Origin": B, **(h or {})})
            try:
                with urllib.request.urlopen(r) as x: return x.status, json.loads(x.read() or b"{}")
            except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")
        n_sent = len(SENT)
        c, d = req("/api/draft/new", "POST", json.dumps({"mode": "new", "a": "beta"}).encode(), JSON)
        self.assertEqual(c, 200, d)
        m = self.parse(d["draft"][:-4])
        self.assertIn("beta@example.test", str(m["From"]))
        c, v = req(f"/api/msg?a=&f=Drafts&k={d['draft']}")
        for p in ("no recipients (To/Cc/Bcc empty)", "empty subject", "the mail has no text yet"):
            self.assertIn(p, v["check"]["problems"])  # an empty new mail can't be approved
        c, e = req("/api/draft/edit", "POST", json.dumps({"draft": d["draft"], "base": v["check"]["sha256"], "to": "bob@example.org",
            "cc": "", "subject": "Hello", "text": "Szia!", "attach": [], "drop": []}).encode(), JSON)
        self.assertEqual((c, e["check"]["problems"]), (200, []))
        # Bcc: kept in the draft (shown in the approval), editable, and never seen by the recipients
        c, e = req("/api/draft/edit", "POST", json.dumps({"draft": d["draft"], "base": e["sha256"], "to": "bob@example.org",
            "cc": "", "bcc": "Secret <secret@example.org>", "subject": "Hello", "text": "Szia!", "attach": [], "drop": []}).encode(), JSON)
        self.assertEqual(c, 200, e)
        self.assertEqual((e["check"]["bcc"], e["edit"]["bcc"]), ("Secret <secret@example.org>",) * 2)
        self.assertIn("secret@example.org", e["check"]["recipients"])
        got = []
        class Rec(FakeSMTP):
            def send_message(s, m):
                got.append(m.as_string())
        old = inkmate.smtp_open
        inkmate.smtp_open = lambda acct: Rec(acct)
        try:
            c, r = req("/api/send", "POST", json.dumps({"draft": d["draft"], "sha256": e["sha256"]}).encode(), JSON)
        finally:
            inkmate.smtp_open = old
        self.assertEqual((c, len(got)), (200, 1), r)
        # (real smtplib.send_message strips the Bcc header and sends to it; the fake only records the message)
        u = run("draft", "--to", "x@example.org", "--bcc", "y@example.org", "--subject", "S", "--text", "t", "--name", "bccc")
        self.assertEqual(u.returncode, 0, u.stderr)
        self.assertEqual(str(self.parse("bccc")["Bcc"]), "y@example.org")
        self.assertEqual(req("/api/draft/new", "POST", json.dumps({"mode": "new", "a": "nope"}).encode(), JSON)[0], 400)
        self.assertEqual(req("/api/draft/new", "POST", json.dumps({"mode": "new", "a": "beta"}).encode(),
                             {**JSON, "Origin": "http://evil.test"})[0], 403)
        self.assertEqual(len(SENT), n_sent)
        # suggestions: from the downloaded mail, own accounts never suggested, accents ignored, at least 2 characters
        c, r = req("/api/contacts?q=bo")
        self.assertEqual((c, [x["addr"] for x in r]), (200, ["bob@example.org"]))
        self.assertEqual(r[0]["display"], "Bob <bob@example.org>")
        self.assertEqual(req("/api/contacts?q=CAR")[1][0]["addr"], "carol@example.org")
        self.assertEqual(req("/api/contacts?q=example.org")[1], [])  # word prefixes only, not any substring
        self.assertEqual(req("/api/contacts?q=b")[1], [])
        self.assertEqual(req("/api/contacts?q=alpha")[1], [])  # alpha@example.test is my own account
        self.assertEqual(webview.fold("Kovács Árvíztűrő"), "kovacs arvizturo")
        self.assertEqual(webview.readable_addr("Kovács Anna", "anna@x.test"), "Kovács Anna <anna@x.test>")
        self.assertEqual(webview.readable_addr('Doe, "J"', "j@x.test"), '"Doe, J" <j@x.test>')
        saved = inkmate.addr_list('"Doe, J" <j@x.test>, Kovács Anna <anna@x.test>, ', "To")  # what the editor saves
        self.assertEqual([a for _, a in email.utils.getaddresses(saved)], ["j@x.test", "anna@x.test"])

    def test_secrets_only_in_the_mail_container(self):  # no keyring, no host mode: secrets are files in INKMATE_SECRETS_DIR
        acct = inkmate.accounts()["alpha"]
        env = {k: v for k, v in os.environ.items() if k != "INKMATE_SECRETS_DIR"}
        r = subprocess.run([sys.executable, str(HERE / "inkmate.py"), "login", "alpha"], capture_output=True, text=True,
                           input="", env={**env, "INKMATE_ROOT": TMP})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("docker compose exec mail inkmate login", r.stderr)
        old = os.environ.pop("INKMATE_SECRETS_DIR", None)
        try:
            self.assertIsNone(inkmate.secret_get(acct))  # e.g. the Claude container: no secrets at all
            with self.assertRaises(SystemExit):
                inkmate.secret_set(acct, "x")
        finally:
            if old is not None:
                os.environ["INKMATE_SECRETS_DIR"] = old
        d = Path(tempfile.mkdtemp())
        os.environ["INKMATE_SECRETS_DIR"] = str(d)
        try:
            inkmate.secret_set(acct, "tok")
            self.assertEqual((inkmate.secret_get(acct), oct((d / "alpha.secret").stat().st_mode & 0o777)), ("tok", "0o600"))
            inkmate.secret_delete(acct)
            self.assertIsNone(inkmate.secret_get(acct))
        finally:
            if old is None:
                os.environ.pop("INKMATE_SECRETS_DIR", None)
            else:
                os.environ["INKMATE_SECRETS_DIR"] = old

    def test_folder_index(self):  # SQLite index: each mail parsed once; new/removed mails picked up; read-only works
        import types
        root = Path(tempfile.mkdtemp())
        acct = types.SimpleNamespace(id="x", dir=root, local_folders=["INBOX"], address="me@example.org")
        box = mailbox.Maildir(root / "INBOX", create=True)

        def put(n, subj, body="Body árvíztűrő"):
            m = EmailMessage(); m["From"] = "Ann Kovács <ann@example.org>"; m["To"] = "me@example.org"
            m["Subject"] = subj; m["Message-ID"] = f"<{subj}@x>"
            m["Date"] = email.utils.formatdate(1790000000 + n * 1000); m.set_content(f"{body} {subj}")
            return box.add(m)
        k2, k1 = put(2, "second"), put(1, "first", "Szerződés tervezet")
        (root / "INBOX" / inkmate.OLD_INDEX).write_text("{}")
        v = inkmate.Folder(acct, "INBOX")
        self.assertEqual([i["subject"] for i in v.rows()], ["first", "second"])  # numbered by date
        self.assertEqual((v.count(), v.num_of(k2), v.at(2)["key"]), (2, 2, k2))
        self.assertTrue((root / inkmate.INDEX_DB).is_file())
        self.assertFalse((root / "INBOX" / inkmate.OLD_INDEX).exists())  # the old JSON index is cleaned up
        calls = []
        orig = inkmate.summarize
        inkmate.summarize = lambda p: calls.append(p) or orig(p)
        try:
            self.assertEqual(inkmate.Folder(acct, "INBOX").count(), 2)
            self.assertEqual(calls, [])  # nothing parsed again
            put(3, "third"); box.remove(k1)
            self.assertEqual([i["subject"] for i in inkmate.folder_rows(acct, "INBOX")], ["second", "third"])
            self.assertEqual(len(calls), 1)  # only the new mail was parsed
            # search: accent-insensitive prefixes, fields, phrases, NOT, OR, dates
            q = lambda s: [h["subject"] for h in inkmate.search(s, [acct], limit=0)]
            self.assertEqual(q("arviz"), ["third", "second"])  # newest first
            self.assertEqual(q("from:kovacs third"), ["third"])
            self.assertEqual(q("arvizturo -third"), ["second"])
            self.assertEqual(q("subject:second OR subject:third"), ["third", "second"])
            self.assertEqual(q('"body arvizturo third"'), ["third"])
            self.assertEqual(q("after:2026-09 arviz"), q("arviz"))
            self.assertEqual(q("before:2000 arviz"), [])
            self.assertEqual(q("after:2026-10 arviz"), [])
            self.assertEqual(q("szerzodes"), [])  # the removed mail is gone from the search too
            hit = inkmate.search("third", [acct])[0]
            self.assertEqual((hit["num"], hit["account"], hit["folder"]), (2, "x", "INBOX"))
            self.assertIn("[third]", hit["snippet"])
            self.assertEqual(q('"unclosed AND ( * :'), [])  # odd input never breaks the query
            book = inkmate.address_book([acct])
            self.assertEqual([e["addr"] for e in book], ["ann@example.org"])  # not my own address
            calls.clear()
            put(4, "fourth")
            for d in (root, root / "INBOX", root / "INBOX" / "new", root / "INBOX" / "cur"):
                d.chmod(0o555)  # Claude's container: mail and index are read-only, and the index lags behind
            v = inkmate.Folder(acct, "INBOX")
            self.assertEqual([i["subject"] for i in v.rows()], ["second", "third", "fourth"])
            self.assertEqual(v.at(3)["subject"], "fourth")
            self.assertEqual(q("fourth"), ["fourth"])  # a mail not yet in the index is still found
        finally:
            inkmate.summarize = orig
            for d in (root, root / "INBOX", root / "INBOX" / "new", root / "INBOX" / "cur"):
                d.chmod(0o755)

    def test_thread(self):  # conversations across folders and accounts, by the reply headers
        import sqlite3
        alpha, beta = inkmate.get_account("alpha"), inkmate.get_account("beta")
        sent = alpha.local("Sent Items")

        def put(acct, folder, n, subj, frm, mid, irt="", refs=""):
            box = mailbox.Maildir(acct.dir / folder, create=True)
            m = EmailMessage(); m["From"] = frm; m["Subject"] = subj; m["Message-ID"] = mid
            if irt: m["In-Reply-To"] = irt
            if refs: m["References"] = refs
            m["Date"] = email.utils.formatdate(1790000000 + n * 1000); m.set_content(f"text of {subj}")
            return box.add(m)
        put(alpha, "INBOX", 10, "Plan", "Gina <gina@example.org>", "<t1@x>")
        put(alpha, sent, 11, "Re: Plan", "Alpha <alpha@example.test>", "<t2@x>", "<t1@x>", "<t1@x>")
        put(beta, "INBOX", 12, "Re: Plan", "Gina <gina@example.org>", "<t3@x>", "<T2@x>", "<t1@x> <T2@x>")
        put(alpha, "INBOX", 13, "Re: Plan (other branch)", "Hal <hal@example.org>", "<t4@x>", "<t9@x>", "<t9@x>")
        put(alpha, "INBOX", 14, "Re: Plan (sibling)", "Ivy <ivy@example.org>", "<t5@x>", "<t9@x>", "<t1@x> <t9@x>")
        put(alpha, "INBOX", 15, "Unrelated", "Jo <jo@example.org>", "<u1@x>")
        k = next(r["key"] for r in inkmate.folder_rows(alpha, "INBOX") if r["subject"] == "Plan")
        t = inkmate.thread(alpha, "INBOX", k)
        self.assertEqual([(i["account"], i["folder"], i["subject"]) for i in t], [
            ("alpha", "INBOX", "Plan"), ("alpha", sent, "Re: Plan"), ("beta", "INBOX", "Re: Plan"),
            ("alpha", "INBOX", "Re: Plan (other branch)"), ("alpha", "INBOX", "Re: Plan (sibling)")])
        self.assertEqual([i["current"] for i in t], [True, False, False, False, False])
        self.assertTrue(all(i["num"] for i in t))
        lone = next(r["key"] for r in inkmate.folder_rows(alpha, "INBOX") if r["subject"] == "Unrelated")
        self.assertEqual(inkmate.thread(alpha, "INBOX", lone), [])
        r = run("thread", f"alpha INBOX #{inkmate.Folder(alpha, 'INBOX').num_of(k)}")
        self.assertIn("5 mails in this conversation", r.stdout)
        self.assertIn(f"beta INBOX #", r.stdout)
        # an index from before threads (schema 1) gets its refs table filled, not rebuilt
        c = sqlite3.connect(alpha.dir / inkmate.INDEX_DB)
        c.execute("DELETE FROM refs"); c.execute("UPDATE meta SET v='1' WHERE k='schema'"); c.commit(); c.close()
        calls, orig = [], inkmate.summarize
        inkmate.summarize = lambda p: calls.append(p) or orig(p)
        try:
            inkmate.index_update(alpha, "INBOX")  # the mail container opens it for writing: migrates
            self.assertEqual([i["subject"] for i in inkmate.thread(alpha, "INBOX", k)], [i["subject"] for i in t])
            self.assertEqual(calls, [])  # no mail parsed again
        finally:
            inkmate.summarize = orig

    def test_read_state_with_the_server(self):  # the only server change: \\Seen, for mails opened in the viewer
        import imaplib as _imaplib

        def raw(n, seen=False):
            m = EmailMessage(); m["From"] = f"P{n} <p{n}@example.org>"; m["Subject"] = f"mail {n}"
            m["Message-ID"] = f"<r{n}@x>"; m["Date"] = email.utils.formatdate(1795000000 + n * 1000)
            m.set_content(f"body {n}")
            return m.as_bytes()

        class FakeIMAP:  # records what Inkmate does; STORE only allowed on a folder opened read-write
            def __init__(s):
                s.msgs = {1: [raw(1), set()], 2: [raw(2), {b"\\Seen"}], 3: [raw(3), set()]}
                s.log, s.ro = [], True
            def select(s, box, readonly=False):
                s.ro = readonly; s.log.append(("select", box, readonly)); return "OK", [b"3"]
            def response(s, name): return name, [b"777"]
            def logout(s): pass
            def uid(s, cmd, *a):
                if cmd == "SEARCH":
                    lo = int(a[1].split()[1].split(":")[0]) if a[1].startswith("UID") else 1
                    return "OK", [" ".join(str(u) for u in s.msgs if u >= lo).encode()]
                if cmd == "STORE":
                    assert not s.ro, "STORE on a read-only folder"
                    s.log.append(("store", a[0], a[1], a[2]))
                    for u in a[0].split(","): s.msgs[int(u)][1].add(b"\\Seen")
                    return "OK", []
                if cmd == "FETCH" and "RFC822.SIZE" in a[1]:
                    return "OK", [f"{u} (UID {u} RFC822.SIZE {len(s.msgs[u][0])})".encode() for u in uidset(a[0]) if u in s.msgs]
                if cmd == "FETCH" and "BODY.PEEK[]" in a[1]:
                    out = []
                    for u in uidset(a[0]):
                        body, fl = s.msgs[u]
                        out += [(f"1 (UID {u} FLAGS ({' '.join(f.decode() for f in fl)}) BODY[] {{{len(body)}}}".encode(), body), b")"]
                    return "OK", out
                if cmd == "FETCH" and "HEADER.FIELDS" in a[1]:
                    s.log.append(("headers",))
                    return "OK", [(f"{u} (UID {u} BODY[HEADER.FIELDS (MESSAGE-ID)] {{20}}".encode(),
                                   f"Message-ID: <r{u}@x>\r\n\r\n".encode()) for u in s.msgs] + [b")"]
                if cmd == "FETCH" and "FLAGS" in a[1]:
                    return "OK", [f"{u} (UID {u} FLAGS ({' '.join(f.decode() for f in fl)}))".encode()
                                  for u, (_, fl) in s.msgs.items()]
                raise AssertionError((cmd, a))

        acct = inkmate.Account("zeta", {"provider": "imap", "address": "zeta@example.test", "imap_host": "i.test",
                                        "smtp_host": "s.test", "folders": ["INBOX"]})
        box = mailbox.Maildir(inkmate.MAILDIR / "zeta" / "INBOX", create=True) if (inkmate.MAILDIR / "zeta").mkdir(
            parents=True, exist_ok=True) is None else None
        k1 = box.add(mailbox.MaildirMessage(raw(1)))  # downloaded before UIDs were recorded
        (acct.dir / ".state.json").write_text(json.dumps({"INBOX": {"uidvalidity": "777", "last_uid": 1}}))
        fake = FakeIMAP()
        orig = inkmate.imap_open
        inkmate.imap_open = lambda a: fake
        try:
            flags = lambda: {r["subject"]: "S" in r["flags"] for r in inkmate.folder_rows(acct, "INBOX")}
            inkmate.sync_account(acct, None)
            self.assertEqual(flags(), {"mail 1": False, "mail 2": True, "mail 3": False})
            umap = inkmate._uid_map(acct, "INBOX")["map"]
            self.assertEqual(sorted(umap.values()), [1, 2, 3])  # mail 1 linked by Message-ID, 2 and 3 at download
            self.assertEqual(umap[k1], 1)
            self.assertFalse([l for l in fake.log if l[0] == "store"])  # downloading never writes
            self.assertTrue(all(l[2] for l in fake.log if l[0] == "select"))  # ... and opens folders read-only
            # read / unread elsewhere: taken over at the next sync; no second header scan
            fake.msgs[3][1].add(b"\\Seen"); fake.msgs[2][1].clear(); fake.log.clear()
            inkmate.sync_account(acct, None)
            self.assertEqual(flags(), {"mail 1": False, "mail 2": False, "mail 3": True})
            self.assertNotIn(("headers",), fake.log)
            # opened in the viewer: read here at once, then on the server (only that mail, folder opened read-write)
            self.assertTrue(inkmate.mark_seen(acct, "INBOX", k1))
            self.assertTrue(flags()["mail 1"])
            fake.log.clear()
            self.assertEqual(inkmate.push_seen(acct), 1)
            self.assertEqual([l for l in fake.log if l[0] == "store"], [("store", "1", "+FLAGS.SILENT", "(\\Seen)")])
            self.assertIn(("select", '"INBOX"', False), fake.log)
            self.assertIn(b"\\Seen", fake.msgs[1][1])
            self.assertFalse((acct.dir / inkmate.PENDING_FILE).exists() and json.loads(
                (acct.dir / inkmate.PENDING_FILE).read_text()))
            self.assertEqual(inkmate.push_seen(acct), 0)  # nothing queued: no connection at all
            # a mark still queued is not undone by a sync that ran before it was pushed
            k2 = next(r["key"] for r in inkmate.folder_rows(acct, "INBOX") if r["subject"] == "mail 2")
            inkmate.mark_seen(acct, "INBOX", k2)
            inkmate._pull_seen(fake, acct, "INBOX", inkmate._uid_map(acct, "INBOX"))
            self.assertTrue(flags()["mail 2"])
            fake.log.clear()
            inkmate.sync_account(acct, None)  # the sync pushes the queue first
            self.assertIn(("store", "2", "+FLAGS.SILENT", "(\\Seen)"), fake.log)
            self.assertEqual(flags(), {"mail 1": True, "mail 2": True, "mail 3": True})
            self.assertRaises(KeyError, inkmate.mark_seen, acct, "Nope", k1)
        finally:
            inkmate.imap_open = orig

    def test_seen_endpoint(self):
        port = 8047
        webview.Syncer.run_once = lambda self: self.st.update(ok=True, last=time.time(), next=time.time() + 99, msg="")
        pushed = []
        orig = inkmate.push_seen
        inkmate.push_seen = lambda acct, M=None: pushed.append(acct.id) or 0
        try:
            threading.Thread(target=webview.main, args=(port, 99999), daemon=True).start(); time.sleep(0.8)
            beta = inkmate.get_account("beta")
            row = next(r for r in inkmate.folder_rows(beta, "INBOX") if r["subject"] == "Beta")
            body = json.dumps({"a": "beta", "f": "INBOX", "k": row["key"]}).encode()

            def post(h):
                r = urllib.request.Request(f"http://localhost:{port}/api/seen", data=body, method="POST", headers=h)
                try:
                    with urllib.request.urlopen(r) as x: return x.status, json.loads(x.read())
                except urllib.error.HTTPError as e: return e.code, None
            self.assertEqual(post({"Content-Type": "application/json"})[0], 403)  # no Origin
            self.assertEqual(post({"Origin": f"http://localhost:{port}"})[0], 403)  # not JSON
            self.assertEqual(post({"Origin": "http://evil.example", "Content-Type": "application/json"})[0], 403)
            ok = {"Origin": f"http://localhost:{port}", "Content-Type": "application/json"}
            self.assertEqual(post(ok), (200, {"ok": True, "changed": True}))
            self.assertIn("S", next(r for r in inkmate.folder_rows(beta, "INBOX") if r["key"] == row["key"])["flags"])
            for _ in range(20):
                if pushed: break
                time.sleep(0.1)
            self.assertIn("beta", pushed)  # handed to the background pusher
            st = json.loads(urllib.request.urlopen(f"http://localhost:{port}/api/state").read())
            self.assertNotIn(row["key"], next(a for a in st["accounts"] if a["id"] == "beta")["unread"]["INBOX"])
        finally:
            inkmate.push_seen = orig

    def test_delete_mail(self):  # removed here at once, moved to the Trash on the server; only the deleted mails
        def raw(n):
            m = EmailMessage(); m["From"] = f"P{n} <p{n}@example.org>"; m["Subject"] = f"del {n}"
            m["Message-ID"] = f"<d{n}@x>"; m["Date"] = email.utils.formatdate(1795000000 + n * 1000)
            m.set_content(f"body {n}")
            return m.as_bytes()

        class FakeIMAP:
            def __init__(s, caps):
                s.capabilities, s.log, s.ro, s.box = caps, [], True, None
                s.boxes = {'"INBOX"': {1: raw(1), 2: raw(2), 3: raw(3)}, '"Deleted Items"': {}}
                s.flags = {}
            def capability(s): return "OK", [" ".join(s.capabilities).encode()]
            def list(s):
                return "OK", [b'(\\HasNoChildren) "/" INBOX', b'(\\HasNoChildren \\Trash) "/" "Deleted Items"',
                              b'(\\HasNoChildren \\Sent) "/" "Sent Items"']
            def select(s, box, readonly=False):
                s.ro, s.box = readonly, box; s.log.append(("select", box, readonly)); return "OK", [b"3"]
            def response(s, name): return name, [b"777"]
            def logout(s): pass
            def uid(s, cmd, *a):
                if cmd in ("MOVE", "COPY", "STORE", "EXPUNGE"):
                    assert not s.ro, f"{cmd} on a read-only folder"
                    s.log.append((cmd, s.box) + a)
                    uids = [int(u) for u in a[0].split(",")]
                    if cmd in ("MOVE", "COPY"):
                        for u in uids: s.boxes[a[1]][100 + u] = s.boxes[s.box][u]
                    if cmd == "MOVE":
                        for u in uids: del s.boxes[s.box][u]
                    if cmd == "STORE":
                        for u in uids: s.flags[(s.box, u)] = a[2]
                    if cmd == "EXPUNGE":
                        for u in uids: s.boxes[s.box].pop(u)
                    return "OK", []
                if cmd == "SEARCH":
                    return "OK", [" ".join(str(u) for u in s.boxes[s.box]).encode()]
                if cmd == "FETCH" and "RFC822.SIZE" in a[1]:
                    return "OK", [f"{u} (UID {u} RFC822.SIZE 10)".encode() for u in uidset(a[0]) if u in s.boxes[s.box]]
                if cmd == "FETCH" and "BODY.PEEK[]" in a[1]:
                    out = []
                    for u in uidset(a[0]):
                        body = s.boxes[s.box][u]
                        out += [(f"1 (UID {u} FLAGS () BODY[] {{{len(body)}}}".encode(), body), b")"]
                    return "OK", out
                if cmd == "FETCH" and "FLAGS" in a[1]:
                    return "OK", [f"{u} (UID {u} FLAGS ())".encode() for u in s.boxes[s.box]]
                raise AssertionError((cmd, a))

        acct = inkmate.Account("delta", {"provider": "imap", "address": "delta@example.test", "imap_host": "i.test",
                                         "smtp_host": "s.test", "folders": ["INBOX", "Deleted Items"]})
        orig = inkmate.imap_open
        try:
            fake = FakeIMAP(("IMAP4REV1", "MOVE", "UIDPLUS"))
            inkmate.imap_open = lambda a: fake
            inkmate.sync_account(acct, None)
            subj = lambda f="INBOX": sorted(r["subject"] for r in inkmate.folder_rows(acct, f))
            key = lambda n, f="INBOX": next(r["key"] for r in inkmate.folder_rows(acct, f) if r["subject"] == f"del {n}")
            self.assertEqual(subj(), ["del 1", "del 2", "del 3"])
            self.assertFalse([l for l in fake.log if l[0] in ("MOVE", "COPY", "STORE", "EXPUNGE")])  # sync alone: nothing
            # delete: gone here at once (index too), nothing on the server yet
            k2 = key(2)
            inkmate.mark_seen(acct, "INBOX", k2)
            self.assertTrue(inkmate.delete_mail(acct, "INBOX", k2))
            self.assertEqual(subj(), ["del 1", "del 3"])
            self.assertNotIn(k2, inkmate._uid_map(acct, "INBOX")["map"])
            with inkmate._pending(acct) as q:
                self.assertNotIn(k2, q.get("INBOX", []))  # its read mark is moot
            self.assertRaises(KeyError, inkmate.delete_mail, acct, "INBOX", k2)
            self.assertRaises(KeyError, inkmate.delete_mail, acct, "Nope", k2)
            self.assertIn(2, fake.boxes['"INBOX"'])
            # pushed: only mail 2, moved to the folder LIST marks \\Trash, on the folder opened read-write
            fake.log.clear()
            self.assertEqual(inkmate.push_deletes(acct), 1)
            self.assertEqual([l for l in fake.log if l[0] == "MOVE"], [("MOVE", '"INBOX"', "2", '"Deleted Items"')])
            self.assertIn(("select", '"INBOX"', False), fake.log)
            self.assertEqual(sorted(fake.boxes['"INBOX"']), [1, 3])
            self.assertEqual(inkmate.push_deletes(acct), 0)  # queue empty: no connection
            # the next sync downloads it into the local Trash (synced folder); the INBOX is not downloaded again
            inkmate.sync_account(acct, None)
            self.assertEqual(subj(), ["del 1", "del 3"])
            self.assertEqual(subj("Deleted Items"), ["del 2"])
            # deleting in the Trash itself: removed there for good (\\Deleted + UID EXPUNGE of just that mail)
            fake.log.clear()
            inkmate.delete_mail(acct, "Deleted Items", key(2, "Deleted Items"))
            self.assertEqual(inkmate.push_deletes(acct), 1)
            ops = [l for l in fake.log if l[0] in ("MOVE", "COPY", "STORE", "EXPUNGE")]
            self.assertEqual(ops, [("STORE", '"Deleted Items"', "102", "+FLAGS.SILENT", "(\\Deleted)"),
                                   ("EXPUNGE", '"Deleted Items"', "102")])
            self.assertEqual(fake.boxes['"Deleted Items"'], {})
            # a server without MOVE: COPY, \\Deleted and UID EXPUNGE of only that mail; done by the sync itself
            fake.capabilities = ("IMAP4REV1", "UIDPLUS"); fake.log.clear()
            inkmate.delete_mail(acct, "INBOX", key(3))
            inkmate.sync_account(acct, None)
            ops = [l for l in fake.log if l[0] in ("MOVE", "COPY", "STORE", "EXPUNGE")]
            self.assertEqual(ops, [("COPY", '"INBOX"', "3", '"Deleted Items"'),
                                   ("STORE", '"INBOX"', "3", "+FLAGS.SILENT", "(\\Deleted)"), ("EXPUNGE", '"INBOX"', "3")])
            self.assertEqual(sorted(fake.boxes['"INBOX"']), [1])
            # without UIDPLUS: no EXPUNGE at all (it would remove other mails marked \\Deleted too)
            fake.capabilities = ("IMAP4REV1",); fake.log.clear()
            inkmate.delete_mail(acct, "INBOX", key(1))
            inkmate.push_deletes(acct)
            self.assertEqual([l[0] for l in fake.log if l[0] in ("MOVE", "COPY", "STORE", "EXPUNGE")], ["COPY", "STORE"])
            # a UID from before the folder was recreated (other UIDVALIDITY) is dropped, never applied
            with inkmate._queue(acct, inkmate.DELETE_FILE) as q:
                q["INBOX"] = [["111", 1]]
            fake.log.clear()
            self.assertEqual(inkmate.push_deletes(acct), 0)
            self.assertFalse([l for l in fake.log if l[0] in ("MOVE", "COPY", "STORE", "EXPUNGE")])
            self.assertFalse((acct.dir / inkmate.DELETE_FILE).exists() and json.loads((acct.dir / inkmate.DELETE_FILE).read_text()))
            # a mail without a known UID: removed here only
            box = mailbox.Maildir(acct.dir / "INBOX")
            k9 = box.add(mailbox.MaildirMessage(raw(9)))
            self.assertFalse(inkmate.delete_mail(acct, "INBOX", k9))
            self.assertEqual(subj(), [])
        finally:
            inkmate.imap_open = orig
        # the CLI asks in a terminal; without one (e.g. run by a program) it refuses before deleting anything
        r = subprocess.run([sys.executable, str(HERE / "inkmate.py"), "delete", "alpha INBOX #1"], capture_output=True,
                           text=True, stdin=subprocess.DEVNULL, env={**os.environ})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("asks before it deletes", r.stderr)
        r = subprocess.run([sys.executable, str(HERE / "inkmate.py"), "delete", "alpha INBOX #1"], capture_output=True,
                           text=True, stdin=subprocess.DEVNULL, env={**os.environ, "INKMATE_NO_SEND": "1"})
        self.assertIn("disabled", r.stderr)
        self.assertEqual(len(inkmate.folder_rows(inkmate.get_account("alpha"), "INBOX")), 2)

    def test_sync_stopped_midway_no_duplicates(self):  # killed, timed out, or copies left by older versions
        def raw(n):
            m = EmailMessage(); m["From"] = f"Q{n} <q{n}@example.org>"; m["Subject"] = f"s {n}"
            m["Message-ID"] = f"<s{n}@x>"; m["Date"] = email.utils.formatdate(1796000000 + n * 1000)
            m.set_content(f"body {n}")
            return m.as_bytes()

        class Killed(BaseException): pass

        class FakeIMAP:  # FLAGS after the literal here (servers differ), like `* 1 FETCH (UID 5 BODY[] {n} FLAGS ())`
            def __init__(s, n): s.msgs, s.fetched, s.requests, s.big = {u: raw(u) for u in range(1, n + 1)}, [], 0, set()
            def select(s, box, readonly=False): return "OK", [b"1"]
            def response(s, name): return name, [b"9"]
            def logout(s): pass
            def uid(s, cmd, *a):
                if cmd == "SEARCH":
                    lo = int(a[1].split()[1].split(":")[0]) if a[1].startswith("UID") else 1
                    return "OK", [" ".join(str(u) for u in s.msgs if u >= lo).encode()]
                if cmd == "FETCH" and "RFC822.SIZE" in a[1]:
                    return "OK", [f"{u} (UID {u} RFC822.SIZE {30_000_000 if u in s.big else len(s.msgs[u])})".encode()
                                  for u in uidset(a[0]) if u in s.msgs]
                if cmd == "FETCH" and "BODY.PEEK[]" in a[1]:
                    s.requests += 1
                    out = []
                    for u in uidset(a[0]):
                        if u not in s.msgs: continue  # deleted meanwhile
                        s.fetched.append(u); body = s.msgs[u]
                        out += [(f"1 (UID {u} BODY[] {{{len(body)}}}".encode(), body), b" FLAGS ())"]
                    return "OK", out
                if cmd == "FETCH" and "HEADER.FIELDS" in a[1]: return "OK", [b")"]
                if cmd == "FETCH" and "FLAGS" in a[1]:
                    return "OK", [f"{u} (UID {u} FLAGS ())".encode() for u in s.msgs]
                raise AssertionError((cmd, a))

        acct = inkmate.Account("sigma", {"provider": "imap", "address": "sigma@example.test", "imap_host": "i.test",
                                         "smtp_host": "s.test", "folders": ["INBOX"]})
        subjects = lambda: sorted(r["subject"] for r in inkmate.folder_rows(acct, "INBOX"))
        orig = inkmate.imap_open
        orig_add, adds = mailbox.Maildir.add, [0]

        def dying_add(self_, m):  # the process dies after storing the 70th mail (SIGKILL: no cleanup runs)
            adds[0] += 1
            if adds[0] == 71: raise Killed()
            return orig_add(self_, m)
        try:
            fake = FakeIMAP(80)
            inkmate.imap_open = lambda a: fake
            mailbox.Maildir.add = dying_add
            try:
                with self.assertRaises(Killed):  # 20 mails after the save at 50, in the middle of the 2nd batch
                    inkmate.sync_account(acct, None)
            finally:
                mailbox.Maildir.add = orig_add
            self.assertEqual(fake.requests, 2)  # 50 mails per request, not one request per mail
            self.assertEqual(len(inkmate.maildir_entries(acct.dir / "INBOX")), 70)
            fake.fetched.clear()
            inkmate.sync_account(acct, None)
            self.assertEqual(fake.fetched, list(range(71, 81)))  # 51..70 were not downloaded again
            self.assertEqual(len(subjects()), 80)
            self.assertEqual(len(set(subjects())), 80)
            m = inkmate._uid_map(acct, "INBOX")["map"]
            self.assertEqual(sorted(m.values()), list(range(1, 81)))
            self.assertFalse((acct.dir / "INBOX" / inkmate.UIDS_JOURNAL).exists())
            # time budget: stops cleanly, saved; the next run continues
            for u in range(81, 91): fake.msgs[u] = raw(u)
            fake.fetched.clear()
            with self.assertRaises(inkmate.SyncTimeUp):
                inkmate.sync_account(acct, None, deadline=time.monotonic() - 1)
            self.assertEqual(fake.fetched, [])
            inkmate.sync_account(acct, None, deadline=time.monotonic() + 60)
            self.assertEqual(fake.fetched, list(range(81, 91)))
            self.assertEqual(len(subjects()), 90)
            # a big mail goes in a request of its own; a mail deleted on the server meanwhile is skipped
            for u in range(92, 98): fake.msgs[u] = raw(u)
            fake.big = {94}; fake.requests = 0; fake.fetched.clear()
            real_fetch = inkmate._fetch_full
            inkmate._fetch_full = lambda M, uids: (fake.msgs.pop(96, None), real_fetch(M, uids))[1]
            try:
                inkmate.sync_account(acct, None)
            finally:
                inkmate._fetch_full = real_fetch
            self.assertEqual(fake.requests, 3)  # 92-93 | 94 alone | 95-97
            self.assertEqual(sorted(fake.fetched), [92, 93, 94, 95, 97])
            for u in (92, 93, 94, 95, 96, 97): fake.msgs.pop(u, None)
            for k in [k for k, u in inkmate._uid_map(acct, "INBOX")["map"].items() if 92 <= u <= 97]:
                inkmate.delete_mail(acct, "INBOX", k)
            (acct.dir / inkmate.DELETE_FILE).unlink(missing_ok=True)
            # copies an older version left behind: an unlinked byte-identical twin of a linked mail is removed at the
            # next download; an unlinked mail that is NOT identical stays
            k5 = next(k for k, u in inkmate._uid_map(acct, "INBOX")["map"].items() if u == 5)
            p5 = next(p for k, p, _ in inkmate.maildir_entries(acct.dir / "INBOX") if k == k5)
            twin = acct.dir / "INBOX" / "cur" / "1700000000.twin.host:2,"
            twin.write_bytes(p5.read_bytes())
            other = acct.dir / "INBOX" / "cur" / "1700000001.other.host:2,"
            other.write_bytes(p5.read_bytes().replace(b"body 5", b"body X"))
            inkmate.index_update(acct, "INBOX")
            self.assertEqual(subjects().count("s 5"), 3)
            fake.msgs[98] = raw(98)
            inkmate.sync_account(acct, None)
            self.assertFalse(twin.exists())
            self.assertTrue(other.exists())
            self.assertEqual(subjects().count("s 5"), 2)
            self.assertEqual(len(subjects()), 92)
        finally:
            inkmate.imap_open = orig

    def test_stars(self):  # \\Flagged both ways: server -> here at sync, mine -> server through a queue
        def raw(n):
            m = EmailMessage(); m["From"] = f"T{n} <t{n}@example.org>"; m["Subject"] = f"star {n}"
            m["Message-ID"] = f"<t{n}@x>"; m["Date"] = email.utils.formatdate(1797000000 + n * 1000)
            m.set_content(f"body {n}")
            return m.as_bytes()

        class FakeIMAP:
            def __init__(s):
                s.msgs = {1: [raw(1), {b"\\Flagged"}], 2: [raw(2), {b"\\Seen"}], 3: [raw(3), set()]}
                s.log, s.ro = [], True
            def select(s, box, readonly=False): s.ro = readonly; return "OK", [b"3"]
            def response(s, name): return name, [b"55"]
            def logout(s): pass
            def flags(s, u): return " ".join(f.decode() for f in sorted(s.msgs[u][1]))
            def uid(s, cmd, *a):
                if cmd == "SEARCH":
                    lo = int(a[1].split()[1].split(":")[0]) if a[1].startswith("UID") else 1
                    return "OK", [" ".join(str(u) for u in s.msgs if u >= lo).encode()]
                if cmd == "STORE":
                    assert not s.ro, "STORE on a read-only folder"
                    s.log.append((a[0], a[1], a[2]))
                    for u in uidset(a[0]):
                        f = a[2].strip("()").encode()
                        (s.msgs[u][1].add if a[1].startswith("+") else s.msgs[u][1].discard)(f)
                    return "OK", []
                if cmd == "FETCH" and "RFC822.SIZE" in a[1]:
                    return "OK", [f"{u} (UID {u} RFC822.SIZE 10)".encode() for u in uidset(a[0])]
                if cmd == "FETCH" and "BODY.PEEK[]" in a[1]:
                    out = []
                    for u in uidset(a[0]):
                        out += [(f"1 (UID {u} FLAGS ({s.flags(u)}) BODY[] {{{len(s.msgs[u][0])}}}".encode(), s.msgs[u][0]), b")"]
                    return "OK", out
                if cmd == "FETCH" and "HEADER.FIELDS" in a[1]: return "OK", [b")"]
                if cmd == "FETCH" and "FLAGS" in a[1]:
                    return "OK", [f"{u} (UID {u} FLAGS ({s.flags(u)}))".encode() for u in s.msgs]
                raise AssertionError((cmd, a))

        acct = inkmate.Account("tau", {"provider": "imap", "address": "tau@example.test", "imap_host": "i.test",
                                       "smtp_host": "s.test", "folders": ["INBOX"]})
        stars = lambda: {r["subject"]: "F" in r["flags"] for r in inkmate.folder_rows(acct, "INBOX")}
        key = lambda n: next(r["key"] for r in inkmate.folder_rows(acct, "INBOX") if r["subject"] == f"star {n}")
        fake, orig = FakeIMAP(), inkmate.imap_open
        inkmate.imap_open = lambda a: fake
        try:
            inkmate.sync_account(acct, None)
            self.assertEqual(stars(), {"star 1": True, "star 2": False, "star 3": False})  # kept at download
            self.assertEqual(fake.log, [])  # downloading never writes
            # starred / unstarred elsewhere: taken over at the next sync
            fake.msgs[2][1].add(b"\\Flagged"); fake.msgs[1][1].discard(b"\\Flagged")
            inkmate.sync_account(acct, None)
            self.assertEqual(stars(), {"star 1": False, "star 2": True, "star 3": False})
            self.assertIn("S", next(r["flags"] for r in inkmate.folder_rows(acct, "INBOX") if r["subject"] == "star 2"))
            # mine: here at once, on the server when pushed (only that flag, the folder opened read-write)
            self.assertTrue(inkmate.set_star(acct, "INBOX", key(3), True))
            self.assertTrue(inkmate.set_star(acct, "INBOX", key(2), False))
            self.assertEqual(stars(), {"star 1": False, "star 2": False, "star 3": True})
            # a sync that runs before the push does not undo them; it pushes them first
            inkmate.sync_account(acct, None)
            self.assertEqual(sorted(fake.log), [("2", "-FLAGS.SILENT", "(\\Flagged)"), ("3", "+FLAGS.SILENT", "(\\Flagged)")])
            self.assertEqual(stars(), {"star 1": False, "star 2": False, "star 3": True})
            self.assertIn(b"\\Seen", fake.msgs[2][1])  # the read flag untouched
            self.assertFalse((acct.dir / inkmate.FLAG_FILE).exists() and json.loads((acct.dir / inkmate.FLAG_FILE).read_text()))
            # pushed by the viewer's background thread too; nothing queued: no connection
            inkmate.set_star(acct, "INBOX", key(1), True); fake.log.clear()
            self.assertEqual(inkmate.push_flags(acct), 1)
            self.assertEqual(fake.log, [("1", "+FLAGS.SILENT", "(\\Flagged)")])
            self.assertEqual(inkmate.push_flags(acct), 0)
            # search
            hits = lambda q: sorted(h["subject"] for h in inkmate.search(q, [acct], limit=0))
            self.assertEqual(hits("is:starred"), ["star 1", "star 3"])
            self.assertEqual(hits("-is:starred"), ["star 2"])
            self.assertEqual(hits("is:starred body"), ["star 1", "star 3"])
            self.assertEqual(hits("is:unread"), ["star 1", "star 3"])
            self.assertEqual(hits("is:read is:starred"), [])
            self.assertRaises(KeyError, inkmate.set_star, acct, "Nope", key(1), True)
            # deleting a mail drops its queued star
            inkmate.set_star(acct, "INBOX", key(3), False)
            inkmate.delete_mail(acct, "INBOX", key(3))
            self.assertEqual(json.loads((acct.dir / inkmate.FLAG_FILE).read_text()) if (acct.dir / inkmate.FLAG_FILE).exists() else {}, {})
        finally:
            inkmate.imap_open = orig

    def test_star_endpoint_and_starred_list(self):
        port = 8049
        webview.Syncer.run_once = lambda self: self.st.update(ok=True, last=time.time(), next=time.time() + 99, msg="")
        pushed = []
        orig = inkmate.push_flags
        inkmate.push_flags = lambda acct, M=None: pushed.append(acct.id) or 0
        try:
            threading.Thread(target=webview.main, args=(port, 99999), daemon=True).start(); time.sleep(0.8)
            beta = inkmate.get_account("beta")
            row = next(r for r in inkmate.folder_rows(beta, "INBOX") if r["subject"] == "Views")

            def post(h, d):
                r = urllib.request.Request(f"http://localhost:{port}/api/star", data=json.dumps(d).encode(),
                                           method="POST", headers=h)
                try:
                    with urllib.request.urlopen(r) as x: return x.status, json.loads(x.read())
                except urllib.error.HTTPError as e: return e.code, None
            body = {"a": "beta", "f": "INBOX", "k": row["key"], "on": True}
            self.assertEqual(post({"Content-Type": "application/json"}, body)[0], 403)  # no Origin
            self.assertEqual(post({"Origin": "http://evil.example", "Content-Type": "application/json"}, body)[0], 403)
            ok = {"Origin": f"http://localhost:{port}", "Content-Type": "application/json"}
            self.assertEqual(post(ok, {**body, "f": "Drafts"})[0], 400)
            self.assertEqual(post(ok, body), (200, {"ok": True, "changed": True}))
            for _ in range(20):
                if pushed: break
                time.sleep(0.1)
            self.assertIn("beta", pushed)
            get = lambda path: json.loads(urllib.request.urlopen(f"http://localhost:{port}{path}").read())
            starred = get("/api/list?a=*&f=Starred")
            self.assertEqual([(m["account"], m["folder"], m["subject"]) for m in starred], [("beta", "INBOX", "Views")])
            self.assertTrue(next(m for m in get("/api/list?a=beta&f=INBOX") if m["key"] == row["key"])["starred"])
            self.assertEqual(get("/api/state")["starred"], 1)
            self.assertTrue(get(f"/api/msg?a=beta&f=INBOX&k={row['key']}")["starred"])
            self.assertEqual(post(ok, {**body, "on": False}), (200, {"ok": True, "changed": True}))
            self.assertEqual(get("/api/list?a=*&f=Starred"), [])
            self.assertEqual(get("/api/state")["starred"], 0)
        finally:
            inkmate.push_flags = orig
            (inkmate.get_account("beta").dir / inkmate.FLAG_FILE).unlink(missing_ok=True)

    def test_delete_endpoint(self):
        port = 8048
        cfg = R / "config/accounts/omega.json"
        cfg.write_text(json.dumps({"provider": "imap", "address": "omega@example.test", "imap_host": "i.test",
                                   "smtp_host": "s.test", "folders": ["INBOX"]}))
        webview.Syncer.run_once = lambda self: self.st.update(ok=True, last=time.time(), next=time.time() + 99, msg="")
        pushed = []
        orig = inkmate.push_deletes
        inkmate.push_deletes = lambda acct, M=None: pushed.append(acct.id) or 0
        try:
            add("omega", "Gone", "Fay <fay@example.org>", n=1)
            add("omega", "Stays", "Gus <gus@example.org>", n=2)
            omega = inkmate.get_account("omega")
            row = next(r for r in inkmate.folder_rows(omega, "INBOX") if r["subject"] == "Gone")
            inkmate._save_uid_map(omega, "INBOX", {"uidvalidity": "5", "map": {row["key"]: 7}})
            threading.Thread(target=webview.main, args=(port, 99999), daemon=True).start(); time.sleep(0.8)

            def post(h, d):
                r = urllib.request.Request(f"http://localhost:{port}/api/delete", data=json.dumps(d).encode(),
                                           method="POST", headers=h)
                try:
                    with urllib.request.urlopen(r) as x: return x.status, json.loads(x.read())
                except urllib.error.HTTPError as e: return e.code, None
            body = {"a": "omega", "f": "INBOX", "k": row["key"]}
            self.assertEqual(post({"Content-Type": "application/json"}, body)[0], 403)  # no Origin
            self.assertEqual(post({"Origin": f"http://localhost:{port}"}, body)[0], 403)  # not JSON
            self.assertEqual(post({"Origin": "http://evil.example", "Content-Type": "application/json"}, body)[0], 403)
            self.assertEqual(len(inkmate.folder_rows(omega, "INBOX")), 2)  # nothing deleted by refused requests
            ok = {"Origin": f"http://localhost:{port}", "Content-Type": "application/json"}
            self.assertEqual(post(ok, {"a": "omega", "f": "Drafts", "k": "x.eml"})[0], 400)  # drafts: their own button
            self.assertEqual(post(ok, body), (200, {"ok": True, "server": True}))
            self.assertEqual([r["subject"] for r in inkmate.folder_rows(omega, "INBOX")], ["Stays"])
            self.assertEqual(json.loads((omega.dir / inkmate.DELETE_FILE).read_text()), {"INBOX": [["5", 7]]})
            for _ in range(20):
                if pushed: break
                time.sleep(0.1)
            self.assertIn("omega", pushed)  # handed to the background pusher
            self.assertEqual(post(ok, body)[0], 404)  # already gone
        finally:
            inkmate.push_deletes = orig
            cfg.unlink()

    def test_search_command(self):
        r = run("search", "arvizturo")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("alpha INBOX #2", r.stdout)
        self.assertIn("beta INBOX #1", r.stdout)
        self.assertIn("found", r.stdout)
        r = run("search", "--account", "beta", "from:erin")
        self.assertIn("beta INBOX #2", r.stdout)
        self.assertNotIn("alpha", r.stdout.split("(")[0])
        r = run("search", "from:erin", "-views")
        self.assertNotIn("Views", r.stdout)
        r = run("search", "before:notadate")
        self.assertNotEqual(r.returncode, 0)

    def test_marks_to_html(self):
        h = inkmate.marks_to_html("a **b** c\nnext line\n\n- x\n- y\n\nhttp://u.test/p). **not bold **")
        self.assertIn("<strong>b</strong> c<br>next line", h)
        self.assertEqual(h.count("<li"), 2)
        self.assertIn('<a href="http://u.test/p"', h)
        self.assertIn("</a>).", h)
        self.assertIn("**not bold **", h)
        self.assertNotIn("<", inkmate.marks_to_html("<img src=x onerror=1>").replace("<p", "").replace("</p>", "").replace("<br>", ""))
        self.assertNotIn("<a ", inkmate.marks_to_html("[x](javascript:alert(1))"))  # only bare http(s) URLs become links


class ClaudeUiTests(unittest.TestCase):
    """Claude steers the viewer (inkmate ui) and proposes changes (inkmate propose) that only the user's Approve in
    the viewer carries out. Uses its own account (gamma), removed again at the end, so other tests' NUMs stay put."""

    @classmethod
    def setUpClass(cls):
        (R / "config/accounts/gamma.json").write_text(json.dumps({
            "provider": "imap", "address": "gamma@example.test", "name": "Gamma", "imap_host": "i.test",
            "smtp_host": "s.test", "folders": ["INBOX", "Trash"], "sent_copy": False}))

    def setUp(self):  # a fresh mailbox for every test: five mails, an empty Trash, no queues
        import shutil
        shutil.rmtree(R / "Maildir" / "gamma", ignore_errors=True)
        for n in range(1, 6):
            add("gamma", f"Gamma {n}", f"Sender{n} <s{n}@example.org>", n=n)
        mailbox.Maildir(R / "Maildir" / "gamma" / "Trash", create=True)
        self.acct = inkmate.accounts()["gamma"]

    @classmethod
    def tearDownClass(cls):
        import shutil
        (R / "config/accounts/gamma.json").unlink()
        shutil.rmtree(R / "Maildir" / "gamma", ignore_errors=True)

    def keys(self):
        return {r["subject"]: r for r in inkmate.folder_rows(self.acct, "INBOX")}

    def request(self):
        return json.loads((R / "ui" / "request.json").read_text())

    def test_ui_requests(self):
        r = run("ui", "open", "gamma INBOX #2")
        self.assertEqual(r.returncode, 0, r.stderr)
        q = inkmate.ui_request()
        self.assertEqual((q["action"], q["account"], q["folder"], q["key"]), ("open", "gamma", "INBOX", self.keys()["Gamma 2"]["key"]))
        self.assertIn("stays unread", r.stdout)
        self.assertNotEqual(run("ui", "open", "gamma INBOX #99").returncode, 0)
        self.assertNotEqual(run("ui", "open", "gamma INBOX #1", "gamma INBOX #2").returncode, 0)  # one mail only
        self.assertEqual(run("ui", "folder", "gamma").returncode, 0)
        self.assertEqual({k: inkmate.ui_request()[k] for k in ("action", "account", "folder")}, {"action": "folder", "account": "gamma", "folder": "INBOX"})
        self.assertEqual(run("ui", "folder", "Starred").returncode, 0)
        self.assertEqual(inkmate.ui_request()["account"], "*")
        self.assertNotEqual(run("ui", "folder", "nobody").returncode, 0)
        self.assertEqual(run("ui", "search", "invoice", "-paid", "--account", "gamma").returncode, 0)
        self.assertEqual(inkmate.ui_request()["q"], "invoice -paid")
        # a search over everything becomes a selection of the hits
        r = run("ui", "search", "Gamma")
        self.assertIn("Showing 5 found mails", r.stdout)
        q = inkmate.ui_request()
        d, _ = inkmate.selection_load(q["selection"])
        self.assertEqual((d["kind"], d["title"], len(d["items"])), ("selection", "Search: Gamma", 5))
        # a draft written from the command line opens in the viewer (not with --no-show)
        r = run("draft", "--to", "x@example.org", "--subject", "Hi", "--text", "Hello", "--account", "gamma", "--name", "ui-test")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((inkmate.ui_request()["action"], inkmate.ui_request()["draft"]), ("draft", "ui-test.eml"))
        before = self.request()["id"]
        run("draft", "--update", "drafts/ui-test.eml", "--text", "Hello again", "--no-show")
        self.assertEqual(self.request()["id"], before)
        # the server takes nothing from the file unchecked
        for bad in ({"id": "x", "ts": time.time(), "action": "folder", "account": "*", "folder": "INBOX"},
                    {**self.request(), "action": "send"}, {**self.request(), "draft": "../config/settings.json"},
                    {"id": "0123456789ab", "ts": time.time(), "action": "open", "account": "gamma", "folder": "INBOX", "key": "../../x"},
                    {"id": "0123456789ab", "ts": time.time(), "action": "folder", "account": "gamma", "folder": "Secret"}):
            (R / "ui" / "request.json").write_text(json.dumps(bad))
            self.assertIsNone(inkmate.ui_request(), bad)

    def test_refs_from_search_output(self):
        out = run("search", "Gamma", "-n", "3").stdout
        f = Path(TMP) / "hits.txt"
        f.write_text(out)
        self.assertEqual([i["key"] for i in inkmate.resolve_refs([], str(f))],
                         [self.keys()[f"Gamma {n}"]["key"] for n in (5, 4, 3)])  # newest first, snippet lines skipped
        both = inkmate.resolve_refs(["gamma INBOX #1 gamma INBOX #2", "gamma INBOX #1"])  # several per string, no duplicates
        self.assertEqual(len(both), 2)
        # a NUM that now means another mail (an older one was deleted meanwhile): refused, not guessed
        f.write_text(out.replace("gamma INBOX #5 ", "gamma INBOX #4 ", 1))
        r = run("ui", "show", "--refs-file", str(f))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("search again", r.stderr.lower().replace("run the search again", "search again"))
        self.assertNotEqual(run("ui", "show", "nonsense").returncode, 0)

    def test_proposals(self):
        port = 8055
        webview.Syncer.run_once = lambda self, account=None: self.st.update(ok=True, last=time.time(), next=time.time() + 99, msg="")
        threading.Thread(target=webview.main, args=(port, 99999), daemon=True).start(); time.sleep(0.8)
        B = f"http://localhost:{port}"
        H = {"Content-Type": "application/json", "Origin": B}

        def call(path, body=None):
            req = urllib.request.Request(B + path, data=json.dumps(body).encode() if body is not None else None,
                                         headers=H if body is not None else {})
            try:
                with urllib.request.urlopen(req) as x: return x.status, json.loads(x.read())
            except urllib.error.HTTPError as e:
                with e: return e.code, json.loads(e.read() or b"{}")

        k = self.keys()
        # Trash: deleting there is for good, never proposed
        tk = mailbox.Maildir(R / "Maildir" / "gamma" / "Trash").add(email.message_from_string("Subject: old\n\nx"))
        inkmate.index_update(self.acct, "Trash")
        self.assertNotEqual(run("propose", "delete", "gamma Trash #1", "--reason", "x").returncode, 0)
        self.assertNotEqual(run("propose", "delete", "gamma INBOX #1").returncode, 0)  # a reason is required
        r = run("propose", "delete", "gamma INBOX #1", "gamma INBOX #2", "gamma INBOX #3", "--reason", "Old newsletters")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("NOTHING happens", r.stdout)
        sid = inkmate.ui_request()["selection"]
        self.assertEqual(len(self.keys()), 5)  # proposing changes nothing
        c, v = call(f"/api/selection?id={sid}")
        self.assertEqual((c, v["kind"], v["status"], v["reason"]), (200, "proposal", "waiting", "Old newsletters"))
        self.assertEqual([x["subject"] for x in v["rows"]], ["Gamma 1", "Gamma 2", "Gamma 3"])  # from the index, in Claude's order
        self.assertIn(sid, [x["id"] for x in call("/api/state")[1]["claude"]])
        ids = [f"gamma/INBOX/{k[f'Gamma {n}']['key']}" for n in (1, 2, 3)]
        # refused: wrong version, a mail not in it, nothing ticked, no Origin / JSON (a foreign page)
        self.assertEqual(call("/api/proposal/approve", {"id": sid, "sha256": "0" * 64, "keys": ids})[0], 409)
        self.assertEqual(call("/api/proposal/approve", {"id": sid, "sha256": v["sha256"], "keys": [f"gamma/INBOX/{k['Gamma 4']['key']}"]})[0], 400)
        self.assertEqual(call("/api/proposal/approve", {"id": sid, "sha256": v["sha256"], "keys": []})[0], 400)
        req = urllib.request.Request(B + "/api/proposal/approve", data=json.dumps({"id": sid, "sha256": v["sha256"], "keys": ids}).encode(),
                                     headers={"Content-Type": "text/plain"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        self.assertEqual(e.exception.code, 403)
        e.exception.close()
        self.assertEqual(len(self.keys()), 5)
        # Claude changes the proposal after the user opened it: the old approval is refused, with the new hash
        p = R / "ui" / "selections" / f"{sid}.json"
        d = json.loads(p.read_text()); d["reason"] = "Changed"; p.write_text(json.dumps(d))
        c, out = call("/api/proposal/approve", {"id": sid, "sha256": v["sha256"], "keys": ids})
        self.assertEqual(c, 409)
        new_sha = out["sha256"]
        # approved with mail 2 unticked: exactly 1 and 3 go; a mail gone meanwhile is skipped and reported
        Path(k["Gamma 3"]["path"]).rename(Path(TMP) / "gamma3.eml")
        c, out = call("/api/proposal/approve", {"id": sid, "sha256": new_sha, "keys": [ids[0], ids[2]]})
        self.assertEqual(c, 200, out)
        self.assertEqual((out["done"], out["left_out"], [x["why"] for x in out["skipped"]]), (1, 1, ["no longer there"]))
        self.assertEqual(sorted(self.keys()), ["Gamma 2", "Gamma 4", "Gamma 5"])
        self.assertEqual(call("/api/proposal/approve", {"id": sid, "sha256": new_sha, "keys": [ids[1]]})[0], 409)  # one approval = one proposal
        self.assertIn("approved", run("propose", "list").stdout)
        self.assertNotEqual(run("propose", "withdraw", sid).returncode, 0)
        # star / unread: queued for the server like the user's own clicks
        k = self.keys()
        inkmate.mark_seen(self.acct, "INBOX", k["Gamma 4"]["key"])
        run("propose", "unread", "gamma INBOX #2", "--reason", "follow up")  # Gamma 4 is #2 now
        sid = inkmate.ui_request()["selection"]
        v = call(f"/api/selection?id={sid}")[1]
        self.assertEqual(v["rows"][0]["subject"], "Gamma 4")
        self.assertEqual(call("/api/proposal/approve", {"id": sid, "sha256": v["sha256"], "keys": [f"gamma/INBOX/{k['Gamma 4']['key']}"]})[0], 200)
        self.assertTrue(self.keys()["Gamma 4"]["flags"].find("S") < 0)
        with inkmate._pending(self.acct) as q:
            self.assertIs(q["INBOX"][k["Gamma 4"]["key"]], False)
        # decline, withdraw: nothing changes
        run("propose", "star", "gamma INBOX #1", "--reason", "important")
        sid = inkmate.ui_request()["selection"]
        self.assertEqual(call("/api/proposal/decline", {"id": sid})[1]["status"], "declined")
        self.assertNotIn("F", self.keys()["Gamma 2"]["flags"])
        run("propose", "star", "gamma INBOX #1", "--reason", "important")
        sid = inkmate.ui_request()["selection"]
        self.assertEqual(run("propose", "withdraw", sid).returncode, 0)
        self.assertEqual(call(f"/api/selection?id={sid}")[0], 404)
        # an expired proposal cannot be approved
        run("propose", "star", "gamma INBOX #1", "--reason", "important")
        sid = inkmate.ui_request()["selection"]
        p = R / "ui" / "selections" / f"{sid}.json"
        d = json.loads(p.read_text()); d["ts"] -= inkmate.PROPOSAL_TTL + 10; p.write_text(json.dumps(d))
        v = call(f"/api/selection?id={sid}")[1]
        self.assertEqual(v["status"], "expired")
        self.assertEqual(call("/api/proposal/approve", {"id": sid, "sha256": v["sha256"], "keys": [v["rows"][0]["account"] + "/INBOX/" + v["rows"][0]["key"]]})[0], 409)
        # a selection: shown, then closed by the user (file removed)
        run("ui", "show", "gamma INBOX #1", "--title", "Look")
        sid = inkmate.ui_request()["selection"]
        self.assertEqual(call(f"/api/selection?id={sid}")[1]["title"], "Look")
        self.assertEqual(call("/api/selection/dismiss", {"id": sid})[0], 200)
        self.assertFalse((R / "ui" / "selections" / f"{sid}.json").exists())
        # the long poll hands a new request over at once; the view is reported for Claude
        old = self.request()["id"]  # (the last request named the selection just closed: no longer valid, so not served)
        self.assertIsNone(inkmate.ui_request())
        threading.Timer(0.5, lambda: run("ui", "folder", "Drafts")).start()
        t = time.time()
        c, out = call(f"/api/ui?since={old}&wait=10")
        self.assertLess(time.time() - t, 8)
        self.assertEqual((out["request"]["action"], out["request"]["folder"]), ("folder", "Drafts"))
        self.assertEqual(call("/api/view", {"a": "gamma", "f": "INBOX", "q": "x"})[0], 200)
        view = json.loads((R / "state" / "view.json").read_text())
        self.assertEqual((view["place"], view["sort"]), ("gamma INBOX", "newest"))  # no sort sent: the default
        self.assertEqual(call("/api/view", {"a": "gamma", "f": "INBOX", "sort": "unread"})[0], 200)
        self.assertEqual(json.loads((R / "state" / "view.json").read_text())["sort"], "unread")
        self.assertEqual(call("/api/view", {"a": "gamma", "f": "INBOX", "sort": "__proto__"})[0], 200)
        self.assertEqual(json.loads((R / "state" / "view.json").read_text())["sort"], "newest")  # unknown: the default
        self.assertEqual(call("/api/view", {"a": "gamma", "f": "Secret"})[0], 400)

        # the Claude terminal's theme follows the viewer: the server builds Claude Code's theme from checked colours only
        cols = {"bg": "#151c19", "fg": "#e2ebe7", "muted": "#9db0a8", "accent": "#34D399", "shimmer": "#2a8c69",
                "soft": "#1a3329", "sel": "#1d3a2f", "border": "#66746e", "subtle": "#4c5752"}
        os.environ.pop("INKMATE_CLAUDE_THEMES", None)
        self.assertEqual(call("/api/term-theme", {"mode": "dark", **cols})[0], 404)  # no terminal theme folder
        themes = R / "claude-theme"; themes.mkdir()
        os.environ["INKMATE_CLAUDE_THEMES"] = str(themes)
        try:
            c, out = call("/api/term-theme", {"mode": "light", **cols})
            self.assertEqual((c, out["changed"]), (200, True))
            t = json.loads((themes / "inkmate.json").read_text())
            self.assertEqual((t["base"], t["overrides"]["claude"], t["overrides"]["userMessageBackground"]), ("light", "#34d399", "#1a3329"))
            self.assertEqual(call("/api/term-theme", {"mode": "light", **cols})[1]["changed"], False)  # same: not rewritten
            self.assertEqual(call("/api/term-theme")[1]["base"], "light")
            for bad in ({"mode": "sepia", **cols}, {"mode": "dark", **cols, "accent": "red"},
                        {"mode": "dark", **cols, "accent": "#34d39"}, {"mode": "dark", **cols, "extra": "#000000"},
                        {"mode": "dark", **{k: v for k, v in cols.items() if k != "sel"}}, {"mode": "dark", **cols, "bg": 3}):
                self.assertEqual(call("/api/term-theme", bad)[0], 400, bad)
            self.assertEqual(json.loads((themes / "inkmate.json").read_text())["base"], "light")  # nothing bad written
        finally:
            os.environ.pop("INKMATE_CLAUDE_THEMES", None)

    def test_push_unread(self):
        """An unread mark goes to the server as -FLAGS \\Seen (read marks as before)."""
        class M:
            def __init__(s): s.log = []
            def select(s, f): return "OK", [b"1"]
            def uid(s, *a): s.log.append(a); return "OK", [None]
        k = self.keys()["Gamma 5"]["key"]
        umap = inkmate._uid_map(self.acct, "INBOX"); umap["map"][k] = 7; inkmate._save_uid_map(self.acct, "INBOX", umap)
        inkmate.mark_seen(self.acct, "INBOX", k, False)
        m = M()
        self.assertEqual(inkmate.push_seen(self.acct, m), 1)
        self.assertEqual(m.log, [("STORE", "7", "-FLAGS.SILENT", "(\\Seen)")])
        with inkmate._pending(self.acct) as q:
            self.assertFalse(q.get("INBOX"))
        # the old queue format (a list of keys to mark read) is still understood
        (self.acct.dir / inkmate.PENDING_FILE).write_text(json.dumps({"INBOX": [k]}))
        m = M()
        self.assertEqual(inkmate.push_seen(self.acct, m), 1)
        self.assertEqual(m.log, [("STORE", "7", "+FLAGS.SILENT", "(\\Seen)")])


class FakeIdleServer:
    """A tiny IMAP server on a real socket: LOGIN, CAPABILITY, EXAMINE/SELECT, NOOP, IDLE/DONE, LOGOUT. `send(line)`
    pushes an untagged line to the client while it idles; `noop_lines` are answered to the next NOOP."""

    def __init__(self, idle=True):
        import socketserver
        self.idle, self.log, self.noop_lines, self.conns = idle, [], [], []
        srv = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    self.serve()
                except OSError:  # the client went away (the tests drop connections on purpose)
                    pass

            def serve(self):
                srv.conns.append(self)
                caps = "IMAP4rev1 IDLE" if srv.idle else "IMAP4rev1"
                self.wfile.write(f"* OK [CAPABILITY {caps}] fake ready\r\n".encode())
                while True:
                    ln = self.rfile.readline()
                    if not ln:
                        return
                    parts = ln.decode().rstrip("\r\n").split(" ", 2)
                    if len(parts) < 2:
                        continue
                    tag, cmd = parts[0], parts[1].upper()
                    srv.log.append(cmd)
                    out = []
                    if cmd == "CAPABILITY":
                        out.append(f"* CAPABILITY {caps}")
                    elif cmd in ("EXAMINE", "SELECT"):
                        out += ["* 4 EXISTS", "* 0 RECENT", "* OK [UIDVALIDITY 1] ok"]
                        out.append(f"{tag} OK [{'READ-ONLY' if cmd == 'EXAMINE' else 'READ-WRITE'}] done")
                        self.wfile.write(("\r\n".join(out) + "\r\n").encode())
                        continue
                    elif cmd == "NOOP":
                        out += srv.noop_lines
                        srv.noop_lines = []
                    elif cmd == "IDLE" and srv.idle:
                        self.wfile.write(b"+ idling\r\n")
                        done = self.rfile.readline()
                        srv.log.append(done.decode().strip())
                        self.wfile.write(f"{tag} OK IDLE terminated\r\n".encode())
                        continue
                    elif cmd == "LOGOUT":
                        self.wfile.write(f"* BYE bye\r\n{tag} OK done\r\n".encode())
                        return
                    self.wfile.write(("".join(x + "\r\n" for x in out) + f"{tag} OK done\r\n").encode())

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def send(self, line):
        self.conns[-1].wfile.write(line.encode() + b"\r\n")

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class PushTests(unittest.TestCase):
    """Push (IMAP IDLE on INBOX): inkmate.watch_inbox, and the viewer's Syncer and PushWatch."""

    def setUp(self):
        self.orig = inkmate.imap_open
        self.acct = inkmate.accounts()["alpha"]

    def tearDown(self):
        inkmate.imap_open = self.orig

    def start(self, srv, **kw):
        import imaplib

        def opener(acct):
            M = imaplib.IMAP4("127.0.0.1", srv.port, timeout=10)
            M.login("u", "p")
            return M
        inkmate.imap_open = opener
        self.calls, self.states, self.err, stop = [], [], [], threading.Event()

        def run():
            try:
                inkmate.watch_inbox(self.acct, lambda: self.calls.append(time.monotonic()), stop,
                                    lambda mode, msg: self.states.append(mode), **kw)
            except Exception as e:
                self.err.append(e)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t, stop

    def wait(self, cond, secs=5):
        end = time.monotonic() + secs
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.02)
        return False

    def test_idle(self):
        srv = FakeIdleServer()
        t, stop = self.start(srv, round_secs=1.0, debounce=0.2)
        self.assertTrue(self.wait(lambda: "IDLE" in srv.log), srv.log)
        self.assertEqual(self.states, ["idle"])
        self.assertIn("EXAMINE", srv.log)  # INBOX opened read-only
        srv.send("* OK Still here")  # a keepalive is no change
        time.sleep(0.4)
        self.assertEqual(self.calls, [])
        srv.send("* 5 EXISTS")  # a new mail ...
        srv.send("* 1 RECENT")
        srv.send("* 5 FETCH (FLAGS ())")  # ... and its flags: one call for all three
        self.assertTrue(self.wait(lambda: len(self.calls) == 1))
        time.sleep(0.4)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.wait(lambda: srv.log.count("IDLE") >= 2, 4), srv.log)  # the round is renewed
        self.assertIn("DONE", srv.log)
        srv.send("* 3 EXPUNGE")  # removed elsewhere
        self.assertTrue(self.wait(lambda: len(self.calls) == 2))
        stop.set()
        t.join(3)
        self.assertFalse(t.is_alive())
        self.assertEqual(self.err, [])
        self.assertFalse({"STORE", "SELECT", "COPY", "MOVE", "EXPUNGE", "APPEND"} & set(srv.log), srv.log)  # changes nothing
        srv.close()

    def test_bye_and_closed_connection_raise(self):
        srv = FakeIdleServer()
        t, stop = self.start(srv, round_secs=30)
        self.assertTrue(self.wait(lambda: "IDLE" in srv.log))
        srv.send("* BYE server shutting down")
        t.join(3)
        self.assertFalse(t.is_alive())
        self.assertIsInstance(self.err[0], inkmate.PushLost)
        srv2 = FakeIdleServer()
        t, stop = self.start(srv2, round_secs=30)
        self.assertTrue(self.wait(lambda: "IDLE" in srv2.log))
        srv2.conns[-1].connection.shutdown(2)  # the network drops
        t.join(3)
        self.assertFalse(t.is_alive())
        self.assertTrue(self.err and isinstance(self.err[0], (inkmate.PushLost, OSError)), self.err)
        srv.close(); srv2.close()

    def test_poll_without_idle(self):
        srv = FakeIdleServer(idle=False)
        t, stop = self.start(srv, poll_secs=0.2)
        self.assertTrue(self.wait(lambda: self.states == ["poll"]))
        self.assertTrue(self.wait(lambda: srv.log.count("NOOP") >= 2))
        self.assertEqual(self.calls, [])
        srv.noop_lines = ["* 6 EXISTS"]
        self.assertTrue(self.wait(lambda: len(self.calls) == 1))
        stop.set()
        t.join(3)
        self.assertFalse(t.is_alive())
        self.assertNotIn("IDLE", srv.log)
        srv.close()

    def test_syncer_schedule(self):
        s = webview.Syncer(100)
        runs = []
        s.run_once = lambda account=None: runs.append(account)
        threading.Thread(target=s.loop, daemon=True).start()
        self.assertTrue(self.wait(lambda: runs == [None]))  # a full sync at start
        s.request("alpha")
        self.assertTrue(self.wait(lambda: runs == [None, "alpha"]))  # push: that account only
        self.assertGreater(s.st["next"], time.time() + 90)  # the full sync stays due in ~100s
        s.request()  # Sync button: full
        self.assertTrue(self.wait(lambda: runs == [None, "alpha", None]))
        s.request("alpha"); s.request("beta")  # several accounts at once: one full sync
        self.assertTrue(self.wait(lambda: len(runs) == 4))
        time.sleep(0.2)
        self.assertEqual(runs[3:], [None])

    def test_pushwatch_resyncs_after_reconnect(self):
        s = webview.Syncer(100)
        asked = []
        s.request = lambda account=None: asked.append(account)
        pw, stop = webview.PushWatch(s), threading.Event()
        pw.running["alpha"] = (pw.settings(self.acct), stop)
        pw.set_state(self.acct, stop, "idle")
        self.assertEqual(asked, [])  # the first connect: the start's full sync covers it
        pw.set_state(self.acct, stop, "down", "network")
        pw.set_state(self.acct, stop, "idle")
        self.assertEqual(asked, ["alpha"])  # back after a drop: sync what came meanwhile
        self.assertEqual(s.st["push"]["alpha"]["mode"], "idle")
        pw.set_state(self.acct, threading.Event(), "down")  # an old watcher of a changed account is ignored
        self.assertEqual(s.st["push"]["alpha"]["mode"], "idle")


if __name__ == "__main__":
    unittest.main(verbosity=2)
