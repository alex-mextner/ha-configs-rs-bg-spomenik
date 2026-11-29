"""Regression tests for the physical-desktop installer."""

import importlib.util
import json
import os
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]


def installer() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "physical_installer", ROOT / "scripts/physical-desktop/install.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert hasattr(mod, "disable_legacy_service"), (
        "A fresh host must not require the legacy service"
    )
    return mod


@pytest.fixture
def systemctl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    stub = tmp_path / "systemctl"
    stub.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$COMMAND_LOG"\ncase "$*" in\n *show*) echo "$LOAD_STATE"; test "$LOAD_STATE" = loaded;;\n *) exit 0;;\nesac\n'
    )
    stub.chmod(0o755)
    log = tmp_path / "commands"
    monkeypatch.setenv("PATH", str(tmp_path) + ":" + os.environ["PATH"])
    monkeypatch.setenv("COMMAND_LOG", str(log))
    return log


def test_absent_legacy_unit_does_not_abort_fresh_setup(systemctl, monkeypatch) -> None:
    monkeypatch.setenv("LOAD_STATE", "not-found")
    assert installer().disable_legacy_service() is False
    assert "disable" not in systemctl.read_text()


def test_masked_legacy_unit_is_stopped_but_does_not_abort_setup(
    systemctl, monkeypatch
) -> None:
    monkeypatch.setenv("LOAD_STATE", "masked")
    assert installer().disable_legacy_service() is False
    log = systemctl.read_text()
    assert "stop chatgpt-native-ha.service" in log
    assert "disable" not in log


def test_existing_legacy_unit_is_disabled(systemctl, monkeypatch) -> None:
    monkeypatch.setenv("LOAD_STATE", "loaded")
    assert installer().disable_legacy_service() is True
    assert "disable --now chatgpt-native-ha.service" in systemctl.read_text()


@pytest.mark.usefixtures("systemctl")
def test_unexpected_systemctl_failure_is_not_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOAD_STATE", "")
    with pytest.raises(RuntimeError):
        installer().disable_legacy_service()


