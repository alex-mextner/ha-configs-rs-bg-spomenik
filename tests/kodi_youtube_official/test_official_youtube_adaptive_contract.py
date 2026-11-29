# Copyright (C) 2026 alex-mextner
"""Execute hash-bound upstream 7.4.4 methods without Kodi or real credentials."""

from __future__ import annotations

import ast
import hashlib
import html
import importlib.util
import os
import re
import unittest
import zipfile
from pathlib import Path
from random import choice
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote

REPOSITORY = Path(__file__).resolve().parents[2]
_REPAIR_SPEC = importlib.util.spec_from_file_location(
    "youtube_official_repair",
    REPOSITORY / "scripts/host/build_youtube_official_repair.py",
)
if _REPAIR_SPEC is None or _REPAIR_SPEC.loader is None:
    message = "Pinned repair builder loader is unavailable"
    raise ImportError(message)
repair = importlib.util.module_from_spec(_REPAIR_SPEC)
_REPAIR_SPEC.loader.exec_module(repair)

PREFIX = "plugin.video.youtube/resources/lib/youtube_plugin/"
PLAYER_PATH = PREFIX + "youtube/client/player_client.py"
REQUEST_PATH = PREFIX + "youtube/client/request_client.py"
METHODS_PATH = PREFIX + "kodion/utils/methods.py"
PLAYER_SHA = "29c5a3585b61f10870c98c71043c79ed8e288d769749340c82875f40961c97ac"
REQUEST_BEFORE_SHA = "816df34a46408456e4f3e95a24c6f4d8c3d267dfd737dfba9a2a3194c42aec0e"
REQUEST_AFTER_SHA = "37cde90c2e01c629d1c20809f17110fba5ef8c19d0d1aa6b7236a645f52b30da"
METHODS_SHA = "911d73000daaa9a1a722dfc95d579b638a8c78c5fc99d892a8b998a8156bc2cc"
VIDEO_ID = "W1NI3lfdMug"


class FixtureTransport:
    """Replace only base transport initialization and its external configuration."""

    def __init__(self, context: SimpleNamespace, **_kwargs: object) -> None:
        self._context = context


class FixtureLog:
    """Quiet upstream logger; no network, profile or Kodi objects."""

    debugging = False

    def debug(self, *args: object, **kwargs: object) -> None:
        pass

    def warning(self, *args: object, **kwargs: object) -> None:
        pass


def source_text(archive: zipfile.ZipFile, name: str, hashes: set[str]) -> str:
    """Reject changed upstream code before compiling the selected real methods."""
    data = archive.read(name)
    if hashlib.sha256(data).hexdigest() not in hashes:
        message = f"Unrecognized upstream source: {name}"
        raise ValueError(message)
    return data.decode()


def upstream_class(  # noqa: PLR0913 - explicit upstream fields, methods and base boundary.
    source: str,
    name: str,
    fields: set[str],
    methods: set[str],
    namespace: dict[str, Any],
    *,
    base_name: str | None = None,
) -> type:
    """Retain exact AST method bodies, substituting only the external base class."""
    parsed = ast.parse(source)
    original = next(
        node
        for node in parsed.body
        if isinstance(node, ast.ClassDef) and node.name == name
    )
    selected = [
        node
        for node in original.body
        if (
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id in fields
                for target in node.targets
            )
        )
        or (isinstance(node, ast.FunctionDef) and node.name in methods)
    ]
    wrapped = ast.Module(
        body=[
            ast.ClassDef(
                name=name,
                bases=[ast.Name(id=base_name, ctx=ast.Load())] if base_name else [],
                keywords=[],
                body=selected,
                decorator_list=[],
                type_params=[],
            )
        ],
        type_ignores=[],
    )
    code = compile(
        ast.fix_missing_locations(wrapped), "pinned-upstream/" + name, "exec"
    )
    exec(code, namespace)  # noqa: S102 - source bytes are checked against exact pinned hashes.
    return namespace[name]


