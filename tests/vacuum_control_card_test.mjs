import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const source = await readFile(
  new URL("../www/vacuum-control/vacuum-control-model.js", import.meta.url), "utf8",
);
const model = await import("data:text/javascript;base64," + Buffer.from(source).toString("base64"));
const robot = {
  entity_id: "vacuum.fixture", name: "Test fixture", map_id: "fixture:geometry_a",
  rooms: [{ id: 1, name: "Кухня" }, { id: 2, name: "Коридор" }],
  modes: ["vacuum_only", "vacuum_and_mop"],
};

test("room clicks become distinct jobs in selection order", () => {
  const tasks = model.tasksFromSelection(robot, "vacuum_and_mop", "segments", [2, "1"]);
  assert.deepEqual(tasks.map((task) => task.segments), [[2], [1]]);
  assert.ok(tasks.every((task) => task.cleaning_mode === "vacuum_and_mop"));
  assert.ok(tasks.every((task) => task.expected_map_id === robot.map_id));
});

test("each drawn rectangle gets its own schema-correct queued job", () => {
  const tasks = model.tasksFromSelection(robot, "vacuum_only", "zone",
    [[300, 400, 100, 200], [500, 600, 700, 800]]);
  assert.deepEqual(tasks.map((task) => task.zone),
    [[[100, 200, 300, 400]], [[500, 600, 700, 800]]]);
});

test("only the two requested cleaning modes are accepted", () => {
  assert.deepEqual(Object.keys(model.MODES), ["vacuum_only", "vacuum_and_mop"]);
  assert.throws(() => model.baseTask(robot, "mopping", "all"));
  assert.throws(() => model.baseTask(robot, "mopping_after_sweeping", "all"));
});

test("a missing map and unknown room invalidate the complete selection", () => {
  assert.throws(() => model.tasksFromSelection({ ...robot, map_id: null },
    "vacuum_only", "zone", [[0, 0, 100, 100]]));
  assert.throws(() => model.tasksFromSelection(robot, "vacuum_only", "segments", [1, 99]));
});

test("stale geometry and removed rooms prevent reuse of a draft", () => {
  const [task] = model.tasksFromSelection(robot, "vacuum_only", "segments", [1]);
  assert.equal(model.taskIsFresh(task, [robot]), true);
  assert.equal(model.taskIsFresh(task, [{ ...robot, map_id: "fixture:geometry_b" }]), false);
  assert.equal(model.taskIsFresh(task, [{ ...robot, rooms: [] }]), false);
});

test("map room labels require real matching geometry, including zero bounds", () => {
  const selections = model.roomSelections(robot, {
    rooms: {
      1: { x0: 0, y0: 0, x1: 1000, y1: 2000 },
      99: { x0: 0, y0: 0, x1: 10, y1: 10 },
    },
  });
  assert.equal(selections.length, 1);
  assert.equal(selections[0].id, 1);
  assert.equal(selections[0].label.text, "Кухня");
  assert.equal(model.roomSelections(robot, {}).length, 0);
});

test("map selections are collected without calling any HA service", async () => {
  const received = [];
  const adapter = model.selectionOnlyHass({
    callService() { assert.fail("Physical service escaped the map adapter"); },
  }, (data) => received.push(data));
  const data = { dry_run: true, target_type: "segments", segments: [2, 1] };
  await adapter.callService("vacuum_voice", "clean", data);
  assert.deepEqual(received, [data]);
  await assert.rejects(adapter.callService("dreame_vacuum", "vacuum_clean_segment", data));
  await assert.rejects(adapter.callService("vacuum_voice", "clean", { ...data, dry_run: false }));
  await assert.rejects(adapter.callService("vacuum", "start", {}));
});

test("direct websocket and REST mutations from the map are rejected", async () => {
  const reads = [];
  const adapter = model.selectionOnlyHass({
    callWS(message) { reads.push(message); return Promise.resolve({}); },
    callApi(method, path) { reads.push([method, path]); return Promise.resolve({}); },
  }, () => {});
  await assert.rejects(adapter.callWS({ type: "call_service", domain: "vacuum", service: "start" }));
  await assert.rejects(adapter.callApi("POST", "services/vacuum/start"));
  await adapter.callWS({ type: "camera/get_prefs", entity_id: "camera.fixture" });
  await adapter.callApi("GET", "camera_proxy/camera.fixture");
  assert.equal(reads.length, 2);
});

