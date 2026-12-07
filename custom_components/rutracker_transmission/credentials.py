"""Private atomic credential storage used by the integration and portable client.

Only the login action writes this store. Passwords never appear in its public
status or representations, and a network failure cannot remove saved credentials.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import tempfile


@dataclass(frozen=True, slots=True)
class Credentials:
    username: str
    password: str = field(repr=False)
    saved_at: str = ""


class CredentialStore:
    """An integration-owned file; it does not modify Home Assistant registries."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self) -> Credentials | None:
        try:
            with self.path.open(encoding="utf-8") as source:
                value = json.loads(source.read(16385))
        except FileNotFoundError:
            return None
        except (UnicodeError, json.JSONDecodeError):
            raise ValueError("Saved credentials could not be read; enter them again.") from None
        if (
            not isinstance(value, dict)
            or value.get("version") != 1
            or not isinstance(value.get("username"), str)
            or not isinstance(value.get("password"), str)
            or not value["username"]
            or not value["password"]
        ):
            raise ValueError("Saved credentials are invalid; enter them again.")
        return Credentials(value["username"], value["password"], str(value.get("saved_at") or ""))

    def resolve(self, username: str, password: str, fallback: dict[str, str] | None = None) -> Credentials:
        """Save explicit credentials before login, or reuse the saved pair."""
        username = username.strip()
        try:
            saved = self.load()
        except ValueError:
            if not username or not password:
                raise
            saved = None
        if saved and username and username != saved.username and not password:
            raise ValueError("Enter a password when changing the username.")
        fallback = fallback or {}
        if not saved and username and username != fallback.get("RUTRACKER_USERNAME", "") and not password:
            raise ValueError("Enter a password when changing the username.")
        effective_username = username or (saved.username if saved else fallback.get("RUTRACKER_USERNAME", ""))
        effective_password = password or (saved.password if saved else fallback.get("RUTRACKER_PASSWORD", ""))
        if not effective_username or not effective_password:
            raise ValueError("Enter the RuTracker.org username and password.")
        if saved and saved.username == effective_username and saved.password == effective_password:
            return saved
        credentials = Credentials(effective_username, effective_password, datetime.now(UTC).isoformat())
        self._save(credentials)
        return credentials

    def _save(self, credentials: Credentials) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as destination:
                os.fchmod(destination.fileno(), 0o600)
                json.dump({"version": 1, "username": credentials.username, "password": credentials.password, "saved_at": credentials.saved_at}, destination)
                destination.write("\n")
                destination.flush()
                os.fsync(destination.fileno())
            os.replace(temporary, self.path)
            directory_fd = os.open(self.path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def status(self) -> dict:
        saved = self.load()
        return {
            "password_saved": bool(saved),
            "password_saved_at": saved.saved_at if saved else None,
            "username": saved.username if saved else "",
        }

    def forget(self) -> None:
        """Remove this password only after an explicit forget action."""
        self.path.unlink(missing_ok=True)
