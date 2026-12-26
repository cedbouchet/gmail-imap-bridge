# AGENTS.md — gmail-imap-bridge

Guidance for maintainers and automated contributors.

## Layout

- `src/gmail_imap_bridge/` — stdlib-only Python package.
- `tests/` — synthetic unit tests (`python3 -m unittest discover -s tests -v`).
- `config.example.toml` — generic configuration example.
- `systemd/` — example service and timer units.

## Commandes

- Vérification : `PYTHONPATH=src python3 -m unittest discover -s tests -v`
- Lint : `ruff check .` and `ruff format --check .`
- Tests : `PYTHONPATH=src python3 -m unittest discover -s tests -v`
- Secrets/PII scan : `gitleaks detect --source . --config .gitleaks.toml --redact`

## Development rules

- Keep the package stdlib-only and compatible with Python 3.11+.
- Run lint and tests before submitting a change.
- Never log passwords, raw message bodies, or full message content.
- Keep examples and tests synthetic: no real accounts, messages, addresses, or
  private paths.
- **Commit hygiene**: configure repository-local identity to the neutral project
  identity `gmail-imap-bridge contributors <123844835+cedbouchet@users.noreply.github.com>`
  (`git config --local user.name ...` / `user.email ...`). Never commit with a
  personal name, personal email address, private host, or private path.
- Gmail safety invariants:
  - never expunge messages on Gmail;
  - never write to Gmail `All Mail`;
  - never create Gmail labels automatically (create them in Gmail first);
  - delete locally means move the Gmail message to Trash, never permanent delete;
  - Gmail Trash is mirrored to the local `folders.trash` folder (and back);
  - Gmail permanent removal never deletes the local archive copy;
  - one user label per message;
  - do not remove Gmail system labels other than `\Inbox` when archiving.
