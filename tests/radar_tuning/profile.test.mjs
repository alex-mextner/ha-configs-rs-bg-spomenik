import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { setImmediate } from 'node:timers/promises';
import test from 'node:test';
import {
  ProfileApplyError, applyProfile, exportProfile, planProfile, queryRadar, readProfile, validateBindings,
} from '../../www/radar-tuning/profile.mjs';
import { createFixture, deferred } from './fixtures.mjs';

function stoppedAfter(sent, status = 'stopped') {
  return (error) => {
    assert.ok(error instanceof ProfileApplyError);
    assert.equal(error.report.sent, sent);
    assert.equal(error.report.status, status);
    assert.equal(error.report.hardwareConfirmed, false);
    return true;
  };
}

test('Lovelace resource, profile import, and stylesheet share one cache version', () => {
  const root = new URL('../../', import.meta.url);
  const card = readFileSync(new URL('www/radar-tuning/radar-tuning-card.js', root), 'utf8');
  const config = readFileSync(new URL('configuration.yaml', root), 'utf8');
  const version = card.match(/const VERSION = "([^"]+)"/)?.[1];
  assert.match(version, /^\d{8}-\d+$/);
  assert.equal(card.match(/profile\.mjs\?v=([^"]+)/)?.[1], version);
  assert.equal(config.match(/radar-tuning-card\.js\?v=([^\s'"]+)/)?.[1], version);
  assert.ok(card.includes('radar-tuning-card.css?v=${VERSION}'));
});

test('explicit bindings preserve all nine gates and reject omitted or duplicated targets', () => {
  const { bindings } = createFixture();
  assert.deepEqual(validateBindings(bindings), bindings);
  for (const key of ['moving_thresholds', 'still_thresholds', 'moving_energies', 'still_energies']) {
    assert.throws(() => validateBindings({ ...bindings, [key]: bindings[key].slice(0, 8) }));
    assert.throws(() => validateBindings({ ...bindings, [key]: Array(9) }));
  }
  assert.throws(() => validateBindings({ ...bindings, timeout: bindings.max_moving_gate }));
  assert.throws(() => validateBindings({ ...bindings, timeout: 'light.unrelated_bulb' }));
});

test('reading a complete profile exports native calibration values only', () => {
  const f = createFixture();
  f.set('timeout', 5, { device_address: 'not-an-export-field', secret: 'fixture-only-secret' });
  assert.deepEqual(readProfile(f.hass, f.bindings), {
    timeout: 5, max_moving_gate: 8, max_still_gate: 8,
    distance_resolution: '0.75m', engineering_mode: false,
    moving_thresholds: [50, 50, 40, 30, 20, 15, 15, 15, 15],
    still_thresholds: [0, 0, 40, 40, 30, 30, 20, 20, 20],
  });
});

test('report health, rather than old deduplicated numeric timestamps, gates native values', () => {
  const f = createFixture();
  assert.equal(readProfile(f.hass, f.bindings).timeout, 5);
  for (const state of ['off', 'unknown', 'unavailable']) {
    f.set('health', state);
    assert.throws(() => readProfile(f.hass, f.bindings));
  }
  delete f.hass.states[f.bindings.health];
  assert.throws(() => readProfile(f.hass, f.bindings));
});

test('an invalid final threshold prevents every earlier write in a profile', async () => {
  const f = createFixture();
  const thresholds = [...f.values.moving_thresholds];
  thresholds[8] = 101;
  await assert.rejects(applyProfile(f.options({ timeout: 6, moving_thresholds: thresholds })));
  assert.deepEqual(f.calls, []);
});

test('an unavailable coupled threshold prevents a scalar profile before its first write', async () => {
  const f = createFixture();
  f.set(f.bindings.still_thresholds[8], 'unavailable');
  await assert.rejects(applyProfile(f.options({ timeout: 6 })));
  assert.deepEqual(f.calls, []);
});

test('profile validation respects native bounds, steps, types, and select options', () => {
  const f = createFixture();
  for (const timeout of [-1, 65536, 5.5, NaN, Infinity, '6']) {
    assert.throws(() => planProfile(f.hass, f.bindings, { timeout }));
  }
  f.set('timeout', 4, { step: 2 });
  assert.throws(() => planProfile(f.hass, f.bindings, { timeout: 5 }));
  assert.equal(planProfile(f.hass, f.bindings, { timeout: 6 }).operations.length, 1);
  assert.throws(() => planProfile(f.hass, f.bindings, { distance_resolution: '0.3m' }));
  assert.throws(() => planProfile(f.hass, f.bindings, { engineering_mode: 'false' }));
  assert.throws(() => planProfile(f.hass, f.bindings, { api_token: 'never-apply' }));
  for (const values of [[], [1, 2], Array(10).fill(30), Array(9)]) {
    assert.throws(() => planProfile(f.hass, f.bindings, { moving_thresholds: values }));
  }
});

test('a pre-existing invalid native partner fails the entire preflight', async () => {
  const f = createFixture();
  f.set('max_still_gate', 99);
  await assert.rejects(applyProfile(f.options({ max_moving_gate: 7 })));
  assert.equal(f.calls.length, 0);
});

test('planning skips unchanged settings and pairs threshold writes in gate order', () => {
  const f = createFixture();
  const moving = [...f.values.moving_thresholds];
  const still = [...f.values.still_thresholds];
  moving[0] = 51;
  still[0] = 1;
  moving[8] = 16;
  const plan = planProfile(f.hass, f.bindings, {
    engineering_mode: true, moving_thresholds: moving, still_thresholds: still,
    timeout: 6, max_still_gate: 7, max_moving_gate: 7, distance_resolution: '0.2m',
  });
  assert.deepEqual(plan.operations.map((operation) => operation.entityId), [
    f.bindings.distance_resolution, f.bindings.max_moving_gate, f.bindings.max_still_gate,
    f.bindings.timeout, f.bindings.moving_thresholds[0], f.bindings.still_thresholds[0],
    f.bindings.moving_thresholds[8], f.bindings.engineering_mode,
  ]);
  assert.equal(plan.baseline.timeout, 5);
  assert.equal(plan.desired.timeout, 6);
  assert.equal(plan.desired.moving_thresholds.length, 9);
});

test('an unchanged profile performs neither writes nor an unnecessary query', async () => {
  const f = createFixture();
  const result = await applyProfile(f.options({ timeout: 5 }));
  assert.equal(result.status, 'unchanged');
  assert.equal(result.sent, 0);
  assert.equal(result.querySent, false);
  assert.deepEqual(f.calls, []);
});

test('writes settle serially and end with the existing native query button', async () => {
  const f = createFixture();
  const moving = [...f.values.moving_thresholds];
  const still = [...f.values.still_thresholds];
  moving[0] = 51;
  still[0] = 1;
  const result = await applyProfile(f.options({
    distance_resolution: '0.2m', timeout: 6,
    moving_thresholds: moving, still_thresholds: still, engineering_mode: true,
  }));
  assert.deepEqual(f.calls.map(({ domain, service, data }) => [domain, service, data]), [
    ['select', 'select_option', { entity_id: f.bindings.distance_resolution, option: '0.2m' }],
    ['number', 'set_value', { entity_id: f.bindings.timeout, value: 6 }],
    ['number', 'set_value', { entity_id: f.bindings.moving_thresholds[0], value: 51 }],
    ['number', 'set_value', { entity_id: f.bindings.still_thresholds[0], value: 1 }],
    ['switch', 'turn_on', { entity_id: f.bindings.engineering_mode }],
    ['button', 'press', { entity_id: f.bindings.query }],
  ]);
  for (const [index, minimumDelay] of [2000, 2000, 500, 500, 500].entries()) {
    assert.ok(f.calls[index + 1].at - f.calls[index].at >= minimumDelay);
  }
  assert.ok(f.elapsed - f.calls.at(-1).at >= 500);
  assert.equal(f.peakActive, 1);
  assert.equal(result.sent, 5);
  assert.equal(result.total, 5);
  assert.equal(result.querySent, true);
});

test('the next native command waits for an earlier service promise to finish', async () => {
  const first = deferred();
  const f = createFixture({ onCall: (_call, fixture) => fixture.calls.length === 1 ? first.promise : undefined });
  const running = applyProfile(f.options({ timeout: 6, max_moving_gate: 7 }));
  await setImmediate();
  assert.equal(f.calls.length, 1);
  first.resolve();
  const result = await running;
  assert.equal(result.sent, 2);
  assert.equal(f.peakActive, 1);
});

test('an external change to an unsent threshold partner stops the batch', async () => {
  const f = createFixture({ onWait: ({ index, fixture }) => {
    if (index === 1) fixture.set(fixture.bindings.still_thresholds[0], 9);
  } });
  const moving = [...f.values.moving_thresholds];
  const still = [...f.values.still_thresholds];
  moving[0] = 51;
  still[0] = 1;
  await assert.rejects(applyProfile(f.options({ moving_thresholds: moving, still_thresholds: still })), stoppedAfter(1));
  assert.equal(f.calls.length, 1);
  assert.equal(f.hass.states[f.bindings.still_thresholds[0]].state, '9.0');
});

test('an external timeout change is preserved while a maximum-gate batch stops', async () => {
  const f = createFixture({ onWait: ({ index, fixture }) => {
    if (index === 1) fixture.set('timeout', 12);
  } });
  await assert.rejects(applyProfile(f.options({ max_moving_gate: 7, timeout: 6 })), stoppedAfter(1));
  assert.equal(f.calls.length, 1);
  assert.equal(f.hass.states[f.bindings.timeout].state, '12.0');
});

test('a rejected second service reports the committed prefix and sends no later query', async () => {
  const f = createFixture({ onCall: (_call, fixture) => {
    if (fixture.calls.length === 2) throw new Error('native service rejected');
  } });
  await assert.rejects(applyProfile(f.options({ max_moving_gate: 7, timeout: 6 })), stoppedAfter(1));
  assert.equal(f.calls.length, 2);
  assert.equal(f.hass.states[f.bindings.max_moving_gate].state, '7.0');
  assert.equal(f.hass.states[f.bindings.timeout].state, '5.0');
});

test('cancellation during settling prevents every remaining write', async () => {
  const controller = new AbortController();
  const f = createFixture({ onWait: () => controller.abort() });
  await assert.rejects(applyProfile(f.options({ timeout: 6, engineering_mode: true }, { signal: controller.signal })), stoppedAfter(1, 'cancelled'));
  assert.equal(f.calls.length, 1);
  assert.equal(f.hass.states[f.bindings.engineering_mode].state, 'off');
});

test('an already-cancelled operation does not contact HA', async () => {
  const controller = new AbortController();
  controller.abort();
  const f = createFixture();
  await assert.rejects(applyProfile(f.options({ timeout: 6 }, { signal: controller.signal })));
  assert.deepEqual(f.calls, []);
});

test('a lost HA connection stops after the accepted prefix', async () => {
  const f = createFixture({ onWait: ({ fixture }) => { fixture.hass.connection.connected = false; } });
  await assert.rejects(applyProfile(f.options({ timeout: 6, engineering_mode: true })), stoppedAfter(1));
  assert.equal(f.calls.length, 1);
});

test('a temporary unhealthy report pauses commands until health returns', async () => {
  const f = createFixture({ onWait: ({ index, fixture }) => {
    if (index === 1) fixture.set('health', false);
    if (index === 2) fixture.set('health', true);
  } });
  const result = await applyProfile(f.options({ timeout: 6, engineering_mode: true }));
  assert.equal(result.sent, 2);
  assert.ok(f.calls[1].at > 2000);
});

test('persistent loss of report health never advances to another parameter', async () => {
  const f = createFixture({ onWait: ({ fixture }) => fixture.set('health', false) });
  await assert.rejects(applyProfile(f.options({ timeout: 6, engineering_mode: true })), stoppedAfter(1));
  assert.equal(f.calls.length, 1);
});

test('service acceptance without a matching displayed value is a partial failure', async () => {
  const f = createFixture({ echo: false });
  await assert.rejects(applyProfile(f.options({ timeout: 6, engineering_mode: true })), stoppedAfter(1));
  assert.equal(f.calls.length, 1);
});

test('matching optimistic echoes are reported without claiming hardware confirmation', async () => {
  const f = createFixture();
  const result = await applyProfile(f.options({ timeout: 6 }));
  assert.equal(result.status, 'matched');
  assert.equal(result.displayedValuesMatch, true);
  assert.equal(result.hardwareConfirmed, false);
  assert.equal(result.querySent, true);
  // The fixture emits no separate UART acknowledgement, including after query.
  assert.equal(f.calls.length, 2);
});

test('a delayed query response cannot hide behind an earlier optimistic match', async () => {
  let changed = false;
  const f = createFixture({ onWait: ({ fixture }) => {
    const query = fixture.calls.find((call) => call.domain === 'button');
    if (query && fixture.elapsed - query.at >= 750 && !changed) {
      changed = true;
      fixture.set('timeout', 5);
    }
  } });
  await assert.rejects(applyProfile(f.options({ timeout: 6 })), (error) => {
    stoppedAfter(1)(error);
    assert.match(error.message, /After parameter query/);
    assert.equal(error.report.displayedValuesMatch, false);
    return true;
  });
  assert.equal(changed, true);
  assert.equal(f.calls.length, 2);
});

test('own restart restores engineering mode if its reset arrives after the initial restore or query', async () => {
  for (const phase of ['restore', 'query']) {
    let reset = false;
    const f = createFixture({ prefix: `late_restart_${phase}`, onWait: ({ fixture }) => {
      const command = fixture.calls.at(-1);
      const domain = phase === 'restore' ? 'switch' : 'button';
      const delay = phase === 'restore' ? 500 : 750;
      if (!reset && command?.domain === domain && fixture.elapsed - command.at >= delay) {
        reset = true;
        fixture.set('engineering_mode', false);
      }
    } });
    f.set('engineering_mode', true);
    const result = await applyProfile(f.options({ timeout: 6 }));
    assert.equal(reset, true);
    assert.equal(result.status, 'matched');
    assert.equal(result.sent, 3);
    assert.equal(result.total, 3);
    assert.equal(result.hardwareConfirmed, false);
    assert.deepEqual(f.calls.map((call) => call.domain), ['number', 'switch', 'button', 'switch', 'button']);
    assert.equal(f.hass.states[f.bindings.engineering_mode].state, 'on');
    assert.ok(f.elapsed - f.calls.at(-1).at >= 2500);
  }
});

test('a repeated late engineering disagreement stops after one bounded restoration', async () => {
  const f = createFixture({ onWait: ({ fixture }) => {
    const command = fixture.calls.at(-1);
    if (command?.domain === 'button' && fixture.elapsed - command.at >= 750) fixture.set('engineering_mode', false);
  } });
  f.set('engineering_mode', true);
  await assert.rejects(applyProfile(f.options({ timeout: 6 })), (error) => {
    stoppedAfter(3)(error);
    assert.match(error.message, /After parameter query/);
    assert.equal(error.report.displayedValuesMatch, false);
    return true;
  });
  assert.equal(f.calls.filter((call) => call.domain === 'switch').length, 2);
  assert.equal(f.calls.filter((call) => call.domain === 'button').length, 2);
});

test('a timed-out service keeps its radar lock through actual completion and settling', async () => {
  const service = deferred();
  const settling = deferred();
  const f = createFixture({
    onCall: (_call, fixture) => fixture.calls.length === 1 ? service.promise : undefined,
    onWait: ({ index }) => index === 1 ? settling.promise : undefined,
  });
  try {
    await assert.rejects(applyProfile(f.options({ timeout: 6 }, { serviceTimeoutMs: 20 })), (error) => {
      stoppedAfter(0)(error);
      assert.match(error.message, /timed out/);
      assert.equal(error.report.attempted, 1);
      assert.equal(error.report.accepted, 0);
      assert.equal(error.report.uncertain, 1);
      return true;
    });
    await assert.rejects(queryRadar({ getHass: f.getHass, bindings: f.bindings, wait: f.wait }));
    service.resolve();
    await setImmediate();
    await assert.rejects(queryRadar({ getHass: f.getHass, bindings: f.bindings, wait: f.wait }));
    assert.equal(f.calls.length, 1);
  } finally {
    service.resolve();
    settling.resolve();
  }
  await setImmediate();
  const after = await queryRadar({ getHass: f.getHass, bindings: f.bindings, wait: f.wait });
  assert.equal(after.status, 'queried');
  assert.equal(f.calls.length, 2);
});

test('a failed final query is distinguishable from an entirely successful batch', async () => {
  const f = createFixture({ onCall: (call) => {
    if (call.domain === 'button') throw new Error('query unavailable');
  } });
  await assert.rejects(applyProfile(f.options({ timeout: 6 })), (error) => {
    stoppedAfter(1)(error);
    assert.equal(error.report.querySent, false);
    assert.equal(error.report.total, 1);
    return true;
  });
});

test('a never-pressed query button remains usable for initial parameter discovery', async () => {
  const f = createFixture();
  f.set('query', 'unknown');
  f.set(f.bindings.still_thresholds[0], 'unknown');
  const result = await queryRadar({ getHass: f.getHass, bindings: f.bindings, wait: f.wait });
  assert.equal(result.status, 'queried');
  assert.equal(result.sent, 0);
  assert.equal(result.accepted, 1);
  assert.equal(result.querySent, true);
  assert.equal(result.hardwareConfirmed, false);
  assert.deepEqual(f.calls.map(({ domain, service, data }) => [domain, service, data]), [
    ['button', 'press', { entity_id: f.bindings.query }],
  ]);
});

test('an unavailable query button prevents a profile before writes begin', async () => {
  const f = createFixture();
  f.set('query', 'unavailable');
  await assert.rejects(applyProfile(f.options({ timeout: 6 })));
  assert.deepEqual(f.calls, []);
});

test('two card instances cannot overlap writes to the same radar', async () => {
  const hold = deferred();
  const f = createFixture({ onWait: ({ index }) => index === 1 ? hold.promise : undefined });
  const first = applyProfile(f.options({ timeout: 6 }));
  await setImmediate();
  await assert.rejects(applyProfile(f.options({ engineering_mode: true })));
  assert.equal(f.calls.length, 1);
  hold.resolve();
  await first;
  const after = await applyProfile(f.options({ engineering_mode: true }));
  assert.equal(after.sent, 1);
});

test('an independent radar can proceed while another radar settles', async () => {
  const hold = deferred();
  const first = createFixture({ prefix: 'first_radar', onWait: ({ index }) => index === 1 ? hold.promise : undefined });
  const second = createFixture({ prefix: 'second_radar' });
  const running = applyProfile(first.options({ timeout: 6 }));
  await setImmediate();
  const result = await applyProfile(second.options({ timeout: 6 }));
  assert.equal(result.sent, 1);
  hold.resolve();
  await running;
});

test('profile export is reproducible and refuses arbitrary data or YAML key injection', () => {
  const f = createFixture();
  const values = readProfile(f.hass, f.bindings);
  const output = exportProfile(values, 'Current radar settings');
  assert.match(output, /profile:/);
  assert.match(output, /moving_thresholds:/);
  assert.match(output, /still_thresholds:/);
  assert.doesNotMatch(output, /entity_id|context|last_updated|device_address/);
  assert.throws(() => exportProfile({ ...values, api_token: 'do-not-export' }, 'Current'));
  const injected = exportProfile(values, 'Name\napi_token: injected');
  assert.doesNotMatch(injected, /\napi_token:/);
  assert.equal(exportProfile(values, 'Current radar settings'), output);
});

test('cancelling an unresolved service retains serialization until that service settles', async () => {
  const hold = deferred();
  const controller = new AbortController();
  const f = createFixture({ onCall: (_call, fixture) => fixture.calls.length === 1 ? hold.promise : undefined });
  const outcome = applyProfile(f.options({ timeout: 6 }, { signal: controller.signal })).then(
    () => { throw new Error('The cancelled operation unexpectedly succeeded'); },
    (error) => error,
  );
  await setImmediate();
  controller.abort();
  await setImmediate();
  let cancelledError;
  try {
    await assert.rejects(applyProfile(f.options({ engineering_mode: true })));
    assert.equal(f.calls.length, 1);
  } finally {
    hold.resolve();
    cancelledError = await outcome;
  }
  assert.ok(cancelledError instanceof ProfileApplyError);
  assert.equal(cancelledError.report.status, 'cancelled');
  assert.equal(cancelledError.report.attempted, 1);
  assert.equal(cancelledError.report.accepted, 0);
  assert.equal(cancelledError.report.uncertain, 1);
  await setImmediate();
  const after = await applyProfile(f.options({ engineering_mode: true }));
  assert.equal(after.sent, 1);
});

test('cancellation retains the radar lock through an unfinished minimum settling delay', async () => {
  const settling = deferred();
  const controller = new AbortController();
  const f = createFixture({ onWait: ({ index }) => index === 1 ? settling.promise : undefined });
  const outcome = applyProfile(f.options({ timeout: 6 }, { signal: controller.signal })).then(
    () => { throw new Error('The cancelled operation unexpectedly succeeded'); },
    (error) => error,
  );
  await setImmediate();
  controller.abort();
  await setImmediate();
  let cancelledError;
  try {
    await assert.rejects(applyProfile(f.options({ engineering_mode: true })));
    assert.equal(f.calls.length, 1);
  } finally {
    settling.resolve();
    cancelledError = await outcome;
  }
  assert.equal(cancelledError.report.status, 'cancelled');
  assert.equal(cancelledError.report.attempted, 1);
  assert.equal(cancelledError.report.accepted, 1);
  assert.equal(cancelledError.report.uncertain, 0);
  await setImmediate();
  assert.equal((await applyProfile(f.options({ engineering_mode: true }))).sent, 1);
});

test('cancellation before the dispatch microtask sends no native command or failed attempt', async () => {
  const controller = new AbortController();
  const f = createFixture();
  const running = applyProfile(f.options({ timeout: 6 }, { signal: controller.signal }));
  controller.abort();
  await assert.rejects(running, (error) => {
    stoppedAfter(0, 'cancelled')(error);
    assert.equal(error.report.attempted, 0);
    assert.equal(error.report.accepted, 0);
    assert.equal(error.report.failed, 0);
    assert.equal(error.report.uncertain, 0);
    return true;
  });
  assert.deepEqual(f.calls, []);
});


test('restart writes tolerate a mode reset and restore the requested engineering mode last', async () => {
  for (const resetMode of [true, false]) {
    const f = createFixture({ prefix: `restart_${resetMode}`, onCall: (call, fixture) => {
      const restartIds = ['distance_resolution', 'max_moving_gate', 'max_still_gate', 'timeout'].map((key) => fixture.bindings[key]);
      if (resetMode && restartIds.includes(call.data.entity_id)) fixture.set('engineering_mode', false);
    } });
    f.set('engineering_mode', true);
    const moving = [...f.values.moving_thresholds];
    moving[3] = 25;
    const result = await applyProfile(f.options({
      distance_resolution: '0.2m', max_moving_gate: 7, max_still_gate: 7,
      timeout: 6, moving_thresholds: moving, engineering_mode: true,
    }));
    assert.equal(result.status, 'matched');
    assert.equal(f.hass.states[f.bindings.engineering_mode].state, 'on');
    assert.equal(f.hass.states[f.bindings.moving_thresholds[3]].state, '25.0');
    const modeCalls = f.calls.filter((call) => call.domain === 'switch');
    assert.equal(modeCalls.length, 1);
    assert.equal(f.calls.at(-2).service, 'turn_on');
    assert.equal(f.calls.at(-1).domain, 'button');
    assert.equal(result.sent, 6);
    assert.equal(result.total, result.sent);
  }
});

test('a delayed restart mode reset is allowed until the final deliberate restore', async () => {
  const f = createFixture({ onWait: ({ fixture }) => {
    if (fixture.calls.length === 2) fixture.set('engineering_mode', false);
  } });
  f.set('engineering_mode', true);
  const moving = [...f.values.moving_thresholds];
  moving[3] = 25;
  const result = await applyProfile(f.options({ timeout: 6, moving_thresholds: moving }));
  assert.equal(result.status, 'matched');
  assert.deepEqual(f.calls.map((call) => call.domain), ['number', 'number', 'switch', 'button']);
  assert.equal(f.hass.states[f.bindings.engineering_mode].state, 'on');
});

test('an explicitly disabled engineering mode stays off after a restart without a redundant write', async () => {
  const f = createFixture({ onCall: (call, fixture) => {
    if (call.data.entity_id === fixture.bindings.timeout) fixture.set('engineering_mode', false);
  } });
  f.set('engineering_mode', true);
  const result = await applyProfile(f.options({ timeout: 6, engineering_mode: false }));
  assert.equal(result.status, 'matched');
  assert.equal(result.sent, 1);
  assert.equal(result.total, 1);
  assert.deepEqual(f.calls.map((call) => call.domain), ['number', 'button']);
});

test('engineering mode changes without a preceding restart still stop the batch', async () => {
  const f = createFixture({ onWait: ({ fixture }) => fixture.set('engineering_mode', false) });
  f.set('engineering_mode', true);
  const moving = [...f.values.moving_thresholds];
  moving[3] = 25;
  await assert.rejects(applyProfile(f.options({ moving_thresholds: moving })), stoppedAfter(1));
  assert.equal(f.calls.length, 1);
  assert.equal(f.hass.states[f.bindings.engineering_mode].state, 'off');
});

test('parameter query differences are reported as displayed disagreement without invented attribution', async () => {
  const f = createFixture({ onCall: (call, fixture) => {
    if (call.domain === 'button') fixture.set('timeout', 5);
  } });
  await assert.rejects(applyProfile(f.options({ timeout: 6 })), (error) => {
    assert.ok(error instanceof ProfileApplyError);
    assert.match(error.message, /After parameter query/);
    assert.match(error.message, /timeout.*5.*6/);
    assert.doesNotMatch(error.message, /Concurrent|another client/i);
    assert.equal(error.report.querySent, true);
    assert.equal(error.report.displayedValuesMatch, false);
    assert.equal(error.report.hardwareConfirmed, false);
    return true;
  });
  assert.equal(f.calls.length, 2);
});
