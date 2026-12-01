"""停用再启用与历史实例终止保护的定向变异。"""
import sys

from mutation_all import Case


def mutation_cases():
    test = (sys.executable, "-B", "-X", "utf8", "tests/test_v0440_tool_reenable.py")
    return [
        Case("RE1", "跳过重新注册前的旧处理器清理", "main.py",
             "clear_inactive_handlers(__name__)", "pass",
             test, "RE1 重新启用后的工具必须在当前实例成功执行", test),
        Case("RE2", "解除已终止实例的 RCON 门禁", "main.py",
             '            if _is_terminated(self):\n                raise RconError(',
             '            if False:\n                raise RconError(',
             test, "RE2 已被替换的实例必须拒绝重建连接", test),
        Case("RE4", "终止时不关闭旧 RCON", "main.py",
             "                self._rcon.retire()\n                await self._rcon.close()",
             "                self._rcon.retire()",
             test, "RE4 旧连接先关闭，并发首次调用只创建一条新连接", test),
        Case("RE6", "清理时波及其他插件处理器", "core/hot_reload.py",
             "for handler in star_handlers_registry.get_handlers_by_module_name(module_path):",
             "for handler in list(star_handlers_registry):",
             test, "RE6 重新注册只能清理本插件处理器", test),
    ]
