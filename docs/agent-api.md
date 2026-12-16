# Agent API: drafts from other agents

Other agents (a Claude Code agent with a skill, a script, later perhaps an agent on another machine) can ask Inkmate
for a **new mail as a draft**. The draft appears in the viewer's **Drafts** with a "from agent NAME" mark; you read it,
change it if you like, and send it with **Approve & send**, like any other draft. An agent can never send.

A ready-made skill for Claude Code agents: [skills/inkmate-draft/SKILL.md](skills/inkmate-draft/SKILL.md).

## Tokens

Each agent gets its own token. You make it in the mail container; it is shown once, and Inkmate keeps only its
SHA-256 (in the `secrets` volume).

```
docker compose exec mail inkmate agent add reports                 # may send from any account
docker compose exec mail inkmate agent add reports --accounts work # only from these accounts (comma-separated)
docker compose exec mail inkmate agent list                        # name, accounts, number of drafts, last draft
docker compose exec mail inkmate agent revoke reports              # the token stops working at once
```

Give the token to the agent, e.g. as the environment variable `INKMATE_AGENT_TOKEN`. A new token for the same name:
`revoke`, then `add` again.

A token can only create drafts, and read, change or withdraw **its own** drafts while they wait for your approval.
It cannot send, read mail, see or touch other drafts, or open anything of the viewer (`/api/*` and the terminal need your browser session; the token is not
accepted there, and the browser session is not accepted here).

## Address

`http://localhost:8025` (or your `VIEWER_PORT`), from programs on this machine. The viewer is bound to 127.0.0.1; for
use from other machines it needs TLS in front first (not set up yet).

## `POST /agent/v1/drafts`

Headers: `Authorization: Bearer <token>`, `Content-Type: application/json`.

| Field | | |
|---|---|---|
| `to` | required | list of addresses (`"Anna <anna@example.org>"` or `"anna@example.org"`) |
| `cc`, `bcc` | optional | lists of addresses (Bcc is shown to you in the approval, not to the recipients) |
| `subject` | required | |
| `text` | required (or `html`) | the plain text; the account's signature is added below it |
| `html` | optional | an HTML fragment for a styled mail (Inkmate's house style; plain text only if omitted) |
| `account` | optional | the sending account's id; default: the token's only allowed account, else the default account |
| `attachments` | optional | `[{"name": "report.pdf", "content_base64": "..."}]`, up to 50 files, 25 MB in total |
| `idempotency_key` | optional | any string up to 200 characters: repeating a request with the same key returns the same draft |

New mails only: there are no replies or forwards (an agent has no access to your mail). Unknown fields are refused.
The draft is built exactly like `inkmate draft`: From and signature of the account, plain text unless `html` is given.

Answer `201`:
```json
{"draft": "reports-weekly-report-20261216-130251-2b7c.eml", "created": 1797512345.6, "status": "waiting",
 "check": {"account": "work", "from": "...", "to": "...", "subject": "...", "attachments": [...], "problems": [], "sha256": "..."}}
```
`check` is the approval summary you will see; `problems` lists what would block sending (empty: ready for your
approval). The same `idempotency_key` with the same body answers `200` with the existing draft.

## `GET /agent/v1/drafts/{draft}`

The status of one of the agent's own drafts:
- `waiting`: in Drafts, waiting for your approval (with the current `check`; you may have edited it),
- `sent`: you approved and sent it (`sent` is the time),
- `deleted`: deleted (`deleted_by`: `user` or `agent`).

## `PATCH /agent/v1/drafts/{draft}`

Change one of the agent's own drafts while it waits for your approval (same file, same builder as
`inkmate draft --update`). Headers as for POST. Body:

| Field | |
|---|---|
| `base_sha256` | required: `check.sha256` from the agent's last create, status or change answer |
| `account`, `to`, `cc`, `bcc`, `subject`, `text`, `html` | optional: only the fields given change; the rest stays, also your hand edits |
| `attachments` | optional: **replaces** all attachments of the draft (`[]` removes them) |

`html: ""` turns a styled draft back into plain text; `text` alone keeps a styled draft styled (as in the viewer).
If the draft changed since `base_sha256` (you edited it in the viewer, or Claude did), the answer is `409` and nothing
is written: the agent reads the status, builds on that version and sends its `sha256`. So your edits are never
overwritten unseen. A sent or deleted draft cannot be changed (409). Answer `200` with the new status (and `check`).

In the viewer an open draft reloads by itself ("Draft updated by Agent NAME"); if you are typing in it at that moment
you are asked whether to use the agent's version or keep yours. Approve & send always sends the version you saw.

## `DELETE /agent/v1/drafts/{draft}?base_sha256=...`

Withdraw one of the agent's own waiting drafts (nothing was sent). The same `base_sha256` rule: refused (409) if
you changed the draft since. Answer `200` with `status: deleted, deleted_by: agent`.

## Errors

JSON `{"error": "..."}` with:

| Code | |
|---|---|
| 400 | a field is missing or wrong (address, base64, unknown field, unknown account) |
| 401 | no token, a wrong or revoked token |
| 403 | the account is not allowed for this token; or a request from a web page (`Origin` header) |
| 404 | not one of this agent's drafts |
| 405 | PATCH / DELETE outside `/agent/` |
| 409 | the `idempotency_key` was used for a different request; or (PATCH, DELETE) the draft changed since `base_sha256`, or is no longer waiting |
| 413 | too large (attachments above 25 MB in total: put a cloud link in the text instead) |
| 415 | not `application/json` |
| 429 | more than 30 new drafts in an hour |

## Example

```
curl -s -H "Authorization: Bearer $INKMATE_AGENT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"to":["anna@example.org"],"subject":"Weekly report","text":"Hello Anna,\n\nthe numbers are attached.",
       "attachments":[{"name":"report.csv","content_base64":"'"$(base64 -w0 report.csv)"'"}],
       "idempotency_key":"weekly-2026-51"}' \
  http://localhost:8025/agent/v1/drafts
```
