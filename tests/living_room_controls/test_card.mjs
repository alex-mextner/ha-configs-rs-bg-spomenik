import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL, fileURLToPath } from 'node:url';
import test from 'node:test';
assert.ok(process.env.LIVING_ROOM_DOM_MODULE,'Set LIVING_ROOM_DOM_MODULE to happy-dom/lib/index.js');
const {Window}=await import(pathToFileURL(process.env.LIVING_ROOM_DOM_MODULE).href);
const root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'../..');
const sourcePath=path.join(root,'www/living-room-controls/living-room-controls-card.js');
const source=fs.existsSync(sourcePath)?fs.readFileSync(sourcePath,'utf8'):'';
const E={tv:'media_player.ue48j5500_ue48j5500',samsung:'media_player.ue48j5500_ue48j5500_network',samsungRemote:'remote.ue48j5500_ue48j5500',android:'media_player.televizor',androidRemote:'remote.televizor',cast:'media_player.gostinaia_2',projector:'media_player.projector',kodi:'media_player.home',ir:'remote.ekf_connect_ir'};
const state=(entity_id,value,attributes={})=>({entity_id,state:value,attributes,last_changed:'2026-11-13T00:00:00Z',last_updated:'2026-11-13T00:00:00Z',context:{id:'fixture',parent_id:null,user_id:null}});
function fixture(preset,overrides={}){
 const window=new Window({url:'http://localhost'});window.eval(source);
 const Constructor=window.customElements.get('living-room-controls-card');
 assert.ok(Constructor,'The living-room card must register its actual custom element');
 const calls=[],states={};
 for(const [key,id]of Object.entries(E))states[id]=state(id,key==='cast'?'off':'on',{supported_features:65535,is_volume_muted:false,volume_level:0.5,source_list:['TV','HDMI']});
 for(const key of ['menu','up','source','left','ok','right','back','down','play_pause','vol_down','mute','vol_up'])states['button.projector_'+key]=state('button.projector_'+key,'unknown');
 states[E.tv].attributes.media_control_entity_id=E.android;
 states[E.projector].attributes.paired_player_entity_id=E.kodi;
 Object.assign(states,overrides);
 const hass={states,services:{media_player:{toggle:{},turn_on:{},turn_off:{},media_play_pause:{},media_previous_track:{},media_next_track:{},volume_up:{},volume_down:{},volume_mute:{},select_source:{}},remote:{send_command:{}},button:{press:{}},kodi:{call_method:{}}},callService:async(...args)=>{calls.push(JSON.parse(JSON.stringify(args)));},formatEntityState:s=>s.state};
 const card=new Constructor();card.setConfig({type:'custom:living-room-controls-card',preset});card.hass=hass;window.document.body.append(card);
 const button=name=>[...card.shadowRoot.querySelectorAll('button')].find(b=>b.textContent.trim()===name);
 return {window,card,hass,calls,button,close:()=>window.happyDOM.abort()};
}
const flush=()=>new Promise(resolve=>setImmediate(resolve));
test('Chromecast controls remain visible and cannot dispatch while the display is off',async()=>{
 const f=fixture('chromecast',{[E.tv]:state(E.tv,'off')});
 assert.equal(f.card.shadowRoot.querySelectorAll('button').length,15);
 assert.ok([...f.card.shadowRoot.querySelectorAll('button')].every(b=>b.disabled));
 f.button('OK').click();await flush();assert.deepEqual(f.calls,[]);f.close();
});
test('Cast session off keeps Android navigation enabled and sends to Chromecast, never Samsung',async()=>{
 const f=fixture('chromecast');assert.equal(f.button('OK').disabled,false);
 f.button('OK').click();await flush();
 assert.deepEqual(f.calls,[['remote','send_command',{entity_id:'remote.televizor',command:'DPAD_CENTER',num_repeats:1,delay_secs:0}]]);f.close();
});
test('Unavailable Samsung keeps native controls visible without disabling Chromecast',async()=>{
 const overrides={[E.samsungRemote]:state(E.samsungRemote,'unavailable')};
 const native=fixture('samsung',overrides),player=fixture('chromecast',overrides);
 assert.equal(native.card.shadowRoot.querySelectorAll('button').length,15);
 assert.ok([...native.card.shadowRoot.querySelectorAll('button')].every(b=>b.disabled));
 assert.equal(player.button('OK').disabled,false);native.close();player.close();
});
test('Unavailable Kodi disables its panel while the observed-on native projector menu stays usable',async()=>{
 const overrides={[E.kodi]:state(E.kodi,'unavailable')};
 const player=fixture('kodi',overrides),native=fixture('projector',overrides);
 assert.equal(player.card.shadowRoot.querySelectorAll('button').length,15);
 assert.ok([...player.card.shadowRoot.querySelectorAll('button')].every(b=>b.disabled));
 assert.equal(native.button('OK').disabled,false);
 native.button('OK').click();await flush();
 assert.deepEqual(native.calls,[['button','press',{entity_id:'button.projector_ok'}]]);player.close();native.close();
});
test('Click rechecks current state when the previous enabled render has not refreshed',async()=>{
 const f=fixture('kodi');assert.equal(f.button('OK').disabled,false);
 f.hass.states[E.kodi]=state(E.kodi,'unavailable');
 f.button('OK').click();await flush();assert.deepEqual(f.calls,[]);assert.equal(f.button('OK').disabled,true);f.close();
});
test('Unknown or unavailable display power stays visible and disabled instead of guessing a toggle',async()=>{
 for(const [preset,id] of [['projector_power',E.projector],['tv_power',E.tv]])for(const value of ['unknown','unavailable']){
  const f=fixture(preset,{[id]:state(id,value)}),buttons=[...f.card.shadowRoot.querySelectorAll('button')];
  assert.equal(buttons.length,1);assert.equal(buttons[0].disabled,true);buttons[0].click();await flush();
  assert.deepEqual(f.calls,[]);assert.equal(f.hass.states[id].state,value);f.close();
 }
});
test('Known-off projector has exactly one canonical pair-aware Power action',async()=>{
 const f=fixture('projector_power',{[E.projector]:state(E.projector,'off')});
 assert.equal(f.card.shadowRoot.querySelectorAll('button').length,1);
 assert.equal(f.button('Питание').disabled,false);f.button('Питание').click();await flush();
 assert.deepEqual(f.calls,[['media_player','toggle',{entity_id:E.projector}]]);f.close();
});
test('Unknown mute is disabled; known mute sends its opposite without optimistic state updates',async()=>{
 const f=fixture('kodi');
 f.hass.states[E.kodi]=state(E.kodi,'on',{supported_features:65535});f.card.hass=f.hass;
 assert.equal(f.button('Звук').disabled,true);
 f.hass.states[E.kodi]=state(E.kodi,'on',{supported_features:65535,is_volume_muted:true});f.card.hass=f.hass;
 assert.equal(f.button('Звук').disabled,false);f.button('Звук').click();await flush();
 assert.deepEqual(f.calls,[['media_player','volume_mute',{entity_id:'media_player.projector',is_volume_muted:false}]]);
 assert.equal(f.hass.states[E.kodi].attributes.is_volume_muted,true);f.close();
});
test('Service error is visible, releases the pending control, and never invents appliance state',async()=>{
 const f=fixture('tv_power');f.hass.callService=async()=>{throw new Error('Transport disconnected');};
 f.button('Питание').click();await flush();
 assert.match(f.card.shadowRoot.querySelector('[role="alert"]').textContent,/Transport disconnected/);
 assert.equal(f.button('Питание').disabled,false);assert.equal(f.hass.states[E.tv].state,'on');f.close();
});
test('Missing service or advertised capability disables only the affected control',async()=>{
 const f=fixture('chromecast');
 f.hass.states[E.tv]=state(E.tv,'on',{supported_features:16385,is_volume_muted:false,media_control_entity_id:E.android});f.card.hass=f.hass;
 assert.equal(f.button('Пуск / пауза').disabled,false);assert.equal(f.button('Громче').disabled,true);assert.equal(f.button('OK').disabled,false);
 delete f.hass.services.remote.send_command;f.card.hass=f.hass;assert.equal(f.button('OK').disabled,true);f.close();
});

