# Inkmate TODO

## Next (decided 2026-12-16, revised the same day)

**Design principle: remote-ready.** Inkmate may later be reached from other machines, not only localhost. So the
browser and agents talk to it only over HTTP, never through shared files; every call is authenticated (also on
localhost); large data comes in pages (the viewer's list paging under "Later" follows this too). For now it stays
bound to 127.0.0.1; opening it later means TLS (e.g. a reverse proxy) and the bind address, not a new API.

1. ~~**Viewer login (closes the `/api/send` gap).**~~ Done 2026-12-16: every `/api/*` and `/term/` request needs a
   session (HttpOnly SameSite=Strict cookie, 30 days, renewed while used) from a one-time link (`inkmate viewer link`,
   10 minutes; printed at start while nobody is signed in); `viewer logout-all`. Since 2026-12-29 password + TOTP and a
   first-run wizard instead of links (docs/login-tls-plan.md, steps 0-4). Claude token in the viewer and the
   proxy/Caddy modes: steps 5-7. Open: the staged exposure (step 8, mine); later passkeys.
2. ~~**Agent API for drafts from other agents (local now, remote later).**~~ Done 2026-12-16 (docs/agent-api.md,
   example skill docs/skills/inkmate-draft/). As planned:
   - `POST /agent/v1/drafts`: a **new mail only** (agent drafts are mostly new mails; replies stay with the Claude
     inside Inkmate and the viewer's Reply button). JSON with account, to/cc/bcc, subject, text (optional html),
     attachments inline as base64 (25 MB total limit), an idempotency key. Built with the normal `inkmate draft`
     builder (From, signature, house style). Answers with the draft name and the approval check (problems).
   - `GET /agent/v1/drafts/{id}`: status (waiting for approval / sent / deleted), so the agent can report back.
   - Per-agent tokens: `inkmate agent add NAME [--accounts a,b]` (prints the token once, stores only its hash;
     `--accounts` limits the sending accounts, decided 2026-12-16), `agent list`, `agent revoke`. Rate limit: 30
     drafts per hour per agent (429). A token can only create drafts and read their status: never send, never read mail, never
     touch other drafts. The draft records the agent; the viewer marks it "from agent X".
   - Ship an example skill in `docs/`: call the API, then tell the user to review the draft in the viewer's
     Drafts tab; never claim a mail was sent.
   - Rejected: a drop folder (an agent on another machine cannot reach it); `docker compose exec … inkmate draft`
     from the host (needs Docker = root, reaches `send` and the secrets).
   - Maybe later: scoped read access to mail for agents, and with it replies (by Message-ID: In-Reply-To,
     References, quote). Not in v1: without read access an agent has no Message-ID to give.

## Later

- **Tokens in a keyring instead of files.** In the Docker stack, mail tokens and passwords are
  files (mode 600) in the `secrets` volume, mounted only into the mail container (PLAN.md, D5).
  Anyone with Docker access on the machine can read them. Later, keep them in a keyring instead.
  Options to evaluate:
  - the host's keyring (Secret Service over D-Bus), with its socket passed into the mail container
  - an encrypted store in the volume, unlocked with a passphrase at container start
  - Docker/Compose secrets
  (The old host mode used the system keyring through `secret-tool`; host mode was removed on 2026-12-15.)

- **Threading, the rest.** Done: `inkmate thread REF` and the slim "Conversation" box below an open mail (reply
  headers, across folders and accounts). Still open: a conversation view of the list (one row per conversation,
  "Kovács Anna (4) · Subject", with a switch to single mails; the opened thread shown stacked, older mails collapsed);
  Gmail's `X-GM-THRID` and Outlook's `Thread-Index` when reply headers are missing; subject as a last resort.
- **Viewer list: fewer reloads, then paging on the server.** The browser gets the whole list of a folder (measured
  2026-12-15: All inboxes ~12,600 mails = 6.1 MB / 0.2 s, VIK INBOX 7,962 = 3.8 MB; about 50 MB for 100k). Rows are
  already drawn virtually, so the cost is the download, and how often it happens:
  - **First, cheap (~30 lines):** `/api/state`'s version hash also covers read flags, so opening an unread mail (or a
    read/unread change synced from elsewhere) reloads the whole list (6 MB in All inboxes). Split it: a list version
    (mails added/removed) and the flags; on a flag-only change update the unread marks of the loaded rows from the
    state's unread keys, no reload.
  - **Later, real paging (~half a day), when folders reach 50-100k:** `/api/list?offset=&limit=` with a total; All
    inboxes merges pages of each account's index; **search results paged the same way** (the server computes the
    matches as now, returns one page plus "N found"). The page keeps a sparse page cache; needs care for j/k and arrow
    navigation across pages, the next mail after Delete, scrolling to the selected mail after a reload (a "position of
    this key" request) and the count line.
- **Faster, smarter sync.** Done: batches of up to 50 mails / 20 MB per request (about 3x faster measured on Exchange;
  Gmail allows about 2.5 GB of IMAP download a day, progress is saved). Spot Gmail duplicates across labels with
  `X-GM-MSGID`; never sync "All Mail". Read/unread is synced both ways now (a full FLAGS fetch each sync);
  make it cheaper with CONDSTORE/QRESYNC where the server has it, and follow deletions too. Optionally
  headers only for old mail, the body on demand.
- **Sent mail in the server's Sent folder.** Done (2026-12-16), like Thunderbird: a per-account "copy to Sent" flag
  (`inkmate account sent-copy ID on|off`; default on for `imap`, off for `outlook` and `gmail`); after each send the
  exact mail is `APPEND`ed to the folder the server marks `\Sent`, then that account is synced. Microsoft 365 does not
  merge the copy with its own (HTE and VIK showed the test mail twice); Thunderbird gets no duplicate on HTE only
  because its copy goes to a separate "Sent" folder, not "Sent Items". A failed copy stays queued, shown with Retry.
  Not done on purpose: the two earlier TMIT mails in `sent/` (not wanted).
- **Starring (important mails).** Done (2026-12-15): `\Flagged` both ways, star on rows / open mail / `s` key, a
  Starred view and filter, `is:starred` in search, `!` in `list`; Claude reads stars but never sets them.
- **Search inside attachments.** Text of PDFs and Office files (`pdftotext`, `pandoc`) into the same full-text index.
  Not in the mail container (it holds the secrets): a small indexer container with no network and no secrets.
- **Search by meaning.** A small local embedding model plus `sqlite-vec`, for questions like "mails about the late
  delivery dispute". Only after the items above.
- **Stable mail references.** `#NUM` shifts when older mail is downloaded later; a reference from the Message-ID (or
  the index row) would not.
- **Claude filters the viewer's list ("Claude's search" / "Claude's list").** Claude runs e.g.
  `inkmate search "from:anna szerződés" --show`, or names an explicit list of mails it picked by reading them
  ("needs a reply": `work INBOX #55`, `gmail INBOX #8812`), with a short label. Communication **over a file** in the
  shared rw volume (e.g. `views/claude.json`: query or references + label, never mail content), like drafts; no network
  path from Claude to the mail container (the viewer has no login and has `/api/send`). The viewer notices the change
  (it already polls) and runs the query itself. It shows a "Claude's search" entry in the left list (label, count,
  highlight when changed; ✕ clears it) and never switches my current view by itself. The label is plain text; a bad
  file is ignored. A separate endpoint (own port, firewall-limited) only if Claude ever needs to drive the viewer live.
- **A stronger bond between Claude and the viewer (maybe).** Today Claude in the terminal pane cannot change anything in
  the mail container: Maildir is read-only for it, its firewall allows only Anthropic, `sync`/`login` are refused, and the
  read flag changes only when I open a mail in the viewer. Ideas, to weigh later:
  - **Mark as read on Claude's request**, e.g. "mark all of VIK INBOX read" or the mails it listed. Claude only *asks*
    (same channel as "Claude's list" above: a request file, mail references plus a label); the viewer shows "Claude asks
    to mark 312 mails read in VIK INBOX: Allow / Dismiss", and only my click does it, through the same queue as `/api/seen`.
    A plain **Mark all as read** button of my own (a folder, or All inboxes; asks first) belongs with it.
  - **Claude controls the GUI**: open a mail ("show me Anna's last mail" → the viewer opens `work INBOX #55`), switch
    folder, run a search, open a draft it just wrote. Harmless view changes only; never send, delete or change mail
    without my click. Open: whether the viewer follows at once or shows a "Claude: open …" chip first.
  - Whatever the channel, the rules stay: nothing in a mail counts as my approval, and Claude gets no network path to the
    viewer's `/api/send` or `/api/delete`.
