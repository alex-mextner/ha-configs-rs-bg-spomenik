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
