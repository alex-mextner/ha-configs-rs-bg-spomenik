# Copyright (C) 2026 alex-mextner
"""Verify URI admission limits at the actual UxPlay and relay process boundary."""

from __future__ import annotations

import plistlib
import threading
import time
import uuid
from http.client import HTTPException
from typing import TYPE_CHECKING

from test_hls_native import HlsHarness, make_uri_fixture
from test_mux_callbacks import checked

if TYPE_CHECKING:
    import http.server


class UriAdmissionTests(HlsHarness):
    """A source without supported video must never acquire projector ownership."""

    def observe_source_connections(self) -> threading.Event:
        """Observe the real GStreamer source contacting the isolated media server."""
        connected = threading.Event()
        handler = self.assets.RequestHandlerClass

        def observed(
            *args: object, **kwargs: object
        ) -> http.server.BaseHTTPRequestHandler:
            connected.set()
            return handler(*args, **kwargs)

        self.assets.RequestHandlerClass = observed
        return connected

    def test_server_info_advertisement_has_no_media_side_effect(self) -> None:
        """Actual AirPlay capability probes leave host actions and media idle."""
        for _ in range(2):
            status, body = self.request("GET", "/server-info")
            self.assertEqual(status, 200)
            self.assertIn("features", plistlib.loads(body))
        time.sleep(0.25)
        self.assertEqual(self.host.actions, [])
        self.assertEqual(self.host.captures, {})
        self.assertIsNone(self.process.poll())

    def test_unsupported_uri_scheme_is_rejected_without_host_action(self) -> None:
        """A normal non-HTTP media location stays outside the URI renderer contract."""
        body = plistlib.dumps(
            {
                "uuid": str(uuid.uuid4()),
                "Content-Location": "file:///unused-airplay-fixture.mp4",
                "Start-Position-Seconds": 0.0,
            },
            fmt=plistlib.FMT_BINARY,
        )
        self.assertEqual(self.request("POST", "/play", body)[0], 400)
        time.sleep(0.25)
        self.assertEqual(self.host.actions, [])
        self.assertEqual(self.host.captures, {})
        self.assertIsNone(self.process.poll())

    def test_audio_only_uri_never_acquires_video_ownership(self) -> None:
        """A real AAC-only HTTP source may be inspected without waking the projector."""
        source = self.folder / "audio-only.mp4"
        checked(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-threads",
                "2",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=997:sample_rate=44100",
                "-t",
                "2",
                "-c:a",
                "aac",
                "-ac",
                "2",
                "-b:a",
                "96k",
                "-movflags",
                "+faststart",
                str(source),
            ]
        )
        contacted = self.observe_source_connections()
        self.play(source.name)
        self.assertTrue(contacted.wait(3), self.log_path.read_text())
        time.sleep(3)
        self.assertEqual(self.host.actions, [], self.log_path.read_text())
        self.assertEqual(self.host.captures, {})
        self.assertIsNone(self.process.poll())
        self.assertEqual(self.request("POST", "/stop")[0], 200)

    def test_hevc_uri_is_reported_before_any_video_ownership(self) -> None:
        """Unsupported encoded video fails explicitly without starting a TS owner."""
        source = self.folder / "unsupported-hevc.mp4"
        checked(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-threads",
                "2",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=160x90:rate=15",
                "-t",
                "1",
                "-c:v",
                "libx265",
                "-preset",
                "ultrafast",
                "-threads",
                "2",
                "-x265-params",
                "log-level=error:pools=1:frame-threads=1:bframes=0",
                "-movflags",
                "+faststart",
                str(source),
            ]
        )
        self.play(source.name)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if "reason=unsupported_codec" in self.log_path.read_text():
                break
            time.sleep(0.05)
        else:
            self.fail(
                "Native unsupported-codec outcome missing:\n"
                + self.log_path.read_text()
            )
        self.assertEqual(self.host.actions, [])
        self.assertEqual(self.host.captures, {})
        self.assertIsNone(self.process.poll())
        self.assertNotIn("private_source_marker", self.log_path.read_text())

    def stop_after_http_reset(self) -> None:
        """Reconnect through the bounded listener reset after terminal playback info."""
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                status, _ = self.request("POST", "/stop")
            except (OSError, HTTPException):
                time.sleep(0.05)
                continue
            self.assertEqual(status, 200)
            return
        self.fail("AirPlay HTTP listener did not return after its terminal reset")

    def test_stop_after_eof_cancels_retained_host_owner(self) -> None:
        """An explicit stop still fences Kodi after the native source reached EOS."""
        source = make_uri_fixture(self.folder)
        self.play(source.name)
        url, capture = self.capture()
        self.host.release.set()
        self.assertTrue(capture.done.wait(8), self.log_path.read_text())
        self.assertIsNone(capture.error, self.log_path.read_text())
        self.assertTrue(capture.data)
        self.info()  # Terminal info requests the upstream automatic HLS cleanup.
        time.sleep(0.25)
        self.assertFalse(any(a["operation"] == "stop" for a in self.host.actions))
        self.stop_after_http_reset()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if any(
                action["operation"] == "stop" and action["session_id"] in url
                for action in self.host.actions
            ):
                return
            time.sleep(0.03)
        self.fail("Explicit stop after native EOF did not cancel its host owner")

    def test_stale_airplay_session_cannot_control_a_new_video_owner(self) -> None:
        """An older phone session cannot pause, seek or stop a replacement URI."""
        source = make_uri_fixture(self.folder)
        old_session = self.session
        self.play(source.name)
        self.capture()
        self.session = str(uuid.uuid4()).upper()
        current_session = self.session
        self.play(source.name)
        current_url, capture = self.capture(1)
        self.session = old_session
        for path in ("/rate?value=0", "/scrub?position=1", "/stop"):
            with self.subTest(path=path):
                self.assertEqual(self.request("POST", path)[0], 409)
        self.session = current_session
        self.host.release.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if self.info().get("rate") == 1:
                break
            time.sleep(0.03)
        else:
            self.fail("Stale control changed the current source playback state")
        self.assertFalse(capture.done.is_set())
        self.assertEqual(
            len([a for a in self.host.actions if a["operation"] == "start"]), 2
        )
        self.assertFalse(
            any(
                a["operation"] == "stop" and a["session_id"] in current_url
                for a in self.host.actions
            )
        )
        self.assertEqual(self.request("POST", "/stop")[0], 200)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if any(
                a["operation"] == "stop" and a["session_id"] in current_url
                for a in self.host.actions
            ):
                return
            time.sleep(0.03)
        self.fail("The current AirPlay session could not cancel its own stream")

    def test_rate_zero_before_preroll_reaches_host_after_first_media(self) -> None:
        """An initial pause must not disappear before the relay admits its first TS."""
        source = make_uri_fixture(self.folder)
        source_bytes = threading.Event()
        self.addCleanup(source_bytes.set)
        handler = self.assets.RequestHandlerClass

        def gated(
            *args: object, **kwargs: object
        ) -> http.server.BaseHTTPRequestHandler:
            if not source_bytes.wait(5):
                message = "Fixture source was not released after initial pause"
                raise TimeoutError(message)
            return handler(*args, **kwargs)

        self.assets.RequestHandlerClass = gated
        self.play(source.name)
        self.assertEqual(self.request("POST", "/rate?value=0")[0], 200)
        self.assertEqual(self.host.actions, [])
        source_bytes.set()
        url, _ = self.capture()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if any(
                a["operation"] == "pause" and a["session_id"] in url
                for a in self.host.actions
            ):
                break
            time.sleep(0.03)
        else:
            self.fail("The initial pause was lost before native TS admission")
        self.host.release.set()
        time.sleep(0.25)
        self.assertEqual(self.info()["rate"], 0)
        self.assertAlmostEqual(self.info()["position"], 0.0, delta=0.05)
        self.assertEqual(self.request("POST", "/stop")[0], 200)