test('A native remote that reports off stays disabled even while passive display feedback is on',()=>{
 const native=fixture('samsung',{[E.samsungRemote]:state(E.samsungRemote,'off')});
 const player=fixture('chromecast',{[E.androidRemote]:state(E.androidRemote,'off')});
 assert.equal(native.button('OK').disabled,true);
 assert.equal(player.button('OK').disabled,true);
 native.close();player.close();
});
test('A pending Power request cannot be dispatched again before it finishes',async()=>{
 const f=fixture('projector_power');let complete;
 f.hass.callService=(...args)=>{f.calls.push(JSON.parse(JSON.stringify(args)));return new Promise(resolve=>{complete=resolve;});};
 f.button('Питание').click();f.button('Питание').click();await flush();
 assert.equal(f.calls.length,1);assert.equal(f.button('Питание').disabled,true);
 complete();await flush();assert.equal(f.button('Питание').disabled,false);f.close();
});

test('Android power without a Cast or MA session keeps navigation and only actual Android media capabilities',async()=>{
 const f=fixture('chromecast',{[E.cast]:state(E.cast,'off'),[E.android]:state(E.android,'on',{supported_features:1024})});
 assert.equal(f.button('OK').disabled,false);assert.equal(f.button('Громче').disabled,false);
 for(const label of ['Предыдущий','Пуск / пауза','Следующий','Звук'])assert.equal(f.button(label).disabled,true,label);
 f.button('Громче').click();await flush();
 assert.deepEqual(f.calls,[['media_player','volume_up',{entity_id:E.tv}]]);f.close();
});
test('Missing or unavailable selected media owner disables transport but not Android navigation',()=>{
 for(const owner of [null,'media_player.missing',E.cast]){
  const f=fixture('chromecast',{[E.tv]:state(E.tv,'on',{supported_features:65535,media_control_entity_id:owner}),[E.cast]:state(E.cast,'unavailable'),[E.android]:state(E.android,'on',{supported_features:0})});
  assert.equal(f.button('OK').disabled,false);
  for(const label of ['Предыдущий','Пуск / пауза','Следующий','Тише','Звук','Громче'])assert.equal(f.button(label).disabled,true,label);
  f.close();
 }
});
test('Play-only capability cannot enable a play/pause action requiring both bits',()=>{
 const f=fixture('chromecast',{[E.android]:state(E.android,'on',{supported_features:16384})});
 assert.equal(f.button('Пуск / пауза').disabled,true);assert.equal(f.button('OK').disabled,false);f.close();
});
test('Cast fallback uses observed mute of the actual Android recipient',async()=>{
 const f=fixture('chromecast',{
  [E.tv]:state(E.tv,'playing',{supported_features:65535,media_control_entity_id:E.cast,is_volume_muted:false}),
  [E.cast]:state(E.cast,'playing',{supported_features:16385,is_volume_muted:false}),
  [E.android]:state(E.android,'on',{supported_features:1032,is_volume_muted:true}),
 });
 assert.equal(f.button('Звук').disabled,false);f.button('Звук').click();await flush();
 assert.deepEqual(f.calls,[['media_player','volume_mute',{entity_id:E.tv,is_volume_muted:false}]]);f.close();
});
test('Kodi missing volume and mute support disables those controls despite broad canonical features',()=>{
 const f=fixture('kodi',{[E.kodi]:state(E.kodi,'on',{supported_features:16385})});
 assert.equal(f.button('OK').disabled,false);assert.equal(f.button('Пуск / пауза').disabled,false);
 for(const label of ['Тише','Звук','Громче'])assert.equal(f.button(label).disabled,true,label);f.close();
});
test('Kodi track navigation goes to the supported native Kodi service',async()=>{
 const f=fixture('kodi',{[E.projector]:state(E.projector,'on',{supported_features:16385,paired_player_entity_id:E.kodi})});
 assert.equal(f.button('Следующий').disabled,false);f.button('Следующий').click();await flush();
 assert.deepEqual(f.calls,[['media_player','media_next_track',{entity_id:E.kodi}]]);f.close();
});

