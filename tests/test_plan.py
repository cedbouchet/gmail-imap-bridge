import unittest
from pathlib import Path

from gmail_imap_bridge.config import Config, Folders, Mapping, ServerConfig
from gmail_imap_bridge.plan import (
    GmailEntry,
    LocalEntry,
    compute_target,
    plan_reconcile,
)
from gmail_imap_bridge.state import MessageState


def make_config(*, sent_upload: bool = False) -> Config:
    server = ServerConfig(
        host="example.net",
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
        sent_upload=sent_upload,
    )


def gm(
    gm_id: str,
    *,
    labels: tuple[str, ...],
    message_id: str | None = None,
    size: int = 100,
    uid: int = 1,
    config: Config | None = None,
) -> GmailEntry:
    config = config or make_config()
    target, kind = compute_target(labels, config)
    return GmailEntry(
        gm_msgid=gm_id,
        message_id=message_id or f"<{gm_id}@example.com>",
        size=size,
        uid=uid,
        labels=labels,
        flags=(),
        target_folder=target,
        target_kind=kind,
    )


def local(
    folder: str,
    *,
    message_id: str,
    size: int = 100,
    uid: int = 1,
) -> LocalEntry:
    return LocalEntry(
        folder=folder,
        uid=uid,
        message_id=message_id,
        size=size,
        flags=(),
    )


def state_row(entry: GmailEntry, local_folder: str) -> MessageState:
    return MessageState(
        gm_msgid=entry.gm_msgid,
        message_id=entry.message_id,
        size=entry.size,
        local_folder=local_folder,
        gmail_target=local_folder,
        gmail_labels=entry.labels,
        updated_at="2026-01-01T00:00:00+00:00",
    )


class TargetTests(unittest.TestCase):
    def test_target_priority(self) -> None:
        config = make_config()
        self.assertEqual(
            compute_target(("\\Inbox", "Admin/Taxes"), config), ("Admin/Taxes", "mapping")
        )
        self.assertEqual(compute_target(("\\Inbox",), config), ("INBOX", "inbox"))
        self.assertEqual(compute_target(("\\Sent",), config), ("Sent", "sent"))
        self.assertEqual(compute_target(("\\Important",), config), ("Archive", "fallback"))
        self.assertEqual(compute_target(("\\Draft", "\\Inbox"), config), (None, "skip"))


class PlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = make_config()

    def test_new_gmail_message_is_pulled(self) -> None:
        entry = gm("1", labels=("\\Inbox",), config=self.config)
        plan = plan_reconcile(self.config, {"1": entry}, [], {})
        self.assertEqual([a.kind for a in plan.actions], ["pull"])
        self.assertEqual(plan.actions[0].target_folder, "INBOX")

    def test_unlabelled_archived_goes_to_fallback(self) -> None:
        entry = gm("1", labels=("\\Important",), config=self.config)
        plan = plan_reconcile(self.config, {"1": entry}, [], {})
        self.assertEqual(plan.actions[0].target_folder, "Archive")

    def test_existing_local_matching_target_is_adopted(self) -> None:
        entry = gm("1", labels=("Projects/Alpha",), config=self.config)
        entries = [local("Projects/Alpha", message_id=entry.message_id)]
        plan = plan_reconcile(self.config, {"1": entry}, entries, {})
        self.assertEqual([a.kind for a in plan.actions], ["adopt"])

    def test_local_move_pushes_labels(self) -> None:
        entry = gm("1", labels=("\\Inbox",), config=self.config)
        entries = [local("Admin/Taxes", message_id=entry.message_id)]
        state = {"1": state_row(entry, "INBOX")}
        plan = plan_reconcile(self.config, {"1": entry}, entries, state)
        self.assertEqual([a.kind for a in plan.actions], ["push_labels"])
        self.assertEqual(plan.actions[0].target_folder, "Admin/Taxes")

    def test_gmail_label_move_moves_local(self) -> None:
        entry = gm("1", labels=("Admin/Taxes",), config=self.config)
        entries = [local("INBOX", message_id=entry.message_id, uid=7)]
        state = {"1": state_row(entry, "INBOX")}
        # Existing state came from an INBOX target; Gmail changed to a label.
        state["1"] = MessageState(
            gm_msgid="1",
            message_id=entry.message_id,
            size=entry.size,
            local_folder="INBOX",
            gmail_target="INBOX",
            gmail_labels=("\\Inbox",),
            updated_at="2026-01-01T00:00:00+00:00",
        )
        plan = plan_reconcile(self.config, {"1": entry}, entries, state)
        self.assertEqual([a.kind for a in plan.actions], ["move_local"])
        self.assertEqual(plan.actions[0].source_folder, "INBOX")
        self.assertEqual(plan.actions[0].target_folder, "Admin/Taxes")

    def test_conflict_local_wins(self) -> None:
        entry = gm("1", labels=("Admin/Taxes",), config=self.config)
        entries = [local("Projects/Alpha", message_id=entry.message_id)]
        state = {"1": state_row(entry, "INBOX")}
        plan = plan_reconcile(self.config, {"1": entry}, entries, state)
        self.assertEqual([a.kind for a in plan.actions], ["push_labels"])
        self.assertEqual(plan.actions[0].target_folder, "Projects/Alpha")
        self.assertIn("local wins", plan.actions[0].note)

    def test_local_deletion_trashes_gmail(self) -> None:
        entry = gm("1", labels=("\\Inbox",), config=self.config)
        state = {"1": state_row(entry, "INBOX")}
        plan = plan_reconcile(self.config, {"1": entry}, [], state)
        self.assertEqual([a.kind for a in plan.actions], ["trash_gmail"])

    def test_gmail_deletion_only_drops_state(self) -> None:
        entry = gm("1", labels=("\\Inbox",), config=self.config)
        state = {"1": state_row(entry, "INBOX")}
        entries = [local("INBOX", message_id=entry.message_id)]
        plan = plan_reconcile(self.config, {}, entries, state)
        self.assertEqual([a.kind for a in plan.actions], ["drop_state"])
        self.assertEqual(plan.actions[0].note, "Gmail message absent")

    def test_skipped_gmail_message_drops_state_with_skip_note(self) -> None:
        entry = gm("1", labels=("\\Draft", "\\Inbox"), config=self.config)
        state = {"1": state_row(entry, "INBOX")}
        entries = [local("INBOX", message_id=entry.message_id)]
        plan = plan_reconcile(self.config, {"1": entry}, entries, state)
        self.assertEqual([a.kind for a in plan.actions], ["drop_state"])
        self.assertEqual(plan.actions[0].note, "Gmail message skipped")

    def test_sent_is_pull_only(self) -> None:
        entry = gm("1", labels=("\\Sent",), message_id="<sent@example.com>", config=self.config)
        entries = [local("INBOX", message_id=entry.message_id)]
        plan = plan_reconcile(self.config, {"1": entry}, entries, {})
        self.assertEqual([a.kind for a in plan.actions], ["move_local"])
        self.assertEqual(plan.actions[0].target_folder, "Sent")

    def test_gmail_trash_moves_local_to_trash(self) -> None:
        entry = gm("1", labels=("\\Inbox",), config=self.config)
        trash_entry = GmailEntry(
            gm_msgid=entry.gm_msgid,
            message_id=entry.message_id,
            size=entry.size,
            uid=1,
            labels=entry.labels,
            flags=(),
            target_folder="Trash",
            target_kind="trash",
        )
        state = {"1": state_row(entry, "INBOX")}
        entries = [local("INBOX", message_id=entry.message_id, uid=7)]
        plan = plan_reconcile(self.config, {"1": trash_entry}, entries, state)
        self.assertEqual([a.kind for a in plan.actions], ["move_local"])
        self.assertEqual(plan.actions[0].source_folder, "INBOX")
        self.assertEqual(plan.actions[0].target_folder, "Trash")
        self.assertEqual(plan.actions[0].local_uid, 7)

    def test_gmail_restore_moves_local_from_trash(self) -> None:
        entry = gm("1", labels=("\\Inbox",), config=self.config)
        state = {"1": state_row(entry, "Trash")}
        entries = [local("Trash", message_id=entry.message_id, uid=7)]
        plan = plan_reconcile(self.config, {"1": entry}, entries, state)
        self.assertEqual([a.kind for a in plan.actions], ["move_local"])
        self.assertEqual(plan.actions[0].source_folder, "Trash")
        self.assertEqual(plan.actions[0].target_folder, "INBOX")

    def test_local_move_to_trash_trashes_gmail(self) -> None:
        entry = gm("1", labels=("\\Inbox",), config=self.config)
        state = {"1": state_row(entry, "INBOX")}
        entries = [local("Trash", message_id=entry.message_id, uid=7)]
        plan = plan_reconcile(self.config, {"1": entry}, entries, state)
        self.assertEqual([a.kind for a in plan.actions], ["trash_gmail"])
        self.assertEqual(plan.actions[0].target_folder, "Trash")

    def test_local_restore_from_trash_pushes_gmail(self) -> None:
        entry = gm("1", labels=("\\Inbox",), config=self.config)
        trash_entry = GmailEntry(
            gm_msgid=entry.gm_msgid,
            message_id=entry.message_id,
            size=entry.size,
            uid=1,
            labels=entry.labels,
            flags=(),
            target_folder="Trash",
            target_kind="trash",
        )
        state = {"1": state_row(entry, "Trash")}
        entries = [local("INBOX", message_id=entry.message_id, uid=7)]
        plan = plan_reconcile(self.config, {"1": trash_entry}, entries, state)
        self.assertEqual([a.kind for a in plan.actions], ["push_labels"])
        self.assertEqual(plan.actions[0].target_folder, "INBOX")

    def test_both_in_trash_adopts(self) -> None:
        entry = gm("1", labels=("\\Inbox",), config=self.config)
        trash_entry = GmailEntry(
            gm_msgid=entry.gm_msgid,
            message_id=entry.message_id,
            size=entry.size,
            uid=1,
            labels=entry.labels,
            flags=(),
            target_folder="Trash",
            target_kind="trash",
        )
        state = {"1": state_row(entry, "INBOX")}
        entries = [local("Trash", message_id=entry.message_id, uid=7)]
        plan = plan_reconcile(self.config, {"1": trash_entry}, entries, state)
        self.assertEqual([a.kind for a in plan.actions], ["adopt"])
        self.assertEqual(plan.actions[0].target_folder, "Trash")

    def test_local_trash_message_deleted_drops_state(self) -> None:
        entry = gm("1", labels=("\\Inbox",), config=self.config)
        trash_entry = GmailEntry(
            gm_msgid=entry.gm_msgid,
            message_id=entry.message_id,
            size=entry.size,
            uid=1,
            labels=entry.labels,
            flags=(),
            target_folder="Trash",
            target_kind="trash",
        )
        state = {"1": state_row(entry, "Trash")}
        plan = plan_reconcile(self.config, {"1": trash_entry}, [], state)
        self.assertEqual([a.kind for a in plan.actions], ["drop_state"])

    def test_gmail_permanent_delete_keeps_local(self) -> None:
        entry = gm("1", labels=("\\Inbox",), config=self.config)
        state = {"1": state_row(entry, "Trash")}
        entries = [local("Trash", message_id=entry.message_id, uid=7)]
        plan = plan_reconcile(self.config, {}, entries, state)
        self.assertEqual([a.kind for a in plan.actions], ["drop_state"])

    def test_new_local_sent_message_is_not_uploaded_by_default(self) -> None:
        entry = local("Sent", message_id="<new@example.com>", uid=4)
        plan = plan_reconcile(self.config, {}, [entry], {})
        self.assertEqual(plan.actions, ())

    def test_new_local_sent_message_uploads_when_enabled(self) -> None:
        config = make_config(sent_upload=True)
        entry = local("Sent", message_id="<new@example.com>", uid=4)
        plan = plan_reconcile(config, {}, [entry], {})
        self.assertEqual([a.kind for a in plan.actions], ["upload_sent"])
        self.assertEqual(plan.actions[0].local_uid, 4)
        self.assertEqual(plan.actions[0].source_folder, "Sent")

    def test_tracked_sent_message_is_not_uploaded_again(self) -> None:
        config = make_config(sent_upload=True)
        entry = local("Sent", message_id="<known@example.com>", uid=4)
        gm_entry = gm("1", labels=("\\Sent",), message_id="<known@example.com>", config=config)
        state = {"1": state_row(gm_entry, "Sent")}
        plan = plan_reconcile(config, {"1": gm_entry}, [entry], state)
        self.assertNotIn("upload_sent", [a.kind for a in plan.actions])

    def test_duplicate_message_id_size_is_skipped(self) -> None:
        first = gm(
            "1", labels=("\\Inbox",), message_id="<dup@example.com>", size=50, config=self.config
        )
        second = gm(
            "2", labels=("\\Inbox",), message_id="<dup@example.com>", size=50, config=self.config
        )
        plan = plan_reconcile(self.config, {"1": first, "2": second}, [], {})
        self.assertEqual({a.kind for a in plan.actions}, {"warn"})
        self.assertEqual(plan.counts.get("warn"), 2)

    def test_ignored_label_change_refreshes_state(self) -> None:
        entry = gm("1", labels=("\\Inbox", "Unmapped"), config=self.config)
        entries = [local("INBOX", message_id=entry.message_id)]
        state = {
            "1": MessageState(
                gm_msgid="1",
                message_id=entry.message_id,
                size=entry.size,
                local_folder="INBOX",
                gmail_target="INBOX",
                gmail_labels=("\\Inbox",),
                updated_at="2026-01-01T00:00:00+00:00",
            )
        }
        plan = plan_reconcile(self.config, {"1": entry}, entries, state)
        self.assertEqual([a.kind for a in plan.actions], ["refresh"])

    def test_gmail_change_matching_local_updates_state(self) -> None:
        entry = gm("1", labels=("Admin/Taxes",), config=self.config)
        entries = [local("Admin/Taxes", message_id=entry.message_id)]
        state = {"1": state_row(entry, "INBOX")}
        state["1"] = MessageState(
            gm_msgid="1",
            message_id=entry.message_id,
            size=entry.size,
            local_folder="Admin/Taxes",
            gmail_target="INBOX",
            gmail_labels=("\\Inbox",),
            updated_at="2026-01-01T00:00:00+00:00",
        )
        plan = plan_reconcile(self.config, {"1": entry}, entries, state)
        self.assertEqual([a.kind for a in plan.actions], ["adopt"])

    def test_no_change_no_action(self) -> None:
        entry = gm("1", labels=("\\Inbox",), config=self.config)
        entries = [local("INBOX", message_id=entry.message_id)]
        state = {"1": state_row(entry, "INBOX")}
        plan = plan_reconcile(self.config, {"1": entry}, entries, state)
        self.assertEqual(plan.actions, ())


if __name__ == "__main__":
    unittest.main()
