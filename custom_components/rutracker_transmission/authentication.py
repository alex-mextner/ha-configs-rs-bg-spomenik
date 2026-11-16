"""Keep a RuTracker cookie header and its authenticated User-Agent together."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from .const import DEFAULT_COOKIES_FILE

MAX_SESSION_BYTES = 128 * 1024
_COOKIE_NAME_PATTERN = r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+"
_COOKIE_VALUE_PATTERN = r"[\x20-\x3a\x3c-\x7e]*"
_COOKIE_PAIR_PATTERN = rf"{_COOKIE_NAME_PATTERN}={_COOKIE_VALUE_PATTERN}"
_NETSCAPE_FIELD_COUNT = 7


class SessionReadError(RuntimeError):
    """The stored session cannot safely supply an authenticated request."""


def valid_user_agent(value: object) -> bool:
    """Accept a bounded nonempty HTTP header value without controls or edge space."""
    return (
        isinstance(value, str)
        and value == value.strip()
        and re.fullmatch(r"[\x20-\x7e]{1,1024}", value) is not None
    )


def valid_cookie_header(value: Any) -> bool:
    """Reject malformed new-session cookies before touching the existing record."""
    return (
        isinstance(value, str)
        and "=" in value
        and value == value.strip()
        and re.fullmatch(r"[\x20-\x7e]{1,32768}", value) is not None
    )


def _legacy_header_pairs(header: str) -> bool:
    """Recognize printable cookie pairs without treating JSON as a header."""
    body = header.rstrip("; ")
    return bool(body) and all(
        re.fullmatch(_COOKIE_PAIR_PATTERN, piece.strip(" ")) is not None
        for piece in body.split(";")
    )


def _netscape_cookie_pair(line: str) -> str:
    """Read one supported tabular cookie row without accepting header controls."""
    fields = line.split("\t")
    if not (
        len(fields) == _NETSCAPE_FIELD_COUNT
        and fields[0]
        and fields[1] in {"TRUE", "FALSE"}
        and fields[2].startswith("/")
        and fields[3] in {"TRUE", "FALSE"}
        and (fields[4] == "" or re.fullmatch(r"-?[0-9]+", fields[4]) is not None)
        and re.fullmatch(_COOKIE_NAME_PATTERN, fields[5]) is not None
        and re.fullmatch(_COOKIE_VALUE_PATTERN, fields[6]) is not None
    ):
        message = "stored_tracker_session_invalid"
        raise SessionReadError(message)
    return f"{fields[5]}={fields[6]}"


def _legacy_cookie_header(content: str) -> str:
    """Read only supported legacy header and Netscape cookie-file formats."""
    if not content.strip():
        return ""
    header = content.strip().replace("\n", "; ").strip()
    if _legacy_header_pairs(header):
        return header
    if "\t" in content or content.lstrip().startswith("#"):
        return "; ".join(
            _netscape_cookie_pair(line)
            for line in content.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
    message = "stored_tracker_session_invalid"
    raise SessionReadError(message)


def read_auth_session(path: str) -> tuple[str, str | None]:
    """Read one complete atomic record, or a legacy cookie-only file."""
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(MAX_SESSION_BYTES + 1)
    except FileNotFoundError:
        return "", None
    except OSError:
        message = "stored_tracker_session_unreadable"
        raise SessionReadError(message) from None
    if len(raw) > MAX_SESSION_BYTES:
        message = "stored_tracker_session_too_large"
        raise SessionReadError(message)
    try:
        content = (
            raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
        )
        record_content = content.strip()
        if not record_content.startswith("{"):
            return _legacy_cookie_header(content), None
        record = json.loads(record_content)
    except (ValueError, RecursionError):
        message = "stored_tracker_session_invalid"
        raise SessionReadError(message) from None
    if (
        not isinstance(record, dict)
        or type(record.get("version")) is not int
        or record["version"] != 1
        or not valid_cookie_header(record.get("cookie_header"))
        or not valid_user_agent(record.get("user_agent"))
    ):
        message = "stored_tracker_session_invalid"
        raise SessionReadError(message)
    return record["cookie_header"], record["user_agent"]


async def async_read_request_session(
    hass: Any, cfg: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """Snapshot the pair once; the saved UA wins without mutating user preferences."""
    path = cfg.get("cookies_file", DEFAULT_COOKIES_FILE)
    cookie_header, user_agent = await hass.async_add_executor_job(
        read_auth_session, path
    )
    request_cfg = dict(cfg)
    if user_agent is not None:
        request_cfg["user_agent"] = user_agent
    return request_cfg, cookie_header


def write_auth_session(path: str, cookie_header: str, user_agent: str) -> bool:
    """Commit the pair once; return whether directory durability was confirmed."""
    if not valid_cookie_header(cookie_header) or not valid_user_agent(user_agent):
        message = "authenticated_tracker_session_incomplete"
        raise ValueError(message)
    content = (
        json.dumps(
            {"version": 1, "cookie_header": cookie_header, "user_agent": user_agent},
            ensure_ascii=True,
            sort_keys=True,
        )
        + "\n"
    )
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix="." + target.name + ".", dir=target.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    # The replacement is committed. Never restore a record another login may own.
    try:
        parent = os.open(target.parent, os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    except OSError:
        return False
    return True
