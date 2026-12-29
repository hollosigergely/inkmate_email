# Plan: password + TOTP login, first-run wizard, and three deployment modes (local, own proxy, own Caddy)

Status: **steps 0-7 built (2026-12-29); step 8 (staged exposure) open.** Goal: sign in to the viewer from other computers and phones
(Android, iOS) without a shell on the host, reachable over HTTPS, and set up the first password without a shell
secret. Keeps the design principles of TODO.md ("remote-ready", every call authenticated).

Decided 2026-12-20:
- Well-known libraries for the security parts, no hand-written crypto (section 2).
- Certificates from Let's Encrypt, requested by Caddy itself (4.5).
- The agent API stays on localhost in this first version (the proxy answers 404 for `/agent/*`).
- **TOTP is required** once a password exists: no password-only login.
- Sessions stay at 30 days, renewed while used.
- The Claude terminal (`/term/`) stays reachable through the proxy, behind the same login.
- Public exposure comes only after the staged tests in section 6.

Decided 2026-12-21:
- **Three deployment modes**, same code, different settings (section 4): local only (no proxy, no 80/443), behind the
  operator's own reverse proxy (Caddy config snippet provided), standalone with our own Caddy container.
- **Authentication stays on everywhere, also on localhost.** No "auth off" mode.
- **The one-time sign-in link is dropped** (`viewer link`, `/login?code=`, `codes.json`). Sign-in is password + TOTP only.
- **First-run wizard** on a separate setup port on the host's loopback, open only on a fresh install and only for a
  limited time. It sets password + TOTP. The **Claude token** is entered afterwards, from a signed-in session.
- **The wizard is never offered once an account or mail exists.** Deleting `auth.json` does not reopen it.
  Recovery on an existing install is a host-shell command (`viewer password`).

Decided 2026-12-29 (while building):
- The setup wizard answers only loopback and the Docker gateway, not other containers (3.2).
- A new Claude token: the waiting terminal starts Claude by itself; a replaced one applies at the next terminal session.
- Changed from the text below: the client IP is the **last** `X-Forwarded-For` entry, not the first (3.4): the first is
  whatever the client sent.

## 1. What exists (read from the code, 2026-12-20)

- `webview.py`: `ThreadingHTTPServer` + a hand-written `Handler`; standard library only.
- Sign-in: `inkmate viewer link` makes a one-time code (10 min); `GET /login?code=` spends it and sets an HttpOnly,
  SameSite=Strict cookie `inkmate_<port>` (30 days, renewed once a day). Sessions and codes live as SHA-256 hashes in
  `/secrets/viewer/` (`sessions.json`, `codes.json`), mail container only. `logout-all` clears all sessions.
  **All of the link part goes away (3.1).**
- Host check (`local()`): the `Host` header must be in `INKMATE_ALLOWED_HOSTS`. `origin_ok()`: `Origin` must be one of
  those hosts. Cookie `Secure` flag only if `INKMATE_COOKIE_SECURE=1`.
- `viewer_url()` builds `http://<first allowed host>` (used in the printed sign-in link).
- No client IP handling, no rate limiting, no session labels, no way to end one session.
- `/agent/v1/*` uses separate bearer tokens (not sessions). `/term/` proxies a WebSocket to the Claude container.
- `docker-compose.yml` publishes `127.0.0.1:8025` only. The Claude token (`claude setup-token`) is written by
  `docker compose run --rm claude set-token` into the `claude-secrets` volume, mounted only in the `claude` container.

## 2. Target

