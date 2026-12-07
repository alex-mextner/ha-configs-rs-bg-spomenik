"""
Private atomic credential storage used by the integration and portable client.

Only the login action writes this store. Passwords never appear in its public
status or representations, and a network failure cannot remove saved credentials.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

MAX_CREDENTIAL_BYTES = 16 * 1024


@dataclass(frozen=True, slots=True)
class Credentials:
    """A saved login pair with a password-safe representation."""

    username: str
    password: str = field(repr=False)
    saved_at: str = ""


class CredentialStore:
    """An integration-owned file; it does not modify Home Assistant registries."""

    def __init__(self, path: str | Path) -> None:
        """Bind the store to its private credentials file."""
        self.path = Path(path)

    def load(self) -> Credentials | None:
        """Read a validated pair, or return None when none was saved."""
        try:
            with self.path.open("rb") as source:
                payload = source.read(MAX_CREDENTIAL_BYTES + 1)
            if len(payload) > MAX_CREDENTIAL_BYTES:
                message = "Saved credentials exceed the storage limit."
                raise ValueError(message)
            value = json.loads(payload.decode("utf-8"))
        except FileNotFoundError:
            return None
        except (UnicodeError, json.JSONDecodeError):
            message = "Saved credentials could not be read; enter them again."
            raise ValueError(message) from None
        if (
            not isinstance(value, dict)
            or value.get("version") != 1
            or not isinstance(value.get("username"), str)
            or not isinstance(value.get("password"), str)
            or not value["username"]
            or not value["password"]
        ):
            message = "Saved credentials are invalid; enter them again."
            raise ValueError(message)
        return Credentials(
            value["username"], value["password"], str(value.get("saved_at") or "")
        )

    def resolve(
        self, username: str, password: str, fallback: dict[str, str] | None = None
    ) -> Credentials:
        """Save explicit credentials before login, or reuse the saved pair."""
        username = username.strip()
        try:
            saved = self.load()
        except ValueError:
            if not username or not password:
                raise
            saved = None
        if saved and username and username != saved.username and not password:
            message = "Enter a password when changing the username."
            raise ValueError(message)
        fallback = fallback or {}
        if (
            not saved
            and username
            and username != fallback.get("RUTRACKER_USERNAME", "")
            and not password
        ):
            message = "Enter a password when changing the username."
            raise ValueError(message)
        effective_username = username or (
            saved.username if saved else fallback.get("RUTRACKER_USERNAME", "")
        )
        effective_password = password or (
            saved.password if saved else fallback.get("RUTRACKER_PASSWORD", "")
        )
        if not effective_username or not effective_password:
            message = "Enter the RuTracker.org username and password."
            raise ValueError(message)
        if (
            saved
            and saved.username == effective_username
            and saved.password == effective_password
        ):
            return saved
        credentials = Credentials(
            effective_username, effective_password, datetime.now(UTC).isoformat()
        )
        self._save(credentials)
        return credentials

    def _save(self, credentials: Credentials) -> None:
        payload = (
            json.dumps(
                {
                    "version": 1,
                    "username": credentials.username,
                    "password": credentials.password,
                    "saved_at": credentials.saved_at,
                }
            )
            + "\n"
        ).encode("utf-8")
        if len(payload) > MAX_CREDENTIAL_BYTES:
            message = "Saved credentials exceed the storage limit."
            raise ValueError(message)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(
            prefix=f".{self.path.name}.", dir=self.path.parent
        )
        temporary_path = Path(temporary)
        try:
            with os.fdopen(fd, "wb") as destination:
                os.fchmod(destination.fileno(), 0o600)
                destination.write(payload)
                destination.flush()
                os.fsync(destination.fileno())
            temporary_path.replace(self.path)
            directory_fd = os.open(
                self.path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            )
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary_path.unlink(missing_ok=True)

    def status(self) -> dict[str, str | bool | None]:
        """Describe saved credentials without returning the password."""
        saved = self.load()
        return {
            "password_saved": bool(saved),
            "password_saved_at": saved.saved_at if saved else None,
            "username": saved.username if saved else "",
        }

    def forget(self) -> None:
        """Remove this password only after an explicit forget action."""
        self.path.unlink(missing_ok=True)
