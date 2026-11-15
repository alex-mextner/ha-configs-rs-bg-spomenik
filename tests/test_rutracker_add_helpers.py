"""Exercise late Add hydration and local-only completion through real DOM."""

# Match the adjacent standalone, nonpackage unittest browser fixtures.
# ruff: noqa: INP001
from __future__ import annotations

import runpy
import types
import unittest
from pathlib import Path

boundary = types.SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_rutracker_focus.py"))),
)

ADD_HARNESS = r"""
const MAGNET = "magnet:?xt=urn:btih:" + "1".repeat(40);
const TOPIC = "https://rutracker.org/forum/viewtopic.php?t=1";
const entities = {
  torrent: "input_text.transmission_torrent",
  labels: "input_text.transmission_labels",
  downloadPath: "input_text.transmission_download_path",
};
function deferred() {
  let resolve;
  const promise = new Promise(done => {resolve = done;});
  return {promise, resolve};
}
const settle = () => new Promise(resolve => setImmediate(resolve));
function input(card, field) {
  const found = card.shadowRoot.getElementById(field);
  assert.ok(found);
  return found;
}
function edit(card, field, value, type = "input") {
  input(card, field).value = value;
  input(card, field).dispatchEvent(new window.Event(type, {bubbles: true, composed: true}));
}
function attach(hass, config = {}) {
  const card = document.createElement("transmission-add-card");
  card.setConfig(config);
  document.body.append(card);
  card.hass = hass;
  return card;
}
function addCard(initial = {}, config = {}) {
  const calls = [];
  const states = {
    [entities.torrent]: {state: MAGNET},
    [entities.labels]: {state: ""},
    [entities.downloadPath]: {state: "/downloads"},
    "input_text.next_torrent": {state: "new bound value"},
    ...initial,
  };
  const persisted = {...states};
  const control = {add: null, clear: null, failure: false, clearFailure: false, deferPublication: false,
    response: {ok: true, title: "Fixture"}};
  const hass = {
    states,
    async callService(domain, service, data) {
      calls.push({domain, service, data: {...data}});
      if (domain === "input_text") {
        assert.equal(service, "set_value");
        if (data.value === "" && data.entity_id === entities.torrent && control.clear) {
          await control.clear.promise;
        }
        if (data.value === "" && data.entity_id === entities.torrent && control.clearFailure) throw new Error("Fixture clear refused");
        persisted[data.entity_id] = {state: data.value};
        if (!control.deferPublication) this.states[data.entity_id] = {state: data.value};
        return {};
      }
      assert.ok(domain === "script" || domain === "rutracker_transmission");
      assert.equal(service, domain === "script" ? "transmission_add_torrent" : "add");
      if (control.add) await control.add.promise;
      if (control.failure) throw new Error("Fixture add refused");
      return {response: control.response};
    },
  };
  return {card: attach(hass, config), hass, calls, control, persisted};
}
function add(card) { input(card, "add").click(); }
function clearCalls(calls) {
  return calls.filter(call => call.domain === "input_text"
    && call.data.entity_id === entities.torrent && call.data.value === "");
}
"""


