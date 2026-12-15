"""收尾体检的跨入口回归，用内存连接和临时归档验证失败路径。"""
from __future__ import annotations

import asyncio
import io
import json
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from _paths import PLUGIN_DIR
from test_v0260_player_admin import NO_BANS, WL_ADD, FakePlugin, call
from test_v0400_tps_probe import FORGE, PAPER, FakePlugin as TpsPlugin, FakeRcon
from test_v0450_world import WorldPlugin
from test_v0460_rcon import DisplayPlugin

from astrbot_plugin_Scintilla_MC_Server_Control.core import player_admin, server_card, web_api, world_admin
from astrbot_plugin_Scintilla_MC_Server_Control.core.rcon import AsyncRcon
from astrbot_plugin_Scintilla_MC_Server_Control.main import McControlPlugin

sys.path.insert(0, str(PLUGIN_DIR))
from run_release_verify import ROOT, check_export_ignore


class MemoryRcon(FakeRcon):
    last_boundary_confirmed = True
    in_flight = False

    def retire(self):
        pass

    async def close(self):
        pass


class TargetPlugin(WorldPlugin):
    _get_rcon = McControlPlugin._get_rcon
    _cfg_gen = McControlPlugin._cfg_gen
    reset_rcon = McControlPlugin.reset_rcon

    def __init__(self, link):
        super().__init__(remote=True)
        self.target = link
        self._rcon = None
        self._rcon_lock = asyncio.Lock()

    def _build_rcon(self):
        return self.target


def confirmation(body, preview):
    return {**body, "expected_command": preview["command"], "preview_token": preview["preview_token"]}


class CloseoutChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.audit = self.root / "audit.jsonl"
        audit_path = patch.object(player_admin, "_audit_path", return_value=self.audit)
        audit_path.start()
        self.addCleanup(audit_path.stop)

    async def test_both_confirmations_are_bound_to_the_preview_target(self):
        replies = {
            "difficulty hard": "The difficulty has been set to Hard",
            "whitelist add Steve": WL_ADD,
            "whitelist list": "There are 1 whitelisted player(s): Steve",
        }
        for group, body, expected in (
            ("world", {"action": "difficulty", "value": "hard"}, ["difficulty hard"]),
            ("player", {"action": "whitelist_add", "player": "Steve"}, ["whitelist add Steve", "whitelist list"]),
        ):
            with self.subTest(group=group):
                first, second = MemoryRcon(replies), MemoryRcon(replies)
                plugin = TargetPlugin(first)
                _, preview = await call(plugin, "POST", "action", group=group, body={**body, "preview": True})
                confirmed = confirmation(body, preview)
                status, _ = await call(plugin, "POST", "action", group=group,
                                       body={**body, "expected_command": preview["command"]})
                self.assertEqual(status, 400, "F1 仅凭命令文本不能执行")

                plugin._config_generation = 1
                _, stale = await call(plugin, "POST", "action", group=group, body=confirmed)
                self.assertFalse(stale["ok"], "F1 配置换代后旧确认必须失效")
                self.assertEqual(first.calls, [], "F1 旧确认不可向旧目标发送")
                _, preview = await call(plugin, "POST", "action", group=group, body={**body, "preview": True})

                plugin.target = second
                await plugin.reset_rcon()
                _, stale = await call(plugin, "POST", "action", group=group, body=confirmation(body, preview))
                self.assertFalse(stale["ok"], "F1 旧确认不可向新目标发送")
                self.assertIn("重新预览", stale["error"], "F1 目标变化须给出重新预览的提示")
                self.assertEqual((first.calls, second.calls), ([], []), "F1 旧确认不得触达任一目标")

                _, fresh = await call(plugin, "POST", "action", group=group, body={**body, "preview": True})
                _, result = await call(plugin, "POST", "action", group=group, body=confirmation(body, fresh))
                self.assertTrue(result["ok"])
                self.assertEqual((first.calls, second.calls), ([], expected))

    async def test_setting_change_during_connection_prevents_socket_write(self):
        link = AsyncRcon()
        plugin = TargetPlugin(link)
        body = {"action": "difficulty", "value": "hard"}
        _, preview = await call(plugin, "POST", "action", group="world", body={**body, "preview": True})
        connecting = asyncio.Event()
        resume = asyncio.Event()
        writer = Mock()
        writer.drain = AsyncMock()

        async def connect():
            connecting.set()
            await resume.wait()
            link._writer = writer
            link._reader = Mock()
            link._connected = True

        with patch.object(link, "connect", side_effect=connect), patch.object(
            link, "_read_packet", side_effect=asyncio.TimeoutError,
        ):
            task = asyncio.create_task(call(plugin, "POST", "action", group="world", body=confirmation(body, preview)))
            try:
                await asyncio.wait_for(connecting.wait(), 2)
                plugin._config_generation = 1
            finally:
                resume.set()
                _, result = await asyncio.wait_for(task, 3)
                await link.close()
        self.assertFalse(writer.write.called, "F1 认证后目标已变更时必须在写 socket 前拒绝")
        self.assertFalse(result["ok"])
        self.assertIn("本次操作未发送", result["note"])

    async def test_rule_group_deadline_releases_world_lock_and_marks_unread_rules(self):
        first_query, finish_first = asyncio.Event(), asyncio.Event()
        calls = []

        class SlowWorld(WorldPlugin):
            async def sample(self, command):
                calls.append(command)
                if command == "gamerule keepInventory":
                    first_query.set()
                    await finish_first.wait()
                    return "keepInventory = false"
                if command == "gamerule mobGriefing":
                    await asyncio.Future()
                return {"time query daytime": "The time is 1000",
                        "gamerule doDaylightCycle": "doDaylightCycle = true"}[command]

        plugin = SlowWorld(remote=True)
        with patch.object(world_admin, "_GAME_RULE_READ_TIMEOUT", 0.6):
            batch = asyncio.create_task(world_admin.game_rules(plugin, admin=True))
            snap = None
            try:
                await asyncio.wait_for(first_query.wait(), 2)
                snap = asyncio.create_task(world_admin.snapshot(plugin, admin=True))
                await asyncio.sleep(0)
                finish_first.set()
                status = await asyncio.wait_for(snap, 2)
                self.assertEqual(status["daytime"]["value"], 1000)
                self.assertLess(calls.index("time query daytime"), calls.index("gamerule mobGriefing")
                                if "gamerule mobGriefing" in calls else len(calls),
                                "F2 规则批次必须让状态读取在两项之间先执行")
                payload = await asyncio.wait_for(batch, 2)
            except asyncio.TimeoutError:
                raise AssertionError("F2 规则组必须在总预算内结束") from None
            finally:
                pending = [task for task in (batch, snap) if task is not None and not task.done()]
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        rows = {row["key"]: row for row in payload["rules"]}
        self.assertIs(rows["keepInventory"]["value"], False)
        self.assertEqual(rows["mobGriefing"]["state"], "unreachable")
        self.assertEqual(rows["doMobSpawning"]["state"], "unreachable")
        self.assertEqual(rows["playersSleepingPercentage"]["state"], "unsupported")
        self.assertNotIn("gamerule doMobSpawning", calls, "F2 超时后其余规则不得继续占用 RCON")

    async def test_cancelled_rcon_login_closes_the_socket(self):
        client = AsyncRcon()
        writer = Mock()
        writer.drain = AsyncMock()
        reading_login = asyncio.Event()

        async def read_login():
            reading_login.set()
            await asyncio.Future()

        with patch("asyncio.open_connection", return_value=(Mock(), writer)), patch.object(
            client, "_read_packet", side_effect=read_login,
        ):
            login = asyncio.create_task(client.connect())
            await asyncio.wait_for(reading_login.wait(), 2)
            login.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await login
        self.assertIsNone(client._writer, "F2 批次取消认证后不能遗留半开连接")
        writer.close.assert_called_once()

    async def test_management_roster_reads_full_names_and_keeps_idle_read_only(self):
        list_reply = "There are 1/20 players online: Alex"
        plugin = DisplayPlugin(
            {"list": "There are 1/20 players online: Ale"},
            {"list": list_reply, "banlist players": NO_BANS, "banlist ips": NO_BANS,
             "whitelist list": "There are no whitelisted players"},
        )
        _, payload = await call(plugin, "GET", "bans")
        self.assertEqual(payload["online"]["players"], ["Alex"], "F4 管理名单必须读取完整名字")
        self.assertIs(payload["online"]["boundary_confirmed"], True)
        self.assertNotIn(("sample", "list"), plugin.events)
        idle = FakePlugin({"list": list_reply})
        idle.last_boundary_confirmed = False
        result = await player_admin.get_online(idle, management=True)
        self.assertEqual((result["state"], result["players"]), ("ok", ["Alex"]))
        self.assertIs(result["boundary_confirmed"], False)
        self.assertNotIn("ip_details", result)

    async def test_monitor_and_chat_report_idle_reply_boundary(self):
        class IdleRead(FakeRcon):
            last_boundary_confirmed = False

            async def sample(self, command):
                if command == "list":
                    return "There are 1/20 players online:"
                return await self.command(command)

        plugin = TpsPlugin(FORGE)
        rcon = IdleRead({"list": "There are 1/20 players online: Alex",
                         "time query daytime": "The time is 1000", **FORGE})
        card = await server_card.sample_with(rcon, plugin)
        fields = {row["key"]: row for row in card["fields"]}
        self.assertEqual(fields["tps"]["value"], "20.0/7.0 ms")
        for key in ("online", "tps"):
            self.assertIs(fields[key].get("boundary_confirmed"), False, "F5 idle 读数须保留未确认边界")
            self.assertIn("响应边界未确认", fields[key]["note"])
        text = "\n".join(await McControlPlugin._query_tps_mspt(plugin, rcon))
        self.assertIn("响应边界未确认", text, "F5 聊天查询也须保留未确认边界")

        class PartialSupplement(FakeRcon):
            async def command(self, command):
                self.last_boundary_confirmed = command != "mspt"
                return await super().command(command)

        result = await server_card.probe_tps(TpsPlugin(PAPER), PartialSupplement(PAPER))
        self.assertEqual((result.tps_source, result.mspt_source), ("tps", "mspt"))
        self.assertIs(result.boundary_confirmed, False, "F5 MSPT 补跳的未确认边界不能被 TPS 覆盖")

    async def test_old_web_routes_are_gated_and_new_registration_works(self):
        old = FakePlugin()
        api = web_api.McControlWebApi(old)
        api.register()
        old_handler = old.routes["POST", f"{web_api.PAGE_PREFIX}/ui/theme/save"]
        pref = self.root / "theme.json"
        with patch.object(web_api.McControlWebApi, "_ui_pref_path", return_value=pref), patch.object(
            web_api.McControlWebApi, "_legacy_ui_pref_path", return_value=None,
        ):
            status, _ = await call(old, "POST", "theme/save", group="ui", body={"theme": "dark"})
            self.assertEqual(status, 200)
            old._terminated = True
            status, _ = await call(old, "POST", "theme/save", group="ui", body={"theme": "light"})
            self.assertEqual(status, 503, "F6 停用后保留的旧路由必须拒绝请求")
            self.assertEqual(json.loads(pref.read_bytes()), {"theme": "dark"})
            new = FakePlugin()
            new.routes = old.routes
            web_api.McControlWebApi(new).register()
            status, _ = await call(new, "POST", "theme/save", group="ui", body={"theme": "light"})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(pref.read_bytes()), {"theme": "light"})
            self.assertEqual((await old_handler()).status_code, 503)

    async def test_default_mode_preview_includes_active_player_scope(self):
        plugin = WorldPlugin()
        _, mode = await call(plugin, "POST", "action", group="world",
                             body={"action": "default_mode", "value": "creative", "preview": True})
        self.assertIn("force-gamemode=true", mode.get("warning", ""), "F7 默认游戏模式预览须提示作用范围")
        self.assertIn("在线玩家", mode["warning"])
        _, difficulty = await call(plugin, "POST", "action", group="world",
                                   body={"action": "difficulty", "value": "hard", "preview": True})
        self.assertNotIn("warning", difficulty)
        self.assertEqual(plugin.events, [
            ("guard", "defaultgamemode creative", "web_world_admin"),
            ("guard", "difficulty hard", "web_world_admin"),
        ], "F7 两项预览都应校验版本限制，且不向服务端发命令")


