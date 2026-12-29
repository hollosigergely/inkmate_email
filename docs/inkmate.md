# The `inkmate` command

`inkmate` is Inkmate's command line: accounts, sign-in, sync, reading and searching mail, drafts and sending. The web
viewer (`inkmate serve`) and Claude both use the same code and data.

Inkmate runs only as its Docker stack, so every command runs inside a container:

```sh
docker compose exec mail inkmate list    # from the host, in the mail container
inkmate list                             # in the Claude terminal pane (the claude container)
```

In the containers `inkmate` always runs as the unprivileged app user (uid 10001), also when `docker compose exec`
starts it as root. Interactive commands (`account add`, `login`, `delete`) need a terminal: leave out `-T`.

**Which container may run what**

| Command | mail container | claude container |
|---|---|---|
| `account add`, `account remove`, `account rename`, `account sent-copy`, `login`, `sync`, `send`, `delete` | yes | refused |
| `account list`, `list`, `search`, `thread`, `show`, `attachments`, `draft`, `check` | yes | yes |
| `account default`, `scopes`, `serve` | yes | not used |

In the Claude container these are disabled in the code itself (`INKMATE_NO_SEND`), and the container has no secrets and no route to a mail server. Claude also never runs `send` or `delete`
from the host. Mail is sent only by your click on **Approve & send** in the viewer.

## Common rules

- **`--account ID` / `-a ID`** works with every command. Without it: `settings.json`'s `default_account`, otherwise
  the only account; with several accounts and no default, commands ask for `--account`.
- **Account ids** are letters, digits, `-` and `_`, up to 31 characters (e.g. `work`, `TMIT`). They match in any case:
  `tmit` finds `TMIT`.
- **A mail** is named `<account> <folder> #NUM`, e.g. `"work INBOX #55"`. NUM is the mail's position by date in that
  folder (1 = oldest), the same in the viewer and on the command line. Also accepted: `work:INBOX:55`, `"Sent Items 3"`,
  or just `55` (the default account's INBOX). Quote it, the spaces matter.
- **Folders** use local names: a server folder with `/` (`[Gmail]/Sent Mail`) is stored as `[Gmail]_Sent Mail`. Either
  spelling is accepted.
- **Data** lives under `$INKMATE_ROOT` (`/app/data` in the containers): `config/`, `Maildir/`, `drafts/`, `sent/`,
  `attachments/`, `files/`. Secrets are files in `$INKMATE_SECRETS_DIR` (`/secrets`, only in the mail container),
  mode 600. No command ever prints a secret.

## Accounts

### `account add outlook|gmail|imap`

Adds an account. It asks for each value, or takes them as flags with `--non-interactive` (then a missing required value
is an error, not a prompt).

| Flag | Meaning |
|---|---|
| `--address` | the mail address (required) |
| `--id` | short account id (default: the part of the address before `@`) |
| `--display-name` | your name in the From line of sent mail |
| `--tenant` | Outlook only: `organizations` (work/school), `common` (default), or your domain / tenant GUID |
| `--client-id` | Outlook only: your own app registration's Application (client) ID; none is shipped |
| `--imap-host`, `--imap-port` (993), `--imap-security` (`ssl`) | `imap` only |
| `--smtp-host`, `--smtp-port` (587), `--smtp-security` (`starttls`, or `ssl`) | `imap` only |
| `--login-name` | `imap` only: the server login if it differs from the address |
| `--folders` | folders to download, comma separated |
| `--signature-text`, `--signature-file` | the account's signature (saved as `signatures/<id>.txt`; change it later with `inkmate account signature`) |
| `--login` / `--no-login` | sign in right away, or later with `inkmate login` |

Defaults per provider:

| Provider | Servers | Folders | Sign-in |
|---|---|---|---|
| `outlook` | outlook.office365.com, smtp.office365.com:587 | `INBOX`, `Sent Items` | OAuth2 device code |
| `gmail` | imap.gmail.com, smtp.gmail.com:587 | `INBOX`, `[Gmail]/Sent Mail` | app password (needs 2-step verification) |
| `imap` | asked | `INBOX` | password |

Security `none` (plain text) is refused outside the test stack (`INKMATE_ALLOW_INSECURE=1`). The mail container's
firewall picks up a new account's servers within about 20 seconds; no rebuild needed.

```sh
docker compose exec mail inkmate account add gmail
docker compose exec mail inkmate account add imap --non-interactive --id home \
    --address me@example.org --imap-host imap.example.org --smtp-host smtp.example.org --no-login
```

### `account list`

Lists the accounts: id, `(default)`, address, provider, whether it is signed in, folders, and whether sent mail is
copied to the server's Sent folder (and which folder, as found at the last sync).

### `account sent-copy ID on|off`

Like Thunderbird's "Place a copy in: Sent folder": with `on` each mail you send gets a copy in the account's Sent
folder on the server. The default is `on` for `imap` accounts and `off` for `outlook` and `gmail`: Microsoft 365 and
Gmail file every mail sent through them in Sent themselves, so a copy would show up twice there. The folder is the one
the server marks `\Sent` (RFC 6154); without such a mark, the configured folder named like "Sent"; a `"sent_folder"`
entry in the account's config overrides both. If an `imap` server files sent mail itself too (you see each sent mail
twice), turn it `off` for that account. Refused in the Claude container.

