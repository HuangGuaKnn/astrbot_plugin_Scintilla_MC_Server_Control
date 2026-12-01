"""Replay the isolated server matrix through the normal ban-list API."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from _paths import PLUGIN_DIR
from test_v0260_player_admin import ADMIN, EMPTY, FakePlugin, call, player_admin


FIXTURES = json.loads((PLUGIN_DIR / "tests/fixtures/banlist_replies.json").read_text(encoding="utf-8"))
LEGACY = ("1.7.10-forge", "1.12.2-forge")
MODERN_GLUED = ("1.13.2-vanilla", "1.16.5-vanilla-control", "1.20.1-vanilla",
                "1.21.11-vanilla", "1.21.11-paper")
NO_BANS = "There are no bans"
PLAYER = "MatrixAlpha"
IP = "192.0.2.7"
REASON = "Evidence: sample one"
MODERN = FIXTURES["1.20.1-vanilla"]["single"]


class Remote(FakePlugin):
    host = "world.example"
    port = 25575

    def __init__(self, replies=None):
        super().__init__({
            "banlist players": NO_BANS, "banlist ips": NO_BANS, "list": EMPTY,
            "whitelist list": "There are no whitelisted players", **(replies or {}),
        })


class BanDetailsChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.audit = Path(directory.name) / "player_audit.jsonl"
        patcher = patch.object(player_admin, "_audit_path", return_value=self.audit)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_legacy_empty_reports_empty(self):
        for build in LEGACY:
            with self.subTest(build=build):
                replies = FIXTURES[build]["empty"]
                code, page = await call(Remote(replies), "GET", "bans", v1=True)
                self.assertEqual(code, 200)
                ips = page["ip_readback"]
                if (ips["state"], ips["state_label"], ips["players"]) != ("empty", "名单为空", []):
                    raise AssertionError("D1 实包确认的旧版 IP 空名单必须显示名单为空")
                self.assertEqual(ips["raw"], replies["banlist ips"])
                self.assertEqual(page["items"], [])

    async def test_legacy_list_normalizes_all_targets(self):
        for build in LEGACY:
            for state, expected in (("single", [IP]), ("multiple", [IP, "198.51.100.9"])):
                with self.subTest(build=build, state=state):
                    page = await player_admin.get_bans(Remote(FIXTURES[build][state]))
                    ips = page["ip_readback"]
                    if (ips["state"], ips["players"]) != ("ok", expected):
                        raise AssertionError("D2 旧版 IP 名单缺失或截断")
                    self.assertEqual([row["name"] for row in page["items"] if row.get("kind") == "ip"], expected)
        raw = "There are 3 total banned IP addresses:192.0.2.7, 198.51.100.9 and 2001:0db8:0::1"
        self.assertEqual(player_admin._parse_ip_bans(raw), [IP, "198.51.100.9", "2001:db8::1"],
                         "D2 逗号与 and 混用时仍要规范化全部目标")

    async def test_legacy_bad_count_preserves_raw(self):
        for raw in ("There are 2 total banned IP addresses:192.0.2.7",
                    "There are 0 total banned IP addresses:192.0.2.7"):
            page = await player_admin.get_bans(Remote({"banlist ips": raw}))
            view = page["ip_readback"]
            if view["state"] != "unrecognized" or view["players"] or page["items"]:
                raise AssertionError("D3 地址数与声明不符时必须整条认不出")
            self.assertEqual(view["raw"], raw)

    async def test_legacy_invalid_entry_is_never_dropped(self):
        for raw in ("There are 1 total banned IP addresses:192.0.2.7 and not-an-ip",
                    "There are 2 total banned IP addresses:192.0.2.7, not-an-ip",
                    "There are 1 total banned IP addresses:192.0.2.7,",
                    "There are 2 total banned IP addresses:2001:db8::1 and 2001:0db8:0::1"):
            with self.subTest(raw=raw):
                page = await player_admin.get_bans(Remote({"banlist ips": raw}))
                view = page["ip_readback"]
                if view["state"] != "unrecognized" or view["players"] or page["items"]:
                    raise AssertionError("D4 非法或重复地址不得静默过滤后报成功")
                self.assertEqual(view["raw"], raw)

    async def test_matrix_rosters_and_unaltered_raw(self):
        for build, states in FIXTURES.items():
            for stage, replies in states.items():
                with self.subTest(build=build, stage=stage):
                    page = await player_admin.get_bans(FakePlugin(replies))
                    ip_view = page["ip_readback"]
                    self.assertEqual((page["raw"], ip_view["raw"]), (replies["banlist players"], replies["banlist ips"]))
                    self.assertTrue(page["boundary_confirmed"] and ip_view["boundary_confirmed"])
                    if stage == "existing-sample" or (stage == "multiple" and build in MODERN_GLUED):
                        self.assertEqual(page["state"], "unrecognized")
                        self.assertEqual(page["items"], [])
                        if stage == "multiple":
                            self.assertEqual(ip_view["state"], "unrecognized")
                        continue
                    if stage == "empty":
                        self.assertEqual(page["state"], "ok")
                        self.assertEqual(ip_view["state"], "empty" if build in LEGACY else "ok")
                        self.assertEqual(page["items"], [])
                        continue
                    players, ips = [PLAYER], [IP]
                    if stage == "multiple":
                        players.append("MatrixBeta")
                        ips.append("198.51.100.9")
                        self.assertTrue(page["show_raw"] and ip_view["show_raw"])
                        self.assertTrue(all(row["reason"] == row["source"] == "—" for row in page["items"]))
                    self.assertEqual((page["state"], ip_view["state"]), ("ok", "ok"))
                    self.assertEqual([row["name"] for row in page["items"] if row.get("kind") != "ip"], players)
                    self.assertEqual(ip_view["players"], ips)

    async def test_single_details_require_a_complete_matching_reply(self):
        for build in ("1.13.2-vanilla", "1.20.1-vanilla"):
            page = await player_admin.get_bans(Remote(FIXTURES[build]["single"]))
            player, ip = page["items"]
            self.assertEqual((player["reason"], player["source"]), (REASON, "ProbeConsole"))
            self.assertEqual((ip["reason"], ip["source"]), ("IP evidence: one", "ProbeProxy"))
            for row, subset in ((player, "players"), (ip, "ips")):
                self.assertEqual(row["detail_sources"]["reason"], f"服务端 banlist {subset}")
                self.assertEqual(row["detail_sources"]["source"], f"服务端 banlist {subset}")
                self.assertEqual((row["created"], row["expires"]), ("—", "—"))
        remote = Remote(MODERN)
        remote.last_boundary_confirmed = False
        page = await player_admin.get_bans(remote)
        self.assertEqual(page["items"], [])
        self.assertEqual(page["state"], "unrecognized")
        self.assertEqual(page["raw"], MODERN["banlist players"])
        malformed = "There are 1 ban(s):not-an-ip was banned by Server: 192.0.2.7 was banned by somebody"
        page = await player_admin.get_bans(Remote({"banlist ips": malformed}))
        self.assertEqual(page["ip_readback"]["state"], "unrecognized")
        self.assertEqual(page["items"], [])
        self.assertEqual(page["ip_readback"]["raw"], malformed)

    async def test_glued_multiple_only_preserves_raw(self):
        replies = FIXTURES["1.20.1-vanilla"]["multiple"]
        remote = Remote(replies)
        self.record(remote)
        page = await player_admin.get_bans(remote)
        if page["state"] != "unrecognized" or page["items"]:
            raise AssertionError("D5 黏连名单无法核对时只准保留原文")
        self.assertEqual(page["raw"], replies["banlist players"])
        self.assertEqual(page["ip_readback"]["raw"], replies["banlist ips"])
        self.assertEqual((page["batch"]["players"], page["batch"]["ips"]), (False, False))

    def record(self, remote, *, action="ban", player=PLAYER, confirmed=True, reason=REASON):
        prefix = {"ban": "ban", "unban": "pardon", "ban_ip": "ban-ip", "unban_ip": "pardon-ip"}[action]
        command = f"{prefix} {player}"
        if reason and action in ("ban", "ban_ip"):
            command += f" {reason}"
        result = player_admin._action_result(action, player, command)
        result.update(confirmed=confirmed, state="ok" if confirmed else "unreachable")
        with self.audit.open("a", encoding="utf-8", newline="\n") as stream:
            player_admin._write_audit(stream, ADMIN, result, rcon=remote)

    async def test_audit_reports_operation_time_separately(self):
        command = f"ban {PLAYER} {REASON}"
        plugin = Remote({**MODERN, command: f"Banned {PLAYER}: {REASON}"})
        params = {"action": "ban", "player": PLAYER, "reason": REASON}
        _, preview = await call(plugin, "POST", "action", body={**params, "preview": True}, v1=True)
        _, receipt = await call(plugin, "POST", "action", body={
            **params, "expected_command": preview["command"], "preview_token": preview["preview_token"],
        }, v1=True)
        self.assertTrue(receipt["confirmed"])
        audit_row, = (json.loads(line) for line in self.audit.read_text(encoding="utf-8").splitlines())
        self.assertEqual([event for event in plugin.events if event == ("send", command)], [("send", command)])
        _, page = await call(plugin, "GET", "bans", v1=True)
        row = page["items"][0]
        self.assertEqual(row["recent_operation"], {
            "ts": audit_row["ts"], "actor": ADMIN, "reason": REASON, "source": "本插件审计",
        })
        if row["created"] != "—" or row["expires"] != "—":
            raise AssertionError("D6 审计操作时间不得进入服务器封禁或到期字段")
        self.assertNotIn("audit_note", row)
        self.assertNotIn("rcon_scope", json.dumps(page))

    async def test_server_reason_prevails_on_conflict(self):
        remote = Remote({**MODERN, "banlist players": MODERN["banlist players"].replace(REASON, "Changed reason.")})
        self.record(remote)
        row = (await player_admin.get_bans(remote))["items"][0]
        if row["reason"] != "Changed reason." or "以服务端为准" not in row.get("detail_conflict", ""):
            raise AssertionError("D7 冲突应保留服务端理由并提示差异")
        self.assertEqual(row["recent_operation"]["reason"], REASON)
        self.assertEqual(row["source"], "ProbeConsole")
        self.assertEqual(row["recent_operation"]["actor"], ADMIN)

    async def test_audit_is_scoped_and_later_events_revoke_old_history(self):
        remote, other = Remote(MODERN), Remote(MODERN)
        other.port += 1
        self.record(None)
        self.record(other)
        row = (await player_admin.get_bans(remote))["items"][0]
        self.assertNotIn("recent_operation", row)
        self.assertEqual(row["audit_note"], "本插件无可核验的操作记录")
        self.record(remote)
        self.record(remote, action="ban_ip", player=IP, reason="IP evidence: one")
        first, second = (await player_admin.get_bans(remote))["items"]
        self.assertEqual(first["recent_operation"]["reason"], REASON)
        self.assertEqual(second["recent_operation"]["reason"], "IP evidence: one")
        self.record(remote, action="unban")
        self.record(remote, action="unban_ip", player=IP, confirmed=False)
        self.assertTrue(all("recent_operation" not in row for row in (await player_admin.get_bans(remote))["items"]))

    async def test_unverified_plugin_shape_is_only_a_hint(self):
        replies = (
            ("LiteBans", "Target [MatrixAlpha] is banned:\nBanned by: Admin\nReason: review\n"
                         "Banned on: 2026-12-01\nBanned until: 2099-12-01"),
            ("AdvancedBan", "§cAdvancedBan §8» §7Banlist:\n[01.12.2026-00:00]\nMatrixAlpha | 2h | Admin"),
            ("EssentialsX", "Player MatrixAlpha has been offline since 1 day.\n- Banned: review\n- Ban expires: 2h"),
        )
        for name, raw in replies:
            with self.subTest(name=name):
                remote = Remote({"banlist players": raw, "banlist ips": raw})
                page = await player_admin.get_bans(remote)
                self.assertEqual(page["raw"], raw)
                self.assertEqual(page["ip_readback"]["raw"], raw)
                self.assertIn(f"{name} 格式（未核验）", page["note"])
                self.assertIn(f"{name} 格式（未核验）", page["ip_readback"]["note"])
                if page["state"] != "unrecognized" or page["items"] or page["batch"]["players"]:
                    raise AssertionError("D8 未核验第三方只准显示格式提示和原文")
                self.assertEqual([cmd for tag, cmd, *_ in remote.events if tag == "send"],
                                 ["banlist players", "banlist ips"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
