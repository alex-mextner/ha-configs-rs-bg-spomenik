// SPDX-License-Identifier: MIT
// Render the committed dashboard with Home Assistant's official embed components.
import assert from "node:assert/strict";
import crypto from "node:crypto";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import { createRequire } from "node:module";
import path from "node:path";
import { parseArgs } from "node:util";

const FRONTEND_COMMIT = "8f0a6539ac2ad57efd76f8a57e931ee61dc09063";
const require = createRequire(import.meta.url);
let outputDirectory;
const logDirectory = fs.mkdtempSync("/tmp/petkit-fountain-preview-");
fs.chmodSync(logDirectory, 0o700);
const logPath = path.join(logDirectory, "execution.log");
fs.writeFileSync(logPath, "", { mode: 0o600 });
function log(message) {
  const line = `${new Date().toISOString()} ${message}\n`;
  process.stdout.write(line);
  fs.appendFileSync(logPath, line);
}
log(`Private automatic log: ${logPath}`);
const sha256 = (bytes) => crypto.createHash("sha256").update(bytes).digest("hex");
const attributesAllowed = new Set([
  "friendly_name", "unit_of_measurement", "device_class", "state_class",
  "options", "min", "max", "step", "mode", "supported_features", "icon",
  "assumed_state",
]);


const CARD_PATH = "custom_components/petkit_ble/www/petkit-ble-card.js";
const SOURCE_PATH = "submodules/ha-petkit";
const ASSET_LOCK_PATH = "petkit-card-asset.json";

function validateObservedEntities(fixture) {
  assert.ok(Array.isArray(fixture.entities) && fixture.entities.length > 0);
  for (const entity of fixture.entities) {
    assert.match(entity.entity_id, /^(?:sensor|binary_sensor|switch|number|select|button)\.petkit_ctw3_100_[a-z0-9_]+$/);
    assert.equal(typeof entity.state, "string");
    for (const name of Object.keys(entity.attributes)) {
      assert.ok(attributesAllowed.has(name), "Unexpected observed attribute: " + name);
    }
    for (const field of ["last_changed", "last_updated", "last_reported"]) {
      assert.ok(Number.isFinite(Date.parse(entity[field])), "Missing real state timestamp: " + field);
    }
  }
  const ids = new Set(fixture.entities.map((entity) => entity.entity_id));
  assert.equal(ids.size, fixture.entities.length);
  for (const entry of fixture.registry.entities) {
    assert.ok(ids.has(entry.entity_id));
    assert.equal(entry.platform, "petkit_ble");
    assert.match(entry.translation_key, /^[a-z0-9_]+$/);
    assert.ok(fixture.registry.devices.some((device) => device.id === entry.device_id));
  }
  assert.equal(fixture.registry.entities.length, fixture.entities.length);
}

function loadFixture(filename, dashboard) {
  const bytes = fs.readFileSync(filename);
  const fixture = JSON.parse(bytes);
  assert.equal(fixture.schema, "petkit-fountain-observed-state/v2");
  assert.equal(fixture.source, "Home Assistant REST and WebSocket APIs");
  assert.equal(fixture.home_assistant_version, "2026.9.3");
  assert.equal(fixture.installed_frontend_version, "20260826.7");
  assert.equal(fixture.preview_locale, "ru");
  const observed = Date.parse(fixture.observed_at);
  assert.ok(Number.isFinite(observed) && observed <= Date.now() + 60000);
  new Intl.DateTimeFormat("en-US", { timeZone: fixture.time_zone }).format(observed);
  validateObservedEntities(fixture);
  assert.equal(fixture.preview_inputs.length, 2);
  for (const entity of fixture.preview_inputs) {
    assert.ok(["binary_sensor.petkit_fountain_connected", "input_boolean.petkit_fountain_voice"].includes(entity.entity_id));
    assert.equal(entity.observed, false);
    assert.equal(entity.state, "on");
    assert.ok(typeof entity.basis === "string" && entity.basis.length > 20);
  }
  assert.deepEqual(fixture.scenarios.map((scenario) => scenario.id), ["observed", "warnings", "unavailable", "unknown"]);
  const ids = new Set([...fixture.entities, ...fixture.preview_inputs].map((entity) => entity.entity_id));
  for (const scenario of fixture.scenarios) {
    assert.equal(scenario.synthetic, scenario.id !== "observed");
    for (const change of scenario.overrides) assert.ok(ids.has(change.entity_id));
    if (scenario.synthetic) assert.ok(scenario.basis.length > 20);
    if (scenario.device_state_override) {
      assert.equal(scenario.synthetic, true);
      assert.ok(fixture.registry.devices.some((device) => device.id === scenario.device_state_override.device_id));
      assert.ok(["unavailable", "unknown"].includes(scenario.device_state_override.state));
    }
  }
  validateDashboardReferences(fixture, dashboard);
  assert.match(dashboard, /type:\s*custom:petkit-ble-card/);
  return { fixture, hash: sha256(bytes) };
}

