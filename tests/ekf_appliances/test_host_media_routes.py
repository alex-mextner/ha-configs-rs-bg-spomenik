# The repository runs these checks with stdlib unittest; preserve its assertions.
# Keep the existing nonpackage pytest/unittest sibling-import convention.
# ruff: noqa: INP001, PT009, PT027
"""Media endpoints and login evidence, using isolated callbacks only."""

import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import ANY, Mock, patch

ROOT = Path(__file__).resolve().parents[2]


class HostMediaRoutesTests(unittest.TestCase):
    """Isolated HostMediaRoutesTests test boundary."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "host_media_routes", ROOT / "scripts/host/ha-host-actions.py"
        )
        cls.host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.host)

    def test_competing_writer_refuses_before_catalogue_load(self) -> None:
        with (
            tempfile.TemporaryDirectory(prefix="ha-media-lease-route-") as folder,
            self.host._catalog_lock_module.CatalogWriterLease(folder),
            patch.dict(self.host.os.environ, {"KODI_MEDIA_STATE_DIR": folder}),
            patch.object(self.host, "KODI_MEDIA_ENABLED", new=True),
            patch.object(self.host, "_MEDIA", new=None),
            patch.object(self.host._media_module, "MediaCatalog") as catalog,
            self.assertRaisesRegex(self.host.MediaError, "^catalog_in_use$"),
        ):
            try:
                self.host._media_controller()
            finally:
                catalog.assert_not_called()

    def test_failed_construction_releases_its_writer_lease(self) -> None:
        for phase in ("catalogue", "controller"):
            catalog_factory, controller_factory = Mock(), Mock()
            failed = catalog_factory if phase == "catalogue" else controller_factory
            failed.side_effect = OSError("fixture construction failure")
            with (
                self.subTest(phase=phase),
                tempfile.TemporaryDirectory(prefix="ha-media-lease-route-") as folder,
                patch.dict(self.host.os.environ, {"KODI_MEDIA_STATE_DIR": folder}),
                patch.object(self.host, "KODI_MEDIA_ENABLED", new=True),
                patch.object(self.host, "_MEDIA", new=None),
                patch.object(self.host._media_module, "MediaCatalog", catalog_factory),
                patch.object(
                    self.host._media_module, "MediaController", controller_factory
                ),
            ):
                with self.assertRaisesRegex(OSError, "fixture construction failure"):
                    self.host._media_controller()
                with self.host._catalog_lock_module.CatalogWriterLease(folder):
                    self.assertIsNone(self.host._MEDIA)

    def test_created_controller_owns_the_preload_lease(self) -> None:
        with (
            tempfile.TemporaryDirectory(prefix="ha-media-lease-route-") as folder,
            patch.dict(self.host.os.environ, {"KODI_MEDIA_STATE_DIR": folder}),
            patch.object(self.host, "KODI_MEDIA_ENABLED", new=True),
            patch.object(self.host, "_MEDIA", new=None),
            patch.object(self.host._media_module, "MediaCatalog"),
            patch.object(self.host._media_module, "MediaController") as factory,
        ):
            controller = self.host._media_controller()
            lease = factory.call_args.kwargs["writer_lease"]
            try:
                self.assertIs(self.host._media_controller(), controller)
                with self.assertRaisesRegex(
                    self.host._catalog_lock_module.CatalogInUseError, "catalog_in_use"
                ):
                    self.host._catalog_lock_module.CatalogWriterLease(folder)
            finally:
                lease.close()
            factory.assert_called_once()

    def test_disabled_controller_never_acquires_a_writer_lease(self) -> None:
        with (
            patch.object(self.host, "KODI_MEDIA_ENABLED", new=False),
            patch.object(self.host._catalog_lock_module, "CatalogWriterLease") as lease,
            self.assertRaisesRegex(self.host.MediaError, "^media_catalog_disabled$"),
        ):
            try:
                self.host._media_controller()
            finally:
                lease.assert_not_called()

    def test_empty_catalogue_never_starts_kodi(self) -> None:
        controller = Mock()
        controller.catalog.select_exact.side_effect = self.host.MediaError(
            "no_completed_media"
        )
        with (
            patch.object(self.host, "_media_controller", return_value=controller),
            patch.object(self.host, "start_kodi") as start,
            self.assertRaisesRegex(self.host.MediaError, "no_completed_media"),
        ):
            self.host.kodi_media_play(
                {
                    "content_key": "movie:fixture",
                    "torrent_hash": "a" * 40,
                    "asset_id": "a" * 40 + ":0",
                    "expected_power_intent_revision": "fixture",
                }
            )
        start.assert_not_called()
        controller.refresh.assert_not_called()

    def test_selection_is_read_only(self) -> None:
        controller = Mock()
        controller.catalog.select.return_value = {"content_key": "movie:fixture"}
        with (
            patch.object(self.host, "_media_controller", return_value=controller),
            patch.object(self.host, "start_kodi") as start,
        ):
            result = self.host.kodi_media_select({"media_type": "movies"})
        self.assertTrue(result["ready"])
        controller.refresh.assert_not_called()
        start.assert_not_called()

    def login(self, *, authenticated, challenge=False) -> Any:
        calls = []
        eval_count = 0

        def browser(args, **_kwargs: Any) -> Any:
            nonlocal eval_count
            calls.append(args)
            value = {"data": {"result": {"ok": True}}}
            if "eval" in args:
                eval_count += 1
                if eval_count >= 2:
                    value = {
                        "success": True,
                        "data": {
                            "result": {
                                "authenticated": authenticated,
                                "challenge": challenge,
                                "user_agent": "FixtureBrowser/1.0",
                            }
                        },
                    }
            if args == ["--json", "cookies", "get"]:
                value = {
                    "data": {
                        "cookies": [
                            {
                                "domain": ".rutracker.org",
                                "name": "fixture_session",
                                "value": "fixture_value",
                            }
                        ]
                    }
                }
            return subprocess.CompletedProcess(args, 0, json.dumps(value), "")

        with (
            patch.object(self.host, "agent_browser", side_effect=browser),
            patch.object(
                self.host.time, "monotonic", side_effect=map(float, range(1000))
            ),
            patch.object(self.host.time, "sleep"),
        ):
            result = self.host.rutracker_browser_login(
                {"username": "fixture_user", "password": "fixture_password"}
            )
        return result, calls

    def test_anonymous_cookie_is_not_login_success(self) -> None:
        result, calls = self.login(authenticated=False)
        self.assertFalse(result["ok"])
        self.assertNotIn(["--json", "cookies", "get"], calls)
        self.assertNotIn("cookie_header", result)

    def test_challenge_cannot_export_cookies_even_with_logout_control(self) -> None:
        result, calls = self.login(authenticated=True, challenge=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "challenge_required")
        self.assertNotIn(["--json", "cookies", "get"], calls)

    def test_authenticated_dom_allows_explicit_success_flag(self) -> None:
        result, _ = self.login(authenticated=True)
        self.assertTrue(result["ok"])
        self.assertIs(result.get("authenticated"), expr2=True)

    def test_cookie_domain_requires_actual_tracker_domain(self) -> None:
        raw = json.dumps(
            {
                "data": {
                    "cookies": [
                        {
                            "domain": "rutracker.org.attacker.invalid",
                            "name": "wrong",
                            "value": "value",
                        },
                        {"domain": ".rutracker.org", "name": "right", "value": "value"},
                    ]
                }
            }
        )
        self.assertEqual(self.host.browser_cookie_header(raw), "right=value")

    def test_registered_source_route_passes_authenticated_body_to_controller(
        self,
    ) -> None:

        payload = {
            "hash": "a" * 40,
            "media_type": "series",
            "managed_queue": True,
            "start_after_setup": True,
            "source_name": "Fixture",
            "source_url": "https://example.invalid/topic/1",
        }
        encoded = json.dumps(payload).encode()
        handler = object.__new__(self.host.Handler)
        handler.path, handler.command = "/kodi/media-source", "POST"
        handler.token = uuid.uuid4().hex
        handler.headers = {
            "X-HA-Host-Token": handler.token,
            "Content-Length": str(len(encoded)),
        }
        handler.rfile = io.BytesIO(encoded)
        handler.send_json = Mock()
        controller = Mock()
        controller.register_source.return_value = {
            "registered": True,
            "queue": {"status": "setup_pending"},
        }
        with patch.object(self.host, "_media_controller", return_value=controller):
            handler.handle_route()
        controller.register_source.assert_called_once_with(payload)
        handler.send_json.assert_called_once_with(
            200, {"ok": True, "registered": True, "queue": {"status": "setup_pending"}}
        )

    def test_source_route_rejects_missing_auth_before_body_is_processed(self) -> None:
        handler = object.__new__(self.host.Handler)
        handler.path, handler.command = "/kodi/media-source", "POST"
        handler.token, handler.headers = "fixture-bridge-token", {}
        handler.send_json = Mock()
        handler.read_json_body = Mock()
        with patch.object(self.host, "_media_controller") as controller:
            handler.handle_route()
        controller.assert_not_called()
        handler.read_json_body.assert_not_called()
        handler.send_json.assert_called_once_with(
            403, {"ok": False, "error": "forbidden"}
        )

    def test_shutdown_refusal_is_not_treated_as_an_offline_refresh(self) -> None:
        controller = Mock()
        controller.refresh_for_playback.side_effect = self.host.MediaError(
            "media_controller_closed"
        )
        with self.assertRaisesRegex(self.host.MediaError, "^media_controller_closed$"):
            self.host._refresh_for_play(
                controller, deadline=self.host.time.monotonic() + 10
            )

    def test_known_local_file_playback_survives_transmission_unavailability(
        self,
    ) -> None:

        audit_name = "_audit" if hasattr(self.host, "_audit") else "_media_audit"
        with tempfile.TemporaryDirectory(prefix="ha-media-route-") as folder:
            file = Path(folder) / "fixture.mkv"
            file.write_bytes(b"x")
            controller = Mock()
            controller.catalog.has_ready_selection.return_value = False
            controller.refresh_for_playback.side_effect = OSError("fixture offline")
            controller.catalog.select.return_value = {
                "content_key": "movie:fixture",
                "torrent_hash": "a" * 40,
                "asset_id": "a" * 40 + ":0",
            }
            with (
                patch.object(self.host, "KODI_MEDIA_ENABLED", new=True),
                patch.object(
                    self.host,
                    "_new_power_guard",
                    return_value=Mock(expected_revision="fixture"),
                ),
                patch.object(self.host, "_media_controller", return_value=controller),
                patch.object(
                    self.host, "kodi_media_play", return_value={"kodi": "playing"}
                ) as play,
                patch.object(self.host, audit_name) as audit,
            ):
                self.assertEqual(
                    self.host.kodi_play_path({"path": str(file)})["kodi"], "playing"
                )
            controller.refresh_for_playback.assert_called_once_with(ANY)
            audit.assert_called_once_with(
                "media_play_refresh", outcome="unavailable", error_class="OSError"
            )
            play.assert_called_once_with(
                {
                    "content_key": "movie:fixture",
                    "torrent_hash": "a" * 40,
                    "asset_id": "a" * 40 + ":0",
                    "expected_power_intent_revision": "fixture",
                },
                allow_ambiguous_local=False,
                deadline=ANY,
            )

    def test_manual_file_fallback_uses_the_guarded_controller_writer(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ha-media-route-") as folder:
            file = Path(folder) / "fixture.mkv"
            file.write_bytes(b"x")
            controller = Mock()
            selected = {
                "content_key": "movie:fixture",
                "torrent_hash": "a" * 40,
                "asset_id": "a" * 40 + ":0",
            }
            controller.catalog.select.side_effect = [
                self.host.MediaError("no_completed_media"),
                selected,
            ]
            controller.catalog.known_under.return_value = False
            controller.catalog.new_local_paths.return_value = [file]
            controller.catalog.select_manual_file.return_value = selected
            with (
                patch.object(self.host, "KODI_MEDIA_ENABLED", new=True),
                patch.object(self.host.time, "monotonic", return_value=1000.0),
                patch.object(self.host, "_media_controller", return_value=controller),
                patch.object(self.host, "video_candidates", return_value=[file]),
                patch.object(self.host, "detect_media_type", return_value="movies"),
                patch.object(
                    self.host,
                    "_new_power_guard",
                    return_value=Mock(expected_revision="fixture"),
                ),
                patch.object(self.host, "kodi_media_play", return_value={"ok": True}),
            ):
                self.host.kodi_play_path({"path": str(file)})
            controller.add_local.assert_called_once_with(
                [file], "movies", deadline=1025.0
            )
            controller.catalog.new_local_paths.assert_called_once_with([file], 1025.0)
            controller.catalog.add_local.assert_not_called()

    def test_disabled_sync_ignores_persisted_managed_queue_and_keeps_links(
        self,
    ) -> None:

        with tempfile.TemporaryDirectory(prefix="ha-media-disabled-") as folder:
            root = Path(folder)
            file = root / "Downloaded.2024.mkv"
            file.write_bytes(b"x" * 1024)
            library = root / "library"
            state = root / "state"
            state.mkdir()
            saved = {
                "version": 1,
                "sources": {
                    "a" * 40: {"managed_queue": True, "start_after_setup": True}
                },
                "torrents": {},
                "items": {},
            }
            state_file = state / "catalog.json"
            state_file.write_text(json.dumps(saved))
            torrent = {
                "hashString": "a" * 40,
                "name": file.stem,
                "downloadDir": str(root),
                "files": [{"name": file.name, "length": 1024, "bytesCompleted": 1024}],
                "fileStats": [{"wanted": True, "bytesCompleted": 1024}],
            }
            with (
                patch.object(self.host, "KODI_MEDIA_ENABLED", new=False),
                patch.object(self.host, "KODI_LIBRARY_DIR", library),
                patch.object(self.host, "KODI_MOVIES_DIR", library / "Movies"),
                patch.object(self.host, "KODI_SERIES_DIR", library / "Series"),
                patch.object(self.host, "MIN_VIDEO_SIZE", 1),
                patch.dict(self.host.os.environ, {"KODI_MEDIA_STATE_DIR": str(state)}),
                patch.object(self.host, "ensure_kodi_library_setup", return_value={}),
                patch.object(
                    self.host, "transmission_torrents", return_value=[torrent]
                ),
                patch.object(self.host, "transmission_rpc") as transmission,
                patch.object(self.host, "_media_controller") as controller,
            ):
                result = self.host.sync_completed_files_to_kodi({"scan": False})
            self.assertEqual(result["linked_count"], 1)
            self.assertTrue(next((library / "Movies").rglob("*.mkv")).is_symlink())
            controller.assert_not_called()
            transmission.assert_not_called()
            self.assertEqual(json.loads(state_file.read_text()), saved)

    def test_disabled_manual_play_uses_native_resume_without_controller(self) -> None:

        with tempfile.TemporaryDirectory(prefix="ha-media-disabled-") as folder:
            file = Path(folder) / "Manual.Movie.mkv"
            file.write_bytes(b"x")

            def rpc(method, _params=None) -> Any:
                if method == "Player.GetActivePlayers":
                    return [{"type": "video", "playerid": 1}]
                if method == "Player.GetItem":
                    return {"item": {"file": str(file)}}
                return "OK"

            with (
                patch.object(self.host, "KODI_MEDIA_ENABLED", new=False),
                patch.object(self.host, "_media_controller") as controller,
                patch.object(
                    self.host,
                    "completed_video_files_for_payload",
                    side_effect=OSError("fixture offline"),
                ),
                patch.object(self.host, "video_candidates", return_value=[file]),
                patch.object(self.host, "ensure_kodi_library_setup", return_value={}),
                patch.object(
                    self.host, "start_kodi", return_value={"kodi": "already_running"}
                ),
                patch.object(self.host, "wait_for_kodi_jsonrpc", return_value={}),
                patch.object(self.host, "_media_rpc", side_effect=rpc) as native,
                patch.object(self.host, "transmission_rpc") as transmission,
            ):
                result = self.host.kodi_play_path(
                    {"path": str(file), "media_type": "movies"}
                )
            self.assertEqual(result["kodi"], "playing")
            controller.assert_not_called()
            transmission.assert_not_called()
            native.assert_any_call(
                "Player.Open",
                {"item": {"file": str(file)}, "options": {"resume": True}},
            )

    def test_media_flush_failure_preserves_existing_shutdown_cleanup_and_error(
        self,
    ) -> None:
        media, fireplace, server = Mock(), Mock(), Mock()
        media.close.side_effect = OSError(28, "fixture full state disk")
        server.serve_forever.side_effect = RuntimeError("fixture listener failure")
        with ExitStack() as context:
            for name, value in (("_MEDIA", media), ("KODI_MEDIA_ENABLED", False)):
                context.enter_context(patch.object(self.host, name, value))
            context.enter_context(patch.object(self.host.signal, "signal"))
            context.enter_context(
                patch.object(self.host, "ThreadingHTTPServer", return_value=server)
            )
            if hasattr(self.host, "_FIREPLACE"):
                context.enter_context(patch.object(self.host, "_FIREPLACE", fireplace))
                context.enter_context(
                    patch.object(
                        self.host, "_fireplace_controller", return_value=fireplace
                    )
                )
                context.enter_context(
                    patch.object(
                        self.host,
                        "_start_audit",
                        return_value=(Path(tempfile.gettempdir()) / "fixture-audit", 0),
                    )
                )
                context.enter_context(
                    patch.object(self.host, "_AUDIT", Mock(handlers=[]))
                )
                context.enter_context(patch.object(self.host, "_audit"))
            else:
                context.enter_context(patch.object(self.host, "_media_audit"))
            with self.assertRaisesRegex(RuntimeError, "fixture listener failure"):
                self.host.main()
        media.close.assert_called_once()
        server.server_close.assert_called_once()
        if hasattr(self.host, "_FIREPLACE"):
            fireplace.close.assert_called_once()

    def queue_route_fixture(self, folder: str) -> tuple[Any, Any, Mock]:
        """Use real source validation without a service, thread, or native RPC."""
        root = Path(folder)
        media = self.host._media_module
        catalogue = media.MediaCatalog(
            root / "state", root / "library", root / "metainfo", minimum_size=1
        )
        rpc = Mock(side_effect=AssertionError("unexpected_native_rpc"))
        controller = media.MediaController(
            catalogue,
            media.MediaServices(rpc, rpc, rpc, lambda: False, rpc),
        )
        return catalogue, controller, rpc

    def test_queue_enable_forwards_original_creation_proof_without_starting(
        self,
    ) -> None:
        proof = {
            "id": 7,
            "daemon_epoch": "11111111-1111-4111-8111-111111111111:101:100",
        }
        with tempfile.TemporaryDirectory(prefix="ha-queue-route-") as folder:
            catalogue, controller, rpc = self.queue_route_fixture(folder)
            read_torrents = Mock(
                return_value=[
                    {
                        "hashString": "a" * 40,
                        "id": 7,
                        "addedDate": 1,
                        "status": 0,
                        "_daemon_epoch": proof["daemon_epoch"],
                        "_rpc_session": "fixture-session",
                    }
                ]
            )
            controller.playback_torrents = read_torrents
            with patch.object(self.host, "_media_controller", return_value=controller):
                result = self.host.kodi_media_queue(
                    {
                        "hash": "a" * 40,
                        "enabled": True,
                        "creation_instance": proof,
                        "start_after_setup": True,
                    }
                )
            self.assertTrue(result["registered"])
            source = catalogue.state["sources"]["a" * 40]
            self.assertEqual(source["creation_instance"], proof)
            self.assertTrue(source["managed_queue"])
            self.assertFalse(source["start_after_setup"])
            self.assertTrue(controller.wake.is_set())
            read_torrents.assert_called_once_with()
            rpc.assert_not_called()

    def test_queue_enable_rejects_missing_or_malformed_creation_proof(self) -> None:
        for proof in (None, {}, {"id": 7, "daemon_epoch": "invalid"}):
            with (
                self.subTest(proof=proof),
                tempfile.TemporaryDirectory(prefix="ha-queue-route-") as folder,
            ):
                catalogue, controller, rpc = self.queue_route_fixture(folder)
                with (
                    patch.object(
                        self.host, "_media_controller", return_value=controller
                    ),
                    self.assertRaisesRegex(self.host.MediaError, "creation_instance"),
                ):
                    self.host.kodi_media_queue(
                        {
                            "hash": "a" * 40,
                            "enabled": True,
                            "creation_instance": proof,
                        }
                    )
                self.assertEqual(catalogue.state["sources"], {})
                rpc.assert_not_called()

    def test_queue_disable_needs_no_proof_and_invalid_boolean_does_not_construct(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="ha-queue-route-") as folder:
            catalogue, controller, rpc = self.queue_route_fixture(folder)
            with patch.object(
                self.host, "_media_controller", return_value=controller
            ) as factory:
                result = self.host.kodi_media_queue(
                    {"hash": "a" * 40, "enabled": False}
                )
                self.assertEqual(result["queue"]["status"], "unmanaged")
                self.assertFalse(catalogue.state["sources"]["a" * 40]["managed_queue"])
                factory.reset_mock()
                with self.assertRaisesRegex(
                    self.host.MediaError, "^queue_enabled_boolean_required$"
                ):
                    self.host.kodi_media_queue({"hash": "a" * 40, "enabled": "true"})
                factory.assert_not_called()
            rpc.assert_not_called()