| Layer | Decision |
|---|---|
| TLS | Modes 2 and 3 only: the operator's proxy or our `caddy` container (profile `proxy`), Let's Encrypt, HSTS |
| First setup | Wizard on a separate loopback port, fresh install only, time-limited (3.2) |
| First factor | Password (argon2id hash in the secrets volume) |
| Second factor | TOTP, **required** (RFC 6238; any authenticator app: Microsoft, Google, Bitwarden, Aegis, 2FAS ...) |
| Recovery | 10 one-time recovery codes; host-shell `viewer password` / `viewer totp reset` (no link, no browser claim) |
| Abuse protection | In-app failure limiter (per client IP + global), real client IP only from a configured trusted proxy |
| Visibility | Session list with device label, last use, sign-out per session |
| Claude token | Entered in the viewer after the first sign-in (3.6); the host command stays as an alternative |

Out of scope here: passkeys (later, with `py_webauthn`), OIDC, push approval, mTLS, the agent API over the internet,
an "auth off" mode.

### Libraries (new, pinned)

| Library | Used for |
|---|---|
| `pyotp` | TOTP codes and the `otpauth://` URI (we add replay protection and rate limiting ourselves) |
| `argon2-cffi` | argon2id password hashing and verification (with rehash check) |
| `segno` | QR code of the TOTP URI (pure Python, no dependencies): inline SVG in the wizard, text QR in the terminal |

- Listed in a new `requirements.txt` with exact versions and hashes; `Dockerfile.mail` installs them with
  `pip install --require-hashes --no-cache-dir -r requirements.txt` at build time only. Nothing is fetched at runtime.
- Only the mail image gets them (the Claude image does not need them).
- Updating them is a normal rebuild; note it in STACK.md.

## 3. Login design

### 3.1 Login state and storage

Files in `/secrets/viewer/` (mode 600, mail container only):

- `auth.json`:

```json
{"password": "<argon2id encoded hash, with its own salt and parameters>",
 "totp": {"secret": "<base32>", "last_step": 0},
 "recovery": ["<sha256>", "..."]}
```

- `setup-done`: marker, written when the first password + TOTP are set (by the wizard or by `viewer password`). **Nothing
  deletes it** except removing the volume. `viewer auth reset` leaves it alone.
- `sessions.json`: as today, with more fields (3.5).
- `codes.json` and `viewer link`: removed. A leftover `codes.json` is deleted at start.

There is no password-only state: setting a password does not finish until TOTP is set up and confirmed with one valid
code, and `POST /login` refuses a password for an account without confirmed TOTP.

Viewer states (decided at start and on every request from the files, nothing cached across a restart):

| State | Condition | Main port (8025) | Setup port (8026) |
|---|---|---|---|
| **Fresh, setup open** | no `auth.json`, no `setup-done`, no account config, no mail in `Maildir/`, within the window | static page "Setup pending: open the setup address on this machine" | wizard |
| **Fresh, setup closed** | the same, window expired | static page "Setup window closed: `docker compose restart mail` or `inkmate viewer setup`" | not listening |
| **Normal** | `auth.json` valid | `/login` (password + code), sessions | not listening |
| **Legacy** | no `auth.json`, but accounts or mail or `setup-done` exist | existing sessions keep working; no new sign-in; Settings offers "Set password and TOTP" | not listening |
| **Locked** | Legacy with no valid session (all expired or cleared) | static page "No password set: run `viewer password` on the host" | not listening |

- The 5 states are the whole story: **no state opens a wizard on an install that has accounts or mail.** In particular,
  deleting `auth.json` (or the whole `viewer` folder except `setup-done`/accounts) gives Legacy/Locked, never Fresh.
- "Account config" = any file in `<data>/config/accounts/`; "mail" = any `Maildir/<account>/` folder. Both checks plus
  the `setup-done` marker make the rule robust against removing any single file.
- Legacy exists for installs that have run before this change: their sessions stay valid and renewed. Setting the
  password (Settings, or `viewer password`) moves them to Normal.

### 3.2 First-run wizard (setup listener)

- A **second `ThreadingHTTPServer` in the mail process**, started only in state "Fresh, setup open". Container port
  `INKMATE_SETUP_PORT` (default 8026), published in compose as `127.0.0.1:8026:8026` only: the Docker bridge gateway
  hides the real source address, so a "loopback only" check inside the app on port 8025 would be unreliable; a separate
  loopback-published port is the check. It is **never** on the main listener and never behind a proxy.
