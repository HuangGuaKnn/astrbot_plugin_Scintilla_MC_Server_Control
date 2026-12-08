"""监控 SSE 的共享采样、失效、鉴权与响应契约。"""
import asyncio
import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from _paths import add_sys_paths, require_app

add_sys_paths()
require_app()

import jwt
from starlette.requests import Request

from test_v0260_player_admin import ADMIN, EMPTY, SECRET, FakePlugin, call

from astrbot.api import web as sdk_web
from astrbot_plugin_Scintilla_MC_Server_Control import main
from astrbot_plugin_Scintilla_MC_Server_Control.core import monitor_stream, player_admin, web_api


PATH = f"{web_api.PAGE_PREFIX}/server/stream"


def token(*, kind=None, life=120, source=None, username=ADMIN):
    claims = {"username": username, "exp": time.time() + life}
    if kind:
        claims["token_type"] = kind
    if source:
        claims["auth_source"] = source
    return jwt.encode(claims, SECRET, algorithm="HS256")


def success(online=0):
    return {"ok": True, "card": {"overall": "empty" if online == 0 else "ok", "fields": [
        {"key": "online", "online": online, "max": 20, "boundary_confirmed": False},
        {"key": "tps", "tps": {"1m": 19.8}, "source": "/tps", "mspt": 21.2, "mspt_source": "/mspt"},
    ]}}


def failure():
    return {"ok": False, "card": {"overall": "unreachable", "fields": []}}


async def request_stream(handler, *, cookie="", bearer="", query="", actor=ADMIN):
    headers = []
    if cookie:
        headers.append((b"cookie", f"astrbot_dashboard_jwt={cookie}".encode()))
    if bearer:
        headers.append((b"authorization", f"Bearer {bearer}".encode()))
    req = Request({"type": "http", "method": "GET", "path": f"/api/v1/plugins/extensions/{PATH}",
                   "headers": headers, "query_string": query.encode()})
    with sdk_web.bind_request_context(sdk_web.PluginRequest(req, username=actor)):
        return await handler()


async def reading(iterator):
    frame = await asyncio.wait_for(anext(iterator), 1.0)
    assert frame.startswith("event: status\ndata: ") and frame.endswith("\n\n"), frame
    return json.loads(frame.partition("\ndata: ")[2])


