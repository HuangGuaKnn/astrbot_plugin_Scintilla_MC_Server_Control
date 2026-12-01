"""批量解封的路由、逐条回读、连接绑定和审计回归。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _paths  # noqa: F401 - 初始化独立测试的 Windows 控制台编码。
from test_v0260_player_admin import ADMIN, EMPTY, NO_BANS, WL_EMPTY, FakePlugin, call

from astrbot_plugin_Scintilla_MC_Server_Control.core import player_admin
from astrbot_plugin_Scintilla_MC_Server_Control.core.rcon import RconError
from astrbot_plugin_Scintilla_MC_Server_Control.core.web_api import McControlWebApi


class BanRcon:
    last_boundary_confirmed = True

    def __init__(self, players=(), ips=()):
        self.players = list(players)
        self.ips = list(ips)
        self.events = []
        self.write_times = []
        self.fail_readback_for = None
        self.unrecognized_for = None
        self.last_write = ""
        self.unreadable = set()

    async def command(self, command):
        self.events.append(command)
        if command in ("banlist players", "banlist ips"):
            if command in self.unreadable:
                return "陌生回执 198.51.100.9"
            if self.last_write and self.last_write == self.fail_readback_for:
                self.last_write = ""
                raise RconError("RCON 读取失败: EOF", phase=RconError.PHASE_READ)
            self.last_write = ""
            items = self.players if command == "banlist players" else self.ips
            return (f"There are {len(items)} bans:\n" +
                    "\n".join(f"{name} was banned by Recon: Rules" for name in items)) if items else NO_BANS
        if command == "list":
            return EMPTY
        if command == "whitelist list":
            return WL_EMPTY
        prefix, name = command.split(" ", 1)
        items = self.ips if prefix == "pardon-ip" else self.players
        self.last_write = name
        self.write_times.append(asyncio.get_running_loop().time())
        items.remove(name)
        if name == self.unrecognized_for:
            return "<sample receipt> 198.51.100.19"
        return f"Unbanned {'IP ' if prefix == 'pardon-ip' else ''}{name} (via 198.51.100.19)"


class BatchPlugin(FakePlugin):
    def __init__(self, rcon):
        super().__init__()
        self._rcon = rcon
        self.config_generation = 0
        self.web = McControlWebApi(self)
        self.web.register()

    def _cfg_gen(self):
        return self.config_generation

    async def _get_rcon(self):
        return self._rcon

    async def roster_stamp(self):
        _, token_for, _ = await self.web._action_target("player/roster", ADMIN)
        return token_for(None)


async def batch(plugin, **body):
    if "target_stamp" not in body:
        body["target_stamp"] = await plugin.roster_stamp()
    return await call(plugin, "POST", "bans/batch", body=body)


def confirmation(kind, names, preview):
    return {"kind": kind, "names": names, "preview": False,
            "commands": preview["commands"], "preview_token": preview["preview_token"],
            "target_stamp": preview["target_stamp"]}


class BanBatchChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.audit = Path(temp.name) / "player_audit.jsonl"
        patcher = patch.object(player_admin, "_audit_path", return_value=self.audit)
        patcher.start()
        self.addCleanup(patcher.stop)

    def records(self):
        return [json.loads(line) for line in self.audit.read_text(encoding="utf-8").splitlines()]

    async def test_one_failed_readback_does_not_impair_other_rows(self):
        names = ["First", "Second", "Third"]
        rcon = BanRcon(players=names)
        rcon.fail_readback_for = "Second"
        plugin = BatchPlugin(rcon)
        code, preview = await batch(plugin, kind="players", names=names)
        self.assertEqual(code, 200)
        self.assertEqual(preview["commands"], [f"pardon {name}" for name in names])
        self.assertEqual(rcon.events, ["banlist players"])
        self.assertFalse(self.audit.exists())
        rcon.events.clear()
        code, reply = await batch(plugin, **confirmation("players", names, preview))
        results = reply["results"]
        self.assertEqual(code, 200)
        self.assertEqual([(row["name"], row["state"], row["confirmed"]) for row in results], [
            ("First", "ok", True), ("Second", "unreachable", False), ("Third", "ok", True),
        ], "B2 单条回读失败不能把错误扩散到其他行")
        self.assertEqual(rcon.events, [command for name in names
                                      for command in ("banlist players", f"pardon {name}", "banlist players")])
        self.assertEqual(rcon.players, [])
        self.assertIn("EOF", results[1]["note"])
        audit = self.records()
        self.assertEqual([(row["player"], row["state"]) for row in audit],
                         [("First", "ok"), ("Second", "unreachable"), ("Third", "ok")],
                         "B4 每个执行条目恰有一条审计")
        for row in audit:
            self.assertEqual((row["actor"], row["action"], row["params"], row.get("target")),
                             (ADMIN, "unban", {"kind": "players"}, row["player"]))
            self.assertNotIn("198.51.100.19", row["raw_excerpt"], "B4 审计摘要中的地址必须脱敏")

    async def test_confirmation_rejects_changes_to_the_command_group(self):
        names = ["First", "Second"]
        first = BanRcon(players=[*names, "OtherPage"])
        plugin = BatchPlugin(first)
        _, preview = await batch(plugin, kind="players", names=names, preview=True)
        original = confirmation("players", names, preview)
        for payload in (
            {**original, "names": [*names, "OtherPage"], "commands": [*preview["commands"], "pardon OtherPage"]},
            {**original, "commands": preview["commands"][:1]},
        ):
            _, result = await batch(plugin, **payload)
            self.assertFalse(result["ok"], "B1 修改成跨页或不同命令组后旧预览不能执行")
        _, single = await call(plugin, "POST", "action",
                               body={"action": "unban", "player": "First", "preview": True})
        _, result = await batch(plugin, **{**original, "preview_token": single["preview_token"]})
        self.assertFalse(result["ok"], "B3 单条预览不能用作批量确认")
        self.assertEqual(first.events, ["banlist players"])
        self.assertFalse(self.audit.exists())

    async def test_confirmation_rejects_changed_target(self):
        names = ["First", "Second"]
        first, second = BanRcon(players=names), BanRcon(players=names)
        plugin = BatchPlugin(first)
        _, preview = await batch(plugin, kind="players", names=names, preview=True)
        original = confirmation("players", names, preview)
        plugin.config_generation += 1
        # 新名单印记单独有效，旧命令预览仍须失效。
        _, result = await batch(plugin, **{**original, "target_stamp": await plugin.roster_stamp()})
        self.assertFalse(result["ok"], "B3 配置换代必须使旧批量确认失效")
        self.assertIn("重新预览", result["error"])
        _, preview = await batch(plugin, kind="players", names=names, preview=True)
        plugin._rcon = second
        _, result = await batch(plugin, **{
            **confirmation("players", names, preview), "target_stamp": await plugin.roster_stamp(),
        })
        self.assertFalse(result["ok"], "B3 切换服务器后必须拒绝旧批量确认")
        self.assertIn("重新预览", result["error"])
        self.assertEqual(first.events, ["banlist players", "banlist players"])
        self.assertEqual(second.events, [])
        self.assertFalse(self.audit.exists())

    async def test_absent_targets_are_audited_without_sending_and_ips_use_their_roster(self):
        ips = ["192.0.2.4", "2001:db8::4", "192.0.2.5"]
        rcon = BanRcon(ips=ips[:2])
        plugin = BatchPlugin(rcon)
        requested = [ips[0], "2001:0db8:0:0:0:0:0:4", ips[2]]
        _, preview = await batch(plugin, kind="ips", names=requested)
        self.assertEqual(preview["commands"], [f"pardon-ip {ip}" for ip in ips[:2]])
        self.assertEqual(preview["skipped"], [{"name": ips[2], "why": "已不在名单（跳过）"}])
        rcon.ips.remove(ips[1])   # 另一管理员在预览之后解封。
        rcon.ips.append(ips[2])  # 预览中没有这条命令。
        _, reply = await batch(plugin, **confirmation("ips", requested, preview))
        results = reply["results"]
        self.assertEqual([(row["name"], row["state"], row["confirmed"]) for row in results], [
            (ips[0], "ok", True), (ips[1], "skipped", False), (ips[2], "skipped", False),
        ], "B4 已不在名单的项目应跳过并留痕")
        self.assertEqual(rcon.events, ["banlist ips", "banlist ips", f"pardon-ip {ips[0]}", "banlist ips", "banlist ips"])
        self.assertEqual(rcon.ips, [ips[2]])
        audit = self.records()
        self.assertEqual([row["player"] for row in audit], ips, "B4 跳过项也必须各有一条审计")
        self.assertEqual([row["state"] for row in audit], ["ok", "skipped", "skipped"])
        self.assertEqual([row["params"] for row in audit], [{"kind": "ips"}] * 3)
        self.assertNotIn(ips[0], audit[0]["raw_excerpt"], "B4 真实目标 IP 仅保留在结构化字段")
        self.assertEqual([row["state"] for row in player_admin.get_audit()], ["skipped", "skipped", "ok"])

    async def test_already_removed_reply_requires_confirmed_absence_to_skip(self):
        class RacedRcon(BanRcon):
            async def command(self, command):
                reply = await super().command(command)
                if command == "pardon Race":
                    return "Nothing changed. The player isn't banned"
                return reply

        names = ["Race"]
        rcon = RacedRcon(players=names)
        plugin = BatchPlugin(rcon)
        _, preview = await batch(plugin, kind="players", names=names)
        _, reply = await batch(plugin, **confirmation("players", names, preview))
        self.assertEqual(reply["results"][0]["state"], "skipped")
        self.assertEqual(rcon.events.count("pardon Race"), 1)
        self.assertEqual(self.records()[0]["state"], "skipped")

        rcon = RacedRcon(players=names)
        rcon.fail_readback_for = "Race"
        plugin = BatchPlugin(rcon)
        _, preview = await batch(plugin, kind="players", names=names)
        _, reply = await batch(plugin, **confirmation("players", names, preview))
        self.assertEqual(reply["results"][0]["state"], "unrecognized")
        self.assertFalse(reply["results"][0]["confirmed"])

    async def test_batch_validates_count_and_target_format_before_rcon(self):
        names = [f"Batch{i:02d}" for i in range(51)]
        plugin = BatchPlugin(BanRcon(players=names))
        for payload in (
            {"kind": "players", "names": names, "preview": True},
            {"kind": "players", "names": names, "commands": [], "preview": False, "preview_token": "x" * 64},
        ):
            code, reply = await batch(plugin, **payload)
            self.assertEqual(code, 400, "B5 后端必须拒绝 51 条")
            self.assertIn("最多 50 条", reply["error"], "B5 后端必须拒绝 51 条")
        for kind, invalid in (("ips", ["192.0.2.0/24"]), ("ips", ["fe80::1%local"]),
                              ("ips", ["2001:db8::1", "2001:0db8::1"]), ("players", ["Same", "same"]),
                              ("players", [False]), ("players", []), ("other", ["First"])):
            code, _ = await batch(plugin, kind=kind, names=invalid)
            self.assertEqual(code, 400)
        self.assertEqual(plugin._rcon.events, [])
        code, allowed = await batch(plugin, kind="players", names=names[:50])
        self.assertEqual((code, len(allowed["commands"])), (200, 50))

    async def test_batch_paces_writes(self):
        names = ["First", "Second", "Third"]
        rcon = BanRcon(players=names)
        plugin = BatchPlugin(rcon)
        _, preview = await batch(plugin, kind="players", names=names)
        with patch.object(player_admin.asyncio, "sleep", wraps=asyncio.sleep) as sleep:
            _, result = await batch(plugin, **confirmation("players", names, preview))
        self.assertTrue(all(row["confirmed"] for row in result["results"]))
        self.assertTrue(sleep.await_count >= 2 and all(0.05 <= c.args[0] <= 0.10 for c in sleep.await_args_list),
                        "B5 每条之间必须留出最小间隔")
        self.assertTrue(all(b - a >= 0.05 for a, b in zip(rcon.write_times, rcon.write_times[1:])),
                        "B5 发送时间戳必须反映实际节奏")

    async def test_batch_routes_require_dashboard_admin(self):
        plugin = BatchPlugin(BanRcon(players=["First"]))
        body = {"kind": "players", "names": ["First"], "preview": True}
        for by in ({"username": "readonly"}, {"v1": True, "token_type": "plugin_page_asset"},
                   {"username": "api_key:fake"}):
            code, _ = await call(plugin, "POST", "bans/batch", body=body, **by)
            self.assertEqual(code, 403, "B6 无权限直接 POST 必须 403")
        self.assertEqual(plugin._rcon.events, [])

    async def test_failure_excerpt_is_preserved_without_confirming_unknown(self):
        names = ["First"]
        rcon = BanRcon(players=names)
        rcon.unrecognized_for = "First"
        plugin = BatchPlugin(rcon)
        _, preview = await batch(plugin, kind="players", names=names)
        _, reply = await batch(plugin, **confirmation("players", names, preview))
        row, = reply["results"]
        self.assertEqual((row["state"], row["confirmed"]), ("unrecognized", False),
                         "B7 操作回包认不出时不能只因名字消失就标已确认")
        self.assertIn("<sample receipt>", row["raw_excerpt"])
        self.assertNotIn("198.51.100.19", row["raw_excerpt"])

    async def test_unreadable_roster_refuses_preview_and_stops_only_its_row(self):
        names = ["First"]
        rcon = BanRcon(players=names)
        plugin = BatchPlugin(rcon)
        _, view = await call(plugin, "GET", "bans")
        self.assertEqual(view["online"]["state"], "empty")
        self.assertTrue(view["batch"]["players"], "B8 空服仍可用")
        _, preview = await batch(plugin, kind="players", names=names)
        rcon.unreadable.add("banlist players")
        _, view = await call(plugin, "GET", "bans")
        self.assertEqual(view["batch"], {"limit": 50, "players": False, "ips": True})
        _, failure = await batch(plugin, kind="players", names=names)
        self.assertFalse(failure["ok"], "B8 名单不可读必须暂停预览")
        self.assertIn("名单不可读", failure["error"])
        _, reply = await batch(plugin, **confirmation("players", names, preview))
        self.assertIn("本条未发送", reply["results"][0]["note"])
        self.assertNotIn("pardon First", rcon.events)


if __name__ == "__main__":
    unittest.main(verbosity=2)
