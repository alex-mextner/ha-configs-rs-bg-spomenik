"""Private read-only discovery of Kodi progress outside its movie/episode library."""

# Preserve nonpackage pytest/unittest discovery and real unittest assertions.
# ruff: noqa: PT009, PT027, INP001
import importlib.util
import io
import json
import multiprocessing
import runpy
import sqlite3
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import closing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

JsonObject = dict[str, Any]
RPC = Callable[[str, JsonObject], Any]

ROOT = Path(__file__).resolve().parents[2]
HOST = ROOT / "scripts/host"


def _history_import_worker(paths: dict[str, str], connection: Any) -> None:
    """Run the real CLI in another process with only native RPC reads replaced."""
    sys.path.insert(0, str(HOST))
    try:
        history = importlib.import_module("ha_kodi_media_history")
        calls = []

        def rpc(method: str, _params: JsonObject) -> JsonObject:
            calls.append(method)
            rows = {
                "Application.GetProperties": {"name": "Kodi", "version": {}},
                "VideoLibrary.GetTVShows": {"tvshows": []},
                "VideoLibrary.GetMovies": {
                    "movies": [
                        {
                            "movieid": 1,
                            "title": "Recovered",
                            "file": paths["movie"],
                            "playcount": 1,
                            "lastplayed": "2026-01-01 12:00:00",
                            "resume": {"position": 0, "total": 1200},
                        }
                    ]
                },
                "VideoLibrary.GetEpisodes": {"episodes": []},
            }
            return rows[method]

        args = SimpleNamespace(
            env_file=Path(paths["env"]),
            state_dir=Path(paths["state"]),
            native_db=None,
            checkpoint_dir=None,
        )
        output = io.StringIO()
        with (
            tempfile.TemporaryDirectory(
                prefix="history-worker-", dir=Path(paths["state"]).parent
            ) as log_directory,
            patch.object(history.tempfile, "mkdtemp", return_value=log_directory),
            patch.object(history, "arguments", return_value=args),
            patch.object(history, "kodi_rpc", return_value=rpc),
            redirect_stdout(output),
        ):
            result = history.main()
        connection.send(
            {
                "returncode": result,
                "rpc_calls": len(calls),
                "events": [json.loads(row) for row in output.getvalue().splitlines()],
            }
        )
    finally:
        connection.close()
        sys.path.remove(str(HOST))