### `account default ID`

Makes ID the default account (stored in `config/settings.json`).

### `account signature ID [--text T | --file F]`

Shows the account's signature, or sets it (`--file -` reads standard input, `--text ''` removes it). The `-- ` line is
added. It writes `signatures/<id>.txt` only, so Claude can run it too. A waiting draft gets the new signature when it
is next rebuilt (`draft --update`).

```sh
docker compose exec -T mail inkmate account signature work --file - < sig.txt
```

### `account rename OLD NEW`

Renames an account id. It moves the config, the signature, the downloaded mail (with its sync state and search index),
the unpacked attachments and the stored sign-in (moved, never read), and updates the default. It waits for a running
sync. Drafts and sent mail are not touched: they name the address, not the id. Afterwards restart the viewer:
`docker compose restart mail`.

### `account remove ID [--yes] [--purge]` (also `account delete`)

Removes the account's config, signature and stored sign-in. It asks you to type the id (or `--yes`). Downloaded mail
stays unless `--purge`, which also deletes the mail and the unpacked attachments.

An account config file that cannot be read (empty, not JSON, not UTF-8) does not stop the other commands: it is
skipped with a warning naming the file (delete the file to remove the warning). Config files are written in one step, so a
failed `account add` leaves no half-written file. Text typed at the prompts must be valid UTF-8: a line with a broken
character (e.g. an accented letter half erased with backspace in a terminal) is asked again; such a flag value is refused.

### `login [ID]`

One-time sign-in. Outlook: shows a device code to enter at microsoft.com. Gmail / IMAP: asks for the (app) password.
The token or password is stored in the secrets folder, mode 600. Only in the mail container.

### `scopes`

Outlook only: shows which permissions (scopes) the stored token has. Prints no token.

## Mail

### `sync [ID] [--days N]`

Downloads new mail from all accounts (or one) into `Maildir/<account>/<folder>/` and adds it to the search index.
Downloading opens folders read-only and fetches with `BODY.PEEK`, so it never marks anything read. Mails are fetched
in batches (up to 50 mails or about 20 MB per request; a bigger mail alone), which saves most of the waiting between
requests (about 3x faster on an Exchange mailbox with attachments, more with small mails). Every downloaded
mail is recorded at once (`<folder>/.inkmate-uids.journal`), so a sync that is stopped, killed or crashes continues
where it stopped and never downloads a mail twice. Copies an interrupted download left behind (an unrecorded local mail
byte-identical to a recorded one in the same folder) are removed locally after each download, and once in every folder.
`--max-time SECONDS`: stop cleanly after about that long (the viewer uses 720 s; the next sync continues).

