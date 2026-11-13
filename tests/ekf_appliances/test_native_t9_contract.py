"""Real HA Script boundary for guarded Chromecast T9 editor operations."""
import asyncio
import unittest
from homeassistant.helpers.trace import trace_clear, trace_get
from test_kodi_t9_contract import T9ContractFixture

class NativeT9ContractTests(T9ContractFixture, unittest.IsolatedAsyncioTestCase):
    async def test_four_text_operations_use_one_generic_native_service_each(self):
        rows = [("t9_send_char", {"char":"a","mode":"add"}, "insert"),
                ("t9_send_char", {"char":"b","mode":"cycle"}, "replace_previous"),
                ("t9_backspace", {}, "delete_backward"),
                ("t9_commit", {}, "submit")]
        for name, variables, operation in rows:
            with self.subTest(operation=operation):
                self.calls.clear()
                await self.run_t9(name,pair="tv",native=False,**variables)
                self.assertEqual(len(self.calls),1)
                service, data = self.calls[0]
                self.assertEqual(service,"androidtv_remote.edit_text")
                self.assertEqual(data["operation"],operation)
                target = data.get("entity_id")
                self.assertIn("remote.televizor", target if isinstance(target,list) else [target])

    async def test_cycle_is_one_range_edit_without_a_delete_key_or_kodi_call(self):
        self.text,self.cursor = "preaFIX",4
        await self.run_t9("t9_send_char",char="b",mode="cycle",pair="tv",native=False)
        self.assertEqual(self.text,"prebFIX")
        self.assertEqual([name for name,_ in self.calls],["androidtv_remote.edit_text"])
        self.assertEqual(self.calls[0][1]["operation"],"replace_previous")

    async def test_literal_space_and_digit_survive_actual_ha_native_templates(self):
        self.text,self.cursor = "",0
        for char in ("a","space","1"):
            await self.run_t9("t9_send_char",char=char,mode="add",pair="tv",native=False)
        self.assertEqual(self.text,"a 1")
        self.assertEqual([data["text"] for _,data in self.calls],["a"," ","1"])

    async def test_native_target_does_not_edit_or_submit_android_keyboard(self):
        for name in ("t9_backspace","t9_commit"):
            await self.run_t9(name,pair="tv",native=True)
        self.assertEqual(self.calls,[])

    async def test_unverified_or_missing_entity_response_stops_before_success(self):
        for response in ({"remote.televizor":{"verified":False}}, {}, {"verified":True}):
            for name,variables in (("t9_send_char",{"char":"a","mode":"add"}),
                                   ("t9_backspace",{}),("t9_commit",{})):
                with self.subTest(response=response,operation=name):
                    self.native_response=response
                    self.completed_operations.clear()
                    self.calls.clear()
                    trace_clear()
                    await self.run_t9(name,pair="tv",native=False,**variables)
                    self.assertEqual(self.completed_operations,[])
                    nodes=[item.as_dict() for group in (trace_get(clear=False) or {}).values() for item in group]
                    self.assertTrue(any(node.get("result",{}).get("error") is True for node in nodes))
                    self.assertFalse(any(service=="remote.send_command" for service,_ in self.calls))

    async def test_commit_and_delete_stay_after_already_queued_native_characters(self):
        for final,expected in (("backspace","delete_backward"),("commit","submit")):
            with self.subTest(final=final):
                self.calls.clear()
                self.block_first_native=True
                self.bridge_entered=asyncio.Event()
                self.bridge_release=asyncio.Event()
                tasks=[]
                try:
                    tasks.append(asyncio.create_task(self.run_t9("t9_send_char",char="a",mode="add",pair="tv",native=False)))
                    await asyncio.wait_for(self.bridge_entered.wait(),1)
                    tasks.append(asyncio.create_task(self.run_t9("t9_send_char",char="d",mode="add",pair="tv",native=False)))
                    for _ in range(20):
                        if self.scripts["t9_send_char"].runs==2:
                            break
                        await asyncio.sleep(0)
                    self.assertEqual(self.scripts["t9_send_char"].runs,2)
                    tasks.append(asyncio.create_task(self.run_t9("t9_"+final,pair="tv",native=False)))
                    for _ in range(5):
                        await asyncio.sleep(0)
                finally:
                    self.bridge_release.set()
                    await asyncio.gather(*tasks)
                self.assertEqual([data["operation"] for service,data in self.calls if service=="androidtv_remote.edit_text"],
                                 ["insert","insert",expected])
