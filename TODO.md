# Inkmate TODO

## Next: drafts in the viewer (agreed 2026-12-14)

- **Order**: header → mail body → approval box (sending account, recipients, attachments, hashes, Approve & send) as a
  bar fixed to the bottom of the reader; hash lines folded into "Details".
- **Always editable, no Edit button**: To, Cc, Subject and the body as fields. The body is plain text with simple marks
  (`**bold**`, `- list`, links); the house-style HTML, signature and quoted original are rebuilt from it. (A hand edit
  of a draft whose HTML Claude wrote replaces that HTML with the standard card.)
- **Autosave** about 1 s after typing stops, into the same draft file (like `draft --update`, sidecar updated too);
  "Saving… / Saved" indicator; Approve & send disabled while a save is pending.
- **Concurrent edits with Claude**: each save carries the hash it was based on.
  - Claude changed the draft and I have no unsaved typing → just show the new version (as now).
  - Claude changed it while I have unsaved typing, or my save is refused (409, stale base) → ask:
    "Claude changed this draft. Use Claude's version, or keep yours?" (keep mine = save over Claude's).
- Claude's container instructions: re-read a draft before changing it (I may have edited it by hand).
- Editing never sends: separate POST with the same Host/Origin/JSON checks. Tests: unit (same file, 409 on stale base)
  and a GreenMail e2e step (edit by hand, then send).

## Later

- **Tokens in a keyring instead of files.** In the Docker stack, mail tokens and passwords are
  files (mode 600) in the `secrets` volume, mounted only into the mail container (PLAN.md, D5).
  Anyone with Docker access on the machine can read them. Later, keep them in a keyring instead.
  Options to evaluate:
  - the host's keyring (Secret Service over D-Bus), with its socket passed into the mail container
  - an encrypted store in the volume, unlocked with a passphrase at container start
  - Docker/Compose secrets
  Host mode already uses the system keyring (`secret-tool`).
