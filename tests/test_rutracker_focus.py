"""
Exercise keyboard focus with real custom elements and a cached jsdom 26.1.0.

Run the documented npm setup in tests/browser-dom, or set
RUTRACKER_JSDOM_PATH to an existing pinned jsdom package directory.
RUTRACKER_CARD_JS optionally selects a private card candidate. The fixture never
installs packages, loads network resources, or sends Home Assistant mutations.
"""
# The standalone tests intentionally have no package marker; retain unittest
# assertions consistent with the adjacent offline card fixtures.
# ruff: noqa: INP001, PT009

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CARD_RELATIVE_PATH = "www/community/rutracker-results-card/rutracker-results-card.js"

DOM_HARNESS = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const {JSDOM} = require(process.argv[2]);
const dom = new JSDOM("<!doctype html><html><body></body></html>", {
  runScripts: "outside-only", pretendToBeVisual: true,
});
const {window} = dom;
const {document} = window;
window.eval(fs.readFileSync(process.argv[3], "utf8"));

function resultsCard() {
  const card = document.createElement("rutracker-results-card");
  card.setConfig({});
  const attrs = {
    query: "Example", status: "done", searched_at: "fixture-search-1",
    results: [{
      id: "rt-1", title: "Example 1080p", size: "8 GB",
      release_token: "a".repeat(64), downloadable: true,
    }],
    alternatives: [],
  };
  const hass = {
    states: {
      "sensor.ruttracker_search_results": {state: "1", attributes: attrs},
    },
    callService() { throw new Error("Focus tests must not request mutations"); },
  };
  document.body.append(card);
  card.hass = hass;
  return {card, hass, attrs};
}

async function torrentsCard() {
  const card = document.createElement("transmission-torrents-card");
  card.setConfig({entry_id: "fixture-entry-a"});
  const torrent = {
    id: 7, name: "Example", status: "seeding", percent_done: 1,
    hashString: "1".repeat(40), download_dir: "/fixture/Example",
    error_string: "",
  };
  const snapshot = {torrents: [torrent], playback_supported: true};
  const hass = {
    states: {
      "sensor.transmission_status": {state: "seeding", attributes: {}},
      "sensor.transmission_total_torrents": {state: "1", attributes: {}},
    },
    async callService(domain, service, data) {
      assert.equal(domain, "rutracker_transmission");
      assert.equal(service, "get_torrents");
      assert.equal(data.entry_id, card.config.entry_id);
      return {response: snapshot};
    },
  };
  document.body.append(card);
  card.hass = hass;
  await card._refreshTorrents(true);
  return {card, hass, torrent, snapshot};
}

function button(card, action) {
  const found = card.shadowRoot.querySelector(`button[data-action="${action}"]`);
  assert.ok(found, `Missing real ${action} button`);
  return found;
}

function focusButton(card, action) {
  const found = button(card, action);
  assert.equal(found.disabled, false);
  found.focus();
  assert.equal(document.activeElement, card);
  assert.equal(card.shadowRoot.activeElement, found);
  return found;
}

function expectPreservedFocus(card, previous, action) {
  const current = button(card, action);
  assert.equal(current, previous, "Identical markup must retain the actual button");
  assert.equal(previous.isConnected, true);
  assert.equal(current.disabled, false);
  assert.equal(card.shadowRoot.activeElement, current,
    `Unrelated hass update must retain keyboard focus on ${action}`);
}

function expectNoFocus(card, previous, action, disabled = false) {
  const current = button(card, action);
  assert.notEqual(current, previous);
  assert.equal(previous.isConnected, false);
  assert.equal(current.disabled, disabled);
  assert.equal(card.shadowRoot.activeElement, null,
    "Focus must not migrate to another identity or a disabled control");
}

