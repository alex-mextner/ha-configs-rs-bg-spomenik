"""Generated NFO identities remain authoritative across metadata correction."""

# Preserve nonpackage unittest discovery and actual unittest assertions.
# ruff: noqa: PT009, PT027, INP001
import copy
import importlib.util
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]


class MediaNfoTests(unittest.TestCase):
    """Exercise metadata changes through real isolated catalogue ingestion."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "media_nfo_tests", ROOT / "scripts/host/ha_kodi_media.py"
        )
        if spec is None or spec.loader is None:
            message = "fixture_module_unavailable"
            raise ImportError(message)
        cls.media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.media)

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ha-nfo-regression-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.download = self.base / "downloads"
        self.download.mkdir()
        self.catalog = self.media.MediaCatalog(
            self.base / "state",
            self.base / "library",
            self.base / "metainfo",
            minimum_size=1,
        )

    def torrent(self, names: list[str], complete: int, *, title: str) -> dict[str, Any]:
        files = []
        for index, name in enumerate(names):
            length = 1024 if index == 0 else 128
            done = length if index >= len(names) - complete else 0
            path = self.download / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if done:
                path.write_bytes(b"x" * length)
            files.append({"name": name, "length": length, "bytesCompleted": done})
        return {
            "id": 7,
            "hashString": "a" * 40,
            "name": title,
            "downloadDir": str(self.download),
            "addedDate": 10,
            "status": 4,
            "files": files,
            "fileStats": [
                {"wanted": True, "bytesCompleted": row["bytesCompleted"]}
                for row in files
            ],
        }

    @staticmethod
    def write_nfo(
        path: Path, tag: str, fields: dict[str, Any], ids: dict[str, str]
    ) -> bytes:
        node = ET.Element(tag)
        for name, value in fields.items():
            ET.SubElement(node, name).text = str(value)
        for provider, value in ids.items():
            ET.SubElement(node, "uniqueid", {"type": provider}).text = value
        data = ET.tostring(node)
        path.write_bytes(data)
        return data

    @staticmethod
    def ids(node: ET.Element) -> dict[str, str]:
        return {child.get("type"): child.text for child in node.findall("uniqueid")}

    def ingest(self, torrent: dict[str, Any]) -> dict[str, Any]:
        result = self.catalog.ingest([torrent], now=100)
        self.assertEqual(result["errors"], [])
        return result

    def import_generated(
        self, selected: dict[str, Any], node: ET.Element, show: ET.Element | None = None
    ) -> None:
        row = {
            "file": selected["library_path"],
            "title": node.findtext("title"),
            "uniqueid": self.ids(node),
            "year": int(node.findtext("year") or 0),
            "playcount": 0,
            "lastplayed": "",
            "resume": {"position": 0, "total": 2400},
        }
        rows = {"movies": [], "episodes": [], "tvshows": []}
        if show is None:
            rows["movies"] = [{**row, "movieid": 1}]
        else:
            rows["episodes"] = [
                {
                    **row,
                    "episodeid": 1,
                    "tvshowid": 1,
                    "season": int(node.findtext("season")),
                    "episode": int(node.findtext("episode")),
                    "showtitle": show.findtext("title"),
                }
            ]
            rows["tvshows"] = [
                {
                    "tvshowid": 1,
                    "title": show.findtext("title"),
                    "uniqueid": self.ids(show),
                }
            ]
        methods = {
            "VideoLibrary.GetMovies": "movies",
            "VideoLibrary.GetEpisodes": "episodes",
            "VideoLibrary.GetTVShows": "tvshows",
        }

        def rpc(method: str, _params: dict[str, Any]) -> dict[str, Any]:
            field = methods[method]
            return {
                field: copy.deepcopy(rows[field]),
                "limits": {"total": len(rows[field])},
            }

        controller = self.media.MediaController(
            self.catalog,
            self.media.MediaServices(
                rpc, None, None, lambda: True, lambda *_args, **_kwargs: None
            ),
        )
        controller.import_library()

    def test_extra_requires_conflict_without_any_shared_matching_provider(self) -> None:
        torrent = self.torrent(
            ["Feature.mkv", "Feature.trailer.mkv"], complete=1, title="Feature"
        )
        primary = self.download / "Feature.nfo"
        extra = self.download / "Feature.trailer.nfo"
        self.write_nfo(
            primary, "movie", {"title": "Feature"}, {"tmdb": "10", "imdb": "tt001"}
        )
        for ids in (
            {"imdb": "tt001"},
            {"tvdb": "20"},
            {"tmdb": "20", "imdb": "tt001"},
        ):
            with self.subTest(ids=ids):
                self.write_nfo(extra, "movie", {"title": "Feature"}, ids)
                self.ingest(torrent)
                with self.assertRaisesRegex(
                    self.media.MediaError, "^no_completed_media$"
                ):
                    self.catalog.select("movies")

    def test_explicitly_distinct_feature_remains_selectable(self) -> None:
        torrent = self.torrent(
            ["Feature.mkv", "Second.mkv"], complete=1, title="Feature"
        )
        self.write_nfo(
            self.download / "Feature.nfo", "movie", {"title": "Feature"}, {"tmdb": "10"}
        )
        self.write_nfo(
            self.download / "Second.nfo", "movie", {"title": "Second"}, {"tmdb": "20"}
        )
        self.ingest(torrent)
        selected = self.catalog.select("movies")
        self.assertEqual(selected["provider_ids"], {"tmdb": "20"})
        self.assertEqual(selected["asset_id"], "a" * 40 + ":1")

    def test_corrected_movie_identity_roundtrips_without_reclaiming_old_content(
        self,
    ) -> None:
        torrent = self.torrent(["Feature.mkv"], complete=1, title="Feature")
        source = self.download / "Feature.nfo"
        self.write_nfo(
            source,
            "movie",
            {"title": "Feature", "year": 2001, "plot": "Retained description"},
            {"tmdb": "10", "imdb": "tt001"},
        )
        self.ingest(torrent)
        generated = Path(self.catalog.select("movies")["library_path"]).with_suffix(
            ".nfo"
        )
        old = self.media.parse_nfo(generated.read_bytes())
        ET.SubElement(old, "id").text = "10"
        ET.SubElement(
            old, "uniqueid", {"type": "local", "default": "true"}
        ).text = "custom"
        generated.write_bytes(ET.tostring(old))
        updated_source = self.write_nfo(
            source,
            "movie",
            {"title": "Feature", "year": 2001},
            {"tmdb": "20", "imdb": "tt002"},
        )
        self.catalog.state["pending_scan"] = []
        self.assertEqual(self.ingest(torrent)["pending_scan"], ["Movies"])
        selected = self.catalog.select("movies")
        node = self.media.parse_nfo(generated.read_bytes())
        self.assertEqual(
            self.ids(node), {"tmdb": "20", "imdb": "tt002", "local": "custom"}
        )
        self.assertIsNone(node.find("id"))
        self.assertEqual(
            [
                (n.get("type"), n.text)
                for n in node.findall("uniqueid")
                if n.get("default") == "true"
            ],
            [("tmdb", "20")],
        )
        self.assertIn("Retained description", node.findtext("plot"))
        self.assertEqual(source.read_bytes(), updated_source)
        self.import_generated(selected, node)
        self.assertEqual(
            self.catalog.select("movies")["provider_ids"],
            {"tmdb": "20", "imdb": "tt002"},
        )

    def test_existing_show_nfo_tracks_enrichment_and_title_correction(self) -> None:
        torrent = self.torrent(["Old.Show.S01E01.mkv"], complete=1, title="Old Show")
        source = self.download / "tvshow.nfo"
        self.write_nfo(source, "tvshow", {"title": "Old Show"}, {})
        self.write_nfo(
            self.download / "Old.Show.S01E01.nfo",
            "episodedetails",
            {"title": "Pilot", "season": 1, "episode": 1},
            {},
        )
        self.ingest(torrent)
        selected = self.catalog.select("series")
        generated = Path(selected["library_path"]).parent.parent / "tvshow.nfo"
        original_path = generated
        self.write_nfo(source, "tvshow", {"title": "Old Show"}, {"tvdb": "10"})
        self.ingest(torrent)
        source_bytes = self.write_nfo(
            source, "tvshow", {"title": "New Show"}, {"tvdb": "10", "imdb": "tt001"}
        )
        self.catalog.state["pending_scan"] = []
        self.assertEqual(self.ingest(torrent)["pending_scan"], ["Series"])
        selected = self.catalog.select("series")
        self.assertEqual(
            Path(selected["library_path"]).parent.parent / "tvshow.nfo", original_path
        )
        show = self.media.parse_nfo(generated.read_bytes())
        self.assertEqual(show.findtext("title"), "New Show")
        self.assertEqual(self.ids(show), {"tvdb": "10", "imdb": "tt001"})
        self.assertEqual(source.read_bytes(), source_bytes)
        episode = self.media.parse_nfo(
            Path(selected["library_path"]).with_suffix(".nfo").read_bytes()
        )
        self.import_generated(selected, episode, show)
        self.assertEqual(
            self.catalog.select("series")["show_provider_ids"],
            {"tvdb": "10", "imdb": "tt001"},
        )
        self.catalog.state["pending_scan"] = []
        self.assertEqual(self.ingest(torrent)["pending_scan"], [])

    def test_progress_only_update_does_not_request_metadata_rescan(self) -> None:
        torrent = self.torrent(["Feature.mkv"], complete=1, title="Feature")
        self.ingest(torrent)
        selected = self.catalog.select("movies")
        item = self.catalog.state["items"][selected["content_key"]]
        item["progress"] = {"playcount": 1, "position": 731, "total": 2400}
        self.catalog.state["pending_scan"] = []
        self.assertEqual(self.ingest(torrent)["pending_scan"], [])
        node = self.media.parse_nfo(
            Path(selected["library_path"]).with_suffix(".nfo").read_bytes()
        )
        self.assertEqual(node.findtext("resume/position"), "731")
        self.assertEqual(node.findtext("playcount"), "1")
