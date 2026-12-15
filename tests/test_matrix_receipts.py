"""旧版服的真实用法行、完整边界和工作流重试约束。"""
import logging
import unittest

import _paths  # noqa: F401 - Windows UTF-8 console
from test_v0260_player_admin import FakePlugin
from astrbot_plugin_Scintilla_MC_Server_Control.core import server_card
from astrbot_plugin_Scintilla_MC_Server_Control.core.command_result import classify_command_output
from astrbot_plugin_Scintilla_MC_Server_Control.core.workflow import MCWorkflow


QUERY = "time query MCHealthMissing"
USAGE = "Usage: /time <set|add|query> <value>"


class LegacyReceipts(unittest.IsolatedAsyncioTestCase):
    async def execute(self, command, raw, *, complete=True):
        p = FakePlugin({command: raw})
        p.last_boundary_confirmed = complete
        p.last_response_received = True
        flow = MCWorkflow.__new__(MCWorkflow)
        flow.plugin = p
        flow.logger = logging.getLogger("test.receipts")
        # 未声明版本的远程服也能返回旧式回执。已知旧版只允许裸 time 查询。
        flow._preflatten = command.startswith("time ")
        reports = await flow._exec_commands([{"command": command}], player="", online_players=[])
        self.assertEqual(p.events, [("send", command)])
        return reports[0], flow._halt_on_uncertain(reports)

    async def test_query_usage(self):
        for cmd, raw in ((QUERY, USAGE), ("time query daytime", "/time <set|add> <value>"),
                         ("minecraft:time query day", USAGE),
                         ("difficulty", "Usage: /difficulty <new difficulty>")):
            with self.subTest(cmd=cmd):
                report, halt = await self.execute(cmd, raw)
                self.assertEqual(report["status"], "syntax_error", "U1 完整旧版查询用法行应识别为语法拒绝")
                self.assertEqual(report["output"], raw)
                self.assertFalse(report["ok"])
                self.assertTrue(report["retry_safe"])
                self.assertIsNone(halt)
                state, note = server_card.judge_reply(cmd, raw, parsed=False)
                self.assertEqual(state, "unsupported")
                self.assertIn("当前写法", note, "U4 区分查询写法无效和命令不存在")

    async def test_partial_or_mixed_reply_must_never_allow_retry(self):
        for raw, complete in ((USAGE, False), (USAGE + "\nTime is 1000", True),
                              ("Time is 1000\n" + USAGE, True)):
            report, halt = await self.execute(QUERY, raw, complete=complete)
            self.assertFalse(report.get("retry_safe") or report["ok"], "U2 边界不明或混合回包不可重发")
            self.assertIsNotNone(halt)

    def test_usage_in_other_output_is_not_retry_evidence(self):
        for command, raw in (("give Steve minecraft:stone", USAGE), ("time add 1", USAGE),
                             ("say x", USAGE), ("custom:time query day", USAGE),
                             ("time query day", "Usage: /other <name>"),
                             ("time query day", "text " + USAGE),
                             ("time query day", USAGE + " ignored")):
            verdict = classify_command_output(command, raw, response_received=True, boundary_confirmed=True)
            self.assertFalse(verdict.confirmed_not_run or verdict.retryable, "U3 无关用法文本不能授权重试")


if __name__ == "__main__":
    unittest.main(verbosity=2)
