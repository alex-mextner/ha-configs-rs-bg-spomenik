# ruff: noqa: INP001 - path-run standalone script in a non-package directory
"""
Install pinned GNOME locked-desktop support without disabling the password lock.

A known unchanged extension can be enabled without logging out.
A newly staged UUID is enabled for the next graphical login; no logout is forced.
"""

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from gi.repository import Gio


def back_up_settings(backup: Path) -> None:
    """Save both extension lists before they are changed."""
    for key in ("enabled-extensions", "disabled-extensions"):
        settings = subprocess.check_output(  # noqa: S603 - fixed argv, constant key
            ["gsettings", "get", "org.gnome.shell", key],  # noqa: S607 - fixed argv
            text=True,
        )
        (backup / f"{key}.txt").write_text(settings)


def allow_in_settings(uuid: str) -> None:
    """List the extension as enabled and not disabled for the next login."""
    # GI is already part of GNOME. Avoid shell-evaluating the GVariant list.
    config = Gio.Settings.new("org.gnome.shell")
    enabled = list(config.get_strv("enabled-extensions"))
    if uuid not in enabled:
        config.set_strv("enabled-extensions", [*enabled, uuid])
    # GNOME ignores an enabled entry while the UUID is in disabled-extensions,
    # which is where "disable" in GNOME Extensions (the documented undo) puts it.
    disabled = list(config.get_strv("disabled-extensions"))
    if uuid in disabled:
        config.set_strv("disabled-extensions", [u for u in disabled if u != uuid])
    Gio.Settings.sync()


def enable_now(uuid: str) -> bool:
    """Enable an already known extension in the running shell; report if active."""
    subprocess.run(  # noqa: S603 - fixed argv
        ["gnome-extensions", "enable", uuid],  # noqa: S607 - fixed argv
        check=True,
        timeout=15,
    )
    info = subprocess.check_output(  # noqa: S603 - fixed argv
        ["gnome-extensions", "info", uuid],  # noqa: S607 - fixed argv
        text=True,
        env={**os.environ, "LC_ALL": "C"},
    )
    return "State: ACTIVE" in info


def main() -> None:
    """Stage the pinned extension, back up state, and enable it."""
    if os.getuid() == 0:
        msg = "Run as the existing desktop user"
        raise RuntimeError(msg)
    os.umask(0o077)
    source = (
        Path(__file__).resolve().parents[2] / "submodules/allow-locked-remote-desktop"
    )
    metadata = json.loads((source / "metadata.json").read_text())
    uuid = metadata["uuid"]
    shell_version = (
        subprocess.check_output(["gnome-shell", "--version"], text=True)  # noqa: S607 - fixed argv
        .strip()
        .split()[-1]
        .split(".")[0]
    )
    if shell_version not in metadata["shell-version"]:
        msg = "The pinned extension does not support this GNOME version"
        raise RuntimeError(msg)
    target = Path.home() / ".local/share/gnome-shell/extensions" / uuid
    backup = (
        Path.home()
        / ".local/share/ha-physical-desktop/backups"
        / ("lock-extension-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ"))
    )
    backup.mkdir(parents=True, mode=0o700)
    if target.exists():
        shutil.copytree(target, backup / "previous-extension")
    back_up_settings(backup)
    known = (
        subprocess.run(  # noqa: S603 - fixed argv
            ["gnome-extensions", "info", uuid],  # noqa: S607 - fixed argv
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )
    names = [
        name
        for name in ("extension.js", "metadata.json", "COPYING", "LICENSE")
        if (source / name).is_file()
    ]
    unchanged = all(
        (target / name).is_file()
        and (target / name).read_bytes() == (source / name).read_bytes()
        for name in names
    )
    target.mkdir(parents=True, exist_ok=True)
    for name in names:
        shutil.copy2(source / name, target / name)
    allow_in_settings(uuid)
    active = enable_now(uuid) if known and unchanged else False
    print(  # noqa: T201 - CLI output
        json.dumps(
            {
                "extension": uuid,
                "active_now": active,
                "next_login_required": not active,
                "backup": str(backup),
            }
        )
    )


if __name__ == "__main__":
    main()
