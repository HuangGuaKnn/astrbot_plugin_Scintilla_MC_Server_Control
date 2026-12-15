"""v0.26.0 玩家管理契约。使用假 RCON 和真实 Web API 请求上下文。"""
from __future__ import annotations

import asyncio
import ast
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import jwt
from starlette.requests import Request

from _paths import PLUGIN_DIR, add_sys_paths, require_app

add_sys_paths()
require_app()

from astrbot.api.web import PluginRequest, bind_request_context
from astrbot_plugin_Scintilla_MC_Server_Control.core import player_admin
from astrbot_plugin_Scintilla_MC_Server_Control.core.version_caps import resolve_version_info
from astrbot_plugin_Scintilla_MC_Server_Control.core.web_api import McControlWebApi, PAGE_PREFIX

ADMIN = "dashboard-owner"
OTHER = "other-user"
SECRET = "player-admin-test-secret-at-least-32-bytes"
ONLINE = "There are 2 of a max of 20 players online: Steve, Alex"
EMPTY = "There are 0 of a max of 20 players online:"
BANNED = "There are 1 ban(s):Steve was banned by Rcon: matrix-v0260"
NO_BANS = "There are no bans"
WL_ADD = "There are 1 whitelisted player(s): Steve"
WL_EMPTY = "There are no whitelisted players"
UNKNOWN = 'Unknown command. Type "/help" for help.'
LIVE_PLAYER_BANS = (
    ("There are 1 bans:1 was banned by Recon: Banned by an operator.", ["1"]),
    ("There are 2 bans:1 was banned by Recon: Banned by an operator."
     "2 was banned by Recon: Banned by an operator.", ["1", "2"]),
    ("There are 3 bans:33a was banned by Recon: Banned by an operator."
     "1 was banned by Recon: Banned by an operator.2 was banned by Recon: Banned by an operator.", ["33a", "1", "2"]),
)
LIVE_IP_BANS = (
    ("There are 1 bans:203.0.113.211 was banned by Recon: Banned by an operator.", ["203.0.113.211"]),
    ("There are 2 bans:203.0.113.211 was banned by Recon: Banned by an operator."
     "198.51.100.212 was banned by Recon: Banned by an operator.", ["203.0.113.211", "198.51.100.212"]),
    ("There are 3 bans:192.0.2.213 was banned by Recon: Banned by an operator."
     "203.0.113.211 was banned by Recon: Banned by an operator."
     "198.51.100.212 was banned by Recon: Banned by an operator.", ["192.0.2.213", "203.0.113.211", "198.51.100.212"]),
)


class FakePlugin:
    def __init__(self, replies=None, *, server_dir="", connect_error=None):
        self.events = []
        self.replies = replies or {}
        self.server_dir = server_dir
        self.connect_error = connect_error
        self.block = set()
        self.last_boundary_confirmed = True
        self.routes = {}
        self.context = SimpleNamespace(
            get_config=lambda: {
                "dashboard": {"username": ADMIN, "jwt_secret": SECRET},
            },
            register_web_api=self.register,
        )

    def register(self, path, handler, methods, _description):
        for method in methods:
            self.routes[method, path] = handler

    def _cfg(self, key, default=None):
        return {"server_dir": self.server_dir, "remote_rcon_mode": not self.server_dir}.get(
            key, default,
        )

    def _resolve_version_info(self):
        return resolve_version_info("1.20.6")

    async def _get_rcon(self):
        if self.connect_error:
            raise self.connect_error
        return self

    def _guard_command_for_version(self, command, *, source):
        self.events.append(("guard", command, source))
        return "矩阵守卫拒绝该命令" if command in self.block else ""

    async def command(self, command):
        self.events.append(("send", command))
        reply = self.replies[command]
        if isinstance(reply, Exception):
            raise reply
        return reply


async def call(plugin, method, endpoint, *, body=None, username=ADMIN, query="",
               v1=False, token_type=None, cookie=False, group="player"):
    route = f"{PAGE_PREFIX}/{group}/{endpoint}"
    if (method, route) not in plugin.routes:
        McControlWebApi(plugin).register()
    prefix = "/api/v1/plugins/extensions/" if v1 else "/api/plug/"
    headers = [(b"content-type", b"application/json")]
    if v1 and username:
        claims = {"username": username, "exp": datetime.now(timezone.utc) + timedelta(minutes=1)}
        if token_type is not None:
            claims["token_type"] = token_type
        token = jwt.encode(claims, SECRET, algorithm="HS256")
        if cookie:
            from astrbot.dashboard.services.auth_service import DASHBOARD_JWT_COOKIE_NAME

            headers.append((b"cookie", f"{DASHBOARD_JWT_COOKIE_NAME}={token}".encode("ascii")))
        else:
            headers.append((b"authorization", f"Bearer {token}".encode("ascii")))

    async def receive():
        return {"type": "http.request", "body": json.dumps(body).encode("utf-8")}

    host_req = Request(
        {"type": "http", "method": method, "path": prefix + route,
         "headers": headers, "query_string": query.encode("ascii")},
        receive,
    )
    with bind_request_context(PluginRequest(host_req, username=username)):
        response = await plugin.routes[method, route]()
    return response.status_code, json.loads(response.body)


