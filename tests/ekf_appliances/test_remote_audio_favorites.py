"""The audio-mode favorite key must never act on an old idle queue."""
from pathlib import Path
import unittest
import yaml

import homeassistant
from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template

PLAYER = "media_player.yandex_mini2_rajg_airplay"
BUTTON = "button.yandex_mini2_rajg_airplay_favorite_current_song"


class TestAudioFavorites(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = HomeAssistant("/tmp/ha-audio-favorite-test")
        self.source = (Path(__file__).resolve().parents[2] / "packages/universal_remote.yaml").read_text()
        self.doc = yaml.safe_load(self.source)
        choices = next(step["choose"] for step in self.doc["script"]["audio_mode_dispatch"]["sequence"] if "choose" in step)
        self.up = next(item for item in choices if item["conditions"] == "{{ button == 'channel_up' }}")
        self.down = next(item for item in choices if item["conditions"] == "{{ button == 'channel_down' }}")
        self.guard = Template(self.up["sequence"][0]["if"], self.hass)

    def render(self, state, **changes):
        attrs = {"active_queue": "up32ec3884", "media_content_id": "yandex_music://track/test"}
        attrs.update(changes)
        self.hass.states.async_set(PLAYER, state, attrs)
        return self.guard.async_render()

    async def test_current_playing_or_paused_item_is_eligible(self):
        for state in ("playing", "paused"):
            with self.subTest(state=state):
                self.assertIs(self.render(state), True)

    async def test_idle_old_item_is_rejected(self):
        self.assertIs(self.render("idle"), False)

    async def test_unavailable_unknown_or_off_is_rejected(self):
        for state in ("unavailable", "unknown", "off"):
            with self.subTest(state=state):
                self.assertIs(self.render(state), False)

    async def test_no_current_item_is_rejected(self):
        for value in (None, ""):
            with self.subTest(value=value):
                self.assertIs(self.render("playing", media_content_id=value), False)

    async def test_no_active_ma_queue_is_rejected(self):
        for value in (None, ""):
            with self.subTest(value=value):
                self.assertIs(self.render("playing", active_queue=value), False)

    async def test_same_speaker_native_favorite_action(self):
        action = self.up["sequence"][0]["then"]
        self.assertEqual(action, [{"action": "button.press", "target": {"entity_id": BUTTON}}])
        self.assertEqual(self.up["sequence"][0]["else"][0]["action"], "persistent_notification.create")

    async def test_dislike_does_not_become_unlike(self):
        self.assertEqual(self.down["sequence"][0]["action"], "persistent_notification.create")
        self.assertNotIn("music_accounts.like", str(self.down))
        self.assertIn("рекомендаций", self.down["sequence"][0]["data"]["message"])

    async def test_receiver_bindings_remain_migrated(self):
        self.assertEqual(self.source.count("event.ekf_universal_remote"), 9)
        self.assertNotIn("event.universal_remote_universal_remote", self.source)


if __name__ == "__main__":
    unittest.main()
