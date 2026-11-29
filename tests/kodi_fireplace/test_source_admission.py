"""Source policy must fail closed before native playback or device power."""

from __future__ import annotations

import hashlib
import unittest
from typing import Any

import test_rotation as fixtures


def approved_source(
    root, name="one", *, content_id=None, duration=3154
) -> dict[str, Any]:
    path = root / (name + ".webm")
    path.write_bytes(("recording-" + name).encode())
    return {
        "id": name,
        "kind": "local",
        "path": str(path),
        "title": name,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "content_id": content_id or name,
        "duration_seconds": duration,
        "verification": {
            "status": "approved",
            "real_recording": True,
            "room_visible": True,
            "video_loop_seconds": "none",
            "audio_loop_seconds": "none",
            "reviewed_at": "2026-11-29T00:00:00+00:00",
            "evidence": ["https://example.test/recording-proof"],
        },
    }


class AdmissionTests(fixtures.FixtureBase):
    """Exercise admission through the real controller and native boundary."""

    def make(self, sources, **options: Any) -> Any:
        controller = fixtures.fireplace.FireplaceController(
            self.kodi.rpc,
            self.root / "owner.json",
            sources=sources,
            auto_monitor=False,
            operation_timeout=1,
            poll_interval=0.001,
            progress_interval=0.002,
            chooser=lambda _items: None,
            **options,
        )
        self.controllers.append(controller)
        return controller

    def test_unknown_source_cannot_resolve_or_open(self) -> None:
        source = approved_source(self.root)
        source.pop("verification")
        controller = self.make([source])
        with self.assertRaisesRegex(
            fixtures.fireplace.FireplaceError, "no_approved_source"
        ):
            controller.start("unknown")
        self.assertEqual(self.kodi.calls, [])

    def test_unverified_or_short_internal_recurrence_is_rejected(self) -> None:
        for field, value in [
            ("status", "candidate"),
            ("real_recording", False),
            ("room_visible", None),
            ("video_loop_seconds", 3599),
            ("audio_loop_seconds", None),
            ("evidence", []),
        ]:
            with self.subTest(field=field, value=value):
                source = approved_source(self.root, field)
                source["verification"][field] = value
                controller = self.make([source])
                with self.assertRaisesRegex(
                    fixtures.fireplace.FireplaceError, "no_approved_source"
                ):
                    controller.start("rejected")
                self.assertEqual(self.kodi.calls, [])

    def test_52_minute_recording_plays_once_with_owned_readback(self) -> None:
        proof = self.make([approved_source(self.root)]).start("shorter-than-hour")
        self.assertEqual(proof["state"], "playing")
        self.assertTrue(proof["owned"])
        self.assertEqual(proof["repeat"], "off")
        self.assertTrue(proof["progressing"])

    def test_alternate_upload_of_same_recording_is_blocked_after_restart(self) -> None:
        sources = [
            approved_source(self.root, "first", content_id="shared"),
            approved_source(self.root, "duplicate", content_id="shared"),
        ]
        controller = self.make(sources)
        controller.start("first")
        controller.stop()
        controller.close()
        restarted = self.make(sources)
        with self.assertRaisesRegex(
            fixtures.fireplace.FireplaceError, "no_eligible_source"
        ):
            restarted.start("duplicate")
        opens = [call for call in self.kodi.calls if call[0] == "Player.Open"]
        self.assertEqual(len(opens), 1)

    def test_preflight_is_read_only_and_truthful_without_kodi(self) -> None:
        controller = self.make([])
        self.assertTrue(
            callable(getattr(controller, "preflight", None)), "preflight missing"
        )
        result = controller.preflight("before-power")
        self.assertEqual(result["request_id"], "before-power")
        self.assertFalse(result["available"])
        self.assertEqual(result["error"], "no_approved_source")
        self.assertEqual(self.kodi.calls, [])

    def test_favorite_and_exclusion_persist_by_recording_identity(self) -> None:
        sources = [
            approved_source(self.root, "first"),
            approved_source(self.root, "second"),
        ]
        controller = self.make(sources)
        self.assertTrue(
            callable(getattr(controller, "preference", None)), "preferences missing"
        )
        controller.preference("second", "favorite")
        self.assertEqual(controller.start("favorite")["source_id"], "second")
        controller.preference("first", "exclude")
        controller.stop()
        controller.close()
        with self.assertRaisesRegex(
            fixtures.fireplace.FireplaceError, "no_eligible_source"
        ):
            self.make(sources).start("excluded")

    def test_same_recording_can_return_at_the_one_hour_boundary(self) -> None:
        now = [1000.0]
        source = approved_source(self.root)
        controller = self.make([source], wall_clock=lambda: now[0])
        controller.start("first")
        controller.stop()
        now[0] = 4599.0
        with self.assertRaisesRegex(
            fixtures.fireplace.FireplaceError, "no_eligible_source"
        ):
            controller.start("too-soon")
        now[0] = 4600.0
        self.assertEqual(controller.start("one-hour")["state"], "playing")

    def test_three_manual_commands_cycle_two_recordings_without_cache_alias_repeat(
        self,
    ) -> None:
        first = approved_source(self.root, "first", content_id="recording-a")
        alias = {**first, "id": "cache-alias"}
        second = approved_source(self.root, "second", content_id="recording-b")
        controller = self.make([first, alias, second])
        selected = []
        for action, request in (("start", "one"), ("next", "two"), ("start", "three")):
            self.assertTrue(controller.preflight(request)["available"])
            getattr(controller, action)(request)
            selected.append(controller._active["content_id"])
        self.assertEqual(selected, ["recording-a", "recording-b", "recording-a"])
        self.assertEqual(sum(call[0] == "Player.Open" for call in self.kodi.calls), 3)
        self.assertEqual(controller._candidates(automatic=True), [])

    def test_favorite_cannot_repeat_adjacent_footage_after_hour_and_restart(
        self,
    ) -> None:
        now = [1000.0]
        first = approved_source(self.root, "first", content_id="recording-a")
        second = approved_source(self.root, "second", content_id="recording-b")
        alias = {**second, "id": "cached-second"}
        sources = [first, second, alias]
        controller = self.make(sources, wall_clock=lambda: now[0])
        self.assertEqual(controller.start("one")["source_id"], "first")
        now[0] += 1
        self.assertEqual(controller.next("two")["source_id"], "second")
        controller.preference("second", "favorite")
        controller.stop()
        controller.close()
        now[0] += 3601
        restarted = self.make(sources, wall_clock=lambda: now[0])
        self.assertTrue(restarted.preflight("after-quiet-gap")["available"])
        restarted.start("after-quiet-gap")
        self.assertEqual(restarted._active["content_id"], "recording-a")
        restarted.next("next-after-gap")
        self.assertEqual(restarted._active["content_id"], "recording-b")

    def test_legacy_repeat_lease_migrates_only_on_explicit_next(self) -> None:
        sources = [
            approved_source(self.root, "first"),
            approved_source(self.root, "second"),
        ]
        old = self.make(sources)
        old._owner._repeat_mode = "one"
        old.start("legacy")
        old.close()
        restored = self.make(sources)
        self.assertEqual(self.kodi.repeat, "one")
        proof = restored.next("next")
        self.assertEqual(proof["source_id"], "second")
        self.assertEqual(proof["repeat"], "off")

    def test_new_native_content_during_history_write_wins_over_next(self) -> None:
        sources = [
            approved_source(self.root, "first"),
            approved_source(self.root, "second"),
        ]
        controller = self.make(sources)
        controller.start("first")
        original = controller._policy.writer

        def change_after_write(path, value) -> None:
            original(path, value)
            self.kodi.file = "/private/newer-film.mkv"

        controller._policy.writer = change_after_write
        with self.assertRaises(fixtures.fireplace.FireplaceError):
            controller.next("newer-intent")
        self.assertEqual(self.kodi.file, "/private/newer-film.mkv")
        self.assertEqual(sum(call[0] == "Player.Open" for call in self.kodi.calls), 1)


if __name__ == "__main__":
    unittest.main()