async function clickAcrossUnrelatedUpdate(card, hass, action) {
  const pressed = button(card, action);
  assert.equal(pressed.disabled, false);
  pressed.dispatchEvent(new window.MouseEvent("mousedown", {
    bubbles: true, composed: true, button: 0,
  }));
  card.hass = {
    ...hass, states: {...hass.states, "sensor.unrelated": {state: "29"}},
  };
  const released = button(card, action);
  assert.equal(released, pressed, "Do not remove the pressed target during a hass update");
  assert.equal(pressed.isConnected, true);
  released.dispatchEvent(new window.MouseEvent("mouseup", {
    bubbles: true, composed: true, button: 0,
  }));
  released.click();
  await new Promise(resolve => setImmediate(resolve));
}
"""

DOM_FINISH = r"""
})().then(() => {
  dom.window.close();
  console.log("REAL_DOM_CASE_COMPLETED");
}).catch(error => {
  dom.window.close();
  console.error(error);
  process.exitCode = 1;
});
"""


class RealDomFocusTests(unittest.TestCase):
    """Verify focus through production renderers instead of a fake shadow root."""

    node: str
    jsdom: Path
    card_js: Path

    @classmethod
    def setUpClass(cls) -> None:
        node = shutil.which("node")
        configured = os.environ.get("RUTRACKER_JSDOM_PATH") or str(
            ROOT / "tests/browser-dom/node_modules/jsdom"
        )
        directory = Path(configured).resolve()
        if node is None or not (directory / "package.json").is_file():
            message = (
                "Install Node.js and run `npm ci --prefix tests/browser-dom "
                "--ignore-scripts --no-audit --no-fund`; an existing pinned "
                "RUTRACKER_JSDOM_PATH is also supported."
            )
            raise RuntimeError(message)
        cls.node = node
        cls.jsdom = directory
        package = json.loads((cls.jsdom / "package.json").read_text(encoding="utf-8"))
        if package.get("version") != "26.1.0":
            message = "The DOM fixture requires the explicit pinned jsdom 26.1.0."
            raise ValueError(message)
        cls.card_js = Path(
            os.environ.get("RUTRACKER_CARD_JS", str(ROOT / CARD_RELATIVE_PATH))
        ).resolve()
        if not cls.card_js.is_file():
            raise FileNotFoundError(cls.card_js)

    def run_dom_case(self, body: str) -> None:
        script = DOM_HARNESS + "\n(async () => {\n" + body + DOM_FINISH
        descriptor, log_name = tempfile.mkstemp(
            prefix="ha-rutracker-focus-", suffix=".log", dir="/tmp"
        )
        self.addCleanup(Path(log_name).unlink, missing_ok=True)
        with os.fdopen(descriptor, "w", encoding="utf-8") as log:
            log.write(f"case={self.id()}\n")
            try:
                # Only a resolved Node binary and explicit offline fixture paths.
                result = subprocess.run(  # noqa: S603 - no shell or network input.
                    [self.node, "-", str(self.jsdom), str(self.card_js)],
                    input=script,
                    text=True,
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                log.write("Node exceeded the bounded ten-second DOM deadline.\n")
                raise
            finally:
                sys.stderr.write(f"Temporary DOM fixture log: {log_name}\n")
            log.write(f"returncode={result.returncode}\n")
            log.write(result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines().count("REAL_DOM_CASE_COMPLETED"), 1)

    def test_results_download_keeps_focus_on_unrelated_hass_update(self) -> None:
        self.run_dom_case(r"""
const {card, hass} = resultsCard();
const previous = focusButton(card, "download");
hass.states["sensor.unrelated"] = {state: "21"};
card.hass = hass;
expectPreservedFocus(card, previous, "download");
""")

    def test_results_changed_release_cannot_inherit_download_focus(self) -> None:
        self.run_dom_case(r"""
const {card, hass, attrs} = resultsCard();
const previous = focusButton(card, "download");
attrs.results[0].release_token = "b".repeat(64);
card.hass = hass;
expectNoFocus(card, previous, "download");
""")

    def test_results_changed_search_cannot_inherit_download_focus(self) -> None:
        self.run_dom_case(r"""
const {card, hass, attrs} = resultsCard();
const previous = focusButton(card, "download");
attrs.searched_at = "fixture-search-2";
card.hass = hass;
expectNoFocus(card, previous, "download");
""")

    def test_results_busy_download_does_not_restore_disabled_focus(self) -> None:
        self.run_dom_case(r"""
const {card, hass} = resultsCard();
const previous = focusButton(card, "download");
// Establish the same pending release that the production download path records.
card._pendingDownloads = new Set([card._captureSelection("rt-1").stamp]);
card.hass = hass;
expectNoFocus(card, previous, "download", true);
""")

    def test_torrents_play_keeps_focus_on_unrelated_hass_update(self) -> None:
        self.run_dom_case(r"""
const {card, hass} = await torrentsCard();
const previous = focusButton(card, "play");
hass.states["sensor.unrelated"] = {state: "22"};
card.hass = hass;
expectPreservedFocus(card, previous, "play");
""")

    def test_torrents_changed_hash_cannot_inherit_play_focus(self) -> None:
        self.run_dom_case(r"""
const {card, hass, torrent} = await torrentsCard();
const previous = focusButton(card, "play");
torrent.hashString = "2".repeat(40);
await card._fetchTorrentSnapshot();
card.hass = hass;
expectNoFocus(card, previous, "play");
""")

    def test_torrents_changed_entry_cannot_inherit_play_focus(self) -> None:
        """Entry changes clear the old snapshot before loading its replacement."""
        self.run_dom_case(r"""