def load_upstream(archive_path: Path) -> tuple[type, type]:
    """Load actual adaptive/progressive/history code from the CI input archive."""
    with zipfile.ZipFile(archive_path) as archive:
        request_source = source_text(
            archive, REQUEST_PATH, {REQUEST_BEFORE_SHA, REQUEST_AFTER_SHA}
        )
        player_source = source_text(
            archive, PLAYER_PATH, {PLAYER_SHA, repair.PLAYER_AFTER_SHA256}
        )
        methods_source = source_text(archive, METHODS_PATH, {METHODS_SHA})
    namespace: dict[str, Any] = {
        "FixtureTransport": FixtureTransport,
        "range_type": range,
        "re_compile": re.compile,
        "unquote": unquote,
        "unescape": html.unescape,
        "entity_escape": html.escape,
        "random_choice": choice,
        "INCOGNITO": "incognito",
        "THUMB_TYPES": {},
        "THUMB_URL": "https://fixture.invalid/{0}/{1}{2}",
        "Subtitles": lambda *_args, **_kwargs: SimpleNamespace(use_isa=False),
        "YouTubeException": RuntimeError,
        "string_type": str,
    }
    merge = next(
        node
        for node in ast.parse(methods_source).body
        if isinstance(node, ast.FunctionDef) and node.name == "merge_dicts"
    )
    merge_code = compile(
        ast.Module(body=[merge], type_ignores=[]), "pinned-upstream/merge_dicts", "exec"
    )
    exec(merge_code, namespace)  # noqa: S102 - this helper is hash-pinned with the player.
    request_class = upstream_class(
        request_source,
        "YouTubeRequestClient",
        {
            "_API_KEYS",
            "_PLAYER_PARAMS",
            "BASE_URL",
            "BASE_URL_MOBILE",
            "V1_API_URL",
            "V3_API_URL",
            "WATCH_URL",
            "CLIENTS",
        },
        {"build_client", "json_traverse", "init"},
        namespace,
        base_name="FixtureTransport",
    )
    player_class = upstream_class(
        player_source,
        "YouTubePlayerClient",
        {
            "FORMAT",
            "INTEGER_FPS_SCALE",
            "FRACTIONAL_FPS_SCALE",
            "QUALITY_FACTOR",
            "LANG_ROLE_DETAILS",
            "BAD_STATUSES",
            "FAILURE_REASONS",
        },
        {
            "__init__",
            "_process_adaptive_streams",
            "_process_progressive_streams",
            "_process_hls",
            "_process_mpd",
            "_get_stream_format",
            "_generate_cpn",
            "_player_error_hook",
            "load_stream_info",
        },
        namespace,
        base_name="YouTubeRequestClient",
    )
    return player_class, request_class


def fixture_context() -> SimpleNamespace:
    """Supply fixed format capabilities, with no mocked playback acceptance."""
    quality = {
        "nom_height": 1080,
        "min_height": 720,
        "width_16:9": 1920,
        "width_4:3": 1440,
        "label": "{}p{}{}{}{}",
    }
    settings = SimpleNamespace(
        ask_for_video_quality=lambda: False,
        audio_only=lambda: False,
        use_mpd_videos=lambda: True,
        get_language=lambda: "en_US",
        mpd_video_qualities=lambda: [quality],
        stream_features=lambda: {"avc1", "mp4a", "hfr"},
        stream_select=lambda: "auto",
        fixed_video_quality=lambda: 1080,
        age_gate=lambda: False,
        use_remote_history=lambda: True,
    )
    return SimpleNamespace(
        get_settings=lambda: settings,
        get_player_language=lambda: ("en", True),
        inputstream_adaptive_capabilities=lambda: {"avc1", "mp4a"},
        localize=lambda text: text,
        get_language_name=lambda code: code,
        get_ui=lambda: SimpleNamespace(bold=lambda text: text),
        get_param=lambda _name, default=None: default,
    )


