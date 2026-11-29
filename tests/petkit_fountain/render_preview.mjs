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

function loadFixture(filename, dashboard) {
  const bytes = fs.readFileSync(filename);
  const fixture = JSON.parse(bytes);
  assert.equal(fixture.schema, "petkit-fountain-observed-state/v1");
  assert.equal(fixture.source, "Home Assistant REST API");
  assert.equal(fixture.home_assistant_version, "2026.9.3");
  assert.equal(fixture.installed_frontend_version, "20260826.7");
  const observed = Date.parse(fixture.observed_at);
  assert.ok(Number.isFinite(observed) && observed <= Date.now() + 60000);
  new Intl.DateTimeFormat("en-US", { timeZone: fixture.time_zone }).format(observed);
  assert.ok(Array.isArray(fixture.entities) && fixture.entities.length > 0);
  assert.equal(fixture.preview_inputs.length, 2);
  for (const entity of fixture.entities) {
    assert.match(entity.entity_id, /^(?:sensor|binary_sensor|switch|number|select|button)\.petkit_ctw3_100_[a-z0-9_]+$/);
    assert.equal(typeof entity.state, "string");
    for (const name of Object.keys(entity.attributes)) {
      assert.ok(attributesAllowed.has(name), `Unexpected observed attribute: ${name}`);
    }
  }
  for (const entity of fixture.preview_inputs) {
    assert.ok(["binary_sensor.petkit_fountain_connected", "input_boolean.petkit_fountain_voice"].includes(entity.entity_id));
    assert.equal(entity.observed, false);
    assert.equal(entity.state, "on");
    assert.ok(typeof entity.basis === "string" && entity.basis.length > 20);
  }
  const entities = [...fixture.entities, ...fixture.preview_inputs].map(
    ({ entity_id, state, attributes }) => ({ entity_id, state, attributes }),
  );
  const ids = new Set(entities.map((entity) => entity.entity_id));
  assert.equal(ids.size, entities.length, "Duplicate fixture entity");
  const referenced = new Set(dashboard.match(/\b(?:sensor|binary_sensor|switch|number|select|button|input_boolean)\.petkit[a-z0-9_]+/g));
  for (const entityId of referenced) assert.ok(ids.has(entityId), `Missing fixture for ${entityId}`);
  // The embed provider supplies mock history, which must never become visual evidence.
  assert.ok(!/^\s*(?:-\s*)?type:\s*(?:history-graph|statistics-graph|statistic|energy-[a-z-]+)\s*$/m.test(dashboard), "History/energy cards need separately observed fixtures and are outside this preview");
  return { fixture, entities, hash: sha256(bytes) };
}

function rendererMetadata(frontendRoot, output) {
  const checkout = path.resolve(frontendRoot, "../..");
  const commit = execFileSync("git", ["-C", checkout, "rev-parse", "HEAD"], { encoding: "utf8" }).trim();
  assert.equal(commit, FRONTEND_COMMIT, "Unexpected official frontend source");
  const wrapper = fs.readFileSync(path.join(frontendRoot, "embed.js"));
  const manifestBytes = fs.readFileSync(path.join(frontendRoot, "frontend_latest", "manifest.json"));
  const manifest = JSON.parse(manifestBytes);
  assert.equal(typeof manifest["embed.js"], "string");
  const imported = wrapper.toString().match(/\bimport\s+["']([^"']+)["']/)?.[1];
  assert.ok(imported, "Official embed wrapper must import a compiled entry");
  const entryUrl = new URL(imported, "http://127.0.0.1/embed.js");
  assert.equal(entryUrl.origin, "http://127.0.0.1", "The renderer must use local built assets");
  const entryPath = path.resolve(frontendRoot, `.${entryUrl.pathname}`);
  assert.ok(entryPath.startsWith(frontendRoot + path.sep));
  assert.equal(path.basename(manifest["embed.js"]), path.basename(entryPath));
  const entry = fs.readFileSync(entryPath);
  fs.writeFileSync(path.join(output, "renderer-embed.js"), wrapper);
  fs.writeFileSync(path.join(output, "renderer-manifest.json"), manifestBytes);
  return {
    repository: "https://github.com/home-assistant/frontend",
    source_commit: commit,
    build_target: "IS_TEST=true gulp build-demo-e2e",
    translations: "English only; no optional translation token supplied",
    embed_wrapper_sha256: sha256(wrapper),
    manifest_sha256: sha256(manifestBytes),
    compiled_entry: path.relative(frontendRoot, entryPath),
    compiled_entry_sha256: sha256(entry),
    newer_than_installed_frontend: true,
  };
}