const {card, hass} = await torrentsCard();
const previous = focusButton(card, "play");
// Entry changes discard the snapshot; this does not isolate a focus-key field.
card.setConfig({entry_id: "fixture-entry-b"});
assert.equal(previous.isConnected, false);
assert.equal(card.shadowRoot.activeElement, null);
await card._fetchTorrentSnapshot();
card.hass = hass;
expectNoFocus(card, previous, "play");
""")

    def test_torrents_changed_native_id_cannot_inherit_play_focus(self) -> None:
        self.run_dom_case(r"""
const {card, hass, torrent} = await torrentsCard();
const previous = focusButton(card, "play");
torrent.id = 8;
await card._fetchTorrentSnapshot();
card.hass = hass;
expectNoFocus(card, previous, "play");
""")

    def test_torrents_pending_play_does_not_restore_disabled_focus(self) -> None:
        self.run_dom_case(r"""
const {card, hass} = await torrentsCard();
const previous = focusButton(card, "play");
card._playPending = {};
card.hass = hass;
expectNoFocus(card, previous, "play", true);
""")

    def test_results_pressed_download_survives_identical_render(self) -> None:
        """Dispatch the retained real button through its production click handler."""
        self.run_dom_case(r"""
const {card, hass} = resultsCard();
const requests = [];
hass.callService = async (domain, service, data) => {
  requests.push({domain, service, data});
  return {response: {ok: true, title: "Example"}};
};
await clickAcrossUnrelatedUpdate(card, hass, "download");
const adds = requests.filter(row => row.service === "add");
assert.equal(adds.length, 1);
assert.equal(adds[0].domain, "rutracker_transmission");
assert.equal(adds[0].data.result_id, "rt-1");
assert.equal(adds[0].data.search_timestamp, "fixture-search-1");
assert.equal(adds[0].data.release_token, "a".repeat(64));
assert.equal(card._pendingDownloads.size, 0);
""")

    def test_torrents_pressed_play_survives_identical_render(self) -> None:
        """Keep pointer targets and the original full-hash playback request."""
        self.run_dom_case(r"""
const {card, hass} = await torrentsCard();
const requests = [];
const originalService = hass.callService;
hass.callService = async (domain, service, data) => {
  if (domain === "script") {
    requests.push({domain, service, data});
    return;
  }
  return originalService(domain, service, data);
};
await clickAcrossUnrelatedUpdate(card, hass, "play");
assert.equal(requests.length, 1);
assert.equal(requests[0].service, "transmission_play_torrent");
assert.equal(requests[0].data.id, "7");
assert.equal(requests[0].data.torrent_hash, "1".repeat(40));
assert.equal(card._pendingActions.size, 0);
""")

    def test_source_retry_pressed_button_keeps_its_receipt(self) -> None:
        """Retain the retry target without substituting an Add operation."""
        self.run_dom_case(r"""
const {card, hass} = resultsCard();
const receipt = {version: 1, source: {hash: "3".repeat(40)}, nonce: "fixture"};
const selection = card._captureSelection("rt-1");
card._setResultFeedback(selection, "info", "Needs setup", {receipt, retryable: true});
card._render();
const requests = [];
hass.callService = async (domain, service, data) => {
  requests.push({domain, service, data});
  return {response: {ok: true}};
};
await clickAcrossUnrelatedUpdate(card, hass, "retry-source");
assert.equal(requests.length, 1);
assert.equal(requests[0].domain, "rutracker_transmission");
assert.equal(requests[0].service, "retry_source_registration");
assert.deepEqual(JSON.parse(JSON.stringify(requests[0].data.receipt)), receipt);
assert.equal(card._pendingDownloads.size, 0);
""")

    def test_summary_uses_only_incomplete_download_percentages(self) -> None:
        """Render mixed, all-complete and empty snapshots through real elements."""
        self.run_dom_case(r"""
const {card, hass, torrent, snapshot} = await torrentsCard();
snapshot.torrents = [
  torrent,
  {...torrent, id: 8, hashString: "2".repeat(40), percent_done: 0.1234},
  {...torrent, id: 9, hashString: "3".repeat(40), percent_done: 0.5678},
];
await card._fetchTorrentSnapshot();
card.hass = hass;
const progress = () => card.shadowRoot.querySelector(".summary .metric:nth-child(2) .value").textContent;
assert.equal(progress(), "56.78% · 2 не завершен");
snapshot.torrents = [torrent];
await card._fetchTorrentSnapshot();
card.hass = hass;
assert.equal(progress(), "100% · завершено");
snapshot.torrents = [];
await card._fetchTorrentSnapshot();
card.hass = hass;
assert.equal(progress(), "0 торрентов");
""")


if __name__ == "__main__":
    unittest.main()
