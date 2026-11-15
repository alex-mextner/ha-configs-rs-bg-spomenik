"""Keep manual identity and request deadlines through real bridge selection."""

# Existing test discovery uses unittest and nonpackage sibling imports.
# ruff: noqa: PT009, PT027, INP001
import importlib.util
import tempfile
import unittest
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
LARGE_VIDEO = 60 * 1024**2


class PlaybackBoundaryTests(unittest.TestCase):
    """Playback cannot change download scope or open after its caller expired."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "host_playback_boundaries", ROOT / "scripts/host/ha-host-actions.py"
        )
        cls.host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.host)

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="ha-play-boundary-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.download = self.root / "downloads"
        self.download.mkdir()
        self.catalog = self.host._media_module.MediaCatalog(
            self.root / "state",
            self.root / "library",
            self.root / "torrents",
            minimum_size=1,
        )
        self.controller = Mock(catalog=self.catalog)
        self.controller.add_local.side_effect = lambda paths, kind, **_options: (
            self.catalog.add_local(paths, kind)
        )

    def torrent(self, digest: str, torrent_id: int, title: str, completed: int) -> dict:
        path = self.download / (title + ".mkv")
        path.write_bytes(b"completed video")
        size = path.stat().st_size
        self.catalog.register_source({"hash": digest, "media_type": "movies"})
        return {
            "id": torrent_id,
            "hashString": digest,
            "name": title,
            "downloadDir": str(self.download),
            "doneDate": completed,
            "files": [{"name": path.name, "length": size, "bytesCompleted": size}],
            "fileStats": [{"wanted": True, "bytesCompleted": size}],
            "status": 6,
        }

    def playback_boundary(self) -> tuple[ExitStack, Mock]:
        stack = ExitStack()
        values = {
            "KODI_MEDIA_ENABLED": True,
            "_media_controller": Mock(return_value=self.controller),
            "_new_power_guard": Mock(return_value=Mock(expected_revision="fixture")),
            "ensure_kodi_library_setup": Mock(return_value={}),
            "start_kodi": Mock(return_value={"kodi": "already_running"}),
            "wait_for_kodi_jsonrpc": Mock(return_value={}),
            "_confirm_media_play": Mock(return_value={"kodi": "playing"}),
        }
        audit_name = "_media_audit" if hasattr(self.host, "_media_audit") else "_audit"
        values[audit_name] = Mock()
        for name, value in values.items():
            stack.enter_context(patch.object(self.host, name, value))
        native = stack.enter_context(
            patch.object(self.host, "_media_rpc", return_value="OK")
        )
        return stack, native

    def test_manual_torrent_id_cannot_select_newer_neighbour(self) -> None:
        first = self.torrent("a" * 40, 7, "First.2020", 100)
        second = self.torrent("b" * 40, 8, "Second.2021", 200)
        self.catalog.ingest([first, second], now=200)
        stack, _native = self.playback_boundary()
        with (
            stack,
            patch.object(
                self.host, "transmission_torrents", return_value=[first, second]
            ),
            patch.object(
                self.host, "kodi_media_play", return_value={"kodi": "playing"}
            ) as play,
        ):
            self.host.kodi_play_path({"path": str(self.download), "id": 7})
        self.assertEqual(play.call_args.args[0]["torrent_hash"], "a" * 40)
        self.assertEqual(play.call_args.args[0]["asset_id"], "a" * 40 + ":0")

    def test_unresolved_manual_id_never_falls_back_to_another_movie(self) -> None:
        first = self.torrent("a" * 40, 7, "First.2020", 100)
        self.catalog.ingest([first], now=100)
        stack, native = self.playback_boundary()
        with (
            stack,
            patch.object(self.host, "transmission_torrents", return_value=[first]),
            self.assertRaisesRegex(
                self.host.MediaError, "torrent_selection_unavailable"
            ),
        ):
            self.host.kodi_play_path({"path": str(self.download), "id": 99})
        native.assert_not_called()

    def test_slow_refresh_cannot_open_video_after_request_deadline(self) -> None:
        first = self.torrent("a" * 40, 7, "First.2020", 100)
        self.catalog.ingest([first], now=100)
        selected = self.catalog.select("movies")
        clock = [0.0]

        def slow_refresh(*_args: object, **_kwargs: object) -> dict:
            clock[0] += 80
            return {}

        self.controller.refresh.side_effect = slow_refresh
        self.controller.refresh_for_playback.side_effect = slow_refresh
        stack, native = self.playback_boundary()
        with (
            stack,
            patch.object(self.host.time, "monotonic", side_effect=lambda: clock[0]),
            self.assertRaisesRegex(self.host.MediaError, "playback_deadline_exceeded"),
        ):
            self.host.kodi_media_play(
                {
                    "content_key": selected["content_key"],
                    "torrent_hash": selected["torrent_hash"],
                    "asset_id": selected["asset_id"],
                    "expected_power_intent_revision": "fixture",
                }
            )
        native.assert_not_called()

    def test_playback_does_not_run_unrelated_download_watchdogs(self) -> None:
        first = self.torrent("a" * 40, 7, "First.2020", 100)
        pending = self.torrent("b" * 40, 8, "Show.S01E01", 0)
        epoch = "00000000-0000-0000-0000-000000000001:700:1000"
        pending.update(
            {
                "status": 4,
                "addedDate": 10,
                "_daemon_epoch": epoch,
                "_rpc_session": "fixture-session",
            }
        )
        pending["files"][0]["bytesCompleted"] = 0
        pending["fileStats"][0]["bytesCompleted"] = 0
        self.catalog.register_source(
            {
                "hash": pending["hashString"],
                "media_type": "series",
                "managed_queue": True,
                "start_after_setup": True,
                "creation_instance": {"id": 8, "daemon_epoch": epoch},
            }
        )
        snapshots = [first, pending]
        self.catalog.ingest(snapshots, now=100)
        selected = self.catalog.select("movies")
        media = self.host._media_module
        mutation = Mock(side_effect=AssertionError("playback mutated a download"))
        snapshot = Mock(return_value=snapshots)
        self.controller = media.MediaController(
            self.catalog,
            media.MediaServices(
                kodi_rpc=Mock(
                    side_effect=AssertionError("playback polled Kodi history")
                ),
                torrent_rpc=mutation,
                torrents=snapshot,
                kodi_running=lambda: False,
                audit=Mock(),
                torrent_rpc_bound=mutation,
                playback_torrents=snapshot,
            ),
        )
        self.addCleanup(self.controller.close)
        stack, native = self.playback_boundary()
        with (
            stack,
            patch("shutil.disk_usage", return_value=Mock(free=0)),
            patch.object(
                self.controller,
                "_emergency_guards",
                side_effect=AssertionError("playback ran download guards"),
            ),
        ):
            result = self.host.kodi_media_play(
                {
                    "content_key": selected["content_key"],
                    "torrent_hash": selected["torrent_hash"],
                    "asset_id": selected["asset_id"],
                    "expected_power_intent_revision": "fixture",
                }
            )
        self.assertEqual(result["kodi"], "playing")
        snapshot.assert_called_once_with()
        mutation.assert_not_called()
        self.assertEqual(pending["status"], 4)
        self.assertEqual(native.call_args.args[0], "Player.Open")

    def test_manual_unnumbered_episode_remains_explicitly_playable(self) -> None:
        path = self.download / "Series" / "Finale.mkv"
        path.parent.mkdir()
        with path.open("wb") as video:
            video.truncate(LARGE_VIDEO)
        stack, _native = self.playback_boundary()
        with (
            stack,
            patch.object(self.host, "transmission_torrents", return_value=[]),
            patch.object(
                self.host, "kodi_media_play", return_value={"kodi": "playing"}
            ) as play,
        ):
            self.host.kodi_play_path({"path": str(path), "media_type": "series"})
        self.assertTrue(play.call_args.kwargs["allow_ambiguous_local"])
        exact = self.catalog.select_exact(
            play.call_args.args[0]["content_key"],
            play.call_args.args[0]["torrent_hash"],
            play.call_args.args[0]["asset_id"],
            allow_ambiguous_local=True,
        )
        self.assertEqual(Path(exact["source_path"]), path)
        with self.assertRaisesRegex(self.host.MediaError, "no_completed_media"):
            self.catalog.select("series")

    def test_http_payload_cannot_enable_ambiguous_manual_bypass(self) -> None:
        path = self.download / "Series" / "Finale.mkv"
        path.parent.mkdir()
        with path.open("wb") as video:
            video.truncate(LARGE_VIDEO)
        self.catalog.add_local([path], "series")
        selected = self.catalog.select_manual_file(path)
        stack, native = self.playback_boundary()
        with stack, self.assertRaises(self.host.MediaError):
            self.host.kodi_media_play(
                {
                    "content_key": selected["content_key"],
                    "torrent_hash": selected["torrent_hash"],
                    "asset_id": selected["asset_id"],
                    "expected_power_intent_revision": "fixture",
                    "allow_ambiguous_local": True,
                }
            )
        native.assert_not_called()

    def legacy_playback_boundary(
        self, *, start_delay: float, readiness_delay: float
    ) -> tuple[ExitStack, Mock, list[float], Mock, list[float], Path]:
        path = self.download / "Legacy.2020.mkv"
        path.write_bytes(b"fixture video")
        clock, opened = [0.0], []

        def start(*, cancellation_check: Callable[[], None] | None = None) -> dict:
            clock[0] += start_delay
            if cancellation_check:
                cancellation_check()
            return {"kodi": "already_running"}

        def ready(*, timeout: float) -> dict:
            self.assertGreater(timeout, 0)
            clock[0] += readiness_delay
            return {"name": "Kodi"}

        def rpc(method: str, params: dict) -> object:
            if method == "Player.Open":
                opened.append(clock[0])
                self.assertEqual(params["item"]["file"], str(path))
                return "OK"
            if method == "Player.GetActivePlayers":
                return [{"playerid": 1, "type": "video"}]
            self.assertEqual(method, "Player.GetItem")
            return {"item": {"file": str(path)}}

        stack, native = self.playback_boundary()
        stack.enter_context(patch.object(self.host, "KODI_MEDIA_ENABLED", new=False))
        stack.enter_context(
            patch.object(
                self.host, "_legacy_play_candidates", return_value=(path, "movies")
            )
        )
        stack.enter_context(patch.object(self.host, "start_kodi", side_effect=start))
        readiness = stack.enter_context(
            patch.object(self.host, "wait_for_kodi_jsonrpc", side_effect=ready)
        )
        stack.enter_context(
            patch.object(self.host.time, "monotonic", side_effect=lambda: clock[0])
        )
        stack.enter_context(
            patch.object(
                self.host.time,
                "sleep",
                side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay),
            )
        )
        native.side_effect = rpc
        return stack, native, clock, readiness, opened, path

    def test_legacy_slow_start_cannot_open_after_request_deadline(self) -> None:
        stack, native, _clock, readiness, opened, path = self.legacy_playback_boundary(
            start_delay=30, readiness_delay=8
        )
        with (
            stack,
            self.assertRaisesRegex(self.host.MediaError, "playback_deadline_exceeded"),
        ):
            self.host.kodi_play_path({"path": str(path), "media_type": "movies"})
        readiness.assert_not_called()
        native.assert_not_called()
        self.assertEqual(opened, [])

    def test_legacy_slow_readiness_cannot_open_after_request_deadline(self) -> None:
        stack, native, _clock, readiness, opened, path = self.legacy_playback_boundary(
            start_delay=8, readiness_delay=30
        )
        with (
            stack,
            self.assertRaisesRegex(self.host.MediaError, "playback_deadline_exceeded"),
        ):
            self.host.kodi_play_path({"path": str(path), "media_type": "movies"})
        readiness.assert_called_once_with(timeout=17.0)
        native.assert_not_called()
        self.assertEqual(opened, [])

    def test_legacy_ready_playback_retains_original_request_budget(self) -> None:
        stack, _native, _clock, readiness, opened, path = self.legacy_playback_boundary(
            start_delay=2, readiness_delay=1
        )
        with stack:
            result = self.host.kodi_play_path(
                {"path": str(path), "media_type": "movies"}
            )
        readiness.assert_called_once_with(timeout=23.0)
        self.assertEqual(result["kodi"], "playing")
        self.assertEqual(result["selected_file"], str(path))
        self.assertEqual(opened, [3.0])

    def test_cached_manual_play_refreshes_once_with_six_second_snapshot(self) -> None:
        """A ready exact torrent leaves its fresh check inside the request budget."""
        first = self.torrent("a" * 40, 7, "First.2020", 100)
        self.catalog.ingest([first], now=100)
        clock = [0.0]

        def refresh(_deadline: float) -> dict:
            clock[0] += 6
            self.catalog.ingest([first], now=100)
            return {}

        self.controller.refresh_for_playback.side_effect = refresh
        stack, native = self.playback_boundary()
        with (
            stack,
            patch.object(self.host.time, "monotonic", side_effect=lambda: clock[0]),
        ):
            result = self.host.kodi_play_path(
                {"path": str(self.download), "torrent_hash": "a" * 40}
            )
        self.assertEqual(result["kodi"], "playing")
        self.assertEqual(self.controller.refresh_for_playback.call_count, 1)
        self.assertEqual(clock[0], 6)
        self.assertEqual(native.call_args.args[0], "Player.Open")

    def test_uncached_torrent_keeps_initial_refresh_and_exact_hash(self) -> None:
        """A ready neighbour cannot make an unknown requested hash skip discovery."""
        first = self.torrent("a" * 40, 7, "First.2020", 100)
        second = self.torrent("b" * 40, 8, "Second.2021", 200)
        self.catalog.ingest([second], now=200)

        def refresh(_deadline: float) -> dict:
            self.catalog.ingest([first, second], now=200)
            return {}

        self.controller.refresh_for_playback.side_effect = refresh
        stack, native = self.playback_boundary()
        with stack:
            result = self.host.kodi_play_path(
                {"path": str(self.download), "torrent_hash": "a" * 40}
            )
        self.assertEqual(result["kodi"], "playing")
        self.assertEqual(self.controller.refresh_for_playback.call_count, 2)
        selected = self.catalog.select("movies", torrent_hash="a" * 40)
        self.assertEqual(
            native.call_args.args[1]["item"]["file"], selected["library_path"]
        )

    def test_incomplete_cache_keeps_initial_refresh(self) -> None:
        """Known but incomplete metadata still gets a discovery refresh."""
        first = self.torrent("a" * 40, 7, "First.2020", 100)
        first["files"][0]["bytesCompleted"] = 0
        first["fileStats"][0]["bytesCompleted"] = 0
        first["status"] = 4
        self.catalog.ingest([first], now=100)

        def refresh(_deadline: float) -> dict:
            length = first["files"][0]["length"]
            first["files"][0]["bytesCompleted"] = length
            first["fileStats"][0]["bytesCompleted"] = length
            first["status"] = 6
            self.catalog.ingest([first], now=100)
            return {}

        self.controller.refresh_for_playback.side_effect = refresh
        stack, native = self.playback_boundary()
        with stack:
            result = self.host.kodi_play_path(
                {"path": str(self.download), "torrent_hash": "a" * 40}
            )
        self.assertEqual(result["kodi"], "playing")
        self.assertEqual(self.controller.refresh_for_playback.call_count, 2)
        self.assertEqual(native.call_args.args[0], "Player.Open")

    def test_final_refresh_rejects_file_that_became_incomplete(self) -> None:
        """Skipping discovery never skips the fresh post-start completion check."""
        first = self.torrent("a" * 40, 7, "First.2020", 100)
        self.catalog.ingest([first], now=100)

        def refresh(_deadline: float) -> dict:
            first["files"][0]["bytesCompleted"] = 0
            first["fileStats"][0]["bytesCompleted"] = 0
            first["status"] = 4
            self.catalog.ingest([first], now=101)
            return {}

        self.controller.refresh_for_playback.side_effect = refresh
        stack, native = self.playback_boundary()
        with (
            stack,
            self.assertRaisesRegex(self.host.MediaError, "media_file_unavailable"),
        ):
            self.host.kodi_play_path(
                {"path": str(self.download), "torrent_hash": "a" * 40}
            )
        self.assertEqual(self.controller.refresh_for_playback.call_count, 1)
        native.assert_not_called()

    def test_final_refresh_rejects_replacement_at_selected_path(self) -> None:
        """A new incomplete torrent at the same path cannot reuse the cached asset."""
        first = self.torrent("a" * 40, 7, "First.2020", 100)
        self.catalog.ingest([first], now=100)
        replacement = self.torrent("b" * 40, 8, "Replacement.2021", 200)
        replacement["files"][0]["name"] = first["files"][0]["name"]
        replacement["files"][0]["bytesCompleted"] = 0
        replacement["fileStats"][0]["bytesCompleted"] = 0
        replacement["status"] = 4

        def refresh(_deadline: float) -> dict:
            self.catalog.ingest([first, replacement], now=200)
            return {}

        self.controller.refresh_for_playback.side_effect = refresh
        stack, native = self.playback_boundary()
        with (
            stack,
            self.assertRaisesRegex(self.host.MediaError, "media_file_unavailable"),
        ):
            self.host.kodi_play_path(
                {"path": str(self.download), "torrent_hash": "a" * 40}
            )
        self.assertEqual(self.controller.refresh_for_playback.call_count, 1)
        native.assert_not_called()

    def test_durable_ambiguous_manual_file_skips_initial_refresh(self) -> None:
        """Only an already registered explicit file can use the manual cache path."""
        path = self.download / "Series" / "Finale.mkv"
        path.parent.mkdir()
        path.write_bytes(b"local complete video")
        self.catalog.add_local([path], "series")
        stack, native = self.playback_boundary()
        with stack:
            result = self.host.kodi_play_path(
                {"path": str(path), "media_type": "series"}
            )
        self.assertEqual(result["kodi"], "playing")
        self.assertEqual(self.controller.refresh_for_playback.call_count, 1)
        self.assertEqual(native.call_args.args[0], "Player.Open")

    def test_ready_cache_probe_preserves_unexpected_control_error(self) -> None:
        """A closed writer cannot be converted into a refresh or local registration."""
        first = self.torrent("a" * 40, 7, "First.2020", 100)
        self.catalog.ingest([first], now=100)
        stack, native = self.playback_boundary()
        with (
            stack,
            patch.object(
                self.catalog,
                "select",
                side_effect=self.host.MediaError("media_controller_closed"),
            ),
            self.assertRaisesRegex(self.host.MediaError, "media_controller_closed"),
        ):
            self.host.kodi_play_path(
                {"path": str(self.download), "torrent_hash": "a" * 40}
            )
        self.controller.refresh_for_playback.assert_not_called()
        self.controller.add_local.assert_not_called()
        native.assert_not_called()

    def start_probe_boundary(self, *, canceled: bool, expired: bool) -> tuple[int, int]:
        """Exercise the real start helper with a canceled blocking status response."""
        first = self.torrent("a" * 40, 7, "First.2020", 100)
        self.catalog.ingest([first], now=100)
        selected = self.catalog.select("movies")
        revision = "f4a4e811aa2e4678a8d76180202d5c33:7"
        clock = [0.0]
        state = {
            "media_player.projector": {
                "state": "idle",
                "attributes": {
                    "power_intent_revision": revision,
                    "last_power_intent": True,
                    "power_sync_target": None,
                    "power_sync_error": None,
                },
            },
            "binary_sensor.projector_hdmi_connected": {"state": "on"},
        }
        guard = self.host._power_module.ProjectorPowerGuard(
            revision, state_reader=lambda entity: state[entity]
        )
        starts = []

        def run(arguments: list[str], *, timeout: int) -> Mock:
            if arguments[:3] == ["systemctl", "is-active", "--quiet"]:
                self.assertEqual(timeout, 3)
                if canceled:
                    state["media_player.projector"]["state"] = "off"
                    state["media_player.projector"]["attributes"].update(
                        power_intent_revision="f4a4e811aa2e4678a8d76180202d5c33:8",
                        last_power_intent=False,
                    )
                    state["binary_sensor.projector_hdmi_connected"]["state"] = "off"
                if expired:
                    clock[0] = 3
                return Mock(returncode=3, stderr="")
            self.assertEqual(
                arguments,
                ["sudo", "-n", "systemctl", "start", "--no-block", self.host.KODI_UNIT],
            )
            self.assertEqual(timeout, 10)
            starts.append(arguments)
            return Mock(returncode=0, stderr="")

        actual_start = self.host.start_kodi
        stack, native = self.playback_boundary()
        with (
            stack,
            patch.object(self.host, "start_kodi", actual_start),
            patch.object(self.host, "run", side_effect=run),
            patch.object(self.host, "_new_power_guard", return_value=guard),
            patch.object(self.host.time, "monotonic", side_effect=lambda: clock[0]),
        ):
            payload = {
                "content_key": selected["content_key"],
                "torrent_hash": selected["torrent_hash"],
                "asset_id": selected["asset_id"],
                "expected_power_intent_revision": revision,
            }
            if canceled or expired:
                with self.assertRaises(self.host.MediaError):
                    self.host.kodi_media_play(payload, deadline=2 if expired else 60)
            else:
                result = self.host.kodi_media_play(payload)
                self.assertEqual(result["kodi"], "playing")
        return len(starts), native.call_count

    def test_off_during_status_probe_prevents_start_dispatch(self) -> None:
        """The last intent read happens after the blocking status probe."""
        self.assertEqual(
            self.start_probe_boundary(canceled=True, expired=False), (0, 0)
        )

    def test_expired_status_probe_prevents_start_dispatch(self) -> None:
        """An expired request cannot dispatch a systemd start."""
        self.assertEqual(
            self.start_probe_boundary(canceled=False, expired=True), (0, 0)
        )

    def test_unchanged_status_probe_still_starts_exact_playback(self) -> None:
        """The optional guard preserves an authorized normal start."""
        self.assertEqual(
            self.start_probe_boundary(canceled=False, expired=False), (1, 1)
        )

    def test_manual_path_preserves_its_supplied_deadline_across_two_refreshes(
        self,
    ) -> None:
        """An uncached caller's 25-second budget is not reset by the play helper."""
        first = self.torrent("a" * 40, 7, "First.2020", 100)
        clock = [100.0]
        observed_deadlines = []
        delays = iter((10, 20))

        def refresh(deadline: float) -> dict:
            observed_deadlines.append(deadline)
            clock[0] += next(delays)
            self.catalog.ingest([first], now=100)
            return {}

        self.controller.refresh_for_playback.side_effect = refresh
        stack, native = self.playback_boundary()
        with (
            stack,
            patch.object(self.host.time, "monotonic", side_effect=lambda: clock[0]),
            self.assertRaisesRegex(self.host.MediaError, "playback_deadline_exceeded"),
        ):
            self.host.kodi_play_path(
                {"path": str(self.download), "torrent_hash": "a" * 40}
            )
        self.assertEqual(observed_deadlines, [125.0, 125.0])
        self.assertEqual(clock[0], 130.0)
        native.assert_not_called()


if __name__ == "__main__":
    unittest.main()
