# Inkmate

Inkmate downloads your mail (IMAP) from several accounts, shows it in a local web viewer, and lets an AI
assistant (Claude) read it and write reply drafts with attachments. **Nothing is sent without your approval**: you read the
draft summary in the viewer and press **Approve & send**; the server sends only if the draft is byte-identical to what you
saw. Claude never sends: in its container it cannot, and it never runs the send command for you. On the mail server
Inkmate changes only what you do in the viewer: the read flag of a mail you open, stars, mails you delete (moved to the
Trash) and the copy of a mail you send in Sent. No account is built in; you add your own.

- Providers: Outlook / Microsoft 365 (OAuth2, your own app registration), Gmail (app password), any IMAP/SMTP server.
- Search: a SQLite full-text index per account (`Maildir/<account>/.inkmate.db`), fast with tens of thousands of mails.
  In the viewer's search box and in `inkmate search` (Claude uses it too): words match by prefix and ignore accents
  (`kovacs` finds Kovács); `"exact phrase"`, `-word`, `a OR b`, `from:` `to:` `cc:` `subject:` `body:`,
  `after:2025-01` `before:2025-03-15`.
- Viewer: all accounts and "All inboxes", full-text search, the conversation of the open mail (a slim box, also
  across folders and accounts), new mail within seconds (IMAP IDLE push) and a full sync every 10 minutes, stars,
  **New mail**, Reply / Reply all / Forward / **Delete** on every mail, PDF and image attachments open in a new tab,
  upload into `files/`, and the Claude terminal beside or below.
- Drafts are editable in the viewer (From: the sending account, To, Cc, Bcc, Subject, body, attachments, **Attach file…** for a file kept with
  that draft only; autosave; address suggestions from your mail; **Delete**). Claude's concurrent changes are detected
  and you choose whose version to keep. Drafts are plain text unless you ask Claude for a styled HTML mail.
- Stays fast with tens of thousands of mails (the index above; the mail list draws only the visible rows).
- Runs as a Docker stack of two containers: `mail` (sync, viewer, send, secrets) and `claude` (Claude Code in a terminal
  in the viewer; no secrets, no send, network only to Anthropic). Python standard library only, no host install.
- Data (mail, drafts, accounts) stays on your machine, in Docker volumes; tokens and passwords are files (mode 600) in a
  volume only the `mail` container mounts.

## Quick start

```
docker compose build && docker compose up -d
docker compose exec mail inkmate account add outlook      # no rebuild needed for new accounts
docker compose run --rm claude set-token                  # after `claude setup-token`, for the Claude pane
```
Open http://localhost:8025 and sign in: the viewer needs a session, also on localhost (else any program on this
machine could read mail or send). The first start prints a one-time sign-in link in `docker compose logs mail`; get a
new one any time with `docker compose exec mail inkmate viewer link`. A link works once, within 10 minutes; you then
stay signed in for 30 days, renewed while you use the viewer. `inkmate viewer logout-all` ends every session.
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
```
Project rules for Claude are in [CLAUDE.md](CLAUDE.md); the design notes are in [PLAN.md](PLAN.md).