class PackageChecks(unittest.TestCase):
    def check_archive(self, *, remove=(), extra=None):
        fixed = ["__init__.py", "main.py", "_conf_schema.json", "metadata.yaml", "requirements.txt",
                 "pages/mc_control/index.html", "docs/configure.md", "docs/faq.md", "docs/usage.md", "docs/gallery.md"]
        archive_paths = [ROOT / rel for rel in fixed]
        archive_paths.extend((ROOT / "core").glob("*.py"))
        archive_paths.extend((ROOT / "data").glob("legacy*/*.json"))
        payload = {path.relative_to(ROOT).as_posix(): path.read_bytes() for path in archive_paths}
        payload["docs/images/mock.png"] = b"publication archive fixture"
        for path in remove:
            del payload[path]
        payload.update(extra or {})
        blob = io.BytesIO()
        with tarfile.open(fileobj=blob, mode="w") as archive:
            for name, content in payload.items():
                member = tarfile.TarInfo(name)
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
        output = io.StringIO()
        with redirect_stdout(output), patch("run_release_verify.subprocess.run", return_value=SimpleNamespace(
            returncode=0, stdout=blob.getvalue(),
        )):
            problems = check_export_ignore(strict=True)
        return problems, output.getvalue()

    def test_release_archive_checks_real_runtime_dependencies_and_assets(self):
        self.assertEqual(self.check_archive()[0], [])
        for path in ("requirements.txt", "pages/mc_control/index.html", "core/world_admin.py"):
            with self.subTest(path=path):
                problems, output = self.check_archive(remove=(path,))
                self.assertTrue(problems, "F8 缺运行依赖的包必须判红")
                self.assertIn(path, output)

    def test_archive_rejects_nested_internal_documents(self):
        path = "docs/_internal/subdir/audit-sample.md"
        problems, output = self.check_archive(extra={path: b"synthetic audit sample"})
        self.assertTrue(problems, "F8 发布包内的内部目录必须判红")
        self.assertIn(path, output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
