"""SQLite state: message mapping, run journal and audit log."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    gm_msgid TEXT PRIMARY KEY,
    message_id TEXT NOT NULL,
    size INTEGER NOT NULL,
    local_folder TEXT NOT NULL,
    gmail_target TEXT NOT NULL,
    gmail_labels TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER,
    ts TEXT NOT NULL,
    gm_msgid TEXT,
    action TEXT NOT NULL,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS folder_sync (
    side TEXT NOT NULL,
    folder TEXT NOT NULL,
    uidvalidity INTEGER,
    uidnext INTEGER,
    highestmodseq INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (side, folder)
);

CREATE TABLE IF NOT EXISTS folder_messages (
    side TEXT NOT NULL,
    folder TEXT NOT NULL,
    uid INTEGER NOT NULL,
    gm_msgid TEXT NOT NULL,
    PRIMARY KEY (side, folder, uid)
);

CREATE INDEX IF NOT EXISTS idx_folder_messages_gm
    ON folder_messages (side, gm_msgid);
"""


@dataclass(frozen=True)
class MessageState:
    gm_msgid: str
    message_id: str
    size: int
    local_folder: str
    gmail_target: str
    gmail_labels: tuple[str, ...]
    updated_at: str


@dataclass(frozen=True)
class FolderSyncState:
    side: str
    folder: str
    uidvalidity: int | None
    uidnext: int | None
    highestmodseq: int | None
    updated_at: str


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class State:
    def __init__(self, path: Path, *, readonly: bool = False) -> None:
        self.path = path
        self.readonly = readonly
        self.conn: sqlite3.Connection | None = None
        if readonly:
            if path.exists():
                self.conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                self.conn.row_factory = sqlite3.Row
            return
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()
        try:
            path.chmod(0o600)
        except OSError:
            pass

    def _migrate(self) -> None:
        """Add columns missing from state databases created by older versions."""
        if self.conn is None:
            return
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(folder_sync)")}
        if "highestmodseq" not in columns:
            self.conn.execute("ALTER TABLE folder_sync ADD COLUMN highestmodseq INTEGER")

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def get_messages(self) -> dict[str, MessageState]:
        if self.conn is None:
            return {}
        rows = self.conn.execute(
            "SELECT gm_msgid, message_id, size, local_folder, gmail_target, "
            "gmail_labels, updated_at FROM messages"
        ).fetchall()
        result: dict[str, MessageState] = {}
        for row in rows:
            result[row["gm_msgid"]] = MessageState(
                gm_msgid=row["gm_msgid"],
                message_id=row["message_id"],
                size=row["size"],
                local_folder=row["local_folder"],
                gmail_target=row["gmail_target"],
                gmail_labels=tuple(json.loads(row["gmail_labels"])),
                updated_at=row["updated_at"],
            )
        return result

    def upsert_message(
        self,
        gm_msgid: str,
        message_id: str,
        size: int,
        local_folder: str,
        gmail_target: str,
        gmail_labels: tuple[str, ...] | list[str],
    ) -> None:
        if self.conn is None:
            return
        self.conn.execute(
            "INSERT INTO messages "
            "(gm_msgid, message_id, size, local_folder, gmail_target, gmail_labels, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(gm_msgid) DO UPDATE SET "
            "message_id=excluded.message_id, size=excluded.size, "
            "local_folder=excluded.local_folder, gmail_target=excluded.gmail_target, "
            "gmail_labels=excluded.gmail_labels, updated_at=excluded.updated_at",
            (
                gm_msgid,
                message_id,
                size,
                local_folder,
                gmail_target,
                json.dumps(list(gmail_labels), ensure_ascii=False),
                utc_now(),
            ),
        )

    def delete_message(self, gm_msgid: str) -> None:
        if self.conn is None:
            return
        self.conn.execute("DELETE FROM messages WHERE gm_msgid = ?", (gm_msgid,))

    def start_run(self, mode: str) -> int | None:
        if self.conn is None:
            return None
        cursor = self.conn.execute(
            "INSERT INTO runs (started_at, mode, status) VALUES (?, ?, 'running')",
            (utc_now(), mode),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def finish_run(self, run_id: int | None, status: str, summary: dict[str, Any]) -> None:
        if self.conn is None or run_id is None:
            return
        self.conn.execute(
            "UPDATE runs SET finished_at = ?, status = ?, summary = ? WHERE id = ?",
            (utc_now(), status, json.dumps(summary, ensure_ascii=False), run_id),
        )
        self.conn.commit()

    def add_audit(
        self,
        run_id: int | None,
        gm_msgid: str | None,
        action: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        if self.conn is None:
            return
        self.conn.execute(
            "INSERT INTO audit (run_id, ts, gm_msgid, action, detail) VALUES (?, ?, ?, ?, ?)",
            (
                run_id,
                utc_now(),
                gm_msgid,
                action,
                json.dumps(detail or {}, ensure_ascii=False),
            ),
        )

    def commit(self) -> None:
        if self.conn is not None:
            self.conn.commit()

    def get_folder_sync(self, side: str, folder: str) -> FolderSyncState | None:
        if self.conn is None:
            return None
        try:
            row = self.conn.execute(
                "SELECT side, folder, uidvalidity, uidnext, highestmodseq, updated_at "
                "FROM folder_sync WHERE side = ? AND folder = ?",
                (side, folder),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None:
            return None
        return FolderSyncState(
            side=row["side"],
            folder=row["folder"],
            uidvalidity=row["uidvalidity"],
            uidnext=row["uidnext"],
            highestmodseq=row["highestmodseq"],
            updated_at=row["updated_at"],
        )

    def set_folder_sync(
        self,
        side: str,
        folder: str,
        *,
        uidvalidity: int | None,
        uidnext: int | None,
        highestmodseq: int | None,
    ) -> None:
        if self.conn is None:
            return
        self.conn.execute(
            "INSERT INTO folder_sync "
            "(side, folder, uidvalidity, uidnext, highestmodseq, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(side, folder) DO UPDATE SET "
            "uidvalidity=excluded.uidvalidity, uidnext=excluded.uidnext, "
            "highestmodseq=excluded.highestmodseq, updated_at=excluded.updated_at",
            (side, folder, uidvalidity, uidnext, highestmodseq, utc_now()),
        )

    def delete_folder_sync(self, side: str, folder: str | None = None) -> None:
        if self.conn is None:
            return
        if folder is None:
            self.conn.execute("DELETE FROM folder_sync WHERE side = ?", (side,))
        else:
            self.conn.execute(
                "DELETE FROM folder_sync WHERE side = ? AND folder = ?", (side, folder)
            )

    def get_uid_map(self, side: str, folder: str) -> dict[int, str]:
        if self.conn is None:
            return {}
        try:
            rows = self.conn.execute(
                "SELECT uid, gm_msgid FROM folder_messages WHERE side = ? AND folder = ?",
                (side, folder),
            ).fetchall()
        except sqlite3.OperationalError:
            return {}
        return {int(row["uid"]): row["gm_msgid"] for row in rows}

    def get_all_uid_maps(self, side: str) -> dict[str, dict[int, str]]:
        if self.conn is None:
            return {}
        try:
            rows = self.conn.execute(
                "SELECT folder, uid, gm_msgid FROM folder_messages WHERE side = ?",
                (side,),
            ).fetchall()
        except sqlite3.OperationalError:
            return {}
        result: dict[str, dict[int, str]] = {}
        for row in rows:
            result.setdefault(row["folder"], {})[int(row["uid"])] = row["gm_msgid"]
        return result

    def replace_folder_messages(self, side: str, folder: str, mapping: dict[int, str]) -> None:
        if self.conn is None:
            return
        self.conn.execute(
            "DELETE FROM folder_messages WHERE side = ? AND folder = ?", (side, folder)
        )
        self.conn.executemany(
            "INSERT INTO folder_messages (side, folder, uid, gm_msgid) VALUES (?, ?, ?, ?)",
            [(side, folder, uid, gm) for uid, gm in mapping.items()],
        )

    def add_folder_messages(self, side: str, folder: str, mapping: dict[int, str]) -> None:
        if self.conn is None or not mapping:
            return
        self.conn.executemany(
            "INSERT OR REPLACE INTO folder_messages (side, folder, uid, gm_msgid) "
            "VALUES (?, ?, ?, ?)",
            [(side, folder, uid, gm) for uid, gm in mapping.items()],
        )

    def delete_folder_messages(self, side: str, folder: str, uids: set[int]) -> None:
        if self.conn is None or not uids:
            return
        self.conn.executemany(
            "DELETE FROM folder_messages WHERE side = ? AND folder = ? AND uid = ?",
            [(side, folder, uid) for uid in uids],
        )
