"""世界 SSE 的只读采样和昼夜循环缓存。"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import _paths  # noqa: F401 - 初始化 Windows 控制台编码。
from test_v0450_world import WorldPlugin, world_admin
from astrbot_plugin_Scintilla_MC_Server_Control.core.rcon import AsyncRcon
from astrbot_plugin_Scintilla_MC_Server_Control.core import server_card
from astrbot_plugin_Scintilla_MC_Server_Control.core.command_result import parse_daytime_reply


class WorldClockChecks(unittest.IsolatedAsyncioTestCase):
    async def test_cumulative_time_189(self):
        for ticks in (23999, 24000, 25000, 49000, 1000000, 2147483646):
            raw = f"Time is {ticks}"
            p = WorldPlugin({"time query daytime": raw, "gamerule doDaylightCycle": "doDaylightCycle = true"},
                            version="1.8.9")
            snap = await world_admin.snapshot(p, admin=True)
            stream = await world_admin.sample_world(p)
            expected = divmod(ticks, 24000)
            self.assertEqual((snap["day"], snap["daytime"]["value"]), expected,
                             "C1 1.8.9 从累计时间读出天数和日内时间")
            self.assertEqual((stream["day"], stream["daytime"]), expected)
            self.assertEqual(snap["daytime"]["raw"], raw)
            self.assertNotIn(("send", "time query day"), p.events)
            card = await server_card.sample_with(p, p)
            field = next(f for f in card["fields"] if f["key"] == "daytime")
            self.assertEqual(field.get("ticks"), expected[1], "C2 服务器卡同步换算累计时间")
            self.assertEqual(field["value"], snap["daytime"]["clock"])
            self.assertEqual(parse_daytime_reply(raw, mc=(1, 8, 9)), expected[1])
        for mc in (None, (1, 7, 10), (1, 9, 4), (1, 21, 11)):
            self.assertIsNone(parse_daytime_reply("Time is 25000", mc=mc), "C1 其他版本仍拒绝越界时间")
        for raw in ("-1", "Time is -2", "Time is 2147483648", "Time is 25000 ticks", "Usage: /time"):
            self.assertIsNone(parse_daytime_reply(raw, mc=(1, 8, 9)))

    async def test_world_day_uses_the_complete_read_path(self):
        replies = {"time query daytime": "The time is 0", "time query day": "The time is 128",
                   "gamerule doDaylightCycle": "doDaylightCycle = true"}
        plugin = WorldPlugin()
        rcon = AsyncRcon()
        wire = []

        async def execute(command, _timeout, *, sample=False, target_is_current=None):
            wire.append((command, sample))
            rcon.last_boundary_confirmed = not sample
            rcon.last_response_received = True
            return replies[command]

        with patch.object(plugin, "_get_rcon", AsyncMock(return_value=rcon)), patch.object(rcon, "_execute", execute):
            payload = await world_admin.sample_world(plugin)
        if payload["day"] != 128:
            raise AssertionError("W1 天数查询须经过 RCON 完整只读模式")
        self.assertEqual(wire, [("time query daytime", True), ("time query day", False),
                               ("gamerule doDaylightCycle", True)])

    async def test_world_payload_uses_real_ticks_day_and_daylight(self):
        plugin = WorldPlugin({"time query daytime": "The time is 0", "time query day": "The time is 128",
                              "gamerule doDaylightCycle": "doDaylightCycle = false"})
        clock = SimpleNamespace(monotonic=lambda: 10, time=lambda: 1_796_600_000)
        with patch.object(world_admin, "time", clock):
            payload = await world_admin.sample_world(plugin)
        self.assertEqual((payload["daytime"], payload["day"], payload["sampled_at"]), (0, 128, 1_796_600_000))
        if payload.get("daylight_cycle") is not False:
            raise AssertionError("W1 世界校准事件必须携带服务端读到的昼夜循环规则")
        self.assertEqual([event[1] for event in plugin.events if event[0] == "send"],
                         ["time query daytime", "time query day", "gamerule doDaylightCycle"])

    async def test_cache_refreshes_on_time_change_freeze_expiry_and_rcon_reset(self):
        ticks, day, rule = "time query daytime", "time query day", "gamerule doDaylightCycle"
        plugin = WorldPlugin({ticks: "1000", day: "18", rule: "doDaylightCycle = true"})
        elapsed = 0
        clock = SimpleNamespace(monotonic=lambda: elapsed, time=lambda: 1_796_600_000 + elapsed)
        with patch.object(world_admin, "time", clock):
            self.assertIs((await world_admin.sample_world(plugin))["daylight_cycle"], True)
            elapsed = 6
            plugin.replies[ticks] = "1120"
            self.assertIs((await world_admin.sample_world(plugin))["daylight_cycle"], True)
            self.assertEqual([event[1] for event in plugin.events if event[0] == "send"].count(rule), 1)
            elapsed = 12
            plugin.replies[rule] = "doDaylightCycle = false"
            self.assertIs((await world_admin.sample_world(plugin))["daylight_cycle"], False)
            elapsed = 18
            plugin.replies[ticks] = "1240"
            plugin.replies[rule] = "doDaylightCycle = true"
            self.assertIs((await world_admin.sample_world(plugin))["daylight_cycle"], True)
            elapsed = 48
            plugin.replies[ticks] = "1840"
            await world_admin.sample_world(plugin)
            self.assertEqual([event[1] for event in plugin.events if event[0] == "send"].count(rule), 4)
            elapsed = 49
            plugin._rcon_generation = 1
            plugin.replies[rule] = "doDaylightCycle = false"
            self.assertIs((await world_admin.sample_world(plugin))["daylight_cycle"], False)

    async def test_modern_rule_and_unrecognized_day(self):
        rule = "gamerule minecraft:advance_time"
        plugin = WorldPlugin({"time query daytime": "23999", "time query day": "The time is -1",
                              rule: "Gamerule minecraft:advance_time is currently set to: true"}, version="1.21.11")
        payload = await world_admin.sample_world(plugin)
        self.assertEqual(payload["daytime"], 23999)
        self.assertIsNone(payload["day"])
        self.assertIs(payload["daylight_cycle"], True)
        self.assertEqual(payload["daylight_status"]["name"], "minecraft:advance_time")


if __name__ == "__main__":
    unittest.main(verbosity=2)
