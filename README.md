# gmail-imap-bridge

Two-way synchronization between **Gmail labels** and **standard IMAP folders**
on a local IMAP server (Dovecot, etc.).

Gmail has labels, not folders: one message can carry several labels and always
lives in `All Mail`. Standard IMAP clients expect one message per folder. This
tool reconciles the two models using Gmail's documented IMAP extensions
(`X-GM-MSGID`, `X-GM-LABELS`) and standard IMAP commands on the local server.

> Experimental, small, stdlib-only bridge. It is not affiliated with Google.
> Gmail is a trademark of Google LLC. Test on a small account first.

## What it does

- **Gmail → local**: pulls new messages from Gmail `All Mail` into the local
  folder corresponding to their labels (one message = one folder).
- **Local → Gmail**: when a message is moved locally, updates the labels of the
  **same** Gmail message (`STORE ±X-GM-LABELS`); no duplicate is created.
- **Gmail label move → local**: if a message is re-labelled/archived in Gmail,
  moves the local message to the matching folder.
- **Trash is mirrored**: a tracked Gmail message moved to Gmail Trash is moved
  to the local `folders.trash` folder; moving it locally to that folder moves
  the Gmail message to Trash, and restoring it on either side restores the
  other. A local deletion (message removed from all managed folders) still
  moves the Gmail message to `[Gmail]/Trash`.
- **Fallback folder**: Gmail messages archived without a user label go to the
  fallback folder (for example `Archive`).
- **Local folder creation**: with `create_missing_folders = true`, missing
  mapped folders, the fallback folder and the Trash folder are created on the
  local IMAP server (and subscribed) before sync. `INBOX` and `Sent` are never
  created, and Gmail labels are never created: create labels in Gmail first,
  otherwise the run reports a clear error when a push needs the missing label.
- **Incremental by default**: local folders compare UIDVALIDITY/UID lists only;
  Gmail uses UID list diff + `CONDSTORE` `CHANGEDSINCE` for label changes.
  Headers are fetched only for new messages, never for the whole mailbox on
  every run.
- **Full check**: `sync --full` rebuilds the Gmail All Mail UID/label map and
  repairs drift; schedule it daily (timer example provided).
- **Push new mail**: optional `watch` command holds a standard IMAP `IDLE`
  connection on Gmail `INBOX` and triggers an incremental sync immediately
  (service example included). Local Dovecot notifies clients when the bridge
  appends a message. Gmail label changes are not pushed by IDLE and are seen by
  the incremental timer.
- **Never permanently deletes** Gmail messages and never writes to `All Mail`.
- **State**: SQLite mapping (`X-GM-MSGID` ↔ local message/folder), run journal
  and audit log. **Dry-run** is supported.

## Non-goals / limitations (v0.2)

- No flag synchronization (`\Seen`, `\Starred`, etc.) after the initial copy.
  Read/unread and star changes are not propagated.
- **Sent folder is read-only by default**: Gmail `\Sent` is pulled to the
  local Sent folder; local changes in Sent are not pushed back. With
  `sent_upload = true`, new local Sent messages (not already tracked) are
  appended to Gmail `\Sent`; the rest of Sent stays read-only.
- Only **one label per message** is represented locally. Priority is:
  1. first matching `[[mapping]]` in config order,
  2. `\Inbox`,
  3. `\Sent`,
  4. fallback folder.
- Messages with multiple mapped labels follow the mapping order; local moves
  enforce one managed label.
- Gmail system labels `Important`, `Starred`, `Draft(s)` and `Spam` are
  ignored or skipped (configurable `skip_gmail_labels`). Drafts and Spam are
  not mirrored.
- **A local deletion is any managed message that disappears from all managed
  folders.** Moving a message to an unmanaged local folder is therefore
  treated as a deletion. Only configure folders you really use.
- Gmail **permanent deletion / purge** (message absent from Gmail `All Mail`
  and Trash) does **not** delete the local archive copy; local archives keep
  messages after Gmail purge. Only an explicit move to Trash is mirrored.
- Gmail labels mapped in config are **not created automatically**; create them
  in Gmail first.
- Identity is `Message-ID` + `RFC822.SIZE`. Duplicate keys (several Gmail or
  local messages with the same Message-ID and size) are skipped with a warning
  instead of guessing.
- No Gmail OAuth support: use an app password with `password_command`.
- One account per configuration file.
- Gmail IMAP extensions are proprietary and may evolve; this tool only uses
  the documented `X-GM-EXT-1` attributes and standard IMAP.

## Requirements

- Python 3.11+ (stdlib only; `tomllib` included).
- Gmail account with IMAP enabled and an app password (or a secret command
  producing one).
- Local IMAP server with `MOVE` (or `UIDPLUS` fallback) and TLS.
- Gmail `All Mail` must be visible in IMAP (Settings → Labels → Show in IMAP
  for “All Mail” / “Tous les messages”). Do **not** hide it.
