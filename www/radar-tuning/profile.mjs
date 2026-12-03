/** Explicit LD2410 profiles. Native HA state is authoritative, but optimistic. */
const SCALAR_DOMAINS = {
  health: "binary_sensor", presence: "binary_sensor",
  moving_target: "binary_sensor", still_target: "binary_sensor",
  moving_distance: "sensor", still_distance: "sensor", detection_distance: "sensor",
  moving_energy: "sensor", still_energy: "sensor",
  timeout: "number", max_moving_gate: "number", max_still_gate: "number",
  distance_resolution: "select", engineering_mode: "switch", query: "button",
};
const ARRAY_DOMAINS = {
  moving_thresholds: "number", still_thresholds: "number",
  moving_energies: "sensor", still_energies: "sensor",
};
export const PROFILE_KEYS = Object.freeze([
  "distance_resolution", "max_moving_gate", "max_still_gate", "timeout",
  "moving_thresholds", "still_thresholds", "engineering_mode",
]);
const THRESHOLDS = new Set(["moving_thresholds", "still_thresholds"]);
const RESTART_ORDER = ["distance_resolution", "max_moving_gate", "max_still_gate", "timeout"];
const RESTART_KEYS = new Set(RESTART_ORDER);
const activeRadars = new Set();
const same = (a, b) => typeof a === "number" && typeof b === "number"
  ? Math.abs(a - b) < 1e-7 : a === b;
const object = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const clone = (value) => JSON.parse(JSON.stringify(value));

export function validateBindings(bindings) {
  if (!object(bindings)) throw new Error("bindings must be an explicit entity mapping");
  const allowed = new Set([...Object.keys(SCALAR_DOMAINS), ...Object.keys(ARRAY_DOMAINS)]);
  for (const key of Object.keys(bindings)) {
    if (!allowed.has(key)) throw new Error(`Unknown binding: ${key}`);
  }
  const result = {};
  const seen = new Set();
  const check = (id, domain, key) => {
    if (typeof id !== "string" || !new RegExp(`^${domain}\\.[a-z0-9_]+$`).test(id)) {
      throw new Error(`${key}: expected an explicit ${domain} entity ID`);
    }
    if (seen.has(id)) throw new Error(`Duplicate binding: ${id}`);
    seen.add(id);
    return id;
  };
  for (const [key, domain] of Object.entries(SCALAR_DOMAINS)) result[key] = check(bindings[key], domain, key);
  for (const [key, domain] of Object.entries(ARRAY_DOMAINS)) {
    if (!Array.isArray(bindings[key]) || bindings[key].length !== 9) {
      throw new Error(`${key}: exactly nine gate entities are required`);
    }
    result[key] = Array.from(bindings[key], (id, index) => check(id, domain, `${key}[${index}]`));
  }
  return result;
}

function state(hass, entityId, { button = false } = {}) {
  const entity = hass?.states?.[entityId];
  if (!entity || entity.state === "unavailable" || (!button &&
      (entity.state === "unknown" || entity.state === "" || entity.state == null))) {
    throw new Error(`${entityId}: unavailable or not reported`);
  }
  return entity;
}

export function requireHealthy(hass, bindings) {
  if (hass?.connection?.connected === false || hass?.connected === false) throw new Error("Home Assistant disconnected");
  if (state(hass, bindings.health).state !== "on") throw new Error("Radar reports are not healthy");
}

function numeric(entity, value) {
  const { min, max, step } = entity.attributes ?? {};
  if (![min, max, step].every((item) => typeof item === "number" && Number.isFinite(item)) ||
      step <= 0 || max < min) throw new Error(`${entity.entity_id}: invalid number limits`);
  if (typeof value !== "number" || !Number.isFinite(value) || value < min || value > max) {
    throw new Error(`${entity.entity_id}: value must be within ${min}..${max}`);
  }
  const steps = (value - min) / step;
  if (Math.abs(steps - Math.round(steps)) > 1e-6) throw new Error(`${entity.entity_id}: value must follow step ${step}`);
  return value;
}

function valueAt(hass, bindings, key, index) {
  const entityId = index === undefined ? bindings[key] : bindings[key][index];
  const entity = state(hass, entityId);
  if (key === "engineering_mode") {
    if (!["on", "off"].includes(entity.state)) throw new Error(`${entityId}: invalid switch state`);
    return entity.state === "on";
  }
  if (key === "distance_resolution") {
    if (!Array.isArray(entity.attributes?.options) || !entity.attributes.options.includes(entity.state)) {
      throw new Error(`${entityId}: current option is unknown`);
    }
    return entity.state;
  }
  if (typeof entity.state !== "string" || entity.state.trim() === "") throw new Error(`${entityId}: numeric value is missing`);
  return numeric(entity, Number(entity.state));
}

