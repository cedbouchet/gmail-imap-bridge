"""Minimal IMAP client helpers for Gmail extensions and standard IMAP servers."""

from __future__ import annotations

import imaplib
import logging
import re
import ssl
import subprocess
from dataclasses import dataclass

from .config import ServerConfig
from .imap_utf7 import (
    FolderListing,
    parse_flags,
    parse_list_line,
    parse_x_gm_labels,
    quote_mailbox,
    quote_string,
)


class ImapError(RuntimeError):
    """Raised on IMAP connection, command, or response errors."""


@dataclass(frozen=True)
class RemoteMessage:
    uid: int
    gm_msgid: str | None
    message_id: str
    size: int
    labels: tuple[str, ...]
    flags: tuple[str, ...]


@dataclass(frozen=True)
class MailboxState:
    uidvalidity: int | None
    uidnext: int | None
    highestmodseq: int | None
    exists: int


def _extract_int(text: str, key: str) -> int | None:
    match = re.search(rf"(?<![A-Z0-9-]){re.escape(key)} (\d+)", text)
    return int(match.group(1)) if match else None


def parse_message_id(raw_header: bytes | None) -> str:
    if not raw_header:
        return ""
    text = raw_header.decode("utf-8", errors="replace").replace("\r\n", "\n")
    text = re.sub(r"\n[ \t]+", " ", text)
    match = re.search(r"(?im)^message-id:\s*(.+?)\s*$", text)
    return match.group(1).strip() if match else ""


def parse_metadata(meta: str, literal: bytes | None, *, gmail: bool) -> RemoteMessage:
    uid = _extract_int(meta, "UID")
    if uid is None:
        raise ImapError("FETCH response without UID")
    size = _extract_int(meta, "RFC822.SIZE") or len(literal or b"")
    flags = tuple(parse_flags(meta))
    if gmail:
        gm_msgid = _extract_int(meta, "X-GM-MSGID")
        if gm_msgid is None:
            raise ImapError("Gmail FETCH response without X-GM-MSGID")
        return RemoteMessage(
            uid=uid,
            gm_msgid=str(gm_msgid),
            message_id=parse_message_id(literal),
            size=size,
            labels=tuple(parse_x_gm_labels(meta)),
            flags=flags,
        )
    return RemoteMessage(
        uid=uid,
        gm_msgid=None,
        message_id=parse_message_id(literal),
        size=size,
        labels=(),
        flags=flags,
    )