- **Time window:** open for `INKMATE_SETUP_WINDOW` seconds after the mail container starts (default 600). Then the
  listener closes and the main port says so. Reopen: `docker compose restart mail`, or `inkmate viewer setup`
  (fresh install only; refuses otherwise and points to `viewer password`).
- Host/Origin checks apply as on the main port (allowed: `localhost:8026`, `127.0.0.1:8026`).
- Remote server: the operator tunnels in, `ssh -L 8026:127.0.0.1:8026 host`, and opens `http://localhost:8026`. The
  internet never reaches the wizard.
- Steps (one page each, no session, no cookie):
  1. **Password**: type twice, or "generate" (24 random characters, shown once). Minimum length 12.
  2. **Authenticator**: inline SVG QR code of the `otpauth://` URI, plus the Base32 secret as text.
  3. **Confirm**: one valid code. Wrong codes count in the limiter (3.4).
  4. **Recovery codes**: 10 codes, shown once, a tick box "I saved them" before finishing.
- `auth.json` and `setup-done` are written **only at the end**, atomically; until then nothing is stored, a closed
  browser tab leaves the install fresh. The listener then closes and the page sends the user to the main sign-in
  (`INKMATE_PUBLIC_URL` or `http://localhost:8025`). The first real sign-in doubles as the proof that the
  authenticator works.
- Why this is safe: before the wizard there is no account, no mail and no Claude token, so there is nothing to steal;
  the wizard cannot be reached from the network; it closes after 10 minutes and after use; and it never opens again
  once an account or mail exists.
- Residual risk: a local process (another user on a shared machine) that reaches `127.0.0.1:8026` inside the window can
  claim the viewer before the owner. The owner would notice: the wizard is gone, and `viewer status` and `account add`
  print "viewer secured on <date>". If it was not them: `viewer auth reset`, then `viewer password`.

### 3.3 Endpoints (main port)

- `GET /` (not signed in) and `GET /login`: the sign-in page: password, 6-digit code, "use a recovery code" link.
- `POST /login` (form-urlencoded, `Origin` required): checks the limiter, then password **and** code in one request. It
  always evaluates both and answers with one generic error ("Wrong password or code"), so it does not say which part
  was wrong. Success: new session, `303 /`, cookie as now. Failure: 403, or 429 with `Retry-After` when limited.
  No thread sleeps. In states Legacy and Locked it refuses (no password exists).
- `POST /logout` (own session), `GET /api/sessions`, `POST /api/sessions/revoke` (see 3.5).
- `POST /api/auth/password` (signed-in session, for Legacy only): the Settings action; same checks as the wizard
  (password, QR, confirmation code, recovery codes), writes `auth.json` and `setup-done`.
- `POST /api/claude-token` and `GET /api/claude-token` (3.6).
- The password, code and token never appear in a URL, a log line or the printed output (`log_message` stays silent).

### 3.4 Limiter (standard library, in `webview.py`, lock-protected dicts)

- Per client IP: 3 free failures per 15 minutes, then a lock that doubles (30 s, 1 min, 2 min ... max 15 min).
- Global: more than 20 failures in 15 minutes from anywhere, and every login attempt waits 60 s (a single-user app
  can afford it; stops spread-out guessing). Valid sessions are not affected.
- State is in memory (a restart resets it; an attacker cannot cause a restart). Each failure and each lock prints one
  log line without the secret.
- Client IP: `self.client_address[0]`, or the first `X-Forwarded-For` entry **only if** the connection comes from
  `INKMATE_TRUSTED_PROXY` (address or CIDR; default none). With a proxy configured, a spoofed header from elsewhere is ignored.
- Counts failed passwords, wrong codes, wrong recovery codes, and failed confirmation codes in the wizard and in
  `/api/auth/password`.

