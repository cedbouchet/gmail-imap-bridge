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
from .plan import (
    GmailEntry,
    LocalEntry,
    PlanAction,
    compute_target,
    managed_folders,
    plan_reconcile,
)
from .state import State


class BridgeError(RuntimeError):
    """Raised when the bridge cannot complete a run safely."""


def _folder_wire_map(config: Config, local: ImapClient, logger: logging.Logger) -> dict[str, str]:
    listings = local.list_folders()
    names: dict[str, str] = {}
    for folder in listings:
        if any(attr.lower() == "\\noselect" for attr in folder.attributes):
            continue
        names[folder.name] = folder.wire_name
    result: dict[str, str] = {}
    for name in sorted(managed_folders(config)):
        wire = names.get(name)
        if wire is None:
            raise BridgeError(f"local IMAP folder not found: {name}")
        result[name] = wire
    logger.debug("local folders: %s", ", ".join(sorted(result)))
    return result


def _gmail_special_wires(gmail: ImapClient) -> tuple[str, str]:
    listings = gmail.list_folders()
    all_mail = find_special_folder(listings, "\\All")
    trash = find_special_folder(listings, "\\Trash")
    if all_mail is None:
        raise BridgeError("Gmail special folder \\All not found")
    if trash is None:
        raise BridgeError("Gmail special folder \\Trash not found")
    return all_mail.wire_name, trash.wire_name


def _snapshot_local(
    config: Config, local: ImapClient, folder_wires: dict[str, str]
) -> list[LocalEntry]:
    entries: list[LocalEntry] = []
    for name in sorted(managed_folders(config)):
        wire = folder_wires[name]
        local.select(wire, readonly=True)
        uids = local.uid_search_all()
        for message in local.fetch_metadata(wire, uids, gmail=False):
            entries.append(
                LocalEntry(
                    folder=name,
                    uid=message.uid,
                    message_id=message.message_id,
                    size=message.size,
                    flags=message.flags,
                )
            )
    return entries


def _snapshot_gmail(config: Config, gmail: ImapClient, all_mail_wire: str) -> dict[str, GmailEntry]:
    gmail.select(all_mail_wire, readonly=True)
    uids = gmail.uid_search_all()
    entries: dict[str, GmailEntry] = {}
    for message in gmail.fetch_metadata(all_mail_wire, uids, gmail=True):
        assert message.gm_msgid is not None
        target, kind = compute_target(message.labels, config)
        entry = GmailEntry(
            gm_msgid=message.gm_msgid,
            message_id=message.message_id,
            size=message.size,
            uid=message.uid,
            labels=message.labels,
            flags=message.flags,
            target_folder=target,
            target_kind=kind,
        )
        if message.gm_msgid in entries:
            raise BridgeError(f"duplicate Gmail MSGID in snapshot: {message.gm_msgid}")
        entries[message.gm_msgid] = entry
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
        self.action_budget = config.max_actions_per_run
        self.pull_count = 0
        self.pull_bytes = 0
        self.stats: Counter[str] = Counter()
        self.errors = 0
        self.deferred = 0

    def prepare(self, folder_wires: dict[str, str], all_mail_wire: str) -> None:
        self.folder_wires = folder_wires
        self.all_mail_wire = all_mail_wire

    def _take_action_budget(self, action: PlanAction) -> bool:
        if action.kind not in {"pull", "move_local", "push_labels", "trash_gmail"}:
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
        if action.kind in {"pull", "move_local", "push_labels", "trash_gmail"}:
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
            uid = self.gmail.gmail_find_uid(self.all_mail_wire, action.gm_msgid)
            if uid is None:
                raise ImapError("Gmail message not found before label update")
            actual = self.gmail.gmail_get_labels(self.all_mail_wire, uid)
            desired_label, desired_inbox = _desired_gmail_labels(self.config, action.target_folder)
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
            uid = self.gmail.gmail_find_uid(self.all_mail_wire, action.gm_msgid)
            if uid is not None:
                self.gmail.gmail_trash(self.all_mail_wire, uid)
                remaining = self.gmail.gmail_find_uid(self.all_mail_wire, action.gm_msgid)
                if remaining is not None:
                    raise ImapError("Gmail Trash verification failed: message still in All Mail")
            self.state.delete_message(action.gm_msgid)
            self.logger.info("trashed Gmail message %s (local deletion)", action.gm_msgid)
            return
        raise BridgeError(f"unknown action kind: {action.kind}")


def run_sync(config: Config, *, dry_run: bool, logger: logging.Logger) -> int:
    gmail = ImapClient("gmail", config.gmail, logger)
    local = ImapClient("local", config.local, logger)
    state = State(config.state_path, readonly=dry_run)
    run_id: int | None = None
    status = "error"
    summary: dict[str, Any] = {}
    exit_code = 1
    try:
        with gmail, local:
            all_mail_wire, _trash_wire = _gmail_special_wires(gmail)
            folder_wires = _folder_wire_map(config, local, logger)
            local_entries = _snapshot_local(config, local, folder_wires)
            gmail_entries = _snapshot_gmail(config, gmail, all_mail_wire)
            logger.info("snapshot: gmail=%d local=%d", len(gmail_entries), len(local_entries))
            state_rows = state.get_messages()
            plan = plan_reconcile(config, gmail_entries, local_entries, state_rows)
            logger.info("plan: %s", dict(sorted(plan.counts.items())))
            if not dry_run:
                run_id = state.start_run("sync")
            executor = Executor(config, gmail, local, state, run_id, logger, dry_run=dry_run)
            executor.prepare(folder_wires, all_mail_wire)
            for action in plan.actions:
                executor.apply(action)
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
