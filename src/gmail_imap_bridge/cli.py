"""Command line interface for gmail-imap-bridge."""

from __future__ import annotations

import argparse
import fcntl
import logging
import sys
from pathlib import Path
from typing import TextIO

from . import __version__
from .config import ConfigError, load_config
from .state import State
from .sync import run_sync
from .watch import watch


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gmail-imap-bridge",
        description="Reconcile Gmail labels with standard IMAP folders.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", required=True, type=Path, help="TOML configuration file")
    parser.add_argument("-v", "--verbose", action="store_true", help="verbose logging")
    subparsers = parser.add_subparsers(dest="command", required=True)
    sync_parser = subparsers.add_parser("sync", help="reconcile Gmail and local IMAP")
    sync_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show planned actions without changing IMAP or state",
    )
    sync_parser.add_argument(
        "--full",
        action="store_true",
        help="force a full Gmail label/metadata rescan (drift repair)",
    )
    subparsers.add_parser("status", help="show local state database summary")
    watch_parser = subparsers.add_parser(
        "watch", help="watch Gmail INBOX via IMAP IDLE and trigger sync"
    )
    watch_parser.add_argument(
        "--idle-timeout",
        type=float,
        default=540.0,
        help="seconds before renewing IDLE (default: 540)",
    )
    watch_parser.add_argument("--once", action="store_true", help="run one initial sync and exit")
    return parser


def _acquire_lock(state_path: Path) -> TextIO:
    lock_path = Path(str(state_path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = open(lock_path, "a+", encoding="utf-8")  # noqa: SIM115
    try:
        lock_path.chmod(0o600)
    except OSError:
        pass
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise RuntimeError("another bridge run holds the state lock") from exc
    return handle


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logger = logging.getLogger("gmail_imap_bridge")
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    if args.command == "status":
        state = State(config.state_path, readonly=True)
        try:
            rows = state.get_messages()
            print(f"mapped messages: {len(rows)}")
        finally:
            state.close()
        return 0

    if args.command == "watch":
        return watch(
            args.config,
            logger,
            idle_timeout=args.idle_timeout,
            once=args.once,
        )

    lock_handle: TextIO | None = None
    try:
        if not args.dry_run:
            try:
                lock_handle = _acquire_lock(config.state_path)
            except (OSError, RuntimeError) as exc:
                print(f"lock error: {exc}", file=sys.stderr)
                return 1
        return run_sync(config, dry_run=args.dry_run, logger=logger, full=args.full)
    finally:
        if lock_handle is not None:
            lock_handle.close()
