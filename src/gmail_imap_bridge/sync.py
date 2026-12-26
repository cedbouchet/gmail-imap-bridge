"""Bridge orchestration: snapshots, planning and IMAP execution."""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any

from .config import Config
from .imap_client import (
    ImapClient,
    ImapError,
    find_special_folder,
)
from .imap_utf7 import FolderListing
from .incremental import (
    gmail_sync,
    local_entries_from_maps,
    scan_local_maps,
    unmatched_sent_entries,
)
from .plan import GmailEntry, PlanAction, managed_folders, plan_reconcile
from .state import State


class BridgeError(RuntimeError):
    """Raised when the bridge cannot complete a run safely."""


def _creatable_local_folders(config: Config) -> set[str]:
    """Local folders the bridge may create: mappings, fallback and trash."""
    return {config.folders.fallback, config.folders.trash} | {
        mapping.local for mapping in config.mappings
    }


def _folder_entries(listings: list[FolderListing]) -> dict[str, str]:
    names: dict[str, str] = {}
    for folder in listings:
        if any(attr.lower() == "\\noselect" for attr in folder.attributes):
            continue
        names[folder.name] = folder.wire_name
    return names


def _prepare_local_folders(
    config: Config,
    local: ImapClient,
    logger: logging.Logger,
    *,
    dry_run: bool,
) -> tuple[dict[str, str], list[str], list[str]]:
    """Map managed local folders to wire names, optionally creating missing ones.

    Only fallback, trash and mapped folders are created; INBOX and Sent are
    expected to exist. Returns (folder_wires, created, planned_creations).
    """
    names = _folder_entries(local.list_folders())
    managed = managed_folders(config)
    missing = sorted(managed - set(names))
    created: list[str] = []
    planned: list[str] = []
    if missing and config.create_missing_folders:
        creatable = _creatable_local_folders(config)
        for name in sorted(set(missing) & creatable):
            if dry_run:
                logger.info("dry-run: would create local folder %s", name)
                planned.append(name)
                continue
            local.create_mailbox(name)
            logger.info("created local folder %s", name)
            created.append(name)
        if created:
            names = _folder_entries(local.list_folders())
            missing = sorted(managed - set(names))
    allowed_missing = set(planned)
    unresolved = [name for name in missing if name not in allowed_missing]
    if unresolved:
        raise BridgeError(f"local IMAP folder not found: {unresolved[0]}")
    result = {name: names[name] for name in sorted(managed) if name in names}
    logger.debug("local folders: %s", ", ".join(sorted(result)))
    return result, created, planned


def _gmail_special_wires(gmail: ImapClient) -> tuple[str, str, set[str]]:
    listings = gmail.list_folders()
    all_mail = find_special_folder(listings, "\\All")
    trash = find_special_folder(listings, "\\Trash")
    if all_mail is None:
        raise BridgeError("Gmail special folder \\All not found")
    if trash is None:
        raise BridgeError("Gmail special folder \\Trash not found")
    return all_mail.wire_name, trash.wire_name, {folder.name for folder in listings}


def _gmail_sent_wire(gmail: ImapClient) -> str:
    sent = find_special_folder(gmail.list_folders(), "\\Sent")
    if sent is None:
        raise BridgeError("Gmail special folder \\Sent not found")
    return sent.wire_name


def _tracked_trash_entries(
    config: Config,
    gmail: ImapClient,
    trash_wire: str,
    gmail_entries: dict[str, GmailEntry],
    state_rows: dict[str, Any],
    logger: logging.Logger,
) -> dict[str, GmailEntry]:
    """Find tracked messages that left All Mail for Gmail Trash."""
    missing = [gm for gm in state_rows if gm not in gmail_entries]
    if not missing:
        return {}
    info = gmail.select_state(trash_wire, readonly=True)
    if info.exists == 0:
        return {}
    uid_by_gm: dict[str, int] = {}
    if gmail.uid_search_all():
        for message in gmail.fetch_gmail_labels_since(trash_wire, 0):
            if message.gm_msgid is not None:
                uid_by_gm[message.gm_msgid] = message.uid
    entries: dict[str, GmailEntry] = {}
    for gm in missing:
        uid = uid_by_gm.get(gm)
        if uid is None:
            continue
        row = state_rows[gm]
        entries[gm] = GmailEntry(
            gm_msgid=gm,
            message_id=row.message_id,
            size=row.size,
            uid=uid,
            labels=tuple(sorted(row.gmail_labels)),
            flags=(),
            target_folder=config.folders.trash,
            target_kind="trash",
        )
    if entries:
        logger.debug("gmail trash: %d tracked message(s)", len(entries))
    return entries


