// SPDX-License-Identifier: MIT
// Real Chromium component checks in GitHub Actions. No live HA or radar connection.
'use strict';
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { parseArgs } = require('node:util');

const started = Date.now();
const logDirectory = fs.mkdtempSync('/tmp/radar-card-ci-');
fs.chmodSync(logDirectory, 0o700);
const logPath = path.join(logDirectory, 'execution.log');
fs.writeFileSync(logPath, '', { mode: 0o600 });
function log(message) {
  const line = `${new Date().toISOString()} ${message}\n`;
  process.stdout.write(line);
  fs.appendFileSync(logPath, line);
}
log(`Starting radar component checks; log=${logPath}`);
const sha256 = (data) => crypto.createHash('sha256').update(data).digest('hex');
const checks = [];
let outputDirectory;
function passed(name) { checks.push(name); log(`Passed: ${name}`); }

function pageHTML() {
  return `<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Radar card — CI component check</title>
<style>
body{margin:0;padding:18px;background:#eef3f5;color:#192b35;font:14px Arial,sans-serif}
main{max-width:1120px;margin:auto}.receipt{font-size:12px;line-height:1.5;color:#526773;margin:0 0 16px}
radar-tuning-card{display:block;--ha-card-background:#fff;--card-background-color:#fff;--primary-text-color:#192b35;--secondary-text-color:#586c77;--divider-color:#dfe6e9;--primary-color:#007d91}
@media(max-width:600px){body{padding:12px}}
</style></head><body><main><p class="receipt">Компонентная проверка CI · пустой набор состояний HA.
Это не снимок работающего Home Assistant. Радар не подключён; измерения не имитируются.</p><div id="mount"></div></main>
<script type="module">
import '/www/radar-tuning/radar-tuning-card.js';
import { createFixture } from '/tests/radar_tuning/fixtures.mjs';
window.mountRadar = (options = {}) => {
  const fixture = createFixture({prefix: options.prefix ?? 'browser_radar'});
  if (options.empty) fixture.hass.states = {};
  const card = document.createElement('radar-tuning-card');
  const config = {type: 'custom:radar-tuning-card', title: 'Туалет', bindings: fixture.bindings};
  if (options.profile) config.profile = options.profile;
  card.setConfig(config);
  const service = fixture.hass.callService;
  fixture.hass.callService = async (...args) => {
    const result = await service(...args);
    card.hass = {...fixture.hass};
    return result;
  };
  const publish = () => { card.hass = {...fixture.hass}; };
  publish();
  document.querySelector('#mount').replaceChildren(card);
  // Native HA supplies this display behavior; its application shell is absent here.
  const shellStyle = document.createElement('style');
  shellStyle.textContent = 'ha-card{display:block}';
  card.shadowRoot.append(shellStyle);
  window.radarTest = {fixture, card, publish};
};
window.componentReady = true;
</script></body></html>`;
}

async function startServer(root) {
  const routes = new Map([
    ['/www/radar-tuning/radar-tuning-card.js', ['www/radar-tuning/radar-tuning-card.js', 'text/javascript']],
    ['/www/radar-tuning/profile.mjs', ['www/radar-tuning/profile.mjs', 'text/javascript']],
    ['/www/radar-tuning/radar-tuning-card.css', ['www/radar-tuning/radar-tuning-card.css', 'text/css']],
    ['/www/radar-tuning/vendor/apollo-radar-tuning-2.4.2.js', ['www/radar-tuning/vendor/apollo-radar-tuning-2.4.2.js', 'text/javascript']],
    ['/tests/radar_tuning/fixtures.mjs', ['tests/radar_tuning/fixtures.mjs', 'text/javascript']],
  ]);
  const server = http.createServer((request, response) => {
    const pathname = new URL(request.url, 'http://127.0.0.1').pathname;
    if (pathname === '/favicon.ico') { response.writeHead(204); response.end(); return; }
    if (pathname === '/') {
      response.writeHead(200, {'content-type': 'text/html; charset=utf-8'});
      response.end(pageHTML()); return;
    }
    const asset = routes.get(pathname);
    if (!asset) { response.writeHead(404); response.end('Not found'); return; }
    try {
      const bytes = fs.readFileSync(path.join(root, asset[0]));
      response.writeHead(200, {'content-type': `${asset[1]}; charset=utf-8`});
      response.end(bytes);
    } catch {
      response.writeHead(500); response.end('Fixture asset unavailable');
    }
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject); server.listen(0, '127.0.0.1', resolve);
  });
  return { server, origin: `http://127.0.0.1:${server.address().port}` };
}

