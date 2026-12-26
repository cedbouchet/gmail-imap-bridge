import tempfile
import unittest
from pathlib import Path

from gmail_imap_bridge.config import ConfigError, load_config

BASE = """
state_path = "state/bridge.sqlite3"

[gmail]
host = "imap.gmail.com"
username = "alice@example.com"
password_command = "echo secret"

[local]
host = "mail.example.net"
username = "alice"
password_command = "echo secret"

[folders]
inbox = "INBOX"
sent = "Sent"
fallback = "Archive"
trash = "Trash"

[[mapping]]
gmail = "Projects/Alpha"
local = "Projects/Alpha"
"""


class ConfigTests(unittest.TestCase):
    def _write(self, content: str) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "config.toml"
        path.write_text(content, encoding="utf-8")
        return path

    def test_valid_config_and_relative_paths(self) -> None:
        path = self._write(BASE)
        config = load_config(path)
        self.assertEqual(config.gmail.port, 993)
        self.assertEqual(config.local.tls_verify, True)
        self.assertEqual(config.state_path, path.parent / "state" / "bridge.sqlite3")
        self.assertEqual(config.mappings[0].gmail, "Projects/Alpha")
        self.assertIn("\\Draft", config.skip_gmail_labels)
        self.assertEqual(config.max_pull_per_run, 200)
        self.assertFalse(config.create_missing_folders)

    def test_create_missing_folders(self) -> None:
        content = BASE.replace(
            'state_path = "state/bridge.sqlite3"',
            'state_path = "state/bridge.sqlite3"\ncreate_missing_folders = true',
        )
        path = self._write(content)
        config = load_config(path)
        self.assertTrue(config.create_missing_folders)

    def test_sent_upload(self) -> None:
        content = BASE.replace(
            'state_path = "state/bridge.sqlite3"',
            'state_path = "state/bridge.sqlite3"\nsent_upload = true',
        )
        path = self._write(content)
        config = load_config(path)
        self.assertTrue(config.sent_upload)

    def test_invalid_create_missing_folders(self) -> None:
        content = BASE.replace(
            'state_path = "state/bridge.sqlite3"',
            'state_path = "state/bridge.sqlite3"\ncreate_missing_folders = "yes"',
        )
        path = self._write(content)
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_ignore_gm_msgids(self) -> None:
        content = BASE.replace(
            'state_path = "state/bridge.sqlite3"',
            'state_path = "state/bridge.sqlite3"\nignore_gm_msgids = ["123", "456"]',
        )
        path = self._write(content)
        config = load_config(path)
        self.assertEqual(config.ignore_gm_msgids, ("123", "456"))

    def test_invalid_ignore_gm_msgids(self) -> None:
        content = BASE.replace(
            'state_path = "state/bridge.sqlite3"',
            'state_path = "state/bridge.sqlite3"\nignore_gm_msgids = [123]',
        )
        path = self._write(content)
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_missing_or_duplicate_trash_folder(self) -> None:
        missing = BASE.replace('trash = "Trash"\n', "")
        with self.assertRaises(ConfigError):
            load_config(self._write(missing))
        duplicate = BASE.replace('trash = "Trash"', 'trash = "INBOX"')
        with self.assertRaises(ConfigError):
            load_config(self._write(duplicate))

    def test_duplicate_mapping(self) -> None:
        content = BASE + '\n[[mapping]]\ngmail = "Projects/Alpha"\nlocal = "Other"\n'
        path = self._write(content)
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_mapping_conflicts_with_special_folder(self) -> None:
        content = BASE + '\n[[mapping]]\ngmail = "Other"\nlocal = "INBOX"\n'
        path = self._write(content)
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_missing_required_field(self) -> None:
        path = self._write(BASE.replace('username = "alice@example.com"\n', ""))
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_invalid_toml(self) -> None:
        path = self._write("[gmail\n")
        with self.assertRaises(ConfigError):
            load_config(path)


if __name__ == "__main__":
    unittest.main()
