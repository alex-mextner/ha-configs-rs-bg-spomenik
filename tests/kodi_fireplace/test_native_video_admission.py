# Copyright (C) 2026 alex-mextner
"""Exercise legacy producers against the shared gallery admission boundary."""

from __future__ import annotations

import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest import mock

import test_gallery_video_handoff as gallery_fixture
from ha_host_native_video import NativeVideoEndpoints
from test_phone_coordinator import backend, cast, intent


class NativeVideoKodi(gallery_fixture.PictureNative):
    """Retain exact original media identity despite resolved plugin streams."""

    def __init__(self) -> None:
        super().__init__()
        self.playlist = []
        self.mediapath = None
        self.episode_id = None
        self.before_add = None
        self.ack_only = False

    def rpc(self, method, params, deadline) -> Any:
        if method in {"Playlist.Clear", "Playlist.Add", "Playlist.GetItems"}:
            return self._playlist_rpc(method, params)
        if method == "VideoLibrary.GetEpisodeDetails":
            return {
                "episodedetails": {
                    "file": f"/library/episode-{params['episodeid']}.mkv"
                }
            }
        if method == "Player.GetItem" and params["playerid"] == 1:
            self.calls.append((method, params))
            return {
                "item": {
                    "file": self.file,
                    "mediapath": self.mediapath or self.file,
                    "type": "episode" if self.episode_id else "unknown",
                    "id": self.episode_id,
                }
            }
        if method == "Player.GetProperties":
            result = super().rpc(method, params, deadline)
            if self.playlist:
                result.update(repeat="all", shuffled=False, playlistid=1)
            return result
        if method == "Player.Open":
            return self._open(params, deadline)
        return super().rpc(method, params, deadline)

    def _playlist_rpc(self, method, params) -> Any:
        self.calls.append((method, params))
        if method == "Playlist.Clear":
            self.playlist = []
            return "OK"
        if method == "Playlist.Add":
            if self.before_add:
                self.before_add()
            self.playlist.extend(params["item"])
            return "OK"
        return {"items": [{"mediapath": item["file"]} for item in self.playlist]}

    def _open(self, params, deadline) -> Any:
        method = "Player.Open"
        if self.ack_only:
            self.calls.append((method, params))
            return "OK"
        if "playlistid" in params["item"]:
            self.calls.append((method, params))
            self.picture = None
            self.episode_id = None
            self.mediapath = self.playlist[params["item"]["position"]]["file"]
            self.file = "https://synthetic.invalid/resolved-stream"
            return "OK"
        if "episodeid" in params["item"]:
            self.calls.append((method, params))
            self.picture = None
            self.episode_id = params["item"]["episodeid"]
            self.file = f"/library/episode-{self.episode_id}.mkv"
            self.mediapath = self.file
            return "OK"
        result = super().rpc(method, params, deadline)
        if method == "Player.Open":
            self.mediapath = self.file
        return result