function pageHTML(fixture) {
  const details = `Observed API states: ${fixture.observed_at}. Official frontend source ${FRONTEND_COMMIT.slice(0, 12)}; installed frontend ${fixture.installed_frontend_version}.`;
  return `<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Поилка — native component preview</title>
<style>html,body{margin:0;background:#fafafa;color:#212121;font-family:Arial,sans-serif}header{padding:12px 16px;border-bottom:1px solid #ddd}h1{font-size:18px;margin:0 0 6px}p{font-size:12px;line-height:1.4;margin:4px 0;overflow-wrap:anywhere}ha-embed-provider,ha-embed-dashboard{display:block}ha-embed-dashboard{height:600px}</style>
<script type="module" src="/embed.js"></script></head><body>
<header><h1>Поилка в спальне — предпросмотр нативных карточек</h1>
<p>${details}</p><p>Mock backend; не снимок живой HA. Связь вычислена из наблюдённых данных; голосовой helper задан как планируемый «включён». История, more-info и действия устройств здесь не проверяются.</p></header>
<main id="preview"></main><script type="module">
await Promise.all([customElements.whenDefined("ha-embed-provider"),customElements.whenDefined("ha-embed-dashboard")]);
const [entities,yaml]=await Promise.all([fetch("/fixture.json").then(r=>r.json()),fetch("/dashboard.yaml").then(r=>r.text())]);
const provider=document.createElement("ha-embed-provider");provider.id="provider";provider.setAttribute("color-scheme","light");
const stateScript=document.createElement("script");stateScript.type="application/json";stateScript.textContent=JSON.stringify(entities);provider.append(stateScript);
const dashboard=document.createElement("ha-embed-dashboard");dashboard.id="dashboard";
const configScript=document.createElement("script");configScript.type="text/yaml";configScript.textContent=yaml;dashboard.append(configScript);provider.append(dashboard);
document.querySelector("#preview").append(provider);window.previewMounted=true;
</script></body></html>`;
}

function startServer(frontendRoot, fixture, entities, dashboard, served) {
  const mime = { ".js": "text/javascript", ".json": "application/json", ".css": "text/css", ".html": "text/html", ".svg": "image/svg+xml", ".png": "image/png", ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf" };
  const server = http.createServer((request, response) => {
    const pathname = decodeURIComponent(new URL(request.url, "http://localhost").pathname);
    if (pathname === "/") {
      response.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
      response.end(pageHTML(fixture));
      return;
    }
    if (pathname === "/fixture.json" || pathname === "/dashboard.yaml") {
      response.writeHead(200, { "Content-Type": pathname.endsWith("json") ? "application/json" : "text/yaml" });
      response.end(pathname.endsWith("json") ? JSON.stringify(entities) : dashboard);
      return;
    }
    const filename = path.resolve(frontendRoot, `.${pathname}`);
    if (!filename.startsWith(frontendRoot + path.sep) || !fs.existsSync(filename) || !fs.statSync(filename).isFile()) {
      response.writeHead(404); response.end("Not found"); return;
    }
    const bytes = fs.readFileSync(filename);
    served.set(pathname, { path: pathname, bytes: bytes.length, sha256: sha256(bytes) });
    response.writeHead(200, { "Content-Type": mime[path.extname(filename)] || "application/octet-stream" });
    response.end(bytes);
  });
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => resolve(server));
  });
}

