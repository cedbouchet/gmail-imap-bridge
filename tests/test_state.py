import tempfile
import unittest
from pathlib import Path

from gmail_imap_bridge.state import State


class StateTests(unittest.TestCase):
    def test_upsert_read_delete_and_runs(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "state" / "bridge.sqlite3"
        state = State(path)
        state.upsert_message("42", "<m@example.com>", 100, "INBOX", "INBOX", ("\\Inbox",))
        rows = state.get_messages()
        self.assertEqual(rows["42"].local_folder, "INBOX")
        self.assertEqual(rows["42"].gmail_labels, ("\\Inbox",))
        run_id = state.start_run("test")
        self.assertIsNotNone(run_id)
        state.add_audit(run_id, "42", "adopt", {"note": "test"})
        state.finish_run(run_id, "ok", {"adopted": 1})
        state.delete_message("42")
        state.commit()
        self.assertEqual(state.get_messages(), {})
        state.close()

        readonly = State(path, readonly=True)
        try:
            self.assertEqual(readonly.get_messages(), {})
        finally:
            readonly.close()

    def test_readonly_missing_file(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "missing.sqlite3"
        state = State(path, readonly=True)
        self.assertEqual(state.get_messages(), {})
        self.assertFalse(path.exists())
        state.close()


if __name__ == "__main__":
    unittest.main()
