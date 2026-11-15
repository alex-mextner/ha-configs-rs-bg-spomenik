"""Exercise torrent-card refresh scheduling and diagnostics in real custom elements."""

# These standalone fixtures intentionally follow the existing nonpackage layout.
# ruff: noqa: INP001
from __future__ import annotations

import runpy
import types
import unittest
from pathlib import Path

boundary = types.SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_rutracker_focus.py"))),
)

LIFECYCLE_HARNESS = r"""
function controlledClock() {
  let now = 100000;
  let nextId = 1;
  const timeouts = new Map();
  const intervals = new Map();
  window.Date.now = () => now;
  window.setTimeout = (callback, delay) => {
    const id = nextId++;
    timeouts.set(id, {callback, delay: Number(delay), due: now + Number(delay)});
    return id;
  };
  window.clearTimeout = id => timeouts.delete(id);
  window.setInterval = (callback, delay) => {
    const id = nextId++;
    intervals.set(id, {callback, delay: Number(delay), due: now + Number(delay)});
    return id;
  };
  window.clearInterval = id => intervals.delete(id);
  return {
    timeouts, intervals,
    async advance(duration = 0) {
      const target = now + duration;
      for (let count = 0; count < 30; count++) {
        const pending = [
          ...Array.from(timeouts, ([id, row]) => ({id, row, recurring: false})),
          ...Array.from(intervals, ([id, row]) => ({id, row, recurring: true})),
        ].filter(item => item.row.due <= target).sort((a, b) => a.row.due - b.row.due);
        if (!pending.length) { now = target; return; }
        const {id, row, recurring} = pending[0];
        now = row.due;
        if (recurring) row.due += row.delay;
        else timeouts.delete(id);
        row.callback();
        await new Promise(resolve => setImmediate(resolve));
      }
      throw new Error("Fixture timer iteration limit exceeded");
    },
  };
}

async function readyCard(refreshInterval = 15000) {
  const clock = controlledClock();
  const calls = [];
  const torrent = {id: 7, hashString: "1".repeat(40), name: "Fixture movie",
    status: "seeding", percent_done: 1, download_dir: "/fixture/movie", error_string: ""};
  const state = {torrents: [torrent], fetchError: null, actionError: null};
  const config = {entry_id: "fixture-entry-a", refresh_interval: refreshInterval};
  const card = document.createElement("transmission-torrents-card");
  card.setConfig(config);
  const hass = {
    states: {
      "sensor.transmission_status": {state: "seeding", attributes: {}},
      "sensor.transmission_total_torrents": {state: "1", attributes: {}},
    },
    async callService(domain, service, data) {
      calls.push({domain, service, data: {...data}});
      assert.equal(domain, "rutracker_transmission");
      if (service === "get_torrents") {
        if (state.fetchError) throw new Error(state.fetchError);
        return {response: {torrents: state.torrents.map(row => ({...row})), playback_supported: true}};
      }
      assert.equal(service, "torrent_action");
      if (state.actionError) throw new Error(state.actionError);
      return {response: {ok: true}};
    },
  };
  document.body.append(card);
  card.hass = hass;
  await clock.advance(0);
  assert.equal(card._snapshotReady, true);
  assert.equal(card._playbackSupported, true);
  return {card, hass, config, torrent, state, calls, clock};
}

async function clickStop(card) {
  const stop = card.shadowRoot.querySelector("button[data-action='stop']");
  assert.ok(stop);
  assert.equal(stop.disabled, false);
  stop.click();
  await new Promise(resolve => setImmediate(resolve));
}
"""