function validateDashboardReferences(fixture, dashboard) {
  const ids = new Set([...fixture.entities, ...fixture.preview_inputs].map((entity) => entity.entity_id));
  const referenced = new Set(dashboard.match(/\b(?:sensor|binary_sensor|switch|number|select|button|input_boolean)\.petkit[a-z0-9_]+/g));
  for (const entityId of referenced) assert.ok(ids.has(entityId), "Missing fixture for " + entityId);
  assert.ok(!/^\s*(?:-\s*)?type:\s*(?:history-graph|statistics-graph|statistic|energy-[a-z-]+)\s*$/m.test(dashboard), "Mock history is outside the preview");
}

function comparisonBaseline(fixture, output) {
  const baseline = fixture.comparison_baseline;
  assert.equal(baseline.repository, "https://github.com/alex-mextner/ha-configs-rs-bg-spomenik");
  assert.match(baseline.parent_commit, /^[0-9a-f]{40}$/, "Pin the actual previous prepared dashboard checkpoint");
  assert.equal(baseline.path, "ui-petkit.yaml");
  assert.match(baseline.sha256, /^[0-9a-f]{64}$/);
  execFileSync("git", ["merge-base", "--is-ancestor", baseline.parent_commit, "HEAD"], { stdio: "pipe" });
  const bytes = execFileSync("git", ["show", baseline.parent_commit + ":" + baseline.path]);
  assert.equal(sha256(bytes), baseline.sha256, "Previous prepared dashboard bytes changed");
  validateDashboardReferences(fixture, bytes.toString());
  assert.ok(!bytes.toString().includes("custom:petkit-ble-card"), "Baseline is the actual prior native dashboard");
  fs.writeFileSync(path.join(output, "baseline-ui-petkit.yaml"), bytes);
  return {
    bytes,
    metadata: {
      ...baseline,
      description: "Previous prepared native HA dashboard, rendered for comparison",
      live_production_screenshot: false,
      same_observed_fixture_as_after: true,
      view: "bedroom",
    },
  };
}

