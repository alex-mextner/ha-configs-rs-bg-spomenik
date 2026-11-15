"""Exercise initial entry isolation and partial search results in real DOM."""

# Match the adjacent standalone, nonpackage offline browser fixtures.
# ruff: noqa: INP001
from __future__ import annotations

import runpy
import types
import unittest
from pathlib import Path

boundary = types.SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_rutracker_focus.py"))),
)


class InitialResultsTests(unittest.TestCase):
    """Use production custom elements and an authenticated-service test double."""

    node: str
    jsdom: Path
    card_js: Path
    setUpClass = classmethod(boundary.RealDomFocusTests.setUpClass.__func__)
    run_dom_case = boundary.RealDomFocusTests.run_dom_case

    def test_initial_remote_failure_never_displays_local_sensor_rows(self) -> None:
        self.run_dom_case(r"""
const card = document.createElement("transmission-torrents-card");
card.setConfig({entry_id: "fixture-remote-entry"});
const local = {id: 1, hashString: "1".repeat(40), percent_done: 0.42,
  status: "downloading", download_dir: "/fixture/local"};
const remote = {id: 2, hashString: "2".repeat(40), name: "Remote movie",
  percent_done: 0.12, status: "downloading", error_string: ""};
let failed = true;
const calls = [];
const hass = {
  states: {
    "sensor.transmission_status": {state: "idle", attributes: {}},
    "sensor.transmission_total_torrents": {state: "1", attributes: {
      torrent_info: {"Foreign local movie": local},
    }},
  },
  async callService(domain, service, data) {
    calls.push({domain, service, data});
    assert.equal(domain, "rutracker_transmission");
    assert.equal(service, "get_torrents");
    assert.equal(data.entry_id, "fixture-remote-entry");
    if (failed) throw new Error("fixture remote failed");
    return {response: {torrents: [remote], playback_supported: true}};
  },
};
document.body.append(card);
card.hass = hass;
assert.equal(card._torrents().length, 0, "Unbound sensor rows are not a snapshot");
assert.doesNotMatch(card.shadowRoot.textContent, /Foreign local movie|42\.00%/);
await card._refreshTorrents(true);
assert.equal(card._snapshotReady, false);
assert.equal(card._canAct(local.hashString), false);
assert.doesNotMatch(card.shadowRoot.textContent, /Foreign local movie|42\.00%/);
assert.match(card.shadowRoot.textContent, /fixture remote failed/);
failed = false;
await card._refreshTorrents(true);
assert.equal(card._snapshotReady, true);
assert.equal(card._snapshotEntry, "fixture-remote-entry");
assert.equal(card._canAct(remote.hashString), true);
assert.match(card.shadowRoot.textContent, /Remote movie/);
assert.doesNotMatch(card.shadowRoot.textContent, /Foreign local movie/);
assert.ok(calls.length >= 2);
""")

    def test_partial_error_offers_downloadable_alternatives(self) -> None:
        self.run_dom_case(r"""
const {card, hass, attrs} = resultsCard();
attrs.status = "error";
attrs.partial_results = true;
attrs.results = [];
attrs.alternatives = [{id: "rt-alt", title: "Alternative 720p", size: "7 GB",
  release_token: "c".repeat(64), downloadable: true}];
card.hass = hass;
assert.equal(card.shadowRoot.querySelector(".empty").textContent,
  "Подходящих вариантов нет. Откройте другие варианты выше.");
assert.doesNotMatch(card.shadowRoot.textContent, /Поиск не выполнен/);
const variants = button(card, "variants");
assert.equal(variants.disabled, false);
variants.click();
assert.match(card.shadowRoot.textContent, /Alternative 720p/);
assert.equal(button(card, "download").disabled, false);
""")

    def test_running_and_empty_error_keep_their_status_messages(self) -> None:
        self.run_dom_case(r"""
const {card, hass, attrs} = resultsCard();
attrs.results = [];
attrs.status = "error";
card.hass = hass;
assert.equal(card.shadowRoot.querySelector(".empty").textContent,
  "Поиск не выполнен.");
attrs.status = "running";
attrs.alternatives = [{id: "rt-alt", title: "Candidate"}];
card.hass = hass;
assert.equal(card.shadowRoot.querySelector(".empty").textContent, "Идет поиск...");
""")


if __name__ == "__main__":
    unittest.main()