async function mount(page, options = {}) {
  await page.evaluate((settings) => window.mountRadar(settings), options);
  await page.locator('radar-tuning-card h1').waitFor();
  await page.waitForFunction(() => Boolean(window.radarTest.card.shadowRoot.querySelector('link[rel="stylesheet"]').sheet));
  await page.evaluate(async () => { await document.fonts.ready; });
}

async function verifyUnavailable(page, output) {
  await mount(page, {empty: true});
  assert.equal(await page.locator('radar-tuning-card h1').innerText(), 'Нет данных');
  assert.deepEqual(await page.locator('radar-tuning-card .metrics .value').allTextContents(), ['—', '—', '—', '—']);
  assert.equal(await page.locator('radar-tuning-card tr[data-gate]').count(), 9);
  assert.equal(await page.locator('radar-tuning-card apollo-radar-distance-card, radar-tuning-card apollo-radar-gate-energy-card').count(), 0);
  await page.locator('radar-tuning-card summary').click();
  const controls = page.locator('radar-tuning-card input:visible, radar-tuning-card select:visible, radar-tuning-card button:visible');
  assert.ok(await controls.count() >= 27);
  for (const control of await controls.all()) assert.equal(await control.isDisabled(), true);
  assert.equal(await page.evaluate(() => window.radarTest.fixture.calls.length), 0);
  await page.evaluate(() => { window.radarTest.publish(); window.radarTest.publish(); });
  assert.equal(await page.evaluate(() => window.radarTest.fixture.calls.length), 0);
  const screenshots = [];
  for (const viewport of [{name: 'unavailable-desktop', width: 1180}, {name: 'unavailable-mobile', width: 390}]) {
    await page.setViewportSize({width: viewport.width, height: 1000});
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1), 'The page must not overflow horizontally');
    const filename = `${viewport.name}.png`;
    await page.screenshot({path: path.join(output, filename), fullPage: true});
    screenshots.push({file: filename, sha256: sha256(fs.readFileSync(path.join(output, filename)))});
  }
  passed('Unavailable state: no measurements, all nine gates, disabled write controls, zero services');
  return screenshots;
}

async function verifyFocusedDraft(page) {
  await mount(page, {prefix: 'browser_focused'});
  await page.locator('radar-tuning-card summary').click();
  const edited = page.locator('radar-tuning-card [data-field="timeout:"]');
  assert.equal(await edited.inputValue(), '5.0');
  await edited.focus();
  await edited.press('ControlOrMeta+A');
  await edited.press('Backspace');
  await edited.pressSequentially('5');
  await page.evaluate(() => {
    const {fixture, publish} = window.radarTest;
    fixture.set('moving_energy', 17);
    publish();
  });
  assert.equal(await edited.inputValue(), '5');
  assert.deepEqual(await page.evaluate(() => [...window.radarTest.card._dirty.keys()]), ['timeout:']);
  await edited.pressSequentially('0');
  assert.equal(await edited.inputValue(), '50');
  assert.equal(await page.evaluate(() => window.radarTest.fixture.calls.length), 0);
  passed('Incremental numeric input survives HA float formatting and a telemetry update between keystrokes');
}

