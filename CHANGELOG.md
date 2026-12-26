Unreleased
----------

- `sent_upload` option (default `false`): new local Sent messages not yet
  tracked are appended to Gmail `\Sent` and recorded in state; Sent otherwise
  stays read-only.
- `create_missing_folders` option: automatically create missing mapped and
  fallback local IMAP folders (and subscribe them) before sync; dry-run only
  reports planned creations. Never creates Gmail labels; pushes to a missing
  mapped Gmail label fail with a clear error instead of creating it implicitly.
- State hardening: migrate old `folder_sync` tables missing `highestmodseq`,
  guard `get_all_uid_maps()` against missing tables, and distinguish skipped
  Gmail messages from deleted ones in `drop_state` notes.
- Trash mirror: add required `folders.trash` local folder. A tracked Gmail
  message moved to Gmail Trash is moved locally to Trash; a local move to the
  Trash folder moves the Gmail message to Trash; restoring on either side
  restores the other. Gmail permanent deletion still keeps the local copy.
  `\Trash` is no longer in the default `skip_gmail_labels`.

0.2.0 (2026-12-22)
------------------

- Incremental synchronization: per-folder UIDVALIDITY/UID maps in SQLite,
  local UID list diffs, Gmail UID list diff + `CONDSTORE` `CHANGEDSINCE`
  label changes; headers fetched only for new messages.
- `sync --full` for a full Gmail UID/label reconciliation and daily drift
  repair (systemd example units included).
- `watch` command: IMAP IDLE on Gmail INBOX triggers incremental sync on new
  mail (systemd service example included).
- Add `ignore_gm_msgids` configuration option to park specific Gmail messages
  without pulling or moving them.

0.1.0
-----

- First public release.
- Reconciles Gmail `All Mail` labels with local IMAP folders.
- Uses Gmail IMAP extensions (`X-GM-MSGID`, `X-GM-LABELS`) and standard IMAP
  for the local server.
- Supports local move -> Gmail label update, Gmail move -> local move, local
  delete -> Gmail Trash, one label per message, fallback folder for archived
  unlabelled messages, and dry-run planning.
- Keeps an audit log in SQLite; never permanently deletes messages.
- Adds `SECURITY.md` (private vulnerability reporting), project URLs/metadata,
  and release/tagging conventions for the public repository.
