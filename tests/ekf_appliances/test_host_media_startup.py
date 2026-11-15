# Keep the repository's nonpackage stdlib-unittest assertions.
# ruff: noqa: INP001, PT009
"""Catalogue startup failures keep the real bridge dispatcher available."""

from __future__ import annotations

import importlib.util
import io
import tempfile
import unittest
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

if TYPE_CHECKING:
    from collections.abc import Callable

ROOT = Path(__file__).resolve().parents[2]


class MediaStartupTests(unittest.TestCase):
    """Use real catalogue leases and a listener that never opens a socket."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ha-media-startup-fixture-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.state = self.directory / "state"
        self.state.mkdir()
        spec = importlib.util.spec_from_file_location(
            "host_media_startup", ROOT / "scripts/host/ha-host-actions.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture module is unavailable"
            raise RuntimeError(message)
        self.host = importlib.util.module_from_spec(spec)
        with patch.object(Path, "home", return_value=self.directory):
            spec.loader.exec_module(self.host)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.addCleanup(self._release_fixture_lease)
        self.server, self.audit, self.fireplace = Mock(), Mock(), Mock()
        self._is_live = hasattr(self.host, "_start_audit")
        self._patch_listener()
        self.create = self.stack.enter_context(
            patch.object(
                self.host,
                "_create_media_controller",
                wraps=self.host._create_media_controller,
            )
        )

    def _release_fixture_lease(self) -> None:
        controller = self.host._MEDIA
        if controller is not None and controller.writer_lease is not None:
            controller.writer_lease.close()

    def _patch_listener(self) -> None:
        values = {
            "KODI_MEDIA_ENABLED": True,
            "KODI_LIBRARY_DIR": self.directory / "library",
            "_MEDIA": None,
        }
        self.stack.enter_context(patch.multiple(self.host, **values))
        self.stack.enter_context(
            patch.dict(
                self.host.os.environ,
                {
                    "KODI_MEDIA_STATE_DIR": str(self.state),
                    "TRANSMISSION_TORRENT_DIR": str(self.directory / "metainfo"),
                },
            )
        )
        self.stack.enter_context(
            patch.object(self.host, "ThreadingHTTPServer", return_value=self.server)
        )
        self.stack.enter_context(patch.object(self.host.signal, "signal"))
        self.stack.enter_context(patch("builtins.print"))
        self.native = self.stack.enter_context(
            patch.object(self.host, "run", side_effect=AssertionError("native call"))
        )
        self.rpc = self.stack.enter_context(
            patch.object(
                self.host, "_media_rpc", side_effect=AssertionError("Kodi RPC")
            )
        )
        if self._is_live:
            self._patch_live_owner()
        else:
            self.stack.enter_context(
                patch.object(self.host, "_media_audit", self.audit)
            )

    def _patch_live_owner(self) -> None:
        self.stack.enter_context(patch.object(self.host, "_audit", self.audit))
        self.stack.enter_context(
            patch.object(
                self.host,
                "_start_audit",
                return_value=(
                    self.directory / "events.jsonl",
                    self.host.time.monotonic(),
                ),
            )
        )
        self.stack.enter_context(patch.object(self.host, "_AUDIT", Mock(handlers=[])))
        self.stack.enter_context(patch.object(self.host, "_FIREPLACE", self.fireplace))
        self.stack.enter_context(
            patch.object(
                self.host, "_fireplace_controller", return_value=self.fireplace
            )
        )

    def _request(self, path: str) -> tuple[int, dict[str, Any]]:
        handler = object.__new__(self.host.Handler)
        handler.path, handler.command = path, "GET"
        handler.token = uuid.uuid4().hex
        handler.headers = {"X-HA-Host-Token": handler.token}
        handler.rfile = io.BytesIO()
        handler.send_json = Mock()
        handler.handle_route()
        handler.send_json.assert_called_once()
        return handler.send_json.call_args.args

    def _exercise_failure(
        self, expected: str, listener_check: Callable[[], None]
    ) -> None:
        network = Mock(return_value={"fixture": "network available"})

        def serve() -> None:
            listener_check()
            self.assertEqual(
                self._request("/network/inventory"),
                (200, {"ok": True, "fixture": "network available"}),
            )
            for _ in range(2):
                self.assertEqual(
                    self._request("/kodi/media-status"),
                    (409, {"ok": False, "error": expected}),
                )
            self.create.assert_called_once_with()

        self.server.serve_forever.side_effect = serve
        with patch.dict(self.host.ROUTES, {("GET", "/network/inventory"): network}):
            self.host.main()
        self.server.serve_forever.assert_called_once_with()
        self.server.server_close.assert_called_once_with()
        network.assert_called_once_with({})
        self.native.assert_not_called()
        self.rpc.assert_not_called()
        self.assertTrue(
            any(
                call.args == ("media_startup",)
                and call.kwargs.get("outcome") == expected
                for call in self.audit.call_args_list
            )
        )
        if self._is_live:
            self.fireplace.start_monitor.assert_called_once_with()
            self.fireplace.close.assert_called_once_with()

    def test_held_writer_lease_keeps_other_routes_and_latches_after_release(
        self,
    ) -> None:
        lease = self.host._catalog_lock_module.CatalogWriterLease(self.state)
        self.addCleanup(lease.close)

        def release() -> None:
            self.assertIsNone(self.host._MEDIA)
            lease.close()

        self._exercise_failure("catalog_in_use", release)
        self.assertFalse((self.state / "catalog.json").exists())

    def test_corrupt_catalogue_is_preserved_and_does_not_stop_listener(self) -> None:
        history = self.state / "catalog.json"
        history.write_text("{broken fixture")

        def released() -> None:
            self.assertIsNone(self.host._MEDIA)
            with self.host._catalog_lock_module.CatalogWriterLease(self.state):
                self.assertEqual(history.read_text(), "{broken fixture")

        self._exercise_failure("history_unreadable", released)
        self.assertEqual(history.read_text(), "{broken fixture")

    def test_invalid_lease_file_is_reported_without_retry_after_repair(self) -> None:
        lock = self.state / ".catalog-writer.lock"
        lock.touch(mode=0o600)
        lock.chmod(0o644)

        def repair() -> None:
            self.assertIsNone(self.host._MEDIA)
            lock.chmod(0o600)
            with self.host._catalog_lock_module.CatalogWriterLease(self.state):
                self.assertFalse((self.state / "catalog.json").exists())

        self._exercise_failure("catalog_lease_file_invalid", repair)
        self.assertFalse((self.state / "catalog.json").exists())

    def test_failed_thread_start_closes_controller_and_releases_writer(self) -> None:
        def closed() -> None:
            controller = self.host._MEDIA
            self.assertIsNotNone(controller)
            self.assertTrue(controller.closed)
            self.assertIsNone(controller.thread)
            self.assertIsNone(controller.writer_lease)
            with self.host._catalog_lock_module.CatalogWriterLease(self.state):
                self.assertTrue(controller.stop.is_set())

        with patch.object(
            self.host._media_module.threading.Thread,
            "start",
            side_effect=RuntimeError("fixture private thread-start failure"),
        ) as start:
            self._exercise_failure("media_startup_failed", closed)
        start.assert_called_once_with()
        self.assertNotIn(
            "fixture private thread-start failure", repr(self.audit.call_args_list)
        )
