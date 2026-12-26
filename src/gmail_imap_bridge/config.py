"""Configuration loading and validation (TOML, stdlib tomllib)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    """Raised when the configuration file is missing or invalid."""


@dataclass(frozen=True)
class ServerConfig:
    host: str
    port: int
    username: str
    password_command: str
    tls: bool = True
    tls_verify: bool = True
    tls_ca_file: Path | None = None
    timeout: int = 60


@dataclass(frozen=True)
class Mapping:
    gmail: str
    local: str


@dataclass(frozen=True)
class Folders:
    inbox: str
    sent: str
    fallback: str
    trash: str


@dataclass(frozen=True)
class Config:
    gmail: ServerConfig
    local: ServerConfig
    folders: Folders
    mappings: tuple[Mapping, ...]
    skip_gmail_labels: tuple[str, ...]
    ignore_gm_msgids: tuple[str, ...]
    state_path: Path
    create_missing_folders: bool = False
    sent_upload: bool = False
    max_pull_per_run: int = 200
    max_pull_bytes_per_run: int = 100 * 1024 * 1024
    max_actions_per_run: int = 500


DEFAULT_SKIP_LABELS = ("\\Draft", "\\Drafts", "\\Junk")


def _require_table(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise ConfigError(f"missing [{key}] table")
    return value


def _str(table: dict[str, Any], key: str, prefix: str, *, allow_empty: bool = False) -> str:
    value = table.get(key)
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ConfigError(f"{prefix}.{key} must be a non-empty string")
    return value


def _int(table: dict[str, Any], key: str, prefix: str, default: int) -> int:
    value = table.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ConfigError(f"{prefix}.{key} must be a non-negative integer")
    return value


def _bool(table: dict[str, Any], key: str, prefix: str, default: bool) -> bool:
    value = table.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{prefix}.{key} must be a boolean")
    return value


def _server_config(table: dict[str, Any], prefix: str, base_dir: Path) -> ServerConfig:
    host = _str(table, "host", prefix)
    username = _str(table, "username", prefix)
    password_command = _str(table, "password_command", prefix)
    port = _int(table, "port", prefix, 993)
    if port <= 0 or port > 65535:
        raise ConfigError(f"{prefix}.port must be between 1 and 65535")
    timeout = _int(table, "timeout", prefix, 60)
    if timeout <= 0:
        raise ConfigError(f"{prefix}.timeout must be positive")
    ca_file: Path | None = None
    raw_ca = table.get("tls_ca_file")
    if raw_ca is not None:
        if not isinstance(raw_ca, str) or not raw_ca.strip():
            raise ConfigError(f"{prefix}.tls_ca_file must be a non-empty string")
        ca_file = Path(raw_ca).expanduser()
        if not ca_file.is_absolute():
            ca_file = (base_dir / ca_file).resolve()
    return ServerConfig(
        host=host,
        port=port,
        username=username,
        password_command=password_command,
        tls=_bool(table, "tls", prefix, True),
        tls_verify=_bool(table, "tls_verify", prefix, True),
        tls_ca_file=ca_file,
        timeout=timeout,
    )


def load_config(path: Path | str) -> Config:
    config_path = Path(path).expanduser().resolve()
    try:
        raw = config_path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read configuration file: {config_path}") from exc
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"invalid TOML configuration: {exc}") from exc

    base_dir = config_path.parent
    gmail = _server_config(_require_table(data, "gmail"), "gmail", base_dir)
    local = _server_config(_require_table(data, "local"), "local", base_dir)

    folders_data = _require_table(data, "folders")
    folders = Folders(
        inbox=_str(folders_data, "inbox", "folders"),
        sent=_str(folders_data, "sent", "folders"),
        fallback=_str(folders_data, "fallback", "folders"),
        trash=_str(folders_data, "trash", "folders"),
    )
    if len({folders.inbox, folders.sent, folders.fallback, folders.trash}) != 4:
        raise ConfigError(
            "folders.inbox, folders.sent, folders.fallback and folders.trash must be distinct"
        )

    raw_mappings = data.get("mapping", [])
    if not isinstance(raw_mappings, list):
        raise ConfigError("[mapping] must be an array of tables ([[mapping]])")
    mappings: list[Mapping] = []
    seen_gmail: set[str] = set()
    seen_local: set[str] = set()
    for index, entry in enumerate(raw_mappings):
        if not isinstance(entry, dict):
            raise ConfigError(f"mapping[{index}] must be a table")
        gmail_label = _str(entry, "gmail", f"mapping[{index}]")
        local_folder = _str(entry, "local", f"mapping[{index}]")
        if gmail_label in seen_gmail:
            raise ConfigError(f"duplicate Gmail label mapping: {gmail_label}")
        if local_folder in seen_local:
            raise ConfigError(f"duplicate local folder mapping: {local_folder}")
        if local_folder in {folders.inbox, folders.sent, folders.fallback, folders.trash}:
            raise ConfigError(
                f"mapping local folder {local_folder!r} conflicts with a special folder"
            )
        seen_gmail.add(gmail_label)
        seen_local.add(local_folder)
        mappings.append(Mapping(gmail=gmail_label, local=local_folder))

    state_raw = data.get("state_path")
    if not isinstance(state_raw, str) or not state_raw.strip():
        raise ConfigError("state_path must be a non-empty string")
    state_path = Path(state_raw).expanduser()
    if not state_path.is_absolute():
        state_path = (base_dir / state_path).resolve()

    skip_raw = data.get("skip_gmail_labels", list(DEFAULT_SKIP_LABELS))
    if not isinstance(skip_raw, list) or not all(isinstance(x, str) for x in skip_raw):
        raise ConfigError("skip_gmail_labels must be an array of strings")

    ignore_raw = data.get("ignore_gm_msgids", [])
    if not isinstance(ignore_raw, list) or not all(
        isinstance(item, str) and item.strip() for item in ignore_raw
    ):
        raise ConfigError("ignore_gm_msgids must be an array of non-empty strings")

    limits = data.get("limits", {})
    if not isinstance(limits, dict):
        raise ConfigError("[limits] must be a table")
    max_pull = _int(limits, "max_pull_per_run", "limits", 200)
    max_pull_bytes = _int(limits, "max_pull_bytes_per_run", "limits", 100 * 1024 * 1024)
    max_actions = _int(limits, "max_actions_per_run", "limits", 500)
    for name, value in (
        ("max_pull_per_run", max_pull),
        ("max_pull_bytes_per_run", max_pull_bytes),
        ("max_actions_per_run", max_actions),
    ):
        if value <= 0:
            raise ConfigError(f"limits.{name} must be positive")

    create_missing = _bool(data, "create_missing_folders", "config", False)
    sent_upload = _bool(data, "sent_upload", "config", False)

    return Config(
        gmail=gmail,
        local=local,
        folders=folders,
        mappings=tuple(mappings),
        skip_gmail_labels=tuple(skip_raw),
        ignore_gm_msgids=tuple(ignore_raw),
        state_path=state_path,
        create_missing_folders=create_missing,
        sent_upload=sent_upload,
        max_pull_per_run=max_pull,
        max_pull_bytes_per_run=max_pull_bytes,
        max_actions_per_run=max_actions,
    )