def adaptive_formats(label: str) -> list[dict[str, Any]]:
    """Use duplicate real itags and synthetic source-specific URLs."""
    common = {
        "indexRange": {"start": "741", "end": "1000"},
        "initRange": {"start": "0", "end": "740"},
        "approxDurationMs": "7200000",
    }
    return [
        {
            **common,
            "itag": 137,
            "mimeType": 'video/mp4; codecs="avc1.640028"',
            "width": 1920,
            "height": 1080,
            "fps": 30,
            "bitrate": 4000000,
            "url": f"https://fixture.invalid/{label}/video",
        },
        {
            **common,
            "itag": 140,
            "mimeType": 'audio/mp4; codecs="mp4a.40.2"',
            "audioChannels": 2,
            "audioSampleRate": "48000",
            "bitrate": 128000,
            "url": f"https://fixture.invalid/{label}/audio",
        },
    ]


def collected_entry(request_class: type, name: str, label: str) -> dict[str, Any]:
    """Build a real upstream client before collecting its synthetic media response."""
    client = request_class.build_client(name, {"_endpoint": "player"})
    return {
        "client": client,
        "adaptive_fmts": adaptive_formats(label),
        "progressive_fmts": [],
        "hls_manifest": f"https://fixture.invalid/{label}/master.m3u8",
    }


def rows(groups: list[tuple[object, list[dict[str, Any]]]]) -> list[dict[str, Any]]:
    """Flatten the upstream MIME/quality groups without changing their content."""
    return [stream for _group, streams in groups for stream in streams]


