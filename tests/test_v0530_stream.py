"""四类只读推送使用真实注册入口和独立订阅生命周期。"""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock

from _paths import add_sys_paths, require_app

add_sys_paths()
require_app()

from test_v0520_monitor_stream import PATH, request_stream, success, token
from test_v0260_player_admin import FakePlugin

from astrbot_plugin_Scintilla_MC_Server_Control.core.web_api import McControlWebApi


class StreamChannelChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plugin = FakePlugin()
        self.api = McControlWebApi(self.plugin)
        self.api._sample_stream_status = AsyncMock(return_value=success())
        self.api._read_stream_world = AsyncMock(return_value={"": {
            "daytime": 220, "day": 13, "daylight_cycle": False, "sampled_at": 10.0,
        }})
        self.log_batch = 0

        async def read_console(cursors):
            self.log_batch += 1
            return {cursor: {"ok": True, "lines": [f"line {self.log_batch}"],
                             "cursor": f"console-{self.log_batch}", "truncated": False}
                    for cursor in cursors}

        self.api._read_stream_console = AsyncMock(side_effect=read_console)
        self.api._read_stream_chat = AsyncMock(return_value={"chat-saved": {
            "ok": True, "lines": [{"type": "chat", "detail": "hi"}], "cursor": "chat-next",
        }})
        self.api.register()
        self.handler = self.plugin.routes["GET", PATH]
        self.addAsyncCleanup(self.close_sampler)

    async def close_sampler(self):
        if stream := getattr(self.plugin, "_monitor_stream", None):
            await stream.close()

    async def open(self, query):
        response = await request_stream(self.handler, cookie=token(), query=query)
        self.assertEqual(response.status_code, 200)
        self.addAsyncCleanup(response.body_iterator.aclose)
        return response.body_iterator

    async def frame(self, events, expected, timeout=1.0):
        data = await asyncio.wait_for(anext(events), timeout)
        self.assertTrue(data.startswith(f"event: {expected}\ndata: "))
        return json.loads(data.split("\ndata: ", 1)[1])

    async def test_four_event_names_and_independent_cadences(self):
        self.assertEqual((await request_stream(self.handler, cookie=token(), query="channel=unknown")).status_code, 400)
        metrics = await self.open("channel=metrics")
        world = await self.open("channel=world")
        chat = await self.open("channel=chat&cursor=chat-saved")
        console = await self.open("channel=console_log&cursor=console-saved")
        result = await asyncio.gather(
            self.frame(metrics, "metrics"), self.frame(world, "world"),
            self.frame(chat, "chat"), self.frame(console, "console_log"),
        )
        self.assertEqual(result[0]["online"], 0)
        self.assertEqual(result[1]["day"], 13)
        self.assertFalse(result[1]["daylight_cycle"])
        self.api._read_stream_chat.assert_awaited_once_with(("chat-saved",))
        self.api._read_stream_console.assert_awaited_once_with(("console-saved",))
        await chat.aclose()
        try:
            for index in (2, 3):
                feed = await self.frame(console, "console_log", timeout=1.35)
                self.assertEqual(feed["lines"], [f"line {index}"])
        except TimeoutError:
            raise AssertionError("X1 终端必须用独立节奏，不等待下一次指标周期") from None
        self.assertEqual(self.api._sample_stream_status.await_count, 1)
        self.assertEqual(self.api._read_stream_world.await_count, 1)
        await console.aclose()
        await world.aclose()
        await metrics.aclose()
        for channel in self.plugin._monitor_stream.channels.values():
            self.assertIsNone(channel._task)

    async def test_metrics_only_does_not_read_console_or_chat(self):
        stream = await self.open("channel=metrics")
        await self.frame(stream, "metrics")
        self.api._read_stream_console.assert_not_awaited()
        self.api._read_stream_chat.assert_not_awaited()
        await stream.aclose()
        self.assertIsNone(self.plugin._monitor_stream.channels["world"]._task)


if __name__ == "__main__":
    unittest.main(verbosity=2)
