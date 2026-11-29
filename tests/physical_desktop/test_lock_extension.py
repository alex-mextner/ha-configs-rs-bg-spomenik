"""The retained upstream extension keeps the native lock/password dialog intact."""

import importlib.util
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_upstream_supports_current_shell_and_lock_mode() -> None:
    source = ROOT / "submodules/allow-locked-remote-desktop"
    metadata = json.loads((source / "metadata.json").read_text())
    assert "50" in metadata["shell-version"]
    assert "unlock-dialog" in metadata["session-modes"]
    code = (source / "extension.js").read_text()
    assert "inhibit_remote_access" in code
    assert "screenShield.deactivate" not in code
    assert "unlock-session" not in code


def test_installer_preserves_lock_and_existing_extensions() -> None:
    path = ROOT / "scripts/physical-desktop/install-lock-screen.py"
    assert path.is_file(), "Locked access needs a reproducible pinned-source installer"
    code = path.read_text()
    assert "enabled-extensions" in code
    assert "lock-enabled" not in code
    assert "unlock-session" not in code
    assert "submodules/allow-locked-remote-desktop" in code


class FakeSettings:
    """GSettings stand-in holding the two extension lists."""

    values: ClassVar[dict[str, list[str]]] = {}

    @classmethod
    def new(cls, _schema: str) -> "FakeSettings":
        return cls()

    def get_strv(self, key: str) -> list[str]:
        return list(self.values[key])

    def set_strv(self, key: str, value: list[str]) -> None:
        self.values[key] = value

    @staticmethod
    def sync() -> None:
        return None


def test_reinstall_clears_the_documented_disable_and_backs_it_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uuid = json.loads(
        (ROOT / "submodules/allow-locked-remote-desktop/metadata.json").read_text()
    )["uuid"]
    FakeSettings.values = {
        "enabled-extensions": ["other@example.org"],
        "disabled-extensions": [uuid, "unrelated@example.org"],
    }
    gi = types.ModuleType("gi")
    repository = types.ModuleType("gi.repository")
    repository.Gio = SimpleNamespace(Settings=FakeSettings)
    gi.repository = repository
    monkeypatch.setitem(sys.modules, "gi", gi)
    monkeypatch.setitem(sys.modules, "gi.repository", repository)
    spec = importlib.util.spec_from_file_location(
        "install_lock_screen", ROOT / "scripts/physical-desktop/install-lock-screen.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def check_output(argv: list[str], **_kwargs: object) -> str:
        if argv[0] == "gnome-shell":
            return "GNOME Shell 50.1\n"
        return "['previous']\n"

    monkeypatch.setattr(module.os, "getuid", lambda: 1000)
    monkeypatch.setattr(module.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(module.subprocess, "check_output", check_output)
    monkeypatch.setattr(
        module.subprocess, "run", lambda *_a, **_k: SimpleNamespace(returncode=1)
    )
    module.main()
    assert FakeSettings.values["enabled-extensions"] == ["other@example.org", uuid]
    assert FakeSettings.values["disabled-extensions"] == ["unrelated@example.org"]
    backup = next((tmp_path / ".local/share/ha-physical-desktop/backups").iterdir())
    assert (backup / "disabled-extensions.txt").read_text() == "['previous']\n"
    assert (backup / "enabled-extensions.txt").is_file()
