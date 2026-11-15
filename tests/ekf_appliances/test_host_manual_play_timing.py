"""Keep a manual play request within its time and original power intent."""

# Preserve the repository's unittest discovery and native assertions.
# ruff: noqa: PT009, PT027, INP001
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
import urllib.error
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

if TYPE_CHECKING:
    from collections.abc import Iterator

ROOT = Path(__file__).resolve().parents[2]
VIDEO_SIZE = 60 * 1024**2
EPOCH = "11111111-1111-1111-1111-111111111111:123:456"


class ManualPlaybackTimingTests(unittest.TestCase):
    """Exercise real bridge, controller and transport with native boundaries held."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "host_manual_timing", ROOT / "scripts/host/ha-host-actions.py"
        )
        cls.host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.host)

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="ha-manual-timing-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.video = self.root / "Movie.2020.mkv"
        with self.video.open("wb") as video:
            video.truncate(VIDEO_SIZE)
        self.clock = [0.0]
        self.revision = ["fixture:1"]
        self.opened: list[dict[str, Any]] = []
        self.timeouts: list[float] = []
        self.native = Mock(side_effect=self.native_rpc)

    def native_rpc(self, method: str, params: dict) -> Any:
        self.clock[0] += 0.01
        if method == "Player.Open":
            self.opened.append(params)
            return "OK"
        if method == "Player.GetActivePlayers":
            return [{"playerid": 1, "type": "video"}] if self.opened else []
        if method == "Player.GetItem":
            return {"item": {"file": self.opened[-1]["item"]["file"]}}
        message = "unexpected_native_method"
        raise AssertionError(message)

    def power_state(self, entity: str) -> dict:
        if entity == "binary_sensor.projector_hdmi_connected":
            return {"state": "on"}
        return {
            "state": "on",
            "attributes": {
                "power_intent_revision": self.revision[0],
                "last_power_intent": True,
                "power_sync_target": None,
                "power_sync_error": None,
            },
        }

    def guard(self, expected: object = None, *, current: bool = False) -> Any:
        guard_type = self.host._power_module.ProjectorPowerGuard
        if current:
            return guard_type.current(state_reader=self.power_state)
        return guard_type(expected, state_reader=self.power_state)

    def elapsed_timeout(self, request, timeout: float, **_kwargs: object) -> None:
        body = json.loads(request.data)
        self.assertEqual(body["method"], "torrent-get")
        self.timeouts.append(timeout)
        self.clock[0] += timeout + 0.03
        message = "native_transport_timeout"
        raise TimeoutError(message)

    def seed(self, catalog) -> dict:
        torrent = {
            "id": 7,
            "hashString": "a" * 40,
            "name": self.video.name,
            "downloadDir": str(self.root),
            "doneDate": 100,
            "addedDate": 90,
            "files": [
                {
                    "name": self.video.name,
                    "length": VIDEO_SIZE,
                    "bytesCompleted": VIDEO_SIZE,
                }
            ],
            "fileStats": [{"wanted": True, "bytesCompleted": VIDEO_SIZE}],
            "status": 6,
        }
        catalog.register_source({"hash": "a" * 40, "media_type": "movies"})
        catalog.ingest([torrent], now=100)
        return torrent

    @contextmanager
    def boundaries(self, *, enabled: bool, ready: bool = True) -> Iterator[Any]:
        host = self.host
        with ExitStack() as stack:
            stack.enter_context(
                patch.dict(
                    "os.environ",
                    {
                        "KODI_MEDIA_STATE_DIR": str(self.root / "state"),
                        "TRANSMISSION_TORRENT_DIR": str(self.root / "metainfo"),
                    },
                )
            )
            values = {
                "KODI_LIBRARY_DIR": self.root / "library",
                "KODI_MEDIA_ENABLED": enabled,
                "_MEDIA": None,
                "_new_power_guard": self.guard,
                "_media_rpc": self.native,
                "kodi_running": Mock(return_value=True),
                "ensure_kodi_library_setup": Mock(return_value={}),
                "start_kodi": Mock(return_value={"kodi": "already_running"}),
                "wait_for_kodi_jsonrpc": Mock(return_value={}),
                "_transmission_daemon_epoch": Mock(return_value=EPOCH),
            }
            audit = "_media_audit" if hasattr(host, "_media_audit") else "_audit"
            values[audit] = Mock()
            for name, value in values.items():
                stack.enter_context(patch.object(host, name, value))
            stack.enter_context(
                patch.object(host.time, "monotonic", side_effect=lambda: self.clock[0])
            )
            stack.enter_context(
                patch.object(
                    host._media_module._torrent_module,
                    "_transmission_response",
                    side_effect=self.elapsed_timeout,
                )
            )
            stack.enter_context(
                patch.object(
                    host.urllib.request,
                    "build_opener",
                    side_effect=AssertionError("unexpected_network"),
                )
            )
            stack.enter_context(
                patch.object(
                    host.subprocess,
                    "run",
                    side_effect=AssertionError("unexpected_native_process"),
                )
            )
            controller = host._media_controller() if enabled else None
            if controller is not None and ready:
                self.seed(controller.catalog)
            try:
                yield controller
            finally:
                if controller is not None:
                    controller.close()

    def assert_timed_play(self, *, enabled: bool) -> None:
        with self.boundaries(enabled=enabled):
            result = self.host.kodi_play_path({"path": str(self.video)})
        self.assertEqual(result["kodi"], "playing")
        self.assertEqual(len(self.opened), 1)
        self.assertEqual(len(self.timeouts), 1)
        self.assertLessEqual(self.timeouts[0], 5)
        self.assertLess(self.clock[0], 10)
        self.assertEqual(self.native.call_args.args[0], "Player.GetItem")

    def test_cached_play_survives_full_optional_transport_timeout(self) -> None:
        self.assert_timed_play(enabled=True)

    def test_legacy_play_survives_full_optional_transport_timeout(self) -> None:
        self.assert_timed_play(enabled=False)

    def test_uncached_local_file_survives_both_optional_transport_timeouts(
        self,
    ) -> None:
        with self.boundaries(enabled=True, ready=False):
            result = self.host.kodi_play_path({"path": str(self.video)})
        self.assertEqual(result["kodi"], "playing")
        self.assertEqual(len(self.opened), 1)
        self.assertEqual(len(self.timeouts), 2)
        self.assertTrue(all(timeout <= 5 for timeout in self.timeouts))
        self.assertLess(self.clock[0], 10)

    def test_manual_request_cannot_adopt_revision_changed_during_refresh(self) -> None:
        with self.boundaries(enabled=True, ready=False) as controller:

            def refresh(*_args: object, **_kwargs: object) -> dict:
                self.seed(controller.catalog)
                self.revision[0] = "fixture:3"
                return {}

            with (
                patch.object(controller, "refresh_for_playback", side_effect=refresh),
                self.assertRaisesRegex(self.host.MediaError, "power_intent_changed"),
            ):
                self.host.kodi_play_path({"path": str(self.video)})
            self.host.start_kodi.assert_not_called()
        self.assertEqual(self.opened, [])
        self.native.assert_not_called()

    def test_regular_background_snapshot_retains_native_transport_timeout(self) -> None:
        with (
            self.boundaries(enabled=True),
            self.assertRaisesRegex(TimeoutError, "native_transport_timeout"),
        ):
            self.host.transmission_media_torrents()
        self.assertEqual(self.timeouts, [10.0])

    def test_fresh_snapshot_still_rejects_newly_incomplete_cached_file(self) -> None:
        with self.boundaries(enabled=True) as controller:
            torrent = self.seed(controller.catalog)
            torrent["files"][0]["bytesCompleted"] = 0
            torrent["fileStats"][0]["bytesCompleted"] = 0
            torrent["_rpc_session"] = "fixture-session"

            with (
                patch.object(
                    self.host._media_module._torrent_module,
                    "_transmission_response",
                    return_value={
                        "result": "success",
                        "arguments": {"torrents": [torrent]},
                        "_rpc_session": "fixture-session",
                    },
                ),
                patch.object(
                    self.host, "transmission_torrents", return_value=[torrent]
                ),
                self.assertRaisesRegex(self.host.MediaError, "media_file_unavailable"),
            ):
                self.host.kodi_play_path({"path": str(self.video)})
        self.assertEqual(self.opened, [])
        self.native.assert_not_called()

    def test_legacy_id_handshake_shares_the_remaining_request_budget(self) -> None:
        """Both CSRF attempts fit the lookup budget and cannot trigger power."""

        def near_deadline_guard(*args: object, **kwargs: object) -> Any:
            guard = self.guard(*args, **kwargs)
            self.clock[0] = 24.8
            return guard

        def handshake(request: Any, timeout: float, **_kwargs: object) -> dict:
            self.assertEqual(json.loads(request.data)["method"], "torrent-get")
            self.timeouts.append(timeout)
            self.clock[0] += timeout + 0.001
            if len(self.timeouts) == 1:
                raise urllib.error.HTTPError(
                    request.full_url,
                    409,
                    "native CSRF handshake",
                    {"X-Transmission-Session-Id": "fixture-session"},
                    None,
                )
            return {"result": "success", "arguments": {"torrents": [torrent]}}

        with self.boundaries(enabled=True) as controller:
            torrent = self.seed(controller.catalog)
            with (
                patch.object(
                    self.host, "_new_power_guard", side_effect=near_deadline_guard
                ),
                patch.object(
                    self.host._media_module._torrent_module,
                    "_transmission_response",
                    side_effect=handshake,
                ),
                self.assertRaisesRegex(
                    self.host.MediaError, "playback_deadline_exceeded"
                ),
            ):
                self.host.kodi_play_path({"path": str(self.video), "torrent_id": 7})
            self.host.start_kodi.assert_not_called()
            self.host.ensure_kodi_library_setup.assert_not_called()
        self.assertEqual(len(self.timeouts), 2)
        for timeout in self.timeouts:
            self.assertAlmostEqual(timeout, 0.1)
        self.native.assert_not_called()
        self.assertEqual(self.opened, [])


if __name__ == "__main__":
    unittest.main()
