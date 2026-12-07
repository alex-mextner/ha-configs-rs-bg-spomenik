# Copyright (C) 2026 alex-mextner
"""Bounded regressions for the projector's original-capture date boundary."""

import http.client
import importlib.util
import json
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

MODULE = Path(__file__).resolve().parents[2] / "scripts/host/ha_host_photo_gallery.py"
spec = importlib.util.spec_from_file_location("photo_gallery", MODULE)
gallery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gallery)


def exif(date: str, offset: str = "+02:00", tag: int = 0x9003) -> bytes:
    # TIFF IFD0 -> ExifIFD -> original capture + original offset; no image decode.
    capture = date.encode() + b"\0"
    zone = offset.encode() + b"\0"
    blob = b"II*\0" + struct.pack("<I", 8)
    blob += struct.pack("<H", 1) + struct.pack("<HHII", 0x8769, 4, 1, 26) + b"\0" * 4
    blob += struct.pack("<H", 2)
    blob += struct.pack("<HHII", tag, 2, len(capture), 56)
    blob += struct.pack("<HHII", 0x9011, 2, len(zone), 56 + len(capture)) + b"\0" * 4
    return b"\xff\xd8\xff\xe1Exif\0\0" + blob + capture + zone


class CaptureBoundary(unittest.TestCase):
    """Exercise real original EXIF across the requested local date."""

    def test_cutoff_inclusive_dst(self) -> None:
        self.assertEqual(gallery.START_UTC, "2025-10-14T22:00:00+00:00")
        self.assertEqual(
            gallery.original_capture_time(exif("2025:10:15 00:00:00")), gallery.START
        )

    def test_dji_iso_original_capture_date(self) -> None:
        self.assertEqual(
            gallery.original_capture_time(exif("2025-10-15 00:00:00")), gallery.START
        )

    def test_one_second_before_is_old(self) -> None:
        self.assertLess(
            gallery.original_capture_time(exif("2025:10:14 23:59:59")), gallery.START
        )

    def test_utc_boundary(self) -> None:
        self.assertEqual(
            gallery.original_capture_time(exif("2025:10:14 22:00:00", "+00:00")),
            gallery.START,
        )

    def test_modified_time_is_never_capture(self) -> None:
        self.assertIsNone(
            gallery.original_capture_time(exif("2026:12:07 12:00:00", tag=0x0132))
        )

    def test_missing_truncated_or_corrupt_exif(self) -> None:
        for data in [
            b"",
            b"photo without metadata",
            b"II*\0",
            exif("broken"),
            exif("2026:12:07 12:00:00")[:35],
        ]:
            self.assertIsNone(gallery.original_capture_time(data))


class ConnectionDeadline(unittest.TestCase):
    """Numeric connections share the remaining budget across TCP and TLS."""

    def test_numeric_connection_never_resolves_dns_and_tls_uses_remaining_time(
        self,
    ) -> None:
        sock, tls = Mock(), Mock()
        context = Mock()
        context.wrap_socket.return_value = tls
        with (
            patch.object(gallery.socket, "socket", return_value=sock),
            patch.object(gallery.socket, "getaddrinfo") as resolver,
            patch.object(gallery.ssl, "create_default_context", return_value=context),
            patch.object(gallery.time, "monotonic", side_effect=[10, 12, 13]),
        ):
            actual = gallery.connect_source(
                gallery.urlsplit("https://127.0.0.1:2283/api"), 14
            )
        self.assertIs(actual, tls)
        sock.connect.assert_called_once_with(("127.0.0.1", 2283))
        self.assertEqual(
            [call.args[0] for call in sock.settimeout.call_args_list], [4, 2]
        )
        resolver.assert_not_called()

    def test_expired_tcp_budget_cannot_start_tls(self) -> None:
        sock, context = Mock(), Mock()
        with (
            patch.object(gallery.socket, "socket", return_value=sock),
            patch.object(gallery.ssl, "create_default_context", return_value=context),
            patch.object(gallery.time, "monotonic", side_effect=[10, 15]),
            self.assertRaises(TimeoutError),
        ):
            gallery.connect_source(gallery.urlsplit("https://127.0.0.1/api"), 14)
        context.wrap_socket.assert_not_called()
        sock.close.assert_called_once()


