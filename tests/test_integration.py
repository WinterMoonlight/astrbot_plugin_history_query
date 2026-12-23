from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS

from tests.host_stub import Context, Executor, FunctionTool, PermissionWrapper, ToolSet, host, native_session
from tests.support import Event, config, database, workspace


class EntryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = workspace(); self.root = Path(self.temp.name); self.path = self.root / "host.sqlite3"; database(self.path)
        self.manager = host(self.root); self.module, self.astrbot, self.registry = self.manager.__enter__()
        self.context = Context(self.path); self.raw = config(); self.plugin = self.module.HistoryQueryPlugin(self.context, self.raw)
        self.event = Event(); self.rc = NS(context=NS(event=self.event))
        self.runner = NS(run_context=self.rc, tool_executor=Executor)
        self.registry[self.event.unified_msg_origin] = self.runner
    async def asyncTearDown(self):
        await self.plugin.terminate(); self.manager.__exit__(None, None, None); self.temp.cleanup()
    async def begin(self):
        await self.plugin.begin(self.event, self.rc)
        if self.plugin.active:
            self.plugin.active[id(self.event)][1].started = datetime(2026, 11, 14, 12, tzinfo=timezone.utc).timestamp()
    async def call(self, index, **args):
        tool = PermissionWrapper(self.plugin.tools[index])
        return [r async for r in self.runner.tool_executor.execute(tool, self.rc, **args)]

    async def test_full_entry_find_search_context_and_restore(self):
        await self.begin()
        found = json.loads((await self.call(0, name="英语群"))[0])
        source = found["candidates"][0]["source_ref"]
        result = json.loads((await self.call(1, source_refs=[source], keywords=["作业"]))[0])
        self.assertTrue(result["records"], result)
        result = json.loads((await self.call(2, record_ref=result["records"][0]["record_ref"], radius=1))[0])
        self.assertEqual(result["status"], "context")
        await self.plugin.done(self.event, self.rc, None)
        self.assertIs(self.runner.tool_executor, Executor)

    async def test_original_tools_are_unmodified_and_denied_only_after_read(self):
        class Ordinary(FunctionTool):
            async def call(self, context, **kwargs): return "normal"
        tool = Ordinary("unrelated", "normal", {})
        await self.begin()
        before = [x async for x in self.runner.tool_executor.execute(tool, self.rc)]
        self.assertEqual(before, ["normal"])
        found = json.loads((await self.call(0, name="英语群"))[0])
        await self.call(1, source_refs=[found["candidates"][0]["source_ref"]])
        with self.assertRaises(Exception):
            [x async for x in self.runner.tool_executor.execute(tool, self.rc)]
        self.assertTrue(tool.active)

    async def test_host_permission_wrapper_is_not_bypassed(self):
        await self.begin()
        tool = PermissionWrapper(self.plugin.tools[0], denied=True)
        result = [x async for x in self.runner.tool_executor.execute(tool, self.rc, name="英语群")]
        self.assertEqual(result, ["host permission denied"])
        self.assertFalse(self.context.calls)

    async def test_native_main_session_and_stale_turn(self):
        self.astrbot.__version__ = "4.30.5"
        self.registry.clear()
        self.runner.tool_executor = original = Executor()
        native_session(self.runner)
        await self.begin()
        binding = self.plugin.active[id(self.event)][2]
        self.assertTrue(binding.valid())
        other = NS(context=self.rc.context)
        response = await self.plugin.tools[0].call(other, name="英语群")
        self.assertEqual(json.loads(response)["status"], "unavailable")
        await self.plugin.done(self.event, other, None)
        self.assertTrue(binding.valid())
        self.rc.context._runtime.active_turn = lambda origin: None
        self.assertFalse(binding.valid())
        with self.assertRaises(self.module.QueryError):
            await binding.begin_read()
        await self.plugin.done(self.event, self.rc, None)
        self.assertIs(self.runner.tool_executor, original)

    async def test_native_rejects_delegation_and_unrelated_turns(self):
        self.astrbot.__version__ = "4.30.0"
        for reason in ("delegated", "origin", "event", "runtime"):
            with self.subTest(reason=reason):
                session = native_session(self.runner)
                agent = self.rc.context
                if reason == "delegated":
                    agent._runtime._sessions = {("subagent", "test"): session}
                elif reason == "origin":
                    session.umo = "another"
                elif reason == "event":
                    agent._output_turn.input.event = Event()
                else:
                    agent.agent_session.runtime = "external"
                await self.begin()
                self.assertFalse(self.plugin.active)
                self.assertIs(self.runner.tool_executor, Executor)

    async def test_supported_release_lines(self):
        for version in ("4.29.4", "4.30.0", "4.30.5", "4.30.12"):
            self.assertTrue(self.module.supported_version(version))
        for version in ("4.3.0", "4.29.3", "4.30.0-beta.1", "4.31.0", "4.300.1", ""):
            self.assertFalse(self.module.supported_version(version))

    async def test_unsupported_version_hides_only_own_tools(self):
        self.astrbot.__version__ = "4.31.0"
        unrelated = FunctionTool("unrelated", "normal", {})
        request = NS(func_tool=ToolSet([PermissionWrapper(self.plugin.tools[0]), unrelated]))
        await self.plugin.filter_tools(self.event, request)
        await self.begin()
        self.assertEqual(request.func_tool.tools, [unrelated])
        self.assertIs(self.runner.tool_executor, Executor)
        self.assertFalse(self.plugin.active)
        self.assertEqual(json.loads(await self.plugin.invoke("find", self.rc, {"name": "英语群"}))["status"], "unavailable")

    async def test_missing_registry_and_changed_executor_fail_closed(self):
        self.registry.clear(); await self.begin()
        self.assertFalse(self.plugin.active)
        self.registry[self.event.unified_msg_origin] = self.runner
        previous = object(); self.runner.tool_executor = previous
        await self.begin(); self.assertFalse(self.plugin.active); self.assertIs(self.runner.tool_executor, previous)

    async def test_host_executor_instance_is_supported_and_restored(self):
        original = Executor()
        self.runner.tool_executor = original
        await self.begin()
        self.assertTrue(self.plugin.active)
        found = json.loads((await self.call(0, name="英语群"))[0])
        self.assertEqual(found["status"], "resolved")
        await self.plugin.done(self.event, self.rc, None)
        self.assertIs(self.runner.tool_executor, original)

    async def test_unload_preserves_closed_guard_for_reading_turn(self):
        await self.begin()
        turn = self.plugin.active[id(self.event)][1]
        await turn.bridge.begin_read()
        guarded = self.runner.tool_executor
        await self.plugin.terminate()
        self.assertIs(self.runner.tool_executor, guarded)
        self.assertTrue(turn.closed)

    async def test_disabled_config_never_spawns_worker(self):
        self.raw["enabled"] = False
        await self.begin()
        self.assertIsNone(self.plugin.service)
        self.assertFalse(self.context.calls)

    async def test_missing_fields_in_settings_fail_without_touching_others(self):
        self.raw["instances"] = [{"platform_id": "qq-a"}]
        await self.begin()
        self.assertIs(self.runner.tool_executor, Executor)
        self.assertFalse(self.plugin.active)

    async def test_view_routes_registered_but_not_as_llm_tools(self):
        routes={args[0]:args[2] for args in self.context.web_apis}
        self.assertEqual(len(routes),4)
        self.assertEqual(routes['/astrbot_plugin_history_query/admin/save'],['POST'])
        self.assertEqual(len(self.context.manager.tools),3)
        self.assertTrue(all('admin' not in tool.name for tool in self.context.manager.tools))

    async def test_web_api_requires_host_login(self):
        response=await self.plugin.view_state()
        self.assertEqual(response.status_code,403)
        self.assertFalse(self.context.calls)

    async def test_view_saves_own_config_and_retires_query_runtime(self):
        path=self.root/'plugin_config.json'
        class SavedConfig(dict):
            async def save_config_async(config,value):
                config.update(value);path.write_text(json.dumps(config),encoding='utf-8');return True
        self.plugin.config=SavedConfig(self.raw)
        self.plugin.editor.config=self.plugin.config
        request=self.module.request
        request.username='dashboard-admin';request.plugin_name='astrbot_plugin_history_query'
        state=(await self.plugin.view_state()).data
        await self.begin()
        original=self.plugin.service
        cfg=state['config'];cfg['limits']['page_size']=10
        cfg['limits']['private_recent_scan']=75
        payload={'revision':state['revision'],'config':cfg}
        async def body():return json.dumps(payload).encode()
        request.body=body
        response=await self.plugin.view_save()
        self.assertEqual(response.status_code,200,response.data)
        self.assertTrue(response.data['saved'])
        self.assertEqual(json.loads(path.read_text())['limits']['page_size'],10)
        self.assertIsNone(self.plugin.service)
        self.assertTrue(original.closed)
        self.assertIs(self.runner.tool_executor,Executor)
        await self.begin()
        self.assertEqual(self.plugin.service.worker.limits.private_recent_scan,75)
