"""世界页四态、固定指令、读写权限及共享审计回归。"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _paths  # noqa: F401 - 初始化 Windows 控制台编码。
from test_v0260_player_admin import ADMIN, FakePlugin, call

from astrbot_plugin_Scintilla_MC_Server_Control.core import player_admin, world_admin
from astrbot_plugin_Scintilla_MC_Server_Control.core.rcon import RconError
from astrbot_plugin_Scintilla_MC_Server_Control.core.version_caps import resolve_version_info
from astrbot_plugin_Scintilla_MC_Server_Control.main import McControlPlugin


class WorldPlugin(FakePlugin):
    def __init__(self, replies=None, *, version="1.13.2", server_dir="", remote=False, **kwargs):
        super().__init__(replies, server_dir=server_dir, **kwargs)
        self.version = version
        self.remote = remote

    def _resolve_version_info(self):
        return resolve_version_info(self.version)

    def is_remote_mode(self):
        return self.remote


class GuardedWorld(WorldPlugin):
    """旧版世界管理必须经过插件真实的版本限制。"""
    logger = logging.getLogger("world-matrix")
    _guard_command_for_version = McControlPlugin._guard_command_for_version
    _preflatten_block_reason = McControlPlugin._preflatten_block_reason


async def post(plugin, action, value, **body):
    return await call(plugin, "POST", "action", group="world", body={"action": action, "value": value, **body})


async def confirm_post(plugin, action, value, **body):
    _, preview = await post(plugin, action, value, preview=True, **body)
    return await post(plugin, action, value, expected_command=preview["command"],
                      preview_token=preview["preview_token"], **body)


async def snapshot(plugin, **kwargs):
    return await call(plugin, "GET", "status", group="world", **kwargs)


class WorldCheck(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.audit = self.root / "player_audit.jsonl"
        audit_path = patch.object(player_admin, "_audit_path", return_value=self.audit)
        audit_path.start()
        self.addCleanup(audit_path.stop)

    def sent(self, plugin):
        return [event[1] for event in plugin.events if event[0] == "send"]

    async def test_legacy_fixed_templates(self):
        for version in ("1.7.10", "1.8.9", "1.9.4", "1.12.2"):
            with self.subTest(version=version):
                p = GuardedWorld({
                    "difficulty hard": "Set game difficulty to Hard",
                    "defaultgamemode creative": "The world's default game mode is now Creative Mode",
                    "gamerule keepInventory": "keepInventory = true",
                    "gamerule keepInventory true": "Game rule has been updated",
                    "gamerule doDaylightCycle": "doDaylightCycle = false",
                    "gamerule doDaylightCycle false": "Game rule doDaylightCycle has been updated to false",
                }, version=version)
                for action, value in (("difficulty", "hard"), ("default_mode", "creative"),
                                      ("freeze", "on"), ("gamerule", "true")):
                    extra = {"rule": "keepInventory"} if action == "gamerule" else {}
                    _, result = await confirm_post(p, action, value, **extra)
                    self.assertTrue(result["ok"], "L1 旧版固定世界模板应可执行")
                    self.assertEqual(result["confirmed"], action in ("freeze", "gamerule"))
                _, rejected = await post(p, "gamerule", "1", rule="playersSleepingPercentage", preview=True)
                self.assertEqual(rejected["state"], "unsupported")
                self.assertNotIn("gamerule playersSleepingPercentage 1", self.sent(p))

    async def test_legacy_template_scope(self):
        p = GuardedWorld(version="1.7.10")
        guard = p._guard_command_for_version
        for command in ("difficulty hard", "defaultgamemode creative", "gamerule keepInventory true"):
            for source in ("mc_execute_command", "web_player_admin", "web_world_probe"):
                self.assertTrue(guard(command, source=source), "L2 世界模板不可放宽通用命令限制")
        for cmd in ("gamerule keepInventory true extra", "gamerule randomTickSpeed 3",
                    "gamerule showDeathMessages", "gamerule unknown", "defaultgamemode spectator",
                    "gamerule keepInventory true\nlist", "difficulty hard extra", "gamerule keepInventory 1"):
            self.assertTrue(guard(cmd, source="web_world_admin"), "L3 旧版世界模板须逐名逐值验证")
        p.end_mode = "sentinel"
        p.probe_command = "gamerule keepInventory true"
        reply = await world_admin._send(p, "weather rain")
        self.assertTrue(reply.blocked, "L4 探针不属于世界模板")
        self.assertEqual(self.sent(p), [])

    async def test_policy_blocks_preview(self):
        p = WorldPlugin()
        p.block.add("difficulty hard")
        _, preview = await post(p, "difficulty", "hard", preview=True)
        self.assertFalse(preview["ok"], "L5 被限制的世界命令不能通过预览")
        self.assertNotIn("preview_token", preview)
        self.assertEqual(preview["state_label"], "插件限制")
        self.assertEqual(self.sent(p), [])

    async def test_w1_time_checks_returned_tick_range(self):
        for ticks, state, confirmed in ((0, "ok", True), (11999, "ok", True), (12000, "unrecognized", False)):
            with self.subTest(ticks=ticks):
                plugin = WorldPlugin({"time set day": "Set the time to 1000", "time query daytime": f"The time is {ticks}"})
                code, payload = await post(plugin, "time", "day")
                self.assertEqual((code, payload["state"], payload["confirmed"]), (200, state, confirmed),
                                 "W1 白天写入须回读并核对 [0,12000)")
                self.assertEqual(payload["readback"]["value"], ticks)
                self.assertEqual(self.sent(plugin), ["time set day", "time query daytime"])

    async def test_w2_weather_receipts_and_w5_default_duration(self):
        for reply, valid in (
            ("Set the weather to rain", True),
            ("Changing to rainy weather", True),
            ("Set the weather to rain & thunder", False),
            ("<img src=x onerror=alert(1)>", False),
        ):
            with self.subTest(reply=reply):
                plugin = WorldPlugin({"weather rain": reply})
                _, payload = await post(plugin, "weather", "rain")
                self.assertEqual(self.sent(plugin), ["weather rain"], "W5 天气实际发送的命令不带时长")
                self.assertEqual(payload["state"], "ok" if valid else "unrecognized",
                                 "W2 只有符合请求值的完整天气回包可判 ok")
                self.assertEqual(payload["raw"], reply)
                self.assertFalse(payload["confirmed"])
                self.assertIsNone(payload["readback"])
        no_boundary = WorldPlugin({"weather rain": "Set the weather to rain"})
        no_boundary.last_boundary_confirmed = False
        _, payload = await post(no_boundary, "weather", "rain")
        self.assertEqual(payload["state"], "unrecognized")

    async def test_w3_settings_preview_exact_command_and_no_readback(self):
        for action, value, command, reply in (
            ("difficulty", "easy", "difficulty easy", "The difficulty did not change; it is already set to easy"),
            ("difficulty", "hard", "difficulty hard", "The difficulty has been set to Hard"),
            ("default_mode", "creative", "defaultgamemode creative", "The default game mode is now Creative Mode"),
        ):
            with self.subTest(command=command):
                plugin = WorldPlugin({command: reply})
                code, preview = await post(plugin, action, value, preview=True)
                self.assertEqual((code, preview["command"]), (200, command), "W3 预览必须还原所选难度或默认模式")
                self.assertEqual(self.sent(plugin), [])
                code, _ = await post(plugin, action, value)
                self.assertEqual(code, 400)
                code, _ = await post(plugin, action, value, expected_command="unexpected")
                self.assertEqual(code, 400)
                code, result = await post(plugin, action, value, expected_command=command,
                                          preview_token=preview["preview_token"])
                self.assertEqual((code, result["state"], result["confirmed"], result["readback"]),
                                 (200, "ok", False, None), "W3 设置只有回包，不能标已确认")
                self.assertEqual(self.sent(plugin), [command])

    async def test_w4_daylight_rule_must_match(self):
        for choice, expected, actual, should_confirm in (
            ("on", "false", "false", True), ("on", "false", "true", False), ("off", "true", "true", True),
        ):
            with self.subTest(choice=choice, actual=actual):
                cmd = f"gamerule doDaylightCycle {expected}"
                plugin = WorldPlugin({
                    cmd: f"Gamerule doDaylightCycle is now set to: {expected}",
                    "gamerule doDaylightCycle": f"Gamerule doDaylightCycle is currently set to: {actual}",
                })
                code, result = await confirm_post(plugin, "freeze", choice)
                self.assertEqual(self.sent(plugin), [cmd, "gamerule doDaylightCycle"],
                                 "W4 冻结时间必须查询规则并核对结果")
                self.assertEqual((code, result["state"], result["confirmed"]),
                                 (200, "ok" if should_confirm else "unrecognized", should_confirm))

    async def test_freeze_12111_uses_exact_rule_and_readback(self):
        name = "minecraft:advance_time"
        query = f"gamerule {name}"
        for choice, desired in (("on", "false"), ("off", "true")):
            for response_name in (name, "advance_time"):
                cmd = f"{query} {desired}"
                plugin = WorldPlugin({
                    cmd: f"Gamerule {response_name} is now set to: {desired}",
                    query: f"Gamerule {response_name} is currently set to: {desired}",
                    "time query daytime": "The time is 123", "time query day": "The time is 2",
                }, version="1.21.11")
                _, preview = await post(plugin, "freeze", choice, preview=True)
                self.assertEqual(preview.get("command"), cmd, "M1 预览须按新版时间流逝规则反转冻结值")
                self.assertEqual(self.sent(plugin), [])
                code, response = await post(plugin, "freeze", choice, expected_command=cmd,
                                            preview_token=preview["preview_token"])
                self.assertEqual((code, response["confirmed"], response["ok"]), (200, True, True))
                self.assertEqual(self.sent(plugin), [cmd, query])
                self.assertIs(response["readback"]["value"], desired == "true")
                sample = await world_admin.sample_world(plugin)
                self.assertIs(sample["daylight_cycle"], desired == "true")
        for ack_name, actual in (("doDaylightCycle", "false"), ("advance_time", "true")):
            plugin = WorldPlugin({
                query + " false": f"Gamerule {ack_name} is now set to: false",
                query: f"Gamerule advance_time is currently set to: {actual}",
            }, version="1.21.11")
            _, result = await confirm_post(plugin, "freeze", "on")
            self.assertFalse(result["ok"] or result["confirmed"], "M2 回执和回读必须同时匹配新版规则")

    async def test_w6_permission_gate(self):
        plugin = WorldPlugin({"time query daytime": "The time is 1000", "gamerule doDaylightCycle": "doDaylightCycle = true"})
        for username, claims in (("other", {}), ("api_key:scope", {}),
                                 (ADMIN, {"v1": True, "token_type": "plugin_page_asset"})):
            code, result = await call(plugin, "POST", "action", group="world", username=username, **claims,
                                      body={"action": "weather", "value": "rain"})
            self.assertEqual((code, result.get("authorized")), (403, False),
                             "W6 非管理员 POST 必须被拒绝")
        self.assertEqual(plugin.events, [])
        self.assertFalse(self.audit.exists())
        code, result = await snapshot(plugin, username="other", query="details=1")
        self.assertEqual((code, result["authorized"], result["daytime"]["clock"]), (200, False, "07:00"))
        self.assertEqual(self.sent(plugin), ["time query daytime", "time query day", "gamerule doDaylightCycle"])
        self.assertIn("管理员权限", result["info"]["seed"]["note"])

    async def test_w8_remote_and_local_facts(self):
        world = self.root / "world"
        world.mkdir()
        marker = world / "level.dat"
        marker.write_bytes(b"payload")
        os.utime(marker, (1234567890, 1234567890))
        (world / "region").mkdir()
        (world / "region" / "r.0.0.mca").write_bytes(b"example")
        plugin = WorldPlugin({
            "time query daytime": "The time is 6000", "gamerule doDaylightCycle": "doDaylightCycle = false",
            "seed": "Seed: [-4172144997902289642]",
        }, server_dir=str(self.root))
        _, local = await snapshot(plugin, query="details=1")
        self.assertEqual([local["info"][key]["value"] for key in ("seed", "size", "saved")],
                         ["-4172144997902289642", 14, 1234567890])
        plugin.events.clear()
        plugin.remote = True
        with patch.object(world_admin, "_world_files", side_effect=AssertionError("remote disk access")):
            _, remote = await snapshot(plugin, query="details=1")
        self.assertEqual(self.sent(plugin), ["time query daytime", "time query day", "gamerule doDaylightCycle"],
                         "W8 异地不查种子或读取世界文件")
        self.assertTrue(remote["remote"])
        for key in ("seed", "size", "saved"):
            self.assertEqual((remote["info"][key]["value"], remote["info"][key]["note"]), (None, "异地不可用"))
        self.assertEqual(remote["daytime"]["clock"], "12:00")
        self.assertIs(remote["daylight"]["value"], False)
        self.assertEqual(remote["disabled"], {"time": {}, "default_mode": {}, "freeze": {}})

    async def test_w10_parameters_reject_injection_before_dispatch(self):
        plugin = WorldPlugin()
        for action, value in (("weather", "rain 300"), ("weather", "rain\nlist"),
                              ("difficulty", "hard;stop"), ("default_mode", "creative survival"),
                              ("freeze", "on\nlist"), ("time", {"preset": "day"}), ("stop", "now")):
            code, _ = await post(plugin, action, value, preview=True)
            self.assertEqual(code, 400, "W10 参数白名单必须拒绝任意拼接")
        self.assertEqual(plugin.events, [])
        self.assertFalse(self.audit.exists())

    async def test_w11_uses_shared_audit_with_params_and_redaction(self):
        plugin = WorldPlugin({"weather rain": "unknown reply for 192.0.2.25"})
        code, result = await post(plugin, "weather", "rain")
        self.assertEqual((code, result["state"]), (200, "unrecognized"))
        self.assertIn("192.0.2.25", result["raw"])
        rows = [json.loads(line) for line in self.audit.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.get("params"), {"value": "rain"}, "W11 共享审计必须保留操作参数")
        self.assertEqual((row["actor"], row["action"], row["state"]), (ADMIN, "world_weather", "unrecognized"))
        self.assertEqual(row["raw_excerpt"], "unknown reply for [IP 已隐藏]")
        code, payload = await call(plugin, "GET", "audit")
        self.assertEqual((code, payload["items"]), (200, rows))

    async def test_game_rules_reads_current_values_and_respects_version(self):
        plugin = WorldPlugin({
            "gamerule keepInventory": "Gamerule keepInventory is currently set to: false",
            "gamerule mobGriefing": "mobGriefing = true",
            "gamerule doMobSpawning": "Gamerule doMobSpawning is currently set to: true",
            "gamerule doWeatherCycle": "unexpected <b>reply</b>",
            "gamerule randomTickSpeed": "Gamerule randomTickSpeed is currently set to: 0",
            "gamerule naturalRegeneration": "Gamerule naturalRegeneration is currently set to: true",
            "gamerule doMobLoot": "Gamerule doMobLoot is currently set to: true",
            "gamerule doTileDrops": "Gamerule doTileDrops is currently set to: true",
            "gamerule doFireTick": "Gamerule doFireTick is currently set to: true",
            "gamerule showDeathMessages": "Gamerule showDeathMessages is currently set to: true",
        }, remote=True)
        code, payload = await call(plugin, "GET", "rules", group="world", username="readonly")
        self.assertEqual((code, payload["authorized"]), (200, False))
        rules = {row["key"]: row for row in payload["rules"]}
        self.assertEqual(len(rules), 12)
        self.assertIs(rules["keepInventory"]["value"], False)
        self.assertIs(rules["mobGriefing"]["value"], True)
        self.assertEqual(rules["randomTickSpeed"]["value"], 0, "G1 必须展示服务端回读的整数 0")
        self.assertEqual(rules["playersSleepingPercentage"]["state"], "unsupported", "R6 旧版规则仍须受最低版本门控")
        self.assertEqual(rules["doWeatherCycle"]["raw"], "unexpected <b>reply</b>")
        self.assertNotIn("gamerule playersSleepingPercentage", self.sent(plugin))
        self.assertFalse(self.audit.exists())

    async def test_rule_groups_separate_requests_and_respect_new_versions(self):
        plugin = WorldPlugin({
            "gamerule keepInventory": "Gamerule keepInventory is currently set to: false",
            "gamerule doEntityDrops": "Gamerule doEntityDrops is currently set to: true",
            "gamerule pvp": "Gamerule pvp is currently set to: false",
        }, version="1.20.1")
        code, common = await call(plugin, "GET", "rules", group="world")
        self.assertEqual(code, 200)
        self.assertNotIn("doEntityDrops", {row["key"] for row in common["rules"]},
                         "G5 常用规则的请求不得包含更多规则")
        self.assertNotIn("gamerule doEntityDrops", self.sent(plugin))
        self.assertIn("naturalRegeneration", {row["key"] for row in common["rules"]})

        call_count = len(self.sent(plugin))
        code, advanced = await call(plugin, "GET", "rules", group="world", query="group=advanced")
        self.assertEqual(code, 200)
        rules = {row["key"]: row for row in advanced["rules"]}
        self.assertEqual(len(rules), 20)
        self.assertNotIn("keepInventory", rules)
        self.assertIs(rules["doEntityDrops"]["value"], True)
        self.assertEqual(rules["pvp"]["state"], "unsupported")
        self.assertIn("1.21.9", rules["pvp"]["note"])
        self.assertNotIn("gamerule pvp", self.sent(plugin)[call_count:])
        code, _ = await call(plugin, "GET", "rules", group="world", query="group=everything")
        self.assertEqual(code, 400)

    async def test_rule_batch_reads_past_disconnect_and_unsupported_rule(self):
        error = RconError("RCON 读取失败: EOF", phase=RconError.PHASE_READ)
        plugin = WorldPlugin({
            "gamerule keepInventory": error,
            "gamerule mobGriefing": "mobGriefing = true",
            "gamerule doMobSpawning": 'Unknown command. Type "/help" for help.',
            "gamerule doWeatherCycle": "doWeatherCycle = false",
        })
        code, payload = await call(plugin, "GET", "rules", group="world")
        rules = {row["key"]: row for row in payload["rules"]}
        self.assertEqual((code, rules["keepInventory"]["state"]), (200, "unreachable"))
        self.assertEqual(rules["keepInventory"]["note"], str(error))
        self.assertIs(rules["mobGriefing"]["value"], True, "R4 读取失败之后的规则必须独立查询")
        self.assertEqual(rules["doMobSpawning"]["state"], "unsupported")
        self.assertIs(rules["doWeatherCycle"]["value"], False, "R4 不支持之后的规则也要继续读取")
        self.assertEqual(rules["playersSleepingPercentage"]["state"], "unsupported")
        self.assertNotIn("gamerule playersSleepingPercentage", self.sent(plugin))

    async def test_modern_replacement_has_its_own_value_range(self):
        plugin = WorldPlugin({
            "gamerule minecraft:fire_spread_radius_around_player -1": "Game rule has been updated",
            "gamerule minecraft:fire_spread_radius_around_player":
                "Gamerule fire_spread_radius_around_player is currently set to: -1",
        }, version="1.21.11")
        _, removed = await post(plugin, "gamerule", "true", rule="doFireTick", preview=True)
        self.assertEqual(removed.get("state"), "unsupported", "G6 新版不得继续发送已移除的火焰蔓延开关")
        self.assertEqual(self.sent(plugin), [])
        _, result = await confirm_post(plugin, "gamerule", "-1", rule="fireSpreadRadiusAroundPlayer")
        self.assertIs(result["confirmed"], True)
        self.assertEqual(result["readback"]["value"], -1)
        code, _ = await post(plugin, "gamerule", "-2", rule="fireSpreadRadiusAroundPlayer", preview=True)
        self.assertEqual(code, 400)
        code, _ = await post(plugin, "gamerule", "9", rule="snowAccumulationHeight", preview=True)
        self.assertEqual(code, 400)
        _, preview = await post(plugin, "gamerule", "false", rule="pvp", preview=True)
        self.assertEqual(preview["command"], "gamerule minecraft:pvp false")

    async def test_game_rule_write_is_confirmed_by_its_readback(self):
        for actual in ("false", "true"):
            with self.subTest(actual=actual):
                cmd = "gamerule minecraft:keep_inventory true"
                plugin = WorldPlugin({
                    cmd: "Gamerule minecraft:keep_inventory is now set to: true",
                    "gamerule minecraft:keep_inventory": f"Gamerule keep_inventory is currently set to: {actual}",
                }, version="1.21.11")
                code, preview = await post(plugin, "gamerule", "true", rule="keepInventory", preview=True)
                self.assertEqual((code, preview["command"]), (200, cmd))
                code, _ = await post(plugin, "gamerule", "true", rule="keepInventory")
                self.assertEqual(code, 400)
                self.assertEqual(self.sent(plugin), [])
                _, result = await post(plugin, "gamerule", "true", rule="keepInventory", expected_command=cmd,
                                       preview_token=preview["preview_token"])
                self.assertEqual(self.sent(plugin), [cmd, "gamerule minecraft:keep_inventory"])
                self.assertIs(result["confirmed"], actual == "true", "G2 规则回读不符时不能报已确认")
                self.assertIs(result["readback"]["value"], actual == "true")
        _, audit = await call(plugin, "GET", "audit")
        self.assertEqual(len(audit["items"]), 2)
        self.assertEqual(audit["items"][0]["params"], {"rule": "keepInventory", "value": "true"})

    async def test_write_eof_is_visible_and_audited_as_unconfirmed(self):
        command = "gamerule keepInventory true"
        query = "gamerule keepInventory"
        plugin = WorldPlugin({
            command: RconError("RCON 读取失败: EOF", phase=RconError.PHASE_READ),
            query: "keepInventory = true",
        })
        _, result = await confirm_post(plugin, "gamerule", "true", rule="keepInventory")
        self.assertEqual(self.sent(plugin), [command, query], "R3 已发送的写命令只能尝试一次")
        self.assertEqual(result["readback"]["value"], True)
        self.assertIs(result["confirmed"], False)
        self.assertFalse(result["ok"])
        self.assertIn("写操作回执未确认", result["note"], "R3 读回现状不能替代原写入回执")
        _, audit = await call(plugin, "GET", "audit")
        self.assertEqual(len(audit["items"]), 1)
        self.assertIs(audit["items"][0]["confirmed"], False)
        self.assertEqual(audit["items"][0]["state"], "unreachable")

    async def test_game_rules_validate_inputs_and_negotiate_unknown_version(self):
        plugin = WorldPlugin()
        for key, value in (("keepInventory stop", "true"), ("keepInventory", "false\nlist"),
                           ("randomTickSpeed", "2147483648"), ("randomTickSpeed", "-1"), ("randomTickSpeed", "1e2")):
            code, _ = await post(plugin, "gamerule", value, rule=key, preview=True)
            self.assertEqual(code, 400, "G3 规则和值必须分别通过白名单与类型检查")
        code, _ = await call(plugin, "POST", "action", group="world", username="readonly",
                             body={"action": "gamerule", "rule": "keepInventory", "value": "true"})
        self.assertEqual(code, 403)
        self.assertEqual(self.sent(plugin), [])
        self.assertFalse(self.audit.exists())

        unknown = WorldPlugin({
            "gamerule keepInventory": 'Unknown command. Type "/help" for help.',
            "gamerule minecraft:keep_inventory": "Gamerule minecraft:keep_inventory is currently set to: false",
        }, version="")
        _, preview = await post(unknown, "gamerule", "true", rule="keepInventory", preview=True)
        self.assertEqual(preview["command"], "gamerule minecraft:keep_inventory true")
        self.assertEqual(self.sent(unknown), ["gamerule keepInventory", "gamerule minecraft:keep_inventory"])
        self.assertFalse(self.audit.exists())

    async def test_degraded_states_and_command_guard(self):
        older = WorldPlugin({"time query daytime": "/time <set|add> <value>",
                             "gamerule doDaylightCycle": "doDaylightCycle = true"}, version="1.7.10")
        _, payload = await snapshot(older, query="details=1")
        self.assertEqual(payload["daytime"]["state"], "unsupported")
        self.assertEqual(payload["daytime"]["raw"], "/time <set|add> <value>")
        self.assertEqual(set(payload["disabled"]["time"]), {"day", "noon", "night", "midnight"})
        _, result = await post(older, "time", "day")
        self.assertEqual(result["state"], "unsupported")
        self.assertNotIn("time set day", self.sent(older))

        modern = WorldPlugin({"time query daytime": "The time is 6000"}, version="1.21.11")
        _, payload = await snapshot(modern)
        self.assertIn("minecraft:advance_time", payload["disabled"]["freeze"]["on"], "R6 新版冻结时间必须提示改名")
        self.assertEqual(set(payload["disabled"]["freeze"]), {"on", "off"})
        self.assertEqual(self.sent(modern), ["time query daytime", "time query day", "gamerule minecraft:advance_time"])

        blocked = WorldPlugin({"weather rain": "Set the weather to rain"})
        blocked.block.add("weather rain")
        _, result = await post(blocked, "weather", "rain")
        self.assertEqual(result["state"], "unsupported")
        self.assertEqual(blocked.events, [("guard", "weather rain", "web_world_admin")])

        unreachable = WorldPlugin(connect_error=ConnectionError("RCON off"))
        _, result = await post(unreachable, "time", "day")
        self.assertEqual(result["state"], "unreachable")
        self.assertEqual(result["note"], "RCON off")


if __name__ == "__main__":
    unittest.main(verbosity=2)
