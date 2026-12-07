import assert from "node:assert/strict";
import test from "node:test";
import { FakeConnection, deferred, snapshot, tick } from "./ws-fixture.mjs";

let KeyboardSession;
try { ({KeyboardSession}=await import("../../www/living-room-keyboard/keyboard-session.js")); }
catch(error) { if(error.code!=="ERR_MODULE_NOT_FOUND") throw error; }
function fixture(initial=snapshot()) {
  assert.equal(typeof KeyboardSession,"function","KeyboardSession must export the agreed controller");
  let view;
  const connection=new FakeConnection();
  const session=new KeyboardSession({onChange:value=>{view=value;}});
  session.connect(connection,"tv");
  if(initial) connection.emit(initial);
  return {connection,session,get view(){return view;}};
}

test("subscribes through the existing connection and opening never mutates",async()=>{
  const f=fixture(snapshot({text:"screen",selection:{start:3,end:3}}));
  await tick();
  assert.deepEqual(f.connection.subscriptions[0].message,{type:"ekf_appliances/keyboard/subscribe",pair:"tv"});
  assert.equal(f.view.draft,"screen");
  assert.deepEqual(f.view.selection,{start:3,end:3});
  assert.equal(f.view.canEdit,true);
  assert.equal(f.connection.calls.length,0);
});

test("one edit in flight coalesces rapid typing using the acknowledged revision",async()=>{
  const f=fixture();
  f.session.updateDraft("a",{start:1,end:1});
  f.session.updateDraft("ab",{start:2,end:2});
  f.session.updateDraft("abc",{start:3,end:3});
  assert.equal(f.connection.calls.length,1);
  assert.deepEqual(f.connection.calls[0].message,{type:"ekf_appliances/keyboard/edit",session_id:"field-a",expected_revision:"rev-0",text:"a",selection:{start:1,end:1}});
  f.connection.calls[0].resolve(snapshot({revision:"rev-1",text:"a",selection:{start:1,end:1}}));
  await tick();
  assert.equal(f.view.draft,"abc");
  assert.equal(f.connection.calls.length,2);
  assert.equal(f.connection.calls[1].message.text,"abc");
  assert.equal(f.connection.calls[1].message.expected_revision,"rev-1");
  f.connection.calls[1].resolve(snapshot({revision:"rev-2",text:"abc",selection:{start:3,end:3}}));
  await tick();
  assert.equal(f.view.status,"confirmed");
  assert.equal(f.view.busy,false);
});

test("own subscription event before acknowledgement does not invent conflict",async()=>{
  const f=fixture();
  f.session.updateDraft("a",{start:1,end:1});
  f.session.updateDraft("ab",{start:2,end:2});
  const ack=snapshot({revision:"rev-1",text:"a",selection:{start:1,end:1}});
  f.connection.emit(ack);
  assert.equal(f.view.draft,"ab");
  f.connection.calls[0].resolve(ack);
  await tick();
  assert.equal(f.view.conflict,false);
  assert.equal(f.connection.calls[1].message.text,"ab");
});

test("newer device observation cannot be overwritten by a late acknowledgement",async()=>{
  const f=fixture();
  f.session.updateDraft("mine",{start:2,end:2});
  f.connection.emit(snapshot({revision:"rev-external",text:"screen changed"}));
  f.connection.calls[0].resolve(snapshot({revision:"rev-1",text:"mine"}));
  await tick();
  assert.equal(f.view.draft,"mine");
  assert.deepEqual(f.view.selection,{start:2,end:2});
  assert.equal(f.view.snapshot.revision,"rev-external");
  assert.equal(f.view.conflict,true);
  assert.equal(f.connection.calls.length,1);
});