class AddHelperLifecycleTests(unittest.TestCase):
    """Keep pending helper state and local completion tied to the submitting form."""

    node: str
    jsdom: Path
    card_js: Path
    setUpClass = classmethod(boundary.RealDomFocusTests.setUpClass.__func__)

    def run_dom_case(self, body: str) -> None:
        boundary.RealDomFocusTests.run_dom_case(self, ADD_HARNESS + body)

    def test_late_path_availability_reaches_helper_and_add_payload(self) -> None:
        self.run_dom_case(r"""
for (const initial of [undefined, {state: "unknown"}, {state: "unavailable"}]) {
  const {card, hass, calls} = addCard({[entities.downloadPath]: initial});
  assert.equal(input(card, "downloadPath").value, "/home/ultra/Downloads");
  hass.states[entities.downloadPath] = {state: "/mnt/archive"};
  card.hass = hass;
  assert.equal(input(card, "downloadPath").value, "/mnt/archive");
  add(card); await settle();
  const sent = calls.find(call => call.domain === "script");
  assert.equal(sent.data.download_path, "/mnt/archive");
  assert.equal(hass.states[entities.downloadPath].state, "/mnt/archive");
  card.remove();
}
""")

    def test_late_hydration_preserves_typed_and_cleared_fields(self) -> None:
        self.run_dom_case(r"""
for (const field of ["torrent", "labels", "downloadPath"]) {
  for (const finalValue of ["typed owner value", ""]) {
    const {card, hass} = addCard({[entities[field]]: {state: "unavailable"}});
    edit(card, field, "first typed value");
    edit(card, field, finalValue, "change");
    hass.states[entities[field]] = {state: "/late helper value"};
    card.hass = hass;
    card.setConfig({});
    assert.equal(input(card, field).value, finalValue);
    card.remove();
  }
}
""")

    def test_rebinding_one_pending_field_preserves_unrelated_edits(self) -> None:
        self.run_dom_case(r"""
const {card, hass} = addCard({[entities.downloadPath]: {state: "unavailable"}});
edit(card, "torrent", "typed torrent");
edit(card, "labels", "typed labels");
hass.states["input_text.next_path"] = {state: "/next"};
card.setConfig({download_path_entity: "input_text.next_path"});
assert.equal(input(card, "torrent").value, "typed torrent");
assert.equal(input(card, "labels").value, "typed labels");
assert.equal(input(card, "downloadPath").value, "/next");
""")

    def test_explicit_clear_keeps_pending_torrent_empty_when_helper_arrives(
        self,
    ) -> None:
        self.run_dom_case(r"""
const {card, hass, calls} = addCard({[entities.torrent]: {state: "unavailable"}});
card.shadowRoot.querySelector('button[data-action="clear"]').click();
await settle();
assert.equal(clearCalls(calls).length, 1);
hass.states[entities.torrent] = {state: MAGNET};
card.hass = hass;
assert.equal(input(card, "torrent").value, "");
assert.equal(input(card, "status").textContent, "Поле очищено.");
""")

    def test_confirmed_add_clears_only_local_field_and_retains_shared_history(
        self,
    ) -> None:
        self.run_dom_case(r"""
for (const torrent of [MAGNET, TOPIC]) {
  const {card, hass, calls} = addCard({[entities.torrent]: {state: torrent}});
  add(card); await settle();
  assert.equal(input(card, "add").disabled, false);
  assert.equal(clearCalls(calls).length, 0);
  assert.equal(hass.states[entities.torrent].state, torrent);
  assert.equal(input(card, "torrent").value, "");
  const fresh = attach(hass);
  assert.equal(input(fresh, "torrent").value, torrent);
  fresh.remove(); card.remove();
}
""")

    def test_late_add_preserves_new_input_binding_or_other_client_helper(self) -> None:
        self.run_dom_case(r"""
for (const change of ["input", "binding", "other-client"]) {
  const {card, hass, calls, control} = addCard();
  control.add = deferred();
  add(card); await settle();
  assert.equal(calls.filter(call => call.domain === "script").length, 1);
  if (change === "input") edit(card, "torrent", "new typed value");
  if (change === "binding") card.setConfig({torrent_entity: "input_text.next_torrent"});
  if (change === "other-client") {
    hass.states[entities.torrent] = {state: "other client value"};
    card.hass = hass;
  }
  control.add.resolve(); await settle();
  assert.equal(clearCalls(calls).length, 0);
  assert.equal(input(card, "add").disabled, false);
  if (change === "input") assert.equal(input(card, "torrent").value, "new typed value");
  if (change === "binding") {
    assert.equal(input(card, "torrent").value, "new bound value");
    assert.equal(hass.states["input_text.next_torrent"].state, "new bound value");
  }
  if (change === "other-client") {
    assert.equal(input(card, "torrent").value, "");
    assert.equal(hass.states[entities.torrent].state, "other client value");
  }
  card.remove();
}
""")

    def test_unavailable_cleanup_service_does_not_delay_add_completion(self) -> None:
        self.run_dom_case(r"""
const {card, hass, calls, control} = addCard();
control.clear = deferred();
add(card); await settle();
assert.equal(clearCalls(calls).length, 0, "Completion must not start an asynchronous shared clear");
assert.equal(input(card, "add").disabled, false);
assert.equal(input(card, "torrent").value, "");
assert.equal(hass.states[entities.torrent].state, MAGNET);
assert.equal(card._addPending, false);
edit(card, "torrent", "new local input");
card.hass = hass;
assert.equal(input(card, "torrent").value, "new local input");
""")

    def test_failed_add_keeps_input_and_partial_success_keeps_recovery(self) -> None:
        self.run_dom_case(r"""
const rejected = addCard();
rejected.control.failure = true;
add(rejected.card); await settle();
assert.equal(clearCalls(rejected.calls).length, 0);
assert.equal(rejected.hass.states[entities.torrent].state, MAGNET);
assert.equal(input(rejected.card, "torrent").value, MAGNET);
assert.match(input(rejected.card, "status").textContent, /Fixture add refused/);
const receipt = {
  version: 1,
  binding: {transmission_url: "http://127.0.0.1:9091/transmission/rpc",
    media_bridge_url: "http://127.0.0.1:8787"},
  source: {hash: "a".repeat(40), source_url: TOPIC, source_name: "RuTracker",
    title: "Fixture series", media_type: "series", managed_queue: true,
    start_after_setup: false,
    creation_instance: {id: 7, daemon_epoch: "00000000-0000-4000-8000-000000000001:123:456"}},
};
const partial = addCard({[entities.torrent]: {state: TOPIC}});
partial.control.response = {ok: true, warning: "Queue busy", source_recovery: receipt,
  source_recovery_retryable: true};
add(partial.card); await settle();
assert.equal(clearCalls(partial.calls).length, 0);
assert.equal(input(partial.card, "torrent").value, "");
assert.equal(partial.hass.states[entities.torrent].state, TOPIC);
assert.equal(input(partial.card, "sourceRetry").hidden, false);
assert.match(input(partial.card, "status").textContent, /Queue busy/);
assert.deepEqual(JSON.parse(JSON.stringify(partial.card._manualRecovery.receipt)), receipt);
assert.equal(partial.calls.filter(call => call.domain === "rutracker_transmission").length, 1);
""")

    def test_acknowledged_write_does_not_authorize_shared_clear(
        self,
    ) -> None:
        self.run_dom_case(r"""
const {card, hass, calls, control, persisted} = addCard({[entities.torrent]: {state: ""}});
control.deferPublication = true;
edit(card, "torrent", MAGNET);
add(card); await settle();
assert.equal(hass.states[entities.torrent].state, "", "The frontend snapshot is still old");
assert.equal(persisted[entities.torrent].state, MAGNET, "Acknowledgement cannot authorize a later shared clear");
assert.equal(clearCalls(calls).length, 0);
assert.equal(input(card, "torrent").value, "");
hass.states = {...persisted};
card.hass = hass;
const fresh = attach(hass);
assert.equal(input(fresh, "torrent").value, MAGNET);
""")

    def test_add_never_calls_shared_cleanup_and_preserves_original_recovery(
        self,
    ) -> None:
        self.run_dom_case(r"""
for (const torrent of [MAGNET, TOPIC]) {
  const {card, hass, calls, control} = addCard({[entities.torrent]: {state: torrent}});
  const receipt = {
    version: 1,
    binding: {transmission_url: "http://127.0.0.1:9091/transmission/rpc",
      media_bridge_url: "http://127.0.0.1:8787"},
    source: {hash: "a".repeat(40), source_url: TOPIC, source_name: "RuTracker",
      title: "Fixture series", media_type: "series", managed_queue: true,
      start_after_setup: false,
      creation_instance: {id: 7, daemon_epoch: "00000000-0000-4000-8000-000000000001:123:456"}},
  };
  control.clearFailure = true;
  if (torrent === TOPIC) control.response = {ok: true, warning: "Queue busy",
    source_recovery: receipt, source_recovery_retryable: true};
  add(card); await settle();
  assert.equal(input(card, "status").className, torrent === MAGNET ? "status ok" : "status info");
  assert.doesNotMatch(input(card, "status").textContent, /Сохранённую ссылку/);
  assert.doesNotMatch(input(card, "status").textContent, /Добавление подтверждено/);
  if (torrent === MAGNET) assert.match(input(card, "status").textContent, /Запрос отправлен/);
  assert.equal(clearCalls(calls).length, 0);
  assert.equal(hass.states[entities.torrent].state, torrent);
  assert.equal(input(card, "torrent").value, "");
  assert.equal(calls.filter(call => call.domain !== "input_text").length, 1);
  if (torrent === TOPIC) {
    assert.equal(input(card, "sourceRetry").hidden, false);
    assert.match(input(card, "status").textContent, /Queue busy/);
    assert.deepEqual(JSON.parse(JSON.stringify(card._manualRecovery.receipt)), receipt);
  }
  card.remove();
}
""")

    def test_delayed_publication_cannot_authorize_clearing_another_client(self) -> None:
        self.run_dom_case(r"""
for (const torrent of [MAGNET, TOPIC]) {
  for (const initial of ["", torrent]) {
    const {card, hass, calls, control, persisted} = addCard({[entities.torrent]: {state: initial}});
    control.deferPublication = true;
    control.add = deferred();
    edit(card, "torrent", torrent);
    add(card); await settle();
    assert.equal(calls.filter(call => call.domain !== "input_text").length, 1);
    await hass.callService("input_text", "set_value", {entity_id: entities.torrent, value: "other client newer value"});
    assert.equal(persisted[entities.torrent].state, "other client newer value");
    assert.equal(hass.states[entities.torrent].state, initial, "The frontend snapshot is stale");
    control.add.resolve(); await settle();
    assert.equal(persisted[entities.torrent].state, "other client newer value", "Add completion must not erase another client's value");
    assert.equal(clearCalls(calls).length, 0);
    assert.equal(input(card, "torrent").value, "");
    assert.equal(input(card, "add").disabled, false);
    hass.states = {...persisted}; card.hass = hass;
    assert.equal(input(card, "torrent").value, "");
    const fresh = attach(hass);
    assert.equal(input(fresh, "torrent").value, "other client newer value");
    fresh.remove(); card.remove();
  }
}
""")


if __name__ == "__main__":
    unittest.main()