function rendererMetadata(frontendRoot, output) {
  const checkout = path.resolve(frontendRoot, "../..");
  const commit = execFileSync("git", ["-C", checkout, "rev-parse", "HEAD"], { encoding: "utf8" }).trim();
  assert.equal(commit, FRONTEND_COMMIT, "Unexpected official frontend source");
  const wrapper = fs.readFileSync(path.join(frontendRoot, "embed.js"));
  const manifestBytes = fs.readFileSync(path.join(frontendRoot, "frontend_latest", "manifest.json"));
  fs.writeFileSync(path.join(output, "renderer-embed.js"), wrapper);
  fs.writeFileSync(path.join(output, "renderer-manifest.json"), manifestBytes);
  const manifest = JSON.parse(manifestBytes);
  assert.equal(typeof manifest["embed.js"], "string");
  const imported = wrapper.toString().match(/^\s*import\s*(["'])([^"'\r\n]+)\1\s*;?\s*$/)?.[2];
  assert.ok(imported, "Official embed wrapper must import a compiled entry");
  const entryUrl = new URL(imported, "http://127.0.0.1/embed.js");
  assert.equal(entryUrl.origin, "http://127.0.0.1", "The renderer must use local built assets");
  const entryPath = path.resolve(frontendRoot, `.${entryUrl.pathname}`);
  assert.ok(entryPath.startsWith(frontendRoot + path.sep));
  assert.equal(path.basename(manifest["embed.js"]), path.basename(entryPath));
  const entry = fs.readFileSync(entryPath);
  const translationMetadataBytes = fs.readFileSync(path.join(checkout, "build/translations/translationMetadata.json"));
  const translationMetadata = JSON.parse(translationMetadataBytes);
  const builtLanguages = Object.entries(translationMetadata.translations)
    .filter(([, metadata]) => metadata.hash).map(([language]) => language).sort();
  assert.deepEqual(builtLanguages, ["en"], "Expected the explicit English-only renderer build");
  const englishTranslationPath = path.join("static/translations", `en-${translationMetadata.translations.en.hash}.json`);
  const englishTranslation = fs.readFileSync(path.join(frontendRoot, englishTranslationPath));
  assert.ok(Object.keys(JSON.parse(englishTranslation)).length > 0, "Missing generated English translations");
  fs.writeFileSync(path.join(output, "renderer-translation-metadata.json"), translationMetadataBytes);
  fs.writeFileSync(path.join(output, "renderer-english-translations.json"), englishTranslation);
  return {
    repository: "https://github.com/home-assistant/frontend",
    source_commit: commit,
    build_target: "IS_TEST=true SKIP_FETCH_NIGHTLY_TRANSLATIONS=true gulp build-demo-e2e",
    translations: {
      mode: "Official fetch opt-out; English generated from tracked src/translations/en.json",
      built_languages: builtLanguages,
      metadata_sha256: sha256(translationMetadataBytes),
      english_asset: englishTranslationPath,
      english_asset_sha256: sha256(englishTranslation),
      native_framework_language: "en",
      custom_card_language: "ru (bundled card strings)",
      complete_russian_frontend_verified: false,
    },
    embed_wrapper_sha256: sha256(wrapper),
    manifest_sha256: sha256(manifestBytes),
    compiled_entry: path.relative(frontendRoot, entryPath),
    compiled_entry_sha256: sha256(entry),
    newer_than_installed_frontend: true,
  };
}


function cardMetadata(integrationRoot, output) {
  const sourceCommit = execFileSync("git", ["-C", integrationRoot, "rev-parse", "HEAD"], { encoding: "utf8" }).trim();
  const recordedCommit = execFileSync("git", ["rev-parse", "HEAD:" + SOURCE_PATH], { encoding: "utf8" }).trim();
  assert.equal(sourceCommit, recordedCommit, "Card checkout differs from the parent gitlink");
  execFileSync("git", ["ls-files", "--error-unmatch", ASSET_LOCK_PATH], { stdio: "pipe" });
  execFileSync("git", ["diff", "--exit-code", "HEAD", "--", ASSET_LOCK_PATH], { stdio: "pipe" });
  assert.equal(execFileSync("git", ["-C", integrationRoot, "status", "--porcelain=v1", "--untracked-files=all"], { encoding: "utf8" }).trim(), "", "Artifact verification must leave the source checkout clean");
  const lockBytes = fs.readFileSync(ASSET_LOCK_PATH);
  const lock = JSON.parse(lockBytes);
  const proof = JSON.parse(fs.readFileSync(path.join(output, "package-provenance.json")));
  assert.equal(lock.schema, "petkit-ble-build/v1");
  assert.equal(lock.source_commit, sourceCommit);
  assert.equal(proof.schema, "petkit-package-proof/v1");
  assert.equal(proof.repository, "alex-mextner/ha-petkit");
  assert.equal(proof.lock_sha256, sha256(lockBytes));
  assert.equal(proof.verifier_sha256, sha256(fs.readFileSync("tests/petkit_fountain/verify_artifact.py")));
  assert.equal(proof.source_commit, sourceCommit);
  assert.equal(proof.package_sha256, lock.package_sha256);
  assert.equal(proof.bundle_sha256, lock.bundle_sha256);
  assert.equal(proof.all_tracked_integration_bytes_match_git, true);
  assert.equal(proof.only_generated_extra, "www/petkit-ble-card.js");
  assert.equal(proof.source_ci.id, lock.run_id);
  assert.equal(proof.source_ci.head_sha, sourceCommit);
  assert.equal(proof.source_ci.head_branch, "main");
  assert.equal(proof.source_ci.event, "push");
  assert.equal(proof.source_ci.status, "completed");
  assert.equal(proof.source_ci.conclusion, "success");
  assert.equal(proof.source_ci.path, ".github/workflows/card.yml");
  assert.equal(sha256(fs.readFileSync(path.join(output, "petkit_ble.zip"))), lock.package_sha256);
  assert.ok(fs.readFileSync(path.join(output, "petkit-build.json")).equals(lockBytes));
  const manifest = JSON.parse(fs.readFileSync(path.join(integrationRoot, "custom_components/petkit_ble/manifest.json")));
  assert.equal(manifest.domain, "petkit_ble");
  assert.equal(manifest.version, lock.version);
  const bytes = fs.readFileSync(path.join(output, "petkit-ble-card.js"));
  assert.equal(sha256(bytes), lock.bundle_sha256);
  assert.ok(bytes.length > 1000 && bytes.length < 2 * 1024 * 1024);
  assert.ok(bytes.toString().includes("petkit-ble-card"));
  fs.writeFileSync(path.join(output, "petkit-ble-card.js"), bytes);
  return {
    bytes,
    metadata: {
      repository: "https://github.com/alex-mextner/ha-petkit",
      source_commit: sourceCommit,
      parent_gitlink: recordedCommit,
      manifest_version: manifest.version,
      asset_path: CARD_PATH,
      asset_url: "/petkit_ble/petkit-ble-card.js?v=" + encodeURIComponent(manifest.version),
      asset_sha256: sha256(bytes),
      asset_is_committed: false,
      asset_is_verified_generated_release_artifact: true,
      artifact_lock_sha256: sha256(lockBytes),
      package_sha256: lock.package_sha256,
      release_urls: proof.release_urls,
      source_ci: proof.source_ci,
      all_tracked_integration_bytes_match_git: true,
    },
  };
}

function scenarioData(fixture, id) {
  const scenario = fixture.scenarios.find((item) => item.id === id);
  assert.ok(scenario, "Unknown preview scenario");
  const registry = new Map(fixture.registry.entities.map((item) => [item.entity_id, item]));
  const entities = [...fixture.entities, ...fixture.preview_inputs].map((entity) => ({
    entity_id: entity.entity_id,
    state: entity.state,
    attributes: structuredClone(entity.attributes),
    last_changed: entity.last_changed ?? fixture.observed_at,
    last_updated: entity.last_updated ?? fixture.observed_at,
    last_reported: entity.last_reported ?? fixture.observed_at,
    ...(registry.has(entity.entity_id) ? {
      platform: registry.get(entity.entity_id).platform,
      device_id: registry.get(entity.entity_id).device_id,
    } : {}),
  }));
  const changes = new Map(scenario.overrides.map((item) => [item.entity_id, item.state]));
  for (const entity of entities) {
    let state = changes.get(entity.entity_id);
    if (scenario.device_state_override && entity.device_id === scenario.device_state_override.device_id) state = scenario.device_state_override.state;
    if (state === undefined) continue;
    entity.state = state;
    entity.last_changed = fixture.observed_at;
    entity.last_updated = fixture.observed_at;
    entity.last_reported = fixture.observed_at;
  }
  return { entities, registry: fixture.registry, scenario, observed_at: fixture.observed_at, preview_locale: fixture.preview_locale };
}

// The comparison has two fixed conditions. Do not emulate other backend logic.
function installBaselineConditionFixtures(hass) {
  const fixtures = [
    { condition: { condition: "state", entity_id: "binary_sensor.petkit_fountain_connected", state: "off" }, fixture_state: "on", result: false },
    { condition: { condition: "numeric_state", entity_id: "sensor.petkit_ctw3_100_filter_percent", above: -1, below: 11 }, fixture_state: "7", result: true },
  ];
  hass.mockWS("subscribe_condition", (message, currentHass, onChange) => {
    const received = message.condition;
    const record = { condition: structuredClone(received), fixture_state: null, result: null };
    window.previewBaselineConditionRequests.push(record);
    const fixture = fixtures.find((item) => received &&
      Object.keys(received).length === Object.keys(item.condition).length &&
      Object.entries(item.condition).every(([key, value]) => received[key] === value));
    if (!fixture) throw new Error("Unsupported condition in the pinned comparison baseline");
    record.fixture_state = currentHass.states[fixture.condition.entity_id]?.state;
    if (record.fixture_state !== fixture.fixture_state || typeof onChange !== "function") {
      throw new Error("Baseline condition does not match the pinned fixture or subscription contract");
    }
    record.result = fixture.result;
    onChange({ result: fixture.result });
    return () => {};
  });
}

// This function runs only in the isolated CI browser. It uses the official public
// provider fixture APIs; the real card's methods and rendering are not replaced.
async function browserBootstrap(assetUrl, installConditions) {
  const parameters = new URL(location.href).searchParams;
  const theme = parameters.get("theme") ?? "light";
  const scenarioId = parameters.get("scenario") ?? "observed";
  const baseline = parameters.get("comparison") === "before";
  if (!["light", "dark"].includes(theme)) throw new Error("Unknown preview theme");
  document.documentElement.dataset.theme = theme;
  await Promise.all([customElements.whenDefined("ha-embed-provider"), customElements.whenDefined("ha-embed-dashboard")]);
  if (!baseline) {
    await import(assetUrl);
    await customElements.whenDefined("petkit-ble-card");
  }
  const [data, yaml] = await Promise.all([
    fetch("/fixture.json?scenario=" + encodeURIComponent(scenarioId)).then((response) => response.json()),
    fetch(baseline ? "/baseline-dashboard.yaml" : "/dashboard.yaml").then((response) => response.text()),
  ]);
  document.querySelector("#scenario").textContent = data.scenario.label + " · " + theme;
  document.querySelector("#scenario-note").textContent = data.scenario.synthetic
    ? "Синтетический сценарий только в CI. Эти предупреждения/недоступность не наблюдались и не записывались в живую HA."
    : "Состояния взяты из реального API. Два новых helper-поля отдельно заданы как планируемые значения.";
  const provider = document.createElement("ha-embed-provider");
  provider.id = "provider";
  provider.setAttribute("color-scheme", theme);
  const script = document.createElement("script");
  script.type = "application/json";
  script.textContent = JSON.stringify({
    entities: data.entities,
    areas: data.registry.areas,
    devices: data.registry.devices,
  });
  provider.append(script);
  document.querySelector("#preview").append(provider);
  await provider.updateComplete;
  const entities = { ...provider.hass.entities };
  for (const entry of data.registry.entities) entities[entry.entity_id] = { ...entities[entry.entity_id], ...entry };
  const devices = { ...provider.hass.devices };
  for (const device of data.registry.devices) devices[device.id] = { ...devices[device.id], ...device };
  window.previewServiceCalls = [];
  window.previewBaselineConditionRequests = [];
  if (baseline) installConditions(provider.hass);
  provider.hass.updateHass({
    entities,
    devices,
    language: data.preview_locale,
    locale: { ...provider.hass.locale, language: data.preview_locale },
    callService: async (domain, service, serviceData) => {
      window.previewServiceCalls.push({ domain, service, entity_id: serviceData?.entity_id });
      throw new Error("Service actions are outside this visual preview");
    },
  });
  const states = {};
  for (const entity of data.entities) {
    states[entity.entity_id] = {
      ...provider.hass.states[entity.entity_id],
      state: entity.state,
      attributes: entity.attributes,
      last_changed: entity.last_changed,
      last_updated: entity.last_updated,
      last_reported: entity.last_reported,
    };
  }
  provider.hass.updateStates(states);
  const dashboard = document.createElement("ha-embed-dashboard");
  dashboard.id = "dashboard";
  const config = document.createElement("script");
  config.type = "text/yaml";
  config.textContent = yaml;
  dashboard.append(config);
  provider.append(dashboard);
  window.previewScenario = data.scenario;
  window.previewMounted = true;
}

function pageHTML(fixture, card, baseline, before) {
  return [
    '<!doctype html><html lang="ru"><head><meta charset="utf-8">',
    '<meta name="viewport" content="width=device-width,initial-scale=1">',
    '<title>Поилка — actual custom card preview</title>',
    '<style>html,body{margin:0;background:#fafafa;color:#212121;font-family:Arial,sans-serif}html[data-theme=dark],html[data-theme=dark] body{background:#101317;color:#eef1f7}header{padding:12px 16px;border-bottom:1px solid #8885}h1{font-size:18px;margin:0 0 6px}p{font-size:12px;line-height:1.4;margin:4px 0;overflow-wrap:anywhere}ha-embed-provider,ha-embed-dashboard{display:block}ha-embed-dashboard{height:600px}</style>',
    '<script type="module" src="/embed.js"></script></head><body>',
    '<header><h1>' + (before ? 'Previous prepared native HA dashboard, rendered for comparison' : 'Поилка в спальне — реальный custom:petkit-ble-card') + '</h1>',
    '<p id="scenario"></p><p id="scenario-note"></p>',
    '<p>Наблюдения API: ' + fixture.observed_at + '. ' + (before ? 'Предыдущий подготовленный YAML: ' + baseline.parent_commit.slice(0, 12) : 'Модуль: ' + card.source_commit.slice(0, 12)) + '; официальный renderer: ' + FRONTEND_COMMIT.slice(0, 12) + '; установленный frontend: ' + fixture.installed_frontend_version + '.</p>',
    '<p>Компонентная проверка с локальным mock backend, не снимок живой HA. История, more-info и команды устройствам не проверяются.</p></header>',
    '<main id="preview"></main><script type="module">',
    "(" + browserBootstrap.toString() + ")(" + JSON.stringify(card.asset_url) + ", " + installBaselineConditionFixtures.toString() + ");",
    "</script></body></html>",
  ].join("\n");
}

function startServer(frontendRoot, fixture, dashboard, card, baseline, served) {
  const mime = { ".js": "text/javascript", ".json": "application/json", ".css": "text/css", ".html": "text/html", ".svg": "image/svg+xml", ".png": "image/png", ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf" };
  const server = http.createServer((request, response) => {
    try {
      const url = new URL(request.url, "http://localhost");
      const pathname = decodeURIComponent(url.pathname);
      let bytes;
      let contentType;
      if (pathname === "/favicon.ico") {
        response.writeHead(204); response.end(); return;
      }
      if (pathname === "/") {
        bytes = Buffer.from(pageHTML(fixture, card.metadata, baseline.metadata, url.searchParams.get("comparison") === "before")); contentType = "text/html; charset=utf-8";
      } else if (pathname === "/fixture.json") {
        bytes = Buffer.from(JSON.stringify(scenarioData(fixture, url.searchParams.get("scenario") ?? "observed"))); contentType = "application/json";
      } else if (pathname === "/dashboard.yaml") {
        bytes = Buffer.from(dashboard); contentType = "text/yaml";
      } else if (pathname === "/baseline-dashboard.yaml") {
        bytes = baseline.bytes; contentType = "text/yaml";
      } else if (pathname === "/petkit_ble/petkit-ble-card.js") {
        bytes = card.bytes; contentType = "text/javascript";
      } else {
        const filename = path.resolve(frontendRoot, "." + pathname);
        if (!filename.startsWith(frontendRoot + path.sep) || !fs.existsSync(filename) || !fs.statSync(filename).isFile()) {
          response.writeHead(404); response.end("Not found"); return;
        }
        bytes = fs.readFileSync(filename); contentType = mime[path.extname(filename)] || "application/octet-stream";
      }
      const key = url.pathname + url.search;
      served.set(key, { path: key, bytes: bytes.length, sha256: sha256(bytes) });
      response.writeHead(200, { "Content-Type": contentType });
      response.end(bytes);
    } catch (error) {
      log("Local preview request failed: " + error.message);
      response.writeHead(400); response.end("Invalid preview request");
    }
  });
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => resolve(server));
  });
}

async function baselineConditionProof(page, descriptor) {
  if (descriptor.baseline) {
    await page.waitForFunction(() => window.previewBaselineConditionRequests?.length >= 2);
  }
  const requests = await page.evaluate(() => window.previewBaselineConditionRequests);
  if (!descriptor.baseline) {
    assert.deepEqual(requests, [], "Custom-card cases must not use comparison condition fixtures");
    return null;
  }
  const expected = [
    { condition: { condition: "state", entity_id: "binary_sensor.petkit_fountain_connected", state: "off" }, fixture_state: "on", result: false },
    { condition: { condition: "numeric_state", entity_id: "sensor.petkit_ctw3_100_filter_percent", above: -1, below: 11 }, fixture_state: "7", result: true },
  ];
  assert.ok(requests.length >= 2, "Both actual baseline conditions must request a backend result");
  for (const request of requests) {
    assert.deepEqual(request, expected.find((item) => item.condition.entity_id === request.condition?.entity_id), "Unexpected baseline condition or result");
  }
  assert.deepEqual([...new Set(requests.map((item) => item.condition.entity_id))].sort(), expected.map((item) => item.condition.entity_id).sort());
  const cards = page.locator("ha-embed-dashboard hui-conditional-card");
  assert.equal(await cards.count(), 2, "The pinned baseline must retain both conditional cards");
  assert.equal(await cards.nth(0).isVisible(), false, "The connected fixture must hide the disconnected notice");
  const warning = cards.nth(1).getByText("Низкий остаток ресурса фильтра — 10% или меньше.", { exact: false });
  await warning.waitFor({ state: "visible" });
  const visible = await warning.isVisible();
  assert.equal(visible, true, "The observed 7% filter warning must render in the actual native baseline");
  return { requests, disconnected_notice_visible: false, filter_warning_visible: visible, filter_warning_text: await warning.innerText() };
}

function pngMetadata(output, file) {
  const bytes = fs.readFileSync(path.join(output, file));
  assert.ok(bytes.length >= 24 && bytes.subarray(0, 8).equals(Buffer.from([137, 80, 78, 71, 13, 10, 26, 10])), "Expected a genuine PNG capture");
  assert.equal(bytes.toString("ascii", 12, 16), "IHDR");
  return { file, width: bytes.readUInt32BE(16), height: bytes.readUInt32BE(20), bytes: bytes.length, sha256: sha256(bytes) };
}

function detailFramePlan({ width, height }) {
  assert.ok(Number.isInteger(width) && width >= 100 && width <= 1568, "Unsupported proof width");
  assert.ok(Number.isInteger(height) && height >= 100 && height < 12000, "Unbounded proof height");
  const bounds = { x: 0, y: 0, width, height };
  if (height <= 1568) return { mode: "primary-full-page", bounds, rectangles: [] };
  const overlap = 64;
  const count = Math.ceil((height - overlap) / (1344 - overlap));
  assert.ok(count >= 2 && count <= 10, "Unbounded detail count");
  const frameHeight = Math.ceil((height + (count - 1) * overlap) / count);
  assert.ok(frameHeight >= 100 && frameHeight <= 1344);
  const step = (height - frameHeight) / (count - 1);
  const rectangles = Array.from({ length: count }, (_, index) => ({
    x: 0, y: Math.round(index * step), width, height: frameHeight,
  }));
  assert.equal(rectangles[0].y, 0);
  assert.equal(rectangles.at(-1).y + frameHeight, height);
  for (let index = 1; index < rectangles.length; index += 1) {
    assert.ok(rectangles[index].y > rectangles[index - 1].y);
    assert.ok(rectangles[index - 1].y + frameHeight - rectangles[index].y >= overlap, "Detail coverage gap");
  }
  return { mode: "complete-page-overlap", bounds, overlap_min_px: overlap, rectangles };
}

async function captureReadableDetails(page, output, primary, plan, verify) {
  const captures = [];
  for (const [index, rectangle] of plan.rectangles.entries()) {
    const file = primary.file.replace(/\.png$/, `-detail-${String(index + 1).padStart(2, "0")}.png`);
    await page.screenshot({ path: path.join(output, file), fullPage: true, clip: rectangle, animations: "disabled" });
    await verify();
    const image = pngMetadata(output, file);
    assert.equal(image.width, rectangle.width, "Chromium clipped or scaled the detail width");
    assert.equal(image.height, rectangle.height, "Chromium clipped or scaled the detail height");
    assert.ok(image.bytes <= 5 * 1024 * 1024, "Detail exceeds native proof image limit");
    captures.push({ ...image, part: index + 1, parts: plan.rectangles.length,
      document_rect: rectangle, capture_method: "direct-chromium-page-clip",
      primary_file: primary.file, primary_sha256: primary.sha256 });
    log("Captured readable detail: " + file);
  }
  return captures;
}


async function assertCaptureClean(page, blocked, errors) {
  assert.deepEqual(await page.evaluate(() => window.previewServiceCalls), [], "Visual preview must not call device/helper services");
  assert.deepEqual(blocked, [], "Preview attempted external networking after screenshot");
  assert.deepEqual(errors, [], "Real component/browser error after screenshot");
}

async function captureCard(page, output, descriptor, blocked, errors) {
  await page.evaluate(() => document.fonts.ready);
  await page.waitForTimeout(300);
  const baselineConditions = await baselineConditionProof(page, descriptor);
  let layout;
  for (let attempt = 0; attempt < 5; attempt += 1) {
    await page.evaluate(() => {
      const dashboard = document.querySelector("#dashboard");
      const scroller = dashboard.shadowRoot.querySelector(".scroller");
      if (!scroller) throw new Error("Official dashboard scroller was not rendered");
      const overhead = Math.max(0, dashboard.clientHeight - scroller.clientHeight);
      const height = Math.max(600, scroller.scrollHeight + overhead + 2);
      if (height >= 12000) throw new Error("Unexpected unbounded card height");
      dashboard.style.height = height + "px";
    });
    await page.waitForTimeout(150);
    layout = await page.evaluate(() => {
      const scroller = document.querySelector("#dashboard").shadowRoot.querySelector(".scroller");
      return { height: scroller.scrollHeight, viewport_height: scroller.clientHeight, width: innerWidth };
    });
    if (layout.height <= layout.viewport_height + 2) break;
  }
  assert.ok(layout.height < 12000, "Unexpected unbounded card height");
  assert.ok(layout.height <= layout.viewport_height + 2, "Nested dashboard scroller still clips the card");
  assert.equal(await page.locator("ha-embed-dashboard hui-error-card").count(), 0, "Lovelace configuration error");
  assert.equal(await page.locator("ha-embed-dashboard petkit-ble-card").count(), descriptor.baseline ? 0 : 1, "Unexpected custom-card presence for this comparison phase");
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 2), false, "Horizontal overflow");
  assert.deepEqual(await page.evaluate(() => window.previewServiceCalls), [], "Visual preview must not call device/helper services");
  assert.deepEqual(blocked, [], "Preview attempted external networking");
  assert.deepEqual(errors, [], "Real component/browser error");
  const filename = (descriptor.baseline ? "baseline-" : "") + [descriptor.viewport, descriptor.theme, descriptor.scenario, descriptor.expanded ? "expanded" : "default"].join("-") + ".png";
  await page.screenshot({ path: path.join(output, filename), fullPage: true, animations: "disabled" });
  const verify = () => assertCaptureClean(page, blocked, errors);
  await verify();
  const primary = pngMetadata(output, filename);
  assert.equal(primary.width, descriptor.viewport_width);
  const plan = detailFramePlan(primary);
  const details = await captureReadableDetails(page, output, primary, plan, verify);
  log("Captured component preview: " + filename);
  return { ...primary, ...descriptor, baseline_conditions: baselineConditions,
    measured_content_height: layout.height, measured_scroller_height: layout.viewport_height,
    detail_coverage: plan, detail_captures: details, proof_files: details.length ? details.map((image) => image.file) : [filename] };
}

