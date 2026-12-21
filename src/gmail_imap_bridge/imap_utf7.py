"""IMAP modified UTF-7 codec and small astring/list parsers (RFC 3501)."""

from __future__ import annotations

import base64
from dataclasses import dataclass


def imap_utf7_encode(text: str) -> str:
    """Encode a Unicode string to IMAP modified UTF-7 (mailbox names/labels)."""
    out: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if not pending:
            return
        utf16 = "".join(pending).encode("utf-16-be")
        encoded = base64.b64encode(utf16).decode("ascii").rstrip("=").replace("/", ",")
        out.append("&" + encoded + "-")
        pending.clear()

    for char in text:
        code = ord(char)
        if 0x20 <= code <= 0x7E:
            flush()
            if char == "&":
                out.append("&-")
            else:
                out.append(char)
        else:
            pending.append(char)
    flush()
    return "".join(out)


def imap_utf7_decode(text: str) -> str:
    """Decode an IMAP modified UTF-7 string to Unicode."""
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char != "&":
            out.append(char)
            index += 1
            continue
        end = text.find("-", index + 1)
        if end == -1:
            out.append(text[index:])
            break
        payload = text[index + 1 : end]
        if not payload:
            out.append("&")
        else:
            padded = payload.replace(",", "/") + "=" * (-len(payload) % 4)
            raw = base64.b64decode(padded.encode("ascii"))
            out.append(raw.decode("utf-16-be"))
        index = end + 1
    return "".join(out)


def quote_string(value: str) -> str:
    """Quote an already wire-encoded string for an IMAP command."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def quote_mailbox(unicode_name: str) -> str:
    """Quote a Unicode mailbox/label name for use in IMAP commands."""
    return quote_string(imap_utf7_encode(unicode_name))


def _skip_spaces(text: str, index: int) -> int:
    while index < len(text) and text[index] in " \t":
        index += 1
    return index


def parse_astring(text: str, index: int = 0) -> tuple[str, int]:
    """Parse one IMAP astring (quoted string or atom), returning its wire value."""
    index = _skip_spaces(text, index)
    if index >= len(text):
        raise ValueError("unexpected end of IMAP response")
    if text[index] == '"':
        index += 1
        chars: list[str] = []
        while index < len(text):
            char = text[index]
            if char == "\\":
                if index + 1 >= len(text):
                    raise ValueError("truncated escape in IMAP string")
                chars.append(text[index + 1])
                index += 2
            elif char == '"':
                index += 1
                return "".join(chars), index
            else:
                chars.append(char)
                index += 1
        raise ValueError("unterminated IMAP quoted string")
    if text[index] == "{":
        raise ValueError("IMAP literal astrings are not supported here")
    start = index
    while index < len(text) and text[index] not in " ()":
        index += 1
    if start == index:
        raise ValueError(f"unexpected character in IMAP response: {text[index]!r}")
    return text[start:index], index


def parse_parenthesized_list(text: str, index: int = 0) -> tuple[list[str], int]:
    """Parse a parenthesized list of astrings starting at '('."""
    index = _skip_spaces(text, index)
    if index >= len(text) or text[index] != "(":
        raise ValueError("expected '(' in IMAP response")
    index += 1
    items: list[str] = []
    while True:
        index = _skip_spaces(text, index)
        if index >= len(text):
            raise ValueError("unterminated IMAP list")
        if text[index] == ")":
            return items, index + 1
        value, index = parse_astring(text, index)
        items.append(value)
        index = _skip_spaces(text, index)


def parse_keyed_list(text: str, key: str) -> list[str] | None:
    """Return a parenthesized astring list following *key* in an IMAP response."""
    position = text.find(key)
    if position == -1:
        return None
    index = _skip_spaces(text, position + len(key))
    if index >= len(text) or text[index] != "(":
        return None
    values, _ = parse_parenthesized_list(text, index)
    return values


def parse_x_gm_labels(text: str) -> list[str]:
    """Parse X-GM-LABELS from an IMAP FETCH response into Unicode labels."""
    values = parse_keyed_list(text, "X-GM-LABELS")
    if values is None:
        return []
    return [imap_utf7_decode(value) for value in values]


def parse_flags(text: str) -> list[str]:
    values = parse_keyed_list(text, "FLAGS")
    return values or []


@dataclass(frozen=True)
class FolderListing:
    attributes: tuple[str, ...]
    delimiter: str | None
    wire_name: str
    name: str


def parse_list_line(line: str) -> FolderListing:
    """Parse one IMAP LIST response line (without leading '* LIST ')."""
    attributes, index = parse_parenthesized_list(line, 0)
    index = _skip_spaces(line, index)
    if line[index : index + 3].upper() == "NIL":
        delimiter = None
        index += 3
    else:
        delimiter, index = parse_astring(line, index)
    index = _skip_spaces(line, index)
    wire_name, _ = parse_astring(line, index)
    return FolderListing(
        attributes=tuple(attributes),
        delimiter=delimiter,
        wire_name=wire_name,
        name=imap_utf7_decode(wire_name),
    )