### 3.5 Sessions

- `sessions.json` entries gain `label` (parsed from User-Agent, e.g. "Firefox on Android"), `ip` (first seen),
  `last_used` (updated at the daily renew, so one write a day as now), `method` (`password`; old entries are
  `link`). Old entries without these fields keep working.
- Viewer: a small "Sessions" dialog (menu): rows with label, last used, "this browser" mark, **Sign out** per row,
  **Sign out everywhere**. The id sent to the server is a 12-character prefix of the stored hash, never the cookie value.
- The session id is a random 32-byte token as now; a new one is issued at sign-in (no fixation).
- Lifetime unchanged: 30 days, renewed while used.

### 3.6 Claude token, after the first sign-in

Before any password there is no account and no Claude token, so the wizard needs neither. The token is set from a
signed-in session:

- After the first sign-in, if no token exists, the viewer shows a banner "Claude is not connected" and a dialog:
  run `claude setup-token` on any computer with Claude Code (uses the subscription), paste the token here.
  The Claude terminal pane stays disabled ("connect Claude first") until it exists.
- `POST /api/claude-token` (session + Origin): writes the token file in `/claude-secrets/` (mode 600, the same file
  `set-token` writes). **Write-only:** `GET /api/claude-token` returns only `{"set": true|false}`; the token is never
  logged, never returned, never shown again. Changing it later (rotation) uses the same dialog from a remote browser.
- Compose: `claude-secrets` is mounted **read-write into `mail`** as well as into `claude`. The mail container is the
  trusted one (it already holds the mail secrets and the viewer sessions); the Claude container, the untrusted one,
  still never sees mail secrets or `auth.json`. A compromise of `mail` now also exposes the Claude token (the
  subscription); note it in STACK.md.
- The host command `docker compose run --rm claude set-token` stays as an alternative.
- To check in the build step: whether a running `claude` container picks up a new or changed token file (per
  terminal start, or only at container start). If only at start, the viewer asks the claude container to re-read it
  (small authenticated hand-over), never restart it from the web.

### 3.7 Commands (run on the host with `docker compose exec mail inkmate ...`; the operator's own commands)

- `viewer password [--generate]`: set or change the password (prompts twice, hidden). When no TOTP exists it continues
  with the TOTP setup. On a fresh install it is an alternative to the wizard (writes `setup-done` too). Changing the
  password keeps sessions; `--logout-all` also ends them. **This is the recovery path** on an existing install.
- `viewer totp setup | reset`: creates a secret, prints the `otpauth://` URI, the Base32 secret and a text QR code
  (`segno`), asks for one valid code to confirm, then prints new recovery codes once. `reset` replaces the secret and
  recovery codes (lost authenticator). `viewer totp status`.
- `viewer auth reset`: deletes password, TOTP secret and recovery codes and ends all sessions (asks first), then says
  "now run `viewer password`". **It does not reopen the wizard and keeps `setup-done`**: the wizard is not an option
  on an install that has mail.
- `viewer setup`: reopens the wizard window for 10 minutes. Fresh install only; otherwise refuses and points to
  `viewer password`.
- `viewer status`: shows the state (3.1), password set, TOTP set, "secured on <date>", number of sessions, Claude
  token set or not, whether the setup window is open.
- `viewer logout-all`: as today. `viewer link`: **removed.**
- **Claude never runs** `viewer password`, `viewer totp ...`, `viewer auth ...`, `viewer setup`,
  `docker compose run claude set-token` (they print or change secrets), same rule as `agent add`. Replace the
  `viewer link` rule in CLAUDE.md and `container/claude/CLAUDE.md` with this list.

### 3.8 Rules that stay

- `INKMATE_COOKIE_SECURE=1` is required when a proxy is configured (the proxy compose file sets it).
- Cookie name today depends on the Host header port; behind a proxy on 443 it becomes `inkmate_80`. Make it explicit
  (`INKMATE_COOKIE_NAME`, default as today) so it does not depend on a header the proxy forwards.