async function expandCardDisclosures(page) {
  // Only disclosure UI is clicked. Source component tests verify action contracts.
  const disclosures = page.locator("petkit-ble-card details:not([open]) > summary");
  let opened = 0;
  while (await disclosures.count()) {
    await disclosures.first().click();
    opened += 1;
    assert.ok(opened <= 8, "Unexpected disclosure loop");
  }
  assert.ok(opened >= 1, "Expected real accessible card settings/diagnostics disclosures");
  await page.evaluate(() => { document.querySelector("#dashboard").style.height = "600px"; });
  return opened;
}

async function saveFailureDebug(page, output, descriptor, error, errors, blocked) {
  const debug = {
    kind: "failed-native-preview-debug", acceptance_eligible: false,
    production_eligible: false, descriptor, page_url: page.url(),
    original_error: String(error.stack || error),
    browser_errors: structuredClone(errors), blocked_requests: [...blocked],
    screenshot: null,
  };
  let observationsTimeout;
  try {
    debug.baseline_condition_requests = await Promise.race([
      page.evaluate(() => window.previewBaselineConditionRequests ?? []),
      new Promise((_, reject) => {
        observationsTimeout = setTimeout(() => reject(new Error("Failure-only page observations timed out after 10000 ms")), 10000);
      }),
    ]);
  } catch (diagnosticError) {
    debug.baseline_condition_read_error = String(diagnosticError);
  } finally { clearTimeout(observationsTimeout); }
  try {
    const file = "failure-debug.png";
    const target = path.join(output, file);
    await page.screenshot({ path: target, fullPage: true, animations: "disabled", timeout: 10000 });
    debug.screenshot = { file, sha256: sha256(fs.readFileSync(target)) };
  } catch (diagnosticError) {
    debug.screenshot_error = String(diagnosticError);
  }
  try {
    fs.writeFileSync(path.join(output, "failure-debug.json"), JSON.stringify(debug, null, 2) + "\n");
  } catch (diagnosticError) {
    process.stderr.write("Failure-only diagnostic metadata unavailable: " + String(diagnosticError) + "\n");
  }
}