class TorrentLifecycleTests(unittest.TestCase):
    """Observe production timers, click dispatch and rendered service failures."""

    node: str
    jsdom: Path
    card_js: Path
    setUpClass = classmethod(boundary.RealDomFocusTests.setUpClass.__func__)

    def run_dom_case(self, body: str) -> None:
        boundary.RealDomFocusTests.run_dom_case(self, LIFECYCLE_HARNESS + body)

    def test_identical_config_preserves_action_readiness(self) -> None:
        self.run_dom_case(r"""
const {card, config, torrent, calls} = await readyCard();
const original = card.shadowRoot.querySelector("button[data-action='stop']");
card.setConfig({...config});
assert.equal(card.shadowRoot.querySelector("button[data-action='stop']"), original);
await clickStop(card);
const actions = calls.filter(call => call.service === "torrent_action");
assert.deepEqual(actions, [{domain: "rutracker_transmission", service: "torrent_action",
  data: {entry_id: config.entry_id, torrent_hash: torrent.hashString, action: "stop"}}]);
assert.equal(card._snapshotReady, true);
""")

    def test_new_entry_preempts_an_old_delayed_refresh(self) -> None:
        self.run_dom_case(r"""
const {card, config, calls, clock} = await readyCard();
card._scheduleRefresh(12000);
const oldTimer = card._refreshTimer;
card.setConfig({...config, entry_id: "fixture-entry-b"});
assert.equal(clock.timeouts.has(oldTimer), false);
assert.equal(card._snapshotReady, false);
assert.equal(card._canAct("1".repeat(40)), false);
await clock.advance(0);
assert.equal(calls.filter(call => call.service === "get_torrents").at(-1).data.entry_id,
  "fixture-entry-b");
assert.equal(card._snapshotEntry, "fixture-entry-b");
assert.equal(card._snapshotReady, true);
assert.equal(calls.filter(call => call.service === "torrent_action").length, 0);
""")

    def test_changed_interval_replaces_timer_and_disconnect_cleans_it(self) -> None:
        self.run_dom_case(r"""
const {card, config, calls, clock} = await readyCard(60000);
assert.deepEqual(Array.from(clock.intervals.values(), row => row.delay), [60000]);
card.setConfig({...config, refresh_interval: 15000});
assert.deepEqual(Array.from(clock.intervals.values(), row => row.delay), [15000]);
await clock.advance(0);
const before = calls.filter(call => call.service === "get_torrents").length;
await clock.advance(15000);
assert.equal(calls.filter(call => call.service === "get_torrents").length, before + 1);
assert.equal(card._canAct("1".repeat(40)), true);
card.remove();
assert.equal(clock.intervals.size, 0);
assert.equal(clock.timeouts.size, 0);
""")

    def test_permanent_errors_remain_visible_and_loading_stays_transient(self) -> None:
        self.run_dom_case(r"""
const {card, state} = await readyCard();
const messages = ["Service rutracker_transmission.get_torrents not found",
  "Config entry fixture-entry-a was not found", "Unknown error", "Backend unavailable"];
const observed = [];
for (const message of messages) {
  state.fetchError = message;
  await card._refreshTorrents(true);
  observed.push(card._message);
  assert.equal(card._snapshotReady, false);
  assert.equal(card.shadowRoot.querySelector("button[data-action='stop']").disabled, true);
}
assert.deepEqual(observed, messages);
state.fetchError = "Config entry is not loaded";
await card._refreshTorrents(true);
assert.match(card._message, /загружается.*автоматически/);
""")

    def test_successful_snapshot_prunes_only_errors_for_removed_hashes(self) -> None:
        self.run_dom_case(r"""
const {card, state, torrent, calls} = await readyCard();
state.actionError = "Fixture action denied";
await clickStop(card);
assert.equal(card._actionErrors.has(torrent.hashString), true);
assert.match(card.shadowRoot.textContent, /Fixture action denied/);
await card._refreshTorrents(true);
assert.equal(card._actionErrors.has(torrent.hashString), true);
state.torrents = [];
await card._refreshTorrents(true);
assert.equal(card._actionErrors.size, 0);
assert.doesNotMatch(card.shadowRoot.textContent, /Fixture action denied/);
assert.equal(calls.filter(call => call.service === "torrent_action").length, 1);
""")