test("queue limits and invalid coordinates fail before adding any step", () => {
  assert.equal(model.MAX_TASKS, 10);
  assert.throws(() => model.tasksFromSelection(robot, "vacuum_only", "segments",
    Array(11).fill(1)));
  for (const zone of [[0, 0, 0, 1], [0, 0, Infinity, 1], ["0", 0, 10, 10]]) {
    assert.throws(() => model.normalizeZone(zone));
  }
});

async function loadCardClass() {
  const modelUrl = "data:text/javascript;base64," + Buffer.from(source).toString("base64");
  const cardSource = (await readFile(
    new URL("../www/vacuum-control/vacuum-control-card.js", import.meta.url), "utf8",
  )).replace(
    /from "\.\/vacuum-control-model\.js(?:\?[^"]*)?"/,
    "from " + JSON.stringify(modelUrl),
  );
  const globals = ["HTMLElement", "customElements", "window"];
  const previous = globals.map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)]);
  Object.assign(globalThis, {
    HTMLElement: class {},
    customElements: { get() {}, define() {} },
    window: { customCards: [] },
  });
  try {
    const module = await import("data:text/javascript;base64," + Buffer.from(cardSource).toString("base64"));
    return module.VacuumControlCard;
  } finally {
    for (const [key, descriptor] of previous) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globalThis[key];
    }
  }
}

test("map selection failures are visible and leave the draft and backend untouched", async () => {
  const Card = await loadCardClass();
  for (const scenario of [
    { expectedMap: robot.map_id, expectedMessage: /не больше 10 шагов/ },
    { expectedMap: "fixture:old_map", expectedMessage: /Выбор устарел/ },
  ]) {
    let backendCalls = 0;
    const card = Object.create(Card.prototype);
    card._hass = { callService() { backendCalls += 1; } };
    card._robots = [robot];
    card._selected = robot.entity_id;
    card._mode = "vacuum_only";
    card._busy = false;
    card._draft = Array.from({ length: 9 }, () => ({
      task: model.baseTask(robot, "vacuum_only", "all"),
    }));
    const originalDraft = structuredClone(card._draft);
    card._els = { message: { textContent: "", dataset: {}, hidden: true } };

    await assert.rejects(card._mapHass().callService("vacuum_voice", "clean", {
      dry_run: true, robot_entity_id: robot.entity_id,
      expected_map_id: scenario.expectedMap, cleaning_mode: "vacuum_only",
      target_type: "segments", segments: [2, 1],
    }), scenario.expectedMessage);

    assert.match(card._els.message.textContent, scenario.expectedMessage);
    assert.equal(card._els.message.dataset.error, "true");
    assert.equal(card._els.message.hidden, false);
    assert.deepEqual(card._draft, originalDraft);
    assert.equal(backendCalls, 0);
  }
});


test("a robot without mop pads accepts dry plans and rejects wet plans", () => {
  const dryOnly = { ...robot, modes: ["vacuum_only"] };
  assert.equal(model.baseTask(dryOnly, "vacuum_only", "all").cleaning_mode, "vacuum_only");
  assert.throws(() => model.baseTask(dryOnly, "vacuum_and_mop", "all"), /недоступен/);
  assert.throws(() => model.baseTask({ ...robot, modes: [] }, "vacuum_only", "all"));
  assert.throws(() => model.baseTask({ ...robot, modes: undefined }, "vacuum_only", "all"));
});

test("removing mop capability invalidates wet draft steps but preserves dry steps", () => {
  const wet = model.baseTask(robot, "vacuum_and_mop", "all");
  const dry = model.baseTask(robot, "vacuum_only", "all");
  const available = [{ ...robot, modes: ["vacuum_only"] }];
  assert.equal(model.taskIsFresh(wet, available), false);
  assert.equal(model.taskIsFresh(dry, available), true);
});

test("unavailable wet mode stays visible and disabled while dry selection remains usable", async () => {
  const Card = await loadCardClass();
  const card = Object.create(Card.prototype);
  const control = () => ({ disabled: false, hidden: false, attributes: {},
    setAttribute(key, value) { this.attributes[key] = value; } });
  card._els = Object.fromEntries([
    "dry", "wet", "preview", "start", "clear", "cancel", "robot", "mode-note",
  ].map((id) => [id, control()]));
  const choice = control();
  card.shadowRoot = { querySelectorAll(selector) {
    return selector.includes(".choices") ? [choice] : [];
  } };
  card._hass = { services: { vacuum_voice: { start_queue: {} } } };
  card._robots = [{ ...robot, modes: ["vacuum_only"] }];
  card._selected = robot.entity_id;
  card._mode = "vacuum_only";
  card._draft = [];
  card._busy = false;
  card._updateButtons();
  assert.equal(card._els.dry.disabled, false);
  assert.equal(card._els.wet.disabled, true);
  assert.equal(card._els.wet.hidden, false);
  assert.equal(choice.disabled, false);
  card._updateModes();
  assert.match(card._els["mode-note"].textContent, /Влажная уборка/);
  card._setMode("vacuum_and_mop");
  assert.equal(card._mode, "vacuum_only");
  card._mode = "vacuum_and_mop";
  card._updateModes();
  assert.equal(card._mode, "vacuum_only");
  assert.equal(card._els.dry.attributes["aria-pressed"], "true");
  card._robots = [robot];
  card._updateModes();
  card._updateButtons();
  assert.equal(card._els.wet.disabled, false);
  assert.equal(card._els["mode-note"].hidden, true);
});