@pytest.fixture
def simulated_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[ModuleType, Path, Path, Path, list[tuple[str, ...]]]:
    mod = installer()
    monkeypatch.setattr(mod.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(mod.os, "getuid", lambda: 1000)
    actual_exists = mod.Path.exists
    prerequisites = {
        "/usr/bin/bwrap",
        "/usr/libexec/gnome-remote-desktop-daemon",
        "/usr/bin/xauth",
        "/usr/bin/xsetroot",
        "/usr/bin/openssl",
        "/usr/bin/python3",
    }
    monkeypatch.setattr(
        mod.Path,
        "exists",
        lambda p: True if str(p) in prerequisites else actual_exists(p),
    )
    base = tmp_path / ".local/share/ha-physical-desktop"
    config = tmp_path / ".config/ha-physical-desktop"
    units = tmp_path / ".config/systemd/user"
    gui = tmp_path / ".local/share/chatgpt-native-ha/gui-runtime/root"
    for file in (
        base / "runtime/usr/bin/xfreerdp",
        base / "runtime/usr/bin/xclip",
        gui / "usr/bin/Xvfb",
        gui / "usr/bin/x11vnc",
        gui / "usr/share/novnc/vnc.html",
        config / "tls.crt",
        config / "tls.key",
    ):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("test-runtime")
    calls = []

    def command(*args: str, **_kwargs: Any) -> SimpleNamespace:
        calls.append(args)
        return SimpleNamespace(stdout="old-settings", returncode=0)

    monkeypatch.setattr(mod, "command", command)
    monkeypatch.setattr(mod, "disable_legacy_service", lambda: False)
    return mod, base, config, units, calls


def test_existing_rdp_is_stopped_before_credentials_or_enable(simulated_host) -> None:
    mod, _, _, _, calls = simulated_host
    mod.install("192.0.2.10", "192.0.2.20", 6082)
    stop = ("systemctl", "--user", "stop", "gnome-remote-desktop.service")
    assert stop in calls
    assert calls.index(stop) < calls.index(("grdctl", "rdp", "enable"))
    assert calls.index(stop) < next(
        i for i, c in enumerate(calls) if c[:3] == ("grdctl", "rdp", "set-tls-cert")
    )


def test_rerun_preserves_network_and_service_settings_in_backup(simulated_host) -> None:
    mod, base, config, units, _ = simulated_host
    units.mkdir(parents=True, exist_ok=True)
    old_env = "CHATGPT_NATIVE_LISTEN_PORT=6082\n"
    old_unit = "previous-web-unit\n"
    (config / "bridge.env").write_text(old_env)
    (units / "ha-physical-desktop-web.service").write_text(old_unit)
    mod.install("192.0.2.10", "192.0.2.20", 6081)
    backup = next((base / "backups").iterdir())
    assert (backup / "bridge.env").read_text() == old_env
    assert (backup / "ha-physical-desktop-web.service").read_text() == old_unit
    manifest = json.loads((backup / "files.json").read_text())
    assert manifest[str(config / "bridge.env")] == "bridge.env"
    assert manifest[str(base / "session.py")] is None


def test_root_installation_is_rejected_before_changes(monkeypatch) -> None:
    mod = installer()
    monkeypatch.setattr(mod.os, "getuid", lambda: 0)
    with pytest.raises(RuntimeError, match="not root"):
        mod.install("192.0.2.10", "192.0.2.20", 6081)


def test_missing_runtime_is_rejected_before_service_changes(
    tmp_path, monkeypatch
) -> None:
    mod = installer()
    calls = []
    monkeypatch.setattr(mod.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(mod.os, "getuid", lambda: 1000)
    monkeypatch.setattr(mod, "command", lambda *a, **_k: calls.append(a))
    with pytest.raises(RuntimeError, match="dependency is absent"):
        mod.install("192.0.2.10", "192.0.2.20", 6081)
    assert calls == []


@pytest.mark.parametrize("missing", ["/usr/bin/xauth", "/usr/bin/xsetroot"])
def test_missing_capture_utility_is_rejected_before_service_changes(
    simulated_host, monkeypatch, missing
) -> None:
    mod, _, _, _, calls = simulated_host
    exists = mod.Path.exists
    monkeypatch.setattr(
        mod.Path, "exists", lambda p: False if str(p) == missing else exists(p)
    )
    with pytest.raises(RuntimeError, match="dependency is absent"):
        mod.install("192.0.2.10", "192.0.2.20", 6081)
    assert calls == []


def test_clipboard_support_is_installed_and_configured(simulated_host) -> None:
    mod, base, config, _, _ = simulated_host
    mod.install("192.0.2.10", "192.0.2.20", 6082)
    assert (base / "text_clipboard.py").is_file()
    env = (config / "bridge.env").read_text()
    assert f"CHATGPT_NATIVE_CLIPBOARD_EXECUTABLE={base}/runtime/usr/bin/xclip\n" in env
    assert env.count("CHATGPT_NATIVE_TOKEN_FILE=") == 1
    assert (config / "bridge.env").stat().st_mode & 0o777 == 0o600


def test_previous_keyring_credentials_are_preserved_privately(simulated_host) -> None:
    mod, base, _, _, calls = simulated_host
    mod.install("192.0.2.10", "192.0.2.20", 6082)
    backup = next((base / "backups").iterdir()) / "rdp-credentials.txt"
    assert backup.read_text() == "old-settings"
    assert backup.stat().st_mode & 0o777 == 0o600
    assert calls.index(("grdctl", "status", "--show-credentials")) < next(
        i for i, c in enumerate(calls) if c[:3] == ("grdctl", "rdp", "set-credentials")
    )


def test_bridge_token_is_private_and_survives_a_rerun(simulated_host) -> None:
    mod, _, config, _, _ = simulated_host
    mod.install("192.0.2.10", "192.0.2.20", 6082)
    token = config / "bridge-token"
    first = token.read_text()
    assert len(first) >= 32
    assert token.stat().st_mode & 0o777 == 0o600
    mod.install("192.0.2.10", "192.0.2.20", 6082)
    assert token.read_text() == first
    assert f"CHATGPT_NATIVE_TOKEN_FILE={token}\n" in (config / "bridge.env").read_text()
    assert first not in (config / "bridge.env").read_text()


def test_peer_is_written_in_canonical_form(simulated_host) -> None:
    mod, _, config, _, _ = simulated_host
    mod.install("192.0.2.10", "2001:0DB8:0:0:0:0:0:1", 6082)
    assert (
        "CHATGPT_NATIVE_ALLOWED_PEERS=2001:db8::1\n"
        in (config / "bridge.env").read_text()
    )


def test_empty_bridge_token_is_replaced_on_rerun(simulated_host) -> None:
    mod, _, config, _, _ = simulated_host
    config.mkdir(parents=True, exist_ok=True)
    (config / "bridge-token").write_text("\n")
    mod.install("192.0.2.10", "192.0.2.20", 6082)
    assert len((config / "bridge-token").read_text().strip()) >= 32
