#!/usr/bin/env python3
"""Test stacks only: set up sign-in on a FRESH viewer through its wizard, sign in, print the session cookie
(name=value) on stdout. The throwaway password and TOTP secret go to stderr (to sign in by hand with KEEP=1).
    tests/setup_and_login.py http://localhost:VIEWER_PORT http://localhost:SETUP_PORT
Standard library only (its own RFC 6238 code also checks that the viewer's codes are the standard ones)."""
import base64, hashlib, hmac, re, struct, sys, time, urllib.error, urllib.parse, urllib.request


def totp(secret, step):
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    mac = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    o = mac[-1] & 15
    return f"{(struct.unpack('>I', mac[o:o + 4])[0] & 0x7fffffff) % 1000000:06d}"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):
        return None


def post(base, path, fields):
    r = urllib.request.Request(base + path, data=urllib.parse.urlencode(fields).encode(), headers={"Origin": base})
    try:
        with urllib.request.build_opener(NoRedirect()).open(r, timeout=30) as x:
            return x.status, x.headers, x.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read().decode()


def found(pattern, page):
    m = re.search(pattern, page, re.S)
    if not m:
        sys.exit("unexpected page (is the install fresh and the setup window open?):\n" + page[-600:])
    return m.group(1)


viewer, setup = sys.argv[1].rstrip("/"), sys.argv[2].rstrip("/")
page = post(setup, "/", {"step": "generate"})[2]
password = found(r"Your password.*?<code>([^<]+)</code>", page)
secret = found(r"by hand: <code>([A-Z2-7]+)</code>", page)
flow = found(r'name="flow" value="([^"]+)"', page)
step = int(time.time() // 30)
page = post(setup, "/", {"step": "code", "flow": flow, "code": totp(secret, step)})[2]
recovery = found(r"<pre>(.*?)</pre>", page).split()
found(r"(Sign in at)", post(setup, "/", {"step": "finish", "flow": flow, "saved": "1"})[2])
print(f"test sign-in: password {password}  TOTP secret {secret}  recovery code {recovery[0]}", file=sys.stderr)
# the next step's code: the one used by the wizard may not be used again (and a neighbouring step is accepted)
code, headers, page = post(viewer, "/login", {"password": password, "code": totp(secret, step + 1)})
if code != 303:
    sys.exit(f"sign-in failed: {code}")
print(headers["Set-Cookie"].split(";")[0])
