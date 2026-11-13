/**
 * Real Chromium component proof of the published living-room card.
 * The HA shell/state/service boundary is a fixture; no HA endpoint is accessed.
 * Run only in established CI or RunPod (see the owner's AGENTS.md).
 */
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL, fileURLToPath } from "node:url";

assert.ok(process.env.LIVING_ROOM_PLAYWRIGHT_MODULE, "Set the Playwright module path");
const { chromium } = await import(pathToFileURL(process.env.LIVING_ROOM_PLAYWRIGHT_MODULE).href);
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const sourcePath = process.env.LIVING_ROOM_CARD_SOURCE ||
  path.join(root, "www/living-room-controls/living-room-controls-card.js");
const source = fs.readFileSync(sourcePath, "utf8");
const sourceSha = crypto.createHash("sha256").update(source).digest("hex");
if (process.env.LIVING_ROOM_PUBLISHED_SHA) {
  assert.equal(sourceSha, process.env.LIVING_ROOM_PUBLISHED_SHA,
    "The browser proof must execute the exact published card bytes");
}
const output = path.resolve(process.env.LIVING_ROOM_BROWSER_OUTPUT || "/tmp/living-room-browser-proof");
fs.mkdirSync(output, { recursive: true });
const results = [];
const browser = await chromium.launch({ headless: true });
const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
await context.route("**/*", route => route.abort()); // Hardware/network isolation.
await context.tracing.start({ screenshots: true, snapshots: true, sources: true });
const page = await context.newPage();
const errors = [];
page.on("pageerror", e => errors.push(String(e)));
const E = {
  tv: "media_player.ue48j5500_ue48j5500",
  samsung: "media_player.ue48j5500_ue48j5500_network",
  samsungRemote: "remote.ue48j5500_ue48j5500",
  android: "media_player.televizor", androidRemote: "remote.televizor",
  cast: "media_player.gostinaia_2", projector: "media_player.projector",
  kodi: "media_player.home", ir: "remote.ekf_connect_ir", ma: "media_player.ma_fixture",
};
const presets = ["tv_power", "projector_power", "chromecast", "kodi", "samsung", "projector"];
const card = preset => page.locator("#card-" + preset);
const button = (preset, text) => card(preset).getByRole("button", { name: new RegExp("^" + text + "(?: —|$)") });
const calls = () => page.evaluate(() => window.calls);
const record = (name, extra = {}) => results.push({ name, result: "PASS", ...extra });
const hostHtml = `<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<style>
body{font:15px system-ui;margin:20px;background:#111;color:#eee;--primary-text-color:#eee;--secondary-text-color:#aaa;--secondary-background-color:#252525;--divider-color:#444;--primary-color:#00b6df}
h1{font-size:22px;margin:0 0 8px}.scope{color:#bbb;margin:0 0 16px;font-size:13px}
main{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}
ha-card{display:block;background:#1b1b1b;border:1px solid #333;border-radius:14px}
ha-icon{display:block;height:25px;width:25px;line-height:25px;font-size:24px;text-align:center}
.marker{position:absolute;left:-1000px}@media(max-width:650px){body{margin:12px}main{grid-template-columns:1fr}}
</style><h1 id="scenario">Карточки гостиной</h1>
<p class="scope">Компонентная проверка: настоящий код карточки, тестовые состояния HA. Сеть отключена.</p>
<button class="marker" id="focus-start">Начало проверки клавиатуры</button><main></main>
<button class="marker" id="focus-end">Конец проверки клавиатуры</button></html>`;