def _desired_gmail_labels(config: Config, local_folder: str) -> tuple[str | None, bool]:
    if local_folder == config.folders.inbox:
        return None, True
    if local_folder == config.folders.fallback:
        return None, False
    for mapping in config.mappings:
        if mapping.local == local_folder:
            return mapping.gmail, False
    raise BridgeError(f"local folder cannot be pushed to Gmail: {local_folder}")


def _verify_pushed_labels(
    actual: set[str], desired_label: str | None, desired_inbox: bool, config: Config
) -> bool:
    managed = {mapping.gmail for mapping in config.mappings}
    present = {label for label in actual if label in managed}
    expected = {desired_label} if desired_label else set()
    if present != expected:
        return False
    return ("\\Inbox" in actual) == desired_inbox


def _action_detail(action: PlanAction, **extra: Any) -> dict[str, Any]:
    detail: dict[str, Any] = {
        "kind": action.kind,
        "message_id": action.message_id,
        "size": action.size,
        "source_folder": action.source_folder,
        "target_folder": action.target_folder,
        "note": action.note,
    }
    detail.update(extra)
    return detail


class Executor:
    def __init__(
        self,
        config: Config,
        gmail: ImapClient,
        local: ImapClient,
        state: State,
        run_id: int | None,
        logger: logging.Logger,
        *,
        dry_run: bool,
    ) -> None:
        self.config = config
        self.gmail = gmail
        self.local = local
        self.state = state
        self.run_id = run_id
        self.logger = logger
        self.dry_run = dry_run
        self.folder_wires: dict[str, str] = {}
        self.all_mail_wire = ""
        self.trash_wire = ""
        self.sent_wire: str | None = None
        self.gmail_labels: set[str] | None = None
        self.action_budget = config.max_actions_per_run
        self.pull_count = 0
        self.pull_bytes = 0
        self.stats: Counter[str] = Counter()
        self.errors = 0
        self.deferred = 0

    def prepare(
        self,
        folder_wires: dict[str, str],
        all_mail_wire: str,
        trash_wire: str,
        gmail_labels: set[str] | None = None,
        sent_wire: str | None = None,
    ) -> None:
        self.folder_wires = folder_wires
        self.all_mail_wire = all_mail_wire
        self.trash_wire = trash_wire
        self.sent_wire = sent_wire
        self.gmail_labels = gmail_labels

    def _take_action_budget(self, action: PlanAction) -> bool:
        if action.kind not in {
            "pull",
            "move_local",
            "push_labels",
            "trash_gmail",
            "upload_sent",
        }:
            return True
        if self.action_budget <= 0:
            return False
        if action.kind == "pull":
            if self.pull_count >= self.config.max_pull_per_run:
                return False
            if self.pull_bytes + action.size > self.config.max_pull_bytes_per_run:
                return False
        return True

    def _consume_action_budget(self, action: PlanAction) -> None:
        if action.kind in {"pull", "move_local", "push_labels", "trash_gmail", "upload_sent"}:
            self.action_budget -= 1
        if action.kind == "pull":
            self.pull_count += 1
            self.pull_bytes += action.size

    def apply(self, action: PlanAction) -> None:
        if action.kind == "warn":
            self.logger.warning(
                "plan warning: %s%s",
                action.note,
                f" ({action.gm_msgid})" if action.gm_msgid else "",
            )
            self.stats["warn"] += 1
            return
        if self.dry_run:
            self._log_planned(action)
            return
        if not self._take_action_budget(action):
            self.deferred += 1
            self.logger.warning("deferred (run limit): %s %s", action.kind, action.gm_msgid or "-")
            return
        try:
            self._execute(action)
            self._consume_action_budget(action)
            self.stats[action.kind] += 1
            if action.kind not in {"adopt", "drop_state"}:
                self.state.add_audit(
                    self.run_id,
                    action.gm_msgid,
                    action.kind,
                    _action_detail(action),
                )
                self.state.commit()
        except (ImapError, BridgeError, OSError) as exc:
            self.errors += 1
            self.logger.error("%s failed for %s: %s", action.kind, action.gm_msgid or "-", exc)

    def _log_planned(self, action: PlanAction) -> None:
        log = self.logger.debug if action.kind in {"adopt", "drop_state"} else self.logger.info
        log(
            "dry-run: %s gm=%s local=%s -> %s%s",
            action.kind,
            action.gm_msgid or "-",
            action.source_folder or action.target_folder or "-",
            action.target_folder or "-",
            f" ({action.note})" if action.note else "",
        )
        self.stats[f"planned_{action.kind}"] += 1

    def _upsert(
        self, action: PlanAction, local_folder: str, gmail_target: str, labels: tuple[str, ...]
    ) -> None:
        if action.gm_msgid is None:
            return
        self.state.upsert_message(
            gm_msgid=action.gm_msgid,
            message_id=action.message_id,
            size=action.size,
            local_folder=local_folder,
            gmail_target=gmail_target,
            gmail_labels=labels,
        )

    def _execute(self, action: PlanAction) -> None:
        if action.kind == "adopt":
            target = action.target_folder
            if target is None:
                raise BridgeError("adopt action without target folder")
            self._upsert(action, target, target, action.gmail_labels)
            self.logger.debug("adopted existing local message %s in %s", action.gm_msgid, target)
            return
        if action.kind == "refresh":
            if action.source_folder is None or action.target_folder is None:
                raise BridgeError("incomplete refresh action")
            self._upsert(
                action,
                action.source_folder,
                action.target_folder,
                action.gmail_labels,
            )
            return
        if action.kind == "drop_state":
            if action.gm_msgid:
                self.state.delete_message(action.gm_msgid)
            return
        if action.kind == "pull":
            if action.gmail_uid is None or action.target_folder is None or action.gm_msgid is None:
                raise BridgeError("incomplete pull action")
            body = self.gmail.fetch_body(self.all_mail_wire, action.gmail_uid)
            self.local.append(self.folder_wires[action.target_folder], body)
            self._upsert(action, action.target_folder, action.target_folder, action.gmail_labels)
            self.logger.info(
                "pulled %s (%d bytes) -> %s",
                action.gm_msgid,
                len(body),
                action.target_folder,
            )
            return
        if action.kind == "move_local":
            if (
                action.local_uid is None
                or action.source_folder is None
                or action.target_folder is None
            ):
                raise BridgeError("incomplete move_local action")
            self.local.move(
                self.folder_wires[action.source_folder],
                action.local_uid,
                self.folder_wires[action.target_folder],
            )
            self._upsert(action, action.target_folder, action.target_folder, action.gmail_labels)
            self.logger.info(
                "moved local %s: %s -> %s",
                action.gm_msgid,
                action.source_folder,
                action.target_folder,
            )
            return
        if action.kind == "push_labels":
            if action.gm_msgid is None or action.target_folder is None:
                raise BridgeError("incomplete push_labels action")
            desired_label, desired_inbox = _desired_gmail_labels(self.config, action.target_folder)
            if (
                desired_label is not None
                and self.gmail_labels is not None
                and desired_label not in self.gmail_labels
            ):
                raise BridgeError(
                    f"Gmail label not found: {desired_label!r}; create it in Gmail first"
                )
            uid = self.gmail.gmail_find_uid(self.all_mail_wire, action.gm_msgid)
            if uid is None and self.trash_wire:
                trash_uid = self.gmail.gmail_find_uid(self.trash_wire, action.gm_msgid)
                if trash_uid is not None:
                    self.gmail.gmail_untrash(self.trash_wire, trash_uid)
                    uid = self.gmail.gmail_find_uid(self.all_mail_wire, action.gm_msgid)
            if uid is None:
                raise ImapError("Gmail message not found before label update")
            actual = self.gmail.gmail_get_labels(self.all_mail_wire, uid)
            managed = {mapping.gmail for mapping in self.config.mappings}
            add: set[str] = set()
            remove: set[str] = set()
            if desired_label and desired_label not in actual:
                add.add(desired_label)
            if desired_inbox and "\\Inbox" not in actual:
                add.add("\\Inbox")
            if not desired_inbox and "\\Inbox" in actual:
                remove.add("\\Inbox")
            for label in managed:
                if label in actual and label != desired_label:
                    remove.add(label)
            if add or remove:
                self.gmail.gmail_store_labels(self.all_mail_wire, uid, add=add, remove=remove)
            verified = self.gmail.gmail_get_labels(self.all_mail_wire, uid)
            if not _verify_pushed_labels(verified, desired_label, desired_inbox, self.config):
                raise ImapError("Gmail label verification failed after STORE")
            self._upsert(
                action,
                action.target_folder,
                action.target_folder,
                tuple(sorted(verified)),
            )
            self.logger.info(
                "pushed local folder %s -> Gmail %s",
                action.target_folder,
                action.gm_msgid,
            )
            return
        if action.kind == "trash_gmail":
            if action.gm_msgid is None:
                raise BridgeError("incomplete trash_gmail action")
            local_move = action.target_folder == self.config.folders.trash
            uid = self.gmail.gmail_find_uid(self.all_mail_wire, action.gm_msgid)
            if uid is not None:
                self.gmail.gmail_trash(self.all_mail_wire, uid)
                remaining = self.gmail.gmail_find_uid(self.all_mail_wire, action.gm_msgid)
                if remaining is not None:
                    raise ImapError("Gmail Trash verification failed: message still in All Mail")
            if local_move:
                self._upsert(
                    action,
                    self.config.folders.trash,
                    self.config.folders.trash,
                    action.gmail_labels,
                )
                self.logger.info("trashed Gmail message %s (local move to Trash)", action.gm_msgid)
            else:
                self.state.delete_message(action.gm_msgid)
                self.logger.info("trashed Gmail message %s (local deletion)", action.gm_msgid)
            return
        if action.kind == "upload_sent":
            if (
                action.local_uid is None
                or action.source_folder is None
                or action.target_folder is None
            ):
                raise BridgeError("incomplete upload_sent action")
            if self.sent_wire is None:
                self.sent_wire = _gmail_sent_wire(self.gmail)
            body = self.local.fetch_body(self.folder_wires[action.source_folder], action.local_uid)
            uid = self.gmail.append(self.sent_wire, body, ("\\Seen",))
            message = None
            if uid is not None:
                found = self.gmail.fetch_metadata(self.sent_wire, [uid], gmail=True)
                if found:
                    message = found[0]
            if message is None or message.gm_msgid is None:
                all_uid = self.gmail.gmail_find_uid_by_message_id(
                    self.all_mail_wire, action.message_id
                )
                if all_uid is None:
                    raise ImapError("uploaded Sent message not found in Gmail")
                found = self.gmail.fetch_metadata(self.all_mail_wire, [all_uid], gmail=True)
                if not found or found[0].gm_msgid is None:
                    raise ImapError("uploaded Sent message has no X-GM-MSGID")
                message = found[0]
            labels = message.labels or ("\\Sent",)
            self.state.upsert_message(
                gm_msgid=message.gm_msgid,
                message_id=action.message_id,
                size=action.size,
                local_folder=self.config.folders.sent,
                gmail_target=self.config.folders.sent,
                gmail_labels=labels,
            )
            self.state.add_folder_messages(
                "local",
                self.config.folders.sent,
                {action.local_uid: message.gm_msgid},
            )
            self.logger.info(
                "uploaded local Sent message %s (%d bytes) -> Gmail %s",
                action.message_id,
                len(body),
                message.gm_msgid,
            )
            return
        raise BridgeError(f"unknown action kind: {action.kind}")


