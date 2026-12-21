# Security Policy

## Supported versions

Security fixes are applied to the latest `main` branch and the latest release
(`0.2.x`).

## Reporting a vulnerability

Please do not report security issues in public issues or pull requests.

Use GitHub's **private vulnerability reporting**:

1. Open the repository's **Security** tab.
2. Click **Report a vulnerability**.
3. Describe the issue, affected version/commit, reproduction steps, and
   potential impact.

Please avoid including real mailbox contents, credentials, tokens, or personal
data in the report; use redacted or synthetic examples when possible.

## Scope

In scope: credential handling, IMAP command injection, message/label
corruption or unintended deletion, local state/audit confidentiality, and
unsafe defaults in the bridge.

Out of scope: vulnerabilities in Gmail, the local IMAP server, or third-party
tools, and issues requiring access to an already compromised account.
