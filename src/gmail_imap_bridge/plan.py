"""Pure reconciliation planning (no I/O; unit-testable)."""

from __future__ import annotations

from dataclasses import dataclass, field

from .config import Config, Folders, Mapping
from .state import MessageState

INBOX_LABEL = "\\Inbox"
SENT_LABEL = "\\Sent"


@dataclass(frozen=True)
class GmailEntry:
    gm_msgid: str
    message_id: str
    size: int
    uid: int
    labels: tuple[str, ...]
    flags: tuple[str, ...]
    target_folder: str | None
    target_kind: str  # "mapping", "inbox", "sent", "fallback", "skip"


@dataclass(frozen=True)
class LocalEntry:
    folder: str
    uid: int
    message_id: str
    size: int
    flags: tuple[str, ...]

    @property
    def key(self) -> tuple[str, int]:
        return (self.message_id, self.size)


@dataclass(frozen=True)
class PlanAction:
    kind: str
    gm_msgid: str | None = None
    message_id: str = ""
    size: int = 0
    gmail_uid: int | None = None
    local_uid: int | None = None
    source_folder: str | None = None
    target_folder: str | None = None
    gmail_labels: tuple[str, ...] = ()
    note: str = ""


@dataclass(frozen=True)
class Plan:
    actions: tuple[PlanAction, ...]
    counts: dict[str, int] = field(default_factory=dict)


def compute_target(labels: tuple[str, ...], config: Config) -> tuple[str | None, str]:
    """Return (local folder, kind) for one Gmail message's label set."""
    label_set = set(labels)
    if label_set.intersection(config.skip_gmail_labels):
        return None, "skip"
    for mapping in config.mappings:
        if mapping.gmail in label_set:
            return mapping.local, "mapping"
    if INBOX_LABEL in label_set:
        return config.folders.inbox, "inbox"
    if SENT_LABEL in label_set:
        return config.folders.sent, "sent"
    return config.folders.fallback, "fallback"


def managed_folders(config: Config) -> set[str]:
    folders: set[str] = {
        config.folders.inbox,
        config.folders.sent,
        config.folders.fallback,
        config.folders.trash,
    }
    folders.update(mapping.local for mapping in config.mappings)
    return folders


def push_target(local_folder: str, folders: Folders, mappings: tuple[Mapping, ...]) -> str | None:
    """Return the expected local target after pushing a local folder to Gmail.

    Returns None when the local folder cannot be pushed through labels (Sent is
    read-only; Trash is handled through Gmail Trash actions).
    """
    if local_folder in {folders.sent, folders.trash}:
        return None
    if local_folder == folders.inbox:
        return folders.inbox
    if local_folder == folders.fallback:
        return folders.fallback
    for mapping in mappings:
        if mapping.local == local_folder:
            return local_folder
    return None


def _warn(gm: GmailEntry | None, note: str) -> PlanAction:
    if gm is None:
        return PlanAction(kind="warn", note=note)
    return PlanAction(
        kind="warn",
        gm_msgid=gm.gm_msgid,
        message_id=gm.message_id,
        size=gm.size,
        gmail_uid=gm.uid,
        gmail_labels=gm.labels,
        note=note,
    )


def _state_action(
    kind: str,
    gm: GmailEntry,
    *,
    target_folder: str | None = None,
    local_uid: int | None = None,
    source_folder: str | None = None,
    note: str = "",
) -> PlanAction:
    return PlanAction(
        kind=kind,
        gm_msgid=gm.gm_msgid,
        message_id=gm.message_id,
        size=gm.size,
        gmail_uid=gm.uid,
        local_uid=local_uid,
        source_folder=source_folder,
        target_folder=target_folder,
        gmail_labels=gm.labels,
        note=note,
    )