- The agent API (`/agent/v1/*`, bearer tokens) is unchanged and independent of the viewer login.

## 4. Deployment modes

One code base, one `docker-compose.yml`; the mode is only settings and which extra pieces run. Password + TOTP and the
whole login design apply in all three.

| | Mode 1: local only | Mode 2: behind your own proxy | Mode 3: standalone with our Caddy |
|---|---|---|---|
| Containers | `mail`, `claude` | `mail`, `claude`, your proxy (not ours) | `mail`, `claude`, `caddy` |
| Ports on the host | `127.0.0.1:8025` (viewer), `127.0.0.1:8026` (setup) | as mode 1; your proxy reaches `mail:8025` (shared Docker network or a bound address) | as mode 1, plus `caddy` on 80 and 443 |
| TLS | none (loopback) | your proxy | Caddy, Let's Encrypt |
| Settings | none (defaults) | `INKMATE_ALLOWED_HOSTS`, `INKMATE_TRUSTED_PROXY`, `INKMATE_PUBLIC_URL`, `INKMATE_COOKIE_SECURE=1` | `COMPOSE_PROFILES=proxy`, `INKMATE_DOMAIN`, optional `INKMATE_ACME_EMAIL` |
| First setup | wizard on `localhost:8026` | wizard through `ssh -L 8026:...` or on the host | the same as mode 2 |
| Staged exposure (6) | not needed | yes | yes |

Mode 1 is today's default and what `docker compose up -d` does without any setting. The wizard still runs on first
start; the browser connects to `http://localhost:8026` printed in the logs.

### 4.1 Settings (the code reads only these; no host name or address is in it)

| Setting | Purpose | Default |
|---|---|---|
| `INKMATE_DOMAIN` | public name, certificate subject, allowed host (mode 3) | none (required with the profile) |
| `PROXY_BIND` | address Caddy's ports are published on (mode 3) | `0.0.0.0` |
| `INKMATE_ALLOWED_HOSTS` | accepted `Host` values (with port when not 80/443) | local addresses (+ the domain in mode 3) |
| `INKMATE_TRUSTED_PROXY` | address or CIDR whose `X-Forwarded-For` is believed | none (no proxy) |
| `INKMATE_PUBLIC_URL` | address used where the viewer names itself (wizard redirect, printed hints) | `http://localhost:8025` |
| `INKMATE_COOKIE_SECURE`, `INKMATE_COOKIE_NAME` | cookie flags and name | as today |
| `INKMATE_SETUP_PORT`, `INKMATE_SETUP_WINDOW` | setup listener port and window (seconds) | 8026, 600 |
| `INKMATE_ACME_EMAIL`, ACME staging switch | Let's Encrypt contact and test CA | none, off |

Another port (for example 8443) is just an `INKMATE_ALLOWED_HOSTS` entry with the port.

### 4.2 Mode 3: our Caddy container

- `caddy` is a service of `docker-compose.yml` under the compose **profile `proxy`**, so `docker compose up -d` behaves
  as today (mode 1) until the operator sets `COMPOSE_PROFILES=proxy` in `.env`.
  - `caddy` service, image `caddy:2` pinned by digest, `read_only`, `cap_drop: ALL`, `cap_add: NET_BIND_SERVICE`,
    `no-new-privileges`; volumes `caddy-data` (certificates) and `caddy-config`; ports `80` and `443` bound to
    `${PROXY_BIND:-0.0.0.0}`; config from a read-only `Caddyfile` mount.
  - `mail` environment (from `.env` when the profile is on): `INKMATE_ALLOWED_HOSTS=${INKMATE_DOMAIN},localhost:8025,127.0.0.1:8025`,
    `INKMATE_COOKIE_SECURE=1`, `INKMATE_TRUSTED_PROXY=<Caddy's address on the compose network>`,
    `INKMATE_PUBLIC_URL=https://${INKMATE_DOMAIN}`. `INKMATE_DOMAIN` has no default: with the profile on and no domain,
    `docker compose` stops with a clear message.
  - The loopback publications `127.0.0.1:8025` and `127.0.0.1:8026` stay (local use, agent API, wizard, break-glass).
    **Caddy proxies only port 8025, never the setup port.**