class OfficialYouTubeAdaptiveContract(unittest.TestCase):
    """Exercise actual 7.4.4 behavior before and after the one-profile change."""

    @classmethod
    def setUpClass(cls) -> None:
        configured = os.environ.get("KODI_YOUTUBE_CONTRACT_ZIP")
        if not configured:
            message = "Dedicated hosted contract archive is required"
            raise unittest.SkipTest(message)
        cls.archive_path = Path(configured)

    def setUp(self) -> None:
        player_class, self.request_class = load_upstream(self.archive_path)
        self.request_class.init()
        self.profiles = self.request_class.CLIENTS
        self.client = player_class(context=fixture_context())
        self.client._audio_only = False
        self.client._use_mpd = True
        self.client._language_base = "en"
        self.client._language_prefer_default = True
        self.client.log = FixtureLog()
        self.client._process_url_params = lambda url, **_kwargs: url

    def test_android_vr_adaptive_streams_are_excluded(self) -> None:
        data = {"android_vr": collected_entry(self.request_class, "android_vr", "vr")}
        video, audio = self.client._process_adaptive_streams(data)
        self.assertIsNone(video)
        self.assertIsNone(audio)

    def test_later_android_vr_cannot_replace_good_audio_and_video(self) -> None:
        data = {
            "ios_testsuite_params": collected_entry(
                self.request_class, "ios_testsuite_params", "good"
            ),
            "android_vr": collected_entry(self.request_class, "android_vr", "vr"),
        }
        video, audio = self.client._process_adaptive_streams(data)
        self.assertTrue(video)
        self.assertTrue(audio)
        selected = rows(video) + rows(audio)
        self.assertEqual({item["baseUrl"].split("/")[3] for item in selected}, {"good"})

    def test_other_client_retains_full_hd_h264_and_stereo_aac(self) -> None:
        data = {
            "ios_testsuite_params": collected_entry(
                self.request_class, "ios_testsuite_params", "good"
            )
        }
        video, audio = self.client._process_adaptive_streams(data)
        self.assertEqual(
            {(item["width"], item["height"], item["codec"]) for item in rows(video)},
            {(1920, 1080, "avc1")},
        )
        self.assertEqual(
            {
                (item["channels"], item["sampleRate"], item["codec"])
                for item in rows(audio)
            },
            {(2, 48000, "mp4a")},
        )

    def test_vr_progressive_path_is_not_disabled(self) -> None:
        item = collected_entry(self.request_class, "android_vr", "vr")
        item["progressive_fmts"] = [
            {"itag": 18, "url": "https://fixture.invalid/vr/combined"}
        ]
        streams: dict[str, Any] = {}
        self.client._process_progressive_streams(streams, {"android_vr": item})
        self.assertEqual(streams["18"]["url"], "https://fixture.invalid/vr/combined")
        self.assertIn("audio", streams["18"])
        self.assertIn("video", streams["18"])

    def test_vod_adaptive_hls_path_remains_available(self) -> None:
        item = collected_entry(self.request_class, "android_vr", "vr")
        self.client.video_id = VIDEO_ID
        self.client._response_hook_text = None
        self.client.request = lambda *_args, **_kwargs: "#EXTM3U\n"
        streams: dict[str, Any] = {}
        self.client._process_hls(streams, {"android_vr": item}, is_live=False)
        selected = streams["9994"]
        self.assertTrue(selected["adaptive"])
        self.assertTrue(selected["hls/audio"])
        self.assertTrue(selected["hls/video"])
        self.assertEqual(selected["url"], item["hls_manifest"])

    def _prepare_history_fixture(self) -> list[tuple[str, str | None]]:
        client = self.client
        client.logged_in = True
        client._ask_for_quality = False
        client._visitor_data = {"current": "synthetic-visitor"}
        client._access_tokens = {"vr": "synthetic-token-never-used-on-network"}
        client._configs = {}
        client.V1_API_URL = "https://fixture.invalid/player"
        client._response_hook_json = None
        calls: list[tuple[str, str | None]] = []

        def fake_player_request(**kwargs: Any) -> dict[str, Any]:
            name = kwargs["client_name"]
            calls.append((name, kwargs["has_auth"]))
            label = "vr" if name == "android_vr" else "good"
            return {
                "playabilityStatus": {"status": "OK"},
                "videoDetails": {
                    "videoId": VIDEO_ID,
                    "title": "Fixture fire",
                    "channelId": "fixture-channel",
                    "author": "Fixture",
                    "lengthSeconds": "7200",
                },
                "microformat": {"playerMicroformatRenderer": {"isFamilySafe": True}},
                "streamingData": {"adaptiveFormats": adaptive_formats(label)},
                "playbackTracking": {
                    "videostatsPlaybackUrl": {
                        "baseUrl": "https://fixture.invalid/" + label + "/history"
                    },
                    "videostatsWatchtimeUrl": {
                        "baseUrl": "https://fixture.invalid/" + label + "/watchtime"
                    },
                },
            }

        client.request = fake_player_request
        client._process_captions = lambda **_kwargs: (None, None)
        client._generate_mpd_manifest = lambda *_args: (
            "https://fixture.invalid/manifest.mpd",
            {
                "video": {"label": "1080p", "codec": "avc1", "height": 1080},
                "audio": {"codec": "mp4a", "bitrate": 128000},
            },
        )
        return calls

    def test_vr_history_selection_is_independent_of_adaptive_flag(self) -> None:
        calls = self._prepare_history_fixture()
        streams, _metadata = self.client.load_stream_info(
            VIDEO_ID,
            ask_for_quality=False,
            audio_only=False,
            incognito=False,
            use_mpd=True,
        )
        selected = next(iter(streams))
        self.assertIn(("android_vr", "vr"), calls)
        self.assertIn(("ios_testsuite_params", None), calls)
        names = [name for name, _auth in calls]
        self.assertLess(
            names.index("ios_testsuite_params"), names.index("android_testsuite_params")
        )
        self.assertLess(
            names.index("android_testsuite_params"), names.index("android_vr")
        )
        stats = selected["playback_stats"]
        self.assertTrue(
            stats["playback_url"].startswith("https://fixture.invalid/vr/history&cpn=")
        )
        self.assertTrue(
            stats["watchtime_url"].startswith(
                "https://fixture.invalid/vr/watchtime&cpn="
            )
        )

    def test_rebuilt_authenticated_vr_client_retains_original_identity(self) -> None:
        profile = self.request_class.build_client(
            "android_vr",
            {
                "_endpoint": "player",
                "_auth_requested": True,
                "_access_tokens": {"vr": "synthetic-token-never-used-on-network"},
            },
        )
        self.assertEqual(profile["_has_auth"], "vr")
        self.assertEqual(profile["_auth_type"], "vr")
        self.assertEqual(profile["_id"]["client_name"], "ANDROID_VR")
        self.assertEqual(profile["_id"]["device_make"], "Oculus")
        self.assertEqual(
            profile["_id"]["package_id"], "com.google.android.apps.youtube.vr.oculus"
        )
        self.assertFalse(profile.get("_disabled", False))

    def _prepare_vr_only_fixture(self, fallback: str) -> list[tuple[str, str | None]]:
        calls = self._prepare_history_fixture()
        original_request = self.client.request
        self.client._response_hook_text = None
        self.manifest_inputs: list[tuple[object, object]] = []
        original_manifest = self.client._generate_mpd_manifest

        def manifest_boundary(
            video: object, audio: object, subtitles: object
        ) -> tuple[object, object]:
            self.manifest_inputs.append((video, audio))
            if not video or not audio:
                return None, None
            return original_manifest(video, audio, subtitles)

        def request_boundary(*args: Any, **kwargs: Any) -> Any:
            if args:
                self.assertEqual(args, ("https://fixture.invalid/vr/master.m3u8",))
                return "#EXTM3U\n#EXT-X-VERSION:3\n"
            name = kwargs["client_name"]
            if name != "android_vr":
                calls.append((name, kwargs["has_auth"]))
                return {
                    "playabilityStatus": {
                        "status": "LOGIN_REQUIRED",
                        "reason": "Sign in to confirm your age",
                    }
                }
            response = original_request(**kwargs)
            if fallback == "hls":
                response["streamingData"]["hlsManifestUrl"] = (
                    "https://fixture.invalid/vr/master.m3u8"
                )
            elif fallback == "progressive":
                response["streamingData"]["formats"] = [
                    {"itag": 18, "url": "https://fixture.invalid/vr/combined"}
                ]
            return response

        self.client.request = request_boundary
        self.client._generate_mpd_manifest = manifest_boundary
        return calls

    def _vr_only_streams(self) -> dict[str, Any]:
        streams, _item = self.client.load_stream_info(
            VIDEO_ID,
            ask_for_quality=False,
            audio_only=False,
            incognito=False,
            use_mpd=True,
        )
        return {stream["url"]: stream for stream in streams}

    def test_vr_only_login_required_others_uses_available_hls(self) -> None:
        calls = self._prepare_vr_only_fixture("hls")
        streams = self._vr_only_streams()
        self.assertEqual(set(streams), {"https://fixture.invalid/vr/master.m3u8"})
        self.assertTrue(
            any(
                row.get("hls/video") and row.get("hls/audio")
                for row in streams.values()
            )
        )
        self.assertEqual(self.manifest_inputs, [(None, None)])
        self.assertIn(("android_vr", "vr"), calls)
        self.assertTrue(any(name != "android_vr" for name, _auth in calls))

    def test_vr_only_login_required_others_uses_progressive_without_adaptive_audio(
        self,
    ) -> None:
        self._prepare_vr_only_fixture("progressive")
        streams = self._vr_only_streams()
        self.assertEqual(set(streams), {"https://fixture.invalid/vr/combined"})
        self.assertIn("audio", streams["https://fixture.invalid/vr/combined"])
        self.assertIn("video", streams["https://fixture.invalid/vr/combined"])
        self.assertEqual(self.manifest_inputs, [(None, None)])

    def test_vr_only_without_hls_or_progressive_fails_without_selecting_adaptive_audio(
        self,
    ) -> None:
        self._prepare_vr_only_fixture("none")
        with self.assertRaisesRegex(RuntimeError, "No streams found"):
            self._vr_only_streams()
        self.assertEqual(self.manifest_inputs, [(None, None)])


if __name__ == "__main__":
    unittest.main()
