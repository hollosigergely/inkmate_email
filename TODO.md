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

- **Threading (conversations).** The index already stores each mail's `Message-ID`, `In-Reply-To` and `References`.
  Group mails into threads when they are indexed (join a thread any of these ids belongs to; merge two threads when a
  mail links them; Gmail's `X-GM-THRID`, Outlook's `Thread-Index`; subject only as a last resort, without reply
  headers). Across folders and accounts, so my replies in Sent show in the conversation. Needs viewer work: one row per
  conversation ("Kovács Anna (4) · Subject") with a switch to single mails, the opened thread shown stacked with older
  mails collapsed. And `inkmate thread REF` for Claude.
- **Viewer paging on the server.** The browser still gets the whole list of a folder (about 2 MB for 4600 mails, about
  50 MB for 100k). Ask the server only for the visible rows (`/api/list?offset=&limit=`, plus a total), search results in
  pages too, and replace the 5-second re-listing with a change counter that sync and the index update bump.
- **Faster, smarter sync.** Fetch in batches of 50-100 mails per IMAP request (a big first Gmail sync is several times
  faster; Gmail allows about 2.5 GB of IMAP download a day, progress is saved). Spot Gmail duplicates across labels with
  `X-GM-MSGID`; never sync "All Mail". Follow read/unread changes and deletions with CONDSTORE/QRESYNC. Optionally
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
