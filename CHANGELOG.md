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
