import assert from "node:assert/strict";
import fs from "node:fs/promises";
import path from "node:path";
import os from "node:os";
import crypto from "node:crypto";
import {fileURLToPath,pathToFileURL} from "node:url";

const root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),"../..");
const stamp=new Date().toISOString().replaceAll(":","-").replaceAll(".","-");
const auditPath=path.join(os.tmpdir(),"living-room-keyboard-browser-"+stamp+".log");
const audit=await fs.open(auditPath,"wx",0o600);
const output=path.resolve(process.env.LIVING_ROOM_KEYBOARD_BROWSER_OUTPUT || path.join(root,"evidence/keyboard-browser-proof-"+stamp));
await fs.mkdir(output,{recursive:true,mode:0o700});
const results=[];
const pageErrors=[];
const sources={};
let browser,context;
async function log(stage,fields={}) {
  const line=JSON.stringify({at:new Date().toISOString(),stage,...fields});
  process.stdout.write(line+"\n");await audit.write(line+"\n");
}
async function read(relative) {
  const data=await fs.readFile(path.join(root,relative),"utf8");
  sources[relative]=crypto.createHash("sha256").update(data).digest("hex");
  return data;
}
await log("start",{log:auditPath,output,scope:"Synthetic HA WebSocket fixture; no live device or account"});
try {
  assert.ok(process.env.LIVING_ROOM_PLAYWRIGHT_MODULE,"Configured RunPod browser toolchain required");
  const {chromium}=await import(pathToFileURL(process.env.LIVING_ROOM_PLAYWRIGHT_MODULE).href);
  const card=await read("www/living-room-keyboard/living-room-keyboard-card.js");
  const session=await read("www/living-room-keyboard/keyboard-session.js");
  const fixture=await read("tests/living_room_keyboard/ws-fixture.mjs");
  const html=`<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
      :root {color-scheme:dark;--primary-color:#6ccef3;--primary-text-color:#eff3f7;--secondary-text-color:#a8b5c6;--divider-color:#354251;--card-background-color:#1b2530;--secondary-background-color:#111a23;--text-primary-color:#102630}
      body {margin:0;background:#0d151d;color:#eff3f7;font-family:system-ui,sans-serif}
      .shell {max-width:720px;margin:24px auto;padding:0 12px 32px}
      .fixture {font-size:11px;letter-spacing:.08em;color:#8194a8;text-transform:uppercase;margin:0 6px 16px}
    </style><div class="shell"><p class="fixture">Component fixture · no live device</p><div id="mount"></div></div>
    <script type="module">
      import {FakeConnection,snapshot} from "/fixture/ws-fixture.mjs";
      await import("/modules/living-room-keyboard-card.js");
      window.snapshot=snapshot;
      window.resetKeyboard=(state)=>{
        document.getElementById("mount").replaceChildren();
        const connection=new FakeConnection();
        const card=document.createElement("living-room-keyboard-card");
        card.setConfig({pair:"auto"});card.hass={connection};
        document.getElementById("mount").append(card);
        window.fixture={connection,card};
        if(state)connection.emit(snapshot(state));
      };
      window.resetKeyboard({focused:false,text:undefined,capabilities:{}});
      window.fixtureReady=true;
    </script></html>`;
  browser=await chromium.launch({headless:true,args:["--disable-dev-shm-usage"]});
  context=await browser.newContext({viewport:{width:390,height:844},deviceScaleFactor:1});
  await context.tracing.start({screenshots:true,snapshots:true,sources:true});
  await context.route("**/*",async route=>{
    const pathname=new URL(route.request().url()).pathname;
    const routes={
      "/living-room/keyboard":["text/html",html],
      "/modules/living-room-keyboard-card.js":["text/javascript",card],
      "/modules/keyboard-session.js":["text/javascript",session],
      "/fixture/ws-fixture.mjs":["text/javascript",fixture],
    };
    if(routes[pathname])await route.fulfill({status:200,contentType:routes[pathname][0],body:routes[pathname][1]});
    else await route.abort();
  });
  const page=await context.newPage();
  page.on("pageerror",error=>pageErrors.push(error.name));
  await page.goto("https://fixture.invalid/living-room/keyboard");
  await page.waitForFunction(()=>window.fixtureReady===true);
  const input=page.locator("living-room-keyboard-card textarea");
  const button=action=>page.locator('living-room-keyboard-card [data-action="'+action+'"]');
  const count=()=>page.evaluate(()=>window.fixture.connection.calls.length);
  const reset=state=>page.evaluate(value=>window.resetKeyboard(value),state);
  const shot=async name=>page.screenshot({path:path.join(output,name+".png"),fullPage:true});
  const pass=async name=>{results.push({name,result:"PASS"});await log("scenario",{name,result:"PASS"});};

  assert.equal(await input.isDisabled(),true);
  assert.equal(await button("commit").isVisible(),true);
  assert.equal(await button("close").isVisible(),true);
  assert.equal(await button("commit").isDisabled(),true);
  assert.equal(await count(),0);
  await shot("01-mobile-waiting");
  await pass("Visible actions stay disabled until a safe editable field is observed");

  await reset({text:"",selection:{start:0,end:0}});
  await input.fill("a");await input.fill("ab");await input.fill("abc");
  assert.equal(await count(),1);
  await page.evaluate(()=>window.fixture.connection.calls[0].resolve(window.snapshot({revision:"r1",text:"a",selection:{start:1,end:1}})));
  await page.waitForFunction(()=>window.fixture.connection.calls.length===2);
  assert.equal(await page.evaluate(()=>window.fixture.connection.calls[1].message.text),"abc");
  assert.equal(await page.evaluate(()=>window.fixture.connection.calls[1].message.expected_revision),"r1");
  await page.evaluate(()=>window.fixture.connection.calls[1].resolve(window.snapshot({revision:"r2",text:"abc",selection:{start:3,end:3}})));
  await page.waitForFunction(()=>window.fixture.card.shadowRoot.querySelector("[data-status]").textContent.includes("подтверждён"));
  await input.evaluate(el=>{el.focus();el.setSelectionRange(1,1);el.dispatchEvent(new Event("select"));});
  await page.waitForFunction(()=>window.fixture.connection.calls.length===3);
  await page.evaluate(()=>window.fixture.connection.calls[2].resolve(window.snapshot({revision:"r3",text:"abc",selection:{start:1,end:1}})));
  await page.waitForFunction(()=>window.fixture.card.shadowRoot.querySelector("textarea").selectionStart===1);
  assert.equal(await input.inputValue(),"abc");
  await shot("02-mobile-confirmed");
  await pass("Rapid typing coalesces to the latest draft and preserves the real browser caret");

  await reset({text:""});
  await input.dispatchEvent("compositionstart",{data:""});
  await input.fill("に");await input.fill("日本");
  await input.dispatchEvent("keydown",{key:"Enter",isComposing:true});
  assert.equal(await count(),0);
  assert.equal(await button("commit").isDisabled(),true);
  await input.dispatchEvent("compositionend",{data:"日本"});
  assert.equal(await count(),1);
  assert.equal(await page.evaluate(()=>window.fixture.connection.calls[0].message.text),"日本");
  await pass("IME composition emits one complete edit and Enter does not submit it");

  await reset({text:""});
  await input.fill("Мой вариант");
  await page.evaluate(()=>{
    window.fixture.connection.emit(window.snapshot({revision:"external",text:"Текст с пульта",selection:{start:13,end:13}}));
    window.fixture.connection.calls[0].reject({code:"stale_revision"});
  });
  await page.waitForFunction(()=>!window.fixture.card.shadowRoot.querySelector("[data-conflict]").hidden);
  assert.equal(await input.inputValue(),"Мой вариант");
  await shot("03-mobile-conflict");
  await button("screen").click();
  assert.equal(await input.inputValue(),"Текст с пульта");
  assert.equal(await count(),1);
  await pass("Conflict preserves the draft until the user explicitly loads the screen text");

  await reset({text:""});
  await input.fill("Сохранённый вариант");
  await page.evaluate(()=>{
    window.fixture.connection.emit(window.snapshot({pair:"projector",session_id:"kodi-new",revision:"k0",text:"Другое поле"}));
    window.fixture.connection.calls[0].reject({code:"stale_session"});
  });
  await page.waitForFunction(()=>!window.fixture.card.shadowRoot.querySelector("[data-conflict]").hidden);
  assert.match(await page.locator("[data-destination]").textContent(),/Проектор.*Kodi/);
  await button("draft").click();
  assert.equal(await count(),2);
  assert.equal(await page.evaluate(()=>window.fixture.connection.calls[1].message.session_id),"kodi-new");
  assert.equal(await page.evaluate(()=>window.fixture.connection.calls[1].message.expected_revision),"k0");
  await shot("04-mobile-explicit-draft");
  await pass("Applying a retained draft to a replacement field is explicit and revision guarded");

  await reset({text:""});
  await input.fill("Не потерять");
  await page.evaluate(()=>{
    window.fixture.connection.event("disconnected");
    window.fixture.connection.calls[0].reject({code:"connection_lost"});
  });
  assert.equal(await input.isDisabled(),true);
  await page.evaluate(()=>window.fixture.connection.event("ready"));
  assert.equal(await input.isDisabled(),true);
  await page.evaluate(()=>window.fixture.connection.emit(window.snapshot({revision:"fresh",text:"Обновлено с пульта"})));
  assert.equal(await input.inputValue(),"Не потерять");
  assert.equal(await count(),1);
  await shot("05-mobile-reconnected-conflict");
  await pass("Reconnect requires a fresh snapshot and never retries an uncertain edit");

  await reset({text:""});
  await page.evaluate(()=>window.fixture.connection.emit(window.snapshot({session_id:"password",revision:"p0",sensitive:true,text:"SYNTHETIC_SECRET"})));
  assert.equal(await input.isDisabled(),true);
  assert.equal((await input.inputValue()).includes("SYNTHETIC_SECRET"),false);
  assert.equal((await page.locator("body").innerText()).includes("SYNTHETIC_SECRET"),false);
  assert.equal(await button("commit").isDisabled(),true);
  await shot("06-mobile-sensitive");
  await pass("Sensitive input stays invisible and every mutation control is disabled");

  await reset({text:""});
  await input.fill("Готовый поиск");
  await button("commit").click();
  assert.equal(await count(),1);
  assert.equal(await button("commit").isDisabled(),true);
  await page.evaluate(()=>window.fixture.connection.calls[0].resolve(window.snapshot({revision:"r1",text:"Готовый поиск",selection:{start:13,end:13}})));
  await page.waitForFunction(()=>window.fixture.connection.calls.length===2);
  assert.equal(await page.evaluate(()=>window.fixture.connection.calls[1].message.type),"ekf_appliances/keyboard/commit");
  await page.evaluate(()=>window.fixture.connection.calls[1].resolve(window.snapshot({session_id:"closed",revision:"c0",focused:false,text:undefined,capabilities:{}})));
  await page.waitForFunction(()=>window.fixture.card.shadowRoot.querySelector("textarea").disabled);
  assert.equal(await count(),2);
  await shot("07-mobile-committed");
  await pass("OK waits for the accepted draft and commits exactly once");

  await reset({text:"Уже на экране"});
  await button("close").click();
  assert.equal(await count(),1);
  assert.equal(await page.evaluate(()=>window.fixture.connection.calls[0].message.type),"ekf_appliances/keyboard/close");
  await page.evaluate(()=>window.dispatchEvent(new PageTransitionEvent("pagehide")));
  await page.evaluate(()=>window.fixture.connection.calls[0].resolve(window.snapshot({session_id:"closed",revision:"c0",focused:false,text:undefined,capabilities:{}})));
  assert.equal(await count(),1);
  assert.equal(await input.isDisabled(),true);
  await pass("Close is explicit; page hiding and late completion cause no extra command");

  await page.setViewportSize({width:1280,height:900});
  await reset({pair:"projector",text:""});
  const literal='<img src=x onerror="window.LEAK=true">';
  await input.fill(literal);
  assert.equal(await input.inputValue(),literal);
  assert.equal(await page.locator("living-room-keyboard-card img").count(),0);
  assert.equal(await page.evaluate(()=>window.LEAK),undefined);
  for(const width of [1280,390]) {
    await page.setViewportSize({width,height:900});
    const geometry=await page.evaluate(()=>{
      const card=document.querySelector("living-room-keyboard-card");
      return {overflow:document.documentElement.scrollWidth>innerWidth,
        input:card.shadowRoot.querySelector("textarea").getBoundingClientRect().width,
        buttons:[...card.shadowRoot.querySelectorAll(".actions button")].map(el=>({width:el.getBoundingClientRect().width,height:el.getBoundingClientRect().height}))};
    });
    assert.equal(geometry.overflow,false);
    assert.ok(geometry.input>250);
    for(const rect of geometry.buttons)assert.ok(rect.width>=44&&rect.height>=44);
  }
  await page.setViewportSize({width:1280,height:900});
  await shot("08-desktop-literal-text");
  await pass("Mobile and desktop layouts preserve touch targets, literal text and visible destination");

  assert.deepEqual(pageErrors,[]);
  await context.tracing.stop({path:path.join(output,"trace.zip")});
  await fs.writeFile(path.join(output,"results.json"),JSON.stringify({scope:"Actual session/card modules; synthetic authenticated-connection boundary; no device or external browser network",sourceSha256:sources,results,pageErrors},null,2)+"\n",{mode:0o600});
  await log("complete",{passed:results.length,pageErrors:pageErrors.length,output,log:auditPath});
} catch(error) {
  await log("failed",{name:error.name,message:String(error.message).slice(0,1200),log:auditPath});
  process.exitCode=1;
} finally {
  await context?.close();
  await browser?.close();
  await audit.close();
}