async function verifyDraftMerge(page) {
  await mount(page, {prefix: 'browser_merge'});
  await page.locator('radar-tuning-card summary').click();
  const edited = page.locator('radar-tuning-card [data-field="moving_thresholds:0"]');
  await edited.fill('55');
  await page.evaluate(() => {
    const {fixture, publish} = window.radarTest;
    fixture.set('moving_energy', 17);
    fixture.set(fixture.bindings.moving_thresholds[1], 60);
    publish();
  });
  assert.equal(await edited.inputValue(), '55');
  assert.equal(await page.locator('radar-tuning-card [data-field="moving_thresholds:1"]').inputValue(), '60.0');
  assert.equal(await page.evaluate(() => window.radarTest.fixture.calls.length), 0);
  const result = await page.evaluate(() => window.radarTest.card._applyDraft());
  assert.equal(result.status, 'matched');
  assert.equal(result.hardwareConfirmed, false);
  const observed = await page.evaluate(() => {
    const {fixture} = window.radarTest;
    return {writes: fixture.calls.filter((call) => call.domain === 'number').map((call) => call.data),
      editedId: fixture.bindings.moving_thresholds[0], partner: fixture.hass.states[fixture.bindings.moving_thresholds[1]].state};
  });
  assert.deepEqual(observed.writes, [{entity_id: observed.editedId, value: 55}]);
  assert.equal(observed.partner, '60.0');
  assert.match(await page.locator('radar-tuning-card .status').innerText(), /не доказывает ответ оборудования/);
  passed('Manual drafts survive HA updates and merge untouched externally changed gates');
}

async function verifyEditedConflict(page) {
  await mount(page, {prefix: 'browser_conflict'});
  await page.locator('radar-tuning-card summary').click();
  const edited = page.locator('radar-tuning-card [data-field="moving_thresholds:0"]');
  await edited.fill('55');
  await page.evaluate(() => {
    const {fixture, publish} = window.radarTest;
    fixture.set(fixture.bindings.moving_thresholds[0], 57); publish();
  });
  await page.evaluate(() => window.radarTest.card._applyDraft());
  assert.equal(await page.evaluate(() => window.radarTest.fixture.calls.length), 0);
  assert.equal(await edited.inputValue(), '55');
  assert.match(await page.locator('radar-tuning-card .status').innerText(), /Текущее значение редактируемого параметра изменилось/);
  passed('An external change to an edited field stops Apply before any service');
}

async function verifyPartialDraftRetry(page) {
  await mount(page, {prefix: 'browser_partial_retry'});
  await page.locator('radar-tuning-card summary').click();
  await page.locator('radar-tuning-card [data-field="timeout:"]').fill('6');
  const unsent = page.locator('radar-tuning-card [data-field="moving_thresholds:3"]');
  await unsent.fill('25');
  await page.evaluate(() => {
    const {fixture, publish} = window.radarTest;
    const service = fixture.hass.callService;
    let failOnce = true;
    fixture.hass.callService = async (domain, action, data, ...rest) => {
      if (failOnce && data.entity_id === fixture.bindings.moving_thresholds[3]) {
        failOnce = false;
        throw new Error('CI native service rejected');
      }
      return service(domain, action, data, ...rest);
    };
    publish();
  });
  await page.evaluate(() => window.radarTest.card._applyDraft());
  assert.match(await page.locator('radar-tuning-card .status').innerText(), /CI native service rejected/);
  assert.equal(await unsent.inputValue(), '25');
  assert.deepEqual(await page.evaluate(() => [...window.radarTest.card._dirty.keys()]), ['moving_thresholds:3']);
  assert.equal(await page.locator('radar-tuning-card .current.conflict').count(), 0);
  await page.evaluate(() => {
    const {fixture, publish} = window.radarTest;
    fixture.set(fixture.bindings.moving_thresholds[4], 23);
    publish();
  });
  const result = await page.evaluate(() => window.radarTest.card._applyDraft());
  assert.equal(result.status, 'matched');
  const actual = await page.evaluate(() => {
    const {fixture} = window.radarTest;
    return {writes: fixture.calls.filter((call) => call.domain === 'number').map((call) => call.data),
      timeoutId: fixture.bindings.timeout, gateId: fixture.bindings.moving_thresholds[3],
      untouched: fixture.hass.states[fixture.bindings.moving_thresholds[4]].state};
  });
  assert.deepEqual(actual.writes, [{entity_id: actual.timeoutId, value: 6}, {entity_id: actual.gateId, value: 25}]);
  assert.equal(actual.untouched, '23.0');
  passed('A partial Apply keeps unsent drafts, recognizes completed fields, and retries without overwriting untouched gates');
}

