# <img src="web/favicon.svg" alt="" width="40" align="top"> Inkmate

Inkmate is a self-hosted mail client with an AI assistant. It downloads the mail of all your accounts, shows it in
a local web viewer, and lets Claude read it and write drafts for you. **Nothing is sent without your approval**: you
review every draft and send it yourself with **Approve & send**.

![The Inkmate viewer: two accounts, an inbox, an open mail with its conversation, and a proposal from Claude waiting for approval (demo data)](docs/screenshot.png)

## Features

- **All your accounts in one place**: Outlook / Microsoft 365 (OAuth2, your own app registration), Gmail (app
  password) and any IMAP/SMTP server. No account is built in; you add your own from the command line.
- **Fast search**: a full-text index per account, fast with tens of thousands of mails. Words match by prefix and
  ignore accents (`kovacs` finds Kovács); `"exact phrase"`, `-word`, `a OR b`, `from:` `to:` `cc:` `subject:` `body:`,
  `after:2025-01` `before:2025-03-15`, `is:unread` `is:starred`.
- **Web viewer**: all accounts and "All inboxes", new mail within seconds (IMAP IDLE push), conversations across
  folders and accounts, stars, sorting (newest / oldest / unread / starred first, sender A–Z), **New mail**, Reply / Reply all / Forward / **Delete**, PDF and image attachments in a
  new tab, file upload.
- **Claude as assistant**: Claude Code in a terminal beside the viewer reads and searches your mail and writes reply
  drafts with attachments, plain text or in a styled house layout. The terminal takes the viewer's palette and
  light/dark mode.
- **Claude steers the viewer**: Claude opens mails and drafts for you, fills the search, and shows the mails it picked
  ("find the unpaid invoices" lists exactly those). A mail Claude opens stays unread until you open it yourself.
- **Claude proposes, you approve**: Claude can propose to delete mails (to the Trash), star them or mark them read or
  unread. Nothing happens until you approve it in the viewer, where you can untick mails or decline.
- **Drafts you control**: edit any draft in the viewer (sending account, recipients, subject, text, attachments) with
  autosave and address suggestions. If Claude changes a draft while you are editing it, you choose whose version to
  keep. **Approve & send** sends only if the draft is byte-identical to what you reviewed.
- **Drafts from your other agents**: other agents (e.g. a Claude Code agent with the included skill) can prepare new
  mails as drafts through a small HTTP API, each with its own token. They can never send; you approve every mail.
- **Careful with your mail server**: Inkmate changes only what you do (or approve) in the viewer: the read flag of a mail
  you open, stars, mails you delete (moved to the Trash) and, where the server does not do it itself, a copy of each sent
  mail in Sent.
- **Private and isolated**: a Docker stack of two containers. `mail` syncs, serves the viewer and sends; `claude` has
  no passwords, cannot send and reaches only Anthropic. Mail and drafts stay on your machine; passwords and tokens are
  files in a volume only `mail` can read. The viewer needs a sign-in, also on localhost.
- **Nothing to install on the host**: everything runs in the containers (Python standard library, plus three pinned
  libraries for the sign-in).

## Quick start

```
docker compose build && docker compose up -d
docker compose exec mail inkmate account add outlook      # no rebuild needed for new accounts
```
This starts **two containers**, `mail` and `claude`, reachable from this machine only. The third one, `caddy` (HTTPS for
remote use), starts only when you turn it on: see [Remote use](docs/STACK.md#remote-use-three-modes).

On the first start open http://localhost:8026 (within 10 minutes) and set a password and the code of an authenticator
app; then sign in at http://localhost:8025 and click **Connect Claude** to paste the token from `claude setup-token`.
From other computers and phones: behind your own proxy or our Caddy (HTTPS), see
[docs/STACK.md](docs/STACK.md#remote-use-three-modes). The viewer needs a sign-in, also on localhost (else any program on this
machine could read mail or send); you stay signed in for 30 days, renewed while you use it. Upgrading an existing
install: signed-in browsers keep working, click **Set password**. Details and recovery: [docs/STACK.md](docs/STACK.md).
Other agents (e.g. a Claude Code agent with a skill) can prepare new mails as drafts for you to approve: give each a
token (`docker compose exec mail inkmate agent add NAME`); see [docs/agent-api.md](docs/agent-api.md) and the example
skill in [docs/skills/inkmate-draft/](docs/skills/inkmate-draft/SKILL.md).
Outlook needs your own Entra app registration (public client, device-code flow, delegated
`IMAP.AccessAsUser.All` and `SMTP.Send`); you are asked for its tenant (`organizations` or `common`) and application
(client) ID. Everything has a flag for scripts: `docker compose exec mail inkmate account add --help`.
Sent mail gets a copy in the server's Sent folder for `imap` accounts; Outlook and Gmail save it there themselves, so
it is off for them. Change it per account: `inkmate account sent-copy ID on|off`.
Details, backup/restore and the security model: [docs/STACK.md](docs/STACK.md). Every `inkmate` command and option:
[docs/inkmate.md](docs/inkmate.md).

### Use a folder of your own as `files/` (optional)

Normally `files/` (uploads, files Claude writes, files to attach) lives in the `inkmate-data-rw` volume. You can mount a
folder of this machine there instead, **read-write** for both containers: the viewer's Upload, Claude and you all read,
create, change and delete files in it.

1. Once per folder, give the containers' user (uid 10001) access with ACLs. Your files keep their owner; files the
   containers create stay editable for you:
   ```
   setfacl -R -m u:10001:rwX,d:u:10001:rwX,d:u:$(id -u):rwX /path/to/folder
   ```
   (`setfacl` is in the `acl` package. Check with `getfacl /path/to/folder`. Files you copy in later get the access
   automatically; after moving files in with `mv`, run the command again.)
2. Start the stack with the extra compose file and the folder:
   ```
   INKMATE_FILES=/path/to/folder docker compose -f docker-compose.yml -f docker-compose.files.yml up -d
   ```
   The folder must exist (a wrong path is an error, not a new empty folder). Switching recreates both containers, so the
   Claude terminal restarts; no image rebuild.
   **Check the uid once** (it is 10001 with a normal Docker install): upload any file in the viewer, then run
   `stat -c %u /path/to/folder/<that file>`. With rootless Docker, Docker's user-namespace remapping or Podman, container
   uids are shifted on the host and this shows another number (e.g. `110000`): then repeat step 1 with that number in
   place of `10001`, and delete the test file.
3. To go back to the volume's own `files/`: `docker compose up -d` without the extra file. Nothing in the volume was
   changed meanwhile; it was only hidden.

Keep in mind:
- **Claude sees and can change or delete everything in that folder.** Mount a project folder, never your home or a folder
  with secrets.
- Files there can be attached to mail, but as always only in a draft you approve.
- `./stack-backup.sh` backs up the volumes, not your folder: back that up as you usually do.
- Files the containers create belong to uid 10001 (or the shifted number from step 2) on your machine (shown as a number by `ls -l`); you can still read,
  change and delete them thanks to the ACL from step 1.

## Tests

```
python3 tests/test_inkmate.py          # offline unit tests
tests/greenmail_e2e.sh                 # full end-to-end test against a fake mail server (needs Docker); includes
                                       # the draft editor in headless Chrome (tests/browser_draft.mjs, node >= 22)
                                       # and Claude steering the viewer / proposals (tests/browser_claude.mjs)
```
Project rules for Claude are in [CLAUDE.md](CLAUDE.md); the design notes are in [PLAN.md](PLAN.md).
