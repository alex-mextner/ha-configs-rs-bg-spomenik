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


def _legacy_cookie_header(content: str) -> str:
    """Retain the previous plain-header and Netscape cookie-file behavior."""
    if not content:
        return ""
    if "\t" not in content and "=" in content:
        return content.replace("\n", "; ")
    parts = []
    for line in content.splitlines():
        if not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) >= 7:
            parts.append(f"{fields[5]}={fields[6]}")
    return "; ".join(parts)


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
        content = raw.decode("utf-8").strip()
        if not content.startswith("{"):
            return _legacy_cookie_header(content), None
        record = json.loads(content)
    except ValueError:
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