async function verifyYamlAuthority(page) {
  await mount(page, {prefix: 'browser_yaml', profile: {name: 'CI explicit profile', values: {timeout: 6}}});
  await page.evaluate(() => { window.radarTest.publish(); window.radarTest.publish(); });
  assert.equal(await page.evaluate(() => window.radarTest.fixture.calls.length), 0);
  await page.getByRole('button', {name: 'Показать текущий YAML', exact: true}).click();
  const currentYaml = await page.getByRole('textbox', {name: 'Текущие параметры в YAML'}).inputValue();
  assert.match(currentYaml, /timeout: 5\b/);
  assert.doesNotMatch(currentYaml, /timeout: 6\b/);
  assert.equal(await page.evaluate(() => window.radarTest.fixture.calls.length), 0);
  await page.getByRole('button', {name: 'Применить YAML-профиль', exact: true}).click();
  await page.waitForFunction(() => !window.radarTest.card._busy && window.radarTest.fixture.calls.length === 2);
  assert.equal(await page.evaluate(() => window.radarTest.fixture.hass.states[window.radarTest.fixture.bindings.timeout].state), '6.0');
  assert.match(await page.locator('radar-tuning-card .status').innerText(), /Значения в HA совпали/);
  passed('Configured YAML never applies on load; export reads native values; explicit Apply writes');
}

async function verifyTelemetryGuards(page) {
  await mount(page, {prefix: 'browser_health'});
  await page.evaluate(() => {
    const {fixture, publish} = window.radarTest;
    fixture.set('engineering_mode', true);
    fixture.set('moving_target', true); fixture.set('still_target', true); publish();
  });
  assert.equal(await page.locator('radar-tuning-card apollo-radar-gate-energy-card').count(), 1);
  assert.deepEqual((await page.locator('radar-tuning-card .metrics .value').allTextContents()).slice(0, 2), ['12 cm', '12 cm']);
  assert.equal(await page.locator('radar-tuning-card tr[data-gate="1"] .gate-range').textContent(), '≈ 0,75 м');
  assert.equal(await page.locator('radar-tuning-card tr[data-gate="8"] .gate-range').textContent(), '≈ 6 м');
  await page.evaluate(() => {
    const {fixture, publish} = window.radarTest;
    delete fixture.hass.states[fixture.bindings.moving_target];
    fixture.set('still_target', 'unknown'); fixture.set('distance_resolution', '0.2m'); publish();
  });
  assert.deepEqual((await page.locator('radar-tuning-card .metrics .value').allTextContents()).slice(0, 2), ['—', '—']);
  assert.equal(await page.locator('radar-tuning-card tr[data-gate="1"] .gate-range').textContent(), '≈ 0,2 м');
  assert.equal(await page.locator('radar-tuning-card tr[data-gate="8"] .gate-range').textContent(), '≈ 1,6 м');
  passed('Distance metrics require an active corresponding target; gate labels follow nominal resolution');
  await page.evaluate(() => {
    const {fixture, publish} = window.radarTest;
    fixture.set('moving_target', true); fixture.set('still_target', true);
    delete fixture.hass.states[fixture.bindings.still_energies[8]]; publish();
  });
  assert.equal(await page.locator('radar-tuning-card apollo-radar-gate-energy-card').count(), 0);
  assert.equal(await page.locator('radar-tuning-card tr[data-gate]').count(), 9);
  await page.evaluate(() => {
    const {fixture, publish} = window.radarTest;
    fixture.set('distance_resolution', 'unknown'); publish();
  });
  assert.equal(await page.locator('radar-tuning-card apollo-radar-distance-card').count(), 0);
  await page.evaluate(() => { window.radarTest.fixture.set('health', false); window.radarTest.publish(); });
  assert.deepEqual(await page.locator('radar-tuning-card .metrics .value').allTextContents(), ['—', '—', '—', '—']);
  assert.ok((await page.locator('radar-tuning-card td.energy').allTextContents()).every((value) => value === '—'));
  assert.equal(await page.evaluate(() => window.radarTest.fixture.calls.length), 0);
  passed('Missing ninth gate, unknown resolution and unhealthy cached telemetry are never drawn as valid');
}

