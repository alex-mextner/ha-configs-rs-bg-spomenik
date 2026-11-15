"""Keep saved history until the native player has an initialized clock."""

# Preserve nonpackage unittest discovery and actual unittest assertions.
# ruff: noqa: PT009, INP001
import json
import runpy
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

fixture = SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_host_kodi_media.py")))
)


class CaptureClockTests(unittest.TestCase):
    """Exercise real periodic capture and stop with no native services."""

    @classmethod
    def setUpClass(cls) -> None:
        fixture.KodiMediaTests.setUpClass()
        cls.media = fixture.KodiMediaTests.media

    def setUp(self) -> None:
        self.fixture = fixture.KodiMediaTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.catalog = self.fixture.catalog
        torrent = self.fixture.torrent(episodes=1, completed=1)
        self.catalog.ingest([torrent], now=100)
        selected = self.catalog.select("series")
        self.key = selected["content_key"]
        self.file = selected["library_path"]
        self.catalog.progress(self.key, position=731, total=2400, playcount=0, now=200)
        self.playing = True
        self.sample = (0.0, 0.0)
        self.final_details: dict[str, Any] | None = None
        self.calls: list[str] = []
        self.controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                self.rpc,
                self.forbidden,
                list,
                lambda: True,
                lambda *_args, **_kwargs: None,
            ),
        )

    @staticmethod
    def forbidden(*_args: object, **_kwargs: object) -> None:
        """Forbid native download mutations in a playback-only fixture."""
        message = "unexpected_download_mutation"
        raise AssertionError(message)

    def rpc(self, method: str, _params: dict[str, Any]) -> Any:
        """Model opening, initialized playback and unavailable final details."""
        self.calls.append(method)
        if method == "Player.GetActivePlayers":
            return [{"playerid": 1, "type": "video"}] if self.playing else []
        if method == "Player.GetItem":
            return {"item": {"file": self.file}}
        if method == "Player.GetProperties":
            position, total = self.sample
            return {
                "time": {
                    "seconds": int(position),
                    "milliseconds": int(position % 1 * 1000),
                },
                "totaltime": {"seconds": total},
                "speed": 0,
            }
        if method == "Files.GetFileDetails":
            if self.final_details is not None:
                return {"filedetails": self.final_details}
            message = "opening_failed_details_unavailable"
            raise RuntimeError(message)
        raise AssertionError(method)

    def assert_progress(self, position: float, total: float) -> None:
        """Check both the live catalogue and its actual durable JSON."""
        for items in (
            self.catalog.state["items"],
            json.loads(self.catalog.path.read_text())["items"],
        ):
            self.assertEqual(items[self.key]["progress"]["position"], position)
            self.assertEqual(items[self.key]["progress"]["total"], total)
            self.assertEqual(items[self.key]["progress"]["playcount"], 0)

    def test_failed_opening_does_not_erase_saved_resume(self) -> None:
        """The first zero clock cannot become a durable playback observation."""
        before = self.catalog.path.read_bytes()
        self.controller.capture()
        self.assert_progress(731, 2400)
        self.assertEqual(self.catalog.path.read_bytes(), before)
        self.playing = False
        self.controller.capture()
        self.assert_progress(731, 2400)
        self.assertIsNone(self.controller.active)

    def test_buffering_after_valid_sample_preserves_it_when_stop_details_fail(
        self,
    ) -> None:
        """A transient zero clock keeps the last valid sample for finalization."""
        self.sample = (752.5, 2400.0)
        self.controller.capture()
        self.sample = (0.0, 0.0)
        self.controller.capture()
        self.assert_progress(752.5, 2400)
        self.playing = False
        self.controller.capture()
        self.assertIn("Files.GetFileDetails", self.calls)
        self.assert_progress(752.5, 2400)
        self.assertIsNone(self.controller.active)

    def test_initialized_zero_clock_is_a_real_rewind(self) -> None:
        """A known duration keeps an explicit zero playback position valid."""
        self.sample = (0.0, 2400.0)
        self.controller.capture()
        self.assert_progress(0, 2400)
        self.assertEqual(self.controller.active["position"], 0)

    def test_native_stop_can_still_clear_resume(self) -> None:
        """Ignoring buffering does not suppress a valid final native reset."""
        self.sample = (731.0, 2400.0)
        self.controller.capture()
        self.sample = (0.0, 0.0)
        self.controller.capture()
        self.final_details = {
            "playcount": 0,
            "resume": {"position": 0, "total": 2400},
        }
        self.playing = False
        self.controller.capture()
        self.assert_progress(0, 2400)
        self.assertIsNone(self.controller.active)


if __name__ == "__main__":
    unittest.main()