- `Caddyfile`:

```
{
    email {$INKMATE_ACME_EMAIL}   # optional, from .env, never committed: Let's Encrypt expiry notices
    # acme_ca https://acme-staging-v02.api.letsencrypt.org/directory   (enabled by an env switch while testing)
}

{$INKMATE_DOMAIN} {
    encode zstd gzip
    header Strict-Transport-Security "max-age=31536000"
    @agent path /agent/*
    respond @agent 404            # the agent API is localhost-only in the first version
    reverse_proxy mail:8025
}
```

  Caddy keeps the `Host` header, upgrades WebSockets (the `/term/` terminal) by itself and sets `X-Forwarded-For`.
  No response timeout, so the long-poll `/api/ui` works.
- Optional extra layers are a few lines in the same file and documented, not switched on: an IP allowlist
  (`@outside not remote_ip ...` with `respond 403`), mTLS client certificates.

### 4.3 Mode 2: your own proxy

For an operator who already runs Caddy, nginx or Traefik. We ship `docs/proxy/` with a **Caddyfile snippet** (the site
block above, to paste into the existing Caddyfile, `reverse_proxy` to the address where `mail:8025` is reachable) and
short **nginx** and **Traefik** equivalents. Every proxy must:

- keep the `Host` header (it is checked against `INKMATE_ALLOWED_HOSTS`),
- forward WebSockets (`/term/`),
- set no response timeout (long poll `/api/ui`; nginx: `proxy_read_timeout` high, `proxy_buffering off`),
- set `X-Forwarded-For`, and the operator sets `INKMATE_TRUSTED_PROXY` to that proxy's address,
- answer 404 for `/agent/*`,
- **not** forward the setup port (8026).

How the proxy reaches the viewer: join the proxy to the compose network (an `external` network entry in an
`docker-compose.proxy-network.yml` override), or publish `8025` on an address the proxy can reach (not `0.0.0.0`
without a firewall). The `.env` carries `INKMATE_ALLOWED_HOSTS`, `INKMATE_TRUSTED_PROXY`, `INKMATE_PUBLIC_URL`,
`INKMATE_COOKIE_SECURE=1`.

### 4.4 What stays configurable in code

The app works behind any reverse proxy as long as it keeps `Host`, forwards WebSockets and sets `X-Forwarded-For`.
Nothing in the code names a domain, a proxy or an address.

### 4.5 Certificates: Let's Encrypt through Caddy (mode 3)

Caddy requests and renews the certificate by itself (HTTP-01 / TLS-ALPN-01 challenge), no plugin and no custom build.
Prerequisites, all outside the code and for whoever runs the stack:

- A public DNS name (`INKMATE_DOMAIN`) whose A record (and AAAA, if IPv6 is used) points to the machine's public
  address. A dynamic IP needs a dynamic-DNS update.
- Ports **80 and 443** from the internet reach the Caddy container (router port forward, firewall rule). Port 80 is
  needed for the challenge and only redirects to HTTPS otherwise.
- First try with Let's Encrypt's **staging** CA (env switch, see the Caddyfile) so a mistake does not hit the production
  rate limits; then switch to production. Staging certificates are not trusted by browsers: expected in stage C below.
- Caddy stores account and certificates in the `caddy-data` volume.

### 4.6 Things to check before it works

- The mail container's firewall (`container/firewall.sh`) must accept connections from the Caddy container / the
  operator's proxy (inbound on 8025) and from the Docker gateway to the setup port (inbound on 8026). Read the INPUT
  rules and test; change only if needed.
