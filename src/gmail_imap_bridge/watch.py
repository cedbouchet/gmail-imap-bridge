"""Optional IMAP IDLE watcher: triggers incremental sync on Gmail INBOX events."""

from __future__ import annotations

import logging
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from .config import Config, ConfigError, load_config
from .imap_client import ImapClient, ImapError


def _idle_once(
    client: ImapClient,
    folder: str,
    timeout_seconds: float,
    stop_event: threading.Event,
) -> bool:
    """Enter IDLE on folder; return True when a mailbox change arrived."""
    conn = client.conn
    if conn is None:
        raise ImapError("gmail-watch: not connected")
    client.select(folder, readonly=True)
    tag = conn._new_tag()
    conn.send(tag + b" IDLE\r\n")
    line = conn.readline()
    if not line.startswith(b"+"):
        raise ImapError("gmail-watch: IDLE was not accepted")

    changed = False
    deadline = time.monotonic() + timeout_seconds
    conn.sock.settimeout(1.0)
    try:
        while not stop_event.is_set() and time.monotonic() < deadline:
            try:
                line = conn.readline()
            except TimeoutError:
                continue
            if not line:
                raise ImapError("gmail-watch: connection closed during IDLE")
            if re.match(rb"\*\s+\d+\s+EXISTS", line):
                changed = True
                break

        conn.send(b"DONE\r\n")
        done_deadline = time.monotonic() + 30.0
        while time.monotonic() < done_deadline:
            try:
                line = conn.readline()
            except TimeoutError:
                continue
            if not line:
                raise ImapError("gmail-watch: connection closed after IDLE")
            if re.match(rb"\*\s+\d+\s+EXISTS", line):
                changed = True
            if line.startswith(tag):
                break
        else:
            raise ImapError("gmail-watch: DONE was not acknowledged")
    finally:
        try:
            conn.sock.settimeout(client.config.timeout)
        except OSError:
            pass
    return changed


def _run_sync_subprocess(config_path: Path, logger: logging.Logger) -> None:
    logger.info("gmail-watch: triggering incremental sync")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "gmail_imap_bridge",
            "--config",
            str(config_path),
            "sync",
        ],
        check=False,
    )
    if result.returncode != 0:
        logger.warning("gmail-watch: sync finished with exit code %d", result.returncode)


def watch(
    config_path: Path,
    logger: logging.Logger,
    *,
    idle_timeout: float = 540.0,
    once: bool = False,
) -> int:
    """Watch Gmail INBOX with IDLE and trigger incremental syncs."""
    try:
        config: Config = load_config(config_path)
    except ConfigError as exc:
        logger.error("gmail-watch: configuration error: %s", exc)
        return 2

    stop_event = threading.Event()

    def stop_handler(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, stop_handler)
    signal.signal(signal.SIGINT, stop_handler)

    _run_sync_subprocess(config_path, logger)
    if once:
        return 0

    while not stop_event.is_set():
        try:
            with ImapClient("gmail-watch", config.gmail, logger) as gmail:
                logger.info("gmail-watch: watching INBOX via IDLE")
                while not stop_event.is_set():
                    changed = _idle_once(gmail, "INBOX", idle_timeout, stop_event)
                    if changed:
                        _run_sync_subprocess(config_path, logger)
        except (ImapError, OSError) as exc:
            if stop_event.is_set():
                break
            logger.warning("gmail-watch: connection error: %s; retrying", exc)
            stop_event.wait(15.0)
    logger.info("gmail-watch: stopped")
    return 0
