# Copyright (C) 2026 alex-mextner
"""Verify the actual packaged transport in both isolated interpreter modes."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from urllib.request import urlopen

HOST = Path(__file__).resolve().parents[2] / "scripts/host"
WHEEL = "websocket_client-1.8.0-py3-none-any.whl"
DIGEST = "17b44cc997f5c498e809b22cdf2d9c7a9e71c02c8cc2b6c56e7c2d1239bfa526"
URL = (
    "https://files.pythonhosted.org/packages/5a/84/"
    "44687a29792a70e111c5c477230a72c4b957d88d16141199bf9acb7537a3/" + WHEEL
)
MAX_BYTES = 1024 * 1024

PROBE = textwrap.dedent(
    """
    import importlib.metadata
    import json
    import runpy
    import socket
    import subprocess
    import sys
    import threading
    import types
    import urllib.request
    from pathlib import Path
    from unittest.mock import patch

    source, mode, private_home = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
    original_path = list(sys.path)
    if mode == "host_collision":
        foreign = types.ModuleType("ha_host_media")
        foreign.__file__ = str(private_home / "ha_host_media.py")
        sys.modules[foreign.__name__] = foreign
    if mode == "websocket_collision":
        foreign = types.ModuleType("websocket")
        foreign.__file__ = str(private_home / "websocket.py")
        foreign.__version__ = "1.8.0"
        sys.modules[foreign.__name__] = foreign
    with (
        patch.object(Path, "home", return_value=private_home),
        patch.object(subprocess, "run", side_effect=AssertionError("actor during import")),
        patch.object(subprocess, "Popen", side_effect=AssertionError("child during import")),
        patch.object(urllib.request, "urlopen", side_effect=AssertionError("network during import")),
        patch.object(socket, "create_connection", side_effect=AssertionError("socket during import")),
        patch.object(threading.Thread, "start", side_effect=AssertionError("thread during import")),
        patch.object(importlib.metadata, "distribution", side_effect=AssertionError("ambient fallback")),
    ):
        try:
            runpy.run_path(str(source), run_name="isolated_dependency_entry")
        except ImportError as error:
            assert mode == "host_collision", type(error).__name__
            assert str(error) == "untrusted_bundle_cached_module"
        else:
            assert mode != "host_collision", "foreign cached host module was reused"
            power = sys.modules["ha_youtube_cast_power"]
            dependency = sys.modules["ha_youtube_cast_websocket"]
            gate = power.PowerGate("synthetic-token", http=lambda _deadline: None)
            assert gate.ready() == (mode == "valid"), "incorrect pinned transport readiness"
            if mode == "valid":
                websocket = dependency.load()
                calls = []
                with patch.object(websocket, "create_connection", side_effect=lambda *a, **k: calls.append((a, k)) or "connected"):
                    assert power._connect(1.25) == "connected"
                assert calls == [((power.HA_WEBSOCKET,), {"timeout": 1.25, "enable_multithread": False, "http_no_proxy": ["127.0.0.1"]})]
                assert Path(websocket.__file__).parts[-3:] == (dependency.WHEEL_NAME, "websocket", "__init__.py")
            else:
                try:
                    power._connect(1)
                except ImportError:
                    pass
                else:
                    raise AssertionError("invalid wheel reached connection creation")
    assert sys.path == original_path
    print(json.dumps({"mode": mode, "isolated": bool(sys.flags.isolated), "no_site": bool(sys.flags.no_site), "path_restored": True}))
    """
)


class IsolatedDependencyTests(unittest.TestCase):
    """Use the unchanged pinned wheel; replace only final connection transport."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.temporary = tempfile.TemporaryDirectory(prefix="phone-pinned-wheel-")
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.wheel = Path(cls.temporary.name) / WHEEL
        supplied = os.environ.get("PHONE_DEPENDENCY_WHEEL")
        if supplied:
            payload = Path(supplied).read_bytes()
        else:
            with urlopen(URL, timeout=20) as response:  # noqa: S310, RUF100 - fixed HTTPS URL verified against the reviewed artifact digest; rule differs across Ruff releases.
                payload = response.read(MAX_BYTES + 1)
        if len(payload) > MAX_BYTES or hashlib.sha256(payload).hexdigest() != DIGEST:
            message = "Pinned wheel fixture digest mismatch"
            raise AssertionError(message)
        cls.wheel.write_bytes(payload)

    def check_mode(self, mode: str) -> None:
        with tempfile.TemporaryDirectory(prefix="phone-wheel-bundle-") as directory:
            root = Path(directory)
            bundle, ambient = root / "bundle", root / "ambient"
            bundle.mkdir()
            ambient.mkdir()
            for source in HOST.iterdir():
                if source.is_file() and source.suffix in {".py", ".json"}:
                    shutil.copy2(source, bundle / source.name)
            wheel = bundle / WHEEL
            if mode == "absent":
                pass
            elif mode == "corrupt":
                wheel.write_bytes(b"invalid-present-wheel")
            elif mode == "broken_symlink":
                wheel.symlink_to(root / "absent-wheel")
            else:
                shutil.copyfile(self.wheel, wheel)
            for flags in (("-I",), ("-I", "-S")):
                with self.subTest(mode=mode, flags=flags):
                    result = subprocess.run(  # noqa: S603 - exact interpreter and fixed isolated local probe.
                        [
                            sys.executable,
                            *flags,
                            "-c",
                            PROBE,
                            str(bundle / "ha-host-actions.py"),
                            mode,
                            str(ambient),
                        ],
                        cwd=ambient,
                        env={"PATH": os.defpath, "LANG": "C.UTF-8"},
                        capture_output=True,
                        text=True,
                        timeout=20,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr[-4000:])
                    receipt = json.loads(result.stdout)
                    self.assertTrue(receipt["isolated"])
                    self.assertTrue(receipt["path_restored"])
                    self.assertEqual(receipt["no_site"], "-S" in flags)

    def test_verified_adjacent_wheel_serves_readiness_and_connection(self) -> None:
        self.check_mode("valid")

    def test_corrupt_present_wheel_never_falls_back_to_ambient(self) -> None:
        self.check_mode("corrupt")

    def test_broken_present_wheel_never_falls_back_to_ambient(self) -> None:
        self.check_mode("broken_symlink")

    def test_foreign_cached_websocket_is_rejected(self) -> None:
        self.check_mode("websocket_collision")

    def test_foreign_cached_host_module_is_rejected(self) -> None:
        self.check_mode("host_collision")

    def test_missing_adjacent_wheel_never_uses_an_ambient_distribution(self) -> None:
        self.check_mode("absent")
