/* Offline service-response contracts for both torrent add controls. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");

function fixture(kind, response) {
  const registered = new Map();
  const events = [];
  const context = vm.createContext({
    HTMLElement: class {},
    customElements: {get: name => registered.get(name), define: (name, cls) => registered.set(name, cls)},
    window: {dispatchEvent: event => events.push(event.type)},
    CustomEvent: class {constructor(type) {this.type = type;}},
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, "../www/community/rutracker-results-card/rutracker-results-card.js"), "utf8"), context);
  const card = new (registered.get(kind))();
  card.setConfig({});
  const calls = [];
  card._hass = {states: {}, callService: async (...args) => {calls.push(args); return response;}};
  if (kind === "rutracker-results-card") {
    card._render = () => {};
    card._selectResult = async () => {};
    card._resultTitle = () => "Selected title";
    return {card, calls, events, run: () => card._downloadResult("123"),
      feedback: () => card._feedback};
  }
  const fields = {torrent: "https://rutracker.org/forum/viewtopic.php?t=123", labels: "", downloadPath: "/downloads"};
  const helpers = [];
  card._field = id => fields[id];
  card._setField = (id, value) => {fields[id] = value;};
  card._setHelper = async (entity, value) => {helpers.push({entity, value});};
  card._setStatus = (kind, message) => {card._feedback = {kind, message};};
  const button = {disabled: false};
  return {card, calls, events, fields, helpers, button, run: () => card._addTorrent(button),
    feedback: () => card._feedback};
}

for (const kind of ["rutracker-results-card", "transmission-add-card"]) {
  for (const wrapper of ["response", "service_response", "direct"]) {
    test(kind + " keeps a rejected wrapped add visible: " + wrapper, async () => {
      const rejection = {ok: false, error: "Add rejected"};
      const f = fixture(kind, wrapper === "direct" ? rejection : {[wrapper]: rejection});
      await f.run();
      assert.equal(f.feedback().kind, "error");
      assert.equal(f.feedback().message, "Add rejected");
      assert.equal(f.events.length, 0);
      if (f.fields) {
        assert.match(f.fields.torrent, /t=123/);
        assert.equal(f.button.disabled, false);
        assert.equal(f.helpers.some(item => item.entity === f.card.config.torrent_entity && item.value === ""), false);
      }
    });
    test(kind + " acknowledges a successful add: " + wrapper, async () => {
      const accepted = {ok: true, title: "Accepted title"};
      const f = fixture(kind, wrapper === "direct" ? accepted : {[wrapper]: accepted});
      await f.run();
      assert.equal(f.feedback().kind, "ok");
      assert.match(f.feedback().message, /Accepted title/);
      assert.deepEqual(f.events, ["transmission-refresh"]);
      if (f.fields) assert.equal(f.fields.torrent, "");
    });
  }
  for (const response of [undefined, {}, {response: {}}, {response: null}, {response: {ok: "true"}}]) {
    test(kind + " requires an explicit successful acknowledgement: " + JSON.stringify(response), async () => {
      const f = fixture(kind, response);
      await f.run();
      assert.equal(f.feedback().kind, "error");
      assert.equal(f.events.length, 0);
      if (f.fields) assert.match(f.fields.torrent, /t=123/);
    });
  }
}
test("ordinary magnet uses the script command without claiming an add acknowledgement", async () => {
  const f = fixture("transmission-add-card", undefined);
  f.fields.torrent = "magnet:?xt=urn:btih:example";
  await f.run();
  assert.equal(f.calls[0][0], "script");
  assert.equal(f.calls[0][1], "transmission_add_torrent");
  assert.match(f.feedback().message, /Запрос отправлен/);
  assert.equal(f.fields.torrent, "");
});
