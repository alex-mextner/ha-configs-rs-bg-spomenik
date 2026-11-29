"""Preserve the deployed dnsmasq reservation behavior for the split host bridge."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

MAC_RE = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$")
IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def dhcp_host_mac(line: str) -> str | None:
    """MAC of a `dhcp-host=` line (inline `# kind` comments are ignored), else None."""
    body = line.split("#", 1)[0].strip()
    if not body.startswith("dhcp-host="):
        return None
    mac = body[len("dhcp-host=") :].split(",")[0].strip().lower()
    return mac if MAC_RE.match(mac) else None


def self_lan_ip() -> str:
    """Read this host's LAN route without sending traffic."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.168.0.1", 53))
        return s.getsockname()[0]


def _reservation_text(text: str, mac: str, line: str) -> str:
    """Preserve the deployed in-place reservation-line replacement."""
    lines = text.splitlines()
    replaced = False
    for idx, existing in enumerate(lines):
        if dhcp_host_mac(existing) == mac:
            # Repin: replace the line in place, keeping its position and neighbours.
            lines[idx] = line
            replaced = True
            break
    if replaced:
        new_text = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    else:
        base = text if text.endswith("\n") else text + "\n"
        new_text = base + line + "\n"
    return new_text


class DnsmasqReservations:
    """Bind the deployed reservation policy to the existing bridge callbacks."""

    def __init__(
        self,
        router_cmd: Callable[..., Any],
        invalid_input: type[Exception],
        stdout_line: Callable[[str], None],
    ) -> None:
        """Capture existing owner-managed paths and dependencies without I/O."""
        self.router_cmd, self.invalid_input, self.log = (
            router_cmd,
            invalid_input,
            stdout_line,
        )
        self.config = Path(
            os.environ.get("DNSMASQ_CONF")
            or Path.home() / ".local/share/home-lan/dhcp/dnsmasq-dhcp.conf"
        )
        self.container = os.environ.get("DNSMASQ_CONTAINER", "home-lan-dhcp")
        self.compose = Path(
            os.environ.get("DNSMASQ_DC") or Path.home() / ".local/share/home-lan/dc"
        )

    def container_running(self) -> bool:
        """Check the existing Docker container without changing its state."""
        try:
            proc = subprocess.run(  # noqa: S603
                ["docker", "inspect", "-f", "{{.State.Running}}", self.container],  # noqa: S607
                text=True,
                capture_output=True,
                timeout=10,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return proc.returncode == 0 and proc.stdout.strip() == "true"

    def pins(self) -> dict[str, str]:
        """Read current pins as {mac: ip} from the existing dnsmasq config."""
        try:
            text = self.config.read_text()
        except OSError as exc:
            msg = f"dnsmasq_conf_unreadable: {exc}"
            raise RuntimeError(msg) from exc
        pins: dict[str, str] = {}
        for line in text.splitlines():
            mac = dhcp_host_mac(line)
            if not mac:
                continue
            fields = line.split("#", 1)[0].strip()[len("dhcp-host=") :].split(",")
            ip = next((f.strip() for f in fields[1:] if IPV4_RE.match(f.strip())), None)
            if ip:
                pins[mac] = ip
        return pins

    def router_dhcp_serving(self) -> bool:
        """Require an observed enabled router DHCP server before fallback."""
        try:
            proc = self.router_cmd(["dhcp", "show", "--json"], timeout=45)
        except Exception:  # noqa: BLE001 - any failure here means "not a fallback source".
            return False
        if proc.returncode != 0:
            return False
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return False
        return isinstance(data, dict) and data.get("enabled") is True

    def target(self) -> str:
        """Which DHCP source pin/unpin writes to; hard-fails when none is manageable."""
        if self.config.is_file() and self.container_running():
            return "dnsmasq"
        if self.router_dhcp_serving():
            return "router"
        msg = (
            "no_managed_dhcp_source: dnsmasq not manageable "
            "and router DHCP is off/unreachable"
        )
        raise RuntimeError(msg)

    def validate(self) -> None:
        """Validate the bind-mounted configuration with the existing command."""
        try:
            proc = subprocess.run(  # noqa: S603
                [  # noqa: S607
                    "docker",
                    "exec",
                    self.container,
                    "dnsmasq",
                    "--test",
                    "--conf-file=/etc/dnsmasq-dhcp.conf",
                ],
                text=True,
                capture_output=True,
                timeout=30,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            msg = f"dnsmasq_config_invalid: {exc}"
            raise RuntimeError(msg) from exc
        if proc.returncode != 0:
            msg = (
                f"dnsmasq_config_invalid: {(proc.stderr or proc.stdout).strip()[-300:]}"
            )
            raise RuntimeError(msg)

    def restart(self) -> None:
        """Run the existing DHCP restart and bounded readiness check."""
        try:
            proc = subprocess.run(  # noqa: S603
                [str(self.compose), "--profile", "dhcp", "restart", "dhcp"],
                text=True,
                capture_output=True,
                timeout=120,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            msg = f"dnsmasq_restart_failed: {exc}"
            raise RuntimeError(msg) from exc
        if proc.returncode != 0:
            msg = (
                f"dnsmasq_restart_failed: {(proc.stderr or proc.stdout).strip()[-300:]}"
            )
            raise RuntimeError(msg)
        for _ in range(10):
            if self.container_running():
                return
            time.sleep(1.0)
        msg = "dnsmasq_not_running_after_restart"
        raise RuntimeError(msg)

    def apply(
        self,
        new_text: str,
        dry_run: bool,  # noqa: FBT001 - preserve deployed helper API.
        action: str,
    ) -> dict[str, Any]:
        """Keep the in-place backup, validation and rollback sequence."""
        if dry_run:
            return {"dry_run": True, "changed": True}
        # The conf is bind-mounted read-only into the container, so it MUST be rewritten
        # in place: an inode-replacing edit (temp+rename) stays invisible inside the
        # container. copy2 backups also truncate in place, as a restore requires.
        backup = self.config.with_name(
            f"{self.config.name}.bak-bridge-{datetime.now():%Y%m%dT%H%M%S}"  # noqa: DTZ005 - preserve deployed backup names.
        )
        shutil.copy2(self.config, backup)
        self.config.write_text(new_text)
        try:
            self.validate()
            self.restart()
        except Exception:
            shutil.copy2(backup, self.config)  # in-place restore
            try:
                self.restart()
            except Exception as exc:  # noqa: BLE001 - the original error matters more.
                self.log(f"dnsmasq {action}: restart after restore failed: {exc!r}")
            raise
        return {"source": "dnsmasq", "backup": backup.name}

    def reserve(
        self,
        mac: str,
        ip: str,
        name: str,
        dry_run: bool,  # noqa: FBT001
    ) -> dict[str, Any]:
        """Retain the existing address-conflict and line-replacement policy."""
        pins = self.pins()
        if pins.get(mac) == ip:
            return {"source": "dnsmasq", "unchanged": True, "reserved_ip": ip}
        other = next((m for m, p in pins.items() if p == ip), None)
        if other:
            msg = f"ip_taken:{other}"
            raise RuntimeError(msg)
        # dnsmasq requires a syntactically valid hostname (no spaces/unicode) in the
        # third field; slugify the free-form card name and drop it if empty.
        host = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:40] if name else ""
        line = f"dhcp-host={mac},{ip}" + (f",{host}" if host else "")
        try:
            text = self.config.read_text()
        except OSError as exc:
            msg = f"dnsmasq_conf_unreadable: {exc}"
            raise RuntimeError(msg) from exc
        new_text = _reservation_text(text, mac, line)
        return {
            "source": "dnsmasq",
            "changed": True,
            "line": line,
            **self.apply(new_text, dry_run, "pin"),
        }

    def unreserve(self, mac: str, dry_run: bool) -> dict[str, Any]:  # noqa: FBT001 - preserve the deployed helper API.
        """Remove only the selected DHCP-host line from the existing file."""
        if mac not in self.pins():
            msg = "not_reserved"
            raise self.invalid_input(msg)
        try:
            text = self.config.read_text()
        except OSError as exc:
            msg = f"dnsmasq_conf_unreadable: {exc}"
            raise RuntimeError(msg) from exc
        # Drop only the dhcp-host line; any comment above it may stay.
        lines = [ln for ln in text.splitlines() if dhcp_host_mac(ln) != mac]
        new_text = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
        return {
            "source": "dnsmasq",
            "changed": True,
            **self.apply(new_text, dry_run, "unpin"),
        }

    def reserved_devices(self) -> dict[str, dict[str, Any]]:
        """
        Read dnsmasq pins overlaid with local router-inventory rows.

        Preserve extras such as is_self without adding router traffic.
        """
        try:
            reserved = {
                mac: {"mac": mac, "reserved_ip": ip, "source": "dnsmasq"}
                for mac, ip in self.pins().items()
            }
        except RuntimeError:
            reserved = {}
        proc = self.router_cmd(
            ["inventory", "list", "--json", "--filter", "reserved", "--no-favicons"],
            timeout=20,
        )
        if proc.returncode != 0:
            msg = (
                f"router inventory failed ({proc.returncode}): "
                f"{proc.stderr.strip()[-300:]}"
            )
            raise RuntimeError(msg)
        data = json.loads(proc.stdout)
        for d in data.get("devices") or []:
            if not d.get("reserved_ip"):
                continue
            row = dict(d)
            existing = reserved.get(str(d.get("mac")))
            row["source"] = existing["source"] if existing else "router"
            reserved[str(d.get("mac"))] = row
        return reserved

    def network_summary(self, _query: dict[str, Any]) -> dict[str, Any]:
        """Build a compact local-database view without querying the router."""
        proc = self.router_cmd(
            ["inventory", "list", "--json", "--filter", "all"], timeout=20
        )
        if proc.returncode != 0:
            error_message = (
                f"router inventory failed ({proc.returncode}): "
                f"{proc.stderr.strip()[-300:]}"
            )
            raise RuntimeError(error_message)
        data = json.loads(proc.stdout)
        devices = data.get("devices") or []
        self._overlay_pins(devices)
        online = [d for d in devices if d.get("online")]
        day_ago = time.time() - 86400

        def ts(value: Any) -> float:
            try:
                return datetime.fromisoformat(str(value)).timestamp()
            except ValueError:
                return 0.0

        def label(d: dict[str, Any]) -> str:
            return str(d.get("hostname") or d.get("vendor") or d.get("mac"))

        return {
            "last_poll": data.get("last_poll"),
            "online_count": len(online),
            "known_count": len(devices),
            "reserved_count": sum(1 for d in devices if d.get("reserved_ip")),
            "new_24h": [
                {"name": label(d), "mac": d.get("mac"), "ip": d.get("ip")}
                for d in devices
                if d.get("first_seen") and ts(d["first_seen"]) >= day_ago
            ],
            "online": [
                {"name": label(d), "ip": d.get("ip"), "mac": d.get("mac")}
                for d in online
            ],
            "online_macs": [d.get("mac") for d in online],
            "online_names": sorted({label(d) for d in online}, key=str.casefold),
        }

    def _overlay_pins(self, devices: list[dict[str, Any]]) -> None:
        """Retain visible dnsmasq reservations in the local summary."""
        try:
            pins = self.pins()
        except RuntimeError:
            pins = {}
        for device in devices:
            mac = str(device.get("mac") or "").lower()
            if mac in pins:
                device["reserved_ip"] = pins[mac]