async function mount(scenario, overrides = {}) {
  await page.setContent(hostHtml);
  await page.addScriptTag({ content: source });
  await page.evaluate(({ E, presets, scenario, overrides }) => {
    const icons = {
      "mdi:power":"⏻","mdi:menu":"☰","mdi:chevron-up":"↑","mdi:chevron-down":"↓",
      "mdi:chevron-left":"←","mdi:chevron-right":"→","mdi:circle-outline":"○",
      "mdi:home":"⌂","mdi:arrow-u-left-top":"↶","mdi:magnify":"⌕",
      "mdi:skip-previous":"⏮","mdi:skip-next":"⏭","mdi:play-pause":"⏯",
      "mdi:volume-minus":"−","mdi:volume-plus":"+","mdi:volume-mute":"♪",
      "mdi:apps":"▦","mdi:information-outline":"ⓘ","mdi:close":"×",
      "mdi:television-classic":"▣","mdi:video-input-hdmi":"▤",
    };
    if (!customElements.get("ha-icon")) {
      customElements.define("ha-icon", class extends HTMLElement {
        connectedCallback() { this.textContent = icons[this.getAttribute("icon")] || "◇"; }
      });
    }
    const state = (entity_id, value, attributes={}) => ({
      entity_id, state:value, attributes,
      last_changed:"2026-11-13T00:00:00Z",last_updated:"2026-11-13T00:00:00Z",
      context:{id:"component-fixture",parent_id:null,user_id:null},
    });
    const states = {};
    for (const [key,id] of Object.entries(E)) {
      states[id] = state(id, key === "cast" ? "off" : "on",
        {supported_features:65535,is_volume_muted:false,volume_level:0.5,source_list:["TV","HDMI"]});
    }
    for (const key of ["menu","up","source","left","ok","right","back","down","play_pause","vol_down","mute","vol_up"]) {
      const id="button.projector_"+key; states[id]=state(id,"unknown");
    }
    states[E.tv].attributes.media_control_entity_id=E.android;
    states[E.projector].attributes.paired_player_entity_id=E.kodi;
    states[E.kodi].state="idle";
    for (const [id, update] of Object.entries(overrides)) {
      states[id]={...states[id],...update,entity_id:id};
    }
    window.calls=[];window.serviceMode="normal";window.finishService=null;
    window.hassFixture={
      states,
      services:{media_player:{toggle:{},media_play_pause:{},media_previous_track:{},media_next_track:{},
        volume_up:{},volume_down:{},volume_mute:{},select_source:{}},
        remote:{send_command:{}},button:{press:{}},kodi:{call_method:{}}},
      callService:async(...args)=>{
        window.calls.push(JSON.parse(JSON.stringify(args)));
        if(window.serviceMode==="error") throw new Error("Fixture disconnected");
        if(window.serviceMode==="hold") await new Promise(resolve=>{window.finishService=resolve;});
      },
      formatEntityState:s=>s.state,
    };
    document.querySelector("#scenario").textContent=scenario;
    const main=document.querySelector("main");main.replaceChildren();
    window.fixtureCards=[];
    for(const preset of presets){
      const el=document.createElement("living-room-controls-card");
      el.id="card-"+preset;
      el.setConfig({type:"custom:living-room-controls-card",preset});
      el.hass=window.hassFixture;main.append(el);window.fixtureCards.push(el);
    }
  }, { E, presets, scenario, overrides });
}
async function disabled(preset, want, names) {
  const controls = names ? names.map(name => button(preset,name)) : await card(preset).getByRole("button").all();
  for (const control of controls) assert.equal(await control.isDisabled(), want, await control.getAttribute("aria-label"));
}
async function screenshot(name) {
  for (const [label,width,height] of [["desktop",1280,900],["mobile",390,844]]) {
    await page.setViewportSize({width,height});
    const metrics = await page.evaluate(() => ({
      pageWidth:document.documentElement.scrollWidth,viewport:innerWidth,
      buttons:window.fixtureCards.flatMap(card=>[...card.shadowRoot.querySelectorAll("button")].map(b=>{
        const r=b.getBoundingClientRect();return {w:r.width,h:r.height,disabled:b.disabled,opacity:getComputedStyle(b).opacity};
      })),
    }));
    assert.ok(metrics.pageWidth <= metrics.viewport, "No horizontal overflow at "+label);
    assert.ok(metrics.buttons.every(b=>b.w>=48&&b.h>=48), "Controls remain touch-sized at "+label);
    assert.ok(metrics.buttons.filter(b=>b.disabled).every(b=>Number(b.opacity)>0&&Number(b.opacity)<1),
      "Disabled controls must remain visible at "+label);
    await page.screenshot({path:path.join(output,name+"-"+label+".png"),fullPage:true});
  }
}
try {
  await mount("Выключено — питание доступно, остальные кнопки видны", {
    [E.tv]:{state:"off"},[E.projector]:{state:"off"},[E.android]:{state:"off"},
    [E.androidRemote]:{state:"off"},[E.kodi]:{state:"off"},
  });
  for(const p of ["chromecast","kodi","samsung","projector"]) await disabled(p,true);
  for(const p of ["tv_power","projector_power"]) await disabled(p,false);
  assert.equal(await card("chromecast").getByRole("button").count(),15);
  assert.equal(await card("kodi").getByRole("button").count(),15);
  assert.equal(await card("samsung").locator(".status").textContent(),"off");
  await screenshot("01-off");record("Known OFF keeps one Power and disables visible controls");

  await mount("Включено — Chromecast и Kodi", {[E.samsungRemote]:{state:"unavailable"}});
  await button("chromecast","OK").click();
  await button("kodi","OK").click();
  assert.deepEqual(await calls(),[
    ["remote","send_command",{entity_id:E.androidRemote,command:"DPAD_CENTER",num_repeats:1,delay_secs:0}],
    ["kodi","call_method",{entity_id:E.kodi,method:"Input.Select"}],
  ]);
  await disabled("samsung",true);
  await screenshot("02-on");record("Real browser clicks route independently to Chromecast and Kodi");

  await mount("Статус неизвестен — команды заблокированы", {[E.tv]:{state:"unknown"},[E.projector]:{state:"unknown"}});
  for(const p of presets) await disabled(p,true);
  assert.equal(await card("samsung").locator(".status").textContent(),"unknown");
  const bounds=await button("projector_power","Питание").boundingBox();
  await page.mouse.click(bounds.x+bounds.width/2,bounds.y+bounds.height/2);
  await page.locator("#focus-start").focus();await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(()=>document.activeElement.id),"focus-end");
  assert.deepEqual(await calls(),[]);
  await screenshot("03-unknown");record("Unknown-state controls reject pointer clicks and are skipped by keyboard");

  await mount("ИК недоступен — Kodi продолжает работать", {[E.ir]:{state:"unavailable"}});
  for(const p of ["tv_power","projector_power","projector"]) await disabled(p,true);
  assert.equal(await button("kodi","OK").isDisabled(),false);
  await button("kodi","OK").click();
  assert.deepEqual(await calls(),[["kodi","call_method",{entity_id:E.kodi,method:"Input.Select"}]]);
  await screenshot("04-ir-outage");record("An IR outage only disables IR-dependent actions");

  await mount("Смена состояния перед кликом");
  await page.evaluate(E=>{window.hassFixture.states[E.kodi].state="unavailable";},E);
  await button("kodi","OK").click();
  assert.deepEqual(await calls(),[]);
  assert.equal(await button("kodi","OK").isDisabled(),true);
  record("A previously enabled button rechecks the latest state at dispatch");

  await mount("Ожидание команды");
  await page.evaluate(()=>{window.serviceMode="hold";});
  await button("projector_power","Питание").click();
  assert.equal(await button("projector_power","Питание").isDisabled(),true);
  await button("projector_power","Питание").evaluate(b=>b.click());
  assert.equal((await calls()).length,1);
  await page.evaluate(()=>window.finishService());
  await page.waitForFunction(()=>!document.querySelector("#card-projector_power").shadowRoot.querySelector("button").disabled);
  record("Pending power cannot dispatch a duplicate request");

  await mount("Ошибка отправки");
  await page.evaluate(()=>{window.serviceMode="error";});
  await button("tv_power","Питание").click();
  await page.waitForFunction(()=>document.querySelector("#card-tv_power").shadowRoot.querySelector('[role="alert"]').textContent.includes("Fixture disconnected"));
  assert.equal(await button("tv_power","Питание").isDisabled(),false);
  assert.equal(await page.evaluate(E=>window.hassFixture.states[E.tv].state,E),"on");
  record("Service failure is visible without inventing a power state");

  await mount("Владелец музыки — Music Assistant", {
    [E.tv]:{state:"playing",attributes:{supported_features:65535,media_control_entity_id:E.ma,is_volume_muted:false}},
    [E.ma]:{state:"playing",attributes:{supported_features:65535,is_volume_muted:true,volume_level:0.2}},
  });
  await button("chromecast","Звук").click();
  assert.deepEqual(await calls(),[["media_player","volume_mute",{entity_id:E.tv,is_volume_muted:false}]]);
  record("Mute uses the actual MA owner state, not Android or stale canonical metadata");

  await mount("Поддерживается только Play", {[E.android]:{state:"on",attributes:{supported_features:16384}}});
  assert.equal(await button("chromecast","Пуск / пауза").isDisabled(),true);
  assert.equal(await button("chromecast","OK").isDisabled(),false);
  record("A Play-only source cannot enable the combined Play/Pause action");
  assert.deepEqual(errors,[]);
} finally {
  await context.tracing.stop({path:path.join(output,"trace.zip")});
  await context.close();await browser.close();
  fs.writeFileSync(path.join(output,"results.json"),JSON.stringify({
    sourcePath,sourceSha,scope:"Actual card component; fixture HA host/state/service boundary; all browser network blocked",
    results,errors,
  },null,2)+"\n");
}
console.log(JSON.stringify({sourceSha,passed:results.length,pageErrors:errors.length,output}));
