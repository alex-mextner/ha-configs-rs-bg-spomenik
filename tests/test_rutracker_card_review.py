# Preserve the repository's existing nonpackage unittest discovery and assertions.
# ruff: noqa: INP001, PT009
"""Offline release-receipt, play admission, and native-daemon boundary checks."""

from __future__ import annotations

import runpy
import types
import unittest
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

boundary = types.SimpleNamespace(
    **runpy.run_path(str(Path(__file__).with_name("test_rutracker_search_behavior.py")))
)

if TYPE_CHECKING:
    from collections.abc import Callable


class CardReviewTests(unittest.TestCase):
    """Exercise the real JavaScript with bounded asynchronous service doubles."""

    run_card_case = boundary.CardBehaviorTests.run_card_case

    def test_play_admission_covers_different_hashes_but_not_download_controls(
        self,
    ) -> None:
        self.run_card_case(r"""
const Card=registry.get("transmission-torrents-card");const card=new Card();card.setConfig({});
const wait=deferred();const calls=[];
card._hass={states:{[card.config.status_entity]:{state:"idle"}},callService:async(domain,service,data)=>{
  calls.push({domain,service,data});
  if(domain==="script") await wait.promise;
  return {response:{ok:true}};
}};
card._snapshotReady=true;card._snapshotEntry=card.config.entry_id;card._lastRefresh=Date.now();
card._playbackSupported=true;card._refreshTorrents=async()=>{};card._scheduleRefresh=()=>{};
card._serviceTorrents=["a","b"].map((letter,index)=>({id:index+7,name:letter,hash_string:letter.repeat(40),status:"stopped"}));
const button=(action,letter)=>({disabled:false,dataset:{action,id:letter==="a"?"7":"8",name:letter,hash:letter.repeat(40)}});
const first=card._handleClick(click(button("play","a")));
const playButtons=card.shadowRoot.innerHTML.match(/<button[^>]*data-action="play"[^>]*>/g);
assert.equal(playButtons.length,2);for(const b of playButtons)assert.match(b,/ disabled/);
await card._handleClick(click(button("play","b")));
assert.equal(calls.filter(x=>x.domain==="script").length,1);
await card._handleClick(click(button("stop","b")));
assert.equal(calls.filter(x=>x.service==="torrent_action").length,1);
wait.resolve();await first;
await card._handleClick(click(button("play","b")));
assert.equal(calls.filter(x=>x.domain==="script").length,2);
""")

    def test_completed_add_receipts_do_not_follow_a_new_search_or_release(self) -> None:
        self.run_card_case(r"""
for(const change of ["timestamp","token","both"]) {
  const card=resultsCard();card._selectResult=async()=>{};
  card._hass.callService=async()=>({response:{ok:true,title:"Captured release"}});
  await card._downloadResult("rt-1");
  assert.match(card.shadowRoot.innerHTML,/Добавлено: Captured release/);
  const attrs=card._hass.states[card.config.entity].attributes;
  if(change!=="token")attrs.searched_at="next-search";
  if(change!=="timestamp")attrs.results[0].release_token="b".repeat(64);
  card.hass=card._hass;
  assert.doesNotMatch(card.shadowRoot.innerHTML,/Добавлено: Captured release/);
}
""")

    def test_late_add_receipt_cannot_overwrite_replacement_pending_or_success(
        self,
    ) -> None:
        self.run_card_case(r"""
const card=resultsCard();card._selectResult=async()=>{};
const old=deferred(),fresh=deferred(),oldSent=deferred(),freshSent=deferred();let sent=0;
card._hass.callService=async()=>{sent++;(sent===1?oldSent:freshSent).resolve();return sent===1?old.promise:fresh.promise;};
const first=card._downloadResult("rt-1");await oldSent.promise;
assert.equal(sent,1);
const attrs=card._hass.states[card.config.entity].attributes;
attrs.searched_at="next-search";attrs.results[0].release_token="b".repeat(64);card.hass=card._hass;
assert.doesNotMatch(card.shadowRoot.innerHTML,/Отправляю в Transmission/);
const second=card._downloadResult("rt-1");await freshSent.promise;
assert.equal(sent,2);
old.resolve({response:{ok:true,title:"Old receipt"}});await first;
assert.doesNotMatch(card.shadowRoot.innerHTML,/Old receipt/);
assert.match(card.shadowRoot.innerHTML,/Отправляю в Transmission/);
fresh.resolve({response:{ok:true,title:"New receipt"}});await second;
assert.match(card.shadowRoot.innerHTML,/Добавлено: New receipt/);
assert.equal(card._pendingDownloads.size,0);
""")

    def test_play_is_disabled_for_a_second_native_daemon(self) -> None:
        self.run_card_case(r"""
for(const supported of [false,undefined]) {
  const Card=registry.get("transmission-torrents-card");const card=new Card();card.setConfig({entry_id:"local"});
  const calls=[];const hash="a".repeat(40);
  card._scheduleRefresh=()=>{};
  card._hass={states:{[card.config.status_entity]:{state:"idle"}},callService:async(domain,service,data)=>{
    calls.push({domain,service,data});
    if(service==="get_torrents")return {response:{
      playback_supported:data.entry_id==="local"?true:supported,
      torrents:[{id:7,name:"Same hash",hash_string:hash,status:"stopped"}]
    }};
    return {response:{ok:true}};
  }};
  const button=(action)=>({disabled:false,dataset:{action,id:"7",name:"Same hash",hash}});
  await card._refreshTorrents(true);
  await card._handleClick(click(button("play")));
  assert.equal(calls.filter(x=>x.domain==="script").length,1);
  card.setConfig({entry_id:"remote"});await card._refreshTorrents(true);
  const play=card.shadowRoot.innerHTML.match(/<button[^>]*data-action="play"[^>]*>/)[0];
  assert.match(play,/ disabled/);
  await card._handleClick(click(button("play")));
  assert.equal(calls.filter(x=>x.domain==="script").length,1);
  await card._handleClick(click(button("stop")));
  const stop=calls.find(x=>x.service==="torrent_action");
  assert.equal(stop.data.entry_id,"remote");assert.equal(stop.data.torrent_hash,hash);
}
""")

    def test_completed_add_preserves_another_clients_shared_input(self) -> None:
        self.run_card_case(r"""
const Add=registry.get("transmission-add-card"),add=new Add();add.setConfig({});
const original="magnet:?xt=urn:btih:"+"a".repeat(40);
const newer="magnet:?xt=urn:btih:"+"b".repeat(40);
const fields={torrent:original,labels:"",downloadPath:"/downloads"},shared={};
const waiting=deferred(),started=deferred(),writes=[];
add._hass={states:{}};
add._field=name=>fields[name];add._setField=(name,value)=>{fields[name]=value;};
add._setStatus=()=>{};
add._setHelper=async(entity,value)=>{
 shared[entity]=value;add._hass.states[entity]={state:value};
 writes.push({entity,value});return true;
};
add._sendTorrent=async value=>{assert.equal(value,original);started.resolve();await waiting.promise;};
const button={disabled:false},running=add._addTorrent(button);await started.promise;
shared[add.config.torrent_entity]=newer;
add._hass.states[add.config.torrent_entity]={state:newer};
waiting.resolve();await running;
assert.equal(shared[add.config.torrent_entity],newer);
assert.equal(add._hass.states[add.config.torrent_entity].state,newer);
assert.equal(fields.torrent,"");assert.equal(button.disabled,false);
assert.equal(writes.filter(row=>row.entity===add.config.torrent_entity&&row.value==="").length,0);
""")


