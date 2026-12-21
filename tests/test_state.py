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

    def test_folder_sync_and_uid_maps(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "bridge.sqlite3"
        state = State(path)
        state.set_folder_sync("gmail", "All Mail", uidvalidity=10, uidnext=20, highestmodseq=99)
        state.replace_folder_messages("gmail", "All Mail", {1: "gm1", 2: "gm2"})
        state.add_folder_messages("gmail", "All Mail", {3: "gm3"})
        state.delete_folder_messages("gmail", "All Mail", {2})
        state.commit()
        sync_state = state.get_folder_sync("gmail", "All Mail")
        self.assertIsNotNone(sync_state)
        assert sync_state is not None
        self.assertEqual(sync_state.uidvalidity, 10)
        self.assertEqual(sync_state.highestmodseq, 99)
        self.assertEqual(state.get_uid_map("gmail", "All Mail"), {1: "gm1", 3: "gm3"})
        state.delete_folder_sync("gmail", "All Mail")
        self.assertIsNone(state.get_folder_sync("gmail", "All Mail"))
        state.close()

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
