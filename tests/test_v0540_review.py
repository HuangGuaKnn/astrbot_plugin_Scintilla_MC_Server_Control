"""静态审查修复的鉴权、只读查询和退避判据。"""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from _paths import add_sys_paths, require_app

add_sys_paths()
require_app()

import jwt
from starlette.requests import Request

from test_v0520_monitor_stream import PATH, failure, success, token
from test_v0450_world import WorldPlugin
from test_v0260_player_admin import ADMIN

from astrbot.api import web as sdk_web
from astrbot_plugin_Scintilla_MC_Server_Control.core import monitor_stream, player_admin, read_stream, web_api, world_admin
from astrbot_plugin_Scintilla_MC_Server_Control.core.rcon import RconError


CHANNELS = ("metrics", "console_log", "chat")
ACTION = f"{web_api.PAGE_PREFIX}/world/action"


class ReviewChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plugin = WorldPlugin({"time set noon": "Set the time to 6000", "time query daytime": "The time is 6000"})
        web_api.McControlWebApi(self.plugin).register()

    async def request(self, method, path, *, authorization="", cookie="", site="", query="", body=None):
        headers = {"authorization": authorization, "cookie": f"astrbot_dashboard_jwt={cookie}",
                   "content-type": "application/json", "sec-fetch-site": site}

        async def receive():
            return {"type": "http.request", "body": json.dumps(body).encode("utf-8")}

        req = Request({"type": "http", "method": method, "path": f"/api/v1/plugins/extensions/{path}",
                       "headers": [(key.encode(), value.encode()) for key, value in headers.items()],
                       "query_string": query.encode()}, receive)
        with sdk_web.bind_request_context(sdk_web.PluginRequest(req, username=ADMIN)):
            response = await self.plugin.routes[method, path]()
        if hasattr(response, "body_iterator"):
            await response.body_iterator.aclose()
        return response

    async def test_a1_shared_parser(self):
        bearer = "Bearer " + token(source="desktop")
        with patch.object(web_api, "_parse_authorization", wraps=web_api._parse_authorization) as parser:
            await self.request("POST", ACTION, authorization=bearer, body={"action": "time", "value": "noon", "preview": True})
            self.assertEqual(parser.call_count, 1, "A1 管理写接口必须调用共用 Authorization 解析")
            for index, channel in enumerate(CHANNELS, 2):
                await self.request("GET", PATH, authorization=bearer, query=f"channel={channel}")
                self.assertEqual(parser.call_count, index, "A1 每个推送通道必须调用一次共用 Authorization 解析")

    async def test_a2_lowercase_and_stream_scope(self):
        desktop, dashboard = token(source="desktop"), token()
        for args, expected in (({"authorization": f"bearer {desktop}"}, 200),
                               ({"authorization": f"BEARER {desktop}"}, 200),
                               ({"authorization": f"bearer {dashboard}"}, 401),
                               ({"cookie": dashboard}, 200),
                               ({"authorization": f"bearer {desktop}", "site": "same-site"}, 401)):
            with self.subTest(expected=expected, header_names=tuple(args)):
                results = [await self.request("GET", PATH, query=f"channel={channel}", **args) for channel in CHANNELS]
                self.assertEqual([item.status_code for item in results], [expected] * len(CHANNELS),
                                 "A2 小写桌面 Bearer 必须通过三个通道，普通 Bearer 仍需降级")

    async def test_a3_invalid_key_is_401(self):
        bearer = "Bearer " + token(source="desktop")
        try:
            with patch.object(jwt, "decode", side_effect=jwt.InvalidKeyError("private diagnostic")):
                responses = [await self.request("GET", PATH, authorization=bearer, query=f"channel={channel}")
                             for channel in CHANNELS]
                responses.append(await self.request("POST", ACTION, authorization=bearer,
                                                    body={"action": "time", "value": "noon", "preview": True}))
        except jwt.InvalidKeyError as exc:
            raise AssertionError("A3 JWT 密钥异常必须返回 401") from exc
        for response in responses:
            self.assertEqual(response.status_code, 401, "A3 JWT 密钥异常必须返回 401")
            self.assertNotIn(b"private diagnostic", response.body)
        self.assertEqual(self.plugin.events, [])

    async def test_a4_dashboard_bearer_can_confirm_write(self):
        dashboard = token()
        body = {"action": "time", "value": "noon"}
        response = await self.request("POST", ACTION, authorization=f"bearer {dashboard}",
                                      body={**body, "preview": True})
        preview = json.loads(response.body)
        self.assertEqual((response.status_code, preview.get("command")), (200, "time set noon"),
                         "A4 普通 Dashboard Bearer 必须能预览和确认写入")
        self.assertFalse(any(event[0] == "send" for event in self.plugin.events))
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(player_admin, "_audit_path", return_value=Path(directory) / "audit.jsonl"):
                response = await self.request("POST", ACTION, authorization=f"bEaReR {dashboard}", body={
                    **body, "expected_command": preview["command"], "preview_token": preview["preview_token"],
                })
        self.assertEqual((response.status_code, json.loads(response.body).get("confirmed")), (200, True),
                         "A4 普通 Dashboard Bearer 必须能预览和确认写入")
        self.assertEqual([event[1] for event in self.plugin.events if event[0] == "send"],
                         ["time set noon", "time query daytime"])

    async def test_g1_rules_take_current_link_inside_lock(self):
        replacement = WorldPlugin(version="1.20.1")
        first = WorldPlugin(version="1.20.1")
        plugin = WorldPlugin(version="1.20.1")
        old = AsyncMock(side_effect=RconError("RCON 实例已退役"))
        replacement.command = AsyncMock(side_effect=lambda command: f"{command.split()[1]} = true")
        current = first

        async def first_read(command):
            nonlocal current
            first.command = old
            current = replacement
            return f"{command.split()[1]} = false"

        async def get_link():
            self.assertTrue(world_admin._lock(plugin).locked())
            return current

        first.command = first_read
        plugin._get_rcon = get_link
        rows = (await world_admin.game_rules(plugin, admin=True))["rules"]
        self.assertEqual([row["value"] for row in rows[:2]], [False, True],
                         "G1 每条规则都须在锁内取得当前连接")
        old.assert_not_awaited()
        self.assertGreater(replacement.command.await_count, 1)

    async def test_g1_expired_budget_skips_wait_for(self):
        delays = []

        async def wait_for(coro, timeout):
            coro.close()
            delays.append(timeout)
            raise asyncio.TimeoutError

        clock = SimpleNamespace(time=lambda: 50.0)
        stub = SimpleNamespace(get_running_loop=lambda: clock, wait_for=wait_for, TimeoutError=asyncio.TimeoutError)
        with patch.object(world_admin, "asyncio", stub), patch.object(world_admin, "_GAME_RULE_READ_TIMEOUT", 0):
            rows = (await world_admin.game_rules(self.plugin, admin=True))["rules"]
        self.assertEqual(delays, [], "G1 耗尽的预算不能进入 wait_for")
        self.assertTrue(any(row["state"] == "unreachable" and "超时" in row["note"] for row in rows))
        self.assertEqual(self.plugin.events, [])

    async def test_c1_modern_snapshot_reads_namespaced_rule(self):
        command = "gamerule minecraft:advance_time"
        for daylight in (True, False):
            modern = WorldPlugin({"time query daytime": "6000", "time query day": "13",
                                  command: f"Gamerule minecraft:advance_time is currently set to: {str(daylight).lower()}"},
                                 version="1.21.11")
            data = await world_admin.snapshot(modern, admin=True)
            self.assertEqual((data["day"], data["daylight"].get("name"), data["daylight"]["value"]),
                             (13, "minecraft:advance_time", daylight), "C1 状态接口须回读新版昼夜规则")
            self.assertEqual(set(data["disabled"]["freeze"]), {"on", "off"})
            self.assertIn("minecraft:advance_time", data["disabled"]["freeze"]["on"])
            self.assertEqual([event[1] for event in modern.events if event[0] == "send"],
                             ["time query daytime", "time query day", command])

    async def test_b1_backoff_both_samplers_and_success_reset(self):
        for module, interval, degraded, healthy in (
            (monitor_stream, 2, failure(), success()),
            (read_stream, 6, {"": {"daytime": None, "sampled_at": None}}, {"": {"daytime": 6000, "sampled_at": 1}}),
        ):
            attempts = iter((RuntimeError("down"), RuntimeError("still down"), degraded, degraded, degraded,
                             healthy, RuntimeError("down again")))
            elapsed = 0
            delays = []

            async def sample(*_):
                nonlocal elapsed
                elapsed += 0.25
                result = next(attempts)
                if isinstance(result, Exception):
                    raise result
                return result

            async def sleep(delay):
                nonlocal elapsed
                delays.append(delay)
                elapsed += delay
                if len(delays) == 7:
                    sampler._closed = True

            if module is monitor_stream:
                sampler = monitor_stream.MonitorStream(sample, lambda: 0)
                sampler._subscribers.add(asyncio.Queue(1))
            else:
                sampler = read_stream.ReadStream("world", interval, sample, lambda: 0)
                sampler._consumers = 1
            clock = SimpleNamespace(get_running_loop=lambda: SimpleNamespace(time=lambda: elapsed), sleep=sleep)
            with patch.object(module, "asyncio", clock), patch.object(module.logger, "exception") as log:
                await sampler._run()
            first = min(30, 2 * interval)
            self.assertEqual(delays, [first, min(30, 4 * interval), min(30, 8 * interval), 30, 30, interval - 0.25, first],
                             "B1 两种采样器都须退避，成功后恢复正常间隔")
            self.assertEqual(log.call_count, 2, "B1 异常日志每个连续失败周期只记录一次")

    async def test_b1_heartbeats_continue_during_backoff(self):
        metric_sample = AsyncMock(return_value=failure())
        read_sample = AsyncMock(return_value={"": {"ok": False, "lines": []}})
        for stream, sample in ((monitor_stream.MonitorStream(metric_sample, lambda: 0), metric_sample),
                               (read_stream.ReadStream("console_log", 2, read_sample, lambda: 0), read_sample)):
            events = stream.events(time.time() + 60)
            try:
                with patch.object(monitor_stream, "HEARTBEAT_INTERVAL", 0.02):
                    self.assertTrue((await asyncio.wait_for(anext(events), 1)).startswith("event: "))
                    self.assertEqual(await asyncio.wait_for(anext(events), 1), ": ping\n\n")
                sample.assert_awaited_once()
            finally:
                await events.aclose()
                await stream.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