test('An IR-only outage leaves working Kodi navigation enabled and disables Power and native IR controls',async()=>{
 const overrides={[E.ir]:state(E.ir,'unavailable')};
 const player=fixture('kodi',overrides),power=fixture('projector_power',overrides),native=fixture('projector',overrides);
 assert.equal(player.button('OK').disabled,false);
 assert.equal(power.button('Питание').disabled,true);
 assert.ok([...native.card.shadowRoot.querySelectorAll('button')].every(b=>b.disabled));
 player.button('OK').click();power.button('Питание').click();native.button('OK').click();await flush();
 assert.deepEqual(player.calls,[['kodi','call_method',{entity_id:E.kodi,method:'Input.Select'}]]);
 assert.deepEqual(power.calls,[]);assert.deepEqual(native.calls,[]);
 player.close();power.close();native.close();
});


test('Native TV menu reports canonical power despite contradictory Samsung feedback',async()=>{
 const cases=[
  {tv:'off',native:'on',expected:'off',blocked:true},
  {tv:'unknown',native:'on',expected:'unknown',blocked:true},
  {tv:'on',native:'off',expected:'on',blocked:false},
  {tv:'off',native:'on',pending:true,expected:'Включается…',blocked:true},
  {tv:'on',native:'off',pending:false,expected:'Выключается…',blocked:false},
 ];
 for(const item of cases){
  const attributes=typeof item.pending==='boolean'?{power_sync_target:item.pending}:{};
  const f=fixture('samsung',{
   [E.tv]:state(E.tv,item.tv,attributes),
   [E.samsung]:state(E.samsung,item.native,{supported_features:65535,source_list:['TV','HDMI']}),
  });
  assert.equal(f.card.shadowRoot.querySelector('.status').textContent,item.expected);
  assert.equal(f.button('OK').disabled,item.blocked);
  if(item.blocked){f.button('OK').click();await flush();assert.deepEqual(f.calls,[]);}
  f.close();
 }
});
