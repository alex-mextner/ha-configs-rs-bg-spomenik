import assert from "node:assert/strict";
import test, {afterEach} from "node:test";
import {pathToFileURL} from "node:url";
import {FakeConnection, snapshot, tick} from "./ws-fixture.mjs";

const domModule=process.env.LIVING_ROOM_DOM_MODULE;
assert.ok(domModule,"Run this acceptance test in the configured RunPod toolchain");
const {Window}=await import(pathToFileURL(domModule).href);
const window=new Window({url:"https://ha.test/living-room/keyboard"});
for(const key of ["window","document","HTMLElement","customElements","CustomEvent","Event","KeyboardEvent","InputEvent","CompositionEvent","location"]) {
  globalThis[key]=key==="window"?window:window[key];
}
try { await import("../../www/living-room-keyboard/living-room-keyboard-card.js"); }
catch(error) { if(error.code!=="ERR_MODULE_NOT_FOUND") throw error; }
afterEach(()=>document.body.replaceChildren());
function fixture(initial=snapshot(), config={}) {
  assert.ok(customElements.get("living-room-keyboard-card"),"HA keyboard custom element must be registered");
  const card=document.createElement("living-room-keyboard-card");
  card.setConfig(config);
  const connection=new FakeConnection();
  card.hass={connection};
  document.body.append(card);
  if(initial)connection.emit(initial);
  const query=selector=>card.shadowRoot.querySelector(selector);
  return {card,connection,query,get input(){return query("textarea");}};
}
function enter(f,text,start=text.length,end=start) {
  f.input.value=text;f.input.setSelectionRange(start,end);
  f.input.dispatchEvent(new InputEvent("input",{bubbles:true,inputType:"insertText",data:null}));
}

test("labelled input and actions are stable and visible even without an editable field",()=>{
  const f=fixture(snapshot({focused:false,text:undefined,capabilities:{}}));
  assert.ok(f.query("label[for=keyboard-text]"));
  assert.equal(f.input.id,"keyboard-text");
  assert.equal(f.input.disabled,true);
  for(const action of ["commit","close"]) {
    const button=f.query('[data-action="'+action+'"]');
    assert.ok(button);assert.equal(button.hidden,false);assert.equal(button.disabled,true);
  }
  assert.equal(f.connection.calls.length,0);
});

test("header follows authoritative destination and HA object updates preserve the input",()=>{
  const f=fixture(snapshot({pair:"projector",text:"preFIX",selection:{start:3,end:3}}));
  const original=f.input;
  assert.match(f.query("[data-destination]").textContent,/Проектор.*Kodi/);
  f.card.hass={connection:f.connection,states:{"irrelevant":{state:"changed"}}};
  assert.equal(f.input,original);
  assert.equal(f.connection.subscriptions.length,1);
  assert.equal(f.input.value,"preFIX");
});

test("typing uses native textarea caret and late acknowledgement does not move it",async()=>{
  const f=fixture();
  f.input.focus();enter(f,"prefix",3);
  const input=f.input;
  assert.equal(f.connection.calls.length,1);
  f.connection.calls[0].resolve(snapshot({revision:"r1",text:"prefix",selection:{start:3,end:3}}));
  await tick();
  f.card.hass={connection:f.connection};
  assert.equal(f.input,input);
  assert.equal(f.input.selectionStart,3);
  assert.equal(f.input.selectionEnd,3);
  assert.equal(f.input.value,"prefix");
});

test("IME composition sends once after composition end and Enter never submits partial text",async()=>{
  const f=fixture();
  f.input.dispatchEvent(new CompositionEvent("compositionstart",{bubbles:true}));
  enter(f,"に",1);
  enter(f,"日本",2);
  f.input.dispatchEvent(new KeyboardEvent("keydown",{key:"Enter",isComposing:true,bubbles:true}));
  assert.equal(f.connection.calls.length,0);
  assert.equal(f.query('[data-action="commit"]').disabled,true);
  f.input.dispatchEvent(new CompositionEvent("compositionend",{bubbles:true,data:"日本"}));
  assert.equal(f.connection.calls.length,1);
  assert.equal(f.connection.calls[0].message.text,"日本");
  f.input.dispatchEvent(new KeyboardEvent("keydown",{key:"Enter",bubbles:true}));
  assert.equal(f.connection.calls.length,1);
});