def plan_reconcile(
    config: Config,
    gmail_entries: dict[str, GmailEntry],
    local_entries: list[LocalEntry],
    state_rows: dict[str, MessageState],
) -> Plan:
    actions: list[PlanAction] = []

    # Index local occurrences by (Message-ID, RFC822.SIZE).
    local_by_key: dict[tuple[str, int], list[LocalEntry]] = {}
    for entry in local_entries:
        local_by_key.setdefault(entry.key, []).append(entry)

    # Index in-scope Gmail messages by key, detecting collisions.
    active_gmail = {
        gm_id: entry for gm_id, entry in gmail_entries.items() if entry.target_folder is not None
    }
    gm_by_key: dict[tuple[str, int], list[GmailEntry]] = {}
    for entry in active_gmail.values():
        gm_by_key.setdefault((entry.message_id, entry.size), []).append(entry)

    ambiguous_keys = {key for key, entries in gm_by_key.items() if len(entries) > 1}
    ambiguous_local_keys = {key for key, entries in local_by_key.items() if len(entries) > 1}

    local_by_gm: dict[str, LocalEntry] = {}
    for gm_id, entry in active_gmail.items():
        key = (entry.message_id, entry.size)
        if key in ambiguous_keys:
            actions.append(_warn(entry, "ambiguous Gmail Message-ID+size; skipped"))
            continue
        if key in ambiguous_local_keys:
            actions.append(_warn(entry, "ambiguous local Message-ID+size; skipped"))
            continue
        occurrences = local_by_key.get(key, [])
        if occurrences:
            local_by_gm[gm_id] = occurrences[0]

    # State rows whose Gmail message is absent or now skipped are dropped.
    for gm_id in state_rows:
        gm = gmail_entries.get(gm_id)
        if gm is None:
            actions.append(
                PlanAction(kind="drop_state", gm_msgid=gm_id, note="Gmail message absent")
            )
        elif gm.target_folder is None:
            actions.append(
                PlanAction(kind="drop_state", gm_msgid=gm_id, note="Gmail message skipped")
            )

    for gm_id, gm in active_gmail.items():
        key = (gm.message_id, gm.size)
        if key in ambiguous_keys or key in ambiguous_local_keys:
            continue
        target = gm.target_folder
        assert target is not None
        state_row = state_rows.get(gm_id)
        local_occ = local_by_gm.get(gm_id)
        sent_source = gm.target_kind == "sent"

        if state_row is None:
            if local_occ is None:
                actions.append(_state_action("pull", gm, target_folder=target))
                continue
            if local_occ.folder == target:
                actions.append(_state_action("adopt", gm, target_folder=target))
                continue
            if sent_source:
                actions.append(
                    _state_action(
                        "move_local",
                        gm,
                        target_folder=target,
                        local_uid=local_occ.uid,
                        source_folder=local_occ.folder,
                        note="Sent is read-only; restoring local Sent copy",
                    )
                )
                continue
            if local_occ.folder == config.folders.sent:
                actions.append(_warn(gm, "local message in Sent cannot be pushed; skipped"))
                continue
            if local_occ.folder == config.folders.trash:
                actions.append(
                    _state_action(
                        "move_local",
                        gm,
                        target_folder=target,
                        local_uid=local_occ.uid,
                        source_folder=local_occ.folder,
                        note="Gmail active message; restoring local copy from Trash",
                    )
                )
                continue
            expected = push_target(local_occ.folder, config.folders, config.mappings)
            if expected is None:
                actions.append(_warn(gm, f"local folder {local_occ.folder!r} is not pushable"))
                continue
            actions.append(
                _state_action(
                    "push_labels",
                    gm,
                    target_folder=local_occ.folder,
                    source_folder=local_occ.folder,
                    local_uid=local_occ.uid,
                    note="bootstrap: local folder wins",
                )
            )
            continue

        # Known message.
        if local_occ is None:
            if sent_source:
                actions.append(
                    _state_action(
                        "pull",
                        gm,
                        target_folder=target,
                        note="restore missing local Sent message",
                    )
                )
            elif target == config.folders.trash:
                actions.append(
                    _state_action(
                        "drop_state",
                        gm,
                        note="local trash message deleted",
                    )
                )
            else:
                actions.append(
                    _state_action(
                        "trash_gmail",
                        gm,
                        note="local message deleted",
                    )
                )
            continue

        local_folder = local_occ.folder
        local_changed = local_folder != state_row.local_folder
        gmail_changed = target != state_row.gmail_target

        if local_folder == config.folders.trash and target == config.folders.trash:
            if local_changed or gmail_changed:
                actions.append(
                    _state_action(
                        "adopt",
                        gm,
                        target_folder=config.folders.trash,
                        note="both sides in Trash",
                    )
                )
            continue

        if local_folder == config.folders.trash and local_changed:
            actions.append(
                _state_action(
                    "trash_gmail",
                    gm,
                    target_folder=config.folders.trash,
                    source_folder=config.folders.trash,
                    local_uid=local_occ.uid,
                    note="local move to Trash",
                )
            )
            continue

        if sent_source:
            if local_folder != target:
                actions.append(
                    _state_action(
                        "move_local",
                        gm,
                        target_folder=target,
                        local_uid=local_occ.uid,
                        source_folder=local_folder,
                        note="Sent is read-only; restoring local Sent copy",
                    )
                )
            continue

        if local_folder == config.folders.sent:
            actions.append(
                _state_action(
                    "move_local",
                    gm,
                    target_folder=target,
                    local_uid=local_occ.uid,
                    source_folder=local_folder,
                    note="moving out of read-only Sent folder; restoring Gmail target",
                )
            )
            continue

        if local_changed and gmail_changed:
            if local_folder == target:
                actions.append(_state_action("adopt", gm, target_folder=target))
            elif push_target(local_folder, config.folders, config.mappings) is not None:
                actions.append(
                    _state_action(
                        "push_labels",
                        gm,
                        target_folder=local_folder,
                        source_folder=local_folder,
                        local_uid=local_occ.uid,
                        note="conflict local vs Gmail: local wins",
                    )
                )
            else:
                actions.append(
                    _warn(gm, f"conflict and local folder {local_folder!r} is not pushable")
                )
            continue

        if local_changed:
            if push_target(local_folder, config.folders, config.mappings) is None:
                actions.append(_warn(gm, f"local folder {local_folder!r} is not pushable"))
                continue
            actions.append(
                _state_action(
                    "push_labels",
                    gm,
                    target_folder=local_folder,
                    source_folder=local_folder,
                    local_uid=local_occ.uid,
                    note="local move",
                )
            )
            continue

        if gmail_changed:
            if local_folder == target:
                actions.append(_state_action("adopt", gm, target_folder=target))
            else:
                note = "Gmail Trash" if gm.target_kind == "trash" else "Gmail label change"
                actions.append(
                    _state_action(
                        "move_local",
                        gm,
                        target_folder=target,
                        local_uid=local_occ.uid,
                        source_folder=local_folder,
                        note=note,
                    )
                )
            continue

        if set(gm.labels) != set(state_row.gmail_labels):
            actions.append(
                _state_action(
                    "refresh",
                    gm,
                    target_folder=target,
                    source_folder=local_folder,
                    note="Gmail labels refresh",
                )
            )
            continue

        # In sync; no state write required.

    if config.sent_upload:
        sent_folder = config.folders.sent
        known_keys = set(gm_by_key) | {(row.message_id, row.size) for row in state_rows.values()}
        uploaded_keys: set[tuple[str, int]] = set()
        for entry in local_entries:
            if entry.folder != sent_folder:
                continue
            key = entry.key
            if key in known_keys or key in ambiguous_local_keys or key in uploaded_keys:
                continue
            uploaded_keys.add(key)
            actions.append(
                PlanAction(
                    kind="upload_sent",
                    message_id=entry.message_id,
                    size=entry.size,
                    local_uid=entry.uid,
                    source_folder=sent_folder,
                    target_folder=sent_folder,
                    note="new local Sent message",
                )
            )

    counts: dict[str, int] = {}
    for action in actions:
        counts[action.kind] = counts.get(action.kind, 0) + 1
    return Plan(actions=tuple(actions), counts=counts)
