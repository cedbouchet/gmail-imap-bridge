import logging
import unittest

from gmail_imap_bridge.config import ServerConfig
from gmail_imap_bridge.imap_client import (
    ImapClient,
    ImapError,
    _format_label_spec,
    find_special_folder,
    parse_message_id,
    parse_metadata,
)
from gmail_imap_bridge.imap_utf7 import FolderListing


class MetadataTests(unittest.TestCase):
    def test_parse_gmail_metadata(self) -> None:
        meta = (
            r'1 (X-GM-MSGID 1280837866521688135 X-GM-LABELS ("\\Sent" "Admin/Taxes") '
            r"UID 2 RFC822.SIZE 6192 FLAGS (\Seen) "
            r"BODY[HEADER.FIELDS (MESSAGE-ID)] {56}"
        )
        literal = b"Message-ID: <abc@example.com>\r\n\r\n"
        message = parse_metadata(meta, literal, gmail=True)
        self.assertEqual(message.uid, 2)
        self.assertEqual(message.gm_msgid, "1280837866521688135")
        self.assertEqual(message.message_id, "<abc@example.com>")
        self.assertEqual(message.size, 6192)
        self.assertEqual(message.labels, ("\\Sent", "Admin/Taxes"))
        self.assertEqual(message.flags, ("\\Seen",))

    def test_parse_local_metadata(self) -> None:
        meta = (
            r"3 (UID 9 RFC822.SIZE 123 FLAGS (\Seen \\Recent) BODY[HEADER.FIELDS (MESSAGE-ID)] {20}"
        )
        literal = b"Message-Id: <x@y>\r\n\r\n"
        message = parse_metadata(meta, literal, gmail=False)
        self.assertIsNone(message.gm_msgid)
        self.assertEqual(message.uid, 9)
        self.assertEqual(message.size, 123)
        self.assertEqual(message.message_id, "<x@y>")

    def test_parse_metadata_requires_uid(self) -> None:
        with self.assertRaises(ImapError):
            parse_metadata("(FLAGS ())", b"", gmail=False)

    def test_parse_metadata_requires_gm_msgid(self) -> None:
        with self.assertRaises(ImapError):
            parse_metadata("1 (UID 1 FLAGS ())", b"", gmail=True)

    def test_parse_message_id_unfolds_header(self) -> None:
        raw = b"Message-ID:\r\n <folded@example.com>\r\n\r\n"
        self.assertEqual(parse_message_id(raw), "<folded@example.com>")
        self.assertEqual(parse_message_id(b"Subject: x\r\n\r\n"), "")


class LabelSpecTests(unittest.TestCase):
    def test_format_system_and_user_labels(self) -> None:
        spec = _format_label_spec(["\\Inbox", "Projets/Alpha", "Boîte"])
        self.assertIn("\\Inbox", spec)
        self.assertIn('"Projets/Alpha"', spec)
        self.assertIn('"Bo&AO4-te"', spec)

    def test_find_special_folder(self) -> None:
        folders = [
            FolderListing(("\\HasNoChildren",), "/", "INBOX", "INBOX"),
            FolderListing(
                ("\\HasNoChildren", "\\All"), "/", "[Gmail]/All Mail", "[Gmail]/All Mail"
            ),
            FolderListing(("\\HasNoChildren", "\\Trash"), "/", "[Gmail]/Trash", "[Gmail]/Trash"),
        ]
        self.assertEqual(find_special_folder(folders, "\\All").wire_name, "[Gmail]/All Mail")
        self.assertEqual(find_special_folder(folders, "\\Trash").wire_name, "[Gmail]/Trash")
        self.assertIsNone(find_special_folder(folders, "\\Sent"))


class CreateMailboxTests(unittest.TestCase):
    def test_create_then_subscribe(self) -> None:
        calls: list[tuple[str, str]] = []

        class FakeConn:
            def create(self, name: str) -> tuple[str, list[bytes]]:
                calls.append(("create", name))
                return "OK", []

            def subscribe(self, name: str) -> tuple[str, list[bytes]]:
                calls.append(("subscribe", name))
                return "OK", []

        client = ImapClient(
            "local",
            ServerConfig(
                host="mail.example.net",
                port=993,
                username="alice",
                password_command="true",
            ),
            logging.getLogger("test"),
        )
        client.conn = FakeConn()  # type: ignore[assignment]
        client.create_mailbox("Projets/Alpha")
        self.assertEqual(
            calls,
            [("create", '"Projets/Alpha"'), ("subscribe", '"Projets/Alpha"')],
        )

    def test_create_subscribe_failure_is_reported(self) -> None:
        class FakeConn:
            def create(self, name: str) -> tuple[str, list[bytes]]:
                return "OK", []

            def subscribe(self, name: str) -> tuple[str, list[bytes]]:
                return "NO", []

        client = ImapClient(
            "local",
            ServerConfig(
                host="mail.example.net",
                port=993,
                username="alice",
                password_command="true",
            ),
            logging.getLogger("test"),
        )
        client.conn = FakeConn()  # type: ignore[assignment]
        with self.assertRaises(ImapError):
            client.create_mailbox("Projets/Alpha")


if __name__ == "__main__":
    unittest.main()
