"""Release regressions for the SDK floor, player snapshot and bulk operation deadline."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _paths  # noqa: F401 - Configure the console for direct file execution.
from test_v0260_player_admin import ADMIN, PAGE_PREFIX, FakePlugin, call, player_admin
from test_v0490_ban_batch import BanRcon, BatchPlugin, batch, confirmation

from astrbot_plugin_Scintilla_MC_Server_Control import main


class ReleaseSdkChecks(unittest.IsolatedAsyncioTestCase):
    async def test_starts_on_sdk_without_instance_logger(self):
        def legacy_init(star, context):
            star.context = context

        host = FakePlugin()
        with tempfile.TemporaryDirectory() as directory, patch.object(main.Star, "__init__", legacy_init), \
             patch.object(main.StarTools, "get_data_dir", return_value=Path(directory)), \
             patch.object(main, "install_reload_patch", return_value=False):
            plugin = main.McControlPlugin(host.context, {"connection": {"remote_rcon_mode": True}})
            if getattr(plugin, "logger", None) is not main.astrbot_logger:
                raise AssertionError("F8 旧 SDK 缺少实例日志器时必须回退到 AstrBot 日志器")
            await plugin.initialize()
            await plugin.terminate()
        self.assertIn(("GET", f"{PAGE_PREFIX}/player/bans"), host.routes)

    def test_keeps_host_plugin_logger(self):
        plugin_logger = object()

        def current_init(star, context):
            star.context = context
            star.logger = plugin_logger

        with patch.object(main.Star, "__init__", current_init):
            plugin = main.McControlPlugin(FakePlugin().context)
        self.assertIs(plugin.logger, plugin_logger)


class ReleaseBanChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.audit = Path(directory.name) / "player_audit.jsonl"
        patcher = patch.object(player_admin, "_audit_path", return_value=self.audit)
        patcher.start()
        self.addCleanup(patcher.stop)

    def audit_rows(self):
        return [json.loads(line) for line in self.audit.read_text(encoding="utf-8").splitlines()]

    async def test_ban_subsets_use_one_connection_even_with_new_lookup(self):
        first = BanRcon(players=["First"], ips=["192.0.2.1"])
        second = BanRcon(players=["Second"], ips=["192.0.2.2"])
        plugin = BatchPlugin(first)
        with patch.object(plugin, "_get_rcon", side_effect=(first, second)) as lookup:
            view = await player_admin.get_bans(plugin)
        if [row["name"] for row in view["items"]] != ["First", "192.0.2.1"]:
            raise AssertionError("F1 玩家与 IP 名单必须来自同一连接")
        lookup.assert_awaited_once()
        self.assertEqual(first.events, ["banlist players", "banlist ips"])
        self.assertEqual(second.events, [])

    async def test_refresh_invalidation_discards_rows_and_skips_file_read(self):
        for at in ("banlist players", "whitelist list"):
            with self.subTest(change_after=at):
                first = BanRcon(players=["First"], ips=["192.0.2.1"])
                second = BanRcon(players=["Second"], ips=["192.0.2.2"])
                plugin = BatchPlugin(first)
                plugin.server_dir = str(self.audit.parent)
                original = first.command

                async def read_then_switch(command):
                    text = await original(command)
                    if command == at:
                        plugin._rcon = second
                        plugin.config_generation += 1
                    return text

                with patch.object(first, "command", read_then_switch), patch.object(
                    player_admin, "_ban_details", wraps=player_admin._ban_details,
                ) as files:
                    code, view = await call(plugin, "GET", "bans", v1=True)
                self.assertEqual(code, 200)
                self.assertFalse(view["ok"])
                self.assertTrue(view["authorized"])
                self.assertEqual(view["items"], [])
                self.assertNotIn("target_stamp", view)
                self.assertNotIn("online", view)
                self.assertIn("刷新名单", view["note"])
                if at == "banlist players" and files.called:
                    raise AssertionError("F2 读取中换代后不得再取另一份本地详情")
                self.assertEqual(second.events, [])
                _, current = await call(plugin, "GET", "bans", v1=True)
                self.assertTrue(current["ok"])
                self.assertEqual([item["name"] for item in current["items"]], ["Second", "192.0.2.2"])
                self.assertEqual(second.events, ["banlist players", "banlist ips", "list", "whitelist list"])

    async def test_preview_requires_the_stamp_of_the_displayed_roster(self):
        first, second = BanRcon(players=["Same"]), BanRcon(players=["Same"])
        plugin = BatchPlugin(first)
        _, old = await call(plugin, "GET", "bans", v1=True)
        plugin._rcon = second
        plugin.config_generation += 1
        data = {"kind": "players", "names": ["Same"], "preview": True}
        for stamp in (old["target_stamp"], None):
            _, denied = await call(plugin, "POST", "bans/batch", body={**data, "target_stamp": stamp}, v1=True)
            if denied.get("ok") or not denied.get("refresh_required") or second.events:
                raise AssertionError("F3 旧名单不得签发新目标的操作预览")
        _, denied = await call(plugin, "POST", "action", body={
            "action": "unban", "player": "Same", "preview": True, "target_stamp": old["target_stamp"],
        }, v1=True)
        self.assertTrue(denied["refresh_required"])
        self.assertEqual(second.events, [])
        _, fresh = await call(plugin, "GET", "bans", v1=True)
        _, preview = await call(plugin, "POST", "bans/batch", body={
            **data, "target_stamp": fresh["target_stamp"],
        }, v1=True)
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["target_stamp"], fresh["target_stamp"])
        self.assertEqual(second.events, ["banlist players", "banlist ips", "list", "whitelist list", "banlist players"])
        self.assertFalse(self.audit.exists())

    async def run_short_batch(self, plugin, names, preview):
        with patch.multiple(player_admin, _BATCH_BASE_TIMEOUT=0.12, _BATCH_TIMEOUT_PER_TARGET=0.0):
            try:
                _, result = await asyncio.wait_for(
                    batch(plugin, **confirmation("players", names, preview)), timeout=1.2,
                )
            except TimeoutError:
                raise AssertionError("F4 批量解封不得超过执行预算") from None
        return result

    async def test_timeout_on_roster_read_reports_all_unissued_and_unlocks(self):
        names = ["First", "Second", "Third"]
        rcon = BanRcon(players=names)
        plugin = BatchPlugin(rcon)
        _, preview = await batch(plugin, kind="players", names=names)

        async def unavailable(command):
            rcon.events.append(command)
            self.assertEqual(command, "banlist players")
            await asyncio.Event().wait()

        with patch.object(rcon, "command", unavailable):
            result = await self.run_short_batch(plugin, names, preview)
        self.assertTrue(result["budget_exhausted"])
        self.assertEqual([(row["name"], row["state"]) for row in result["results"]],
                         [(name, "not_run") for name in names])
        self.assertEqual(rcon.events, ["banlist players", "banlist players"])
        self.assertFalse(player_admin._player_action_lock(plugin).locked())
        self.assertEqual([(row["player"], row["state"]) for row in self.audit_rows()],
                         [(name, "not_run") for name in names])

    async def test_queue_wait_also_counts_against_the_deadline(self):
        rcon = BanRcon(players=["First"])
        plugin = BatchPlugin(rcon)
        _, preview = await batch(plugin, kind="players", names=["First"])
        async with player_admin._player_action_lock(plugin):
            result = await self.run_short_batch(plugin, ["First"], preview)
        self.assertTrue(result["budget_exhausted"])
        self.assertEqual(result["results"][0]["state"], "not_run")
        self.assertEqual(rcon.events, ["banlist players"])
        self.assertEqual(len(self.audit_rows()), 1)

    async def test_timeout_after_write_preserves_uncertain_receipt_and_never_resends(self):
        names = ["First", "Second"]
        rcon = BanRcon(players=names)
        plugin = BatchPlugin(rcon)
        _, preview = await batch(plugin, kind="players", names=names)
        original = rcon.command

        async def delayed_readback(command):
            if command == "banlist players" and rcon.last_write:
                rcon.events.append(command)
                await asyncio.Event().wait()
            return await original(command)

        with patch.object(rcon, "command", delayed_readback):
            result = await self.run_short_batch(plugin, names, preview)
        first, second = result["results"]
        if first["state"] != "unreachable" or first["confirmed"] or "未确认" not in first["note"]:
            raise AssertionError("F5 发包后超时必须保留未确认状态")
        self.assertEqual(second["state"], "not_run")
        self.assertEqual(rcon.events, ["banlist players", "banlist players", "pardon First", "banlist players"])
        self.assertEqual(rcon.players, ["Second"])
        self.assertEqual([(row["player"], row["state"]) for row in self.audit_rows()],
                         [("First", "unreachable"), ("Second", "not_run")])

    async def test_not_run_audit_keeps_last_verified_ban_metadata(self):
        rcon = BanRcon(players=["First"])
        rcon.host, rcon.port = "matrix.example", 25575
        plugin = BatchPlugin(rcon)
        first = player_admin._action_result("ban", "First", "ban First Rules")
        first.update(state="ok", confirmed=True)
        with self.audit.open("w", encoding="utf-8") as stream:
            player_admin._write_audit(stream, ADMIN, first, rcon=rcon)
        _, preview = await batch(plugin, kind="players", names=["First"])
        async with player_admin._player_action_lock(plugin):
            await self.run_short_batch(plugin, ["First"], preview)
        _, view = await call(plugin, "GET", "bans", v1=True)
        if not view["items"][0].get("recent_operation"):
            raise AssertionError("F6 未执行的解封不能撤销已确认的历史封禁")


if __name__ == "__main__":
    unittest.main(verbosity=2)