- Docker publication on `127.0.0.1` really keeps 8025 and 8026 off the LAN (check with a second machine).
- The local address `http://127.0.0.1:8025` must keep working next to the public name (both in
  `INKMATE_ALLOWED_HOSTS`). `INKMATE_COOKIE_SECURE=1` is global: Chrome and Firefox accept a Secure cookie on
  `localhost`, Safari does not, so local sign-in in Safari would fail. Check this; if it matters, make the flag depend
  on the request (the proxy sets `X-Forwarded-Proto: https`, trusted only from the proxy).
- `./stack-backup.sh`: `caddy-data` need not be backed up (certificates are re-issued), but a restore re-requests them
  (Let's Encrypt has rate limits; mention in STACK.md). The backup must include `setup-done` (it is in the secrets
  volume); a restore onto a fresh volume set therefore does not reopen the wizard over restored mail.
- Proxy-level rate limiting (Caddy has none in the stock build) is not used; the in-app limiter covers it.

## 5. Order of work

0. **Dependencies:** `requirements.txt` with pinned versions and hashes, install step in `Dockerfile.mail`, rebuild, check
   that the image still starts and the firewall is unaffected.
1. **App groundwork:** trusted-proxy client IP, `INKMATE_PUBLIC_URL`, explicit cookie name, limiter. Tests.
2. **Sessions metadata** and the Sessions dialog, `POST /logout`, per-session revoke.
3. **Password + TOTP together:** `viewer password`, `viewer totp`, `viewer auth reset`, `POST /login`, the form, recovery
   codes, replay protection, limiter wired in. Tests. (They ship together: there is no password-only state.)
4. **State machine, wizard and removal of the link:** the five states (3.1) from the files, the setup listener and
   wizard (3.2), `viewer setup`, `POST /api/auth/password` for Legacy, `viewer status`, delete `viewer link`, `?code=`
   and `codes.json`. **Migrate every test and script that signs in with `viewer link`** (test stack, e2e, screenshot
   checks) to the wizard or `viewer password`, with `pyotp` generating the code in the tests; one shared helper
   `setup_and_login`.
5. **Claude token step:** `claude-secrets` into `mail`, `POST/GET /api/claude-token`, banner and dialog, terminal pane
   gated on the token, check how the `claude` container picks up a changed token (3.6).
6. **Deployment modes:** `caddy` service with profile `proxy`, `Caddyfile`, `docs/proxy/` snippets for mode 2, firewall
   check, WebSocket and long-poll check, test compose file extended so the test stack can run it.
7. **Docs and rules:** STACK.md (threat notes, three modes, wizard, token mount, dependencies), `docs/inkmate.md`,
   README (first start, remote use), CLAUDE.md and `container/claude/CLAUDE.md` (Claude never runs the new
   secret-touching commands; remove `viewer link`), TODO.md.
8. **Staged exposure** (section 6), each stage only after the previous one passed.

Steps 1-5 run on plain HTTP on localhost with the test stack (mode 1); a password is only to be used over a network once
step 6 is in place.

## 6. Tests and staged exposure

### 6.1 Automated

- Offline (`tests/test_inkmate.py`): password hash round trip and rehash, TOTP window and replay (the code generation
  itself is the library's), recovery code used once, limiter (per IP, global, trusted-proxy header ignored from other
  peers), session metadata migration, no password-only login.
- **State machine:** fresh with no files is "setup open"; each of these alone gives "not fresh" (Legacy or Locked): an
  account config, a `Maildir/<account>/` folder, `setup-done`, a leftover session; deleting `auth.json` on an install
  with accounts never opens the wizard; `viewer auth reset` keeps `setup-done`; `viewer setup` refuses when not fresh;
  the setup listener closes after the window and after completion; nothing is written if the wizard is abandoned.