async function capture(browser, origin, fixture, output) {
  const screenshots = [];
  for (const size of [{ name: "desktop", width: 1440 }, { name: "mobile", width: 390 }]) {
    const context = await browser.newContext({ viewport: { width: size.width, height: 1000 }, locale: "en-US", timezoneId: fixture.time_zone, colorScheme: "light" });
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
    page.on("response", (response) => { if (response.status() >= 400 && !response.url().endsWith("/favicon.ico")) errors.push(`HTTP ${response.status()} ${response.url()}`); });
    try {
      await page.clock.setFixedTime(new Date(fixture.observed_at));
      await page.goto(origin, { waitUntil: "domcontentloaded" });
      await page.waitForFunction(() => window.previewMounted && document.querySelector("#dashboard")?.config?.views?.length === 2);
      const paths = await page.evaluate(() => document.querySelector("#dashboard").config.views.map((view) => view.path));
      assert.deepEqual(paths, ["bedroom", "settings"]);
      for (const view of paths) {
        await page.evaluate((view) => { const dashboard = document.querySelector("#dashboard"); dashboard.style.height = "600px"; dashboard.view = view; }, view);
        await page.locator("ha-embed-dashboard hui-root hui-entities-card ha-card").first().waitFor({ state: "visible" });
        await page.evaluate(() => document.fonts.ready);
        await page.waitForTimeout(500);
        const layout = await page.evaluate(() => {
          const dashboard = document.querySelector("#dashboard");
          const scroller = dashboard.shadowRoot.querySelector(".scroller");
          if (!scroller) throw new Error("Official dashboard scroller was not rendered");
          dashboard.style.height = `${Math.max(600, scroller.scrollHeight) + 2}px`;
          return { height: scroller.scrollHeight, width: window.innerWidth };
        });
        await page.waitForTimeout(200);
        assert.equal(await page.locator("ha-embed-dashboard hui-error-card").count(), 0, "Native card configuration/entity error");
        assert.ok(await page.locator("ha-embed-dashboard hui-entities-card ha-card").count() >= 3, "Native entity cards were not rendered");
        const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 2);
        assert.equal(overflow, false, `Horizontal overflow at ${size.name}/${view}`);
        assert.deepEqual(blocked, [], "Preview attempted external networking");
        assert.deepEqual(errors, [], "Native renderer/browser error");
        const filename = `${size.name}-${view}.png`;
        await page.screenshot({ path: path.join(output, filename), fullPage: true, animations: "disabled" });
        screenshots.push({ file: filename, viewport_width: size.width, view, measured_content_height: layout.height, sha256: sha256(fs.readFileSync(path.join(output, filename))) });
        log(`Captured official native cards: ${filename}`);
      }
    } finally {
      await context.close();
    }
  }
  return screenshots;
}

async function main() {
  const { values } = parseArgs({ options: { "frontend-root": { type: "string" }, snapshot: { type: "string" }, dashboard: { type: "string" }, output: { type: "string" } } });
  assert.ok(values["frontend-root"] && values.snapshot && values.dashboard && values.output);
  const frontendRoot = path.resolve(values["frontend-root"]);
  const output = path.resolve(values.output);
  outputDirectory = output;
  fs.mkdirSync(output, { recursive: true });
  const dashboardBytes = fs.readFileSync(values.dashboard);
  const dashboard = dashboardBytes.toString();
  const { fixture, entities, hash: fixtureHash } = loadFixture(values.snapshot, dashboard);
  const renderer = rendererMetadata(frontendRoot, output);
  const served = new Map();
  const server = await startServer(frontendRoot, fixture, entities, dashboard, served);
  const origin = `http://127.0.0.1:${server.address().port}`;
  let browser;
  try {
    const { chromium } = require("playwright");
    browser = await chromium.launch({ headless: true, timeout: 30000 });
    const screenshots = await capture(browser, origin, fixture, output);
    const receipt = {
      kind: "official-native-ha-component-preview", live_dashboard_screenshot: false,
      production_endpoint_used: false, production_token_used: false,
      observed_at: fixture.observed_at, evaluated_at: fixture.observed_at,
      clock: "Playwright fixed Date at the observed API capture time",
      rendered_at: new Date().toISOString(),
      home_assistant_version: fixture.home_assistant_version,
      installed_frontend_version: fixture.installed_frontend_version,
      renderer, dashboard_sha256: sha256(dashboardBytes), fixture_sha256: fixtureHash,
      git_commit: execFileSync("git", ["rev-parse", "HEAD"], { encoding: "utf8" }).trim(),
      observed_entity_count: fixture.entities.length, non_observed_preview_inputs: fixture.preview_inputs,
      history_verified: false, more_info_verified: false, device_actions_exercised: false,
      served_local_assets: [...served.values()].sort((a, b) => a.path.localeCompare(b.path)), screenshots,
    };
    fs.writeFileSync(path.join(output, "receipt.json"), JSON.stringify(receipt, null, 2) + "\n");
    log(`DONE component preview: ${output}; log: ${logPath}`);
  } finally {
    if (browser) await browser.close();
    await new Promise((resolve) => server.close(resolve));
    fs.copyFileSync(logPath, path.join(output, "execution.log"));
  }
}

main().catch((error) => {
  log(`FAILED ${error.stack}; log: ${logPath}`);
  if (outputDirectory && fs.existsSync(outputDirectory)) {
    fs.copyFileSync(logPath, path.join(outputDirectory, "execution.log"));
  }
  process.exitCode = 1;
});
