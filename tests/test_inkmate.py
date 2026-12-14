#!/usr/bin/env python3
"""Offline tests (stdlib unittest). Everything runs in a temp INKMATE_ROOT with fake accounts and a MOCK
SMTP; nothing touches real mail, the keyring or the network.   Run: python3 tests/test_inkmate.py"""
import email, email.utils, hashlib, json, mailbox, os, subprocess, sys, tempfile, threading, time, unittest
import urllib.error, urllib.request
from email import policy
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="inkmate-test-")
os.environ["INKMATE_ROOT"] = TMP
sys.path.insert(0, str(HERE))
import inkmate, webview  # noqa: E402

R = Path(TMP)
for d in ("config/accounts", "config/signatures", "drafts", "sent", "files", "attachments", "state"):
    (R / d).mkdir(parents=True)
(R / "config/settings.json").write_text('{"default_account":"alpha"}')
for i, (prov, extra) in enumerate((("imap", {"imap_host": "i.test", "smtp_host": "s.test"}), ("gmail", {}))):
    n = ("alpha", "beta")[i]
    (R / f"config/accounts/{n}.json").write_text(json.dumps({
        "provider": prov, "address": f"{n}@example.test", "name": n.title(),
        "folders": ["INBOX", "Sent Items"] if i == 0 else ["INBOX", "[Gmail]/Sent Mail"], **extra}))
    (R / f"config/signatures/{n}.txt").write_text(f"-- \n{n.title()} Tester\n{n}@example.test\nhttps://{n}.example.test\n")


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

SENT = []


class FakeSMTP:
    def __init__(s, a): s.a = a
    def __enter__(s): return s
    def __exit__(s, *x): pass
    def send_message(s, m): SENT.append((s.a.id, str(m["From"]), str(m["Subject"])))


inkmate.smtp_open = lambda acct: FakeSMTP(acct)


def run(*args):
    return subprocess.run([sys.executable, str(HERE / "inkmate.py"), *args], capture_output=True, text=True,
                          input="", env={**os.environ, "INKMATE_ROOT": TMP})


def run_in(root, *args, stdin=""):  # always an explicit (empty) stdin: a prompt must never wait on the caller's terminal
    env = {**os.environ, "INKMATE_ROOT": str(root), "INKMATE_SECRETS_DIR": str(root / "secrets")}  # never the real keyring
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
        self.assertEqual((self.root / "config/signatures/work.txt").read_text(), "-- \nAnn\nOrg\n")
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

    def test_firewall_hosts_follow_accounts(self):
        run_in(self.root, "account", "add", "outlook", "--non-interactive", "--address", "a@example.test", "--id", "w",
               "--client-id", self.GUID, "--no-login")
        out = run_in(self.root, "firewall-hosts").stdout.split()
        self.assertEqual(sorted(out), ["login.microsoftonline.com:443", "outlook.office365.com:993", "smtp.office365.com:587"])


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
