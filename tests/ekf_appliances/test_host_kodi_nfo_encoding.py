"""Malformed optional NFO encoding must not hide a completed local video."""

# Preserve nonpackage discovery and actual unittest assertions.
# ruff: noqa: PT009, INP001
import importlib.util
import tempfile
import unittest
from pathlib import Path

HOST = Path(__file__).resolve().parents[2] / "scripts/host"


class NfoEncodingTests(unittest.TestCase):
    """Exercise completed-media ingestion without native or network services."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "ha_kodi_nfo_encoding_test", HOST / "ha_kodi_media.py"
        )
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def test_unknown_sidecar_encoding_keeps_completed_movie_selectable(self) -> None:
        """A sidecar decoding failure must fall back to the video filename."""
        with tempfile.TemporaryDirectory(prefix="ha-kodi-nfo-") as directory:
            root = Path(directory)
            video = root / "Example.Movie.2020.mkv"
            video.write_bytes(b"completed video fixture")
            video.with_suffix(".nfo").write_bytes(
                b'<?xml version="1.0" encoding="not-a-real-encoding"?><movie/>'
            )
            catalog = self.media.MediaCatalog(
                root / "state", root / "library", root / "torrents", minimum_size=1
            )
            catalog.add_local([video], "movies")
            selected = catalog.select("movies")
            self.assertEqual(selected["media_type"], "movies")
            self.assertEqual(len(catalog.state["items"]), 1)
            self.assertTrue(selected["available"])


if __name__ == "__main__":
    unittest.main()
