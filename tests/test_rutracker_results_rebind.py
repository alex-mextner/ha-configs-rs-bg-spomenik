"""Results entity rebinding updates the displayed and submitted release together."""

# Use the existing standalone unittest style and real DOM harness.
# ruff: noqa: INP001
from __future__ import annotations

import runpy
import types
import unittest
from pathlib import Path

boundary = types.SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_rutracker_focus.py"))),
)

SETUP = r"""
const card = document.createElement("rutracker-results-card");
const config = {entity: "sensor.results_a", result_input: null, select_entity: null};
card.setConfig(config);
const state = (title, token) => ({state: "1", attributes: {
  query: "Same query", status: "done", searched_at: "same-search-stamp",
  results: [{id: "rt-1", title, release_token: token.repeat(64),
    size: "1 GB", downloadable: true}], alternatives: [],
}});
const calls = [];
const hass = {
  states: {
    "sensor.results_a": state("First release", "a"),
    "sensor.results_b": state("Second release", "b"),
  },
  async callService(domain, service, data) {
    calls.push({domain, service, data});
    return {response: {ok: true, title: "Accepted fixture release"}};
  },
};
document.body.append(card);
card.hass = hass;
assert.equal(card.shadowRoot.querySelector(".title").textContent, "First release");
"""


class ResultsRebindTests(unittest.TestCase):
    """Use real custom elements and click handlers with a synthetic HA boundary."""

    run_dom_case = boundary.RealDomFocusTests.run_dom_case

    @classmethod
    def setUpClass(cls) -> None:
        """Reuse the pinned jsdom loader without running the focus fixture cases."""
        boundary.RealDomFocusTests.setUpClass.__func__(cls)

    def test_entity_rebind_renders_the_release_submitted_by_the_real_button(
        self,
    ) -> None:
        """The same result ID cannot display A while submitting B after setConfig."""
        self.run_dom_case(
            SETUP
            + r"""
const previous = button(card, "download");
card.setConfig({...config, entity: "sensor.results_b"});
assert.equal(card._hass, hass);
const shown = card.shadowRoot.querySelector(".title").textContent;
const oldConnectedBeforeClick = previous.isConnected;
button(card, "download").click();
await new Promise(resolve => setImmediate(resolve));
assert.equal(calls.length, 1);
assert.equal(calls[0].domain, "rutracker_transmission");
assert.equal(calls[0].service, "add");
const sent = calls[0].data;
console.log("REBIND_OBSERVED", JSON.stringify({shown,
  token: sent.release_token, oldConnectedBeforeClick}));
assert.equal(sent.release_token,
  (shown === "First release" ? "a" : "b").repeat(64),
  "Submitted release must match the release displayed before the click");
assert.equal(shown, "Second release");
assert.equal(oldConnectedBeforeClick, false);
assert.equal(sent.result_id, "rt-1");
assert.equal(sent.search_timestamp, "same-search-stamp");
""",
        )

    def test_entity_rebind_without_state_removes_the_previous_actions(self) -> None:
        """Missing newly selected state must not leave the prior release visible."""
        self.run_dom_case(
            SETUP
            + r"""
const previous = button(card, "download");
card.setConfig({...config, entity: "sensor.results_missing"});
assert.equal(card._hass, hass);
assert.equal(card.shadowRoot.querySelector(".title"), null);
assert.equal(card.shadowRoot.querySelector('button[data-action="download"]'), null);
assert.equal(previous.isConnected, false);
previous.click();
await new Promise(resolve => setImmediate(resolve));
assert.equal(calls.length, 0);
""",
        )

    def test_identical_config_preserves_the_live_download_button_and_focus(
        self,
    ) -> None:
        """An unchanged binding keeps the existing enabled pointer/focus target."""
        self.run_dom_case(
            SETUP
            + r"""
const previous = focusButton(card, "download");
card.setConfig({...config});
expectPreservedFocus(card, previous, "download");
assert.equal(card.shadowRoot.querySelector(".title").textContent, "First release");
assert.equal(calls.length, 0);
""",
        )