test("an idle connected catalog shows an empty queue without a cancellation action", async () => {
  const Card = await loadCardClass();
  const card = Object.create(Card.prototype);
  card._robots = [robot];
  card._sensor = { attributes: { queue: [], queue_status: "idle", queue_message: "Очередь пуста." } };
  card._els = {
    "active-section": { hidden: true }, "queue-state": { textContent: "" },
    active: { replaceChildren() {} }, cancel: { hidden: false }, "cancel-note": { hidden: false },
  };
  card._updateActiveQueue();
  assert.equal(card._els["active-section"].hidden, false);
  assert.equal(card._els["queue-state"].textContent, "Очередь пуста.");
  assert.equal(card._els.cancel.hidden, true);
  assert.equal(card._els["cancel-note"].hidden, true);
});


function previewCard(Card) {
  const card = Object.create(Card.prototype);
  const control = () => ({ disabled: false, hidden: false, attributes: {}, dataset: {},
    setAttribute(key, value) { this.attributes[key] = value; } });
  card._els = Object.fromEntries([
    "dry", "wet", "preview", "start", "clear", "cancel", "robot", "mode-note", "draft-note", "message",
  ].map((id) => [id, control()]));
  card._els.draft = { replaceChildren() {} };
  card._draftRow = () => ({}); // The DOM-only row renderer is outside this controller check.
  card.shadowRoot = { querySelectorAll() { return []; } };
  card._hass = { services: { vacuum_voice: { start_queue: {} } } };
  card._robots = [robot];
  card._selected = robot.entity_id;
  card._mode = "vacuum_and_mop";
  card._draft = [{ task: model.baseTask(robot, "vacuum_and_mop", "all") }];
  card._busy = false;
  return card;
}

test("restoring wet capability cannot revive an earlier preview approval", async () => {
  const card = previewCard(await loadCardClass());
  card._call = async () => ({ ok: true, message: "План проверен." });
  await card._submit(true);
  assert.equal(card._els.start.disabled, false);
  card._robots = [{ ...robot, modes: ["vacuum_only"] }];
  card._updateDraft(); card._updateButtons();
  assert.equal(card._els.start.disabled, true);
  card._robots = [robot];
  card._updateDraft(); card._updateButtons();
  assert.equal(card._els.start.disabled, true);
  assert.equal(card._validated, undefined);
});

test("a preview response crossing capability removal and restoration cannot approve the draft", async () => {
  const card = previewCard(await loadCardClass());
  let finish;
  card._call = () => new Promise((resolve) => { finish = resolve; });
  const pending = card._submit(true);
  card._robots = [{ ...robot, modes: ["vacuum_only"] }];
  card._updateDraft(); card._updateButtons();
  card._robots = [robot];
  card._updateDraft(); card._updateButtons();
  finish({ ok: true, message: "План проверен." });
  await pending;
  assert.equal(card._els.start.disabled, true);
  assert.equal(card._validated, undefined);
  assert.match(card._els.message.textContent, /заново/);
});

test("a brief empty capability update preserves the preferred mode through reconnect", async () => {
  const card = previewCard(await loadCardClass());
  card._robots = [{ ...robot, modes: [] }];
  card._updateModes(); card._updateButtons();
  assert.equal(card._mode, "vacuum_and_mop");
  assert.equal(card._els.dry.disabled, true);
  assert.equal(card._els.wet.disabled, true);
  card._robots = [robot];
  card._updateModes(); card._updateButtons();
  assert.equal(card._mode, "vacuum_and_mop");
  assert.equal(card._els.wet.disabled, false);
});