test("conflict preserves draft; applying it is explicit and uses the fresh revision",async()=>{
  const f=fixture();
  f.session.updateDraft("my draft",{start:4,end:4});
  f.connection.emit(snapshot({revision:"rev-external",text:"remote"}));
  f.connection.calls[0].reject({code:"stale_revision",message:"PRIVATE EXCEPTION CONTENT"});
  await tick();
  assert.equal(f.view.conflict,true);
  assert.equal(JSON.stringify(f.view).includes("PRIVATE EXCEPTION CONTENT"),false);
  assert.equal(f.view.draft,"my draft");
  f.session.resolveConflict("draft");
  assert.equal(f.connection.calls.length,2);
  assert.equal(f.connection.calls[1].message.expected_revision,"rev-external");
  assert.equal(f.connection.calls[1].message.text,"my draft");
});

test("loading the screen version is explicit and causes no extra write",async()=>{
  const f=fixture();
  f.session.updateDraft("draft",{start:5,end:5});
  f.connection.emit(snapshot({revision:"rev-other",text:"screen",selection:{start:2,end:4}}));
  f.connection.calls[0].reject({code:"conflict"});
  await tick();
  f.session.resolveConflict("screen");
  assert.equal(f.view.draft,"screen");
  assert.deepEqual(f.view.selection,{start:2,end:4});
  assert.equal(f.view.conflict,false);
  assert.equal(f.connection.calls.length,1);
});

test("field replacement fences an old request and requires explicit draft choice",async()=>{
  const f=fixture();
  f.session.updateDraft("retained",{start:8,end:8});
  f.connection.emit(snapshot({pair:"projector",session_id:"field-b",revision:"b0",text:"new field"}));
  assert.equal(f.view.conflict,true);
  f.connection.calls[0].resolve(snapshot({revision:"rev-1",text:"retained"}));
  await tick();
  assert.equal(f.view.pair,"projector");
  assert.equal(f.view.snapshot.session_id,"field-b");
  assert.equal(f.view.draft,"retained");
  assert.equal(f.connection.calls.length,1);
  f.session.resolveConflict("draft");
  assert.equal(f.connection.calls[1].message.session_id,"field-b");
  assert.equal(f.connection.calls[1].message.expected_revision,"b0");
});

test("disconnect never submits and late subscription or response cannot resurrect it",async()=>{
  const f=fixture();
  f.session.updateDraft("draft",{start:5,end:5});
  f.session.disconnect();
  const old=f.connection.subscriptions[0];
  old.callback(snapshot({text:"late"}));
  f.connection.calls[0].resolve(snapshot({revision:"rev-1",text:"late"}));
  await tick();
  assert.equal(f.view.connected,false);
  assert.equal(f.view.canEdit,false);
  assert.equal(f.view.draft,"draft");
  assert.equal(f.connection.calls.length,1);
  assert.equal(f.connection.unsubscribeCount,1);
  const late=new FakeConnection();late.subscribeDeferred=deferred();
  f.session.connect(late,"auto");
  f.session.disconnect();
  late.subscribeDeferred.resolve();await tick();
  assert.equal(late.unsubscribeCount,1);
});

test("reconnection waits for a fresh snapshot and never retries an uncertain edit",async()=>{
  const f=fixture();
  f.session.updateDraft("draft",{start:5,end:5});
  f.connection.event("disconnected");
  f.connection.calls[0].reject({code:"connection_lost"});
  await tick();
  f.connection.event("ready");
  assert.equal(f.view.canEdit,false);
  assert.equal(f.connection.calls.length,1);
  f.connection.emit(snapshot({revision:"rev-remote",text:"remote"}));
  assert.equal(f.view.conflict,true);
  assert.equal(f.view.draft,"draft");
  assert.equal(f.connection.calls.length,1);
});