- Gmail setting “When I mark a message as deleted…” does not need changing;
  this tool uses `X-GM-LABELS` explicitly.

## Install

```bash
python3 -m pip install .
# or run from checkout:
PYTHONPATH=src python3 -m gmail_imap_bridge --help
```

## Configuration

Copy `config.example.toml` to a private path (for example
`~/.config/gmail-imap-bridge/config.toml`) and adapt it.

Key points:

- `password_command` must print the password on stdout. Prefer a password
  manager or a secret helper; never put a plaintext password in the TOML or in
  command arguments. The command is run via `sh -c`.
- `tls_ca_file` can pin a private CA; keep `tls_verify = true` unless you know
  why you disable it.
- `[[mapping]]` entries are ordered by priority. `gmail` is the Gmail label
  name (Unicode, no `[Gmail]/` prefix); `local` is the local IMAP folder name.
- `folders.inbox`, `folders.sent`, `folders.fallback`, `folders.trash` are
  local folder names (`trash` receives Gmail Trash moves).
- `create_missing_folders` (default `false`): create missing local folders for
  configured `[[mapping]]` entries, the fallback folder and the Trash folder.
  Local `INBOX` and `Sent` must already exist. Gmail labels are never created
  automatically; create them in Gmail first.
- `sent_upload` (default `false`): append new unmatched local Sent messages to
  Gmail `\Sent` and track them in state. With `false`, Sent stays read-only.
- `ignore_gm_msgids` (optional) parks specific Gmail messages by `X-GM-MSGID`
  without pulling or moving them.
- `state_path` is private runtime state; it is ignored by Git. Use a path
  outside the repository if you configure it in a shared checkout.
- `limits` caps per-run actions and pulled bytes.

Example minimal mapping:

```toml
[folders]
inbox = "INBOX"
sent = "Sent"
fallback = "Archive"
trash = "Trash"

[[mapping]]
gmail = "Projects/Alpha"
local = "Projects/Alpha"

[[mapping]]
gmail = "Admin/Taxes"
local = "Admin/Taxes"
```

## Usage

```bash
gmail-imap-bridge --config ~/.config/gmail-imap-bridge/config.toml sync --dry-run
gmail-imap-bridge --config ~/.config/gmail-imap-bridge/config.toml sync
gmail-imap-bridge --config ~/.config/gmail-imap-bridge/config.toml sync --full
gmail-imap-bridge --config ~/.config/gmail-imap-bridge/config.toml watch
gmail-imap-bridge --config ~/.config/gmail-imap-bridge/config.toml status
```

- Run `sync --dry-run` first; it reads both servers and prints the plan without
  any IMAP or state change.
- `sync` takes an exclusive state lock and refuses to run concurrently.
- Exit code `0` on success (or deferred work due to limits), `1` on errors,
  `2` on configuration errors.

First run on an existing archive:

1. Make sure local folders match the expected Gmail mapping (one folder per
   message). Matching messages are adopted into the state DB.
2. Messages present only in Gmail are planned as `pull`.
3. Messages present only locally and mapped to a pushable folder are planned
   as `push_labels` (local wins on bootstrap conflict).
4. Check `--dry-run` output and the audit log before trusting a large account.

## systemd example

See `systemd/gmail-imap-bridge.service` and `systemd/gmail-imap-bridge.timer`
for incremental runs, `systemd/gmail-imap-bridge-full.{service,timer}` for a
daily drift-repair pass, and `systemd/gmail-imap-bridge-watch.service` for
IMAP IDLE push on new INBOX mail. Adjust paths, user and frequency to your
environment; use a longer interval for very large mailboxes.

## Security and privacy

- The repository contains no accounts, addresses, folder mappings, mail
  exports or secrets. Keep your config and state private.
- Report vulnerabilities privately via GitHub Security Advisories: see
  [`SECURITY.md`](SECURITY.md).
- Passwords are obtained at runtime from `password_command` and are never
  logged. Avoid literal secrets in config files.
- Logs contain Gmail message IDs, Message-IDs, folder names and byte counts,
  never message bodies or credentials.
- SQLite state and its directory are created with owner-only permissions
  (`0700` directory, `0600` database) where the OS allows it.

## Development

```bash
ruff check .
ruff format --check .
PYTHONPATH=src python3 -m unittest discover -s tests -v
gitleaks detect --source . --config .gitleaks.toml --redact
```

`.gitleaks.toml` adds generic PII patterns (emails, private IPs, local
paths/internal hosts) on top of Gitleaks default secret rules. A private
watchlist (names/addresses) must stay **outside** the repository, e.g. via a
local Git setting and a pre-commit hook:

```bash
git config --local pii.watchlist ~/.config/gmail-imap-bridge/watchlist.txt
```

See `AGENTS.md` for layout and safety invariants.

## License

MIT — see `LICENSE`.
