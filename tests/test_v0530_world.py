"""世界 SSE 的只读采样和昼夜循环缓存。"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import _paths  # noqa: F401 - 初始化 Windows 控制台编码。
from test_v0450_world import WorldPlugin, world_admin
from astrbot_plugin_Scintilla_MC_Server_Control.core.rcon import AsyncRcon


class WorldClockChecks(unittest.IsolatedAsyncioTestCase):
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
