"""Explicit source-registration recovery stays bound to the displayed release."""

# Preserve the repository's existing nonpackage unittest discovery and assertions.
# ruff: noqa: INP001
from __future__ import annotations

import runpy
import types
import unittest
from pathlib import Path

boundary = types.SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_rutracker_search_behavior.py")))
)

RECEIPT_JS = r"""
const receipt={version:1,binding:{transmission_url:"http://127.0.0.1:9091/transmission/rpc",media_bridge_url:"http://127.0.0.1:8787"},source:{hash:"a".repeat(40),source_url:"https://rutracker.org/forum/viewtopic.php?t=1",source_name:"RuTracker",title:"Captured series",media_type:"series",managed_queue:true,start_after_setup:false,creation_instance:{id:7,daemon_epoch:"00000000-0000-4000-8000-000000000001:123:456"}}};
const busy={ok:true,title:"Captured series",warning:"Очередь занята",source_recovery:receipt,source_recovery_retryable:true};
const retryButton=()=>({disabled:false,dataset:{action:"retry-source",id:"rt-1"}});
"""


class SourceRecoveryCardTests(unittest.TestCase):
    """Use the real card and only mock the authenticated service boundary."""

    run_card_case = boundary.CardBehaviorTests.run_card_case

    def test_busy_add_waits_for_an_explicit_click_and_keeps_original_pause(
        self,
    ) -> None:
        self.run_card_case(
            RECEIPT_JS
            + r"""
const card=resultsCard();card._selectResult=async()=>{};const calls=[];
card._hass.callService=async(domain,service,data)=>{calls.push({domain,service,data});return {response:service==="add"?busy:{ok:true}};};
await card._downloadResult("rt-1");
assert.equal(calls.length,1);assert.match(card.shadowRoot.innerHTML,/data-action="retry-source"/);
await card._handleClick(click(retryButton()));
assert.equal(calls.length,2);assert.equal(calls[1].domain,"rutracker_transmission");
assert.equal(calls[1].service,"retry_source_registration");assert.deepEqual(JSON.parse(JSON.stringify(calls[1].data)),{receipt});
assert.equal(calls[1].data.receipt.source.start_after_setup,false);
assert.doesNotMatch(card.shadowRoot.innerHTML,/data-action="retry-source"/);
assert.match(card.shadowRoot.innerHTML,/Настройка очереди принята/);
"""
        )

    def test_busy_retry_remains_explicit_and_retains_the_original_receipt(self) -> None:
        self.run_card_case(
            RECEIPT_JS
            + r"""
const card=resultsCard();card._selectResult=async()=>{};const calls=[];
card._hass.callService=async(domain,service,data)=>{calls.push({domain,service,data});return {response:service==="add"?busy:{...busy,ok:false,error_code:"source_registration_busy"}};};
await card._downloadResult("rt-1");await card._handleClick(click(retryButton()));
await Promise.resolve();assert.equal(calls.length,2);
assert.match(card.shadowRoot.innerHTML,/data-action="retry-source"/);
await card._handleClick(click(retryButton()));assert.equal(calls.length,3);
assert.deepEqual(JSON.parse(JSON.stringify(calls[2].data.receipt)),receipt);assert.equal(calls.filter(x=>x.service==="add").length,1);
"""
        )

    def test_pending_retry_blocks_duplicate_retry_and_add(self) -> None:
        self.run_card_case(
            RECEIPT_JS
            + r"""
const card=resultsCard();card._selectResult=async()=>{};const calls=[];const wait=deferred(),sent=deferred();
card._hass.callService=async(domain,service,data)=>{calls.push({domain,service,data});if(service==="add")return {response:busy};sent.resolve();return wait.promise;};
await card._downloadResult("rt-1");const first=card._handleClick(click(retryButton()));await sent.promise;
await card._handleClick(click(retryButton()));await card._downloadResult("rt-1");assert.equal(calls.length,2);
wait.resolve({response:{ok:true}});await first;assert.equal(card._pendingDownloads.size,0);
"""
        )

    def test_recovery_does_not_follow_a_new_search_or_release(self) -> None:
        self.run_card_case(
            RECEIPT_JS
            + r"""
for(const change of ["timestamp","token","service"]) {
 const card=resultsCard();card._selectResult=async()=>{};const calls=[];
 card._hass.callService=async(domain,service,data)=>{calls.push({domain,service,data});return {response:busy};};
 await card._downloadResult("rt-1");const attrs=card._hass.states[card.config.entity].attributes;
 if(change==="timestamp")attrs.searched_at="new-search";
 if(change==="token")attrs.results[0].release_token="b".repeat(64);
 if(change==="service")card.config.add_service="script.other_add";
 card.hass=card._hass;assert.doesNotMatch(card.shadowRoot.innerHTML,/data-action="retry-source"/);
 await card._handleClick(click(retryButton()));assert.equal(calls.length,1);
}
"""
        )

    def test_unknown_retry_result_does_not_offer_an_automatic_replay(self) -> None:
        self.run_card_case(
            RECEIPT_JS
            + r"""
const card=resultsCard();card._selectResult=async()=>{};const calls=[];
card._hass.callService=async(domain,service,data)=>{calls.push({domain,service,data});if(service==="add")return {response:busy};throw new Error("Connection lost");};
await card._downloadResult("rt-1");await card._handleClick(click(retryButton()));
assert.equal(calls.length,2);assert.doesNotMatch(card.shadowRoot.innerHTML,/data-action="retry-source"/);
await card._handleClick(click(retryButton()));assert.equal(calls.length,2);
assert.match(card.shadowRoot.innerHTML,/Connection lost/);
"""
        )

    def test_late_retry_result_cannot_replace_new_release_feedback(self) -> None:
        self.run_card_case(
            RECEIPT_JS
            + r"""
const card=resultsCard();card._selectResult=async()=>{};const pending=deferred(),sent=deferred();let adds=0;
card._hass.callService=async(domain,service)=>{if(service==="add")return {response:++adds===1?busy:{ok:true,title:"New release"}};sent.resolve();return pending.promise;};
await card._downloadResult("rt-1");const old=card._handleClick(click(retryButton()));await sent.promise;
card._hass.states[card.config.entity].attributes.results[0].release_token="b".repeat(64);
card.hass=card._hass;await card._downloadResult("rt-1");assert.match(card.shadowRoot.innerHTML,/Добавлено: New release/);
pending.resolve({response:{...busy,ok:false}});await old;
assert.match(card.shadowRoot.innerHTML,/Добавлено: New release/);assert.doesNotMatch(card.shadowRoot.innerHTML,/data-action="retry-source"/);
"""
        )

    def test_changed_retry_receipt_is_not_adopted(self) -> None:
        self.run_card_case(
            RECEIPT_JS
            + r"""
const card=resultsCard();card._selectResult=async()=>{};const calls=[];
const changed=JSON.parse(JSON.stringify(receipt));changed.source.creation_instance.id=9;
card._hass.callService=async(domain,service,data)=>{calls.push({service,data});return {response:service==="add"?busy:{...busy,ok:false,source_recovery:changed}};};
await card._downloadResult("rt-1");await card._handleClick(click(retryButton()));
assert.equal(card._resultFeedback("rt-1").recovery.receipt.source.creation_instance.id,7);
assert.equal(card._resultFeedback("rt-1").recovery.retryable,false);
await card._handleClick(click(retryButton()));assert.equal(calls.length,2);
"""
        )