export function readProfile(hass, bindings) {
  const b = validateBindings(bindings);
  requireHealthy(hass, b);
  // A never-pressed HA button normally has state 'unknown'; it is still available.
  state(hass, b.query, { button: true });
  const result = {};
  for (const key of PROFILE_KEYS) {
    result[key] = THRESHOLDS.has(key)
      ? b[key].map((_, index) => valueAt(hass, b, key, index)) : valueAt(hass, b, key);
  }
  return result;
}

function validateShape(values) {
  if (!object(values)) throw new Error("Profile values must be a mapping");
  for (const [key, value] of Object.entries(values)) {
    if (!PROFILE_KEYS.includes(key)) throw new Error(`Unknown profile value: ${key}`);
    if (THRESHOLDS.has(key)) {
      if (!Array.isArray(value) || value.length !== 9 || !Array.from(value).every((item) => typeof item === "number" && Number.isFinite(item))) {
        throw new Error(`${key}: exactly nine finite numbers are required`);
      }
    } else if (key === "engineering_mode") {
      if (typeof value !== "boolean") throw new Error("engineering_mode must be boolean");
    } else if (key === "distance_resolution") {
      if (typeof value !== "string" || !value) throw new Error("distance_resolution must be an option string");
    } else if (typeof value !== "number" || !Number.isFinite(value)) throw new Error(`${key} must be a finite number`);
  }
}

function requestedValue(hass, b, key, value, index) {
  const entityId = index === undefined ? b[key] : b[key][index];
  const entity = state(hass, entityId);
  if (key === "distance_resolution") {
    if (!entity.attributes.options.includes(value)) throw new Error(`${entityId}: unsupported option ${value}`);
  } else if (key !== "engineering_mode") numeric(entity, value);
}

export function planProfile(hass, bindings, values) {
  const b = validateBindings(bindings);
  validateShape(values);
  const baseline = readProfile(hass, b);
  const desired = { ...clone(baseline), ...clone(values) };
  for (const [key, value] of Object.entries(values)) {
    if (THRESHOLDS.has(key)) value.forEach((item, index) => requestedValue(hass, b, key, item, index));
    else requestedValue(hass, b, key, value);
  }
  const operations = [];
  const add = (key, index, force = false) => {
    const old = index === undefined ? baseline[key] : baseline[key][index];
    const value = index === undefined ? desired[key] : desired[key][index];
    if (!force && same(old, value)) return;
    const entityId = index === undefined ? b[key] : b[key][index];
    const domain = entityId.split(".")[0];
    const service = domain === "select" ? "select_option" : domain === "switch" ? (value ? "turn_on" : "turn_off") : "set_value";
    const data = { entity_id: entityId };
    if (domain === "select") data.option = value;
    if (domain === "number") data.value = value;
    operations.push({ key, ...(index === undefined ? {} : { index }), entityId, domain,
      service, data, value, delayMs: RESTART_KEYS.has(key) ? 2000 : 500 });
  };
  for (const key of RESTART_ORDER) add(key);
  const mayResetEngineering = operations.length > 0;
  for (let index = 0; index < 9; index += 1) { add("moving_thresholds", index); add("still_thresholds", index); }
  // A radar restart may drop this volatile mode. Preserve the requested mode,
  // including the starting mode when the profile leaves it unspecified.
  add("engineering_mode", undefined, mayResetEngineering && desired.engineering_mode);
  return { operations, baseline, desired };
}

export function exportProfile(values, name = "Текущая настройка LD2410") {
  validateShape(values);
  if (typeof name !== "string" || name.length > 160) throw new Error("Profile name must be a short string");
  const lines = ["profile:", `  name: ${JSON.stringify(name)}`, "  values:"];
  for (const key of PROFILE_KEYS) if (Object.hasOwn(values, key)) lines.push(`    ${key}: ${JSON.stringify(values[key])}`);
  if (!Object.keys(values).length) lines[2] = "  values: {}";
  return `${lines.join("\n")}\n`;
}

export class ProfileApplyError extends Error {
  constructor(message, report, cause) {
    super(message, { cause });
    this.name = "ProfileApplyError";
    this.report = report;
  }
}

function cancelled(signal) {
  if (signal?.aborted) throw new Error("Operation cancelled; an already sent command cannot be recalled");
}

export function abortableWait(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) { reject(new Error("Operation cancelled")); return; }
    const stop = () => { clearTimeout(timer); reject(new Error("Operation cancelled")); };
    const timer = setTimeout(() => { signal?.removeEventListener("abort", stop); resolve(); }, ms);
    signal?.addEventListener("abort", stop, { once: true });
  });
}