class NativeFileHistoryTests(unittest.TestCase):
    """Exercise durable media state against isolated native/RPC fixtures."""

    @classmethod
    def setUpClass(cls) -> None:
        sys.path.insert(0, str(HOST))
        try:
            spec = importlib.util.spec_from_file_location(
                "ha_kodi_history_test", HOST / "ha_kodi_media_history.py"
            )
            cls.history = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.history)
        finally:
            sys.path.remove(str(HOST))

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="ha-native-history-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.movie = self.base / "downloads/Old.Movie.2001.mkv"
        self.database = self.base / "MyVideos131.db"
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.executescript(
                "CREATE TABLE path(idPath INTEGER PRIMARY KEY, strPath TEXT);"
                "CREATE TABLE files(idFile INTEGER PRIMARY KEY,idPath INTEGER,"
                "strFilename TEXT,playCount INTEGER,lastPlayed TEXT);"
                "CREATE TABLE bookmark(idBookmark INTEGER PRIMARY KEY,idFile INTEGER,"
                "type INTEGER,timeInSeconds REAL,totalTimeInSeconds REAL);"
                "CREATE TABLE movie(idFile INTEGER);CREATE TABLE episode(idFile INTEGER);"
            )
            connection.execute(
                "INSERT INTO path VALUES(1,?)", (str(self.movie.parent) + "/",)
            )
            connection.execute("INSERT INTO path VALUES(2,'plugin://fixture/')")
            connection.executemany(
                "INSERT INTO files VALUES(?,?,?,?,?)",
                [
                    (1, 1, self.movie.name, 1, "2026-01-01 12:00:00"),
                    (2, 2, "remote.mkv", 1, "2026-01-01 12:00:00"),
                    (3, 1, "Unplayed.mkv", 0, None),
                    (4, 1, "Indexed.mkv", 1, "2026-01-01 12:00:00"),
                ],
            )
            connection.execute("INSERT INTO movie VALUES(4)")
        self.catalog = self.history.MediaCatalog(
            self.base / "state",
            self.base / "library",
            self.base / "torrents",
            minimum_size=1,
        )
        self.calls = []

        def rpc(method: str, params: JsonObject) -> None:
            self.calls.append((method, params))
            self.assertEqual(method, "Files.GetFileDetails")
            self.assertEqual(params["file"], str(self.movie))
            message = "missing_native_file"
            raise self.history.MediaError(message)

        self.controller = self.history.MediaController(
            self.catalog,
            self.history.MediaServices(
                rpc, None, None, lambda: True, lambda *_args, **_kwargs: None
            ),
        )

    def import_history(self) -> Any:
        return self.history.import_native_files(
            self.controller,
            self.database,
            self.base / "checkpoints",
            covered_paths={str(self.movie.parent / "Indexed.mkv")},
        )

    def test_deleted_direct_file_watch_state_survives_native_database_removal(
        self,
    ) -> None:
        before = self.database.read_bytes()
        self.assertFalse(self.movie.exists())
        result = self.import_history()
        self.assertEqual(result["files"], 1)
        self.assertEqual(result["watched"], 1)
        self.assertEqual(result["skipped_paths"], 1)
        self.assertEqual(result["rpc_unavailable"], 1)
        self.assertEqual(self.database.read_bytes(), before)
        checkpoint = Path(result["checkpoint"])
        self.assertEqual(checkpoint.stat().st_mode & 0o777, 0o600)
        self.database.unlink()
        restored = self.history.MediaCatalog(
            self.base / "state",
            self.base / "library",
            self.base / "torrents",
            minimum_size=1,
        )
        key = restored.find_path(str(self.movie))
        self.assertEqual(restored.state["items"][key]["progress"]["playcount"], 1)
        self.assertEqual(restored.summary()["available"], 0)
        with self.assertRaises(self.history.MediaError):
            restored.select("movies")
        self.movie.parent.mkdir()
        self.movie.write_bytes(b"fixture video")
        restored.add_local([self.movie], "movies")
        self.assertEqual(len(restored.state["items"]), 1)
        self.assertEqual(restored.select("movies")["resume"]["playcount"], 1)

    def test_non_http_history_url_is_rejected_before_connection(self) -> None:
        for url in ("file:///private-fixture", "ftp://example.invalid/history"):
            with (
                self.subTest(url=url),
                patch.object(self.history.http.client, "HTTPConnection") as plain,
                patch.object(self.history.http.client, "HTTPSConnection") as secure,
                self.assertRaisesRegex(
                    self.history.MediaError, "kodi_history_url_invalid"
                ),
            ):
                self.history.kodi_rpc({"KODI_JSONRPC_URL": url})
            plain.assert_not_called()
            secure.assert_not_called()

    def test_missing_file_resume_is_preserved_without_an_rpc_playcount(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE files SET playCount=0 WHERE idFile=1")
            connection.execute("INSERT INTO bookmark VALUES(1,1,1,731,2400)")
        with patch.object(
            self.controller, "rpc", return_value={"filedetails": {"playcount": 0}}
        ):
            result = self.import_history()
        self.assertEqual(result["resume"], 1)
        key = self.catalog.find_path(str(self.movie))
        self.assertEqual(self.catalog.state["items"][key]["progress"]["position"], 731)
        self.assertEqual(self.catalog.state["items"][key]["progress"]["total"], 2400)

    def test_direct_file_history_survives_repeated_torrent_reconciliation(self) -> None:
        self.movie = self.movie.with_name("Feature.mkv")
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                "UPDATE files SET strFilename=? WHERE idFile=1", (self.movie.name,)
            )
            connection.execute("INSERT INTO bookmark VALUES(1,1,1,731,2400)")
        self.import_history()
        original_key = self.catalog.find_path(str(self.movie))
        self.movie.parent.mkdir()
        self.movie.write_bytes(b"fixture video")
        torrent = {
            "hashString": "a" * 40,
            "name": "Feature",
            "downloadDir": str(self.movie.parent),
            "status": 6,
            "files": [
                {
                    "name": self.movie.name,
                    "length": self.movie.stat().st_size,
                    "bytesCompleted": self.movie.stat().st_size,
                }
            ],
            "fileStats": [
                {"wanted": True, "bytesCompleted": self.movie.stat().st_size}
            ],
        }
        for now in (100, 200, 300):
            self.catalog.ingest([torrent], now=now)
            selected = self.catalog.select("movies")
            self.assertEqual(selected["content_key"], original_key)
            self.assertEqual(selected["resume"]["playcount"], 1)
            self.assertEqual(selected["resume"]["position"], 731)
        self.assertEqual(len(self.catalog.state["items"]), 1)

    def test_index_between_rpc_enumeration_and_snapshot_keeps_watched_path(
        self,
    ) -> None:
        """A newly indexed movie must not disappear between both read passes."""

        def rpc(method: str, _params: JsonObject) -> JsonObject:
            fields = {
                "VideoLibrary.GetTVShows": "tvshows",
                "VideoLibrary.GetMovies": "movies",
                "VideoLibrary.GetEpisodes": "episodes",
            }
            if method in fields:
                return {fields[method]: []}
            return {"filedetails": {}}

        with patch.object(self.controller, "rpc", side_effect=rpc):
            self.controller.import_library(restore=False)
            with closing(sqlite3.connect(self.database)) as connection, connection:
                connection.execute("INSERT INTO movie VALUES(1)")
            self.import_history()
        key = self.catalog.find_path(str(self.movie))
        self.assertIsNotNone(key)
        self.assertEqual(self.catalog.state["items"][key]["progress"]["playcount"], 1)

    def test_environment_file_preserves_spaces_and_semicolon_comments(self) -> None:
        """Systemd accepts interior whitespace and both full-line comments."""
        path = self.base / "fixture.env"
        path.write_text(
            "  ; comment with = ignored\n"
            "# another comment\n"
            "a line without an assignment\n"
            "KODI_PASSWORD=  two words \t\r\n"
            "KODI_LIBRARY_DIR=/srv/Media Archive/Kodi\n"
        )
        self.assertEqual(
            self.history.read_environment(path),
            {
                "KODI_PASSWORD": "two words",
                "KODI_LIBRARY_DIR": "/srv/Media Archive/Kodi",
            },
        )

    def test_environment_unquoted_quotes_and_shell_text_remain_literal(self) -> None:
        """Reading configuration must not perform shell interpolation."""
        path = self.base / "literal.env"
        path.write_text(
            'VALUE=prefix"quoted" $HOME $(touch forbidden) ; # suffix\nEMPTY=\n'
        )
        self.assertEqual(
            self.history.read_environment(path),
            {
                "VALUE": 'prefix"quoted" $HOME $(touch forbidden) ; # suffix',
                "EMPTY": "",
            },
        )

    def test_combined_import_keeps_current_rpc_mark_unwatched(self) -> None:
        """A stale SQLite watched count cannot override this RPC import."""
        row = {
            "movieid": 7,
            "title": "Old Movie",
            "year": 2001,
            "file": str(self.movie),
            "playcount": 1,
            "lastplayed": "2026-01-01 12:00:00",
            "resume": {"position": 0, "total": 1200},
        }

        def rpc(method: str, _params: JsonObject) -> JsonObject:
            return {
                "VideoLibrary.GetTVShows": {"tvshows": []},
                "VideoLibrary.GetMovies": {"movies": [row]},
                "VideoLibrary.GetEpisodes": {"episodes": []},
                "Files.GetFileDetails": {"filedetails": {}},
            }[method]

        with patch.object(self.controller, "rpc", side_effect=rpc):
            self.controller.import_library(restore=False)
            row["playcount"] = 0
            result = self.history.import_existing_history(
                self.controller, self.database, self.base / "checkpoints"
            )
        key = self.catalog.find_path(str(self.movie))
        self.assertEqual(result["direct_files"]["covered_by_rpc"], 1)
        self.assertEqual(self.catalog.state["items"][key]["progress"]["playcount"], 0)

    def test_combined_import_covers_a_file_indexed_after_rpc_movies(self) -> None:
        """Exercise the production orchestration across the indexing boundary."""
        inserted = False

        def rpc(method: str, _params: JsonObject) -> JsonObject:
            nonlocal inserted
            if method == "VideoLibrary.GetEpisodes" and not inserted:
                with closing(sqlite3.connect(self.database)) as connection, connection:
                    connection.execute("INSERT INTO movie VALUES(1)")
                inserted = True
            return {
                "VideoLibrary.GetTVShows": {"tvshows": []},
                "VideoLibrary.GetMovies": {"movies": []},
                "VideoLibrary.GetEpisodes": {"episodes": []},
                "Files.GetFileDetails": {"filedetails": {}},
            }[method]

        with patch.object(self.controller, "rpc", side_effect=rpc):
            result = self.history.import_existing_history(
                self.controller, self.database, self.base / "checkpoints"
            )
        self.assertEqual(result["direct_files"]["files"], 2)
        key = self.catalog.find_path(str(self.movie))
        self.assertEqual(self.catalog.state["items"][key]["progress"]["playcount"], 1)

    def test_environment_quoted_multiline_and_documented_escapes(self) -> None:
        """Quotes and backslashes follow EnvironmentFile rather than shlex."""
        path = self.base / "multiline.env"
        path.write_text(
            "SINGLE=' first\nsecond\\literal '  \n"
            'DOUBLE="a\\q \\$HOME \\"quote\\" \\\\\\next"\n'
            "CONTINUED=one\\\n two\n"
            "ESCAPED_SPACE=tail\\ \n"
            "VALUE=earlier\nVALUE=later\n"
        )
        self.assertEqual(
            self.history.read_environment(path),
            {
                "SINGLE": " first\nsecond\\literal ",
                "DOUBLE": 'a\\q $HOME "quote" \\\\next',
                "CONTINUED": "one two",
                "ESCAPED_SPACE": "tail ",
                "VALUE": "later",
            },
        )

    def _run_import_process(self, paths: dict[str, str]) -> JsonObject:
        context = multiprocessing.get_context("spawn")
        receiving, sending = context.Pipe(duplex=False)
        process = context.Process(
            target=runpy.run_path,
            args=(str(Path(__file__).resolve()),),
            kwargs={
                "run_name": "__history_fixture_worker__",
                "init_globals": {
                    "_HISTORY_WORKER_PATHS": paths,
                    "_HISTORY_WORKER_CONNECTION": sending,
                },
            },
        )
        process.start()
        sending.close()
        try:
            self.assertTrue(receiving.poll(10), "bounded history worker did not finish")
            result = receiving.recv()
            process.join(5)
            self.assertEqual(process.exitcode, 0)
            logs = {
                Path(event["log_path"])
                for event in result["events"]
                if "log_path" in event
            }
            self.assertEqual(len(logs), 1)
            log_path = logs.pop()
            self.assertTrue(log_path.is_relative_to(self.base))
            self.assertFalse(log_path.parent.exists())
            return result
        finally:
            if process.is_alive():
                process.terminate()
                process.join(5)
            receiving.close()

    def test_cli_refuses_active_writer_then_preserves_both_histories(self) -> None:
        """No stale independent catalogue may replace either writer's changes."""
        environment = self.base / "writer.env"
        environment.write_text(
            f"KODI_LIBRARY_DIR={self.base / 'library'}\n"
            f"TRANSMISSION_TORRENT_DIR={self.base / 'torrents'}\n"
        )
        paths = {
            "env": str(environment),
            "state": str(self.base / "writer-state"),
            "movie": str(self.movie),
        }
        source_hash = "a" * 40
        with self.history.CatalogWriterLease(paths["state"]):
            bridge = self.history.MediaCatalog(
                paths["state"], self.base / "library", self.base / "torrents"
            )
            bridge.state["sources"][source_hash] = {"source_name": "registered"}
            bridge.save()
            before = bridge.path.read_bytes()
            refused = self._run_import_process(paths)
            self.assertEqual(refused["returncode"], 1)
            self.assertEqual(refused["rpc_calls"], 0)
            self.assertEqual(refused["events"][-1]["error"], "catalog_in_use")
            self.assertEqual(bridge.path.read_bytes(), before)
        imported = self._run_import_process(paths)
        self.assertEqual(imported["returncode"], 0, imported)
        with self.history.CatalogWriterLease(paths["state"]):
            reloaded = self.history.MediaCatalog(
                paths["state"], self.base / "library", self.base / "torrents"
            )
            self.assertIn(source_hash, reloaded.state["sources"])
            key = reloaded.find_path(str(self.movie))
            self.assertEqual(reloaded.state["items"][key]["progress"]["playcount"], 1)
            reloaded.state["sources"]["b" * 40] = {"source_name": "later"}
            reloaded.save()
        durable = json.loads(reloaded.path.read_text())
        self.assertEqual(len(durable["sources"]), 2)
        self.assertEqual(durable["items"][key]["progress"]["playcount"], 1)

    def test_writer_lease_releases_after_failure_and_close_is_idempotent(self) -> None:
        """A failed import never strands a lease or removes its shared inode."""
        lease = self.history.CatalogWriterLease(self.base / "lease-state")
        inode = lease.path.stat().st_ino
        with self.assertRaisesRegex(self.history.CatalogInUseError, "catalog_in_use"):
            self.history.CatalogWriterLease(self.base / "lease-state")
        lease.close()
        lease.close()
        with (
            self.assertRaisesRegex(RuntimeError, "fixture_import_failure"),
            self.history.CatalogWriterLease(self.base / "lease-state") as fresh,
        ):
            self.assertEqual(fresh.path.stat().st_ino, inode)
            message = "fixture_import_failure"
            raise RuntimeError(message)
        with self.history.CatalogWriterLease(self.base / "lease-state") as final:
            self.assertEqual(final.path.stat().st_ino, inode)

    def test_environment_native_eof_and_comment_continuation_rules(self) -> None:
        """Match upstream EOF handling and standalone comment line boundaries."""
        cases = [
            ('VALUE="two words', {"VALUE": "two words"}),
            ("VALUE=word \\", {"VALUE": "word "}),
            ("; comment\\\nVALUE=visible\n", {"VALUE": "visible"}),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                path = self.base / "eof.env"
                path.write_text(text)
                self.assertEqual(self.history.read_environment(path), expected)

    def test_newer_native_unwatched_restart_supersedes_snapshot_playcount(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("INSERT INTO bookmark VALUES(1,1,1,731,2400)")
        details = {
            "playcount": 0,
            "lastplayed": "2026-01-02 12:00:00",
            "resume": {"position": 100, "total": 2400},
        }
        with patch.object(
            self.controller, "rpc", return_value={"filedetails": details}
        ):
            result = self.import_history()
        key = self.catalog.find_path(str(self.movie))
        progress = self.catalog.state["items"][key]["progress"]
        self.assertEqual(result["watched"], 0)
        self.assertEqual(progress["playcount"], 0)
        self.assertEqual(progress["position"], 100)

    def test_valid_native_zero_resume_supersedes_same_count_snapshot(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE files SET playCount=0 WHERE idFile=1")
            connection.execute("INSERT INTO bookmark VALUES(1,1,1,731,2400)")
        details = {
            "playcount": 0,
            "lastplayed": "2026-01-01 12:00:00",
            "resume": {"position": 0, "total": 2400},
        }
        with patch.object(
            self.controller, "rpc", return_value={"filedetails": details}
        ):
            result = self.import_history()
        key = self.catalog.find_path(str(self.movie))
        self.assertEqual(result["resume"], 0)
        self.assertEqual(self.catalog.state["items"][key]["progress"]["position"], 0)

    def test_successful_native_reset_after_snapshot_overrides_old_watch_state(
        self,
    ) -> None:
        for total, lastplayed, existing in (
            (0, "", False),
            (2400, "", False),
            (2400, "2026-01-01 12:00:00", False),
            (0, "", True),
        ):
            with self.subTest(total=total, lastplayed=lastplayed, existing=existing):
                suffix = f"reset-{total}-{bool(lastplayed)}-{existing}"
                self.catalog = self.history.MediaCatalog(
                    self.base / suffix,
                    self.base / (suffix + "-library"),
                    self.base / "torrents",
                    minimum_size=1,
                )
                self.controller.catalog = self.catalog
                with closing(sqlite3.connect(self.database)) as connection, connection:
                    connection.execute(
                        "UPDATE files SET playCount=1,lastPlayed=? WHERE idFile=1",
                        ("2026-01-01 12:00:00",),
                    )
                    connection.execute("DELETE FROM bookmark WHERE idFile=1")
                    connection.execute("INSERT INTO bookmark VALUES(1,1,1,731,2400)")
                if existing:
                    self.import_history()

                def cleared_rpc(
                    _method: str,
                    _params: JsonObject,
                    *,
                    result_total: int = total,
                    result_lastplayed: str = lastplayed,
                ) -> JsonObject:
                    with (
                        closing(sqlite3.connect(self.database)) as connection,
                        connection,
                    ):
                        connection.execute(
                            "UPDATE files SET playCount=0,lastPlayed=NULL WHERE idFile=1"
                        )
                        connection.execute("DELETE FROM bookmark WHERE idFile=1")
                    return {
                        "filedetails": {
                            "file": str(self.movie),
                            "playcount": 0,
                            "lastplayed": result_lastplayed,
                            "resume": {"position": 0, "total": result_total},
                        }
                    }

                with patch.object(self.controller, "rpc", side_effect=cleared_rpc):
                    result = self.import_history()
                self.assertEqual(result["rpc_unavailable"], 0)
                self.assertEqual(result["watched"], 0)
                self.assertEqual(result["resume"], 0)
                key = self.catalog.find_path(str(self.movie))
                progress = self.catalog.state["items"][key]["progress"]
                self.assertEqual(progress["playcount"], 0)
                self.assertEqual(progress["position"], 0)

    def test_repeated_import_observes_previously_imported_cleared_path(self) -> None:
        self.import_history()
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                "UPDATE files SET playCount=0,lastPlayed=NULL WHERE idFile=1"
            )
            connection.execute("DELETE FROM bookmark WHERE idFile=1")
        details = {
            "file": str(self.movie),
            "playcount": 0,
            "lastplayed": "",
            "resume": {"position": 0, "total": 0},
        }
        with patch.object(
            self.controller, "rpc", return_value={"filedetails": details}
        ):
            result = self.import_history()
        self.assertEqual(result["files"], 1)
        self.assertEqual(result["rpc_unavailable"], 0)
        self.assertEqual(result["watched"], 0)
        self.assertEqual(len(self.catalog.state["items"]), 1)
        key = self.catalog.find_path(str(self.movie))
        self.assertEqual(self.catalog.state["items"][key]["progress"]["playcount"], 0)

    def test_repeated_offline_snapshot_observes_complete_resume_reset(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("INSERT INTO bookmark VALUES(1,1,1,731,2400)")
        with patch.object(self.controller, "rpc", side_effect=OSError("offline")):
            self.import_history()
            with closing(sqlite3.connect(self.database)) as connection, connection:
                connection.execute(
                    "UPDATE files SET playCount=0,lastPlayed=? WHERE idFile=1",
                    ("2026-01-02 12:00:00",),
                )
                connection.execute(
                    "UPDATE bookmark SET timeInSeconds=100 WHERE idFile=1"
                )
            self.import_history()
            key = self.catalog.find_path(str(self.movie))
            self.assertEqual(
                self.catalog.state["items"][key]["progress"]["position"], 100
            )
            with closing(sqlite3.connect(self.database)) as connection, connection:
                connection.execute(
                    "UPDATE files SET playCount=0,lastPlayed=NULL WHERE idFile=1"
                )
                connection.execute("DELETE FROM bookmark WHERE idFile=1")
            result = self.import_history()
        self.assertEqual(result["files"], 1)
        self.assertEqual(result["rpc_unavailable"], 1)
        self.assertEqual(
            self.catalog.state["items"][key]["progress"],
            {"position": 0, "total": 0, "playcount": 0, "lastplayed": 0},
        )


if __name__ == "__history_fixture_worker__":
    _history_import_worker(
        globals()["_HISTORY_WORKER_PATHS"], globals()["_HISTORY_WORKER_CONNECTION"]
    )
elif __name__ == "__main__":
    unittest.main()
