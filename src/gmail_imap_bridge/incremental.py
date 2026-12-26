"""Incremental UID/CONDSTORE synchronization helpers."""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any

from .config import Config
from .imap_client import ImapClient, MailboxState
from .plan import GmailEntry, LocalEntry, compute_target, managed_folders
from .state import State

GMAIL_SIDE = "gmail"
LOCAL_SIDE = "local"
GMAIL_ALL_FOLDER = "All Mail"


def _normalize_labels(labels: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    return tuple(sorted(labels))


def _unique_key_index(state_rows: dict[str, Any]) -> dict[tuple[str, int], str]:
    counts: Counter[tuple[str, int]] = Counter(
        (row.message_id, row.size) for row in state_rows.values()
    )
    return {
        (row.message_id, row.size): gm
        for gm, row in state_rows.items()
        if counts[(row.message_id, row.size)] == 1
    }


def scan_local_maps(
    config: Config,
    local: ImapClient,
    folder_wires: dict[str, str],
    state: State,
    state_rows: dict[str, Any],
    *,
    persist: bool,
    logger: logging.Logger,
) -> dict[str, dict[int, str]]:
    """Incrementally refresh local folder UID -> gm_msgid mappings."""
    key_index = _unique_key_index(state_rows)
    maps: dict[str, dict[int, str]] = {}
    for name in sorted(managed_folders(config)):
        wire = folder_wires.get(name)
        if wire is None:
            logger.debug("local folder %s: missing (skipped)", name)
            continue
        info = local.select_state(wire, readonly=True)
        folder_state = state.get_folder_sync(LOCAL_SIDE, name)
        if folder_state is None or folder_state.uidvalidity != info.uidvalidity:
            uids = local.uid_search_all()
            metadata = local.fetch_metadata(wire, uids, gmail=False)
            mapping = {
                message.uid: key_index.get((message.message_id, message.size), "")
                for message in metadata
            }
            logger.debug("local folder %s: full scan (%d UIDs)", name, len(mapping))
            if persist:
                state.replace_folder_messages(LOCAL_SIDE, name, mapping)
                state.set_folder_sync(
                    LOCAL_SIDE,
                    name,
                    uidvalidity=info.uidvalidity,
                    uidnext=info.uidnext,
                    highestmodseq=info.highestmodseq,
                )
                state.commit()
            maps[name] = mapping
            continue

        old_map = state.get_uid_map(LOCAL_SIDE, name)
        current_uids = set(local.uid_search_all())
        old_uids = set(old_map)
        removed = old_uids - current_uids
        new_uids = current_uids - old_uids
        mapping = dict(old_map)
        new_map: dict[int, str] = {}
        if new_uids:
            metadata = local.fetch_metadata(wire, sorted(new_uids), gmail=False)
            for message in metadata:
                gm = key_index.get((message.message_id, message.size), "")
                new_map[message.uid] = gm
                mapping[message.uid] = gm
        for uid in removed:
            mapping.pop(uid, None)
        if removed or new_uids:
            logger.debug("local folder %s: +%d/-%d UIDs", name, len(new_uids), len(removed))
        if persist:
            if removed:
                state.delete_folder_messages(LOCAL_SIDE, name, removed)
            if new_map:
                state.add_folder_messages(LOCAL_SIDE, name, new_map)
            state.set_folder_sync(
                LOCAL_SIDE,
                name,
                uidvalidity=info.uidvalidity,
                uidnext=info.uidnext,
                highestmodseq=info.highestmodseq,
            )
            state.commit()
        maps[name] = mapping
    return maps


def local_entries_from_maps(
    maps: dict[str, dict[int, str]], state_rows: dict[str, Any]
) -> list[LocalEntry]:
    entries: list[LocalEntry] = []
    for folder, mapping in maps.items():
        for uid, gm in mapping.items():
            if not gm or gm not in state_rows:
                continue
            row = state_rows[gm]
            entries.append(
                LocalEntry(
                    folder=folder,
                    uid=uid,
                    message_id=row.message_id,
                    size=row.size,
                    flags=(),
                )
            )
    return entries


def unmatched_sent_entries(
    config: Config,
    local: ImapClient,
    folder_wires: dict[str, str],
    maps: dict[str, dict[int, str]],
    state_rows: dict[str, Any],
    logger: logging.Logger,
) -> list[LocalEntry]:
    """Fetch headers of local Sent messages not linked to a tracked Gmail message."""
    sent = config.folders.sent
    wire = folder_wires.get(sent)
    mapping = maps.get(sent, {})
    if wire is None or not mapping:
        return []
    uids = [uid for uid, gm in mapping.items() if not gm or gm not in state_rows]
    if not uids:
        return []
    entries = [
        LocalEntry(
            folder=sent,
            uid=message.uid,
            message_id=message.message_id,
            size=message.size,
            flags=message.flags,
        )
        for message in local.fetch_metadata(wire, sorted(uids), gmail=False)
    ]
    logger.debug("local Sent: %d unmatched message(s)", len(entries))
    return entries


def _gmail_bootstrap(
    config: Config,
    gmail: ImapClient,
    all_mail_wire: str,
    state: State,
    state_rows: dict[str, Any],
    *,
    persist: bool,
    logger: logging.Logger,
) -> tuple[dict[str, GmailEntry], MailboxState]:
    """Rebuild Gmail All Mail UID map and labels without fetching known headers."""
    info = gmail.select_state(all_mail_wire, readonly=True)
    uids = gmail.uid_search_all()
    uid_to_gm: dict[int, str] = {}
    labels_by_gm: dict[str, tuple[str, ...]] = {}
    if uids:
        for message in gmail.fetch_gmail_labels_since(all_mail_wire, 0):
            if message.gm_msgid is None:
                continue
            uid_to_gm[message.uid] = message.gm_msgid
            labels_by_gm[message.gm_msgid] = _normalize_labels(message.labels)
        missing_uids = set(uids) - set(uid_to_gm)
        if missing_uids:
            for message in gmail.fetch_metadata(all_mail_wire, sorted(missing_uids), gmail=True):
                if message.gm_msgid is None:
                    continue
                uid_to_gm[message.uid] = message.gm_msgid
                labels_by_gm[message.gm_msgid] = _normalize_labels(message.labels)

    ignored = set(config.ignore_gm_msgids)
    unknown_active_uids: list[int] = []
    for uid, gm in uid_to_gm.items():
        if gm in state_rows or gm in ignored:
            continue
        target, _ = compute_target(labels_by_gm.get(gm, ()), config)
        if target is not None:
            unknown_active_uids.append(uid)

    metadata_by_gm: dict[str, tuple[str, int, int, tuple[str, ...], tuple[str, ...]]] = {}
    if unknown_active_uids:
        for message in gmail.fetch_metadata(all_mail_wire, sorted(unknown_active_uids), gmail=True):
            gm = message.gm_msgid
            if gm is None:
                continue
            labels = _normalize_labels(message.labels)
            labels_by_gm[gm] = labels
            uid_to_gm[message.uid] = gm
            target, _ = compute_target(labels, config)
            if target is not None:
                metadata_by_gm[gm] = (
                    message.message_id,
                    message.size,
                    message.uid,
                    labels,
                    message.flags,
                )

    # Keep unresolved active messages out of the map so they are retried next run.
    for uid, gm in list(uid_to_gm.items()):
        if gm in state_rows or gm in ignored or gm in metadata_by_gm:
            continue
        target, _ = compute_target(labels_by_gm.get(gm, ()), config)
        if target is not None:
            del uid_to_gm[uid]

    gm_to_uid = {gm: uid for uid, gm in uid_to_gm.items() if gm}
    entries: dict[str, GmailEntry] = {}
    for gm, row in state_rows.items():
        if gm in ignored or gm not in gm_to_uid:
            continue
        labels = labels_by_gm.get(gm, _normalize_labels(row.gmail_labels))
        target, kind = compute_target(labels, config)
        entries[gm] = GmailEntry(
            gm_msgid=gm,
            message_id=row.message_id,
            size=row.size,
            uid=gm_to_uid[gm],
            labels=labels,
            flags=(),
            target_folder=target,
            target_kind=kind,
        )
    for gm, (mid, size, uid, labels, flags) in metadata_by_gm.items():
        if gm in ignored or gm in state_rows:
            continue
        target, kind = compute_target(labels, config)
        if target is None:
            continue
        entries[gm] = GmailEntry(
            gm_msgid=gm,
            message_id=mid,
            size=size,
            uid=uid,
            labels=labels,
            flags=flags,
            target_folder=target,
            target_kind=kind,
        )
    if persist:
        state.replace_folder_messages(GMAIL_SIDE, GMAIL_ALL_FOLDER, uid_to_gm)
        state.commit()
    logger.info("gmail: bootstrap (%d UIDs, %d active entries)", len(uid_to_gm), len(entries))
    return entries, info


def _gmail_incremental(
    config: Config,
    gmail: ImapClient,
    all_mail_wire: str,
    state: State,
    state_rows: dict[str, Any],
    *,
    force_full: bool,
    persist: bool,
    logger: logging.Logger,
) -> tuple[dict[str, GmailEntry], MailboxState]:
    """Incremental Gmail sync: UID list diff + CONDSTORE CHANGEDSINCE labels."""
    info = gmail.select_state(all_mail_wire, readonly=True)
    folder_state = state.get_folder_sync(GMAIL_SIDE, GMAIL_ALL_FOLDER)
    if (
        force_full
        or folder_state is None
        or folder_state.uidvalidity != info.uidvalidity
        or folder_state.highestmodseq is None
        or info.highestmodseq is None
        or info.highestmodseq < folder_state.highestmodseq
    ):
        return _gmail_bootstrap(
            config,
            gmail,
            all_mail_wire,
            state,
            state_rows,
            persist=persist,
            logger=logger,
        )

    old_map = state.get_uid_map(GMAIL_SIDE, GMAIL_ALL_FOLDER)
    current_uids = set(gmail.uid_search_all())
    old_uids = set(old_map)
    removed = old_uids - current_uids
    new = current_uids - old_uids
    uid_to_gm = dict(old_map)
    labels_by_gm: dict[str, tuple[str, ...]] = {}
    added_map: dict[int, str] = {}
    ignored = set(config.ignore_gm_msgids)
    metadata_by_gm: dict[str, tuple[str, int, int, tuple[str, ...], tuple[str, ...]]] = {}

    for uid in removed:
        uid_to_gm.pop(uid, None)
    if persist and removed:
        state.delete_folder_messages(GMAIL_SIDE, GMAIL_ALL_FOLDER, removed)

    if new:
        for message in gmail.fetch_metadata(all_mail_wire, sorted(new), gmail=True):
            gm = message.gm_msgid
            if gm is None:
                continue
            uid_to_gm[message.uid] = gm
            added_map[message.uid] = gm
            labels = _normalize_labels(message.labels)
            labels_by_gm[gm] = labels
            if gm in ignored or gm in state_rows:
                continue
            target, _ = compute_target(labels, config)
            if target is not None:
                metadata_by_gm[gm] = (
                    message.message_id,
                    message.size,
                    message.uid,
                    labels,
                    message.flags,
                )

    since = folder_state.highestmodseq
    if info.highestmodseq > since:
        for message in gmail.fetch_gmail_labels_since(all_mail_wire, since):
            if message.uid not in current_uids or message.gm_msgid is None:
                continue
            gm = message.gm_msgid
            uid_to_gm[message.uid] = gm
            labels = _normalize_labels(message.labels)
            labels_by_gm[gm] = labels
            if gm in ignored or gm in state_rows or gm in metadata_by_gm:
                continue
            target, _ = compute_target(labels, config)
            if target is None:
                continue
            for meta in gmail.fetch_metadata(all_mail_wire, [message.uid], gmail=True):
                if meta.gm_msgid is None or meta.gm_msgid in ignored:
                    continue
                mlabels = _normalize_labels(meta.labels)
                labels_by_gm[meta.gm_msgid] = mlabels
                target2, _ = compute_target(mlabels, config)
                if target2 is None:
                    continue
                metadata_by_gm[meta.gm_msgid] = (
                    meta.message_id,
                    meta.size,
                    meta.uid,
                    mlabels,
                    meta.flags,
                )
                uid_to_gm[meta.uid] = meta.gm_msgid
                added_map[meta.uid] = meta.gm_msgid

    for uid, gm in list(added_map.items()):
        if gm in state_rows or gm in ignored or gm in metadata_by_gm:
            continue
        target, _ = compute_target(labels_by_gm.get(gm, ()), config)
        if target is not None:
            added_map.pop(uid, None)
            uid_to_gm.pop(uid, None)
    if persist:
        if added_map:
            state.add_folder_messages(GMAIL_SIDE, GMAIL_ALL_FOLDER, added_map)
        state.commit()

    gm_to_uid = {gm: uid for uid, gm in uid_to_gm.items() if gm}
    entries: dict[str, GmailEntry] = {}
    for gm, row in state_rows.items():
        if gm in ignored or gm not in gm_to_uid:
            continue
        labels = labels_by_gm.get(gm, _normalize_labels(row.gmail_labels))
        target, kind = compute_target(labels, config)
        entries[gm] = GmailEntry(
            gm_msgid=gm,
            message_id=row.message_id,
            size=row.size,
            uid=gm_to_uid[gm],
            labels=labels,
            flags=(),
            target_folder=target,
            target_kind=kind,
        )
    for gm, (mid, size, uid, labels, flags) in metadata_by_gm.items():
        if gm in ignored or gm in state_rows:
            continue
        target, kind = compute_target(labels, config)
        if target is None:
            continue
        entries[gm] = GmailEntry(
            gm_msgid=gm,
            message_id=mid,
            size=size,
            uid=uid,
            labels=labels,
            flags=flags,
            target_folder=target,
            target_kind=kind,
        )
    logger.info(
        "gmail: incremental (new=%d removed=%d changed=%d)",
        len(new),
        len(removed),
        len(labels_by_gm),
    )
    return entries, info


def gmail_sync(
    config: Config,
    gmail: ImapClient,
    all_mail_wire: str,
    state: State,
    state_rows: dict[str, Any],
    *,
    force_full: bool,
    persist: bool,
    logger: logging.Logger,
) -> tuple[dict[str, GmailEntry], MailboxState]:
    return _gmail_incremental(
        config,
        gmail,
        all_mail_wire,
        state,
        state_rows,
        force_full=force_full,
        persist=persist,
        logger=logger,
    )