function coldMapCard(Card) {
  const card = Object.create(Card.prototype);
  card.isConnected = true;
  card._robots = [{ ...robot, ready: true, map_entity_id: "camera.fixture_map" }];
  card._selected = robot.entity_id;
  card._mode = "vacuum_only";
  card._actionId = "cold-camera-test";
  card._serviceCalls = [];
  card._hass = {
    states: { "camera.fixture_map": { state: "ready", attributes: {
      entity_picture: "/api/camera_proxy/camera.fixture_map?token=fixture",
      calibration_points: null,
      rooms: {},
    } } },
    hassUrl(path) { return "https://ha.invalid" + path; },
    callService(...args) { card._serviceCalls.push(args); return Promise.resolve(); },
  };
  card._els = {
    map: { replaceChildren() {}, append() {} },
    "map-add": { hidden: false }, "map-note": { textContent: "" },
  };
  // Rendering the upstream card's shadow DOM is separate from the bootstrap boundary.
  card._finishMap = () => {};
  return card;
}

function installMapGlobals(fetchImage) {
  const globals = ["fetch", "document", "customElements", "setTimeout", "clearTimeout"];
  const originals = globals.map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)]);
  const originalNow = Date.now;
  let now = 10000;
  let timerId = 0;
  const timers = new Map();
  Date.now = () => now;
  Object.assign(globalThis, {
    fetch: fetchImage,
    setTimeout(callback, delay = 0) {
      const id = ++timerId;
      timers.set(id, { callback, at: now + delay });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
    customElements: { get() { return true; } },
    document: { createElement(tag) {
      assert.equal(tag, "xiaomi-vacuum-map-card");
      return { style: {}, setConfig(value) { this.config = value; } };
    } },
  });
  return {
    tick(milliseconds) {
      now += milliseconds;
      for (;;) {
        const next = [...timers].filter(([, timer]) => timer.at <= now)
          .sort((left, right) => left[1].at - right[1].at)[0];
        if (!next) return;
        timers.delete(next[0]);
        next[1].callback();
      }
    },
    restore() {
      Date.now = originalNow;
      for (const [key, descriptor] of originals) {
        if (descriptor) Object.defineProperty(globalThis, key, descriptor);
        else delete globalThis[key];
      }
    },
  };
}

const settleImageRead = () => new Promise((resolve) => setImmediate(resolve));
const cameraCalibration = [
  { vacuum: { x: 0, y: 0 }, map: { x: 10, y: 10 } },
  { vacuum: { x: 100, y: 0 }, map: { x: 20, y: 10 } },
  { vacuum: { x: 0, y: 100 }, map: { x: 10, y: 20 } },
];

function disposeMapCard(card, environment) {
  card.isConnected = false;
  card.disconnectedCallback?.();
  environment.restore();
  assert.deepEqual(card._serviceCalls, []);
}

test("a cold camera is fetched once before real calibration permits mounting", async () => {
  const card = coldMapCard(await loadCardClass());
  const requests = [];
  let finish;
  const environment = installMapGlobals((url, options) => {
    requests.push({ url, options });
    return new Promise((resolve) => { finish = resolve; });
  });
  try {
    card._updateMap();
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url,
      "https://ha.invalid/api/camera_proxy/camera.fixture_map?token=fixture");
    assert.equal(requests[0].options.cache, "no-store");
    assert.ok(requests[0].options.signal instanceof AbortSignal);
    assert.equal(card._mapCard, undefined);
    assert.equal(card._els["map-add"].hidden, true);
    for (let index = 0; index < 40; index += 1) card._updateMap();
    assert.equal(requests.length, 1);
    finish({ ok: true, blob: async () => new Blob(["PNG"]) });
    await settleImageRead();
    assert.equal(card._hass.states["camera.fixture_map"].attributes.calibration_points, null);
    card._hass.states["camera.fixture_map"].attributes.calibration_points = cameraCalibration;
    card._updateMap();
    assert.ok(card._mapCard);
    assert.equal(card._mapCard.config.map_source.camera, "camera.fixture_map");
    environment.tick(120000);
    await settleImageRead();
    assert.equal(requests.length, 1);
    // A later HA restart can remove calibration without changing the camera ID.
    card._hass.states["camera.fixture_map"].attributes.calibration_points = null;
    card._updateMap();
    assert.equal(requests.length, 2);
    finish({ ok: true, blob: async () => new Blob(["PNG"]) });
    await settleImageRead();
  } finally { disposeMapCard(card, environment); }
});