MANUAL_JS = r"""
const manualCard=(options={})=>{
 const Card=registry.get("transmission-add-card"),card=new Card(),listeners={};
 const elements={torrent:{value:"https://rutracker.org/forum/viewtopic.php?t=1"},labels:{value:""},downloadPath:{value:"/downloads"},status:{},add:{disabled:false,dataset:{action:"add"}},sourceRetry:{hidden:true,disabled:false,dataset:{action:"retry-source"}}};
 card.attachShadow=()=>{card.shadowRoot={innerHTML:"",addEventListener:(type,handler)=>{listeners[type]=handler;},getElementById:id=>elements[id]};};
 card.setConfig(options.config||{});if(options.hass){card.hass=options.hass;}else{card._hass={states:{}};card._render();card._setHelper=async()=>{};}
 card._elements=elements;card._listeners=listeners;return card;
};
"""


class ManualSourceRecoveryCardTests(unittest.TestCase):
    """Manual topic additions retain only their own explicit recovery action."""

    run_card_case = boundary.CardBehaviorTests.run_card_case

    def test_manual_topic_busy_has_an_explicit_retry_without_another_add(self) -> None:
        self.run_card_case(
            RECEIPT_JS
            + MANUAL_JS
            + r"""
const card=manualCard(),calls=[];
card._hass.callService=async(domain,service,data)=>{calls.push({domain,service,data});return {response:service==="add"?busy:{ok:true}};};
await card._addTorrent(card._elements.add);
assert.match(card.shadowRoot.innerHTML,/data-action="retry-source"/);
assert.equal(card._elements.sourceRetry.hidden,false);assert.equal(card._elements.torrent.value,"");
await card._handleClick(click(card._elements.sourceRetry));
assert.equal(calls.length,2);assert.equal(calls.filter(x=>x.service==="add").length,1);
assert.equal(calls[1].service,"retry_source_registration");assert.deepEqual(JSON.parse(JSON.stringify(calls[1].data)),{receipt});
assert.equal(card._elements.sourceRetry.hidden,true);assert.match(card._elements.status.textContent,/Настройка очереди принята/);
"""
        )

    def test_manual_recovery_is_invalidated_by_input_config_or_clear(self) -> None:
        self.run_card_case(
            RECEIPT_JS
            + MANUAL_JS
            + r"""
for(const action of ["input","config","clear"]) {
 const card=manualCard(),calls=[];card._hass.callService=async(domain,service,data)=>{calls.push({service,data});return {response:busy};};
 await card._addTorrent(card._elements.add);assert.equal(card._elements.sourceRetry.hidden,false);
 if(action==="input"){card._elements.torrent.value="new user input";card._listeners.input({target:{tagName:"INPUT",id:"torrent"}});}
 if(action==="config")card.setConfig({torrent_entity:"input_text.other"});
 if(action==="clear")await card._handleClick(click({disabled:false,dataset:{action:"clear"}}));
 await card._handleClick(click(card._elements.sourceRetry));
 assert.equal(calls.length,1);assert.equal(card._elements.sourceRetry.hidden,true);
}
"""
        )

    def test_pending_manual_retry_cannot_replay_or_overwrite_new_input(self) -> None:
        self.run_card_case(
            RECEIPT_JS
            + MANUAL_JS
            + r"""
const card=manualCard(),calls=[],pending=deferred(),started=deferred();
card._hass.callService=async(domain,service,data)=>{calls.push({service,data});if(service==="add")return {response:busy};started.resolve();return pending.promise;};
await card._addTorrent(card._elements.add);
const running=card._handleClick(click(card._elements.sourceRetry));await started.promise;
await card._retrySourceRegistration();card._elements.torrent.value="new input";card._listeners.input({target:{tagName:"INPUT",id:"torrent"}});
const inputStatus=card._elements.status.textContent;assert.match(inputStatus,/Поле раздачи изменено/);await card._addTorrent(card._elements.add);assert.equal(calls.length,2);
pending.resolve({response:{ok:true}});await running;
assert.equal(card._elements.status.textContent,inputStatus);assert.equal(card._elements.torrent.value,"new input");
assert.equal(card._elements.sourceRetry.hidden,true);assert.equal(card._elements.add.disabled,false);
"""
        )

    def test_manual_uncertain_or_changed_receipt_never_replays(self) -> None:
        self.run_card_case(
            RECEIPT_JS
            + MANUAL_JS
            + r"""
for(const failure of ["network","changed"]){
 const card=manualCard(),calls=[];card._hass.callService=async(domain,service,data)=>{
  calls.push({service,data});if(service==="add")return {response:busy};
  if(failure==="network")throw new Error("Connection lost");
  const changed=JSON.parse(JSON.stringify(receipt));changed.source.creation_instance.id=8;
  return {response:{...busy,ok:false,source_recovery:changed}};
 };
 await card._addTorrent(card._elements.add);await card._handleClick(click(card._elements.sourceRetry));
 await card._retrySourceRegistration();assert.equal(calls.length,2);assert.equal(card._elements.sourceRetry.hidden,true);
}
"""
        )

    def test_late_manual_add_cannot_restore_recovery_after_input_changes(self) -> None:
        self.run_card_case(
            RECEIPT_JS
            + MANUAL_JS
            + r"""
const card=manualCard(),pending=deferred(),started=deferred();let calls=0;
card._hass.callService=async()=>{calls++;started.resolve();return pending.promise;};
const running=card._addTorrent(card._elements.add);await started.promise;
card._elements.torrent.value="new user input";card._listeners.input({target:{tagName:"INPUT",id:"torrent"}});const inputStatus=card._elements.status.textContent;assert.match(inputStatus,/Поле раздачи изменено/);
pending.resolve({response:busy});await running;
assert.equal(card._elements.status.textContent,inputStatus);assert.equal(card._elements.torrent.value,"new user input");
assert.equal(card._elements.sourceRetry.hidden,true);await card._retrySourceRegistration();assert.equal(calls,1);
"""
        )

    def test_download_helper_reconfiguration_updates_only_the_bound_field(self) -> None:
        """Hydrate the new path before Add without overwriting unrelated typing."""
        self.run_card_case(
            RECEIPT_JS
            + MANUAL_JS
            + r"""
const calls=[],states={
 "input_text.transmission_torrent":{state:"https://rutracker.org/forum/viewtopic.php?t=1"},
 "input_text.transmission_labels":{state:"owner labels"},
 "input_text.first_path":{state:"/first"},"input_text.second_path":{state:"/second"},
};
const card=manualCard({config:{download_path_entity:"input_text.first_path"},hass:{states,callService:async(domain,service,data)=>{
 calls.push({domain,service,data});return {response:{ok:true,title:"Selected topic"}};
}}});
assert.equal(card._elements.downloadPath.value,"/first");
card._elements.torrent.value="https://rutracker.org/forum/viewtopic.php?t=2";
card._listeners.input({target:{tagName:"INPUT",id:"torrent"}});
card._elements.labels.value="Typed labels";card._listeners.input({target:{tagName:"INPUT",id:"labels"}});
card.setConfig({download_path_entity:"input_text.second_path"});
assert.equal(card._elements.torrent.value,"https://rutracker.org/forum/viewtopic.php?t=2");
assert.equal(card._elements.labels.value,"Typed labels");assert.equal(card._elements.downloadPath.value,"/second");
assert.equal(calls.length,0);
await card._handleClick(click(card._elements.add));
const helpers=calls.filter(call=>call.domain==="input_text");
assert.equal(helpers.length,3);
assert.deepEqual(helpers.map(call=>[call.data.entity_id,call.data.value]),[
 ["input_text.transmission_torrent","https://rutracker.org/forum/viewtopic.php?t=2"],
 ["input_text.transmission_labels","Typed labels"],["input_text.second_path","/second"],
]);
assert.equal(helpers.find(call=>call.data.entity_id==="input_text.second_path").data.value,"/second");
assert.equal(helpers.some(call=>call.data.entity_id==="input_text.first_path"),false);
assert.equal(helpers.some(call=>call.data.entity_id==="input_text.transmission_torrent"&&call.data.value===""),false);
assert.equal(card._elements.torrent.value,"");
const add=calls.find(call=>call.domain==="rutracker_transmission"&&call.service==="add");
assert.equal(add.data.download_dir,"/second");assert.equal(add.data.labels,"Typed labels");
assert.equal(add.data.magnet,"https://rutracker.org/forum/viewtopic.php?t=2");
"""
        )

    def test_labels_and_path_edits_preserve_pending_add_outcomes(self) -> None:
        """Report a real Add result while preserving unrelated edited fields."""
        self.run_card_case(
            RECEIPT_JS
            + MANUAL_JS
            + r"""
for(const field of ["labels","downloadPath"]){for(const success of [true,false]){
 const card=manualCard(),pending=deferred(),started=deferred(),calls=[];
 card._hass.callService=async(domain,service,data)=>{calls.push({service,data});started.resolve();return pending.promise;};
 const running=card._handleClick(click(card._elements.add));await started.promise;
 card._elements[field].value=field==="labels"?"Edited labels":"/edited/path";
 card._listeners.input({target:{tagName:"INPUT",id:field}});
 pending.resolve({response:success?busy:{ok:false,error:"challenge_required"}});await running;
 assert.equal(calls.length,1);assert.equal(calls[0].data.labels,"");assert.equal(calls[0].data.download_dir,"/downloads");
 assert.equal(card._elements[field].value,field==="labels"?"Edited labels":"/edited/path");
 assert.doesNotMatch(card._elements.status.textContent,/Отправляю|Повторяю/);
 assert.match(card._elements.status.textContent,success?/Очередь занята/:/challenge_required/);
 assert.equal(card._elements.sourceRetry.hidden,!success);assert.equal(card._elements.add.disabled,false);
 if(success)assert.deepEqual(JSON.parse(JSON.stringify(card._manualRecovery.receipt)),receipt);
}}
"""
        )

    def test_labels_and_path_edits_preserve_pending_retry_outcomes(self) -> None:
        """Keep the original explicit receipt through unrelated input edits."""
        self.run_card_case(
            RECEIPT_JS
            + MANUAL_JS
            + r"""
for(const field of ["labels","downloadPath"]){for(const success of [true,false]){
 const card=manualCard(),pending=deferred(),started=deferred(),calls=[];
 card._hass.callService=async(domain,service,data)=>{
  calls.push({service,data});if(service==="add")return {response:busy};started.resolve();return pending.promise;
 };
 await card._handleClick(click(card._elements.add));
 const running=card._handleClick(click(card._elements.sourceRetry));await started.promise;
 card._elements[field].value=field==="labels"?"Edited labels":"/edited/path";
 card._listeners.input({target:{tagName:"INPUT",id:field}});
 await card._retrySourceRegistration();await card._addTorrent(card._elements.add);assert.equal(calls.length,2);
 pending.resolve({response:success?{ok:true}:{...busy,ok:false,warning:"Still busy"}});await running;
 assert.equal(calls.length,2);assert.deepEqual(JSON.parse(JSON.stringify(calls[1].data.receipt)),receipt);
 assert.equal(card._elements[field].value,field==="labels"?"Edited labels":"/edited/path");
 assert.doesNotMatch(card._elements.status.textContent,/Отправляю|Повторяю/);
 assert.match(card._elements.status.textContent,success?/Настройка очереди принята/:/Still busy/);
 assert.equal(card._elements.sourceRetry.hidden,success);assert.equal(card._elements.add.disabled,false);
 if(!success)assert.deepEqual(JSON.parse(JSON.stringify(card._manualRecovery.receipt)),receipt);
}}
"""
        )

    def test_clear_during_add_or_retry_keeps_its_nonpending_feedback(self) -> None:
        """Do not restore old recovery or pending feedback after explicit Clear."""
        self.run_card_case(
            RECEIPT_JS
            + MANUAL_JS
            + r"""
for(const operation of ["add","retry"]){
 const card=manualCard(),pending=deferred(),started=deferred(),calls=[];
 card._hass.callService=async(domain,service,data)=>{
  calls.push({service,data});if(operation==="retry"&&service==="add")return {response:busy};
  started.resolve();return pending.promise;
 };
 if(operation==="retry")await card._handleClick(click(card._elements.add));
 const button=operation==="add"?card._elements.add:card._elements.sourceRetry;
 const running=card._handleClick(click(button));await started.promise;
 await card._handleClick(click({disabled:false,dataset:{action:"clear"}}));
 assert.equal(card._elements.status.textContent,"Поле очищено.");assert.equal(card._elements.torrent.value,"");
 pending.resolve({response:operation==="add"?busy:{ok:true}});await running;
 assert.equal(card._elements.status.textContent,"Поле очищено.");assert.equal(card._elements.torrent.value,"");
 assert.equal(card._elements.sourceRetry.hidden,true);assert.equal(card._elements.add.disabled,false);
 const count=calls.length;await card._retrySourceRegistration();assert.equal(calls.length,count);
}
"""
        )


if __name__ == "__main__":
    unittest.main()
