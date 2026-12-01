"""后置哨兵、只读取样、异常回执与读取入口的契约。"""
from __future__ import annotations

import asyncio
import unittest
from contextlib import asynccontextmanager

import _paths  # noqa: F401 - 初始化独立运行时的控制台编码。
from test_v0223_hardening import _read, pkt
from test_v0450_world import WorldPlugin, call, confirm_post

from astrbot_plugin_Scintilla_MC_Server_Control.core import player_admin, server_card
from astrbot_plugin_Scintilla_MC_Server_Control.core.rcon import AsyncRcon, RconError


@asynccontextmanager
async def connection(handler, **client_options):
    async def serve(reader, writer):
        try:
            login, _, _ = await _read(reader)
            writer.write(pkt(login, 2, ""))
            await writer.drain()
            await handler(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    async with server:
        client = AsyncRcon(port=server.sockets[0].getsockname()[1], timeout=1.5, **client_options)
        try:
            yield client
        finally:
            await client.close()


class DisplayPlugin(WorldPlugin):
    def __init__(self, samples, replies=None):
        super().__init__(replies, version="1.20.1", remote=True)
        self.samples = samples

    async def sample(self, command):
        self.events.append(("sample", command))
        self.last_boundary_confirmed = False
        reply = self.samples[command]
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def command(self, command):
        self.last_boundary_confirmed = True
        return await super().command(command)


class RconChecks(unittest.IsolatedAsyncioTestCase):
    async def test_probe_waits_for_first_frame_and_keeps_the_tail(self):
        before_first_frame = []

        async def exchange(reader, writer):
            request, _, _ = await _read(reader)
            pending = asyncio.create_task(_read(reader))
            done, _ = await asyncio.wait((pending,), timeout=0.04)
            before_first_frame.append(bool(done))
            writer.write(pkt(request, 0, "FIRST"))
            await writer.drain()
            probe, _, _ = await pending
            writer.write(pkt(request, 0, "LAST") + pkt(probe, 0, ""))
            await writer.drain()

        async with connection(exchange) as client:
            result = await client.command("banlist players")
            self.assertEqual(before_first_frame, [False], "R1 收到首帧之前不能发送哨兵")
            self.assertEqual(result, "FIRSTLAST", "R1 首帧之后仍需收齐长响应")
            self.assertIs(client.last_boundary_confirmed, True)

    async def test_samples_have_no_probe_and_late_chunks_do_not_enter_other_replies(self):
        requests = []

        async def exchange(reader, writer):
            request, _, command = await _read(reader)
            requests.append(command)
            writer.write(pkt(request, 0, "There are 1/20 players online: Steve"))
            await writer.drain()
            rule_request, _, command = await _read(reader)
            requests.append(command)
            writer.write(pkt(request, 0, "late first sample") + pkt(rule_request, 0, "keepInventory = false"))
            await writer.drain()
            bans, _, command = await _read(reader)
            requests.append(command)
            writer.write(pkt(rule_request, 0, "late second sample") + pkt(bans, 0, "FIRST"))
            await writer.drain()
            probe, _, command = await _read(reader)
            requests.append(command)
            writer.write(pkt(bans, 0, "LAST") + pkt(probe, 0, ""))
            await writer.drain()

        async with connection(exchange) as client:
            with self.assertRaisesRegex(ValueError, "RCON 取样", msg="R8 写命令不能进入只读取样"):
                await client.sample("gamerule keepInventory true")
            online = await client.sample("list")
            self.assertEqual(online, "There are 1/20 players online: Steve")
            self.assertIs(client.last_boundary_confirmed, False, "R8 只读取样不能标为已确认")
            try:
                value = await client.sample("gamerule keepInventory")
                bans = await client.command("banlist players")
            except RconError as exc:
                self.fail(f"R8 迟到的只读分片不得影响后续独立响应：{exc}")
            self.assertEqual(value, "keepInventory = false")
            self.assertEqual(bans, "FIRSTLAST")
            self.assertIs(client.last_boundary_confirmed, True)
            self.assertEqual(requests, ["list", "gamerule keepInventory", "banlist players", ""],
                             "R8 短查询不发哨兵，名单长响应必须确认边界")

    async def test_write_eof_is_never_replayed_and_records_diagnostics(self):
        requests = []
        notes = []

        class Logger:
            def warning(self, fmt, *args):
                notes.append(fmt % args)

        async def disconnect(reader, writer):
            _, _, command = await _read(reader)
            requests.append(command)

        async with connection(disconnect, logger=Logger()) as client:
            with self.assertRaises(RconError) as caught:
                await client.command("time set day")
            self.assertEqual(requests, ["time set day"], "R3 发出后遇到 EOF 不得重复发送写命令")
            self.assertEqual(caught.exception.phase, RconError.PHASE_READ)
            self.assertIs(client.last_boundary_confirmed, False)
            self.assertIs(client.connected, False)
        diagnostics = "\n".join(notes)
        for marker in ("[RCON 读失败诊断]", "at_eof=True", "peer=", "连接年龄=", "哨兵漏=", "idle未确认="):
            self.assertIn(marker, diagnostics, f"R5 关连接前的 EOF 诊断必须保留 {marker}")

    async def test_players_sample_only_for_display_and_fall_back_on_incomplete_list(self):
        plugin = DisplayPlugin(
            {"list": "There are 1/20 players online: Steve"},
            {"banlist players": "There are no bans", "banlist ips": "There are no bans"},
        )
        online = await player_admin.get_online(plugin)
        self.assertEqual((online["state"], online["players"]), ("ok", ["Steve"]))
        self.assertIs(online.get("boundary_confirmed"), False, "R8 只读名单必须标明取样边界")
        await player_admin.get_bans(plugin)
        calls = [event[:2] for event in plugin.events if event[0] in ("sample", "send")]
        self.assertEqual(calls, [("sample", "list"), ("send", "banlist players"), ("send", "banlist ips")],
                         "R8 封禁名单必须走完整回读")

        partial = DisplayPlugin(
            {"list": "There are 2/20 players online: Steve"},
            {"list": "There are 2/20 players online: Steve, Alex"},
        )
        online = await player_admin.get_online(partial)
        self.assertEqual(online["players"], ["Steve", "Alex"], "R8 首帧名单缺人时回读完整名单")

    async def test_monitor_takes_short_samples_and_keeps_forge_output_on_sentinel(self):
        plugin = DisplayPlugin(
            {"list": RconError("EOF", phase=RconError.PHASE_READ),
             "time query daytime": "The time is 1000", "tps": 'Unknown command. Type "/help" for help.'},
            {"forge tps": "Overall: Mean tick time: 2.0 ms. Mean TPS: 20.0"},
        )
        payload = await server_card.sample(plugin)
        fields = {row["key"]: row for row in payload["fields"]}
        self.assertEqual(fields["online"]["state"], "unreachable")
        self.assertEqual(fields["daytime"]["ticks"], 1000, "R4 在线采样失败不能污染监控的时间或指标")
        self.assertIs(fields["daytime"].get("boundary_confirmed"), False)
        self.assertEqual(fields["tps"]["tps"]["1m"], 20.0)
        calls = [event[:2] for event in plugin.events if event[0] in ("sample", "send")]
        self.assertEqual(calls, [("sample", "list"), ("sample", "time query daytime"),
                                 ("sample", "tps"), ("send", "forge tps")])

    async def test_tick_sample_preserves_mspt_only(self):
        unknown = 'Unknown command. Type "/help" for help.'
        plugin = DisplayPlugin({
            "tps": unknown, "mspt": unknown,
            "tick query": "The game is running normally. Average time per tick: 1.8 ms",
        }, {"forge tps": unknown})
        result = await server_card.probe_tps(plugin, sample=True)
        self.assertEqual((result.source, result.mspt), ("tick query", 1.8))
        self.assertIsNone(result.tps_1m, "R6 监控取样的 tick query 只提供 MSPT")
        self.assertIs(result.boundary_confirmed, False)

    async def test_world_rules_sample_but_writes_and_readback_require_boundary(self):
        query = "gamerule keepInventory"
        command = f"{query} true"
        plugin = DisplayPlugin(
            {query: "keepInventory = false"},
            {command: "Gamerule keepInventory is now set to: true", query: "keepInventory = true"},
        )
        _, payload = await call(plugin, "GET", "rules", group="world")
        keep = next(row for row in payload["rules"] if row["key"] == "keepInventory")
        self.assertIs(keep["value"], False, "R8 世界页仍要显示成功解析的只读值")
        self.assertIs(keep.get("boundary_confirmed"), False)

        _, result = await confirm_post(plugin, "gamerule", "true", rule="keepInventory")
        self.assertIs(result["confirmed"], True)
        sent = [event[1] for event in plugin.events if event[0] == "send"]
        self.assertEqual(sent, [command, query], "R8 规则写入和写后回读必须走完整边界")


if __name__ == "__main__":
    unittest.main(verbosity=2)