test("queued commit drains the newest accepted draft before committing once",async()=>{
  const f=fixture();
  f.session.updateDraft("a",{start:1,end:1});
  f.session.updateDraft("ab",{start:2,end:2});
  f.session.finish("commit");
  f.session.finish("commit");
  assert.equal(f.connection.calls.length,1);
  f.connection.calls[0].resolve(snapshot({revision:"r1",text:"a",selection:{start:1,end:1}}));await tick();
  assert.equal(f.connection.calls[1].message.type,"ekf_appliances/keyboard/edit");
  f.connection.calls[1].resolve(snapshot({revision:"r2",text:"ab",selection:{start:2,end:2}}));await tick();
  assert.deepEqual(f.connection.calls[2].message,{type:"ekf_appliances/keyboard/commit",session_id:"field-a",expected_revision:"r2"});
  f.connection.calls[2].resolve(snapshot({session_id:"closed",revision:"closed0",focused:false,text:undefined,capabilities:{}}));await tick();
  assert.equal(f.connection.calls.length,3);
  assert.equal(f.view.pendingAction,null);
  assert.equal(f.view.canEdit,false);
});

test("failed edit cancels queued final action and does not retry automatically",async()=>{
  const f=fixture();
  f.session.updateDraft("draft",{start:5,end:5});
  f.session.finish("close");
  f.connection.calls[0].reject({code:"device_unavailable",message:"secret text"});
  await tick();
  assert.equal(f.connection.calls.length,1);
  assert.equal(f.view.pendingAction,null);
  assert.equal(f.view.draft,"draft");
  assert.equal(f.view.status,"error");
  assert.equal(JSON.stringify(f.view).includes("secret text"),false);
});

test("IME composition preserves a local draft without partial writes",async()=>{
  const f=fixture();
  f.session.setComposing(true);
  f.session.updateDraft("に",{start:1,end:1});
  f.session.updateDraft("日本",{start:2,end:2});
  f.session.finish("commit");
  assert.equal(f.connection.calls.length,0);
  assert.equal(f.view.pendingAction,null);
  f.session.setComposing(false);
  assert.equal(f.connection.calls.length,1);
  assert.equal(f.connection.calls[0].message.text,"日本");
});

test("UTF-16 length boundary preserves complete astral characters and rejects overflow",()=>{
  const f=fixture();
  const exact="a".repeat(16382)+"😀";
  f.session.setComposing(true);
  f.session.updateDraft(exact,{start:16384,end:16384});
  assert.equal(f.view.status,"editing");
  f.session.updateDraft(exact+"x",{start:16385,end:16385});
  f.session.setComposing(false);
  assert.equal(f.view.draft.length,16385);
  assert.equal(f.view.status,"too_long");
  assert.equal(f.connection.calls.length,0);
  f.session.updateDraft(exact,{start:16384,end:16384});
  assert.equal(f.connection.calls[0].message.text,exact);
});

test("malformed Unicode is retained locally and never sent",()=>{
  const f=fixture();
  f.session.updateDraft("broken\uD800",{start:7,end:7});
  assert.equal(f.connection.calls.length,0);
  assert.equal(f.view.status,"invalid_text");
});

test("sensitive, unknown and malformed fields never publish or send their text",()=>{
  for(const input of [
    snapshot({sensitive:true,text:"DO NOT EXPOSE"}),
    snapshot({sensitive:undefined,text:"DO NOT EXPOSE"}),
    snapshot({focused:false,text:"DO NOT EXPOSE"}),
    snapshot({session_id:null,text:"DO NOT EXPOSE"}),
    {text:"DO NOT EXPOSE"},
  ]) {
    const f=fixture(input);
    assert.equal(f.view.canEdit,false);
    assert.equal(JSON.stringify(f.view).includes("DO NOT EXPOSE"),false);
    f.session.updateDraft("local",{start:5,end:5});f.session.finish("commit");
    assert.equal(f.connection.calls.length,0);
  }
});

test("selection is optional and a replaced HA object cannot create another subscription",()=>{
  const f=fixture(snapshot({capabilities:{edit:true,commit:true,close:true,selection:false}}));
  f.session.connect(f.connection,"tv");
  f.session.updateDraft("text",{start:2,end:2});
  assert.equal(f.connection.subscriptions.length,1);
  assert.equal(Object.hasOwn(f.connection.calls[0].message,"selection"),false);
  assert.deepEqual(f.view.selection,{start:2,end:2});
});