class NativePlaybackBindingTests(unittest.IsolatedAsyncioTestCase):
    """Use real snapshot code and explicit native API URLs, without daemon traffic."""

    def setUp(self) -> None:
        self.module = boundary.load_subject().transmission_snapshot
        self.api = types.SimpleNamespace(url="http://172.20.0.1:9091/transmission/rpc")
        self.api.get_torrents = Mock(
            return_value=[
                types.SimpleNamespace(
                    formatted={"id": 7, "name": "Same hash"},
                    hashString="a" * 40,
                    error_string="",
                )
            ]
        )
        self.coordinator = types.SimpleNamespace(api=self.api)
        self.module.async_get_config_entry = Mock(
            return_value=types.SimpleNamespace(runtime_data=self.coordinator)
        )
        self.hass = types.SimpleNamespace(
            data={
                self.module.DOMAIN: {
                    "config": {
                        "media_bridge_url": "http://172.20.0.1:8787",
                        "media_bridge_token": "fixture",
                    }
                }
            },
            async_add_executor_job=AsyncMock(side_effect=lambda job: job()),
        )
        self.call = types.SimpleNamespace(hass=self.hass, data={"entry_id": "local"})

    async def test_native_entry_affinity_uses_the_actual_rpc_url(self) -> None:
        for entry, url, expected in (
            ("local", "http://user:password@172.20.0.1:9091/transmission/rpc", True),
            ("second", "http://192.0.2.25:9091/transmission/rpc", False),
        ):
            with self.subTest(entry=entry):
                self.call.data["entry_id"] = entry
                self.api.url = url
                response = await self.module.async_get_torrents(self.call)
                self.assertIs(response.get("playback_supported"), expected)
                self.assertEqual(response["torrents"][0]["hash_string"], "a" * 40)
                self.module.async_get_config_entry.assert_called_with(
                    self.hass, "transmission", entry
                )

    async def test_unknown_endpoint_or_bridge_config_cannot_enable_play(self) -> None:
        for native_url in (
            "http://172.20.0.1:9092/transmission/rpc",
            "http://172.20.0.1:9091/other/rpc",
            "https://172.20.0.1:9091/transmission/rpc",
            "http://172.20.0.1:9091/transmission/rpc?other=true",
            "not a URL",
        ):
            with self.subTest(native_url=native_url):
                self.api.url = native_url
                response = await self.module.async_get_torrents(self.call)
                self.assertTrue(response.get("playback_supported") is False)
        self.api.url = "http://172.20.0.1:9091/transmission/rpc"
        self.hass.data[self.module.DOMAIN]["config"] = {}
        response = await self.module.async_get_torrents(self.call)
        self.assertTrue(response.get("playback_supported") is False)

    async def test_rpc_url_change_during_snapshot_cannot_grant_play(self) -> None:
        def changed(
            job: Callable[[], list[types.SimpleNamespace]],
        ) -> list[types.SimpleNamespace]:
            rows = job()
            self.api.url = "http://192.0.2.25:9091/transmission/rpc"
            return rows

        self.hass.async_add_executor_job = AsyncMock(side_effect=changed)
        response = await self.module.async_get_torrents(self.call)
        self.assertTrue(response.get("playback_supported") is False)
        self.assertEqual(len(response["torrents"]), 1)


if __name__ == "__main__":
    unittest.main()
