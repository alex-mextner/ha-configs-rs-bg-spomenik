# Copyright (C) 2026 alex-mextner
"""Keep phone requests separate from fireplace generations in the real adapter."""

from __future__ import annotations

import hashlib
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs
from uuid import uuid4

import test_youtube_adapter as fixtures


class CastAdapterCases(unittest.TestCase):
    """Exercise prepared cast playback and the explicit connection action."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="phone-adapter-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.state = self.home / ".config/ha-host-actions/youtube-cast"
        self.state.mkdir(parents=True, mode=0o700)
        (self.state.parent / "token").write_text("test-private-host-token")
        (self.state.parent / "token").chmod(0o600)
        self.request = str(uuid4())
        self.session = str(uuid4())
        self.directory = self.state / "requests" / self.request
        self.directory.mkdir(parents=True, mode=0o700)
        self.manifest = self.directory / "manifest.mpd"
        self.manifest.write_bytes(
            b'<MPD><Period><AdaptationSet contentType="video"><Representation>'
            b"<BaseURL>https://rr1.example.googlevideo.com/video?private=1</BaseURL>"
            b"</Representation></AdaptationSet>"
            b'<AdaptationSet contentType="audio"><Representation>'
            b"<BaseURL>https://rr1.example.googlevideo.com/audio?private=1</BaseURL>"
            b"</Representation></AdaptationSet></Period></MPD>"
        )
        self.manifest.chmod(0o600)
        self.descriptor = {
            "version": 1,
            "namespace": "cast",
            "request_id": self.request,
            "session_id": self.session,
            "video_id": "L_LUpnjgPso",
            "title": "Phone video",
            "file": "http://172.20.0.1:8787/kodi/cast/manifest?request_id="
            + self.request,
            "manifest_file": str(self.manifest),
            "manifest_sha256": hashlib.sha256(self.manifest.read_bytes()).hexdigest(),
            "headers": {"User-Agent": "public-player"},
        }
        self.pending = {
            "phase": "opening",
            "request": {
                "request_id": self.request,
                "session_id": self.session,
                "video_id": self.descriptor["video_id"],
            },
        }
        self.write(self.state / "current-request.json", {"request_id": self.request})
        self.save_selection()
        self.save_descriptor()
        self.module = fixtures.load_adapter()
        self.resolved = Mock()
        self.module.xbmcplugin.setResolvedUrl = self.resolved
        self.module.xbmcgui.ListItem = fixtures.FakeItem
        self.query = "?namespace=cast&request_id=" + self.request

    @staticmethod
    def write(path, value) -> None:
        path.write_text(json.dumps(value))
        path.chmod(0o600)

    def save_selection(self) -> None:
        self.write(
            self.state / "playback.json",
            {"version": 1, "pending": self.pending, "active": None},
        )

    def save_descriptor(self) -> None:
        self.write(self.directory / "descriptor.json", self.descriptor)

    def test_cast_resolves_matching_private_namespace_and_separates_headers(
        self,
    ) -> None:
        self.module.resolve_item(self.state, self.query, 7)
        handle, ok, item = self.resolved.call_args.args
        self.assertEqual((7, True), (handle, ok))
        self.assertEqual(self.descriptor["file"], item.path)
        self.assertEqual("cast", item.properties["ha.youtube.namespace"])
        self.assertEqual(self.session, item.properties["ha.youtube.session_id"])
        manifest = parse_qs(item.properties["inputstream.adaptive.manifest_headers"])
        streams = parse_qs(item.properties["inputstream.adaptive.stream_headers"])
        self.assertEqual({"X-HA-Host-Token": ["test-private-host-token"]}, manifest)
        self.assertNotIn("X-HA-Host-Token", streams)

    def test_fireplace_generation_does_not_authorize_a_cast(self) -> None:
        fireplace = self.state.parent / "youtube"
        fireplace.mkdir()
        self.write(fireplace / "current-request.json", {"request_id": self.request})
        self.write(self.state / "current-request.json", {"request_id": str(uuid4())})
        with self.assertRaisesRegex(self.module.RequestError, "request_cancelled"):
            self.module.resolve_item(self.state, self.query, 7)
        self.resolved.assert_not_called()

    def test_cast_query_cannot_use_the_fireplace_state_directory(self) -> None:
        with self.assertRaisesRegex(self.module.RequestError, "namespace_invalid"):
            self.module.resolve_item(self.state.parent / "youtube", self.query, 7)
        self.resolved.assert_not_called()

    def test_cast_descriptor_cannot_redirect_to_fireplace_manifest(self) -> None:
        self.descriptor["file"] = self.descriptor["file"].replace("/cast/", "/youtube/")
        self.save_descriptor()
        with self.assertRaisesRegex(self.module.RequestError, "descriptor_invalid"):
            self.module.resolve_item(self.state, self.query, 7)
        self.resolved.assert_not_called()

    def test_session_and_video_must_match_the_pending_open(self) -> None:
        for field, value in (("session_id", str(uuid4())), ("video_id", "W1NI3lfdMug")):
            with self.subTest(field=field):
                original = self.descriptor[field]
                self.descriptor[field] = value
                self.save_descriptor()
                with self.assertRaisesRegex(
                    self.module.RequestError, "request_cancelled"
                ):
                    self.module.resolve_item(self.state, self.query, 7)
                self.descriptor[field] = original
        self.resolved.assert_not_called()

    def test_replayed_active_or_preparing_request_cannot_reopen(self) -> None:
        for phase in ("preparing", "playing", None):
            with self.subTest(phase=phase):
                self.pending["phase"] = phase
                self.save_selection()
                with self.assertRaisesRegex(
                    self.module.RequestError, "request_cancelled"
                ):
                    self.module.resolve_item(self.state, self.query, 7)
        self.resolved.assert_not_called()

    def test_generation_change_at_last_property_prevents_resolution(self) -> None:
        def cancel(key) -> None:
            if key == "inputstream.adaptive.manifest_headers":
                self.write(
                    self.state / "current-request.json", {"request_id": str(uuid4())}
                )

        self.module.xbmcgui.ListItem = lambda **kwargs: fixtures.FakeItem(
            callback=cancel, **kwargs
        )
        with self.assertRaisesRegex(self.module.RequestError, "request_cancelled"):
            self.module.resolve_item(self.state, self.query, 7)
        self.resolved.assert_not_called()

    def test_pending_removal_at_last_property_prevents_resolution(self) -> None:
        def remove(key) -> None:
            if key == "inputstream.adaptive.manifest_headers":
                self.write(
                    self.state / "playback.json",
                    {"version": 1, "pending": None, "active": None},
                )

        self.module.xbmcgui.ListItem = lambda **kwargs: fixtures.FakeItem(
            callback=remove, **kwargs
        )
        with self.assertRaisesRegex(self.module.RequestError, "request_cancelled"):
            self.module.resolve_item(self.state, self.query, 7)
        self.resolved.assert_not_called()

    def test_unknown_mixed_or_duplicate_routes_are_rejected(self) -> None:
        for query in (
            self.query + "&namespace=cast",
            self.query + "&action=connect",
            self.query.replace("namespace=cast", "namespace=other"),
            "?action=connect&request_id=" + self.request,
            "?request_id=" + self.request + "&namespace=",
        ):
            with self.subTest(query=query), self.assertRaises(self.module.RequestError):
                self.module.parse_route(query)
        self.resolved.assert_not_called()

    def test_explicit_connect_invokes_only_pairing_and_ends_directory(self) -> None:
        pairing = types.ModuleType("phone_pairing")
        pairing.show_pairing = Mock()
        end = Mock()
        self.module.xbmcplugin.endOfDirectory = end
        record = Mock()
        with patch.dict("sys.modules", {"phone_pairing": pairing}):
            self.module.dispatch_request(self.home, "?action=connect", 7, record)
        pairing.show_pairing.assert_called_once_with(record)
        self.resolved.assert_not_called()
        end.assert_called_once()

    def test_playback_route_does_not_import_or_show_pairing(self) -> None:
        pairing = types.ModuleType("phone_pairing")
        pairing.show_pairing = Mock()
        with patch.dict("sys.modules", {"phone_pairing": pairing}):
            self.module.dispatch_request(self.home, self.query, 7, Mock())
        pairing.show_pairing.assert_not_called()
        self.resolved.assert_called_once()
