# Copyright (C) 2026 alex-mextner
# Kodi imports this helper by path inside an addon-ID directory, not a package.
# ruff: noqa: INP001
"""Show the actual ready receiver's TV code only after a user selects Connect phone."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import xbmcgui

if TYPE_CHECKING:
    from collections.abc import Callable

MAX_RESPONSE_BYTES = 8192
MAX_CODE_LIFETIME = 300
MAX_RECEIVER_NAME = 80
FIRST_PRINTABLE_CODEPOINT = 32
TITLE = "YouTube с телефона"  # noqa: RUF001 - Russian visible UI label
CODE = re.compile(r"[A-Za-z0-9 -]{4,32}")


class PairingError(ValueError):
    """A fixed safe reason with no phone token, code or provider response."""


def validate_pairing(value: Any) -> dict[str, Any]:
    """Accept only the real CLI's bounded, unexpired display result."""
    if not isinstance(value, dict):
        message = "pairing_response_invalid"
        raise PairingError(message)
    code = value.get("code")
    lifetime = value.get("expires_in")
    name = value.get("receiver_name")
    if (
        not isinstance(code, str)
        or not CODE.fullmatch(code)
        or type(lifetime) is not int
        or not 0 < lifetime <= MAX_CODE_LIFETIME
        or not isinstance(name, str)
        or not 0 < len(name) <= MAX_RECEIVER_NAME
        or any(ord(char) < FIRST_PRINTABLE_CODEPOINT or char in "[]" for char in name)
    ):
        message = "pairing_response_invalid"
        raise PairingError(message)
    return value


def request_pairing(home: Path) -> dict[str, Any]:
    """Use the installed ready-gated helper; never start or enable a service."""
    helper = home / "homeassistant/scripts/host/ha_youtube_cast_service.py"
    config = home / ".config/ha-youtube-cast/config.json"
    if (
        helper.is_symlink()
        or not helper.is_file()
        or config.is_symlink()
        or not config.is_file()
    ):
        message = "receiver_not_installed"
        raise PairingError(message)
    result = subprocess.run(  # noqa: S603 - fixed installed helper and fixed private config
        ["/usr/bin/python3", "-I", str(helper), "--config", str(config), "--pair-code"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        timeout=12,
        check=False,
    )
    if (
        result.returncode != 0
        or len(result.stdout.encode("utf-8")) > MAX_RESPONSE_BYTES
    ):
        message = "receiver_not_ready"
        raise PairingError(message)
    return validate_pairing(json.loads(result.stdout))


def show_pairing(record: Callable[[str], None]) -> None:
    """Present a real TV code without changing playback, volume, power or accounts."""
    record("phone_pairing_requested")
    try:
        value = request_pairing(Path.home())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        record("phone_pairing_unavailable type=" + type(error).__name__)
        xbmcgui.Dialog().ok(
            TITLE,
            "Приёмник телефона пока недоступен. Повторите подключение после "
            "завершения настройки YouTube.",
        )
        return
    record("phone_pairing_code_ready value_excluded")
    message = (
        f"[B]{value['receiver_name']}[/B][CR][CR]"
        "На телефоне: YouTube → Настройки → Смотреть на телевизоре → "  # noqa: RUF001 - Russian UI
        "Ввести код ТВ.[CR][CR]"  # noqa: RUF001 - Russian UI
        f"[B]{value['code']}[/B][CR][CR]"
        "Код действует пять минут. Затем выберите ролик в YouTube на телефоне."
        "[CR]Вход в аккаунт Google доступен в официальном дополнении YouTube."
    )
    xbmcgui.Dialog().ok(TITLE, message)
    record("phone_pairing_dialog_closed")
