# Inkmate TODO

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
- **Viewer paging on the server.** The browser still gets the whole list of a folder (about 2 MB for 4600 mails, about
  50 MB for 100k). Ask the server only for the visible rows (`/api/list?offset=&limit=`, plus a total), search results in
  pages too, and replace the 5-second re-listing with a change counter that sync and the index update bump.
- **Faster, smarter sync.** Fetch in batches of 50-100 mails per IMAP request (a big first Gmail sync is several times
  faster; Gmail allows about 2.5 GB of IMAP download a day, progress is saved). Spot Gmail duplicates across labels with
  `X-GM-MSGID`; never sync "All Mail". Read/unread is synced both ways now (a full FLAGS fetch each sync);
  make it cheaper with CONDSTORE/QRESYNC where the server has it, and follow deletions too. Optionally
  headers only for old mail, the body on demand.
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