async function call(hass, domain, service, data, context, delayMs, report, query = false) {
  const { signal, wait, lock, serviceTimeoutMs } = context;
  cancelled(signal);
  if (typeof hass?.callService !== "function") throw new Error("HA native service API is unavailable");
  let timer;
  let abort;
  // Keep ownership until the native service and minimum settling delay finish.
  // Cancelling the UI cannot recall a command already dispatched to ESPHome.
  lock.fence = Promise.resolve().then(() => {
    cancelled(signal);
    report.attempted += 1;
    return hass.callService(domain, service, data, undefined, false);
  }).then(
    async () => {
      report.accepted += 1;
      if (query) report.querySent = true; else report.sent += 1;
      await wait(delayMs);
    },
    (error) => {
      if (report.attempted > report.accepted + report.failed) report.failed += 1;
      throw error;
    },
  );
  try {
    await Promise.race([
      lock.fence,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error("Service or settling timed out; remaining commands stopped")), serviceTimeoutMs);
        abort = () => reject(new Error("Operation cancelled; an in-flight command may still complete"));
        signal?.addEventListener("abort", abort, { once: true });
        if (signal?.aborted) abort();
      }),
    ]);
    cancelled(signal);
  } finally {
    clearTimeout(timer);
    if (abort) signal?.removeEventListener("abort", abort);
  }
}

function release(key, lock) {
  if (lock.fence) lock.fence.then(() => activeRadars.delete(key), () => activeRadars.delete(key));
  else activeRadars.delete(key);
}

function differences(a, b) {
  const result = [];
  for (const key of PROFILE_KEYS) {
    if (THRESHOLDS.has(key)) {
      for (let index = 0; index < 9; index += 1) if (!same(a[key][index], b[key][index])) result.push({ key, index });
    } else if (!same(a[key], b[key])) result.push({ key });
  }
  return result;
}

async function healthyAfter({ getHass, bindings, signal, wait }) {
  for (let attempt = 0; attempt < 32; attempt += 1) {
    cancelled(signal);
    const hass = getHass();
    if (hass?.connection?.connected === false || hass?.connected === false) throw new Error("Home Assistant disconnected");
    if (hass?.states?.[bindings.health]?.state === "on") return;
    await wait(250, signal);
  }
  throw new Error("Radar did not recover healthy reports after the command");
}

function acceptEngineeringReset(context, current, expected) {
  // This exception is confined to a batch that issued a restart-causing write.
  // It allows only on -> off. Final query observation separately bounds recovery.
  if (context.allowEngineeringReset && expected.engineering_mode && !current.engineering_mode) {
    expected.engineering_mode = false;
  }
}

async function displayedAfter(context, expected, operation) {
  let lastError;
  for (let attempt = 0; attempt < 20; attempt += 1) {
    cancelled(context.signal);
    await healthyAfter(context);
    let current;
    try { current = readProfile(context.getHass(), context.bindings); }
    catch (error) { lastError = error; }
    if (current) {
      acceptEngineeringReset(context, current, expected);
      const changed = differences(current, expected);
      if (!changed.length) return;
      const foreign = changed.find((item) => item.key !== operation.key || item.index !== operation.index);
      if (foreign) throw new Error(`Native setting ${foreign.key}${foreign.index === undefined ? "" : `[${foreign.index}]`} changed during the batch; stopped`);
      lastError = new Error(`${operation.entityId}: displayed value did not match the requested value`);
    }
    await context.wait(250, context.signal);
  }
  throw lastError ?? new Error("Displayed values are not available");
}

async function queriedAfter(context, desired, report, update) {
  let restored = false;
  while (true) {
    cancelled(context.signal);
    requireHealthy(context.getHass(), context.bindings);
    state(context.getHass(), context.bindings.query, { button: true });
    update("querying");
    await call(context.getHass(), "button", "press", { entity_id: context.bindings.query }, context, 500, report, true);
    let restoreNeeded = false;
    // Do not return on an optimistic match: observe the full window for a late
    // native query response. This is bounded observation, never a hardware ACK.
    for (let elapsed = 0; elapsed <= 2000; elapsed += 250) {
      cancelled(context.signal);
      const current = readProfile(context.getHass(), context.bindings);
      const changed = differences(current, desired);
      if (changed.length) {
        if (context.restarted && desired.engineering_mode && !current.engineering_mode &&
            changed.length === 1 && changed[0].key === "engineering_mode" && !restored) {
          restoreNeeded = true;
          break;
        }
        const item = changed[0];
        const name = `${item.key}${item.index === undefined ? "" : `[${item.index}]`}`;
        const actual = item.index === undefined ? current[item.key] : current[item.key][item.index];
        const requested = item.index === undefined ? desired[item.key] : desired[item.key][item.index];
        throw new Error(`After parameter query, ${name} displays ${actual}; requested ${requested}. Displayed values do not agree.`);
      }
      if (elapsed < 2000) await context.wait(250, context.signal);
    }
    if (!restoreNeeded) return;
    // A delayed reset from this batch may arrive after the initial mode write.
    // Restore only once, query again, and stop if the mode disagrees again.
    restored = true;
    report.total += 1;
    update("restoring", { entityId: context.bindings.engineering_mode });
    await call(context.getHass(), "switch", "turn_on", { entity_id: context.bindings.engineering_mode }, context, 500, report);
  }
}