Stars: a star is the server's `\Flagged` (Outlook's flag, Gmail's star) and the Maildir `F` flag here. Every sync takes
the server's stars over; one you set or clear in the viewer changes here at once and on the server in the background
(queued in `Maildir/<account>/.flag-pending.json` if the server cannot be reached). There is no command to set stars:
like read marks they are yours, in the viewer.

Read state: every sync takes the server's read/unread state over (a mail read in Outlook or on the phone shows as read
here too). A mail you open in the viewer is marked read here at once and on the server in the background; if the
server cannot be reached, the mark is queued (`Maildir/<account>/.seen-pending.json`) and the next sync sends it. **The
read flag, the stars you set in the viewer, the mails you delete (see `delete`) and the copy of each mail you send (see
`send`) are the only things Inkmate changes on a mail server**: nothing else is moved, deleted, added or flagged, and `show` (also Claude's) does not mark a mail read. Each mail's server UID is recorded at download in
`<folder>/.inkmate-uids.json`; mails downloaded before that are linked once by their Message-ID.
`--days N`: on the very first sync of a folder, fetch only the last N days. The viewer syncs by itself: new mail in
INBOX by push (one IMAP IDLE connection per account, INBOX opened read-only; the server says when a mail arrives,
the viewer then syncs that account), and a full sync of all folders every 10 minutes (`serve --interval`).

### `list [FOLDER] [-n N]`

The newest N mails (default 20) of a folder (default INBOX), oldest of them first:
`NUM`, `*` = unread, `!` = starred, `@` = has attachments, date, sender, subject.

```sh
inkmate list -n 50
inkmate list "Sent Items" -a work
```

### `search WORDS... [--folder F] [-n N] [--rank]`

Full-text search over all accounts (or `-a ID`), newest first; `--rank` puts the best matches first. Each hit is
printed as `<account> <folder> #NUM`, date, sender, subject and a snippet with the match in `[brackets]`.

| Query | Finds |
|---|---|
| `kovacs szerz` | both words; a word matches by its start, accents ignored (Kovács, szerződés) |
| `"exact phrase"` | the words in this order |
| `-word` | mails without the word |
| `invoice OR számla` | either word |
| `from:anna`, `to:`, `cc:`, `subject:`, `body:` | the word in that part of the mail |
| `after:2025-01`, `before:2025-03-15` | by date (`YYYY`, `YYYY-MM` or `YYYY-MM-DD`; after = from that day on) |
| `is:starred`, `is:unread`, `is:read`, `-is:starred` | starred (Outlook flag / Gmail star), unread, read; alone or with words |

The viewer's search box takes the same queries.

```sh
inkmate search from:anna szerződés after:2025-01
inkmate search --rank '"projekt ütemterv"' -budget -n 50
```

### `show REF`

Prints one mail as plain text: the reference, headers, the body (HTML mail converted to text), then its attachments
(name, type, size).

```sh
inkmate show "work INBOX #55"
inkmate show 55              # the default account's INBOX
```

### `thread REF`

The conversation the mail belongs to, oldest first, across all folders and accounts (your replies in Sent too).
Mails are linked by their reply headers (Message-ID, In-Reply-To, References); `>` marks the one asked for.
Read each with `show`. The viewer shows the same as the "Conversation" box.

### `delete REF`

Deletes one mail after showing it (date, sender, subject) and asking `[y/N]` in the terminal; without a terminal it
refuses, so no program can run it unattended. **Your command, not Claude's**, like the viewer's **Delete** button on a mail.
The mail is removed here at once (file, index) and moved to the account's Trash on the server: the folder the server marks
`\Trash`, else one named Deleted Items, Trash, ... (`UID MOVE`; without MOVE: copy, `\Deleted` and `UID EXPUNGE` of just
that mail). A mail deleted in the Trash folder itself is deleted on the server for good. If the server cannot be reached
the deletion is queued (`Maildir/<account>/.delete-pending.json`) and the next sync does it. A mail whose place on the
server is unknown is removed here only (said so). If the Trash is a synced folder, the next sync downloads it there.

```sh
docker compose exec mail inkmate delete "work INBOX #55"
```

### `attachments REF`

Unpacks the mail's attachments into `attachments/<account>/<folder>/<key>/` (file names made safe) and prints their
paths. Attachments are only ever read as data (e.g. `pdftotext`), never run.

## Drafts and sending

### `draft`

Builds a draft in `drafts/`: `<name>.eml` (what would be sent) and `<name>.preview.html` (to look at in a browser).
It never sends. The sending account is the draft's From: the replied-to mail's account, or `--account`. The account's
signature is written into the draft.

| Option | Meaning |
|---|---|
| `--reply REF` | reply to that mail (To, `Re:` subject, In-Reply-To / References, quoted original) |
| `--reply REF --all` | reply to all (Cc the other recipients, never yourself) |
| `--forward REF` | forward it, with its attachments |
| `--to X --subject S` | a new mail |
| `--to`, `--cc`, `--bcc` | recipients (repeatable; Bcc is shown in the approval, hidden from the recipients) |
| `--subject` | the subject (with `--reply`/`--forward` it replaces the generated one) |
| `--text`, `--text-file` | the body as plain text (the default kind of draft) |
| `--html`, `--html-file` | an HTML body fragment instead: wrapped in the house-style card, sent as plain + HTML |
| `--title` | HTML only: the card's header text (default: the subject) |
| `--attach PATH` | attach a file from `files/`, `attachments/` or `drafts/` (repeatable; about 25 MB in total) |
| `--drop-attach NAME` | with `--forward`: leave this attachment of the original out |
| `--name NAME` | the draft's file name (default: generated from the subject) |
| `--force` | overwrite an existing draft of that `--name` |
| `--no-show` | do not open the draft in the viewer (by default a draft written or updated from the command line opens there) |
| `--update drafts/X.eml` | change that draft in place; options given now change, everything else stays, also edits made by hand in the viewer. A reply/forward stays tied to the mail it was made from (its copy in `drafts/X.files/source.eml`), not to that mail's NUM |

```sh
inkmate draft --reply "work INBOX #55" --text "Thank you, I will check it by Friday."
inkmate draft --to anna@example.org --subject "Plan" --text-file files/plan.txt --attach files/plan.pdf
inkmate draft --update drafts/re-plan.eml --cc bela@example.org
```

### `check drafts/X.eml`

The approval summary: sending account (first), From, To, Cc, Bcc, subject, attachments (name, size, short SHA-256),
encoded size, the draft's SHA-256, and problems (no recipient, no text yet, unknown sending account, too large, ...).
This is what you review before sending.

### `send drafts/X.eml`

Sends that one draft through its account's SMTP server and moves it to `sent/`. It refuses a From that is not a
configured account. With `account sent-copy` on (the default for `imap` accounts) it then puts a copy into the
account's Sent folder on the server (`APPEND`, marked read, exactly the mail that was sent, Bcc included). If that
fails the mail is still sent: the copy stays queued (`Maildir/<account>/.sent-pending.json`), the viewer shows "not
copied to Sent" with **Retry** under the account, and every sync tries again. **This is your command, not Claude's**:
Claude never runs it. The usual way to send is the viewer's **Approve & send**, which sends only if the draft is byte-identical to the summary you approved.

## Claude and the viewer

### `ui open REF | draft FILE | folder NAME | search WORDS | show REFS`

Shows something in the viewer: open browser tabs follow within a second (long poll, `GET /api/ui`). **Only
showing**: a `ui` request never sends, changes, marks read, stars or deletes anything. A tab ignores requests older
than 60 s; while you type, edit a draft or have a dialog open, a toast with **Show** waits instead of a jump.

| Form | Shows |
|---|---|
| `ui open "work INBOX #55"` | that mail. It **stays unread** (a banner says so, with **Mark read**) until you open it yourself, reply to it or press Mark read |
| `ui draft drafts/X.eml` | that draft in the editor |
| `ui folder NAME` | `All inboxes`, `Starred`, `Drafts`, `Files`, or `ACCOUNT [FOLDER]` (default INBOX) |
| `ui search WORDS...` | every mail found (all accounts and folders, newest first, `-n N`, default 200, at most 1000) as a list ("selection") titled `Search: WORDS` (`--title` to change it) |
| `ui search WORDS... --account ID [--folder F]` | that folder with the words in the viewer's search box |
| `ui show REFS... [--title T]` | exactly these mails as a list, in this order ("Claude" in the left list; at most 1000) |

REFS are `"ACCOUNT FOLDER #NUM"` (several per argument are fine), and/or `--refs-file FILE` (`-` = stdin): lines that
start with a reference, e.g. saved `inkmate search` output (snippet and summary lines are skipped). A line that also
shows the mail's date and subject, as `search` prints them, must still match that mail: a NUM shifts when an older
mail is deleted, so instead of showing the wrong mail it refuses ("run the search again").

```sh
inkmate ui open "work INBOX #55"
inkmate search "invoice after:2026-01" -n 100 > /tmp/hits      # then keep only the lines that really match
inkmate ui show --refs-file /tmp/hits --title "Unpaid invoices since January"
```

Requests and selections are files in `ui/` (`request.json`, `selections/<id>.json`; the Claude container can write
there). The viewer server takes nothing from them unchecked: known fields only, accounts and folders that exist, the
list rows are read from the folder indexes (the file names only account, folder and Maildir key). The 20 newest
selections are kept. What the viewer shows (folder, search, or selection) is written to `state/view.json` for Claude, for a folder with the
list's sort (`newest`, `oldest`, `unread`, `starred` or `name`, from the menu above the list).

### `propose delete|star|unstar|read|unread REFS --reason R [--title T]`

Proposes an action on mails (REFS as for `ui show`, at most 500); the user decides in the viewer. **Nothing happens to
any mail before the user approves.** The proposal opens in the viewer under "Claude", with Claude's reason and an
approval bar: untick mails to leave them out, then **Approve…** (a dialog lists the mails and accounts) or **Decline**.
`delete` moves mails to the Trash; a mail already in a Trash folder cannot be proposed (that would delete it for good,
which stays the user's own Delete).

Approve (`POST /api/proposal/approve`, signed-in viewer only) names the proposal's SHA-256 as shown and the ticked
mails; the server carries out exactly those, only if the proposal is still waiting and unchanged (else 409, and the
page shows the new version). It uses the same queues as the user's own clicks (`.delete-pending.json`,
`.flag-pending.json`, `.seen-pending.json`, which also holds "unread"). Mails gone meanwhile are skipped and reported.
One approval = one proposal; a proposal expires after 24 hours. Decisions are kept in `state/proposals.json`, written
by the viewer server only (read-only for Claude).

- `propose list`: proposals and their state: waiting, approved (done, left out, skipped and why), declined, expired.
- `propose withdraw ID`: take back a waiting proposal.

```sh
inkmate propose delete --refs-file /tmp/old-newsletters --reason "Newsletters from X before 2025-06, none starred"
inkmate propose star "work INBOX #55" "home INBOX #12" --reason "Contracts you asked me to keep track of"
inkmate propose list
```

## The viewer

### `serve [--port 8025] [--host 127.0.0.1] [--interval 600]`

The web viewer: accounts and "All inboxes", search, conversations, drafts with **Approve & send**, upload, and the
Claude terminal pane. A draft's **Attach file…** keeps the file in `drafts/<draft>.files/` (for that draft only, not
`files/`); it is removed when the draft is sent or deleted. It runs a full sync every `--interval` seconds (default
600) and keeps one push connection per account to its INBOX (IMAP IDLE, read-only, renewed every 24 minutes): a new
mail, a mail removed or a flag changed there is synced within seconds. A server without IDLE is asked every minute
(`NOOP`) instead. A lost connection is reopened (15 s, then longer pauses), followed by a sync of that account. The
sync indicator says `live` while push works; its tooltip shows each account's state. The stack starts it in the mail container (published on
http://localhost:8025); `--host 0.0.0.0` is only for inside the container.

