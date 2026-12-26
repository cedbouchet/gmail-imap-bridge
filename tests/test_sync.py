import logging
import tempfile
import unittest
from pathlib import Path

from gmail_imap_bridge.config import Config, Folders, Mapping, ServerConfig
from gmail_imap_bridge.imap_client import RemoteMessage
from gmail_imap_bridge.imap_utf7 import FolderListing
from gmail_imap_bridge.incremental import scan_local_maps
from gmail_imap_bridge.plan import PlanAction
from gmail_imap_bridge.state import State
from gmail_imap_bridge.sync import (
    BridgeError,
    Executor,
    _gmail_special_wires,
    _prepare_local_folders,
)


def make_config(*, create_missing_folders: bool = False) -> Config:
    server = ServerConfig(
        host="mail.example.net",
        port=993,
        username="alice",
        password_command="true",
    )
    return Config(
        gmail=server,
        local=server,
        folders=Folders(inbox="INBOX", sent="Sent", fallback="Archive", trash="Trash"),
        mappings=(
            Mapping(gmail="Projects/Alpha", local="Projects/Alpha"),
            Mapping(gmail="Admin/Taxes", local="Admin/Taxes"),
        ),
        skip_gmail_labels=("\\Draft", "\\Drafts", "\\Junk"),
        ignore_gm_msgids=(),
        state_path=Path("/tmp/unused.sqlite"),
        create_missing_folders=create_missing_folders,
    )


def listing(name: str, *attributes: str) -> FolderListing:
    return FolderListing(attributes or ("\\HasNoChildren",), "/", name, name)


class FakeLocal:
    def __init__(self, names: list[str]) -> None:
        self.folders = [listing(name) for name in names]
        self.created: list[str] = []

    def list_folders(self) -> list[FolderListing]:
        return list(self.folders)

    def create_mailbox(self, name: str) -> None:
        self.created.append(name)
        self.folders.append(listing(name))


class PrepareLocalFoldersTests(unittest.TestCase):
    def test_creates_only_missing_mapped_and_fallback_folders(self) -> None:
        config = make_config(create_missing_folders=True)
        local = FakeLocal(["INBOX", "Sent", "Projects/Alpha"])
        wires, created, planned = _prepare_local_folders(
            config, local, logging.getLogger("test"), dry_run=False
        )
        self.assertEqual(created, ["Admin/Taxes", "Archive", "Trash"])
        self.assertEqual(planned, [])
        self.assertEqual(local.created, ["Admin/Taxes", "Archive", "Trash"])
        self.assertEqual(
            sorted(wires),
            ["Admin/Taxes", "Archive", "INBOX", "Projects/Alpha", "Sent", "Trash"],
        )

    def test_existing_folders_are_not_recreated(self) -> None:
        config = make_config(create_missing_folders=True)
        local = FakeLocal(["INBOX", "Sent", "Trash", "Projects/Alpha", "Admin/Taxes", "Archive"])
        wires, created, planned = _prepare_local_folders(
            config, local, logging.getLogger("test"), dry_run=False
        )
        self.assertEqual(created, [])
        self.assertEqual(planned, [])
        self.assertEqual(local.created, [])
        self.assertEqual(len(wires), 6)

    def test_disabled_option_keeps_strict_error(self) -> None:
        config = make_config(create_missing_folders=False)
        local = FakeLocal(["INBOX", "Sent", "Projects/Alpha"])
        with self.assertRaises(BridgeError):
            _prepare_local_folders(config, local, logging.getLogger("test"), dry_run=False)
        self.assertEqual(local.created, [])

    def test_dry_run_plans_without_creating(self) -> None:
        config = make_config(create_missing_folders=True)
        local = FakeLocal(["INBOX", "Sent", "Projects/Alpha"])
        wires, created, planned = _prepare_local_folders(
            config, local, logging.getLogger("test"), dry_run=True
        )
        self.assertEqual(created, [])
        self.assertEqual(planned, ["Admin/Taxes", "Archive", "Trash"])
        self.assertEqual(local.created, [])
        self.assertEqual(sorted(wires), ["INBOX", "Projects/Alpha", "Sent"])

    def test_inbox_and_sent_are_never_created(self) -> None:
        config = make_config(create_missing_folders=True)
        local = FakeLocal(["Projects/Alpha", "Admin/Taxes", "Archive", "Trash"])
        with self.assertRaises(BridgeError):
            _prepare_local_folders(config, local, logging.getLogger("test"), dry_run=False)
        self.assertEqual(local.created, [])

    def test_noselect_folder_is_treated_as_missing(self) -> None:
        config = make_config(create_missing_folders=True)
        local = FakeLocal(["INBOX", "Sent", "Trash"])
        local.folders.extend(
            [
                listing("Projects/Alpha", "\\Noselect"),
                listing("Admin/Taxes"),
                listing("Archive"),
            ]
        )
        wires, created, _ = _prepare_local_folders(
            config, local, logging.getLogger("test"), dry_run=False
        )
        self.assertEqual(created, ["Projects/Alpha"])
        self.assertEqual(wires["Projects/Alpha"], "Projects/Alpha")