def run_sync(config: Config, *, dry_run: bool, logger: logging.Logger, full: bool = False) -> int:
    gmail = ImapClient("gmail", config.gmail, logger)
    local = ImapClient("local", config.local, logger)
    state = State(config.state_path, readonly=dry_run)
    run_id: int | None = None
    status = "error"
    summary: dict[str, Any] = {}
    exit_code = 1
    try:
        with gmail, local:
            all_mail_wire, trash_wire, gmail_labels = _gmail_special_wires(gmail)
            missing_gmail_labels = sorted(
                {mapping.gmail for mapping in config.mappings} - gmail_labels
            )
            for label in missing_gmail_labels:
                logger.warning(
                    "Gmail label not found: %s (create it in Gmail; pushes to it will fail)",
                    label,
                )
            folder_wires, created_folders, planned_folder_creations = _prepare_local_folders(
                config,
                local,
                logger,
                dry_run=dry_run,
            )
            state_rows = state.get_messages()
            local_maps = scan_local_maps(
                config,
                local,
                folder_wires,
                state,
                state_rows,
                persist=not dry_run,
                logger=logger,
            )
            local_entries = local_entries_from_maps(local_maps, state_rows)
            if config.sent_upload:
                local_entries.extend(
                    unmatched_sent_entries(
                        config,
                        local,
                        folder_wires,
                        local_maps,
                        state_rows,
                        logger,
                    )
                )
            gmail_entries, gmail_info = gmail_sync(
                config,
                gmail,
                all_mail_wire,
                state,
                state_rows,
                force_full=full,
                persist=not dry_run,
                logger=logger,
            )
            gmail_entries.update(
                _tracked_trash_entries(
                    config,
                    gmail,
                    trash_wire,
                    gmail_entries,
                    state_rows,
                    logger,
                )
            )
            logger.info("snapshot: gmail=%d local=%d", len(gmail_entries), len(local_entries))
            plan = plan_reconcile(config, gmail_entries, local_entries, state_rows)
            logger.info("plan: %s", dict(sorted(plan.counts.items())))
            if not dry_run:
                run_id = state.start_run("sync-full" if full else "sync")
            executor = Executor(config, gmail, local, state, run_id, logger, dry_run=dry_run)
            sent_wire = _gmail_sent_wire(gmail) if config.sent_upload else None
            executor.prepare(
                folder_wires,
                all_mail_wire,
                trash_wire,
                gmail_labels,
                sent_wire=sent_wire,
            )
            for action in plan.actions:
                executor.apply(action)
            state.commit()
            if not dry_run:
                if executor.errors or executor.deferred:
                    state.delete_folder_sync("gmail", "All Mail")
                else:
                    state.set_folder_sync(
                        "gmail",
                        "All Mail",
                        uidvalidity=gmail_info.uidvalidity,
                        uidnext=gmail_info.uidnext,
                        highestmodseq=gmail_info.highestmodseq,
                    )
                state.commit()
            if executor.errors:
                status = "error"
                exit_code = 1
            elif executor.deferred:
                status = "partial"
                exit_code = 0
            else:
                status = "ok"
                exit_code = 0
            summary = {
                "planned": dict(sorted(plan.counts.items())),
                "applied": dict(sorted(executor.stats.items())),
                "errors": executor.errors,
                "deferred": executor.deferred,
                "pull_bytes": executor.pull_bytes,
                "full": full,
                "created_folders": created_folders,
                "planned_create_folders": planned_folder_creations,
                "missing_gmail_labels": missing_gmail_labels,
            }
            logger.info("summary: %s", summary)
            state.finish_run(run_id, status, summary)
    except (ImapError, BridgeError, OSError) as exc:
        logger.error("fatal: %s", exc)
        summary = {"error": str(exc)}
        if not dry_run:
            state.finish_run(run_id, "error", summary)
        exit_code = 1
    finally:
        state.close()
    return exit_code