### `agent add NAME [--accounts ID,ID] | list | revoke NAME`

Tokens for the agent API (mail container only): other agents ask for a new mail as a draft
(`POST /agent/v1/drafts`, see [agent-api.md](agent-api.md)); you approve it in the viewer. `add` prints the token
once (only its SHA-256 is kept); `--accounts` limits the accounts it may send from. `list` shows each agent's accounts,
number of drafts and last draft; `revoke` disables the token at once. A token can only create drafts and read, change
or withdraw its own drafts while they wait for approval.

### `viewer password | totp | auth | setup | status | logout-all`

Viewer sign-in (mail container only; everything lives in the secrets folder). Sign-in is password + TOTP; a session
lasts 30 days, renewed while used. These commands are yours: Claude never runs them.

- `viewer password [--generate] [--logout-all]`: set or change the password (asked twice, hidden; at least 12
  characters). Without TOTP yet it goes on with the TOTP setup (QR code in the terminal, one code to confirm, 10
  recovery codes); nothing is saved before the code is confirmed. `--logout-all` also ends every session.
- `viewer totp status|reset`: `reset` makes a new secret and new recovery codes (lost phone).
- `viewer auth reset`: deletes password, TOTP and recovery codes and ends all sessions (asks first). The wizard does not
  come back; run `viewer password`.