class ScanMissingFolderTests(unittest.TestCase):
    def test_scan_skips_missing_wire_without_error(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        state = State(Path(directory.name) / "bridge.sqlite3")
        self.addCleanup(state.close)

        class NoCallLocal:
            def select_state(self, *args: object, **kwargs: object) -> object:
                raise AssertionError("missing folder must not be selected")

        config = make_config(create_missing_folders=True)
        maps = scan_local_maps(
            config,
            NoCallLocal(),  # type: ignore[arg-type]
            {},
            state,
            {},
            persist=False,
            logger=logging.getLogger("test"),
        )
        self.assertEqual(maps, {})


class FakeGmail:
    def __init__(self, labels: set[str] | None = None) -> None:
        self.labels = labels or set()
        self.calls: list[str] = []

    def list_folders(self) -> list[FolderListing]:
        return [
            listing("[Gmail]/All Mail", "\\HasNoChildren", "\\All"),
            listing("[Gmail]/Trash", "\\HasNoChildren", "\\Trash"),
            listing("Admin/Taxes"),
        ]

    def gmail_find_uid(self, all_mail_wire: str, gm_msgid: str) -> int:
        self.calls.append("find_uid")
        return 5

    def gmail_get_labels(self, all_mail_wire: str, uid: int) -> set[str]:
        self.calls.append("get_labels")
        return set(self.labels)

    def gmail_store_labels(
        self, all_mail_wire: str, uid: int, *, add: set[str], remove: set[str]
    ) -> None:
        self.calls.append("store_labels")
        self.labels = (self.labels | set(add)) - set(remove)


class GmailLabelTests(unittest.TestCase):
    def test_gmail_special_wires_returns_label_names(self) -> None:
        wires = _gmail_special_wires(FakeGmail())  # type: ignore[arg-type]
        self.assertEqual(
            wires,
            (
                "[Gmail]/All Mail",
                "[Gmail]/Trash",
                {
                    "[Gmail]/All Mail",
                    "[Gmail]/Trash",
                    "Admin/Taxes",
                },
            ),
        )

    def test_executor_refuses_to_create_missing_gmail_label(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        state = State(Path(directory.name) / "bridge.sqlite3")
        self.addCleanup(state.close)
        config = make_config(create_missing_folders=True)
        gmail = FakeGmail()
        executor = Executor(
            config,
            gmail,  # type: ignore[arg-type]
            FakeLocal(["INBOX", "Sent", "Projects/Alpha", "Admin/Taxes", "Archive"]),  # type: ignore[arg-type]
            state,
            None,
            logging.getLogger("test"),
            dry_run=False,
        )
        executor.prepare({}, "[Gmail]/All Mail", "[Gmail]/Trash", {"Projects/Alpha"})
        action = PlanAction(
            kind="push_labels",
            gm_msgid="1",
            message_id="<1@example.com>",
            size=100,
            gmail_uid=5,
            local_uid=1,
            source_folder="Admin/Taxes",
            target_folder="Admin/Taxes",
            gmail_labels=("\\Inbox",),
            note="local move",
        )
        executor.apply(action)
        self.assertEqual(executor.errors, 1)
        self.assertEqual(gmail.calls, [])
        self.assertEqual(dict(executor.stats), {})

    def test_executor_pushes_when_label_exists(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        state = State(Path(directory.name) / "bridge.sqlite3")
        self.addCleanup(state.close)
        config = make_config(create_missing_folders=True)
        gmail = FakeGmail({"Admin/Taxes", "\\Inbox"})
        executor = Executor(
            config,
            gmail,  # type: ignore[arg-type]
            FakeLocal(["INBOX", "Sent", "Projects/Alpha", "Admin/Taxes", "Archive"]),  # type: ignore[arg-type]
            state,
            None,
            logging.getLogger("test"),
            dry_run=False,
        )
        executor.prepare({}, "[Gmail]/All Mail", "[Gmail]/Trash", {"Admin/Taxes", "Projects/Alpha"})
        action = PlanAction(
            kind="push_labels",
            gm_msgid="1",
            message_id="<1@example.com>",
            size=100,
            gmail_uid=5,
            local_uid=1,
            source_folder="Admin/Taxes",
            target_folder="Admin/Taxes",
            gmail_labels=("\\Inbox",),
            note="local move",
        )
        executor.apply(action)
        self.assertEqual(executor.errors, 0)
        self.assertEqual(executor.stats["push_labels"], 1)
        self.assertIn("store_labels", gmail.calls)


class TrashUntrashFakeGmail:
    def __init__(self) -> None:
        self.in_trash = True
        self.labels = {"Projects/Alpha", "\\Inbox", "\\Other"}
        self.calls: list[str] = []

    def gmail_find_uid(self, wire: str, gm_msgid: str) -> int | None:
        self.calls.append(f"find:{wire}")
        if wire == "[Gmail]/Trash":
            return 9 if self.in_trash else None
        return None if self.in_trash else 5

    def gmail_untrash(self, wire: str, uid: int) -> None:
        self.calls.append("untrash")
        self.in_trash = False

    def gmail_get_labels(self, wire: str, uid: int) -> set[str]:
        self.calls.append("get_labels")
        return set(self.labels)

    def gmail_store_labels(self, wire: str, uid: int, *, add: set[str], remove: set[str]) -> None:
        self.calls.append("store_labels")
        self.labels = (self.labels | set(add)) - set(remove)


class TrashExecutorTests(unittest.TestCase):
    def test_push_labels_untrashes_gmail_message_first(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        state = State(Path(directory.name) / "bridge.sqlite3")
        self.addCleanup(state.close)
        config = make_config(create_missing_folders=True)
        gmail = TrashUntrashFakeGmail()
        executor = Executor(
            config,
            gmail,  # type: ignore[arg-type]
            FakeLocal(["INBOX", "Sent", "Trash", "Projects/Alpha", "Admin/Taxes", "Archive"]),  # type: ignore[arg-type]
            state,
            None,
            logging.getLogger("test"),
            dry_run=False,
        )
        executor.prepare({}, "[Gmail]/All Mail", "[Gmail]/Trash", {"Admin/Taxes", "Projects/Alpha"})
        action = PlanAction(
            kind="push_labels",
            gm_msgid="1",
            message_id="<1@example.com>",
            size=100,
            local_uid=1,
            source_folder="Admin/Taxes",
            target_folder="Admin/Taxes",
            gmail_labels=("\\Inbox",),
            note="local restore from Trash",
        )
        executor.apply(action)
        self.assertEqual(executor.errors, 0)
        self.assertIn("untrash", gmail.calls)
        self.assertIn("store_labels", gmail.calls)
        self.assertEqual(state.get_messages()["1"].gmail_target, "Admin/Taxes")

    def test_trash_gmail_local_move_keeps_state_in_trash(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        state = State(Path(directory.name) / "bridge.sqlite3")
        self.addCleanup(state.close)
        config = make_config(create_missing_folders=True)

        class GmailTrashFake:
            def __init__(self) -> None:
                self.trashed = False
                self.calls: list[str] = []

            def gmail_find_uid(self, wire: str, gm_msgid: str) -> int | None:
                return None if self.trashed else 5

            def gmail_trash(self, wire: str, uid: int) -> None:
                self.calls.append("trash")
                self.trashed = True

        gmail = GmailTrashFake()
        executor = Executor(
            config,
            gmail,  # type: ignore[arg-type]
            FakeLocal(["INBOX", "Sent", "Trash", "Projects/Alpha", "Admin/Taxes", "Archive"]),  # type: ignore[arg-type]
            state,
            None,
            logging.getLogger("test"),
            dry_run=False,
        )
        executor.prepare({}, "[Gmail]/All Mail", "[Gmail]/Trash")
        action = PlanAction(
            kind="trash_gmail",
            gm_msgid="1",
            message_id="<1@example.com>",
            size=100,
            local_uid=1,
            source_folder="Trash",
            target_folder="Trash",
            gmail_labels=("\\Inbox",),
            note="local move to Trash",
        )
        executor.apply(action)
        self.assertEqual(executor.errors, 0)
        self.assertEqual(gmail.calls, ["trash"])
        row = state.get_messages()["1"]
        self.assertEqual(row.local_folder, "Trash")
        self.assertEqual(row.gmail_target, "Trash")


class SentUploadFakeGmail:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def append(self, wire_name: str, message: bytes, flags: tuple[str, ...] = ()) -> int | None:
        self.calls.append(f"append:{wire_name}")
        return 12

    def fetch_metadata(
        self, wire_name: str, uids: list[int], *, gmail: bool
    ) -> list[RemoteMessage]:
        self.calls.append(f"fetch:{wire_name}")
        return [
            RemoteMessage(
                uid=uids[0],
                gm_msgid="999",
                message_id="<sent@example.com>",
                size=100,
                labels=("\\Sent",),
                flags=("\\Seen",),
            )
        ]


class SentUploadFakeLocal:
    def fetch_body(self, wire_name: str, uid: int) -> bytes:
        return b"Subject: test\r\n\r\nbody"


class SentUploadExecutorTests(unittest.TestCase):
    def test_upload_sent_appends_to_gmail_and_tracks_state(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        state = State(Path(directory.name) / "bridge.sqlite3")
        self.addCleanup(state.close)
        config = make_config(create_missing_folders=True)
        gmail = SentUploadFakeGmail()
        executor = Executor(
            config,
            gmail,  # type: ignore[arg-type]
            SentUploadFakeLocal(),  # type: ignore[arg-type]
            state,
            None,
            logging.getLogger("test"),
            dry_run=False,
        )
        executor.prepare(
            {"Sent": "Sent"},
            "[Gmail]/All Mail",
            "[Gmail]/Trash",
            sent_wire="[Gmail]/Sent Mail",
        )
        action = PlanAction(
            kind="upload_sent",
            message_id="<sent@example.com>",
            size=100,
            local_uid=4,
            source_folder="Sent",
            target_folder="Sent",
            note="new local Sent message",
        )
        executor.apply(action)
        self.assertEqual(executor.errors, 0)
        self.assertEqual(executor.stats["upload_sent"], 1)
        self.assertEqual(gmail.calls, ["append:[Gmail]/Sent Mail", "fetch:[Gmail]/Sent Mail"])
        row = state.get_messages()["999"]
        self.assertEqual(row.local_folder, "Sent")
        self.assertEqual(row.gmail_target, "Sent")
        self.assertEqual(state.get_uid_map("local", "Sent"), {4: "999"})


if __name__ == "__main__":
    unittest.main()