class MonitorStreamChecks(unittest.IsolatedAsyncioTestCase):
    def make_stream(self, sample, generation=lambda: 0):
        stream = monitor_stream.MonitorStream(sample, generation)
        self.addAsyncCleanup(stream.close)
        return stream

    def generator(self, stream):
        events = stream.events(time.time() + 120)
        self.addAsyncCleanup(events.aclose)
        return events

    async def test_one_sampler_for_three_authenticated_connections(self):
        plugin = FakePlugin()
        api = web_api.McControlWebApi(plugin)
        samples = AsyncMock(side_effect=[success(), success(6)])
        api._sample_stream_status = samples
        api._read_stream_world = AsyncMock(return_value={"": {"daytime": 0}})
        api.register()
        self.assertNotIn(("POST", PATH), plugin.routes)
        credentials = token()
        with patch.object(monitor_stream, "SAMPLE_INTERVAL", 0.15):
            streams = []
            for _ in range(3):
                response = await request_stream(plugin.routes["GET", PATH], cookie=credentials)
                stream = plugin._monitor_stream
                self.addAsyncCleanup(stream.close)
                streams.append(response.body_iterator)
                self.addAsyncCleanup(response.body_iterator.aclose)
            first = await asyncio.gather(*(reading(stream) for stream in streams))
            if samples.await_count != 1 or first[0] != first[1] or first[1] != first[2]:
                raise AssertionError("S1 三个连接必须共享一次采样")
            polled = await plugin.routes["GET", f"{web_api.PAGE_PREFIX}/server/status"]()
            self.assertEqual(json.loads(polled.body), first[0])
            second = await asyncio.gather(*(reading(stream) for stream in streams))
            if samples.await_count != 2 or [item["online"] for item in second] != [6, 6, 6]:
                raise AssertionError("S1 三个连接必须共享一次采样")
        self.assertEqual(plugin.events, [], "S5 只读监控不得走写命令路径")

    async def test_confirmed_write_does_not_publish_an_event(self):
        plugin = FakePlugin({"kick Steve": "Kicked Steve", "list": EMPTY})
        api = web_api.McControlWebApi(plugin)
        api._sample_stream_status = AsyncMock(return_value=success(1))
        api._read_stream_world = AsyncMock(return_value={"": {"daytime": 0}})
        api.register()
        response = await request_stream(plugin.routes["GET", PATH], cookie=token())
        stream = plugin._monitor_stream
        self.addAsyncCleanup(stream.close)
        self.addAsyncCleanup(response.body_iterator.aclose)
        params = {"action": "kick", "player": "Steve"}
        with TemporaryDirectory() as directory, patch.object(
            player_admin, "_audit_path", return_value=Path(directory) / "audit.jsonl"
        ), patch.object(monitor_stream, "SAMPLE_INTERVAL", 180):
            await reading(response.body_iterator)
            _, preview = await call(plugin, "POST", "action", body={**params, "preview": True})
            self.assertEqual(plugin.events, [])
            _, result = await call(plugin, "POST", "action", body={
                **params, "expected_command": preview["command"], "preview_token": preview["preview_token"],
            })
            self.assertTrue(result["confirmed"])
            self.assertEqual([command for event, command, *_ in plugin.events if event == "send"],
                             ["kick Steve", "list"])
            if any(not queue.empty() for queue in stream._subscribers):
                raise AssertionError("S5 确认写入不得直接发布监控事件")

    async def test_idle_stops_and_first_subscriber_restarts(self):
        samples = AsyncMock(return_value=success())
        stream = self.make_stream(samples)
        with patch.object(monitor_stream, "SAMPLE_INTERVAL", 0.02):
            await asyncio.sleep(0.04)
            samples.assert_not_awaited()
            one = self.generator(stream)
            await reading(one)
            await one.aclose()
            if stream._task is not None:
                raise AssertionError("S2 末个订阅关闭后必须停止采样")
            await asyncio.sleep(0.04)
            samples.assert_awaited_once()
            two = self.generator(stream)
            await reading(two)
            self.assertEqual(samples.await_count, 2)

    async def test_real_termination_closes_stream_and_guards_old_route(self):
        host = main.McControlPlugin(FakePlugin().context)
        api = web_api.McControlWebApi(host)
        registered = host.context.register_web_api.__self__.routes
        api.register()
        api._sample_stream_status = AsyncMock(return_value=success())
        api._read_stream_world = AsyncMock(return_value={"": {"daytime": 0}})
        response = await request_stream(registered["GET", PATH], cookie=token())
        stream = host._monitor_stream
        self.addAsyncCleanup(stream.close)
        self.addAsyncCleanup(response.body_iterator.aclose)
        await reading(response.body_iterator)
        await host.terminate()
        if stream._task is not None or not stream._closed:
            raise AssertionError("S3 停用必须关闭监控流和采样任务")
        with self.assertRaises(StopAsyncIteration):
            await asyncio.wait_for(anext(response.body_iterator), 1)
        stale = await request_stream(registered["GET", PATH], cookie=token())
        self.assertEqual(stale.status_code, 503)

    async def test_missing_fields_are_null_and_failures_have_real_stale_time(self):
        samples = AsyncMock(side_effect=[success(), failure()])
        stream = self.make_stream(samples)
        with patch.object(monitor_stream, "SAMPLE_INTERVAL", 0.04):
            events = self.generator(stream)
            first = await reading(events)
            if first["tps_5m"] is not None or first["tps_15m"] is not None:
                raise AssertionError("S8 缺失测值必须是 null")
            self.assertEqual(first["online"], 0)
            self.assertEqual(first["source"], "/tps")
            self.assertEqual(first["mspt_source"], "/mspt")
            self.assertEqual(first["window"], {"tps": "1 分钟", "mspt": "1 分钟均值"})
            self.assertFalse(first["boundary_confirmed"])
            self.assertIsInstance(first["sampled_at"], float)
            stale = await reading(events)
            self.assertEqual(stale["sampled_at"], first["sampled_at"])
            self.assertEqual(stale["tps_1m"], first["tps_1m"])
            self.assertTrue(stale["stale"])

    async def test_generation_change_discards_old_sample_and_stale_data(self):
        generation = 0
        attempts = 0

        async def sample():
            nonlocal generation, attempts
            attempts += 1
            if attempts == 1:
                generation = 1
                return success(8)
            return failure()

        stream = self.make_stream(sample, lambda: generation)
        with patch.object(monitor_stream, "SAMPLE_INTERVAL", 0.03):
            current = await reading(self.generator(stream))
        self.assertTrue(current["stale"])
        self.assertIsNone(current["online"])
        self.assertIsNone(current["window"])
        self.assertIsNone(current["sampled_at"])

    async def test_heartbeat_arrives_during_blocked_read(self):
        self.assertEqual(monitor_stream.HEARTBEAT_INTERVAL, 15)
        stream = self.make_stream(asyncio.Event().wait)
        with patch.object(monitor_stream, "HEARTBEAT_INTERVAL", 0.025):
            frame = await asyncio.wait_for(anext(self.generator(stream)), 0.6)
        self.assertEqual(frame, ": ping\n\n")

    async def test_auth_and_headers_for_sdk_and_native_fallback(self):
        plugin = FakePlugin()
        api = web_api.McControlWebApi(plugin)
        api._sample_stream_status = AsyncMock(return_value=success())
        api._read_stream_world = AsyncMock(return_value={"": {"daytime": 0}})
        handler = api.get_server_stream
        credentials = token()
        desktop = token(source="desktop")
        asset = token(kind="plugin_page_asset", source="desktop")
        for args in ({}, {"bearer": credentials}, {"query": f"token={desktop}"},
                     {"query": f"asset_token={asset}"}, {"bearer": asset}, {"cookie": asset},
                     {"cookie": token(life=-5)}, {"bearer": token(source="desktop", life=-5)},
                     {"bearer": desktop, "actor": "api_key:sample"},
                     {"bearer": token(source="desktop", username="other-user")},
                     {"bearer": jwt.encode({"username": ADMIN, "auth_source": "desktop"}, SECRET, algorithm="HS256")}):
            response = await request_stream(handler, **args)
            if response.status_code != 401:
                raise AssertionError("S9 监控流必须拒绝普通 Bearer、越权、过期和页面资源凭据")
        self.assertFalse(hasattr(plugin, "_monitor_stream"))
        for missing in (False, True):
            with patch.dict(vars(sdk_web)):
                if missing:
                    vars(sdk_web).pop("stream_response", None)
                response = await request_stream(handler, cookie=credentials)
                self.addAsyncCleanup(plugin._monitor_stream.close)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
                self.assertEqual(response.headers["cache-control"], "no-cache")
                self.assertEqual(response.headers["x-accel-buffering"], "no")
                self.assertEqual(response.headers["connection"], "keep-alive")
                self.assertNotIn(credentials, json.dumps(await reading(response.body_iterator)))
                await response.body_iterator.aclose()

    async def test_desktop_bearer_without_valid_cookie_gets_status(self):
        plugin = FakePlugin()
        api = web_api.McControlWebApi(plugin)
        api._sample_stream_status = AsyncMock(return_value=success())
        api._read_stream_world = AsyncMock(return_value={"": {"daytime": 0}})
        api.register()
        desktop = token(source="desktop")
        for cookie in ("", token(life=-5)):
            response = await request_stream(plugin.routes["GET", PATH], cookie=cookie, bearer=desktop)
            if response.status_code != 200:
                raise AssertionError("S9 无有效 cookie 的桌面会话 Bearer 必须收到实时事件")
            self.addAsyncCleanup(plugin._monitor_stream.close)
            self.addAsyncCleanup(response.body_iterator.aclose)
            sample = await reading(response.body_iterator)
            self.assertEqual(sample["online"], 0)
            self.assertNotIn(desktop, json.dumps(sample))
            await response.body_iterator.aclose()


if __name__ == "__main__":
    unittest.main(verbosity=2)
