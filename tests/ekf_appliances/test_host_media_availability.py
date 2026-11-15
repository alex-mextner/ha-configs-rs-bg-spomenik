"""Cached local playback and strict daemon ownership errors remain distinct."""

# Preserve nonpackage pytest/unittest discovery and real unittest assertions.
# ruff: noqa: PT009, PT027, INP001
from __future__ import annotations

import importlib.util
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NoReturn
from unittest.mock import patch

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]


def load(folder, name) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, folder / "ha-host-actions.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TransmissionAvailabilityTests(unittest.TestCase):
    """Allow cached completed assets only for genuine daemon unavailability."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.candidate = load(ROOT / "scripts/host", "host_availability_cases")

    def setup_catalog(
        self, host
    ) -> tuple[Any, Any, dict[str, Any], dict[str, Any], list[Any]]:
        temporary = tempfile.TemporaryDirectory(prefix="ha-media-catalog-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        download = root / "downloads"
        download.mkdir()
        video = download / "Movie.2020.mkv"
        video.write_bytes(b"v" * 1024)
        catalog = host._media_module.MediaCatalog(
            root / "state", root / "library", root / "torrents", minimum_size=1
        )
        torrent = {
            "id": 7,
            "hashString": "a" * 40,
            "name": "Movie.2020",
            "downloadDir": str(download),
            "doneDate": 100,
            "addedDate": 90,
            "files": [{"name": video.name, "length": 1024, "bytesCompleted": 1024}],
            "fileStats": [{"wanted": True, "bytesCompleted": 1024}],
            "status": 6,
        }
        catalog.register_source({"hash": "a" * 40, "media_type": "movies"})
        catalog.ingest([torrent], now=100)
        selected = catalog.select("movies")
        calls = []

        def forbidden(*args: object, **kwargs: object) -> NoReturn:
            calls.append((args, kwargs))
            message = "unexpected_native_action"
            raise AssertionError(message)

        services = host._media_module.MediaServices(
            forbidden,
            host.transmission_rpc,
            host.transmission_media_torrents,
            lambda: False,
            lambda *_args, **_kwargs: None,
            host.transmission_bound_rpc,
        )
        controller = host._media_module.MediaController(catalog, services)
        return (catalog, controller, selected, torrent, calls)

    def unavailable_refresh(
        self, host, controller, *, pid=0, command_error=None
    ) -> int:
        audit = "_media_audit" if hasattr(host, "_media_audit") else "_audit"
        result = subprocess.CompletedProcess([], 0, str(pid) + "\n", "")
        with (
            patch.object(
                host.subprocess, "run", return_value=result, side_effect=command_error
            ) as command,
            patch.object(
                host.urllib.request,
                "urlopen",
                side_effect=AssertionError("network_forbidden"),
            ) as opened,
            patch.object(
                host.urllib.request,
                "build_opener",
                side_effect=AssertionError("network_forbidden"),
            ) as built,
            patch.object(host, audit),
        ):
            try:
                host._refresh_for_play(controller, deadline=time.monotonic() + 30)
            finally:
                opened.assert_not_called()
                built.assert_not_called()
        return command.call_count

    def assert_exact(self, catalog, selected) -> None:
        actual = catalog.select_exact(
            selected["content_key"], selected["torrent_hash"], selected["asset_id"]
        )
        self.assertEqual(actual["asset_id"], selected["asset_id"])
        self.assertEqual(actual["source_path"], selected["source_path"])

    def test_candidate_cached_complete_movie_survives_stopped_daemon(self) -> None:
        catalog, controller, selected, _torrent, calls = self.setup_catalog(
            self.candidate
        )
        before = catalog.path.read_bytes()
        self.assertEqual(self.unavailable_refresh(self.candidate, controller), 1)
        self.assert_exact(catalog, selected)
        self.assertEqual(catalog.path.read_bytes(), before)
        self.assertEqual(calls, [])

    def test_candidate_unavailable_systemctl_keeps_cached_complete_movie(self) -> None:
        catalog, controller, selected, _torrent, calls = self.setup_catalog(
            self.candidate
        )
        before = catalog.path.read_bytes()
        error = subprocess.CalledProcessError(1, ["fixture-systemctl"])
        self.unavailable_refresh(self.candidate, controller, command_error=error)
        self.assert_exact(catalog, selected)
        self.assertEqual(catalog.path.read_bytes(), before)
        self.assertEqual(calls, [])

    def test_candidate_real_owner_executable_and_endpoint_guards_stay_fatal(
        self,
    ) -> None:
        _catalog, controller, _selected, _torrent, calls = self.setup_catalog(
            self.candidate
        )
        for pid, error in (
            (-1, "transmission_daemon_owner_mismatch"),
            (os.getpid(), "transmission_daemon_executable_mismatch"),
        ):
            with (
                self.subTest(error=error),
                self.assertRaisesRegex(self.candidate.MediaError, "^" + error + "$"),
            ):
                self.unavailable_refresh(self.candidate, controller, pid=pid)
        with (
            patch.object(
                self.candidate,
                "TRANSMISSION_RPC_URL",
                "http://example.invalid:9091/transmission/rpc",
            ),
            self.assertRaisesRegex(
                self.candidate.MediaError, "^transmission_local_instance_required$"
            ),
        ):
            self.unavailable_refresh(self.candidate, controller)
        self.assertEqual(calls, [])

    def test_candidate_foreign_uid_is_rejected_before_network(self) -> None:
        _catalog, controller, _selected, _torrent, calls = self.setup_catalog(
            self.candidate
        )
        pid = 424242
        with (
            patch.object(
                Path,
                "stat",
                autospec=True,
                return_value=SimpleNamespace(st_uid=os.getuid() + 1),
            ) as process_stat,
            self.assertRaisesRegex(
                self.candidate.MediaError, "^transmission_daemon_owner_mismatch$"
            ),
        ):
            self.unavailable_refresh(self.candidate, controller, pid=pid)
        process_stat.assert_called_once_with(Path("/proc") / str(pid))
        self.assertEqual(calls, [])

    def test_candidate_control_failures_stay_fatal(self) -> None:
        _catalog, controller, _selected, _torrent, calls = self.setup_catalog(
            self.candidate
        )
        for label in (
            "transmission_daemon_changed",
            "transmission_session_changed",
            "transmission_session_unavailable",
            "playback_deadline_exceeded",
            "media_controller_closed",
        ):
            with (
                self.subTest(label=label),
                patch.object(
                    controller,
                    "refresh_for_playback",
                    side_effect=self.candidate.MediaError(label),
                ),
                self.assertRaisesRegex(self.candidate.MediaError, "^" + label + "$"),
            ):
                self.candidate._refresh_for_play(
                    controller, deadline=time.monotonic() + 30
                )
        self.assertEqual(calls, [])

    def test_candidate_known_incomplete_preallocation_cannot_revive(self) -> None:
        catalog, controller, selected, torrent, calls = self.setup_catalog(
            self.candidate
        )
        torrent["files"][0]["bytesCompleted"] = 1
        torrent["fileStats"][0]["bytesCompleted"] = 1
        catalog.ingest([torrent], now=101)
        before = catalog.path.read_bytes()
        self.unavailable_refresh(self.candidate, controller)
        with self.assertRaisesRegex(
            self.candidate.MediaError, "^media_file_unavailable$"
        ):
            self.assert_exact(catalog, selected)
        self.assertEqual(catalog.path.read_bytes(), before)
        self.assertEqual(calls, [])

    def test_candidate_incomplete_replacement_cannot_reclaim_old_exact_asset(
        self,
    ) -> None:
        catalog, controller, selected, torrent, calls = self.setup_catalog(
            self.candidate
        )
        torrent.update(id=8, hashString="b" * 40, addedDate=101)
        torrent["files"][0]["bytesCompleted"] = 1
        torrent["fileStats"][0]["bytesCompleted"] = 1
        catalog.register_source({"hash": "b" * 40, "media_type": "movies"})
        catalog.ingest([torrent], now=102)
        before = catalog.path.read_bytes()
        self.unavailable_refresh(self.candidate, controller)
        with self.assertRaisesRegex(
            self.candidate.MediaError, "^media_file_unavailable$"
        ):
            self.assert_exact(catalog, selected)
        self.assertEqual(catalog.path.read_bytes(), before)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