function serviceTimeout(value) {
  if (!Number.isFinite(value) || value <= 0) throw new Error("serviceTimeoutMs must be a positive finite number");
  return value;
}

/** Serialize writes and compare HA values; no result claims a hardware ACK. */
export async function applyProfile({ getHass, bindings, values, signal, wait = abortableWait, onProgress = () => {}, serviceTimeoutMs = 8000 }) {
  const b = validateBindings(bindings);
  serviceTimeout(serviceTimeoutMs);
  const report = { status: "stopped", sent: 0, total: 0, querySent: false,
    attempted: 0, accepted: 0, failed: 0, uncertain: 0,
    displayedValuesMatch: false, hardwareConfirmed: false };
  if (activeRadars.has(b.query)) throw new ProfileApplyError("Another operation is active for this radar", report);
  activeRadars.add(b.query);
  const lock = {};
  const context = { getHass, bindings: b, signal, wait, lock, serviceTimeoutMs };
  const update = (phase, extra = {}) => onProgress({ ...report, phase, ...extra });
  try {
    cancelled(signal);
    const plan = planProfile(getHass(), b, values);
    report.total = plan.operations.length;
    const expected = clone(plan.baseline);
    for (const operation of plan.operations) {
      cancelled(signal);
      const current = readProfile(getHass(), b);
      acceptEngineeringReset(context, current, expected);
      if (differences(current, expected).length) throw new Error("Native settings changed since preflight; batch stopped");
      if (operation.key === "engineering_mode") {
        context.allowEngineeringReset = false;
        if (current.engineering_mode === operation.value && !(context.restarted && operation.value)) {
          report.total -= 1;
          continue;
        }
      }
      requestedValue(getHass(), b, operation.key, operation.value, operation.index);
      update("sending", { entityId: operation.entityId });
      await call(getHass(), operation.domain, operation.service, operation.data, context, operation.delayMs, report);
      if (RESTART_KEYS.has(operation.key)) {
        context.restarted = true;
        context.allowEngineeringReset = true;
      } else if (operation.key === "engineering_mode") {
        context.allowEngineeringReset = context.restarted && operation.value;
      }
      if (operation.index === undefined) expected[operation.key] = operation.value;
      else expected[operation.key][operation.index] = operation.value;
      update("settling", { entityId: operation.entityId });
      await displayedAfter(context, expected, operation);
    }
    if (plan.operations.length) {
      await queriedAfter(context, plan.desired, report, update);
    }
    report.status = plan.operations.length ? "matched" : "unchanged";
    report.displayedValuesMatch = true;
    update("complete");
    return { ...report };
  } catch (error) {
    report.status = signal?.aborted ? "cancelled" : "stopped";
    report.uncertain = Math.max(0, report.attempted - report.accepted - report.failed);
    update(report.status);
    throw new ProfileApplyError(error.message, { ...report }, error);
  } finally { release(b.query, lock); }
}

/** The explicit query remains usable when threshold values have not arrived. */
export async function queryRadar({ getHass, bindings, signal, wait = abortableWait, serviceTimeoutMs = 8000 }) {
  const b = validateBindings(bindings);
  serviceTimeout(serviceTimeoutMs);
  if (activeRadars.has(b.query)) throw new Error("Another operation is active for this radar");
  activeRadars.add(b.query);
  const lock = {};
  const context = { getHass, bindings: b, signal, wait, lock, serviceTimeoutMs };
  const report = { sent: 0, attempted: 0, accepted: 0, failed: 0, querySent: false };
  try {
    cancelled(signal);
    requireHealthy(getHass(), b);
    state(getHass(), b.query, { button: true });
    await call(getHass(), "button", "press", { entity_id: b.query }, context, 500, report, true);
    await healthyAfter(context);
    return { ...report, status: "queried", uncertain: 0, hardwareConfirmed: false };
  } catch (error) {
    throw new ProfileApplyError(error.message, { ...report, status: signal?.aborted ? "cancelled" : "stopped",
      uncertain: Math.max(0, report.attempted - report.accepted - report.failed), hardwareConfirmed: false }, error);
  } finally { release(b.query, lock); }
}