async function captureCase(browser, origin, fixture, output, descriptor) {
  const context = await browser.newContext({
    viewport: { width: descriptor.viewport_width, height: 1000 },
    locale: "ru-RU", timezoneId: fixture.time_zone, colorScheme: descriptor.theme,
  });
  const blocked = [];
  const errors = [];
  await context.route("**/*", (route) => {
    if (new URL(route.request().url()).origin !== origin) {
      blocked.push(route.request().url()); return route.abort();
    }
    return route.continue();
  });
  await context.routeWebSocket("**", (socket) => { blocked.push("Unexpected WebSocket"); socket.close(); });
  const page = await context.newPage();
  page.setDefaultTimeout(45000);
  page.on("pageerror", (error) => errors.push(String(error)));
  page.on("console", (message) => { if (message.type() === "error") errors.push(message.text()); });
  page.on("response", (response) => { if (response.status() >= 400 && !response.url().endsWith("/favicon.ico")) errors.push("HTTP " + response.status() + " " + response.url()); });
  try {
    await page.clock.setFixedTime(new Date(fixture.observed_at));
    await page.goto(origin + "/?scenario=" + descriptor.scenario + "&theme=" + descriptor.theme + (descriptor.baseline ? "&comparison=before" : ""), { waitUntil: "domcontentloaded" });
    await page.waitForFunction(() => window.previewMounted && document.querySelector("#dashboard")?.config?.views?.length > 0);
    assert.deepEqual(await page.evaluate(() => document.querySelector("#dashboard").config.views.map((view) => view.path)), descriptor.baseline ? ["bedroom", "settings"] : ["bedroom"]);
    await page.locator(descriptor.baseline ? "ha-embed-dashboard hui-entities-card" : "petkit-ble-card ha-card").first().waitFor({ state: "visible" });
    const results = [await captureCard(page, output, { ...descriptor, expanded: false }, blocked, errors)];
    if (descriptor.scenario === "observed" && !descriptor.baseline) {
      const disclosures = await expandCardDisclosures(page);
      results.push(await captureCard(page, output, { ...descriptor, expanded: true, disclosures_opened: disclosures }, blocked, errors));
    }
    return results;
  } catch (error) {
    await saveFailureDebug(page, output, descriptor, error, errors, blocked);
    throw error;
  } finally {
    await context.close();
  }
}

