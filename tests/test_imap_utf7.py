import unittest

from gmail_imap_bridge.imap_utf7 import (
    imap_utf7_decode,
    imap_utf7_encode,
    parse_astring,
    parse_flags,
    parse_list_line,
    parse_parenthesized_list,
    parse_x_gm_labels,
    quote_mailbox,
    quote_string,
)


class ImapUtf7Tests(unittest.TestCase):
    def test_roundtrip_ascii_and_specials(self) -> None:
        for text in ["INBOX", "Admin/Taxes", "A&B", "100% done", "old.mail"]:
            self.assertEqual(imap_utf7_decode(imap_utf7_encode(text)), text)

    def test_roundtrip_unicode(self) -> None:
        for text in ["01-impots", "Boîte/Envoyés", "台北", "日本語", "a&b/ü"]:
            self.assertEqual(imap_utf7_decode(imap_utf7_encode(text)), text)

    def test_rfc3501_examples(self) -> None:
        self.assertEqual(
            imap_utf7_decode("~peter/mail/&U,BTFw-/&ZeVnLIqe-"),
            "~peter/mail/台北/日本語",
        )
        self.assertEqual(imap_utf7_decode("&AOQ-"), "ä")
        self.assertEqual(imap_utf7_decode("&-"), "&")

    def test_quote_helpers(self) -> None:
        self.assertEqual(quote_string('a"b\\c'), '"a\\"b\\\\c"')
        self.assertEqual(quote_mailbox("Boîte/Envoyés"), '"Bo&AO4-te/Envoy&AOk-s"')


class ImapResponseParserTests(unittest.TestCase):
    def test_parse_quoted_astring_escapes(self) -> None:
        value, index = parse_astring(r'"a\\b\"c"')
        self.assertEqual(value, 'a\\b"c')
        self.assertEqual(index, len(r'"a\\b\"c"'))

    def test_parse_parenthesized_list(self) -> None:
        values, _ = parse_parenthesized_list(r'(\Seen "two words" foo)')
        self.assertEqual(values, ["\\Seen", "two words", "foo"])

    def test_parse_x_gm_labels(self) -> None:
        meta = (
            r'1 (X-GM-MSGID 42 X-GM-LABELS ("\\Sent" "Projects/Alpha" "Bo&AO4-te") FLAGS (\Seen))'
        )
        self.assertEqual(parse_x_gm_labels(meta), ["\\Sent", "Projects/Alpha", "Boîte"])

    def test_parse_x_gm_labels_empty(self) -> None:
        self.assertEqual(parse_x_gm_labels("1 (X-GM-LABELS () FLAGS ())"), [])

    def test_parse_flags(self) -> None:
        self.assertEqual(parse_flags(r"1 (FLAGS (\Seen \Flagged))"), ["\\Seen", "\\Flagged"])

    def test_parse_list_line_special_use(self) -> None:
        folder = parse_list_line(r'(\HasNoChildren \Sent) "/" "[Gmail]/Messages envoyés"')
        self.assertIn("\\Sent", folder.attributes)
        self.assertEqual(folder.delimiter, "/")
        self.assertEqual(folder.name, "[Gmail]/Messages envoyés")

    def test_parse_list_line_unquoted(self) -> None:
        folder = parse_list_line(r'(\HasNoChildren) "/" Archive')
        self.assertEqual(folder.name, "Archive")
        self.assertEqual(folder.wire_name, "Archive")


if __name__ == "__main__":
    unittest.main()
