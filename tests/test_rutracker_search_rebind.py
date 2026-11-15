"""Keep search helper rebinding distinct from an owner's unfinished form edits."""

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

SEARCH_HARNESS = r"""
function searchCard() {
  const calls = [];
  const card = document.createElement("rutracker-search-card");
  const config = {
    query_entity: "input_text.first_query",
    media_type_entity: "input_select.first_type",
  };
  card.setConfig(config);
  const hass = {
    states: {
      "input_text.first_query": {state: "First series"},
      "input_select.first_type": {state: "series"},
      "input_text.second_query": {state: "Second movie"},
      "input_select.second_type": {state: "movies"},
    },
    async callService(domain, service, data) {
      calls.push({domain, service, data: {...data}});
      if (domain === "input_text") {
        assert.equal(service, "set_value");
        this.states[data.entity_id] = {state: data.value};
        return {};
      }
      if (domain === "input_select") {
        assert.equal(service, "select_option");
        this.states[data.entity_id] = {state: data.option};
        return {};
      }
      assert.equal(domain, "rutracker_transmission");
      assert.equal(service, "search");
      return {response: {status: "done", results: [], message: "Fixture complete"}};
    },
  };
  document.body.append(card);
  card.hass = hass;
  return {card, hass, config, calls};
}

function waitingSearch(queryState, typeState) {
  const existing = searchCard();
  existing.card.remove();
  const {hass, config, calls} = existing;
  for (const [entity, state] of [
    [config.query_entity, queryState], [config.media_type_entity, typeState],
  ]) {
    if (state === undefined) delete hass.states[entity];
    else hass.states[entity] = {state};
  }
  const card = document.createElement("rutracker-search-card");
  card.setConfig(config);
  document.body.append(card);
  card.hass = hass;
  return {card, hass, config, calls};
}

function publishHelpers(card, hass, config) {
  hass.states[config.query_entity] = {state: "Late movie"};
  hass.states[config.media_type_entity] = {state: "movies"};
  card.hass = hass;
}

function edit(card, id, value) {
  const input = card.shadowRoot.getElementById(id);
  assert.ok(input);
  input.value = value;
  input.dispatchEvent(new window.Event("input", {bubbles: true, composed: true}));
}

async function submit(card, calls, queryEntity, typeEntity, query, mediaType) {
  const button = card.shadowRoot.getElementById("search");
  assert.equal(button.disabled, false);
  button.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(button.disabled, false);
  assert.equal(calls.length, 3);
  assert.deepEqual(calls[0], {domain: "input_text", service: "set_value",
    data: {entity_id: queryEntity, value: query}});
  assert.deepEqual(calls[1], {domain: "input_select", service: "select_option",
    data: {entity_id: typeEntity, option: mediaType}});
  assert.equal(calls[2].domain, "rutracker_transmission");
  assert.equal(calls[2].service, "search");
  assert.equal(calls[2].data.query, query);
  assert.equal(calls[2].data.media_type, mediaType);
}
"""


class SearchHelperRebindTests(unittest.TestCase):
    """Exercise real form fields, helper methods and the Search service payload."""

    node: str
    jsdom: Path
    card_js: Path
    setUpClass = classmethod(boundary.RealDomFocusTests.setUpClass.__func__)

    def run_dom_case(self, body: str) -> None:
        boundary.RealDomFocusTests.run_dom_case(self, SEARCH_HARNESS + body)

    def test_both_new_bindings_are_read_before_search_writes(self) -> None:
        self.run_dom_case(r"""
const {card, hass, calls} = searchCard();
card.setConfig({
  query_entity: "input_text.second_query",
  media_type_entity: "input_select.second_type",
});
await submit(card, calls, "input_text.second_query", "input_select.second_type",
  "Second movie", "movies");
assert.equal(hass.states["input_text.first_query"].state, "First series");
assert.equal(hass.states["input_select.first_type"].state, "series");
""")

    def test_type_rebind_preserves_typed_query_with_unchanged_helper(self) -> None:
        self.run_dom_case(r"""
const {card, config, calls} = searchCard();
edit(card, "query", "Unsubmitted title");
card.setConfig({...config, media_type_entity: "input_select.second_type"});
await submit(card, calls, "input_text.first_query", "input_select.second_type",
  "Unsubmitted title", "movies");
""")

    def test_query_rebind_preserves_typed_type_with_unchanged_helper(self) -> None:
        self.run_dom_case(r"""
const {card, config, calls} = searchCard();
edit(card, "mediaType", "both");
card.setConfig({...config, query_entity: "input_text.second_query"});
await submit(card, calls, "input_text.second_query", "input_select.first_type",
  "Second movie", "both");
""")

    def test_unchanged_bindings_preserve_edits_after_config_and_hass_update(
        self,
    ) -> None:
        self.run_dom_case(r"""
const {card, hass, config, calls} = searchCard();
edit(card, "query", "Typed title");
edit(card, "mediaType", "movies");
card.setConfig({...config, max_results: 3});
card.hass = {...hass, states: {...hass.states,
  "input_text.first_query": {state: "External helper update"}}};
await submit(card, calls, "input_text.first_query", "input_select.first_type",
  "Typed title", "movies");
assert.equal(calls[2].data.max_results, 3);
""")

    def test_missing_helper_states_hydrate_when_they_arrive(self) -> None:
        self.run_dom_case(r"""
const {card, hass, config, calls} = waitingSearch();
assert.equal(card._field("query"), "");
assert.equal(card._field("mediaType"), "series");
publishHelpers(card, hass, config);
await submit(card, calls, config.query_entity, config.media_type_entity,
  "Late movie", "movies");
""")

    def test_unknown_and_unavailable_helpers_wait_for_usable_state(self) -> None:
        self.run_dom_case(r"""
const {card, hass, config, calls} = waitingSearch("unknown", "unavailable");
publishHelpers(card, hass, config);
await submit(card, calls, config.query_entity, config.media_type_entity,
  "Late movie", "movies");
""")

    def test_early_typed_query_survives_late_state_while_type_hydrates(self) -> None:
        self.run_dom_case(r"""
const {card, hass, config, calls} = waitingSearch();
edit(card, "query", "Owner typed title");
publishHelpers(card, hass, config);
await submit(card, calls, config.query_entity, config.media_type_entity,
  "Owner typed title", "movies");
""")

    def test_early_edit_back_to_empty_is_not_overwritten(self) -> None:
        self.run_dom_case(r"""
const {card, hass, config, calls} = waitingSearch();
edit(card, "query", "Temporary title");
edit(card, "query", "");
edit(card, "mediaType", "both");
publishHelpers(card, hass, config);
assert.equal(card._field("query"), "");
assert.equal(card._field("mediaType"), "both");
card.shadowRoot.getElementById("search").click();
await new Promise(resolve => setImmediate(resolve));
assert.equal(calls.length, 0);
assert.match(card.shadowRoot.getElementById("status").textContent, /Введите название/);
""")