async function main() {
  assert.equal(process.env.GITHUB_ACTIONS, 'true', 'Run this browser check in the configured GitHub Actions workflow');
  const {values} = parseArgs({options: {output: {type: 'string'}}});
  assert.ok(values.output, '--output is required');
  const output = path.resolve(values.output);
  fs.mkdirSync(output, {recursive: true, mode: 0o700});
  outputDirectory = output;
  const root = path.resolve(__dirname, '../..');
  const {server, origin} = await startServer(root);
  let browser;
  try {
    const {chromium} = require('playwright');
    browser = await chromium.launch({headless: true, timeout: 30000});
    const page = await browser.newPage({viewport: {width: 1180, height: 1000}, locale: 'ru-RU', timezoneId: 'Europe/Belgrade'});
    page.setDefaultTimeout(15000);
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    await page.route('**/*', (route) => new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
    await page.goto(origin, {waitUntil: 'networkidle'});
    await page.waitForFunction(() => window.componentReady === true);
    const screenshots = await verifyUnavailable(page, output);
    await verifyFocusedDraft(page);
    await verifyDraftMerge(page);
    await verifyEditedConflict(page);
    await verifyPartialDraftRetry(page);
    await verifyYamlAuthority(page);
    await verifyTelemetryGuards(page);
    assert.deepEqual(errors, [], 'The component must not raise uncaught browser errors');
    passed('No uncaught Chromium errors');
    const receipt = {
      kind: 'ci-component-check', live_dashboard_screenshot: false, real_radar_connected: false,
      screenshots_use: 'Empty HA states only; no generated telemetry',
      behavior_tests_use_synthetic_states: true,
      ha_shell: 'Native ha-card display:block shim; actual application shell is not loaded',
      rendered_at: new Date().toISOString(),
      git_commit: execFileSync('git', ['rev-parse', 'HEAD'], {cwd: root, encoding: 'utf8'}).trim(),
      card_sha256: sha256(fs.readFileSync(path.join(root, 'www/radar-tuning/radar-tuning-card.js'))),
      upstream_commit: 'c5ea185d1473b2127bb3ed20dd71d0799ed8302c', checks, screenshots,
    };
    fs.writeFileSync(path.join(output, 'receipt.json'), `${JSON.stringify(receipt, null, 2)}\n`, {mode: 0o600});
    log(`Completed ${checks.length} Chromium component checks; output=${output}`);
  } finally {
    if (browser) await browser.close();
    await new Promise((resolve) => server.close(resolve));
    log(`Finished after ${Date.now() - started}ms; log=${logPath}`);
    fs.copyFileSync(logPath, path.join(output, 'execution.log'));
  }
}
main().catch((error) => {
  log(`Failed rc=1: ${error.stack}; log=${logPath}`);
  if (outputDirectory) fs.copyFileSync(logPath, path.join(outputDirectory, 'execution.log'));
  process.exitCode = 1;
});