- `viewer setup`: reopens the first-run wizard for 10 minutes (fresh install only).
- `viewer status`: state (`fresh`, `normal`, `legacy`: no password but signed-in browsers, `locked`), when it was
  secured, the setup window, the number of sessions.
- `viewer logout-all`: ends every session.

## Environment variables

| Variable | Meaning |
|---|---|
| `INKMATE_ROOT` | the data folder (`/app/data` in the containers) |
| `INKMATE_SECRETS_DIR` | the secrets folder (`/secrets`, mail container only); without it there is no sign-in |
| `INKMATE_SETUP_PORT`, `INKMATE_SETUP_WINDOW` | first-run wizard: its port (8026) and how long it is open (600 s) |
| `INKMATE_SETUP_HOSTS` | the wizard's `Host` values besides localhost (the published port, set by compose) |
| `INKMATE_PUBLIC_URL` | the viewer's address as browsers see it (default: the first allowed host) |
| `INKMATE_TRUSTED_PROXY` | address or CIDR of the reverse proxy whose `X-Forwarded-For` is believed |
| `INKMATE_COOKIE_NAME` | session cookie name (default `inkmate_<port>`) |
| `INKMATE_SETUP_PEERS` | more addresses the wizard answers, besides this machine |
| `INKMATE_CLAUDE_SECRETS_DIR` | where the viewer saves the Claude token (`/claude-secrets`, mail container) |
| `INKMATE_DOMAIN`, `INKMATE_ACME_EMAIL`, `INKMATE_ACME_CA`, `INKMATE_TLS`, `PROXY_BIND` | our Caddy (mode 3), see [STACK.md](STACK.md#remote-use-three-modes) |
| `INKMATE_NO_SEND` | set in the Claude container: `send`, `sync`, `login`, `delete`, `account add/remove/rename/sent-copy` refuse |
| `INKMATE_ALLOW_INSECURE` | test stack only: allows plain-text IMAP/SMTP (`security: none`) |
| `INKMATE_ALLOWED_HOSTS` | viewer: extra `Host` header values it accepts |
| `INKMATE_TTYD`, `INKMATE_TTYD_CRED` | viewer: where the Claude terminal runs, and its credential file |
| `INKMATE_COOKIE_SECURE` | viewer: `1` marks the session cookie `Secure` (only behind TLS, for remote use) |