test("cold camera retries and recovers on its own clock without a fetch storm", async () => {
  const card = coldMapCard(await loadCardClass());
  const requests = [];
  let recovered = false;
  const environment = installMapGlobals((url) => {
    requests.push(url);
    return recovered
      ? Promise.resolve({ ok: true, blob: async () => new Blob(["PNG"]) })
      : Promise.reject(new Error("Camera temporarily unavailable"));
  });
  try {
    card._updateMap();
    await settleImageRead();
    for (let index = 0; index < 40; index += 1) card._updateMap();
    assert.equal(requests.length, 1);
    environment.tick(4999);
    await settleImageRead();
    assert.equal(requests.length, 1);
    environment.tick(1);
    await settleImageRead();
    assert.equal(requests.length, 2);
    for (let index = 0; index < 40; index += 1) card._updateMap();
    environment.tick(59999);
    await settleImageRead();
    assert.equal(requests.length, 2);
    recovered = true;
    environment.tick(1);
    await settleImageRead();
    assert.equal(requests.length, 3);
    assert.ok(requests.every((url) =>
      url === "https://ha.invalid/api/camera_proxy/camera.fixture_map?token=fixture"));
    assert.equal(card._mapCard, undefined);
    assert.equal(card._els["map-add"].hidden, true);
  } finally { disposeMapCard(card, environment); }
});

test("a busy robot can load its trusted map without becoming ready for cleaning", async () => {
  const card = coldMapCard(await loadCardClass());
  card._robots[0] = { ...card._robots[0], ready: false };
  const requests = [];
  const environment = installMapGlobals((url) => {
    requests.push(url);
    return Promise.resolve({ ok: true, blob: async () => new Blob(["PNG"]) });
  });
  try {
    card._updateMap();
    await settleImageRead();
    assert.equal(requests.length, 1);
    assert.equal(card._robots[0].ready, false);
    card._robots[0] = { ...card._robots[0], map_id: null };
    card._updateMap();
    environment.tick(120000);
    await settleImageRead();
    assert.equal(requests.length, 1);
  } finally { disposeMapCard(card, environment); }
});

test("camera timeout works without AbortSignal.timeout and disconnect cancels retries", async () => {
  const card = coldMapCard(await loadCardClass());
  const requests = [];
  const descriptor = Object.getOwnPropertyDescriptor(AbortSignal, "timeout");
  Object.defineProperty(AbortSignal, "timeout", { configurable: true, value: undefined });
  const environment = installMapGlobals((_url, options) => {
    requests.push(options.signal);
    return new Promise((_resolve, reject) => {
      options.signal.addEventListener("abort", () => reject(new Error("aborted")));
    });
  });
  try {
    assert.doesNotThrow(() => card._updateMap());
    assert.equal(requests.length, 1);
    environment.tick(10000);
    await settleImageRead();
    assert.equal(requests[0].aborted, true);
    environment.tick(0);
    await settleImageRead();
    assert.equal(requests.length, 2);
    assert.equal(requests[1].aborted, false);
    card.isConnected = false;
    card.disconnectedCallback();
    await settleImageRead();
    assert.equal(requests[1].aborted, true);
    environment.tick(120000);
    await settleImageRead();
    assert.equal(requests.length, 2);
  } finally {
    Object.defineProperty(AbortSignal, "timeout", descriptor);
    disposeMapCard(card, environment);
  }
});

test("camera changes and real calibration cancel stale image reads and timers", async () => {
  const card = coldMapCard(await loadCardClass());
  const requests = [];
  const environment = installMapGlobals((url, options) => {
    requests.push({ url, signal: options.signal });
    return new Promise((_resolve, reject) => {
      options.signal.addEventListener("abort", () => reject(new Error("aborted")));
    });
  });
  try {
    card._updateMap();
    card._robots[0] = { ...card._robots[0], map_entity_id: "camera.second_map" };
    card._hass.states["camera.second_map"] = { state: "ready", attributes: {
      entity_picture: "/api/camera_proxy/camera.second_map?token=fixture",
      calibration_points: null, rooms: {},
    } };
    card._updateMap();
    await settleImageRead();
    assert.equal(requests.length, 2);
    assert.equal(requests[0].signal.aborted, true);
    assert.equal(requests[1].signal.aborted, false);
    card._hass.states["camera.second_map"].attributes.calibration_points = cameraCalibration;
    card._updateMap();
    await settleImageRead();
    assert.equal(requests[1].signal.aborted, true);
    environment.tick(120000);
    await settleImageRead();
    assert.equal(requests.length, 2);
    assert.equal(card._mapCard.config.map_source.camera, "camera.second_map");
  } finally { disposeMapCard(card, environment); }
});