test("late commit acknowledgement cannot clear a new-field conflict or expose old draft as current",async()=>{
  const f=fixture(snapshot({text:"first",selection:{start:5,end:5}}));
  f.session.finish("commit");
  f.connection.emit(snapshot({session_id:"next",revision:"next0",text:"second",selection:{start:6,end:6}}));
  f.connection.calls[0].resolve(snapshot({session_id:"closed",revision:"done",focused:false,text:undefined,capabilities:{}}));
  await tick();
  assert.equal(f.view.snapshot.session_id,"next");
  assert.equal(f.view.conflict,true);
  assert.equal(f.view.draft,"first");
  assert.equal(f.view.canCommit,false);
  assert.equal(f.connection.calls.length,1);
});

test("a stale subscription snapshot after acknowledgement cannot roll back confirmed text",async()=>{
  const f=fixture();
  f.session.updateDraft("confirmed",{start:9,end:9});
  f.connection.calls[0].resolve(snapshot({revision:"r1",text:"confirmed",selection:{start:9,end:9}}));await tick();
  f.connection.emit(snapshot());
  assert.equal(f.view.draft,"confirmed");
  assert.equal(f.view.snapshot.revision,"r1");
  assert.equal(f.view.status,"confirmed");
});

test("returning to a still-focused TV session after a projector subscription remains editable",()=>{
  const tv=snapshot({session_id:"tv-a",revision:"tv0",text:"TV"});
  const f=fixture(tv);
  f.session.connect(f.connection,"projector");
  f.connection.emit(snapshot({pair:"projector",session_id:"kodi-b",revision:"k0",text:"Kodi"}));
  f.connection.emit(snapshot({session_id:"old-callback",text:"stale"}),0);
  assert.equal(f.view.draft,"Kodi");
  f.session.connect(f.connection,"tv");
  f.connection.emit(tv);
  assert.equal(f.view.canEdit,true);
  assert.equal(f.view.pair,"tv");
  assert.equal(f.view.draft,"TV");
  f.connection.emit(snapshot({pair:"projector",session_id:"old-projector",text:"stale"}),1);
  assert.equal(f.view.draft,"TV");
  assert.equal(f.connection.calls.length,0);
});

test("automatic destination may switch TV to Kodi and return to the same valid TV field",()=>{
  const tv=snapshot({session_id:"tv-a",revision:"tv0",text:"TV"});
  const f=fixture(tv);
  f.connection.emit(snapshot({pair:"projector",session_id:"kodi-b",revision:"k0",text:"Kodi"}));
  f.connection.emit(tv);
  assert.equal(f.view.pair,"tv");
  assert.equal(f.view.draft,"TV");
  assert.equal(f.view.canEdit,true);
});

for (const reconnect of ["connection-event", "replacement-connection"]) {
  test("an empty draft after an uncertain edit survives " + reconnect, async () => {
    const f = fixture();
    f.session.updateDraft("a", {start: 1, end: 1});
    f.session.updateDraft("", {start: 0, end: 0});
    assert.equal(f.view.dirty, false, "deletion equals the last acknowledged base");
    let connection = f.connection;
    if (reconnect === "connection-event") {
      connection.event("disconnected");
      connection.event("ready");
    } else {
      f.session.disconnect();
      connection = new FakeConnection();
      f.session.connect(connection, "tv");
    }
    const accepted = snapshot({revision: "rev-accepted", text: "a", selection: {start: 1, end: 1}});
    connection.emit(accepted);
    assert.equal(f.view.draft, "");
    assert.equal(f.view.conflict, true);
    assert.equal(f.view.canCommit, false);
    assert.equal(connection.calls.length, connection === f.connection ? 1 : 0);
    f.connection.calls[0].resolve(accepted);
    await tick();
    assert.equal(f.view.draft, "");
    assert.equal(f.view.conflict, true);
    f.session.resolveConflict("draft");
    const deletion = connection.calls.at(-1).message;
    assert.equal(deletion.type, "ekf_appliances/keyboard/edit");
    assert.equal(deletion.text, "");
    assert.equal(deletion.expected_revision, "rev-accepted");
  });
}