class PlayerAdminCheck(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name)
        self.audit = self.path / "player_audit.jsonl"
        patcher = patch.object(player_admin, "_audit_path", return_value=self.audit)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assertGuarded(self, plugin, *commands):
        expected = []
        for command in commands:
            expected.extend((("guard", command, "web_player_admin"), ("send", command)))
        self.assertEqual(plugin.events, expected, "每次发送都必须紧跟同命令的版本守卫")

    async def test_p01_online_states(self):
        cases = (
            ("ok", ONLINE, None, ["Steve", "Alex"], ""),
            ("empty", EMPTY, None, [], ""),
            ("unrecognized", "Players online (2): Steve, Alex", None, [],
             "Players online (2): Steve, Alex"),
            ("unreachable", "", ConnectionError("RCON disconnected"), [], ""),
        )
        for state, reply, failure, players, raw in cases:
            with self.subTest(state=state):
                plugin = FakePlugin({"list": reply}, connect_error=failure)
                result = await player_admin.get_online(plugin)
                self.assertEqual(result["state"], state, f"P1 名单状态 {state}")
                self.assertEqual(result["players"], players, f"P1 {state} 名单")
                self.assertEqual(result.get("raw", ""), raw or reply, f"P1 {state} 原文")
                if failure:
                    self.assertIn("RCON disconnected", result["note"])
                    self.assertEqual(plugin.events, [("guard", "list", "web_player_admin")])
                else:
                    self.assertGuarded(plugin, "list")

        # 共享解析器还支持单有人数的中文回包。缺失名单时不允许推断目标已经下线。
        plugin = FakePlugin({"list": "有 2 个玩家在线，最多 20"})
        result = await player_admin.get_online(plugin)
        self.assertEqual(result["state"], "unrecognized", "P1 有人数但缺名单")

    def test_p02_reason_depends_on_generation(self):
        for version in ("1.7.10", "1.12.2", "1.13.2", "1.21.11"):
            with self.subTest(version=version):
                caps = resolve_version_info(version)
                # 矩阵旧 Forge 使用无原因的 MVP 形态。不存在的玩家两种写法均被拒，
                # 所以不能据此断定旧版踢出语法本身拒收原因。新版封禁原因已进回读和 JSON。
                suffix = "" if version in {"1.7.10", "1.12.2"} else " matrix-v0260"
                for action in ("kick", "ban"):
                    self.assertEqual(
                        player_admin.build_command(action, "Steve", "matrix-v0260", caps),
                        f"{action} Steve{suffix}",
                        f"P2 {version} {action} 原因世代分叉",
                    )
                self.assertEqual(player_admin.build_command("unban", "Steve", "", caps),
                                 "pardon Steve")

    def test_p15_login_ip_index_is_read_only_and_case_insensitive(self):
        """v0.29.0：进服行的 IP 旁路索引。

        这条索引**不产生事件**（`_JOIN_PATTERN` / `_parse_line` 一行没改），
        只是顺带记下「玩家 → 最近出口 IP」，供界面上的「封禁这个 IP」使用。
        查不到时返回空串 —— 界面据此显示「IP 未知」，绝不猜一个地址。
        """
        from astrbot_plugin_Scintilla_MC_Server_Control.core import log_watcher as LW

        watcher = LW.LogWatcher.__new__(LW.LogWatcher)      # 只测索引，不启动线程
        watcher._recent_ips = {}
        watcher._note_login_ip(
            "[16:30:01] [Server thread/INFO]: Steve[/192.0.2.9:52031] "
            "logged in with entity id 42 at (0.5, 64.0, -12.5)")
        self.assertEqual(watcher.recent_ip("Steve"), "192.0.2.9", "P15 进服行必须写入 IP 索引")
        self.assertEqual(watcher.recent_ip("steve"), "192.0.2.9", "键应大小写不敏感")
        self.assertEqual(watcher.recent_ip("Alex"), "", "没有记录的玩家必须返回空串")
        # 不带 IP 的进服行（离线服 / 老格式）不该覆盖已有记录，也不该抛错
        watcher._note_login_ip("[16:31:02] [Server thread/INFO]: Steve joined the game")
        self.assertEqual(watcher.recent_ip("Steve"), "192.0.2.9")
        # IPv6 也要能捞（方括号里带冒号）
        watcher._note_login_ip(
            "[16:32:00] [Server thread/INFO]: Alex[/2001:db8::42:52031] "
            "logged in with entity id 7 at (1.0, 64.0, 2.0)")
        self.assertEqual(watcher.recent_ip("alex"), "2001:db8::42")

    async def test_p15_online_carries_ips_without_guessing(self):
        """在线名单附带 IP；索引里没有的人留空，界面显示「IP 未知」。"""
        plugin = FakePlugin({"list": "There are 2 of a max of 20 players online: Steve, Alex"})

        class _Watcher:
            def recent_ip(self, name):
                return {"steve": "192.0.2.9"}.get(str(name).casefold(), "")

        plugin._watcher = _Watcher()
        result = await player_admin.get_online(plugin)
        self.assertEqual(result["ips"], {"Steve": "192.0.2.9", "Alex": ""})
        # 没有 watcher（未启用日志监听）时不该多出 ips 字段，也不该炸
        bare = FakePlugin({"list": "There are 1 of a max of 20 players online: Steve"})
        result2 = await player_admin.get_online(bare)
        self.assertNotIn("ips", result2)

    async def test_p17_first_poll_backfills_two_ips_without_replaying_events(self):
        """P17 从真实 start → _poll 路径回扫；UTF-8 / GBK 均只填索引。"""
        from astrbot_plugin_Scintilla_MC_Server_Control.core import log_watcher as LW

        for encoding in ("utf-8", "gbk"):
            with self.subTest(encoding=encoding), tempfile.TemporaryDirectory() as td:
                log = Path(td) / "logs" / "latest.log"
                log.parent.mkdir()
                history = (
                    "[16:30:00] [Server thread/INFO]: 服务器日志：已有玩家在线\n"
                    "[16:30:01] [Server thread/INFO]: Steve[/192.0.2.9:52031] "
                    "logged in with entity id 42 at (0, 64, 0)\n"
                    "[16:30:02] [Server thread/INFO]: Steve joined the game\n"
                    "[16:30:03] [Server thread/INFO]: <Steve> 历史聊天不能重播\n"
                    "[16:30:04] [Server thread/INFO]: Alex[/2001:db8::42:52031] "
                    "logged in with entity id 7 at (0, 64, 0)\n"
                ).encode(encoding)
                log.write_bytes(history)
                on_event = AsyncMock()
                watcher = LW.LogWatcher(td, on_event)
                self.assertEqual(watcher.recent_ips(), {}, "P17 构造后即可安全读取空索引")
                try:
                    with patch.object(watcher, "_loop", new=AsyncMock()):
                        await watcher.start()
                    with (patch.object(watcher, "_parse_line_multi",
                                       side_effect=AssertionError("P17 不得解析历史事件")),
                          patch.object(watcher, "_decode_chunk", wraps=watcher._decode_chunk) as decode):
                        await watcher._poll(watcher._task_gen)
                        self.assertEqual(watcher.recent_ips(), {
                            "steve": "192.0.2.9", "alex": "2001:db8::42",
                        }, "P17 首轮必须回填两个玩家的正确地址")
                        self.assertEqual(watcher._pos, len(history), "P17 事件游标仍在文件尾")
                        self.assertEqual(watcher._enc, encoding, "P17 沿用现有 UTF-8 / GBK 解码")
                        decode.assert_called_once_with(history)
                        on_event.assert_not_awaited()
                        await watcher._poll(watcher._task_gen)
                        decode.assert_called_once_with(history)
                        on_event.assert_not_called()
                    # 普通新增日志不会把回扫的索引清空；新登录仍能更新单个玩家。
                    with log.open("ab") as out:
                        out.write("[16:31:00] [Server thread/INFO]: <Steve> 新聊天\n".encode(encoding))
                    await watcher._poll(watcher._task_gen)
                    on_event.assert_awaited_once_with("chat", "Steve", "新聊天")
                    self.assertEqual(watcher.recent_ip("Steve"), "192.0.2.9",
                                     "P17 跨轮询保留历史 IP，不能每批清空")
                    with log.open("ab") as out:
                        out.write(("[16:32:00] [Server thread/INFO]: Steve[/192.0.2.10:52032] "
                                   "logged in with entity id 43 at (0, 64, 0)\n").encode(encoding))
                    await watcher._poll(watcher._task_gen)
                    self.assertEqual(watcher.recent_ips(), {
                        "steve": "192.0.2.10", "alex": "2001:db8::42",
                    }, "P17 新登录只更新对应玩家，其他地址保留")
                finally:
                    await watcher.stop()

    async def test_p17_backfill_is_bounded_and_discards_partial_lines(self):
        from astrbot_plugin_Scintilla_MC_Server_Control.core import log_watcher as LW

        def login(name, address):
            return (f"[16:30:01] [Server thread/INFO]: {name}[/{address}:52031] "
                    "logged in with entity id 42 at (0, 64, 0)").encode("ascii")

        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "logs" / "latest.log"
            log.parent.mkdir()
            history = (login("Old", "192.0.2.1") + b"\n"
                       + b"x" * (256 * 1024) + login("Fragment", "192.0.2.2") + b"\n"
                       + login("Steve", "192.0.2.9") + b"\n"
                       + login("Alex", "192.0.2.10") + b"\n"
                       + login("Unfinished", "192.0.2.3"))
            log.write_bytes(history)
            on_event = AsyncMock()
            watcher = LW.LogWatcher(td, on_event)
            try:
                with patch.object(watcher, "_loop", new=AsyncMock()):
                    await watcher.start()
                with patch.object(watcher, "_read_at", wraps=watcher._read_at) as read:
                    await watcher._poll(watcher._task_gen)
                self.assertEqual(watcher.recent_ips(), {
                    "steve": "192.0.2.9", "alex": "192.0.2.10",
                }, "P17 不读取窗口外旧行，也不采信首尾残行")
                read.assert_called_once_with(len(history) - 256 * 1024, 256 * 1024)
                on_event.assert_not_called()
            finally:
                await watcher.stop()

    async def test_p17_unknown_position_waits_for_readable_log_then_backfills_once(self):
        from astrbot_plugin_Scintilla_MC_Server_Control.core import log_watcher as LW

        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "logs" / "latest.log"
            log.parent.mkdir()
            on_event = AsyncMock()
            watcher = LW.LogWatcher(td, on_event)
            try:
                with (patch.object(watcher, "_loop", new=AsyncMock()),
                      patch.object(watcher, "_prime_state", return_value=None)):
                    await watcher.start()
                await watcher._poll(watcher._task_gen)
                self.assertEqual(watcher._pos, -1)
                self.assertEqual(watcher.recent_ips(), {})
                log.write_text(
                    "[16:30:01] [Server thread/INFO]: Steve[/192.0.2.9:52031] "
                    "logged in with entity id 42 at (0, 64, 0)\n"
                    "[16:30:02] [Server thread/INFO]: Steve joined the game\n",
                    encoding="utf-8",
                )
                # 读失败不得把「待回填」永久消费；下轮文件恢复可读再补。
                with patch.object(watcher, "_read_at", side_effect=PermissionError("busy")):
                    await watcher._poll(watcher._task_gen)
                self.assertEqual(watcher._pos, -1)
                self.assertEqual(watcher.recent_ips(), {})
                await watcher._poll(watcher._task_gen)
                self.assertEqual(watcher.recent_ip("Steve"), "192.0.2.9")
                self.assertEqual(watcher._pos, log.stat().st_size)
                self.assertFalse(watcher._ip_backfill_pending)
                on_event.assert_not_called()
            finally:
                await watcher.stop()

    async def test_p17_stale_backfill_cannot_write_new_generation_index(self):
        from astrbot_plugin_Scintilla_MC_Server_Control.core import log_watcher as LW

        watcher = LW.LogWatcher(str(self.path), AsyncMock())
        history = (b"[16:30:01] [Server thread/INFO]: Steve[/192.0.2.9:52031] "
                   b"logged in with entity id 42 at (0, 64, 0)\n")
        watcher._task_gen = 1

        async def changed_generation(*args, **kwargs):
            watcher._task_gen = 2
            return history

        with patch.object(watcher, "_io_wait", new=changed_generation):
            self.assertFalse(await watcher._backfill_recent_ips(len(history), 1))
        self.assertEqual(watcher.recent_ips(), {}, "P17 旧代迟到结果不能写新代索引")
        self.assertTrue(watcher._ip_backfill_pending)
        watcher.on_event.assert_not_called()

    def test_p14_ip_ban_actions(self):
        """v0.29.0：IP 封禁 —— 命令按世代带原因、地址严格校验、回读查 IP 名单。

        `ban-ip` 在 1.13+ 才有 `[原因]` 参数（与 kick/ban 同一条分界线）；
        地址必须是单个 IPv4/IPv6（原版不支持 CIDR 网段，写 /24 会静默失败）。
        """
        for version, suffix in (("1.7.10", ""), ("1.13.2", " scanner")):
            with self.subTest(version=version):
                caps = resolve_version_info(version)
                self.assertEqual(
                    player_admin.build_command("ban_ip", "192.0.2.9", "scanner", caps),
                    f"ban-ip 192.0.2.9{suffix}",
                    f"P14 {version} ban-ip 原因世代分叉",
                )
                self.assertEqual(player_admin.build_command("unban_ip", "192.0.2.9", "", caps),
                                 "pardon-ip 192.0.2.9")
        # IPv6 规范化：用户写法与服务端写法未必一致（`::1` vs `0:0:0:0:0:0:0:1`）
        self.assertEqual(
            player_admin.build_command("ban_ip", "2001:0db8:0:0:0:0:0:1", "",
                                       resolve_version_info("1.13.2")),
            "ban-ip 2001:db8::1",
        )
        # 原版 ban-ip 只接受单个地址：CIDR 段与非法串一律拒绝，别发出去静默失败
        for bad in ("192.0.2.0/24", "300.1.1.1", "not-an-ip", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    player_admin.build_command("ban_ip", bad, "", resolve_version_info("1.13.2"))
        # 回读必须查 IP 名单 —— 查 `banlist players` 会永远报「未确认」
        self.assertEqual(player_admin._READBACK_COMMAND["ban_ip"], "banlist ips")
        self.assertEqual(player_admin._READBACK_COMMAND["unban_ip"], "banlist ips")

    async def test_p21_invalid_ip_bans_remain_visible_without_unban_action(self):
        """P21 真实文件读取：合法 IP、CIDR、非法文本全部保留，写入口仅给合法地址。"""
        records = [{"ip": value, "reason": "fixture"} for value in (
            "192.0.2.9", "192.0.2.0/24", "not-an-ip",
        )]
        (self.path / "banned-ips.json").write_text(json.dumps(records), encoding="utf-8")
        plugin = FakePlugin({"banlist players": NO_BANS, "banlist ips": NO_BANS},
                            server_dir=str(self.path))
        result = await player_admin.get_bans(plugin)
        self.assertEqual([item["name"] for item in result["items"]],
                         [record["ip"] for record in records], "P21 坏记录不得从名单消失")
        self.assertEqual([item["removable"] for item in result["items"]],
                         [True, False, False], "P21 只有 normalize_ip 通过的目标可以解封")
        self.assertIs(result["items"][0]["removable"], True)
        for item, record in zip(result["items"][1:], records[1:]):
            self.assertIs(item["removable"], False)
            self.assertIn("格式异常", item["note"], "P21 异常行必须解释无法解封")
            self.assertIn("不能在这里解封", item["note"])
            self.assertEqual(json.loads(item["raw_record"]), record,
                             "P21 必须保留原始记录供管理员排查")
            self.assertIn(item["raw_record"], item["note"])
        self.assertEqual(result["ip_count"], 3)
        self.assertEqual(result["ip_source"], "banned-ips.json")
        self.assertIn("2 条记录格式异常", result["ip_note"])
        self.assertNotIn("已跳过", result["ip_note"])

    async def test_p21_malformed_records_and_duplicates_are_not_dropped(self):
        records = [None, "broken", {"ip": ""}, {"ip": None}, {"source": "plugin"},
                   {"ip": "not-an-ip"}, {"ip": "not-an-ip"}, {"ip": {"bad": []}}]
        (self.path / "banned-ips.json").write_text(json.dumps(records), encoding="utf-8")
        plugin = FakePlugin({"banlist ips": NO_BANS}, server_dir=str(self.path))
        result = {"items": []}
        await player_admin._append_ip_bans(plugin, result)
        self.assertEqual(len(result["items"]), len(records), "P21 原文件每条坏记录均应有行")
        self.assertEqual([json.loads(item["raw_record"]) for item in result["items"]], records)
        for item in result["items"]:
            self.assertIs(item["removable"], False)
            self.assertIn("格式异常", item["note"])
        self.assertIn(f"{len(records)} 条记录格式异常", result["ip_note"])

    async def test_p21_valid_ipv6_and_rcon_fallback_stay_actionable(self):
        records = [{"ip": "2001:0db8:0:0:0:0:0:9", "source": "Server"}]
        path = self.path / "banned-ips.json"
        path.write_text(json.dumps(records), encoding="utf-8")
        reply = "There are 1 bans: 2001:db8::9 was banned by Server: fixture"
        plugin = FakePlugin({"banlist ips": reply}, server_dir=str(self.path))
        for local_file in (True, False):
            with self.subTest(local_file=local_file):
                if not local_file:
                    path.unlink()
                result = {"items": []}
                await player_admin._append_ip_bans(plugin, result)
                self.assertEqual(len(result["items"]), 1)
                item = result["items"][0]
                self.assertEqual(item["name"], "2001:db8::9")
                self.assertIs(item["removable"], True)
                self.assertNotIn("note", item)
                self.assertEqual(item["detail_available"], local_file)
                self.assertNotIn("不在文件中", result.get("ip_note", ""))

    async def test_p03_kick_requires_absence_in_complete_list(self):
        cases = (
            (ONLINE, False, "unrecognized"),
            ("There are 1 of a max of 20 players online: Alex", True, "ok"),
            ("There are 1 of a max of 20 players online:", False, "unrecognized"),
        )
        for readback, confirmed, state in cases:
            with self.subTest(readback=readback):
                plugin = FakePlugin({"kick Steve": "Kicked Steve", "list": readback})
                result = await player_admin.run_action(plugin, "kick", "Steve")
                self.assertIs(result["confirmed"], confirmed, "P3 踢出仅在目标从完整名单消失时确认")
                self.assertEqual(result["state"], state)
                self.assertEqual(result["readback"]["raw"], readback)
                # 只有完整名单中玩家仍在线时才允许追加两次只读查询。
                self.assertGuarded(plugin, "kick Steve", *(["list"] * (3 if readback == ONLINE else 1)))

    async def test_kick_delayed_departure(self):
        for before in (1, 2):
            with self.subTest(online_reads=before):
                plugin = FakePlugin({"kick Steve": "Kicked Steve: Kicked by an operator"})
                replies = iter([ONLINE.replace("Steve", "steve")] * before + [EMPTY])
                async def command(cmd):
                    plugin.events.append(("send", cmd))
                    return plugin.replies[cmd] if cmd != "list" else next(replies)
                plugin.command = command
                result = await player_admin.run_action(plugin, "kick", "Steve")
                self.assertTrue(result["confirmed"] and result["ok"], "K1 踢出后延迟离线应确认")
                self.assertEqual(result["readback"]["raw"], EMPTY)
                self.assertGuarded(plugin, "kick Steve", *(["list"] * (before + 1)))
        self.assertEqual(len(self.audit.read_text(encoding="utf-8").splitlines()), 2)

    async def test_kick_readback_stops_on_target_change(self):
        for scenario in ("target", "reconnect", "partial", "unknown_boundary", "unknown_ack", "refused"):
            with self.subTest(scenario=scenario):
                plugin = FakePlugin({"kick Steve": "No player was found" if scenario == "refused" else "Kicked Steve"})
                plugin._connected_at = 1
                current = True
                async def command(cmd):
                    plugin.events.append(("send", cmd))
                    if scenario == "unknown_ack":
                        plugin.last_boundary_confirmed = True if cmd == "list" else None
                        return EMPTY if cmd == "list" else "Kicked Steve"
                    if cmd != "list":
                        return plugin.replies[cmd]
                    if scenario == "reconnect":
                        plugin._connected_at = 2
                        return EMPTY
                    if scenario == "partial":
                        plugin.last_boundary_confirmed = False
                    if scenario == "unknown_boundary":
                        plugin.last_boundary_confirmed = None
                        return EMPTY
                    return ONLINE
                async def change_target(_seconds):
                    nonlocal current
                    current = False
                plugin.command = command
                with patch.object(player_admin.asyncio, "sleep", change_target):
                    result = await player_admin.run_action(
                        plugin, "kick", "Steve", rcon=plugin, target_is_current=lambda: current,
                    )
                self.assertFalse(result["confirmed"], "K2 变更目标或不完整名单不得确认踢出")
                self.assertGuarded(plugin, "kick Steve", "list")

    async def test_p04_ban_and_unban_require_banlist(self):
        cases = (
            ("ban", "ban Steve", "Banned Steve", BANNED, "ok", True),
            ("unban", "pardon Steve", "Unbanned Steve", NO_BANS, "ok", True),
            ("ban", "ban Steve", "Banned Steve", UNKNOWN, "unsupported", False),
            ("unban", "pardon Steve", "Unbanned Steve", "Ban list is loading", "unrecognized", False),
            ("ban", "ban Steve", "Banned Steve", TimeoutError("RCON timeout"), "unreachable", False),
        )
        for action, cmd, reply, readback, state, confirmed in cases:
            with self.subTest(action=action, state=state):
                plugin = FakePlugin({cmd: reply, "banlist players": readback})
                result = await player_admin.run_action(plugin, action, "Steve")
                self.assertIs(result["confirmed"], confirmed, "P4 封禁/解封必须回读 banlist players")
                self.assertEqual(result["state"], state)
                if not confirmed:
                    self.assertIn("未确认", result["note"])
                if isinstance(readback, str):
                    self.assertEqual(result["readback"]["raw"], readback)
                self.assertGuarded(plugin, cmd, "banlist players")

    async def test_glued_readback_confirms_player_ban_and_unban(self):
        reason = "Banned by an operator."
        other_reason = "审核备注：12 was banned by Recon: previous decision"
        # 文件顺序可以与回包不同，原因内也可以含有类似下一条记录的文字。
        entries = [{"name": "2", "source": "Recon", "reason": reason},
                   {"name": "1", "source": "Recon", "reason": other_reason}]
        (self.path / "banned-players.json").write_text(
            json.dumps(entries, ensure_ascii=False), encoding="utf-8",
        )
        glued = f"There are 2 bans:1 was banned by Recon: {other_reason}2 was banned by Recon: {reason}"
        for action, target, command, reply in (
            ("ban", "2", "ban 2", f"Banned 2: {reason}"),
            ("unban", "3", "pardon 3", "Unbanned 3"),
        ):
            with self.subTest(action=action):
                plugin = FakePlugin({command: reply, "banlist players": glued}, server_dir=str(self.path))
                result = await player_admin.run_action(plugin, action, target)
                self.assertTrue(result["confirmed"], "连续封禁或解封后，吻合的本地名单须确认黏连回包")
                self.assertEqual(result["readback"]["raw"], glued)
                self.assertEqual(result["readback"]["players"], ["1", "2"])
                self.assertEqual(result["readback"]["roster_source"], "banned-players.json")
                self.assertGuarded(plugin, command, "banlist players")

    async def test_glued_readback_rejects_unverified_player_bans(self):
        entries = [{"name": "1", "source": "Recon", "reason": "first"},
                   {"name": "2", "source": "Recon", "reason": "second"}]
        glued = "There are 2 bans:1 was banned by Recon: first2 was banned by Recon: second"
        file = self.path / "banned-players.json"
        for label, records, raw, boundary in (
            ("file missing", None, glued, True),
            ("same count, different reason", [entries[0], {**entries[1], "reason": "former"}], glued, True),
            ("same count, different player", [entries[0], {**entries[1], "name": "12"}], glued, True),
            ("different count", entries[:1], glued, True),
            ("extra response text", entries, glued + " extra text", True),
            ("unconfirmed boundary", entries, glued, False),
        ):
            with self.subTest(label=label):
                if records is not None:
                    file.write_text(json.dumps(records), encoding="utf-8")
                plugin = FakePlugin({"ban 2": "Banned 2: second", "banlist players": raw},
                                    server_dir=str(self.path))
                plugin.last_boundary_confirmed = boundary
                result = await player_admin.run_action(plugin, "ban", "2")
                self.assertFalse(result["confirmed"], "本地名单跑偏或回包边界未确认时不得确认")
                self.assertEqual(result["readback"]["players"], [])
                self.assertEqual(result["readback"]["raw"], raw)

    async def test_live_banlist_samples_confirm_only_corroborated_panels(self):
        for kind, field, samples in (("players", "name", LIVE_PLAYER_BANS), ("ips", "ip", LIVE_IP_BANS)):
            filename = f"banned-{kind}.json"
            path = self.path / filename
            for raw, names in samples:
                with self.subTest(kind=kind, count=len(names)):
                    records = [{field: name, "source": "Recon", "reason": "Banned by an operator."}
                               for name in reversed(names)]
                    path.write_text(json.dumps(records), encoding="utf-8")
                    plugin = FakePlugin({"banlist players": NO_BANS, "banlist ips": NO_BANS,
                                         f"banlist {kind}": raw}, server_dir=str(self.path))
                    panel = await player_admin.get_bans(plugin)
                    readback = panel if kind == "players" else panel["ip_readback"]
                    self.assertEqual(readback["state"], "ok", "真机黏连样本与文件一致时面板须确认")
                    self.assertEqual(readback["raw"], raw)
                    items = [item["name"] for item in panel["items"] if (item.get("kind") == "ip") == (kind == "ips")]
                    self.assertEqual(items, names if kind == "players" else list(reversed(names)))
                    if len(names) > 1:
                        self.assertEqual(readback["roster_source"], filename)
                        self.assertEqual(readback["note"], f"回包与本地 {filename} 一致")
                        plugin.last_boundary_confirmed = False
                        uncertain = await player_admin.get_bans(plugin)
                        readback = uncertain if kind == "players" else uncertain["ip_readback"]
                        self.assertEqual(readback["state"], "unrecognized", "未确认边界的面板回包不得用文件确认")
                        plugin.last_boundary_confirmed = True
                        records[-1]["reason"] = "Banned by an operator!"
                        path.write_text(json.dumps(records), encoding="utf-8")
                    else:
                        plugin.replies[f"banlist {kind}"] = raw.replace("There are 1 bans", "There are 2 bans")
                    rejected = await player_admin.get_bans(plugin)
                    readback = rejected if kind == "players" else rejected["ip_readback"]
                    self.assertEqual(readback["state"], "unrecognized", "真机样本与文件不一致时面板须保留失败态")
                    self.assertEqual(readback["raw"], plugin.replies[f"banlist {kind}"])
                    if kind == "ips":
                        self.assertEqual(rejected["ip_source"], filename)
                        self.assertIn("名单来源", rejected["ip_note"])
                        self.assertNotIn("不在文件中", rejected["ip_note"])
                    else:
                        self.assertIn("无法可靠切分", readback["note"])
            path.unlink()

    async def test_live_glued_ip_readback_confirms_ban_and_unban(self):
        for action, verb, count, target in (
            ("ban_ip", "ban-ip", 3, "192.0.2.213"),
            ("unban_ip", "pardon-ip", 2, "192.0.2.213"),
        ):
            with self.subTest(action=action):
                raw, addresses = LIVE_IP_BANS[count - 1]
                entries = [{"ip": ip, "source": "Recon", "reason": "Banned by an operator."} for ip in addresses]
                (self.path / "banned-ips.json").write_text(json.dumps(entries), encoding="utf-8")
                command = f"{verb} {target}"
                reply = f"{'Banned' if action == 'ban_ip' else 'Unbanned'} IP {target}"
                plugin = FakePlugin({"list": EMPTY, command: reply, "banlist ips": raw}, server_dir=str(self.path))
                result = await player_admin.run_action(plugin, action, target)
                self.assertTrue(result["confirmed"], "IP 封禁和解封的黏连回读均须核对本地文件")
                self.assertEqual(result["readback"]["players"], addresses)
                self.assertEqual(result["readback"]["raw"], raw)
                self.assertIn("回包与本地 banned-ips.json 一致", result["note"])

    def test_glued_roster_uses_one_verifier_in_all_three_paths(self):
        tree = ast.parse(Path(player_admin.__file__).read_text(encoding="utf-8"))
        functions = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        definitions = [node.name for node in functions if node.name.startswith("_verify_glued_")]
        self.assertEqual(definitions, ["_verify_glued_roster"])
        callers = {
            node.name for node in functions
            if any(isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
                   and child.func.id == definitions[0] for child in ast.walk(node))
        }
        self.assertEqual(callers, {"_player_bans", "_append_ip_bans", "_verify_ban_readback"},
                         "三处回读必须共用同一个黏连核对函数")

    async def test_p05_whitelist_requires_membership_readback(self):
        cases = (
            ("add", "Added Steve to the whitelist", WL_ADD, True),
            ("add", "Added Steve to the whitelist", WL_EMPTY, False),
            ("remove", "Removed Steve from the whitelist", WL_EMPTY, True),
            ("remove", "Removed Steve from the whitelist", WL_ADD, False),
        )
        for action, reply, readback, confirmed in cases:
            with self.subTest(action=action, confirmed=confirmed):
                cmd = f"whitelist {action} Steve"
                plugin = FakePlugin({cmd: reply, "whitelist list": readback})
                result = await player_admin.run_action(plugin, f"whitelist_{action}", "Steve")
                self.assertIs(result["confirmed"], confirmed, "P5 白名单增删须确认目标成员关系")
                self.assertEqual(result["readback"]["raw"], readback)
                self.assertGuarded(plugin, cmd, "whitelist list")

    async def test_p06_direct_routes_require_dashboard_administrator(self):
        plugin = FakePlugin({
            "kick Steve": "Kicked Steve", "list": EMPTY, "banlist players": NO_BANS,
        })
        body = {"action": "kick", "player": "Steve", "username": ADMIN, "actor": ADMIN}
        for endpoint, method in (("action", "POST"), ("bans", "GET"), ("audit", "GET")):
            for username in (None, OTHER, "api_key:synthetic"):
                with self.subTest(endpoint=endpoint, username=username):
                    code, payload = await call(plugin, method, endpoint, body=body, username=username)
                    self.assertEqual(code, 403, f"P6 {endpoint} 拒绝直接调用者")
                    self.assertIs(payload.get("ok"), False)
        self.assertEqual(plugin.events, [], "P6 权限拒绝不得触发 RCON")
        self.assertFalse(self.audit.exists())
        for cookie in (False, True):
            code, payload = await call(plugin, "GET", "audit", v1=True, cookie=cookie)
            self.assertEqual((code, payload["authorized"]), (200, True))
        code, payload = await call(plugin, "GET", "audit", v1=True, token_type="plugin_page_asset")
        self.assertEqual(code, 403, "P6 资源令牌不得操作玩家管理")
        _, preview = await call(plugin, "POST", "action", body={**body, "preview": True})
        code, payload = await call(plugin, "POST", "action", body={
            **body, "expected_command": preview["command"], "preview_token": preview["preview_token"],
        })
        self.assertEqual((code, payload["ok"]), (200, True))

    async def test_whitelist_snapshot_preserves_complete_empty_and_failed_reads(self):
        cases = (
            ("There are 2 whitelisted player(s): Steve, Alex", True, "ok", ["Steve", "Alex"]),
            (WL_EMPTY, True, "empty", []),
            ("There are 2 whitelisted player(s): Alex", True, "unrecognized", []),
            (WL_ADD, False, "unrecognized", []),
            (UNKNOWN, True, "unsupported", []),
        )
        for raw, boundary, state, players in cases:
            with self.subTest(raw=raw, boundary=boundary):
                plugin = FakePlugin({
                    "banlist players": NO_BANS, "banlist ips": NO_BANS,
                    "list": ONLINE, "whitelist list": raw,
                })
                plugin.last_boundary_confirmed = boundary
                code, payload = await call(plugin, "GET", "bans")
                self.assertEqual((code, payload["authorized"]), (200, True))
                self.assertIn("whitelist", payload, "WL 管理员快照缺少白名单")
                roster = payload["whitelist"]
                self.assertEqual((roster["state"], roster["players"], roster["raw"]),
                                 (state, players, raw))
                if boundary:
                    self.assertEqual(payload["online"]["players"], ["Steve", "Alex"])
                    self.assertEqual(payload["items"], [])
                self.assertGuarded(plugin, "banlist players", "banlist ips", "list", "whitelist list")

    async def test_p07_all_dispatched_writes_are_audited(self):
        raw = "Kicked Steve: " + "长" * 250
        plugin = FakePlugin({"kick Steve": raw, "list": EMPTY})
        await player_admin.run_action(plugin, "kick", "Steve", actor=ADMIN)
        plugin = FakePlugin({"kick Alex": "No player was found", "list": EMPTY})
        await player_admin.run_action(plugin, "kick", "Alex", actor=ADMIN)
        self.assertTrue(self.audit.is_file(), "P7 写操作必须落 JSONL")
        rows = [json.loads(line) for line in self.audit.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 2, "P7 一次写操作严格一行")
        for row, player, confirmed in zip(rows, ("Steve", "Alex"), (True, False), strict=True):
            self.assertEqual(set(row), {
                "ts", "actor", "action", "player", "command", "state", "confirmed", "raw_excerpt",
            })
            self.assertTrue(row["ts"])
            self.assertEqual((row["actor"], row["action"], row["player"], row["command"]),
                             (ADMIN, "kick", player, f"kick {player}"))
            self.assertIs(row["confirmed"], confirmed)
        self.assertEqual(rows[0]["raw_excerpt"], raw[:200], "P7 审计原文截断到 200 字符")
        code, result = await call(plugin, "GET", "audit", query="limit=1")
        self.assertEqual(code, 200)
        self.assertEqual(result["items"], [rows[1]], "P7 审计最近一行")

    async def test_p10_rejected_write_never_succeeds_even_if_target_absent(self):
        for raw in (UNKNOWN, "No player was found", "Unknown command"):
            with self.subTest(raw=raw):
                # 即使回读已经是空服，也不能把命令被拒误报成踢出成功。
                plugin = FakePlugin({"kick Steve": raw, "list": EMPTY})
                params = {"action": "kick", "player": "Steve"}
                _, preview = await call(plugin, "POST", "action", body={**params, "preview": True})
                code, result = await call(plugin, "POST", "action", body={
                    **params, "expected_command": preview["command"], "preview_token": preview["preview_token"],
                })
                self.assertEqual(code, 200)
                self.assertIs(result["ok"], False, "P10 服务端拒绝不可报成功")
                self.assertIs(result["confirmed"], False, "P10 服务端拒绝不可报已确认")
                self.assertNotEqual(result["state"], "ok")
                self.assertEqual(result["raw"], raw)

    async def test_p11_remote_banlist_preserves_runtime_names_and_wire_details(self):
        plugin = FakePlugin({"banlist players": BANNED, "list": EMPTY})
        code, result = await call(plugin, "GET", "bans")
        self.assertEqual(code, 200)
        self.assertEqual(result["state"], "ok")
        self.assertEqual([row["name"] for row in result["items"]], ["Steve"], "P11 名单来自运行时")
        item = result["items"][0]
        self.assertIs(item["detail_available"], True)
        self.assertEqual((item["reason"], item["source"]), ("matrix-v0260", "Rcon"))
        self.assertEqual((item["created"], item["expires"]), ("—", "—"))
        self.assertIn(("send", "banlist players"), plugin.events)
        self.assertIn(("send", "list"), plugin.events)

    async def test_p11_local_missing_file_details_stay_explicit(self):
        plugin = FakePlugin({"banlist players": BANNED, "list": EMPTY}, server_dir=str(self.path))
        code, result = await call(plugin, "GET", "bans")
        self.assertEqual(code, 200)
        item = result["items"][0]
        self.assertIs(item["detail_available"], False)
        for key in ("reason", "created", "expires", "source"):
            self.assertEqual(item[key], "未知", "P11 本地文件无详情时必须明写未知")

    async def test_p11_local_file_enriches_but_cannot_change_membership(self):
        with io.open(self.path / "banned-players.json", "w", encoding="utf-8", newline="\n") as out:
            json.dump([
                {"name": "steve", "created": "2026-11-17 15:23:45 +0800", "expires": "forever",
                 "reason": "file reason", "source": "Console"},
                {"name": "FileOnly", "reason": "stale"},
            ], out)
        plugin = FakePlugin({"banlist players": BANNED, "list": EMPTY}, server_dir=str(self.path))
        code, result = await call(plugin, "GET", "bans")
        self.assertEqual(code, 200)
        self.assertEqual([row["name"] for row in result["items"]], ["Steve"],
                         "P11 文件只补详情，不加入运行时不存在的玩家")
        item = result["items"][0]
        self.assertIs(item["detail_available"], True)
        self.assertEqual((item["reason"], item["source"]), ("file reason", "Console"))
        self.assertEqual(result["mismatch_count"], 1, "P11 明示运行时与文件差异")

    async def test_p12_unban_on_banlist_must_remove_target(self):
        for raw, confirmed in ((BANNED, False), (NO_BANS, True)):
            with self.subTest(confirmed=confirmed):
                plugin = FakePlugin({"pardon Steve": "Unbanned Steve", "banlist players": raw})
                params = {"action": "unban", "player": "Steve"}
                _, preview = await call(plugin, "POST", "action", body={**params, "preview": True})
                code, result = await call(plugin, "POST", "action", body={
                    **params, "expected_command": preview["command"], "preview_token": preview["preview_token"],
                })
                self.assertEqual(code, 200)
                self.assertIs(result["confirmed"], confirmed, "P12 仍在封禁名单不可报已解封")
                self.assertIs(result["ok"], confirmed)
                self.assertGuarded(plugin, "pardon Steve", "banlist players")

    async def test_matrix_multiple_banlist_rows_require_known_boundaries(self):
        examples = (
            ("There are 2 total banned players:steve and alex", "ok", ["steve", "alex"]),
            ("There are 1 ban(s):steve was banned by Rcon: steve was banned by prior vote",
             "ok", ["steve"]),
            ("There are 2 ban(s):\nsteve was banned by Rcon: reason\n"
             "alex was banned by Rcon: second, reason", "ok", ["steve", "alex"]),
            ("There are 2 ban(s):steve was banned by Rcon: reason"
             "alex was banned by Rcon: second, reason", "unrecognized", []),
            # v0.26.0 验收补：**声明数量与实际名字数不符**也必须判认不出。
            # 这类回包真的会出现（被截断、颜色码吃掉一个名字），而它是最容易被
            # 「反正是名字就收下」的实现放过去的那一类 —— 少一条名字就意味着
            # 封禁名单显示不全、解封按钮可能对着错行。
            ("There are 3 total banned players:steve and alex", "unrecognized", []),
            ("There are 2 total banned players:steve", "unrecognized", []),
            ("There are 2 ban(s):\nsteve was banned by Rcon: reason", "unrecognized", []),
        )
        for raw, state, players in examples:
            with self.subTest(state=state, raw=raw):
                plugin = FakePlugin({"banlist players": raw})
                result = await player_admin.get_bans(plugin)
                self.assertEqual(result["state"], state)
                self.assertEqual([item["name"] for item in result["items"]], players)
                self.assertEqual(result["raw"], raw)
                # v0.28.0：get_bans 会顺带读一次 IP 封禁名单（两条读命令，都过守卫）
                self.assertGuarded(plugin, "banlist players", "banlist ips")

    async def test_bans_fall_back_to_file_when_rcon_reply_is_glued(self):
        """v0.26.1（现场）：多条封禁粘连导致回包认不出时，名单改用文件里的记录。

        真机原样（1.13.2，在控制台手动 ban 了 123）：
        `There are 2 bans:demoplayer was banned by Recon: 演示用：看看封禁名单块123 was banned by Server: Banned by an operator.`
        切分点无法确定（理由里可能藏着下一条的玩家名），但 banned-players.json 是确定性数据。
        旧实现让整卡空着，用户只看到一段原文 —— 现在必须列出两条、且逐条可解封，
        同时 state 仍如实保持「回执认不出」，note 里写清名单来源。
        """
        glued = ("There are 2 bans:demoplayer was banned by Recon: 演示用：看看封禁名单块"
                 "123 was banned by Server: Banned by an operator.")
        with io.open(self.path / "banned-players.json", "w", encoding="utf-8", newline="\n") as out:
            json.dump([
                {"name": "demoplayer", "reason": "演示用：看看封禁名单块",
                 "created": "2026-11-17 18:17:26 +0800", "source": "Recon", "expires": "forever"},
                {"name": "123", "reason": "Banned by an operator!",
                 "created": "2026-11-17 18:20:44 +0800", "source": "Server", "expires": "forever"},
            ], out, ensure_ascii=False)
        plugin = FakePlugin({"banlist players": glued}, server_dir=str(self.path))
        result = await player_admin.get_bans(plugin)
        self.assertEqual(result["state"], "unrecognized")           # 不粉饰：回包确实认不出
        self.assertEqual(result["roster_source"], "banned-players.json")
        self.assertIn("无法可靠切分", result["note"])
        self.assertEqual([item["name"] for item in result["items"]], ["demoplayer", "123"])
        self.assertTrue(all(item["removable"] for item in result["items"]))
        self.assertTrue(all(item["detail_available"] for item in result["items"]))
        self.assertEqual(result["items"][1]["reason"], "Banned by an operator!")

    async def test_bans_without_readable_file_still_refuse_to_guess(self):
        """回包认不出、文件也读不到 → 依然不许猜（条目必须空着，只留原文）。"""
        glued = ("There are 2 bans:demoplayer was banned by Recon: reason"
                 "123 was banned by Server: other")
        result = await player_admin.get_bans(FakePlugin({"banlist players": glued}))
        self.assertEqual(result["state"], "unrecognized")
        self.assertEqual(result["items"], [])
        self.assertEqual(result["raw"], glued)
        # v0.25.4（2026-11-26 现场）：异地 RCON 模式读不到本机文件时必须点明原因 ——
        # 只报「回执认不出」会让用户以为插件坏了（主人当时就是这么以为的）。
        self.assertIn("异地 RCON 模式", result["note"], "P22 异地模式认不出必须点明原因")
        self.assertIn("banned-players.json", result["note"])
        self.assertIn("2 条", result["note"], "几条黏连也要说清")
        # 这条提示必须是「警示」色调（前端据此用设置页 server_version_override 那套琥珀色样式），
        # 灰字会被当成普通说明、用户仍会误以为插件坏了（2026-11-26 第二次反馈）。
        self.assertEqual(result.get("note_tone"), "warn", "P23 异地提示必须走警示色调")

    async def test_preview_does_not_send_and_stale_confirmation_is_rejected(self):
        plugin = FakePlugin({"kick Steve test reason": "Kicked Steve", "list": EMPTY})
        params = {"action": "kick", "player": "Steve", "reason": "test reason"}
        status, preview = await call(plugin, "POST", "action", body={**params, "preview": True})
        self.assertEqual((status, preview["command"]), (200, "kick Steve test reason"))
        self.assertEqual(plugin.events, [])
        self.assertFalse(self.audit.exists())
        status, result = await call(plugin, "POST", "action", body={
            **params, "expected_command": "kick Steve",
        })
        self.assertEqual((status, result["ok"]), (400, False))
        self.assertEqual(plugin.events, [])
        self.assertFalse(self.audit.exists())
        status, result = await call(plugin, "POST", "action", body={
            **params, "expected_command": preview["command"], "preview_token": preview["preview_token"],
        })
        self.assertEqual((status, result["confirmed"]), (200, True))
        self.assertGuarded(plugin, "kick Steve test reason", "list")

    async def test_webui_shows_real_ip_while_audit_stays_redacted(self):
        """管理员能看实时回执原文，非操作目标的地址在审计里脱敏。"""
        sentinel = "192.0.2.25"
        address_v6 = "2001:db8::25"
        raw = f"No player was found ({sentinel}, [{address_v6}]:25600)"
        plugin = FakePlugin({"kick Steve": raw, "list": EMPTY})
        result = await player_admin.run_action(plugin, "kick", "Steve")
        self.assertFalse(result["confirmed"])
        # WebUI 拿到的回执里，地址是原样的 —— 管理员要靠它判断封哪个 IP
        self.assertIn(sentinel, result["raw"], "WebUI 回执应显示真实 IPv4")
        self.assertIn(address_v6, result["raw"], "WebUI 回执应显示真实 IPv6")
        # 审计那一份仍然脱敏
        audit = self.audit.read_text(encoding="utf-8")
        self.assertNotIn(sentinel, audit, "审计文件必须继续脱敏")
        self.assertNotIn(address_v6, audit, "审计文件必须继续脱敏")
        self.assertIn("[IP 已隐藏]", audit)

    async def test_ip_audit_records_target_and_all_matching_online_ids(self):
        target = "2001:db8::42"
        alternate = "2001:0db8:0:0:0:0:0:42"
        other_ip = "192.0.2.25"
        reason = f"source {other_ip}"
        command = f"ban-ip {target} {reason}"
        logs = self.path / "logs"
        logs.mkdir()
        (logs / "latest.log").write_text("".join(
            f"[12:00:00] [Server thread/INFO]: {name}[/{ip}:52031] logged in with entity id 1\n"
            for name, ip in (
                ("Steve", f"[{target}]"), ("alt_42", f"[{alternate}]"),
                ("Alex", other_ip), ("Offline", f"[{target}]"),
            )
        ), encoding="utf-8")
        plugin = FakePlugin({
            "list": "There are 4 of a max of 20 players online: Steve, Alt_42, Alex, NoLogin",
            command: f"Banned IP {target}: {reason}",
            "banlist ips": f"There are 1 bans: {target} was banned by Server: test",
        }, server_dir=str(self.path))
        body = {"action": "ban_ip", "player": alternate, "reason": reason}
        code, preview = await call(plugin, "POST", "action", body={**body, "preview": True})
        self.assertEqual((code, preview["command"]), (200, command))
        self.assertEqual(plugin.events, [])
        self.assertFalse(self.audit.exists())

        code, result = await call(plugin, "POST", "action", body={
            **body, "expected_command": command, "preview_token": preview["preview_token"],
        })
        self.assertEqual((code, result["confirmed"]), (200, True))
        self.assertGuarded(plugin, "list", command, "banlist ips")
        disk = self.audit.read_text(encoding="utf-8")
        row, = map(json.loads, disk.splitlines())
        self.assertEqual(row["player"], target, "审计应记录真实目标地址")
        self.assertEqual(row["command"], f"ban-ip {target} source [IP 已隐藏]")
        self.assertEqual(row["ip_matches"], {"state": "partial", "players": ["Steve", "Alt_42"]})
        self.assertNotIn(other_ip, disk, "理由及回执里的其他地址应脱敏")
        self.assertNotIn(target, row["raw_excerpt"], "真实目标已在结构化字段记录")
        self.assertTrue(datetime.fromisoformat(row["ts"]).tzinfo)
        code, audit = await call(plugin, "GET", "audit")
        self.assertEqual((code, audit["items"]), (200, [row]))
        code, audit = await call(plugin, "GET", "audit", username=OTHER)
        self.assertEqual(code, 403)
        self.assertNotIn("items", audit)

    async def test_ip_audit_distinguishes_empty_roster_unavailable_and_timeout(self):
        target = "192.0.2.9"
        command = f"ban-ip {target}"
        for reply, expected, timeout in (
            (EMPTY, "complete", False),
            ("未知的在线名单", "unavailable", False),
            (ONLINE, "unavailable", False),  # 异地模式没有登录日志。
            (ONLINE, "unavailable", True),
        ):
            with self.subTest(reply=reply, timeout=timeout):
                plugin = FakePlugin({
                    "list": reply, command: f"Banned IP {target}: test",
                    "banlist ips": f"There are 1 bans: {target} was banned by Server: test",
                })
                with patch.object(player_admin, "_snapshot_ip_matches",
                                  wraps=player_admin._snapshot_ip_matches,
                                  side_effect=asyncio.TimeoutError if timeout else None):
                    result = await player_admin.run_action(plugin, "ban_ip", target, actor=ADMIN)
                self.assertTrue(result["confirmed"], "关联失败时应继续执行并回读封禁")
                self.assertEqual(player_admin.get_audit(1)[0]["ip_matches"], {"state": expected, "players": []})

    async def test_ip_audit_keeps_legacy_rows_and_records_pardon_target(self):
        old = {
            "ts": "2026-11-22T09:00:00+08:00", "actor": ADMIN, "action": "ban_ip",
            "player": "[IP 已隐藏]", "command": "ban-ip [IP 已隐藏]",
            "state": "ok", "confirmed": True, "raw_excerpt": "Banned IP [IP 已隐藏]",
        }
        self.audit.write_text(json.dumps(old, ensure_ascii=False) + "\n", encoding="utf-8")
        target = "192.0.2.9"
        command = f"pardon-ip {target}"
        plugin = FakePlugin({command: f"Unbanned IP {target}", "banlist ips": "There are no IP bans"})
        result = await player_admin.run_action(plugin, "unban_ip", target)
        self.assertTrue(result["confirmed"])
        self.assertGuarded(plugin, command, "banlist ips")
        latest, legacy = player_admin.get_audit()
        self.assertEqual(legacy, old)
        self.assertEqual((latest["player"], latest["command"]), (target, command))
        self.assertNotIn("ip_matches", latest)

    async def test_write_and_readback_respect_version_guard_denial(self):
        plugin = FakePlugin({"pardon Steve": "Unbanned Steve", "banlist players": NO_BANS})
        plugin.block.add("pardon Steve")
        result = await player_admin.run_action(plugin, "unban", "Steve")
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["state"], "unsupported")
        self.assertEqual(plugin.events, [("guard", "pardon Steve", "web_player_admin")])
        plugin.block = {"banlist players"}
        plugin.events.clear()
        result = await player_admin.run_action(plugin, "unban", "Steve")
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["state"], "unsupported")
        self.assertEqual(plugin.events, [
            ("guard", "pardon Steve", "web_player_admin"), ("send", "pardon Steve"),
            ("guard", "banlist players", "web_player_admin"),
        ])

    def test_p13_ip_ban_file_is_supported_but_only_that_one(self):
        """v0.28.0 反转：从「禁止读 banned-ips.json」改成「必须读，且只认这一个」。

        原因：WebUI 是管理员专属页，`ban-ip` 是服主真实会用的功能；把 IP 封禁名单
        藏起来，等于让人去翻文件或凭肉眼认日志。
        仍然守住的部分：**只读这一个 IP 相关文件**，不许顺手去读 ops.json / 玩家数据等。
        """
        source = (PLUGIN_DIR / "core" / "player_admin.py").read_text(encoding="utf-8")
        lowered = source.casefold()
        # 精确到「真的去读这个文件」，而不是「文档里提过这个名字」——
        # 否则把路径改坏、注释里还留着这个词，断言依然绿（第一版就漏了）。
        self.assertIn('Path(server_dir) / "banned-ips.json"', source,
                      "P13 必须真的读取 IP 封禁名单")
        for forbidden in ("ops.json", "usercache.json", "banned-players-raw"):
            self.assertNotIn(forbidden, lowered, f"P13 不应触碰 {forbidden}")


    async def test_parse_ip_bans_handles_modern_count_prefix(self):
        """1.13.2 实测：`banlist ips` 回执是 `There are 1 bans:<ip> was banned by Recon: ...`。

        前缀末尾那个**冒号**会被 IP 字符类 `[0-9A-Fa-f:.]+` 吞进候选（拿到 ":203.0.113.99"），
        ip_address() 因此报错跳过 → 声明数与实际数对不上 → 整段被判 None →
        **每次 IP 封禁的回读都拿不到名单，界面永远显示「已发出但未确认」**。
        """
        cases = [
            ("There are 1 bans:203.0.113.99 was banned by Recon: Banned by an operator.",
             ["203.0.113.99"], "现代前缀"),
            ("There are 1 total banned IPs:203.0.113.99 was banned by Server: x",
             ["203.0.113.99"], "旧式前缀"),
            ("There are 2 bans:10.0.0.1 was banned by Recon: a\n10.0.0.2 was banned by Recon: b",
             ["10.0.0.1", "10.0.0.2"], "两条"),
            ("There are no bans", [], "空列表"),
        ]
        for text, expected, label in cases:
            with self.subTest(case=label):
                self.assertEqual(player_admin._parse_ip_bans(text), expected,
                                 "IP 封禁回读须解析出地址（含前缀冒号）")
        # 声明 2 条却只给 1 条 → 仍然判 None，不许猜（这条是原有的严格性，别放宽）
        self.assertIsNone(
            player_admin._parse_ip_bans("There are 2 bans:10.0.0.1 was banned by Recon: a"),
            "声明数量与条目数不符时须判认不出")
        self.assertIsNone(
            player_admin._parse_ip_bans("There are 2 bans:10.0.0.1 was banned by Recon: There are no bans"),
            "IP 封禁原因中的空名单字样不得当成空服")
        self.assertIsNone(
            player_admin._parse_ip_bans("There are 2 total banned IPs:203.0.113.99 was banned by Server: x"),
            "旧式 IP 前缀中的条数错误须判认不出")


if __name__ == "__main__":
    unittest.main(verbosity=2)