async function capture(browser, origin, fixture, output) {
  const screenshots = [];
  for (const theme of ["light", "dark"]) {
    for (const size of [{ name: "mobile", width: 390 }, { name: "desktop", width: 1440 }]) {
      screenshots.push(...await captureCase(browser, origin, fixture, output, {
        viewport: size.name, viewport_width: size.width, theme, baseline: true,
        scenario: "observed", synthetic_scenario: false, view: "bedroom",
      }));
    }
  }
  for (const scenario of fixture.scenarios) {
    for (const theme of ["light", "dark"]) {
      for (const size of [{ name: "mobile", width: 390 }, { name: "desktop", width: 1440 }]) {
        screenshots.push(...await captureCase(browser, origin, fixture, output, {
          viewport: size.name, viewport_width: size.width, theme,
          scenario: scenario.id, synthetic_scenario: scenario.synthetic, view: "bedroom",
        }));
      }
    }
  }
  return screenshots;
}

async function main() {
  const { values } = parseArgs({ options: {
    "frontend-root": { type: "string" }, "integration-root": { type: "string" },
    snapshot: { type: "string" }, dashboard: { type: "string" }, output: { type: "string" },
  } });
  assert.ok(values["frontend-root"] && values["integration-root"] && values.snapshot && values.dashboard && values.output);
  const frontendRoot = path.resolve(values["frontend-root"]);
  const output = path.resolve(values.output);
  outputDirectory = output;
  fs.mkdirSync(output, { recursive: true });
  const dashboardBytes = fs.readFileSync(values.dashboard);
  const dashboard = dashboardBytes.toString();
  const { fixture, hash: fixtureHash } = loadFixture(values.snapshot, dashboard);
  const baseline = comparisonBaseline(fixture, output);
  const renderer = rendererMetadata(frontendRoot, output);
  const card = cardMetadata(path.resolve(values["integration-root"]), output);
  fs.writeFileSync(path.join(output, "dashboard-ui-petkit.yaml"), dashboardBytes);
  fs.copyFileSync(values.snapshot, path.join(output, "observed_states.json"));
  const served = new Map();
  const server = await startServer(frontendRoot, fixture, dashboard, card, baseline, served);
  const origin = "http://127.0.0.1:" + server.address().port;
  let browser;
  try {
    const { chromium } = require("playwright");
    browser = await chromium.launch({ headless: true, timeout: 30000 });
    const screenshots = await capture(browser, origin, fixture, output);
    const receipt = {
      kind: "actual-petkit-custom-card-component-preview",
      live_dashboard_screenshot: false, production_endpoint_used: false, production_token_used: false,
      observed_at: fixture.observed_at, registry_observed_at: fixture.registry_observed_at,
      evaluated_at: fixture.observed_at, clock: "Playwright fixed Date at the observed API capture time",
      rendered_at: new Date().toISOString(),
      home_assistant_version: fixture.home_assistant_version,
      installed_frontend_version: fixture.installed_frontend_version,
      preview_locale: fixture.preview_locale,
      renderer, card: card.metadata, dashboard_sha256: sha256(dashboardBytes), fixture_sha256: fixtureHash,
      git_commit: execFileSync("git", ["rev-parse", "HEAD"], { encoding: "utf8" }).trim(),
      observed_entity_count: fixture.entities.length,
      non_observed_preview_inputs: fixture.preview_inputs,
      scenarios: fixture.scenarios,
      registry_fixture_api: "Official public provider.hass.updateHass/updateStates with observed display registry fields and timestamps",
      comparison_baseline: baseline.metadata,
      comparison_pairs: screenshots.filter((shot) => shot.baseline).map((before) => ({
        viewport: before.viewport, theme: before.theme, before: before.file,
        after: screenshots.find((shot) => !shot.baseline && shot.scenario === "observed" && !shot.expanded && shot.viewport === before.viewport && shot.theme === before.theme).file,
      })),
      history_verified: false, more_info_verified: false, device_actions_exercised: false,
      service_calls: 0,
      proof_selection: {
        before: screenshots.filter((shot) => shot.baseline).flatMap((shot) => shot.proof_files),
        after: screenshots.filter((shot) => !shot.baseline).flatMap((shot) => shot.proof_files),
        method: "Original primary images retained; long pages use complete overlapping direct Chromium frames",
      },
      served_local_assets: [...served.values()].sort((a, b) => a.path.localeCompare(b.path)), screenshots,
    };
    fs.writeFileSync(path.join(output, "receipt.json"), JSON.stringify(receipt, null, 2) + "\n");
    log("DONE actual custom-card component preview: " + output + "; log: " + logPath);
  } finally {
    if (browser) await browser.close();
    await new Promise((resolve) => server.close(resolve));
    fs.copyFileSync(logPath, path.join(output, "execution.log"));
  }
}

main().catch((error) => {
  log("FAILED " + error.stack + "; log: " + logPath);
  if (outputDirectory && fs.existsSync(outputDirectory)) fs.copyFileSync(logPath, path.join(outputDirectory, "execution.log"));
  process.exitCode = 1;
});
