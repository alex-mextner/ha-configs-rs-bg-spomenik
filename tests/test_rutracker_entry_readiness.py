"""Verify selected-entry readiness through the actual offline torrent card."""

# These standalone fixtures use the established nonpackage DOM harness.
# ruff: noqa: INP001
from __future__ import annotations

import runpy
import types
import unittest
from pathlib import Path

lifecycle = types.SimpleNamespace(
    **runpy.run_path(
        str(Path(__file__).with_name("test_rutracker_torrent_lifecycle.py"))
    ),
)

ENTRY_HARNESS = r"""
function entryCard(entryId = "fixture-entry-b") {
  const clock = controlledClock();
  const calls = [];
  const pending = [];
  const state = {failure: null, playback: false, deferred: false};
  const rows = {
    "fixture-entry-a": {id: 7, hashString: "1".repeat(40), name: "Other daemon movie",
      status: "seeding", percent_done: 1, download_dir: "/fixture/a", error_string: ""},
    "fixture-entry-b": {id: 8, hashString: "2".repeat(40), name: "Selected daemon movie",
      status: "seeding", percent_done: 1, download_dir: "/fixture/b", error_string: ""},
  };
  const card = document.createElement("transmission-torrents-card");
  card.setConfig({entry_id: entryId});
  const hass = {
    states: {
      "sensor.transmission_status": {state: "unavailable", attributes: {}},
      "sensor.transmission_total_torrents": {
        state: "1", attributes: {torrent_info: {"Other daemon movie": rows["fixture-entry-a"]}},
      },
      "sensor.selected_daemon_status": {state: "seeding", attributes: {}},
    },
    async callService(domain, service, data) {
      calls.push({domain, service, data: {...data}});
      if (service === "get_torrents") {
        assert.equal(domain, "rutracker_transmission");
        assert.ok(rows[data.entry_id]);
        if (state.deferred) return new Promise((resolve, reject) => {
          pending.push({entry: data.entry_id, resolve, reject});
        });
        if (state.failure) throw new Error(state.failure);
        return {response: {torrents: [{...rows[data.entry_id]}],
          playback_supported: state.playback}};
      }
      if (domain === "rutracker_transmission") {
        assert.equal(service, "torrent_action");
        return {response: {ok: true}};
      }
      assert.equal(domain, "script");
      assert.equal(service, "transmission_play_torrent");
      return undefined;
    },
  };
  document.body.append(card);
  card.hass = hass;
  return {card, hass, clock, calls, pending, state, rows};
}
"""


class TorrentEntryReadinessTests(unittest.TestCase):
    """Use real custom elements and service responses for two distinct entries."""

    node: str
    jsdom: Path
    card_js: Path
    setUpClass = classmethod(lifecycle.TorrentLifecycleTests.setUpClass.__func__)

    def run_dom_case(self, body: str) -> None:
        lifecycle.boundary.RealDomFocusTests.run_dom_case(
            self, lifecycle.LIFECYCLE_HARNESS + ENTRY_HARNESS + body
        )

    def test_selected_entry_ignores_other_sensor_and_preserves_playback_affinity(
        self,
    ) -> None:
        self.run_dom_case(r"""
const {card, clock, calls, state, rows} = entryCard();
await clock.advance(0);
const selected = rows["fixture-entry-b"];
assert.deepEqual(calls.filter(call => call.service === "get_torrents"), [{
  domain: "rutracker_transmission", service: "get_torrents",
  data: {entry_id: "fixture-entry-b"},
}]);
assert.equal(card._snapshotEntry, "fixture-entry-b");
assert.equal(card._snapshotReady, true);
assert.equal(card._canAct(selected.hashString), true);
assert.equal(button(card, "stop").disabled, false);
assert.equal(button(card, "play").disabled, true);
button(card, "play").click();
assert.equal(calls.filter(call => call.domain === "script").length, 0);
await clickStop(card);
assert.deepEqual(calls.filter(call => call.service === "torrent_action"), [{
  domain: "rutracker_transmission", service: "torrent_action",
  data: {entry_id: "fixture-entry-b", torrent_hash: selected.hashString, action: "stop"},
}]);
state.playback = true;
await card._refreshTorrents(true);
assert.equal(button(card, "play").disabled, false);
button(card, "play").click();
await new Promise(resolve => setImmediate(resolve));
assert.deepEqual(calls.filter(call => call.domain === "script"), [{
  domain: "script", service: "transmission_play_torrent",
  data: {id: "8", name: selected.name, download_dir: selected.download_dir,
    media_type: "auto", torrent_hash: selected.hashString},
}]);
""")

    def test_selected_entry_failure_disables_actions_despite_healthy_other_sensor(
        self,
    ) -> None:
        self.run_dom_case(r"""
const {card, hass, clock, state, calls} = entryCard();
hass.states["sensor.transmission_status"].state = "seeding";
state.playback = true;
await clock.advance(0);
assert.equal(button(card, "stop").disabled, false);
assert.equal(button(card, "play").disabled, false);
state.failure = "Selected entry backend unavailable";
await clock.advance(15000);
assert.equal(card._snapshotReady, false);
assert.match(card._message, /Selected entry backend unavailable/);
assert.equal(button(card, "stop").disabled, true);
assert.equal(button(card, "play").disabled, true);
button(card, "stop").click();
button(card, "play").click();
assert.equal(calls.filter(call => call.service === "torrent_action").length, 0);
assert.equal(calls.filter(call => call.domain === "script").length, 0);
assert.deepEqual(calls.map(call => call.data.entry_id),
  ["fixture-entry-b", "fixture-entry-b"]);
""")

    def test_late_other_entry_response_cannot_authorize_current_entry(self) -> None:
        self.run_dom_case(r"""
const {card, hass, state, pending, calls, rows} = entryCard("fixture-entry-a");
hass.states["sensor.transmission_status"].state = "seeding";
state.deferred = true;
const refresh = card._refreshTorrents(true);
assert.equal(pending.length, 1);
assert.equal(pending[0].entry, "fixture-entry-a");
card.setConfig({entry_id: "fixture-entry-b"});
hass.states["sensor.transmission_status"].state = "unavailable";
assert.equal(card._snapshotReady, false);
pending[0].resolve({response: {torrents: [rows["fixture-entry-a"]], playback_supported: true}});
await new Promise(resolve => setImmediate(resolve));
assert.equal(pending.length, 2);
assert.equal(pending[1].entry, "fixture-entry-b");
assert.equal(card._snapshotReady, false);
assert.equal(card._canAct(rows["fixture-entry-a"].hashString), false);
assert.equal(card.shadowRoot.textContent.includes("Other daemon movie"), false);
pending[1].resolve({response: {torrents: [rows["fixture-entry-b"]], playback_supported: false}});
await refresh;
assert.equal(card._snapshotEntry, "fixture-entry-b");
assert.equal(card._snapshotReady, true);
assert.equal(card._playbackSupported, false);
assert.equal(button(card, "stop").disabled, false);
assert.equal(button(card, "play").disabled, true);
assert.equal(button(card, "stop").dataset.hash, rows["fixture-entry-b"].hashString);
assert.deepEqual(calls.map(call => call.data.entry_id),
  ["fixture-entry-a", "fixture-entry-b"]);
""")