class Preparation(unittest.TestCase):
    """Exercise pagination, privacy, empty state and playback ownership."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.rpc = Mock()
        self.connect_patch = patch.object(
            gallery, "connect_source", return_value=Mock()
        )
        self.connect_patch.start()
        self.addCleanup(self.connect_patch.stop)
        self.service = gallery.PhotoGallery(self.root, self.rpc, running=lambda: False)
        self.source = {"url": "https://127.0.0.1/api", "api_key": "test-only"}
        config = self.root / "photo-gallery.json"
        config.write_text(json.dumps({"sources": [self.source]}))
        config.chmod(0o600)
        self.asset_id = "00000000-0000-0000-0000-000000000001"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def response(self, items: list[dict], next_page: int | None = None) -> bytes:
        return json.dumps({"assets": {"items": items, "nextPage": next_page}}).encode()

    def asset(self, **extra: Any) -> dict:
        return {"id": self.asset_id, "type": "IMAGE", **extra}

    def responses(self, captured: str) -> list[bytes]:
        return [self.response([self.asset()]), exif(captured), b"\xff\xd8\xffpreview"]

    def test_empty_preflight_never_contacts_kodi_or_reuses_cache(self) -> None:
        old = self.root / "projector-gallery/old"
        old.mkdir(parents=True)
        (old / "0000.jpg").write_bytes(b"old")
        with patch.object(self.service, "_request", return_value=self.response([])):
            result = self.service.command({"action": "prepare", "request_id": "empty"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "no_eligible_photos")
        self.assertNotIn("directory", result)
        self.rpc.assert_not_called()

    def test_only_eligible_original_exif_becomes_private_preview(self) -> None:
        with patch.object(
            self.service, "_request", side_effect=self.responses("2025:10:15 00:00:00")
        ) as api:
            result = self.service.command({"action": "prepare", "request_id": "valid"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(
            (Path(result["directory"]) / "0000.jpg").stat().st_mode & 0o777, 0o600
        )
        self.assertTrue(api.call_args_list[1].args[1].endswith("/original"))
        self.rpc.assert_not_called()

    def test_recent_immich_import_cannot_admit_old_original(self) -> None:
        with patch.object(
            self.service,
            "_request",
            side_effect=[
                self.response(
                    [
                        self.asset(
                            fileCreatedAt="2026-12-07",
                            exifInfo={"dateTimeOriginal": "2026-12-07"},
                        )
                    ]
                ),
                exif("2021:02:19 12:00:00"),
            ],
        ) as api:
            result = self.service.command({"action": "prepare", "request_id": "old"})
        self.assertFalse(result["ok"])
        self.assertEqual(api.call_count, 2)
        self.assertFalse((self.service.root / "old").exists())

    def test_undated_original_not_displayed(self) -> None:
        with patch.object(
            self.service,
            "_request",
            side_effect=[
                self.response([self.asset()]),
                b"image with no original capture time",
            ],
        ):
            result = self.service.command(
                {"action": "prepare", "request_id": "undated"}
            )
        self.assertFalse(result["ok"])

    def test_every_page_has_cutoff_and_actual_capture_check(self) -> None:
        second = "00000000-0000-0000-0000-000000000002"
        with patch.object(
            self.service,
            "_request",
            side_effect=[
                self.response([self.asset()], 2),
                self.response([self.asset(id=second)]),
            ],
        ) as api:
            candidates = self.service._candidates([self.source], time.monotonic() + 5)
        self.assertEqual(len(candidates), 2)
        for call in api.call_args_list:
            self.assertEqual(call.args[2]["takenAfter"], gallery.START_UTC)

    def test_bad_pagination_is_rejected(self) -> None:
        with patch.object(self.service, "_request", return_value=self.response([], 1)):
            result = self.service.command(
                {"action": "prepare", "request_id": "bad-page"}
            )
        self.assertEqual(result["error"], "photo_catalog_invalid")

    def test_video_hidden_archived_and_trash_not_candidates(self) -> None:
        for extra in [
            {"type": "VIDEO"},
            {"visibility": "hidden"},
            {"isArchived": True},
            {"isTrashed": True},
        ]:
            with patch.object(
                self.service,
                "_request",
                return_value=self.response([self.asset(**extra)]),
            ):
                self.assertEqual(
                    self.service._candidates([self.source], time.monotonic() + 5), []
                )

    def test_private_configuration_required(self) -> None:
        (self.root / "photo-gallery.json").chmod(0o644)
        result = self.service.command({"action": "prepare", "request_id": "perms"})
        self.assertEqual(result["error"], "gallery_configuration_permissions")

    def test_invalid_request_id_and_action_rejected(self) -> None:
        for payload in [
            {"action": "prepare", "request_id": "../escape"},
            {"action": "start", "request_id": "ok"},
            {"action": "prepare", "request_id": "ok", "cutoff": "1900"},
        ]:
            with self.assertRaises(ValueError):
                self.service.command(payload)

    def test_finished_cache_is_removed_but_unknown_and_active_are_preserved(
        self,
    ) -> None:
        with patch.object(
            self.service, "_request", side_effect=self.responses("2025:10:15 00:00:00")
        ):
            prepared = self.service.command(
                {"action": "prepare", "request_id": "owned"}
            )
        folder = Path(prepared["directory"])
        self.service.running = lambda: True
        self.rpc.return_value = {"ok": False}
        self.service._cleanup_completed()
        self.assertTrue(folder.exists())
        self.rpc.side_effect = [
            {"ok": True, "body": {"result": [{"playerid": 2, "type": "picture"}]}},
            {
                "ok": True,
                "body": {"result": {"item": {"file": str(folder / "0000.jpg")}}},
            },
        ]
        self.service._cleanup_completed()
        self.assertTrue(folder.exists())
        self.service.running = lambda: False
        self.service._cleanup_completed()
        self.assertFalse(folder.exists())

    def test_status_is_available_during_replacement_preparation(self) -> None:
        with patch.object(
            self.service, "_request", side_effect=self.responses("2025:10:15 00:00:00")
        ):
            self.service.command({"action": "prepare", "request_id": "active"})
        self.rpc.return_value = {"ok": True, "body": {"result": []}}
        self.service.lock.acquire()
        try:
            result = self.service.command({"action": "status", "request_id": "active"})
        finally:
            self.service.lock.release()
        self.assertTrue(result["ok"])
        self.assertFalse(result["active"])

    def test_owned_interrupted_cache_is_reclaimed_and_foreign_cache_is_preserved(
        self,
    ) -> None:
        folder = self.service.root / "interrupted"
        folder.mkdir(parents=True)
        (folder / "preparing.json").write_text(
            json.dumps(
                {"request_id": "interrupted", "start": gallery.START.isoformat()}
            )
        )
        (folder / "0000.jpg").write_bytes(b"partial")
        foreign = self.service.root / "unrelated"
        foreign.mkdir()
        (foreign / "0000.jpg").write_bytes(b"foreign")
        self.service._cleanup_completed()
        self.assertFalse(folder.exists())
        self.assertTrue(foreign.exists())

    def test_hostname_source_is_rejected_before_dns(self) -> None:
        self.source["url"] = "https://photos.example/api"
        (self.root / "photo-gallery.json").write_text(
            json.dumps({"sources": [self.source]})
        )
        with patch.object(gallery.socket, "getaddrinfo") as resolver:
            result = self.service.command({"action": "prepare", "request_id": "no-dns"})
        self.assertEqual(result["error"], "gallery_not_configured")
        resolver.assert_not_called()

    def test_non_mapping_source_is_a_clean_configuration_error(self) -> None:
        (self.root / "photo-gallery.json").write_text(json.dumps({"sources": ["bad"]}))
        result = self.service.command({"action": "prepare", "request_id": "bad-config"})
        self.assertEqual(result["error"], "gallery_not_configured")

    def test_trickling_response_has_wall_deadline_and_releases_prepare_lock(
        self,
    ) -> None:
        stopped = threading.Event()
        connection = Mock()
        connection.sock.shutdown.side_effect = lambda *_args: stopped.set()
        response = Mock(status=200, length=None)

        def read1(_size: int) -> bytes:
            if stopped.wait(0.005):
                return b""
            return b"x"

        response.read1.side_effect = read1
        connection.getresponse.return_value = response
        started = time.monotonic()
        with (
            patch.object(
                gallery.http.client, "HTTPSConnection", return_value=connection
            ),
            patch.object(gallery, "REQUEST_TIMEOUT", 0.05),
        ):
            result = self.service.command({"action": "prepare", "request_id": "slow"})
        self.assertFalse(result["ok"])
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertFalse(self.service.lock.locked())
        connection.close.assert_called_once()

    def test_broken_http_response_is_sanitized(self) -> None:
        connection = Mock()
        connection.getresponse.side_effect = http.client.IncompleteRead(
            b"private bytes"
        )
        with patch.object(
            gallery.http.client, "HTTPSConnection", return_value=connection
        ):
            result = self.service.command(
                {"action": "prepare", "request_id": "broken-http"}
            )
        self.assertEqual(result["error"], "photo_service_unavailable")
        self.assertNotIn("private", json.dumps(result))

    def test_status_does_not_claim_another_picture_or_video(self) -> None:
        with patch.object(
            self.service, "_request", side_effect=self.responses("2025:10:15 00:00:00")
        ):
            self.service.command({"action": "prepare", "request_id": "status"})
        self.rpc.side_effect = [
            {"ok": True, "body": {"result": [{"playerid": 2, "type": "picture"}]}},
            {"ok": True, "body": {"result": {"item": {"file": "/some/other.jpg"}}}},
        ]
        self.assertFalse(
            self.service.command({"action": "status", "request_id": "status"})["active"]
        )
        self.assertEqual(
            [call.args[0] for call in self.rpc.call_args_list],
            ["Player.GetActivePlayers", "Player.GetItem"],
        )


if __name__ == "__main__":
    unittest.main()
