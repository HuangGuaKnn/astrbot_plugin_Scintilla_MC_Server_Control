"""停用后重新启用：复现 AstrBot 重用已绑定处理器的加载路径。"""
from __future__ import annotations

import asyncio
import importlib
import unittest
from dataclasses import replace
from functools import partial
from types import SimpleNamespace

from _paths import add_sys_paths

add_sys_paths()

from astrbot.core.provider.register import llm_tools
from astrbot.core.star.star import star_map
from astrbot.core.star.star_handler import star_handlers_registry

from astrbot_plugin_Scintilla_MC_Server_Control import main as plugin_module

ONLINE = "There are 0 of a max 20 players online:"


class RconStub:
    def __init__(self, generation, calls):
        self.generation = generation
        self.calls = calls
        calls.append(("build", generation))

    async def command(self, command):
        self.calls.append((command, self.generation))
        return ONLINE

    def retire(self):
        self.calls.append(("retire", self.generation))

    async def close(self):
        self.calls.append(("close", self.generation))


class ReenableChecks(unittest.IsolatedAsyncioTestCase):
    async def test_reenable_rebinds_decorated_tools(self):
        module_path = plugin_module.__name__
        metadata = star_map[module_path]
        context = SimpleNamespace()
        previous = plugin_module.McControlPlugin(context, {})
        metadata.star_cls = previous
        calls = []
        previous._build_rcon = lambda: RconStub("old", calls)
        names = set()
        for tool in llm_tools.func_list:
            if getattr(tool.handler, "__module__", None) != module_path:
                continue
            registered = star_handlers_registry.get_handler_by_full_name(f"{module_path}_{tool.name}")
            tool.handler = registered.handler = partial(registered.handler, previous)
            tool.handler_module_path = module_path
            names.add(tool.name)
        self.assertEqual(len(names), 17)
        old_handler = llm_tools.get_func("mc_list_players").handler
        self.assertEqual(await old_handler(None), ONLINE)

        await previous.terminate()
        metadata.activated = False
        disabled_result = await old_handler(None)
        original_handlers = star_handlers_registry.get_handlers_by_module_name(module_path)
        other_module = module_path + "_neighbor"
        other = replace(original_handlers[0], handler_full_name=f"{other_module}_handler",
                        handler_module_path=other_module)
        star_handlers_registry.append(other)
        self.addCleanup(star_handlers_registry.remove, other)

        # 目标停用时 AstrBot 跳过解绑，重新 import 后绑定新实例。
        importlib.reload(plugin_module)
        current = metadata.star_cls_type(context, {})
        metadata.star_cls = current
        metadata.activated = True
        current._dedupe_own_llm_tools()
        current._build_rcon = lambda: RconStub("current", calls)
        tools = [tool for tool in llm_tools.func_list if tool.name in names]
        for tool in tools:
            handler = tool.handler
            if getattr(handler, "__module__", None) == module_path:
                tool.handler_module_path = module_path
                tool.handler = partial(handler, current)
            if tool.handler_module_path == module_path:
                tool.active = tool.name != "mc_broadcast"

        before_tasks = asyncio.all_tasks()
        call = llm_tools.get_func("mc_list_players").handler
        self.assertEqual(await asyncio.gather(call(None), call(None)), [ONLINE, ONLINE],
                         "RE1 重新启用后的工具必须在当前实例成功执行")
        replaced_result = await old_handler(None)
        self.assertIn("拒绝重建 RCON 连接", replaced_result, "RE2 已被替换的实例必须拒绝重建连接")
        self.assertIn("拒绝重建 RCON 连接", disabled_result, "RE3 停用实例必须拒绝重建连接")
        self.assertTrue(previous._terminated)
        self.assertFalse(current._terminated_now())
        self.assertIsNone(previous._rcon)
        self.assertEqual(calls, [("build", "old"), ("list", "old"), ("retire", "old"), ("close", "old"),
                                 ("build", "current"), ("list", "current"), ("list", "current")],
                         "RE4 旧连接先关闭，并发首次调用只创建一条新连接")
        self.assertEqual(asyncio.all_tasks(), before_tasks, "RE5 工具恢复无需后台任务")
        self.assertEqual(len(tools), 17)
        for tool in tools:
            self.assertEqual(tool.handler_module_path, module_path)
            self.assertIs(tool.handler.args[0], current)
            self.assertIs(tool.handler.func, getattr(type(current), tool.name))
        self.assertFalse(llm_tools.get_func("mc_broadcast").active)
        self.assertIs(star_handlers_registry.get_handler_by_full_name(other.handler_full_name), other,
                      "RE6 重新注册只能清理本插件处理器")
        await current.terminate()


if __name__ == "__main__":
    unittest.main(verbosity=2)
