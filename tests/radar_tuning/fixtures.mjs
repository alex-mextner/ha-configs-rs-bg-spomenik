// Controlled HA service boundary for CI; never connects to a real radar.
export function createFixture({ prefix = 'test_radar', onCall, onWait, echo = true } = {}) {
  const bindings = {};
  const groups = {
    binary_sensor: ['health', 'presence', 'moving_target', 'still_target'],
    sensor: ['moving_distance', 'still_distance', 'detection_distance', 'moving_energy', 'still_energy'],
    number: ['timeout', 'max_moving_gate', 'max_still_gate'],
    select: ['distance_resolution'], switch: ['engineering_mode'], button: ['query'],
  };
  for (const [domain, keys] of Object.entries(groups)) {
    for (const key of keys) bindings[key] = `${domain}.${prefix}_${key}`;
  }
  for (const key of ['moving_thresholds', 'still_thresholds', 'moving_energies', 'still_energies']) {
    const domain = key.endsWith('thresholds') ? 'number' : 'sensor';
    bindings[key] = Array.from({ length: 9 }, (_, gate) => `${domain}.${prefix}_g${gate}_${key}`);
  }
  const values = {
    timeout: 5, max_moving_gate: 8, max_still_gate: 8,
    distance_resolution: '0.75m', engineering_mode: false,
    moving_thresholds: [50, 50, 40, 30, 20, 15, 15, 15, 15],
    still_thresholds: [0, 0, 40, 40, 30, 30, 20, 20, 20],
  };
  const hass = {
    states: {}, entities: {}, devices: {}, connection: { connected: true },
    config: { unit_system: { length: 'km' } }, user: { is_admin: true },
  };
  const fixture = { bindings, hass, calls: [], waits: [], elapsed: 0, active: 0, peakActive: 0 };
  fixture.set = (keyOrId, value, attributes = {}) => {
    const entityId = bindings[keyOrId] ?? keyOrId;
    if (typeof entityId !== 'string') throw new Error('Fixture needs one entity ID');
    const previous = hass.states[entityId];
    hass.states = {
      ...hass.states,
      [entityId]: {
        entity_id: entityId,
        state: typeof value === 'boolean' ? (value ? 'on' : 'off') :
          entityId.startsWith('number.') && typeof value === 'number' && Number.isInteger(value) ? value.toFixed(1) : String(value),
        attributes: { ...previous?.attributes, ...attributes },
        last_changed: '2026-11-18T10:00:00+00:00',
        last_updated: '2026-11-18T10:00:00+00:00',
        last_reported: '2026-11-19T10:00:00+00:00',
        context: { id: 'fixture-state', user_id: null, parent_id: null },
      },
    };
  };
  for (const key of ['health', 'presence', 'moving_target', 'still_target']) fixture.set(key, key === 'health');
  for (const key of groups.sensor) fixture.set(key, 12, { unit_of_measurement: key.endsWith('distance') ? 'cm' : '%' });
  for (const key of ['timeout', 'max_moving_gate', 'max_still_gate']) {
    fixture.set(key, values[key], { min: 0, max: key === 'timeout' ? 65535 : 8, step: 1 });
  }
  fixture.set('distance_resolution', values.distance_resolution, { options: ['0.2m', '0.75m'] });
  fixture.set('engineering_mode', values.engineering_mode);
  fixture.set('query', '2026-11-19T09:00:00+00:00');
  for (let gate = 0; gate < 9; gate += 1) {
    for (const key of ['moving_thresholds', 'still_thresholds']) {
      fixture.set(bindings[key][gate], values[key][gate], { min: 0, max: 100, step: 1 });
    }
    fixture.set(bindings.moving_energies[gate], 12, { unit_of_measurement: '%' });
    fixture.set(bindings.still_energies[gate], 7, { unit_of_measurement: '%' });
  }
  hass.callService = async (domain, service, data) => {
    const call = { domain, service, data: structuredClone(data), at: fixture.elapsed };
    fixture.calls.push(call);
    fixture.active += 1;
    fixture.peakActive = Math.max(fixture.peakActive, fixture.active);
    try {
      await onCall?.(call, fixture);
      if (domain === 'number' && service === 'set_value') {
        if (echo) fixture.set(data.entity_id, data.value);
      } else if (domain === 'select' && service === 'select_option') {
        if (echo) fixture.set(data.entity_id, data.option);
      } else if (domain === 'switch' && ['turn_on', 'turn_off'].includes(service)) {
        if (echo) fixture.set(data.entity_id, service === 'turn_on');
      } else if (domain !== 'button' || service !== 'press') {
        throw new Error(`Unexpected service: ${domain}.${service}`);
      }
    } finally {
      fixture.active -= 1;
    }
  };
  fixture.wait = async (milliseconds, signal) => {
    fixture.waits.push(milliseconds);
    if (fixture.waits.length > 100) throw new Error('The test exceeded the bounded settling budget');
    fixture.elapsed += milliseconds;
    await onWait?.({ milliseconds, index: fixture.waits.length, fixture });
    signal?.throwIfAborted();
  };
  fixture.getHass = () => hass;
  fixture.values = values;
  fixture.options = (profileValues, extras = {}) => ({
    getHass: fixture.getHass, bindings, values: profileValues, wait: fixture.wait, ...extras,
  });
  return fixture;
}

export function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((accept, decline) => { resolve = accept; reject = decline; });
  return { promise, resolve, reject };
}
