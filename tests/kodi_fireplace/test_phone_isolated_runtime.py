# Copyright (C) 2026 alex-mextner
"""Exercise both real entry points under the deployed isolated interpreter."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

HOST = Path(__file__).resolve().parents[2] / "scripts/host"

PROBE = textwrap.dedent(
    """
    import importlib.util
    import json
    import socket
    import subprocess
    import sys
    import threading
    import urllib.request
    from pathlib import Path
    from unittest.mock import patch

    source = Path(sys.argv[1]).resolve()
    private_home = Path(sys.argv[2])
    original_path = list(sys.path)
    spec = importlib.util.spec_from_file_location("isolated_household_entry", source)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    with (
        patch.object(Path, "home", return_value=private_home),
        patch.object(subprocess, "run", side_effect=AssertionError("actor during import")),
        patch.object(subprocess, "Popen", side_effect=AssertionError("child during import")),
        patch.object(urllib.request, "urlopen", side_effect=AssertionError("network during import")),
        patch.object(socket, "create_connection", side_effect=AssertionError("socket during import")),
        patch.object(threading.Thread, "start", side_effect=AssertionError("thread during import")),
    ):
        spec.loader.exec_module(module)
        if source.name == "ha-host-actions.py":
            required = {
                ("POST", "/kodi/cast"),
                ("POST", "/kodi/airplay"),
                ("POST", "/kodi/cast/event"),
                ("GET", "/kodi/cast/manifest"),
                ("GET", "/kodi/cast/capabilities"),
            }
            assert required <= module.ROUTES.keys(), "phone routes missing"
            assert module.ROUTES[("GET", "/kodi/cast/capabilities")]() == {
                "protocol": 1, "ready": False
            }
        else:
            assert callable(module.main)
    assert sys.path == original_path, "bootstrap leaked a search path"
    local_modules = [
        value for name, value in sys.modules.items()
        if name.startswith(("ha_host_", "ha_kodi_", "ha_youtube_"))
        and getattr(value, "__file__", None)
    ]
    assert local_modules, "trusted sibling modules were not loaded"
    assert all(Path(value.__file__).resolve().parent == source.parent for value in local_modules)
    print(json.dumps({"isolated": bool(sys.flags.isolated), "no_site": bool(sys.flags.no_site),
                      "entry": source.name, "trusted_modules": len(local_modules),
                      "path_restored": True}))
    """
)


class IsolatedPhoneEntryTests(unittest.TestCase):
    """Do not grant the child an import path that the installed service lacks."""

    def check_entry(self, name: str) -> None:
        with tempfile.TemporaryDirectory(prefix="phone-isolated-entry-") as directory:
            cwd = Path(directory)
            (cwd / "ha_host_media.py").write_text(
                'raise AssertionError("untrusted cwd module imported")\n'
            )
            for flags in (("-I",), ("-I", "-S")):
                with self.subTest(flags=flags):
                    result = subprocess.run(  # noqa: S603 - exact interpreter, fixed entry names, and fixture arguments.
                        [
                            sys.executable,
                            *flags,
                            "-c",
                            PROBE,
                            str(HOST / name),
                            str(cwd),
                        ],
                        cwd=cwd,
                        env={"PATH": os.defpath, "LANG": "C.UTF-8"},
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr[-4000:])
                    receipt = json.loads(result.stdout)
                    self.assertTrue(receipt["isolated"])
                    self.assertEqual(receipt["no_site"], "-S" in flags)
                    self.assertEqual(receipt["entry"], name)
                    self.assertTrue(receipt["path_restored"])
                    self.assertGreater(receipt["trusted_modules"], 0)

    def test_host_entry_loads_without_ambient_sibling_path(self) -> None:
        self.check_entry("ha-host-actions.py")

    def test_receiver_entry_loads_without_ambient_sibling_path(self) -> None:
        self.check_entry("ha_youtube_cast_service.py")

    def test_prepare_entry_loads_without_ambient_sibling_path(self) -> None:
        self.check_entry("ha_youtube_cast_prepare.py")