class NativeVideoAdmissionTests(unittest.TestCase):
    """Fence HA waiting and host preparation without accessing real devices."""

    def setUp(self) -> None:
        self.fixture = gallery_fixture.GalleryVideoHandoffTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.native = NativeVideoKodi()
        self.native.picture = "/verified/one/one.jpg"
        self.fixture.native = self.native
        self.media = self.fixture.coordinator
        self.media.raw_rpc = self.native.rpc
        self.files = [
            {"file": "plugin://plugin.video.youtube/play/?video_id=L_LUpnjgPso"},
            {"file": "plugin://plugin.video.youtube/play/?video_id=q87NJ-696WM"},
        ]
        self.video = Path(self.fixture.temporary.name) / "episode.mkv"
        self.video.write_bytes(b"synthetic completed local media")
        self.host = {
            "completed_video_files_for_payload": lambda _payload, _root: (
                [self.video],
                None,
                None,
            ),
            "video_candidates": lambda _root: [self.video],
            "detect_media_type": lambda *_args: "series",
            "choose_video_file_from_candidates": lambda *_args: self.video,
            "sync_completed_files_to_kodi": lambda _payload: {
                "linked_count": 1,
                "known_count": 1,
            },
        }
        self.api = NativeVideoEndpoints(self.host, lambda: self.media)
        self.deadline = time.monotonic() + 10

    def begin(self, kind: str) -> str:
        return self.api.command({"action": "begin", "kind": kind})["lease"]

    def show_new_gallery(self) -> None:
        self.media.gallery_begin(lambda: None)
        self.fixture.gallery_open(self.fixture.epoch)

    def test_begin_fences_prepared_gallery_without_native_or_power_io(self) -> None:
        epoch = self.fixture.epoch
        self.begin("guinea")
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.fixture.power.calls, [])
        with self.assertRaisesRegex(cast.CastRejected, "gallery_superseded"):
            self.fixture.gallery_open(epoch)
        self.assertEqual(self.native.actors(), [])

    def test_new_gallery_rejects_all_three_old_receipts_before_mutation(self) -> None:
        for kind in ["guinea", "local", "episode"]:
            with self.subTest(kind=kind):
                lease = self.begin(kind)
                self.show_new_gallery()
                actors = list(self.native.actors())
                with self.assertRaisesRegex(cast.CastRejected, "media_intent_changed"):
                    if kind == "local":
                        self.api.play_path({"path": str(self.video), "lease": lease})
                    elif kind == "episode":
                        self.api.command(
                            {"action": "episode", "lease": lease, "episodeid": 14}
                        )
                    else:
                        self.api.command(
                            {"action": "guinea", "lease": lease, "files": self.files}
                        )
                self.assertEqual(self.native.actors(), actors)

    def test_local_selection_cannot_re_admit_after_new_gallery(self) -> None:
        lease = self.begin("local")

        def selected(*_args: Any) -> Path:
            self.show_new_gallery()
            return self.video

        self.host["choose_video_file_from_candidates"] = selected
        with self.assertRaisesRegex(cast.CastRejected, "media_intent_changed"):
            self.api.play_path({"path": str(self.video), "lease": lease})
        self.assertEqual(
            [method for method, _ in self.native.actors()], ["Player.Open"]
        )

    def test_guinea_keeps_weighted_order_repeat_and_original_plugin_identity(
        self,
    ) -> None:
        lease = self.begin("guinea")
        result = self.api.command(
            {"action": "guinea", "lease": lease, "files": self.files}
        )
        self.assertEqual(result["phase"], "opening")
        self.assertEqual(self.native.playlist, self.files)
        self.assertEqual(
            [method for method, _ in self.native.actors()],
            ["Playlist.Clear", "Playlist.Add", "Player.Stop", "Player.Open"],
        )
        self.assertEqual(
            self.native.actors()[-1][1],
            {
                "item": {"playlistid": 1, "position": 0},
                "options": {"shuffled": False, "repeat": "all"},
            },
        )
        self.assertNotEqual(self.native.file, self.native.mediapath)
        self.show_new_gallery()
        self.assertEqual(self.native.picture, "/verified/two/one.jpg")
        with self.assertRaises(cast.CastRejected):
            self.api.command({"action": "guinea", "lease": lease, "files": self.files})

    def test_natural_end_before_next_action_does_not_block_gallery(self) -> None:
        for kind in ["local", "episode"]:
            with self.subTest(kind=kind):
                lease = self.begin(kind)
                if kind == "local":
                    self.api.play_path({"path": str(self.video), "lease": lease})
                else:
                    self.api.command(
                        {"action": "episode", "lease": lease, "episodeid": 14}
                    )
                self.assertTrue(
                    backend.private_json(self.media.path)["deliveries"][-1]["matched"]
                )
                # The video was visible, then ended without another media action.
                self.native.file = self.native.mediapath = None
                self.native.episode_id = None
                self.show_new_gallery()
                self.assertEqual(self.native.picture, "/verified/two/one.jpg")

    def test_guinea_advance_before_next_action_does_not_block_gallery(self) -> None:
        self.api.command(
            {"action": "guinea", "lease": self.begin("guinea"), "files": self.files}
        )
        self.native.mediapath = self.files[1]["file"]
        self.native.file = "https://synthetic.invalid/resolved-second"
        self.show_new_gallery()
        self.assertEqual(self.native.picture, "/verified/two/one.jpg")

    def test_delayed_ack_is_witnessed_before_public_endpoint_returns(self) -> None:
        original_rpc = self.native.rpc
        submitted = False
        polls = 0
        self.native.ack_only = True

        def delayed_rpc(method, params, deadline) -> Any:
            nonlocal submitted, polls
            if method == "Player.GetActivePlayers" and submitted:
                polls += 1
                if polls == 2:
                    self.native.file = self.native.mediapath = str(self.video)
            result = original_rpc(method, params, deadline)
            if method == "Player.Open":
                submitted = True
            return result

        self.media.raw_rpc = delayed_rpc
        with ThreadPoolExecutor(max_workers=1) as executor:

            def observe_unlocked_wait(_delay: float) -> None:
                # A concurrent read must acquire the actor lock between probes.
                status = executor.submit(self.media.delivery_status).result(timeout=1)
                self.assertEqual(status["pending"], 1)

            with mock.patch(
                "ha_host_native_video.time.sleep", side_effect=observe_unlocked_wait
            ):
                self.api.play_path(
                    {"path": str(self.video), "lease": self.begin("local")}
                )
        self.assertEqual(polls, 2)
        self.assertTrue(self.media.record["deliveries"][-1]["matched"])
        self.native.file = self.native.mediapath = None
        self.native.ack_only = False
        self.show_new_gallery()
        self.assertEqual(self.native.picture, "/verified/two/one.jpg")

    def test_playlist_failure_preserves_the_current_picture(self) -> None:
        lease = self.begin("guinea")

        def unavailable() -> None:
            message = "synthetic playlist failure"
            raise OSError(message)

        self.native.before_add = unavailable
        with self.assertRaises(OSError):
            self.api.command({"action": "guinea", "lease": lease, "files": self.files})
        self.assertEqual(self.native.picture, "/verified/one/one.jpg")
        self.assertFalse(
            any(
                method in {"Player.Stop", "Player.Open"}
                for method, _ in self.native.actors()
            )
        )

    def test_episode_is_strict_and_foreign_picture_never_replaced(self) -> None:
        lease = self.begin("episode")
        for bad in [True, 0, -1, "14", {"file": "untrusted"}]:
            with (
                self.subTest(value=bad),
                self.assertRaisesRegex(
                    cast.CastRejected, "native_video_episode_invalid"
                ),
            ):
                self.api.command(
                    {"action": "episode", "lease": lease, "episodeid": bad}
                )
        self.native.picture = "/unrelated/picture.jpg"
        with self.assertRaisesRegex(cast.CastRejected, "native_owner_changed"):
            self.api.command({"action": "episode", "lease": lease, "episodeid": 14})
        self.assertEqual(self.native.actors(), [])

    def test_local_and_episode_open_the_admitted_item(self) -> None:
        lease = self.begin("local")
        result = self.api.play_path({"path": str(self.video), "lease": lease})
        self.assertEqual(result["kodi"], "opening")
        self.assertEqual(self.native.file, str(self.video))
        self.show_new_gallery()
        lease = self.begin("episode")
        result = self.api.command(
            {"action": "episode", "lease": lease, "episodeid": 14}
        )
        self.assertEqual(result["phase"], "opening")
        self.assertEqual(self.native.file, "/library/episode-14.mkv")

    def test_native_ack_does_not_let_gallery_or_other_video_pass_empty_player(
        self,
    ) -> None:
        lease = self.begin("local")
        self.native.ack_only = True
        with mock.patch("ha_host_native_video.ACTION_TIMEOUT", 0.1):
            self.api.play_path({"path": str(self.video), "lease": lease})
        receipt = self.media.record["deliveries"][-1]
        self.assertFalse(receipt["matched"])
        self.assertEqual(receipt["phase"], "opening")
        self.assertFalse(
            backend.private_json(self.media.path)["deliveries"][-1]["matched"]
        )
        actors = list(self.native.actors())
        with self.assertRaisesRegex(cast.CastRejected, "video_open_pending"):
            self.show_new_gallery()
        next_lease = self.begin("episode")
        with self.assertRaisesRegex(cast.CastRejected, "video_open_pending"):
            self.api.command(
                {"action": "episode", "lease": next_lease, "episodeid": 14}
            )
        self.assertEqual(self.native.actors(), actors)
        self.native.ack_only = False
        self.native.file = self.native.mediapath = str(self.video)
        self.show_new_gallery()
        self.assertEqual(self.native.picture, "/verified/two/one.jpg")

    def test_cast_ack_uses_the_same_gallery_settlement_guard(self) -> None:
        request = self.fixture.request
        lease = self.media.claim(request, self.deadline)
        self.native.ack_only = True
        self.fixture.cast_open(lease)
        actors = list(self.native.actors())
        with self.assertRaisesRegex(cast.CastRejected, "video_open_pending"):
            self.show_new_gallery()
        self.assertEqual(self.native.actors(), actors)
        self.native.ack_only = False
        self.native.file = backend.adapter_url(request.request_id)
        self.show_new_gallery()
        self.assertEqual(self.native.picture, "/verified/two/one.jpg")

    def test_duplicate_current_native_modes_do_not_open_again_or_block_gallery(
        self,
    ) -> None:
        for kind in ["local", "episode", "guinea"]:
            with self.subTest(kind=kind):

                def play(lease: str, kind: str = kind) -> dict[str, Any]:
                    if kind == "local":
                        return self.api.play_path(
                            {"path": str(self.video), "lease": lease}
                        )
                    if kind == "episode":
                        return self.api.command(
                            {"action": "episode", "lease": lease, "episodeid": 14}
                        )
                    return self.api.command(
                        {"action": "guinea", "lease": lease, "files": self.files}
                    )

                play(self.begin(kind))
                opens = sum(method == "Player.Open" for method, _ in self.native.calls)
                result = play(self.begin(kind))
                self.assertTrue(result["already_playing"])
                self.assertEqual(
                    sum(method == "Player.Open" for method, _ in self.native.calls),
                    opens,
                )
                self.show_new_gallery()
                self.assertEqual(self.native.picture, "/verified/two/one.jpg")

    def test_persisted_unknown_same_file_receipt_is_not_hidden_by_duplicate(
        self,
    ) -> None:
        self.api.play_path({"path": str(self.video), "lease": self.begin("local")})
        # Recover an older same-file ACK whose source departure was never witnessed.
        row = self.media.record["deliveries"][-1]
        row["request"].update(
            prior_hash=backend.digest(str(self.video)), departed=False
        )
        row.update(matched=False, phase="opening")
        self.media._save()
        with self.assertRaisesRegex(cast.CastRejected, "video_open_pending"):
            self.api.play_path({"path": str(self.video), "lease": self.begin("local")})
        with self.assertRaisesRegex(cast.CastRejected, "video_open_pending"):
            self.show_new_gallery()
        self.native.file = self.native.mediapath = None
        with self.assertRaisesRegex(cast.CastRejected, "video_open_pending"):
            self.show_new_gallery()
        self.native.file = self.native.mediapath = str(self.video)
        self.show_new_gallery()
        self.assertEqual(self.native.picture, "/verified/two/one.jpg")

    def test_native_receipt_remains_validated_and_fenced_across_restart(self) -> None:
        lease = self.begin("episode")
        restored = intent.MediaIntentCoordinator(
            self.media.path,
            self.fixture.power,
            self.native.rpc,
            fireplace_identity=lambda: "preparation",
            cancel_fireplace=lambda _identity: None,
        )
        self.assertTrue(restored.ready())
        restored.check_native_video(lease, "episode", self.deadline)
        restored.gallery_begin(lambda: None)
        with self.assertRaisesRegex(cast.CastRejected, "media_intent_changed"):
            restored.check_native_video(lease, "episode", self.deadline)
