"""Install the private physical-desktop bridge as the existing desktop user."""

# Path-run standalone script outside an importable package.
# ruff: noqa: INP001

import argparse
import ipaddress
import json
import os
import secrets
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MAX_PORT = 65535
LEGACY_PORT = 6081


def command(*args: str, **kwargs: Any) -> subprocess.CompletedProcess:
    """Run a fixed-argv desktop command, failing on a non-zero exit."""
    return subprocess.run(args, check=True, timeout=120, **kwargs)  # noqa: S603 - fixed argv


def disable_legacy_service() -> bool:
    """Disable the old separate session only when its unit is installed and usable."""
    result = subprocess.run(
        [  # noqa: S607 - preserve caller PATH lookup
            "systemctl",
            "--user",
            "show",
            "chatgpt-native-ha.service",
            "-p",
            "LoadState",
            "--value",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    # Masking blocks starts but neither stops a running unit nor can be undone by
    # `disable`: stop it so it cannot keep the bridge port.
    if result.stdout.strip() == "masked":
        command("systemctl", "--user", "stop", "chatgpt-native-ha.service")
        return False
    if result.stdout.strip() == "not-found":
        return False
    if result.returncode or result.stdout.strip() != "loaded":
        message = "Could not determine the legacy desktop service state"
        raise RuntimeError(message)
    command("systemctl", "--user", "disable", "--now", "chatgpt-native-ha.service")
    return True


def validate_arguments(listen: str, peer: str, port: int) -> str:
    """Reject unsafe arguments before any change; return the canonical peer."""
    if os.getuid() == 0:
        message = "Run this installer as the logged-in desktop user, not root"
        raise RuntimeError(message)
    for address in (listen, peer):
        value = ipaddress.ip_address(address)
        if value.is_unspecified or value.is_multicast:
            message = "Explicit unicast host and peer addresses are required"
            raise ValueError(message)
    if not 1 <= port <= MAX_PORT:
        message = "Invalid bridge port"
        raise ValueError(message)
    return str(ipaddress.ip_address(peer))


def require_dependencies(base: Path) -> None:
    """Fail before any service change when a runtime dependency is absent."""
    gui = Path.home() / ".local/share/chatgpt-native-ha/gui-runtime/root"
    dependencies = [
        base / "runtime/usr/bin/xfreerdp",
        base / "runtime/usr/bin/xclip",
        Path("/usr/bin/bwrap"),
        Path("/usr/bin/xauth"),
        Path("/usr/bin/xsetroot"),
        Path("/usr/bin/openssl"),
        Path("/usr/bin/python3"),
        Path("/usr/libexec/gnome-remote-desktop-daemon"),
        gui / "usr/bin/Xvfb",
        gui / "usr/bin/x11vnc",
        gui / "usr/share/novnc/vnc.html",
    ]
    for item in dependencies:
        if not item.exists():
            message = f"Required desktop runtime dependency is absent: {item}"
            raise RuntimeError(message)


def back_up_state(base: Path, config: Path, units: Path) -> Path:
    """Snapshot RDP settings, keyring credentials and replaced files privately."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    backup = base / "backups" / stamp
    backup.mkdir(parents=True, exist_ok=True)
    before = command(
        "gsettings",
        "list-recursively",
        "org.gnome.desktop.remote-desktop.rdp",
        capture_output=True,
        text=True,
    )
    (backup / "rdp-settings.txt").write_text(before.stdout)
    previous_credentials = command(
        "grdctl",
        "status",
        "--show-credentials",
        capture_output=True,
        text=True,
        env={**os.environ, "LC_ALL": "C"},
    )
    credentials_backup = backup / "rdp-credentials.txt"
    credentials_backup.write_text(previous_credentials.stdout)
    credentials_backup.chmod(0o600)
    saved_files = {}
    snapshot = [
        (base / name, name)
        for name in ("session.py", "run.sh", "bridge.py", "text_clipboard.py")
    ]
    snapshot.extend(
        [
            (config / "bridge.env", "bridge.env"),
            (
                units / "ha-physical-desktop-web.service",
                "ha-physical-desktop-web.service",
            ),
            (
                units / "gnome-remote-desktop.service.d/ha-private-desktop.conf",
                "ha-private-desktop.conf",
            ),
        ]
    )
    for path, name in snapshot:
        saved_files[str(path)] = name if path.exists() else None
        if path.exists():
            shutil.copy2(path, backup / name)
    (backup / "files.json").write_text(json.dumps(saved_files, indent=2))
    return backup


def provision_secrets(config: Path) -> tuple[Path, Path, Path, Path]:
    """Create or keep the RDP credentials, bridge token and pinned certificate."""
    credentials = config / "credentials.json"
    if not credentials.exists():
        credentials.write_text(
            json.dumps(
                {
                    "username": "ha-physical-desktop",
                    "password": secrets.token_urlsafe(36),
                }
            )
        )
    credentials.chmod(0o600)
    token = config / "bridge-token"
    if not token.exists() or not token.read_text().strip():
        token.write_text(secrets.token_urlsafe(36))
    token.chmod(0o600)
    cert, key = config / "tls.crt", config / "tls.key"
    if not cert.exists() or not key.exists():
        command(
            "/usr/bin/openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "3650",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-subj",
            "/CN=ha-physical-desktop.local",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    key.chmod(0o600)
    return credentials, token, cert, key


def write_units(source: Path, units: Path) -> None:
    """Install the GNOME drop-in and the bridge service unit."""
    dropins = units / "gnome-remote-desktop.service.d"
    dropins.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source / "gnome-service.conf", dropins / "ha-private-desktop.conf")
    shutil.copy2(
        source / "ha-physical-desktop-web.service",
        units / "ha-physical-desktop-web.service",
    )


def write_bridge_env(
    config: Path, listen: str, peer: str, port: int, token: Path
) -> None:
    """Write the bridge settings; the token itself stays in its own 0600 file."""
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    (config / "bridge.env").write_text(
        f"CHATGPT_NATIVE_LISTEN_HOST={listen}\n"
        f"CHATGPT_NATIVE_LISTEN_PORT={port}\n"
        f"CHATGPT_NATIVE_ALLOWED_PEERS={peer}\n"
        f"CHATGPT_NATIVE_VNC_SOCKET={runtime}/ha-physical-desktop/vnc.sock\n"
        f"CHATGPT_NATIVE_TOKEN_FILE={token}\n"
    )
    (config / "bridge.env").chmod(0o600)


def configure_rdp(credentials: Path, cert: Path, key: Path) -> None:
    """Point GNOME Desktop Sharing at the pinned certificate and credentials."""
    command("grdctl", "rdp", "set-tls-cert", str(cert))
    command("grdctl", "rdp", "set-tls-key", str(key))
    data = json.loads(credentials.read_text())
    command(
        "grdctl",
        "rdp",
        "set-credentials",
        data["username"],
        input=data["password"] + "\n",
        text=True,
        stdout=subprocess.DEVNULL,
    )
    command(
        "gsettings",
        "set",
        "org.gnome.desktop.remote-desktop.rdp",
        "screen-share-mode",
        "mirror-primary",
    )
    command("grdctl", "rdp", "set-port", "3390")
    command("grdctl", "rdp", "disable-port-negotiation")
    command("grdctl", "rdp", "disable-view-only")
    command("grdctl", "rdp", "enable")


def install(listen: str, peer: str, port: int) -> None:
    """Install and enable the physical-desktop bridge services."""
    peer = validate_arguments(listen, peer, port)
    os.umask(0o077)
    source = Path(__file__).resolve().parent
    base = Path.home() / ".local/share/ha-physical-desktop"
    config = Path.home() / ".config/ha-physical-desktop"
    units = Path.home() / ".config/systemd/user"
    for directory in (base, config, units):
        directory.mkdir(parents=True, exist_ok=True)
    config.chmod(0o700)
    require_dependencies(base)
    backup = back_up_state(base, config, units)
    # Stop the old daemon before changing RDP settings; daemon-reload alone
    # does not move a running process into the private network namespace.
    command("systemctl", "--user", "stop", "gnome-remote-desktop.service")
    for name in ("session.py", "run.sh", "text_clipboard.py"):
        shutil.copy2(source / name, base / name)
    shutil.copy2(source.parent / "chatgpt-native/bridge.py", base / "bridge.py")
    (base / "run.sh").chmod(0o700)
    credentials, token, cert, key = provision_secrets(config)
    write_units(source, units)
    write_bridge_env(config, listen, peer, port, token)
    with (config / "bridge.env").open("a") as handle:
        handle.write(
            f"CHATGPT_NATIVE_CLIPBOARD_EXECUTABLE={base}/runtime/usr/bin/xclip\n"
        )
    command("systemctl", "--user", "daemon-reload")
    configure_rdp(credentials, cert, key)
    command(
        "systemctl",
        "--user",
        "enable",
        "gnome-remote-desktop.service",
        "ha-physical-desktop-web.service",
    )
    command("systemctl", "--user", "restart", "gnome-remote-desktop.service")
    if port == LEGACY_PORT:
        disable_legacy_service()
    command("systemctl", "--user", "restart", "ha-physical-desktop-web.service")
    print(  # noqa: T201 - CLI result
        f"Physical desktop services installed. Previous configuration: {backup}\n"
        f"Put the contents of {token} into the HA config's chatgpt_native.local.json "
        'as {"backend_url": "http://<ubuntu-tailnet-ip>:6081", "backend_token": "..."}.'
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", required=True)
    parser.add_argument("--peer", required=True)
    parser.add_argument("--port", type=int, default=6081)
    args = parser.parse_args()
    install(args.listen, args.peer, args.port)