test("conflict retains local draft and explicit screen choice replaces it",async()=>{
  const f=fixture();
  enter(f,"my text",2);
  f.connection.emit(snapshot({revision:"external",text:"screen text",selection:{start:4,end:4}}));
  f.connection.calls[0].reject({code:"stale_revision"});
  await tick();
  assert.equal(f.input.value,"my text");
  assert.equal(f.input.selectionStart,2);
  assert.equal(f.query("[data-conflict]").hidden,false);
  f.query('[data-action="screen"]').click();
  assert.equal(f.input.value,"screen text");
  assert.equal(f.input.selectionStart,4);
  assert.equal(f.query("[data-conflict]").hidden,true);
  assert.equal(f.connection.calls.length,1);
});

test("explicit draft choice uses fresh field and final OK waits behind edits",async()=>{
  const f=fixture();
  enter(f,"draft");
  f.connection.emit(snapshot({session_id:"other",revision:"o0",text:"other"}));
  f.connection.calls[0].reject({code:"stale_session"});await tick();
  f.query('[data-action="draft"]').click();
  assert.equal(f.connection.calls[1].message.session_id,"other");
  f.query('[data-action="commit"]').click();
  assert.equal(f.connection.calls.length,2);
  assert.equal(f.query('[data-action="commit"]').disabled,true);
  f.connection.calls[1].resolve(snapshot({session_id:"other",revision:"o1",text:"draft",selection:{start:5,end:5}}));
  await tick();
  assert.equal(f.connection.calls[2].message.type,"ekf_appliances/keyboard/commit");
});

test("literal HTML and transport exception text never become markup or status content",async()=>{
  const f=fixture();
  const literal='<img src=x onerror="window.LEAK=true">';
  enter(f,literal);
  assert.equal(f.input.value,literal);
  assert.equal(f.card.shadowRoot.querySelectorAll("img").length,0);
  f.connection.calls[0].reject({code:"failure",message:"SECRET EXCEPTION TEXT"});await tick();
  assert.equal(f.card.shadowRoot.textContent.includes("SECRET EXCEPTION TEXT"),false);
  assert.equal(f.query("[data-status]").textContent.includes(literal),false);
  assert.equal(window.LEAK,undefined);
});

test("overlength drafts remain intact but cannot be transmitted or submitted",()=>{
  const f=fixture();
  enter(f,"x".repeat(16385));
  assert.equal(f.input.value.length,16385);
  assert.equal(f.connection.calls.length,0);
  assert.equal(f.query('[data-action="commit"]').disabled,true);
  assert.equal(f.input.hasAttribute("maxlength"),false,"Do not silently truncate pasted text");
});

test("sensitive snapshots and disconnect disable visible controls without leaking incoming text",async()=>{
  const f=fixture();
  f.connection.emit(snapshot({session_id:"password",revision:"p0",sensitive:true,text:"PRIVATE PASSWORD"}));
  assert.equal(f.input.disabled,true);
  assert.equal(f.input.value.includes("PRIVATE PASSWORD"),false);
  assert.equal(f.card.shadowRoot.textContent.includes("PRIVATE PASSWORD"),false);
  f.connection.event("disconnected");
  f.query('[data-action="commit"]').click();
  assert.equal(f.connection.calls.length,0);
  assert.equal(f.query('[data-action="close"]').disabled,true);
});

test("detach unsubscribes and late callbacks do not cause writes or DOM resurrection",async()=>{
  const f=fixture();enter(f,"local");
  f.card.remove();
  const text=f.input.value;
  f.connection.emit(snapshot({revision:"late",text:"late"}));
  f.connection.calls[0].resolve(snapshot({revision:"later",text:"late"}));await tick();
  assert.equal(f.connection.unsubscribeCount,1);
  assert.equal(f.connection.calls.length,1);
  assert.equal(f.input.value,text);
});

test("only validated pair query values reach the subscription",()=>{
  window.happyDOM.setURL("https://ha.test/living-room/keyboard?pair=projector");
  const f=fixture(null,{pair:"auto"});
  assert.equal(f.connection.subscriptions[0].message.pair,"projector");
  f.card.remove();
  window.happyDOM.setURL("https://ha.test/living-room/keyboard?pair=unknown");
  const g=fixture(null,{pair:"tv"});
  assert.equal(g.connection.subscriptions[0].message.pair,"tv");
  window.happyDOM.setURL("https://ha.test/living-room/keyboard");
});