def _read_password(command: str) -> str:
    try:
        result = subprocess.run(
            ["sh", "-c", command],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ImapError("password_command failed to start") from exc
    if result.returncode != 0:
        raise ImapError(f"password_command failed with exit code {result.returncode}")
    password = result.stdout.rstrip("\r\n")
    if not password:
        raise ImapError("password_command returned an empty password")
    return password


def _format_label_spec(labels: list[str] | tuple[str, ...]) -> str:
    items: list[str] = []
    for label in sorted(labels):
        if label.startswith("\\"):
            items.append(label)
        else:
            items.append(quote_mailbox(label))
    return "(" + " ".join(items) + ")"


class ImapClient:
    def __init__(self, role: str, config: ServerConfig, logger: logging.Logger) -> None:
        self.role = role
        self.config = config
        self.logger = logger
        self.conn: imaplib.IMAP4 | None = None
        self.capabilities: set[str] = set()

    def __enter__(self) -> ImapClient:
        self.connect()
        return self

    def __exit__(self, *_: object) -> None:
        self.logout()

    def connect(self) -> None:
        password = _read_password(self.config.password_command)
        try:
            if self.config.tls:
                context = ssl.create_default_context(
                    cafile=str(self.config.tls_ca_file) if self.config.tls_ca_file else None
                )
                if not self.config.tls_verify:
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE
                self.conn = imaplib.IMAP4_SSL(
                    self.config.host,
                    self.config.port,
                    ssl_context=context,
                    timeout=self.config.timeout,
                )
            else:
                self.conn = imaplib.IMAP4(
                    self.config.host,
                    self.config.port,
                    timeout=self.config.timeout,
                )
            status, _ = self.conn.login(self.config.username, password)
            if status != "OK":
                raise ImapError(f"{self.role}: login failed")
            self.capabilities = {str(item).upper() for item in self.conn.capabilities}
            try:
                cap_status, cap_data = self.conn.capability()
            except (OSError, imaplib.IMAP4.error):
                cap_status, cap_data = "", []
            if cap_status == "OK" and cap_data:
                first = cap_data[0]
                if isinstance(first, bytes):
                    first = first.decode("ascii", errors="ignore")
                self.capabilities = {token.upper() for token in str(first).split()}
            self.logger.debug(
                "%s: connected to %s:%s", self.role, self.config.host, self.config.port
            )
        except (OSError, imaplib.IMAP4.error) as exc:
            self.conn = None
            raise ImapError(f"{self.role}: connection failed: {exc}") from exc

    def logout(self) -> None:
        if self.conn is None:
            return
        try:
            self.conn.logout()
        except (OSError, imaplib.IMAP4.error):
            pass
        finally:
            self.conn = None

    def _require_conn(self) -> imaplib.IMAP4:
        if self.conn is None:
            raise ImapError(f"{self.role}: not connected")
        return self.conn

    def list_folders(self) -> list[FolderListing]:
        conn = self._require_conn()
        try:
            status, data = conn.list()
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapError(f"{self.role}: LIST failed: {exc}") from exc
        if status != "OK":
            raise ImapError(f"{self.role}: LIST returned {status}")
        folders: list[FolderListing] = []
        for item in data or []:
            if not isinstance(item, bytes):
                continue
            line = item.decode("latin-1")
            if not line.strip():
                continue
            try:
                folders.append(parse_list_line(line))
            except ValueError as exc:
                raise ImapError(f"{self.role}: cannot parse LIST line: {exc}") from exc
        return folders

    def select_state(self, wire_name: str, *, readonly: bool) -> MailboxState:
        conn = self._require_conn()
        try:
            status, data = conn.select(quote_string(wire_name), readonly=readonly)
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapError(f"{self.role}: SELECT failed: {exc}") from exc
        if status != "OK":
            raise ImapError(f"{self.role}: SELECT failed on folder")

        def response_int(key: str) -> int | None:
            try:
                reply = conn.response(key)
            except (OSError, imaplib.IMAP4.error):
                return None
            if not reply or not reply[1]:
                return None
            raw = reply[1][0]
            if isinstance(raw, bytes):
                raw = raw.decode("latin-1")
            match = re.search(r"\d+", str(raw))
            return int(match.group(0)) if match else None

        uidvalidity = response_int("UIDVALIDITY")
        uidnext = response_int("UIDNEXT")
        highestmodseq = response_int("HIGHESTMODSEQ")
        exists = 0
        if data and isinstance(data[0], bytes):
            match = re.search(rb"\d+", data[0])
            if match:
                exists = int(match.group(0))
        return MailboxState(
            uidvalidity=uidvalidity,
            uidnext=uidnext,
            highestmodseq=highestmodseq,
            exists=exists,
        )

    def select(self, wire_name: str, *, readonly: bool) -> None:
        self.select_state(wire_name, readonly=readonly)

    def uid_search_all(self) -> list[int]:
        conn = self._require_conn()
        try:
            status, data = conn.uid("SEARCH", None, "ALL")
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapError(f"{self.role}: UID SEARCH failed: {exc}") from exc
        if status != "OK" or not data or data[0] is None:
            raise ImapError(f"{self.role}: UID SEARCH ALL returned {status}")
        return [int(value) for value in data[0].split()]

    def fetch_metadata(
        self, wire_name: str, uids: list[int], *, gmail: bool
    ) -> list[RemoteMessage]:
        if not uids:
            return []
        conn = self._require_conn()
        self.select(wire_name, readonly=True)
        fields = (
            "(X-GM-MSGID X-GM-LABELS FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"
            if gmail
            else "(FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"
        )
        messages: list[RemoteMessage] = []
        for start in range(0, len(uids), 200):
            chunk = uids[start : start + 200]
            sequence = ",".join(str(uid) for uid in chunk)
            try:
                status, data = conn.uid("FETCH", sequence, fields)
            except (OSError, imaplib.IMAP4.error) as exc:
                raise ImapError(f"{self.role}: UID FETCH failed: {exc}") from exc
            if status != "OK":
                raise ImapError(f"{self.role}: UID FETCH returned {status}")
            for item in data or []:
                if isinstance(item, tuple):
                    meta = item[0].decode("latin-1")
                    literal = item[1] if isinstance(item[1], bytes) else None
                elif isinstance(item, bytes):
                    meta = item.decode("latin-1")
                    literal = None
                else:
                    continue
                if "FETCH" not in meta and "UID " not in meta:
                    continue
                try:
                    messages.append(parse_metadata(meta, literal, gmail=gmail))
                except ImapError:
                    raise
        return messages

    def fetch_gmail_labels_since(self, wire_name: str, since_modseq: int) -> list[RemoteMessage]:
        """Fetch (UID, X-GM-MSGID, X-GM-LABELS) for Gmail changes since a modseq.

        With since_modseq=0 Gmail returns all messages in the folder. No headers
        or body literals are requested, so this is dramatically lighter than a
        full header fetch.
        """
        conn = self._require_conn()
        self.select(wire_name, readonly=True)
        try:
            status, data = conn.uid(
                "FETCH",
                "1:*",
                f"(UID X-GM-MSGID X-GM-LABELS) (CHANGEDSINCE {since_modseq})",
            )
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapError(f"{self.role}: CHANGEDSINCE FETCH failed: {exc}") from exc
        if status != "OK":
            raise ImapError(f"{self.role}: CHANGEDSINCE FETCH returned {status}")
        messages: list[RemoteMessage] = []
        for item in data or []:
            if isinstance(item, bytes):
                meta = item.decode("latin-1")
            elif isinstance(item, tuple) and isinstance(item[0], bytes):
                meta = item[0].decode("latin-1")
            else:
                continue
            if "X-GM-MSGID" not in meta:
                continue
            messages.append(parse_metadata(meta, None, gmail=True))
        return messages

    def fetch_body(self, wire_name: str, uid: int) -> bytes:
        conn = self._require_conn()
        self.select(wire_name, readonly=True)
        try:
            status, data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapError(f"{self.role}: body FETCH failed: {exc}") from exc
        if status != "OK":
            raise ImapError(f"{self.role}: body FETCH returned {status}")
        for item in data or []:
            if isinstance(item, tuple) and isinstance(item[1], bytes):
                return item[1]
        raise ImapError(f"{self.role}: body FETCH returned no literal")

    def append(self, wire_name: str, message: bytes, flags: tuple[str, ...] = ()) -> int | None:
        conn = self._require_conn()
        flag_text = "(" + " ".join(flag for flag in flags if flag.startswith("\\")) + ")"
        try:
            status, data = conn.append(quote_string(wire_name), flag_text, None, message)
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapError(f"{self.role}: APPEND failed: {exc}") from exc
        if status != "OK":
            raise ImapError(f"{self.role}: APPEND returned {status}")
        uid: int | None = None
        for item in data or []:
            if isinstance(item, bytes):
                match = re.search(rb"APPENDUID \d+ (\d+)", item)
                if match:
                    uid = int(match.group(1))
        return uid

    def move(self, source_wire: str, uid: int, destination_wire: str) -> None:
        conn = self._require_conn()
        self.select(source_wire, readonly=False)
        try:
            if "MOVE" in self.capabilities:
                status, _ = conn.uid("MOVE", str(uid), quote_string(destination_wire))
                if status != "OK":
                    raise ImapError(f"{self.role}: UID MOVE returned {status}")
                return
            status, _ = conn.uid("COPY", str(uid), quote_string(destination_wire))
            if status != "OK":
                raise ImapError(f"{self.role}: UID COPY returned {status}")
            status, _ = conn.uid("STORE", str(uid), "+FLAGS.SILENT", "(\\Deleted)")
            if status != "OK":
                raise ImapError(f"{self.role}: UID STORE \\Deleted returned {status}")
            if "UIDPLUS" in self.capabilities:
                status, _ = conn.uid("EXPUNGE", str(uid))
            else:
                status, _ = conn.expunge()
            if status != "OK":
                raise ImapError(f"{self.role}: EXPUNGE returned {status}")
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapError(f"{self.role}: local move failed: {exc}") from exc

    def _find_gmail_uid_selected(self, gm_msgid: str) -> int | None:
        conn = self._require_conn()
        try:
            status, data = conn.uid("SEARCH", None, "X-GM-MSGID", str(gm_msgid))
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapError(f"{self.role}: X-GM-MSGID search failed: {exc}") from exc
        if status != "OK":
            raise ImapError(f"{self.role}: X-GM-MSGID search returned {status}")
        raw = data[0] if data else b""
        if not raw:
            return None
        uids = [int(value) for value in raw.split()]
        if len(uids) > 1:
            raise ImapError(f"{self.role}: ambiguous X-GM-MSGID {gm_msgid}")
        return uids[0]

    def gmail_find_uid(self, all_mail_wire: str, gm_msgid: str) -> int | None:
        self.select(all_mail_wire, readonly=True)
        return self._find_gmail_uid_selected(gm_msgid)

    def gmail_find_uid_by_message_id(self, all_mail_wire: str, message_id: str) -> int | None:
        if not message_id:
            return None
        conn = self._require_conn()
        self.select(all_mail_wire, readonly=True)
        try:
            status, data = conn.uid(
                "SEARCH", None, "HEADER", "Message-ID", quote_string(message_id)
            )
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapError(f"{self.role}: Message-ID SEARCH failed: {exc}") from exc
        if status != "OK":
            raise ImapError(f"{self.role}: Message-ID SEARCH returned {status}")
        raw = data[0] if data else b""
        if not raw:
            return None
        uids = [int(value) for value in raw.split()]
        return sorted(uids)[0]

    def gmail_get_labels(self, all_mail_wire: str, uid: int) -> set[str]:
        conn = self._require_conn()
        self.select(all_mail_wire, readonly=True)
        try:
            status, data = conn.uid("FETCH", str(uid), "(X-GM-LABELS)")
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapError(f"{self.role}: X-GM-LABELS FETCH failed: {exc}") from exc
        if status != "OK":
            raise ImapError(f"{self.role}: X-GM-LABELS FETCH returned {status}")
        chunks: list[str] = []
        for item in data or []:
            if isinstance(item, bytes):
                chunks.append(item.decode("latin-1"))
            elif isinstance(item, tuple) and isinstance(item[0], bytes):
                chunks.append(item[0].decode("latin-1"))
        return set(parse_x_gm_labels(" ".join(chunks)))

    def gmail_store_labels(
        self,
        all_mail_wire: str,
        uid: int,
        *,
        add: set[str] | list[str],
        remove: set[str] | list[str],
    ) -> None:
        conn = self._require_conn()
        self.select(all_mail_wire, readonly=False)
        try:
            if add:
                status, _ = conn.uid(
                    "STORE", str(uid), "+X-GM-LABELS", _format_label_spec(sorted(add))
                )
                if status != "OK":
                    raise ImapError(f"{self.role}: STORE +X-GM-LABELS returned {status}")
            if remove:
                status, _ = conn.uid(
                    "STORE", str(uid), "-X-GM-LABELS", _format_label_spec(sorted(remove))
                )
                if status != "OK":
                    raise ImapError(f"{self.role}: STORE -X-GM-LABELS returned {status}")
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapError(f"{self.role}: STORE X-GM-LABELS failed: {exc}") from exc

    def gmail_trash(self, all_mail_wire: str, uid: int) -> None:
        conn = self._require_conn()
        self.select(all_mail_wire, readonly=False)
        try:
            status, _ = conn.uid("STORE", str(uid), "+X-GM-LABELS", "(\\Trash)")
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapError(f"{self.role}: trash STORE failed: {exc}") from exc
        if status != "OK":
            raise ImapError(f"{self.role}: trash STORE returned {status}")

    def gmail_untrash(self, trash_wire: str, uid: int) -> None:
        """Move a Gmail Trash message back to INBOX (Gmail ignores -X-GM-LABELS Trash)."""
        self.move(trash_wire, uid, "INBOX")

    def create_mailbox(self, unicode_name: str) -> None:
        conn = self._require_conn()
        quoted = quote_mailbox(unicode_name)
        try:
            status, _ = conn.create(quoted)
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapError(f"{self.role}: CREATE failed: {exc}") from exc
        if status != "OK":
            raise ImapError(f"{self.role}: CREATE returned {status}")
        try:
            status, _ = conn.subscribe(quoted)
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapError(f"{self.role}: SUBSCRIBE failed: {exc}") from exc
        if status != "OK":
            raise ImapError(f"{self.role}: SUBSCRIBE returned {status}")


def find_special_folder(folders: list[FolderListing], attribute: str) -> FolderListing | None:
    wanted = attribute.lower()
    for folder in folders:
        if any(attr.lower() == wanted for attr in folder.attributes):
            return folder
    return None