- Test stack (separate compose project, never the live one): wizard end to end on 8026 (password, QR, code, recovery
  codes), then `POST /login` with right and wrong password, with and without code, 429 behaviour, Origin required,
  cookie flags (`Secure` when set), revoke one session leaves the other; the Claude token endpoint is write-only and
  needs a session; 8026 is not reachable through the proxy.
- Proxy: Caddy with `tls internal` on a test name; `/term/` WebSocket and `/api/ui` through it; `/agent/*` answers 404;
  the setup port is not proxied.

### 6.2 Stages (each has to pass before the next; modes 2 and 3)

| Stage | Reachable from | Certificate | Checks |
|---|---|---|---|
| A | localhost, test stack | none | all of 6.1 |
| B | one LAN address (`PROXY_BIND`), live stack | `tls internal` | sign in from a phone and a second computer; Sessions dialog; limiter locks after wrong tries; Safari/Chrome cookie behaviour; `docker compose stop caddy` as the kill switch |
| C | internet, ports forwarded | Let's Encrypt **staging** | DNS and port 80/443 reachable; certificate issued (untrusted by browsers); logs show real client IPs, not the proxy's; port 8026 closed from outside |
| D | internet | Let's Encrypt production | sign in over HTTPS from outside the LAN; failed tries from a second network are limited; one week of watching `docker compose logs mail caddy` before relying on it |

Rollback at any stage: stop the proxy (the viewer stays on `127.0.0.1`), then `viewer logout-all`.

## 7. Threats and what this does not cover

- Covered: online guessing (limiter, long password, TOTP), a stolen password alone (needs the code), sniffing (TLS),
  a lost phone (revoke from another session or `logout-all`), forged `X-Forwarded-For` (trusted proxy only), claiming
  an empty install from the network (wizard on loopback only, time-limited), re-opening setup over existing mail
  (never offered), a deleted `auth.json` (fails closed).
- Not covered: phishing of password plus a live code (passkeys would fix this, later); malware on a signed-in browser;
  anyone with Docker access to the host (can read the secrets volume, as before); a compromised phone running the
  authenticator and the browser at once; vulnerabilities in the hand-written HTTP server (`http.server`) that is now
  reachable from the internet, and in Caddy and the libraries (keep images updated); **a local user on a shared host
  claiming a fresh install during the 10-minute window** (3.2: noticed, then `viewer auth reset` and `viewer password`).
- **What a stolen session gives an attacker** (it is more than reading mail). The Claude container has no mail
  credentials, no `send` and outbound access only to Anthropic, and that limits what Claude itself can do. But the
  viewer, not Claude, holds the powers: whoever is signed in can read all mail, delete mail, write a draft and press
  **Approve & send**, which sends as any configured account, can use the Claude terminal, which runs under the
  operator's Claude login, and can replace the Claude token. So the damage is "act as the operator in the mail
  viewer", not only "read the mail". That is why TOTP is required and why the staged exposure and the optional extra
  layers (4.2) exist.
- The Claude token is now also held by the trusted `mail` container (3.6): a compromise of `mail` exposes it, which
  it did not before. The untrusted `claude` container still never sees mail secrets or `auth.json`.
- A leaked password hash is slow to crack (argon2id) but a short password would still fall: hence the length minimum.

## 8. Open points

None block steps 0-4. Later:

1. **How the `claude` container picks up a new token** (3.6): per terminal start or only at container start; decides
   whether a small hand-over is needed. Check in step 5.
2. **Firewall for 8026** and Docker's loopback publication (4.6): check in step 4.
3. **Deployment inputs** (needed from stage B/C on, not for the design): the domain name, whether ports 80/443 can be
   forwarded to the machine (router, ISP blocking, CGNAT), and an optional address for Let's Encrypt expiry notices.
4. **Safari on localhost** with the Secure cookie (4.6): check in stage B; the fallback is the per-request flag.
5. **Later, not now:** the agent API over the internet, and passkeys.
