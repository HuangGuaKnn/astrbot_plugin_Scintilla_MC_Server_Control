"""玩家管理浏览器硬门禁。可传判据号单独跑，供变异脚本核对失败位置。"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from base64 import b64decode
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import ui_theme_check as F
from _paths import PLUGIN_DIR, UI_LAUNCH_KWARGS
from _ui_page import API_GLOB, PAGE_URL, VIEWPORT, fulfill, split_url
from playwright.sync_api import TimeoutError, expect, sync_playwright

ONLINE_OK = {"state": "ok", "players": ["Alex"], "online": 1, "max": 20, "boundary_confirmed": True}
BAN = {
    "name": "Steve", "reason": "违反服务器守则", "created": "2026-11-17 00:00:00 +0000",
    "source": "Server", "expires": "forever", "detail_available": True,
    # v0.26.1：解封按钮的启用依据从「整卡 state」改成「这一条能不能解」——
    # 回包粘连时名单来自文件，每一条都是确定的，所以逐条可解。
    "removable": True,
}
IPV4 = "192.0.2.42"
IPV6 = "2001:db8::1234"


class Scenario:
    def __init__(self, page):
        self.page = page
        self.authorized = True
        self.online = dict(ONLINE_OK)
        self.bans = {"state": "ok", "items": [dict(BAN)]}
        self.whitelist = {"state": "empty", "players": []}
        self.posts = []
        self.batch_posts = []
        self.ban_reads = 0
        self.batch_rows = {}
        self.batch_stamps = {}
        self.roster_stamp = "current-target"
        self.exhausted_group = None
        self.ip_searches = []
        self.ip_search_result = {}
        self.audits = []
        self.audit_limits = []
        self.apply_unban = False
        self.reject_write = None
        self.event_detail = "加入游戏"
        self.status_note = "在线人数暂不可用"
        self.status_override = None
        self.color_config = None
        self.color_load_ok = True
        self.color_saves = []
        self.settings_saves = []
        self.workflow_config = None
        self.workflow_logs = []
        self.workflow_reject = False
        self.workflow_hold = False
        self.workflow_held = []
        self.settings_reads = 0
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.route(API_GLOB, self.route)

    def route(self, route_obj):
        endpoint = split_url(route_obj)
        if endpoint == "workflow/status" and self.workflow_config is not None:
            payload = F.workflow_status()
            payload.update(enabled=self.workflow_config["agent_workflow_enabled"],
                           tool_enabled=self.workflow_config["enable_mc_workflow"],
                           tool_setting_enabled=self.workflow_config["enable_mc_workflow"],
                           master_enabled=True, logs=self.workflow_logs)
            fulfill(route_obj, payload)
        elif endpoint == "settings" and self.workflow_config is not None:
            self.settings_reads += 1
            payload = F.settings()
            payload["settings"].update(self.workflow_config)
            fulfill(route_obj, payload)
        elif endpoint == "settings/save" and self.workflow_config is not None:
            body = route_obj.request.post_data_json["settings"]
            self.settings_saves.append(body)
            if self.workflow_hold:
                self.workflow_held.append((route_obj, body))
            else:
                self.finish_workflow_save(route_obj, body)
        elif endpoint == "colors" and self.color_config is not None:
            fulfill(route_obj, self.colors_payload() if self.color_load_ok else {"ok": False, "error": "颜色配置暂不可用"})
        elif endpoint == "settings" and self.color_config is not None:
            payload = F.settings()
            payload["settings"].update(self.color_config)
            fulfill(route_obj, payload)
        elif endpoint == "colors/save" and self.color_config is not None:
            body = route_obj.request.post_data_json
            self.color_saves.append(body)
            self.color_config.update(body)
            fulfill(route_obj, self.colors_payload())
        elif endpoint == "settings/save" and self.color_config is not None:
            body = route_obj.request.post_data_json["settings"]
            self.settings_saves.append(body)
            self.color_config.update(body)
            fulfill(route_obj, {"ok": True, "applied": body, "ignored": []})
        elif endpoint == "server/status":
            if self.status_override is not None:
                return fulfill(route_obj, self.status_override)
            # 伪造一份旧快照。管理按钮必须以来自已授权路由的名单为准。
            fulfill(route_obj, {
                "ok": True,
                "list": {"online": 1, "max": 20, "players": ["StaleUser"]},
                "card": {"overall": "unrecognized", "fields": [{
                    "key": "online", "label": "在线人数", "state": "unrecognized",
                    "note": self.status_note, "raw": self.status_note,
                }]},
            })
        elif endpoint == "events":
            fulfill(route_obj, {
                "ok": True, "events": [{
                    "type": "join", "player": "Alex", "ts": "08:30:15", "detail": self.event_detail,
                }],
            })
        elif endpoint.startswith("player/") and not self.authorized:
            route_obj.fulfill(status=403, content_type="application/json",
                              body=json.dumps({"ok": False, "error": "仅管理员可操作"}))
        elif endpoint == "player/bans":
            self.ban_reads += 1
            fulfill(route_obj, {"ok": True, "authorized": True, "online": self.online,
                                "whitelist": self.whitelist, "target_stamp": self.roster_stamp,
                                "batch": {"limit": 50, "players": True, "ips": True}, **self.bans})
        elif endpoint == "player/bans/batch":
            body = route_obj.request.post_data_json
            self.batch_posts.append(body)
            if body.get("target_stamp") != self.roster_stamp:
                return fulfill(route_obj, {"ok": False, "refresh_required": True, "error": "名单已过期，请刷新"})
            kind, names = body["kind"], body["names"]
            prefix = "pardon-ip" if kind == "ips" else "pardon"
            commands = [f"{prefix} {name}" for name in names]
            token = "preview:" + kind + ":" + ",".join(names)
            if body.get("preview"):
                fulfill(route_obj, {"ok": True, "commands": commands, "preview_token": token, "skipped": [],
                                    "target_stamp": self.batch_stamps.get(kind, self.roster_stamp)})
            else:
                results = [{"name": name, "state": "ok", "confirmed": True, "note": "已回读确认",
                            **self.batch_rows.get(name, {})} for name in names]
                fulfill(route_obj, {"ok": True, "results": results, "budget_exhausted": kind == self.exhausted_group})
        elif endpoint == "player/ip/search":
            self.ip_searches.append(route_obj.request.post_data_json)
            fulfill(route_obj, {"ok": True, "details": self.ip_search_result})
        elif endpoint == "player/audit":
            self.audit_limits.append(parse_qs(urlsplit(route_obj.request.url).query).get("limit"))
            fulfill(route_obj, {"ok": True, "items": self.audits})
        elif endpoint == "player/action":
            body = route_obj.request.post_data_json
            self.posts.append(body)
            if "target_stamp" in body and body["target_stamp"] != self.roster_stamp:
                return fulfill(route_obj, {"ok": False, "refresh_required": True, "error": "名单已过期，请刷新"})
            action, player = body["action"], body["player"]
            prefix = {"unban": "pardon", "ban_ip": "ban-ip",
                      "whitelist_add": "whitelist add", "whitelist_remove": "whitelist remove"}.get(action, action)
            command = f"{prefix} {player}"
            if action in ("ban", "ban_ip") and body.get("reason"):
                command += f" {body['reason']}"
            if body.get("preview"):
                fulfill(route_obj, {"ok": True, "action": action, "player": player, "command": command,
                                    "preview_token": "preview:" + command})
                return
            if self.reject_write:
                fulfill(route_obj, self.reject_write)
                return
            if action in ("whitelist_add", "whitelist_remove"):
                names = [name for name in self.whitelist["players"] if name.lower() != player.lower()]
                if action == "whitelist_add":
                    names.append(player)
                self.whitelist = {"state": "ok" if names else "empty", "players": names}
                raw = f"There are {len(names)} whitelisted player(s): {', '.join(names)}" if names else (
                    "There are no whitelisted players"
                )
                result = {"confirmed": True, "state": "ok", "note": "回读已确认",
                          "readback": {"command": "whitelist list", "state": "ok", "raw": raw}}
            else:
                if self.apply_unban:
                    self.bans = {"state": "empty", "items": []}
                present = any(item["name"] == player for item in self.bans["items"])
                result = {
                    # 即使传输层 ok，仍须读 confirmed，名单还在不能涂绿。
                    "state": "unrecognized" if present else "ok", "confirmed": not present,
                    "note": "已发出但未确认" if present else "回读已确认",
                    "raw": f"Unbanned {player}",
                    "readback": {
                        "command": "banlist players", "state": "ok",
                        "raw": f"There are 1 ban(s): {player}" if present else "There are no bans",
                    },
                }
            result.update(ok=True, action=action, player=player, command=command)
            self.audits = [{
                "ts": "2026-11-17T08:30:15+08:00", "actor": "dashboard-owner", **result,
            }]
            fulfill(route_obj, result)
        else:
            F.route(route_obj)

    def finish_workflow_save(self, route_obj, body):
        if self.workflow_reject:
            fulfill(route_obj, {"ok": False, "error": "模拟保存失败"})
        else:
            self.workflow_config.update(body)
            fulfill(route_obj, {"ok": True, "applied": body, "ignored": [], "config_saved": True})

    def colors_payload(self):
        cfg = self.color_config
        return {"ok": True,
                "colors": {key: cfg[key] for key in ("color_say", "color_title", "color_feedback")},
                "gradient": {"enabled": cfg["gradient_enabled"], "format": cfg["gradient_format"],
                             "stops": {key: cfg[key] for key in (
                                 "gradient_colors_say", "gradient_colors_title", "gradient_colors_feedback")}},
                "plain": {"format": cfg["plain_color_format"]}}

    def open(self):
        self.page.goto(PAGE_URL)
        self.page.locator('button.tab[data-page="server"]').click()
        self.select("players")
        self.page.wait_for_function(
            """() => !document.getElementById("sv_players_refresh").disabled &&
              document.querySelector("#sv_players .ply, #sv_players .player-state")"""
        )

    def select(self, category):
        self.page.locator(f'[data-server-tab="{category}"]').click()

    def refresh(self):
        refresh = self.page.locator("#sv_players_refresh")
        refresh.click()
        expect(refresh).to_be_enabled()

def check_four_states(scenario):
    page = scenario.page
    scenario.open()
    online = page.locator("#sv_players")
    assert "Alex" in online.inner_text() and "StaleUser" not in online.inner_text(), \
        "P1 正常名单须用已守卫的在线结果"
    for state, note, raw, expected in (
        ("empty", "", "", "当前没有玩家在线"),
        ("unrecognized", "格式未知", "list reply in an unfamiliar format", "玩家名单拿不到"),
        ("unreachable", "RCON 连接失败", "", "玩家名单拿不到"),
        ("unsupported", "命令不存在", "Unknown command", "玩家名单拿不到"),
    ):
        scenario.online = {"state": state, "note": note, "raw": raw, "players": []}
        scenario.refresh()
        actual = online.inner_text()
        assert expected in actual and note in actual and raw in actual, f"P1 名单状态和原文缺失：{state}"
        assert "Alex" not in actual and "StaleUser" not in actual, f"P1 名单有过时数据：{state}"
    print("[PASS] P1 名单正常、空服、认不出、连不上和命令不可用分别显示")


def check_permission(scenario):
    scenario.whitelist = {"state": "ok", "players": ["Alex"]}
    scenario.open()
    page = scenario.page
    expect(page.locator("#sv_players button[data-action]")).to_have_count(3)
    expect(page.locator("#sv_whitelist .player-row")).to_have_count(1)
    scenario.authorized = False
    scenario.refresh()
    assert page.locator("#sv_players button[data-action], #sv_whitelist button[data-action], #sv_bans button[data-action]").count() == 0, \
        "P6 非管理员仍有玩家管理按钮"
    expect(page.locator("#sv_whitelist_card")).to_be_hidden()
    expect(page.locator("#sv_ban_card")).to_be_hidden()
    scenario.select("audit")
    expect(page.locator("#sv_audit_card")).to_be_hidden()
    audit_unavailable = page.locator("#sv_audit_unavailable")
    expect(audit_unavailable).to_be_visible()
    expect(audit_unavailable).to_have_text("当前会话无权查看操作记录")
    assert page.locator("#sv_whitelist .player-row, #sv_bans .player-row, #sv_audit .player-row").count() == 0, \
        "P6 降权后管理数据仍留在 DOM"
    print("[PASS] P6 管理员可操作，接口拒绝后移除管理入口和数据")


def check_disabled(scenario):
    scenario.open()
    page = scenario.page
    for state, extra in (
        ("empty", {"players": [], "online": 0}),
        ("unrecognized", {"raw": "unfamiliar list reply"}),
        ("unreachable", {"note": "RCON 连接失败"}),
        ("ok", {"players": ["Alex"], "online": 2}),
    ):
        scenario.online = {"state": state, **extra}
        scenario.refresh()
        buttons = page.locator("#sv_players button[data-action]").all()
        assert len(buttons) == 2 and all(button.is_disabled() for button in buttons), \
            f"P8 名单不可用时在线玩家操作没有全部 disabled：{state}"
    for state in ("unrecognized", "unreachable"):
        scenario.bans = {"state": state, "note": "封禁名单拿不到", "raw": "unfamiliar ban reply", "items": []}
        scenario.refresh()
        assert page.locator('#sv_bans button[data-action="unban"]').is_disabled(), \
            f"P8 封禁名单不可用时解封按钮没有 disabled：{state}"
        assert "unfamiliar ban reply" in page.locator("#sv_bans").inner_text(), \
            f"P8 封禁名单不可用时未显示原文：{state}"
    assert not scenario.posts, "P8 不可用状态不应发执行请求"
    print("[PASS] P8 空服、回包异常、连不上和名单不完整时操作禁用")


def check_unconfirmed_online(scenario):
    scenario.online = {**ONLINE_OK, "players": ["Ale"], "boundary_confirmed": False}
    scenario.whitelist = {"state": "empty", "players": []}
    scenario.open()
    online = scenario.page.locator("#sv_players")
    expect(online.locator(".ply")).to_have_text("Ale")
    assert online.locator("button").count() == 0, "F4 未确认的名字不能用于行内管理"
    expect(online).to_contain_text("名单边界尚未确认")
    scenario.online = dict(ONLINE_OK)
    scenario.refresh()
    expect(online.locator(".ply")).to_have_text("Alex")
    expect(online.locator("button[data-action]")).to_have_count(3)
    print("[PASS] F4 未确认的名单仍显示名字，完整核验后才开放操作")


def check_no_ip(scenario):
    scenario.bans["items"][0]["reason"] = f"违规原因 {IPV4} / {IPV6}"
    scenario.event_detail = f"事件文本 {IPV4} / {IPV6}"
    scenario.status_note = f"异常原文 {IPV4} / {IPV6}"
    scenario.open()
    page = scenario.page
    scenario.select("monitor")
    page.locator("#sv_events .ev").wait_for()
    scenario.select("players")
    assert "违规原因" in page.locator("#sv_bans").inner_text(), "P9 隐私样本未经过封禁卡渲染"
    # v0.28.0 反转：WebUI 是管理员专属页面，**界面必须显示真实地址** ——
    # 服主要靠它判断 ban-ip 封哪个地址；脱敏只保留在审计文件（_redact 那一份）里。
    dom = page.locator("#page_server").evaluate("el => el.outerHTML")
    assert IPV4 in dom, "P9 封禁原因里的真实 IPv4 应显示在界面"
    assert "地址已隐藏" not in dom, "P9 界面不应再出现脱敏占位符"
    print("[PASS] P9 WebUI 回执显示真实地址")


def submit(scenario, button, player, command):
    page = scenario.page
    button.click()
    page.locator("#player_dialog[open]").wait_for()
    page.wait_for_function('command => document.getElementById("player_command").textContent === command',
                           arg=command)
    assert page.locator("#player_target").inner_text() == player, "确认弹窗缺少目标玩家"
    assert scenario.posts[-1].get("preview") is True, "弹窗打开时只能请求预览"
    before = sum(not post.get("preview") for post in scenario.posts)
    page.locator("#player_confirm").click()
    page.locator("#player_dialog").wait_for(state="hidden")
    expect(page.locator("#sv_players_refresh")).to_be_enabled()
    writes = [post for post in scenario.posts if not post.get("preview")]
    assert len(writes) == before + 1 and writes[-1]["expected_command"] == command, \
        "确认后须执行且只执行一次所展示的命令"
    assert writes[-1].get("preview_token") == "preview:" + command, "F1 玩家确认必须带回预览令牌"
    return writes[-1]


def check_rejection(scenario):
    scenario.open()
    page = scenario.page
    result = page.locator("#sv_player_result")
    for raw, state, color in (
        ("Unknown command", "unsupported", "amb"),
        ("No player was found", "unrecognized", "warn"),
    ):
        scenario.reject_write = {"ok": False, "state": state, "confirmed": False, "raw": raw}
        submit(scenario, page.locator('#sv_players button[data-action="kick"]'), "Alex", "kick Alex")
        assert result.locator(".badge.ok").count() == 0 and result.locator(f".badge.{color}").count() == 1, \
            "P10 拒绝回执显示成成功或没有对应色标"
        assert raw in result.inner_text(), "P10 拒绝回执没有显示原文"
    print("[PASS] P10 Unknown command / No player was found 提示均为非绿并带原文")


def check_ban_rendering(scenario):
    scenario.bans["items"] += [
        {"name": "RemoteUser", "reason": "未知", "created": "未知",
         "source": "未知", "expires": "未知", "detail_available": False},
        {**BAN, "name": "Expired", "expires": "2000-01-01 00:00:00 +0000"},
    ]
    scenario.bans.update(detail_note="未知（server_dir 未配置，读不到 banned-players.json）",
                         mismatch_count=2)
    scenario.open()
    page = scenario.page
    card = page.locator("#sv_ban_card")
    assert card.is_visible() and card.locator("h3").inner_text() == "封禁名单", "P11 缺独立封禁名单卡"
    rows = card.locator(".player-row")
    assert rows.count() == 3 and "永久" in rows.nth(0).inner_text(), "P11 永久封禁行没有正确显示"
    assert rows.nth(1).inner_text().count("未知") == 4, "P11 异地模式详情未逐字段标明未知"
    assert "08:00:00" in rows.nth(2).inner_text() and "已过期" in rows.nth(2).inner_text(), \
        "P11 具体到期时间须转换为本地时间并标已过期"
    assert "server_dir 未配置" in card.inner_text(), "P11 缺详情时没有原因说明"
    assert "与文件记录不一致（2 条）" in card.inner_text(), "P11 未显示文件差异条数"
    scenario.bans = {"state": "empty", "items": []}
    scenario.refresh()
    assert "当前没有封禁记录" in card.inner_text(), "P11 合法空名单文案缺失"
    print("[PASS] P11 永久、本地到期和过期显示准确，缺详情及文件差异有说明")


def check_verified_banlist(scenario):
    scenario.bans.update(
        state="ok", note="回包与本地 banned-players.json 一致", roster_source="banned-players.json",
        ip_readback={"state": "ok", "note": "回包与本地 banned-ips.json 一致", "roster_source": "banned-ips.json"},
    )
    scenario.open()
    panel = scenario.page.locator("#sv_bans")
    expect(panel.get_by_text("已确认", exact=True), "G1 玩家和 IP 面板均须显示已确认").to_have_count(2)
    for filename in ("banned-players.json", "banned-ips.json"):
        expect(panel.get_by_text(f"回包与本地 {filename} 一致", exact=True)).to_be_visible()

    marker = '<b data-fixture="ban-readback">原因</b>'
    scenario.bans.update(
        state="unrecognized", state_label="回执认不出", note="名单改用 banned-players.json", raw=marker,
        ip_readback={"state": "unrecognized", "state_label": "回执认不出", "note": "IP 回包无法核对", "raw": marker},
    )
    scenario.refresh()
    expect(panel.get_by_text("回执认不出", exact=True)).to_have_count(2)
    expect(panel.locator(".bc-out").filter(has_text=marker)).to_have_count(2)
    expect(panel.locator("[data-fixture]")).to_have_count(0)
    expect(panel.get_by_text("已确认", exact=True)).to_have_count(0)
    print("[PASS] G1 玩家/IP 面板显示核对依据、失败状态与转义原文")


def check_unban(scenario):
    scenario.open()
    page = scenario.page
    unban = page.locator('#sv_bans button[data-action="unban"][data-player="Steve"]')
    result = page.locator("#sv_ban_result")
    submitted = submit(scenario, unban, "Steve", "pardon Steve")
    assert submitted["action"] == "unban" and submitted["player"] == "Steve", \
        "P12 封禁卡未使用通用解封入口"
    assert result.locator(".badge.ok").count() == 0 and "未确认" in result.inner_text(), \
        "P12 未确认的解封被报为成功"
    assert "There are 1 ban(s): Steve" in result.inner_text() and unban.is_visible(), \
        "P12 回读含目标玩家时须显示原文并保留行"
    scenario.apply_unban = True
    submit(scenario, unban, "Steve", "pardon Steve")
    assert result.locator(".badge.ok").count() == 1 and "已确认" in result.inner_text(), \
        "P12 回读目标消失后应显示已确认"
    assert unban.count() == 0 and "当前没有封禁记录" in page.locator("#sv_bans").inner_text(), \
        "P12 解封确认后没有刷新名单"
    audit = page.locator("#sv_audit")
    expect(audit).to_contain_text("pardon Steve")
    expect(audit.locator(".badge.ok")).to_have_text("已确认")
    assert scenario.audit_limits[-1] == ["20"], "P12 最近操作请求缺少 limit=20"
    scenario.select("audit")
    expect(audit).to_be_visible()
    print("[PASS] P12 封禁卡解封预览、提交、未确认与已确认、审计和回读刷新")


def check_manual_ban(scenario):
    """P14：同一入口按目标类型预览，只有确认后才发出封禁。"""
    scenario.open()
    page = scenario.page
    scenario.select("players")
    target_input = page.get_by_role("textbox", name="要封禁的玩家 ID 或 IP 地址")
    ban_button = page.locator("#sv_ban_ip_btn")
    dialog = page.locator("#player_dialog")
    command = page.locator("#player_command")

    for address in (IPV4, IPV6):
        target_input.fill(address)
        ban_button.click()
        expect(command).to_have_text(f"ban-ip {address}")
        expect(page.locator("#player_target")).to_have_text(address)
        expect(page.locator("#player_reason")).to_be_visible()
        assert scenario.posts[-1] == {"action": "ban_ip", "player": address, "reason": "", "preview": True}
        page.locator("#player_cancel").click()
        expect(dialog).to_be_hidden()
    assert all(post["preview"] for post in scenario.posts), "P14 取消封禁 IP 后不得写入"

    before = len(scenario.posts)
    for invalid in ("", "192.0.2.0/24", "Player Name"):
        target_input.fill(invalid)
        ban_button.click()
        expect(page.locator("#sv_ban_ip_hint")).to_contain_text("请输入有效的玩家 ID 或单个 IPv4 / IPv6 地址")
        expect(dialog).to_be_hidden()
        assert len(scenario.posts) == before, "P14 非法输入不得发送预览或写入请求"

    target_input.fill(" Offline_42 ")
    target_input.press("Enter")
    expect(page.locator("#player_target")).to_have_text("Offline_42")
    expect(command).to_have_text("ban Offline_42")
    page.locator("#player_reason").fill("违反守则")
    expect(command).to_have_text("ban Offline_42 违反守则")
    assert all(post["preview"] for post in scenario.posts), "P14 确认前不得写入玩家封禁"
    page.locator("#player_confirm").click()
    expect(dialog).to_be_hidden()
    writes = [post for post in scenario.posts if not post.get("preview")]
    assert writes == [{
        "action": "ban", "player": "Offline_42", "reason": "违反守则",
        "expected_command": "ban Offline_42 违反守则",
        "preview_token": "preview:ban Offline_42 违反守则",
    }], "P14 只应提交一次针对输入的离线玩家 ID 的封禁"
    print("[PASS] P14 手动封禁支持 IPv4、IPv6 和离线玩家 ID，拒绝非法输入，确认后才写入")


def check_ip_ban_audit(scenario):
    ban = {
        "ts": "2026-11-23T10:05:12+08:00", "actor": "dashboard-owner", "action": "ban_ip",
        "state": "ok", "confirmed": True,
    }
    scenario.audits = [
        {**ban, "command": f"ban-ip {IPV4}", "ip_matches": {"state": "partial", "players": ["Alex", "Alex_Alt"]}},
        {**ban, "command": f"ban-ip {IPV6}", "ip_matches": {"state": "complete", "players": []}},
        {**ban, "command": "ban-ip 192.0.2.9", "ip_matches": {"state": "unavailable", "players": []}},
        {**ban, "command": "ban-ip [IP 已隐藏]"},
    ]
    scenario.open()
    scenario.select("audit")
    rows = scenario.page.locator("#sv_audit .player-row")
    expect(rows).to_have_count(4)
    expect(rows.first).to_contain_text("10:05:12")
    expect(rows.first.locator(".player-audit-command")).to_have_text(f"ban-ip {IPV4}")
    expect(rows.first).to_contain_text("Alex、Alex_Alt · 部分在线玩家的进服 IP 无法核对")
    expect(rows.nth(1)).to_contain_text("未找到匹配的在线玩家")
    expect(rows.nth(2)).to_contain_text("在线名单或进服 IP 无法核对")
    expect(rows.last).to_contain_text("ban-ip [IP 已隐藏]")
    expect(rows.last).to_contain_text("未记录")
    print("[PASS] P25 审计显示封禁时间、真实目标 IP、多个在线玩家 ID 和关联状态")


def check_player_ip(scenario):
    """P15：玩家行显示「最近进服 IP」，封禁操作使用封禁名单区的入口。

    没有记录的玩家必须明写「IP 未知」且**不给按钮** —— 监听开始前就在线、代理服、
    非 ASCII 名都会走到这条路。猜一个地址比不给更糟。
    """
    scenario.online = {**ONLINE_OK, "players": ["Alex", "Steve"], "online": 2,
                       "ips": {"Alex": "192.0.2.9", "Steve": ""}}
    scenario.open()          # 必须先打开页面（main 里各 case 自己负责）
    scenario.select("players")
    page = scenario.page
    page.locator("#sv_players_refresh").click()
    page.wait_for_timeout(600)
    rows = page.locator("#sv_players .player-row")
    assert rows.count() == 2, f"P15 应渲染两行，实际 {rows.count()}"
    assert "192.0.2.9" in rows.first.inner_text(), "P15 有记录的玩家应显示真实 IP"
    assert rows.first.locator('button[data-action="ban_ip"]').count() == 0, \
        "P15 已知 IP 在线行也不应重复提供 IP 封禁入口"
    assert "IP 未知" in rows.nth(1).inner_text(), "P15 无记录必须明写「IP 未知」"
    assert rows.nth(1).locator('button[data-action="ban_ip"]').count() == 0, \
        "P15 无 IP 时不该出现封禁按钮"
    print("[PASS] P15 玩家行显示最近进服 IP（无记录时明写未知，封禁入口独立）")


def check_online_actions(scenario):
    """P16：所有在线行的动作集合准确，解封和 IP 封禁留在封禁名单区。"""
    scenario.online = {**ONLINE_OK, "players": ["Alex", "Steve"], "online": 2,
                       "ips": {"Steve": IPV4}}
    scenario.whitelist = {"state": "ok", "players": ["aLeX"]}
    scenario.open()
    page = scenario.page
    rows = page.locator("#sv_players .player-row")
    assert rows.count() == 2, "P16 前置条件：应有两个在线玩家"
    for row, name, whitelist_action in zip(rows.all(), ("Alex", "Steve"), ("whitelist_remove", "whitelist_add")):
        buttons = row.locator('button[data-action]')
        actions = buttons.evaluate_all("els => els.map(el => el.dataset.action)")
        wanted = {"kick", "ban", whitelist_action}
        assert len(actions) == len(wanted) and set(actions) == wanted, \
            f"P16 在线玩家应恰有踢出、封禁和对应的白名单操作：{name} 实际 {actions}"
        assert all(button.is_enabled() for button in buttons.all()), "P16 有效在线名单操作应可用"
        assert all(button.get_attribute("data-player") == name for button in buttons.all()), \
            "P16 在线行操作必须指向该行玩家"
    assert rows.locator('button[data-action="unban"], button[data-action="unban_ip"]').count() == 0, \
        "P16 在线行不应出现解封操作"
    expect(rows.nth(1).locator(".player-ip")).to_have_text(IPV4)
    expect(page.locator("#sv_ban_ip_btn")).to_be_enabled()
    expect(page.locator('#sv_bans button[data-action="unban"][data-player="Steve"]')).to_be_enabled()
    print("[PASS] P16 在线行按白名单成员关系显示一个操作，解封和 IP 封禁入口独立")


def check_whitelist_management(scenario):
    scenario.open()
    page = scenario.page
    expect(page.locator(".card:has(#sv_players) + #sv_whitelist_card + #sv_ban_card")).to_be_visible()
    online = page.locator("#sv_players")
    host = page.locator("#sv_whitelist")
    target = page.locator("#sv_whitelist_target")
    add = page.locator("#sv_whitelist_add")
    count = page.locator("#sv_whitelist_count")
    result = page.locator("#sv_whitelist_result")
    expect(count).to_have_text("0 人")
    expect(host).to_have_text("白名单暂无玩家")

    target.fill("Alex Steve")
    add.click()
    expect(page.locator("#sv_whitelist_hint")).to_contain_text("请输入有效的玩家 ID")
    assert not scenario.posts, "WL 无效的玩家名不得请求预览"

    target.fill(" Offline_One ")
    submit(scenario, add, "Offline_One", "whitelist add Offline_One")
    expect(host.locator(".player-row")).to_contain_text("Offline_One")
    expect(count).to_have_text("1 人")
    expect(result).to_contain_text("已确认")
    expect(result).to_contain_text("There are 1 whitelisted player(s): Offline_One")
    expect(target).to_have_value("")
    target.fill("offline_one")
    add.click()
    expect(page.locator("#sv_whitelist_hint")).to_have_text("该玩家已在白名单中")
    assert len(scenario.posts) == 2, "WL 已有成员不得再次请求预览"

    submit(scenario, online.locator('[data-action="whitelist_add"]'), "Alex", "whitelist add Alex")
    expect(count).to_have_text("2 人")
    expect(online.locator('[data-action="whitelist_remove"]')).to_be_enabled()
    expect(online.locator('[data-action="whitelist_add"]')).to_have_count(0)
    submit(scenario, host.locator('[data-player="Offline_One"]'), "Offline_One", "whitelist remove Offline_One")
    expect(count).to_have_text("1 人")
    expect(host.locator(".player-row")).to_contain_text("Alex")
    submit(scenario, online.locator('[data-action="whitelist_remove"]'), "Alex", "whitelist remove Alex")
    expect(host).to_have_text("白名单暂无玩家")
    expect(online.locator('[data-action="whitelist_add"]')).to_be_enabled()

    raw = "There are 2 whitelisted player(s): <b>Alex</b>"
    scenario.whitelist = {"state": "unrecognized", "players": [], "raw": raw}
    refresh = page.locator("#sv_whitelist_refresh")
    refresh.click()
    expect(refresh).to_be_enabled()
    assert online.locator('[data-action^="whitelist_"]').count() == 0, "WL 回读失败时不能猜测在线玩家白名单状态"
    expect(online.locator('[data-action="kick"]')).to_be_enabled()
    expect(add).to_be_disabled()
    expect(host).to_contain_text(raw)
    expect(host.locator(".bc-out b")).to_have_count(1)
    print("[PASS] WL 卡片顺序、离线玩家增删、在线按钮切换及回读失败")


def check_remote_ip_search(scenario):
    scenario.online = {**ONLINE_OK, "ip_details": {"Alex": {"state": "remote", "ip": "", "can_ban": False}}}
    scenario.open()
    row = scenario.page.locator("#sv_players .player-row")
    expect(row.get_by_role("button", name="重新搜索 IP"), "J5 异地模式须禁用重新搜索").to_be_disabled()
    expect(row).to_contain_text("异地模式下读不到服务端日志，无法搜索")
    assert not scenario.ip_searches
    print("[PASS] J5 异地原因可见，重新搜索不可操作")


def check_ip_search_details(scenario):
    scenario.online = {**ONLINE_OK, "players": ["Alex", "Steve", "Morgan"], "online": 3,
                       "ip_details": {
                           "Alex": {"state": "found", "ip": "127.0.0.1", "scope": "loopback", "can_ban": True,
                                    "source": "logs/2026-11-20-1.log.gz", "joined_at": "2026-11-20T12:34:56"},
                           "Steve": {"state": "not_found", "ip": "", "scanned": 7},
                           "Morgan": {"state": "unreadable", "ip": ""},
                       }}
    scenario.ip_search_result = {"state": "found", "ip": IPV4, "scope": "", "can_ban": True,
                                 "source": "logs/latest.log", "joined_at": "2026-11-21T14:07:00"}
    scenario.open()
    rows = scenario.page.locator("#sv_players .player-row")
    note = rows.first.inner_text()
    if not all(text in note for text in (
        "回环地址（127.0.0.1）", "最后一跳", "封禁会连带影响所有经它进来的连接",
    )):
        raise AssertionError("J2 回环地址须提示影响范围")
    loopback_ban = rows.first.get_by_role("button", name="将IP填入封禁名单", exact=True)
    expect(loopback_ban).to_be_enabled()
    expect(rows.first).to_contain_text("来自 logs/2026-11-20-1.log.gz · 最后一次进服 2026-11-20 12:34")
    expect(rows.nth(1), "J7 缺记录文案须显示搜索文件数").to_contain_text("最近 7 个日志文件里没有该玩家的进服记录")
    expect(rows.nth(2)).to_contain_text("日志目录不可读（server_dir 配置可能不对）")
    rows.nth(1).get_by_role("button", name="重新搜索 IP").press("Enter")
    expect(rows.nth(1)).to_contain_text(IPV4)
    expect(rows.nth(1)).to_contain_text("来自 logs/latest.log · 最后一次进服 2026-11-21 14:07")
    expect(rows.nth(1).get_by_role("button", name="将IP填入封禁名单", exact=True)).to_be_enabled()
    assert scenario.ip_searches == [{"player": "Steve"}]
    loopback_ban.press("Enter")
    expect(scenario.page.locator("#sv_ban_ip")).to_have_value("127.0.0.1")
    assert scenario.posts == [], "J2 填入地址不得自动发送封禁"
    expect(scenario.page.locator("#player_dialog")).to_be_hidden()
    print("[PASS] J2/J3/J6/J7 回环标注和地址填入、来源和时间、手动回显、缺记录计数及目录错误")


def check_console_notice(scenario):
    """P18：常驻说明明确分类表边界，不让用户把未提示误解为安全。"""
    scenario.open()
    page = scenario.page
    page.locator('button.tab[data-page="console"]').click()
    notice = page.locator("#console_notice")
    expect(notice).to_be_visible()
    text = notice.inner_text()
    assert "分级表只覆盖常见命令" in text, "P18 常驻说明缺少分级表覆盖范围"
    assert "插件命令不在表内，同样会立即执行" in text, "P18 常驻说明缺少插件命令立即执行提醒"
    print("[PASS] P18 终端常驻说明展示常见命令分级边界与插件命令立即执行提醒")


def check_single_color_card(scenario):
    """P20：唯一可视化卡从真实回包形状初始化，三类控件与两种保存共用草稿。"""
    scenario.color_config = {
        "color_say": "#123456", "color_title": "#ABCDEF", "color_feedback": "#778899",
        "gradient_enabled": False, "gradient_format": "compat_section", "plain_color_format": "hex",
        "gradient_colors_say": "#112233,#445566", "gradient_colors_title": "#123123,#456456",
        "gradient_colors_feedback": "#ABC123,#DEF456",
    }
    initial = dict(scenario.color_config)
    scenario.open()
    page = scenario.page
    page.locator('button.tab[data-page="settings"]').click()
    card = page.locator("#page_settings #srv_color_card")
    expect(card).to_be_visible()
    color_cards = page.locator("#page_settings .card").filter(
        has=page.locator("h3").filter(has_text=re.compile(r"^文本颜色")))
    assert color_cards.count() == 1, f"P20 文本颜色卡片应恰为 1，实际 {color_cards.count()}"
    assert page.locator("#jump_text_color").count() == 0, "P20 旧颜色卡跳转入口未删除"
    duplicate_ids = page.evaluate("""() => {
        const ids = [...document.querySelectorAll('[id]')].map(el => el.id);
        return [...new Set(ids.filter((id, index) => ids.indexOf(id) !== index))];
    }""")
    assert not duplicate_ids, f"P20 页面存在重复 id：{duplicate_ids}"
    expect(page.locator("#clr_plain_fmt")).to_have_value("hex")
    expect(page.locator("#clr_grad_fmt")).to_have_value("compat_section")
    expect(page.locator("#clr_grad_en")).not_to_be_checked()
    for index, (short, key) in enumerate((
        ("say", "color_say"), ("title", "color_title"), ("fb", "color_feedback")
    )):
        text = card.locator(f"#clr_{short}_txt")
        picker = card.locator(f"#clr_{short}")
        expect(text, "P20 三个颜色控件须使用接口初值").to_have_value(initial[key])
        expect(picker).to_have_value(initial[key].lower())
        changed = ("#334455", "#556677", "#8899AA")[index]
        text.fill(changed)
        expect(picker, "P20 文本编辑须同步取色器").to_have_value(changed.lower())
        picked = ("#aabbcc", "#bbccdd", "#ccddee")[index]
        picker.evaluate("(el, value) => { el.value = value; el.dispatchEvent(new Event('input', {bubbles:true})); }", picked)
        expect(text).to_have_value(picked.upper())
        # 后两格必须仍是各自的接口初值，不能因修改第一格而串台。
        for other in ("say", "title", "fb")[index + 1:]:
            other_key = "color_feedback" if other == "fb" else f"color_{other}"
            expect(card.locator(f"#clr_{other}_txt")).to_have_value(initial[other_key])
    page.locator("label.sw").filter(has=page.locator("#clr_grad_en")).click()
    expect(page.locator("#clr_grad_en")).to_be_checked()
    for short, key in (("say", "say"), ("title", "title"), ("fb", "feedback")):
        stops = card.locator(f"#stops_{short} input[type=text]")
        assert stops.count() == 2, f"P20 {short} 渐变锚点缺失"
        for field, expected in zip(stops.all(), initial[f"gradient_colors_{key}"].split(",")):
            expect(field).to_have_value(expected)
        stops.first.fill("#FEDCBA")
    page.select_option("#clr_plain_fmt", "named")
    for short, name in (("say", "aqua"), ("title", "red"), ("fb", "blue")):
        selector = card.locator(f"#clr_{short}_sel")
        expect(selector).to_be_visible()
        assert selector.locator("option").count() == 16, f"P20 {short} 应有16种格式化色"
        selector.select_option(name)
        expect(card.locator(f"#clr_{short}_txt")).to_have_value(name)
    page.locator("#cfg_feedback_name").fill("颜色测试署名草稿")
    page.locator("#clr_save").click()
    expect(page.locator("#clr_notice")).to_contain_text("✓")
    assert scenario.color_saves, "P20 保存颜色未发请求"
    saved = scenario.color_saves[-1]
    assert all(saved[key] == value for key, value in {
        "color_say": "aqua", "color_title": "red", "color_feedback": "blue",
        "plain_color_format": "named", "gradient_format": "compat_section", "gradient_enabled": True,
    }.items()), f"P20 保存颜色载荷不符：{saved}"
    assert all(saved[f"gradient_colors_{key}"].startswith("#FEDCBA,")
               for key in ("say", "title", "feedback")), "P20 保存颜色遗漏手改渐变"
    expect(page.locator("#cfg_feedback_name")).to_have_value("颜色测试署名草稿")
    page.select_option("#clr_plain_fmt", "hex")
    page.locator("#clr_say_txt").fill("#010203")
    page.locator("label.sw").filter(has=page.locator("#clr_grad_en")).click()
    expect(page.locator("#clr_grad_en")).not_to_be_checked()
    with page.expect_response("**/settings/save"):
        page.locator("#btn_save_cfg_top").click()
    saved_all = scenario.settings_saves[-1]
    assert saved_all.get("color_say") == "#010203" and saved_all.get("plain_color_format") == "hex" \
        and saved_all.get("gradient_enabled") is False \
        and saved_all.get("feedback_name") == "颜色测试署名草稿", \
        f"P20 保存全部设置未提交唯一可视化草稿：{saved_all}"
    expect(page.locator("#clr_say_txt")).to_have_value("#010203")
    page.locator('button.tab[data-page="server"]').click()
    scenario.select("tools")
    page.locator("#bc_text_color").click()
    expect(card).to_be_visible()
    expect(card).to_have_class(re.compile(r"jump-highlight"))
    # 冷启动读取失败时，保存其他设置不能把未加载的颜色默认值写回服务端。
    scenario.color_load_ok = False
    scenario.open()
    page.locator('button.tab[data-page="settings"]').click()
    with page.expect_response("**/settings/save"):
        page.locator("#btn_save_cfg_top").click()
    saved_unloaded = scenario.settings_saves[-1]
    assert not (set(initial) & set(saved_unloaded)), \
        "P20 颜色加载失败时保存全部设置不得提交颜色默认值"
    assert not scenario.errors, f"P20 页面初始化/交互异常：{scenario.errors}"
    print("[PASS] P20 唯一颜色卡、三个非默认初值、独立双向交互、渐变/色名、两种保存与广播跳转")


def check_invalid_ip_bans(scenario):
    """P21：异常 IP 保留原文并转义显示，只有合法地址可解封。"""
    malicious = '<img src=x onerror="window.ipInjected=true">'
    scenario.bans = {"state": "ok", "items": [
        {**BAN, "kind": "ip", "name": "192.0.2.9", "removable": True},
        *[{**BAN, "kind": "ip", "name": name, "removable": False,
           "note": f"格式异常，不能在这里解封；原记录：{json.dumps({'ip': name}, ensure_ascii=False)}"}
          for name in ("192.0.2.0/24", "not-an-ip", malicious)],
    ]}
    scenario.open()
    rows = scenario.page.locator("#sv_bans .player-row")
    assert rows.count() == 4, "P21 合法与异常 IP 记录都必须可见"
    expect(rows.first.locator('button[data-action="unban_ip"]')).to_be_enabled()
    for row, name in zip(rows.all()[1:], ("192.0.2.0/24", "not-an-ip", malicious)):
        assert name in row.inner_text(), f"P21 异常 IP 原文缺失：{name}"
        assert row.locator("button").count() == 0, "P21 异常 IP 行不得渲染解封按钮"
        note = row.locator(".player-ip-invalid.muted")
        expect(note, "P21 异常 IP 行必须显示灰色说明").to_be_visible()
        assert "格式异常" in note.inner_text() and "原记录" in note.inner_text(), \
            "P21 异常 IP 说明必须包含格式异常与原记录"
    assert rows.locator("img, script").count() == 0, "P21 异常 IP 原文未正确转义"
    assert scenario.page.evaluate("() => window.ipInjected === undefined"), "P21 异常 IP 原文执行了脚本"
    print("[PASS] P21 合法 IP 可解封，异常 IP 保留原文、灰色说明、无按钮并转义显示")


def check_ban_batch(scenario):
    names = ["First", "Second", "Third", IPV4, IPV6, "OtherPage"]
    scenario.bans["items"] = [{**BAN, "name": name, "kind": "ip" if name in (IPV4, IPV6) else "player"}
                              for name in names]
    scenario.batch_rows = {
        "Second": {"state": "ok", "confirmed": False, "note": "仅收到写入回包"},
        "Third": {"state": "unrecognized", "confirmed": False, "state_label": "回执认不出",
                  "note": "请核对回执", "raw_excerpt": "<b> unfamiliar </b>"},
        IPV6: {"state": "skipped", "confirmed": False, "state_label": "已跳过", "note": "已不在名单"},
    }
    scenario.open()
    page = scenario.page
    all_box = page.get_by_role("checkbox", name="全选本页")
    first = page.get_by_role("checkbox", name="选择 First", exact=True)
    start = page.get_by_role("button", name="批量解封", exact=True)
    count = page.locator("#sv_ban_batch_count")
    dialog = page.locator("#sv_ban_batch_dialog")
    confirm = dialog.get_by_role("button", name="确认解封")
    first.check()
    expect(count).to_have_text("已选 1 条")
    assert all_box.evaluate("node => node.indeterminate")
    all_box.click()
    assert count.inner_text() == "已选 5 条", "B1 全选只能选当前页"
    expect(page.locator("#sv_ban_rows input:checked")).to_have_count(5)
    start.click()
    expect(confirm).to_be_enabled()
    expect(dialog).to_contain_text("pardon First")
    expect(dialog).to_contain_text(f"pardon-ip {IPV4}")
    assert ["OtherPage"] not in [post["names"] for post in scenario.batch_posts], "B1 预览不可带上一页之外的名字"
    page.locator("#sv_ban_next").evaluate("button => button.click()")
    confirm.click()
    expect(dialog).to_contain_text("所选记录已变化")
    assert all(post["preview"] for post in scenario.batch_posts), "B1 翻页后必须拒绝旧选择的确认"
    dialog.get_by_role("button", name="取消").click()
    expect(count).to_have_text("已选 0 条")
    expect(start).to_be_disabled()
    expect(page.get_by_role("checkbox", name="选择 OtherPage")).not_to_be_checked()

    page.get_by_role("button", name="上一页").click()
    all_box.click()
    start.click()
    expect(confirm).to_be_enabled()
    previous_reads = scenario.ban_reads
    confirm.click()
    expect(dialog).to_be_hidden()
    expect(count).to_have_text("已选 0 条")
    assert scenario.ban_reads == previous_reads + 1, "B1 批量完成后只刷新一次名单"
    writes = [post for post in scenario.batch_posts if not post["preview"]]
    assert [(post["kind"], post["names"]) for post in writes] == [
        ("players", names[:3]), ("ips", names[3:5]),
    ], "B1 只提交本页并分别处理玩家与 IP"
    for post in writes:
        kind, names_in_kind = post["kind"], post["names"]
        assert post["preview_token"] == "preview:" + kind + ":" + ",".join(names_in_kind)
        assert post["commands"] == [("pardon-ip " if kind == "ips" else "pardon ") + name for name in names_in_kind]

    result = page.locator("#sv_ban_batch_result")
    first_result = result.locator(".ban-batch-receipt").filter(has_text="First")
    second_result = result.locator(".ban-batch-receipt").filter(has_text="Second")
    third_result = result.locator(".ban-batch-receipt").filter(has_text="Third")
    expect(first_result.locator(".badge")).to_have_text("已确认")
    assert second_result.locator(".badge").inner_text() == "未回读", "B7 未回读不许标已确认"
    expect(third_result).to_have_class(re.compile(r"pending"))
    expect(third_result).to_contain_text("<b> unfamiliar </b>")
    assert third_result.locator(".bc-out b").count() == 1
    expect(result.locator(".ban-batch-receipt").filter(has_text=IPV6).locator(".badge")).to_have_text("已跳过")
    print("[PASS] B1、B7 本页选择隔离、混合类型分别确认、逐条回执和一次刷新")


def check_ban_batch_targets_match(scenario):
    scenario.bans["items"].append({**BAN, "name": IPV4, "kind": "ip"})
    scenario.batch_stamps = {"ips": "new-target"}
    scenario.open()
    page = scenario.page
    page.get_by_role("checkbox", name="全选本页").check()
    page.get_by_role("button", name="批量解封", exact=True).click()
    dialog = page.locator("#sv_ban_batch_dialog")
    expect(dialog, "B3 两组预览目标不一致时必须暂停确认").to_contain_text("RCON 目标已变化")
    expect(dialog.get_by_role("button", name="确认解封")).to_be_disabled()
    assert all(post["preview"] for post in scenario.batch_posts)


def check_release_bans(scenario):
    scenario.bans["items"].append({**BAN, "name": IPV4, "kind": "ip"})
    scenario.open()
    page = scenario.page
    all_box = page.get_by_role("checkbox", name="全选本页")
    start = page.get_by_role("button", name="批量解封", exact=True)
    dialog = page.locator("#sv_ban_batch_dialog")
    confirm = dialog.get_by_role("button", name="确认解封")

    scenario.roster_stamp = "changed-target"
    all_box.check()
    start.click()
    expect(dialog).to_contain_text("名单已过期，请刷新")
    expect(confirm).to_be_disabled()
    expect(page.locator("#sv_ban_batch_count")).to_have_text("已选 0 条")
    assert scenario.batch_posts[0]["target_stamp"] == "current-target"
    assert all(post["preview"] for post in scenario.batch_posts)
    dialog.get_by_role("button", name="取消").click()
    expect(all_box).to_be_disabled()

    scenario.refresh()
    scenario.roster_stamp = "next-target"
    page.locator('#sv_ban_rows button[data-action="unban"]').click()
    expect(page.locator("#player_preview_error")).to_have_text("名单已过期，请刷新")
    expect(page.locator("#player_confirm")).to_be_disabled()
    assert scenario.posts[-1]["target_stamp"] == "changed-target"
    page.locator("#player_cancel").click()

    scenario.refresh()
    scenario.exhausted_group = "players"
    scenario.batch_rows["Steve"] = {"state": "not_run", "confirmed": False, "state_label": "未执行",
                                    "note": "已达到批量解封等待上限，本条未发送"}
    all_box.check()
    start.click()
    expect(confirm).to_be_enabled()
    confirm.click()
    expect(dialog).to_be_hidden()
    writes = [post for post in scenario.batch_posts if not post["preview"]]
    assert [post["kind"] for post in writes] == ["players"], "F7 一组超时后不得提交剩余组"
    assert writes[0]["target_stamp"] == "next-target"
    result = page.locator("#sv_ban_batch_result")
    expect(result.locator(".ban-batch-receipt .badge")).to_have_text(["未执行", "未执行"])
    expect(result.locator(".ban-batch-receipt").filter(has_text=IPV4)).to_contain_text("本组未执行")


def check_ban_batch_limit(scenario):
    # 用较大的分页夹具触及客户端 50 条上限，产品分页仍为 5 条。
    html = (PLUGIN_DIR / "pages" / "mc_control" / "index.html").read_text(encoding="utf-8")
    assert "const BAN_PAGE_SIZE = 5;" in html
    scenario.page.route(PAGE_URL, lambda route: route.fulfill(
        content_type="text/html", body=html.replace("const BAN_PAGE_SIZE = 5;", "const BAN_PAGE_SIZE = 55;", 1),
    ))
    scenario.bans["items"] = [{**BAN, "name": f"Batch{i:02d}"} for i in range(51)]
    scenario.open()
    page = scenario.page
    expect(page.locator("#sv_ban_rows input[type=checkbox]")).to_have_count(51)
    page.get_by_role("checkbox", name="全选本页").click()
    assert "请分片，本页最多 50 条" in page.locator("#sv_ban_batch_hint").inner_text(), "B5 本页超限必须在浏览器拦截"
    expect(page.get_by_role("button", name="批量解封", exact=True)).to_be_disabled()
    assert not scenario.batch_posts


def check_ban_batch_availability(scenario):
    scenario.online = {"state": "empty", "players": [], "online": 0}
    scenario.bans["batch"] = {"limit": 50, "players": False, "ips": False}
    scenario.open()
    page = scenario.page
    start = page.get_by_role("button", name="批量解封", exact=True)
    all_box = page.get_by_role("checkbox", name="全选本页")
    expect(start).to_be_disabled()
    assert all_box.is_disabled(), "B8 名单不可读必须暂停批量选择"
    expect(page.locator("#sv_ban_batch_hint")).to_have_text("封禁名单不可读，暂不可批量解封")
    expect(page.get_by_role("checkbox", name="选择 Steve")).to_be_disabled()
    scenario.bans["batch"]["players"] = True
    scenario.refresh()
    all_box.check()
    expect(start).to_be_enabled()
    scenario.authorized = False
    scenario.refresh()
    assert page.locator("#sv_ban_batch_bar button, #sv_ban_card input[type=checkbox]").count() == 0, \
        "B6 只读视图不得渲染批量勾选与按钮"
    assert not scenario.batch_posts


def check_long_ban_list(scenario):
    scenario.online = {**ONLINE_OK, "ips": {"Alex": IPV4}}
    address, malformed = "198.51.100.42", "198.51.100.0/24"
    items = [
        *[{**BAN, "name": f"Player_{n:02d}", "reason": f"违规记录 {n:02d}"} for n in range(28)],
        {**BAN, "kind": "ip", "name": address},
        {**BAN, "kind": "ip", "name": malformed, "removable": False, "note": "格式异常，需查看原记录"},
    ]
    scenario.bans = {"state": "ok", "items": items}
    scenario.open()
    page = scenario.page
    rows = page.locator("#sv_bans .player-row")
    search = page.locator("#sv_ban_search")
    pager = page.locator("#sv_ban_pagination")
    page_number = pager.locator("#sv_ban_page")
    prev_page = pager.get_by_role("button", name="上一页")
    next_page = pager.get_by_role("button", name="下一页")
    expect(rows, "R5 每页最多渲染 5 条").to_have_count(5)
    expect(page.locator("#sv_ban_count")).to_have_text("共 30 条")
    expect(page_number).to_have_text("第 1 / 6 页")
    expect(prev_page).to_be_disabled()
    next_page.press("Enter")
    expect(page_number).to_have_text("第 2 / 6 页")
    expect(rows.first).to_contain_text("Player_05")
    prev_page.click()
    expect(rows.first).to_contain_text("Player_00")
    for _ in range(5):
        next_page.click()
    expect(page_number).to_have_text("第 6 / 6 页")
    expect(next_page).to_be_disabled()
    expect(rows.last).to_contain_text(malformed)

    search.fill("违规记录 2")
    expect(page.locator("#sv_ban_count"), "R5 搜索必须在整份名单上分页").to_have_text("匹配 8 / 30 条")
    expect(page_number).to_have_text("第 1 / 2 页")
    expect(rows.first).to_contain_text("Player_20")
    next_page.click()
    expect(rows).to_have_count(3)
    expect(rows.last).to_contain_text("Player_27")
    search.fill("违规记录 27")
    expect(page.locator("#sv_ban_count")).to_have_text("匹配 1 / 30 条")
    expect(pager).to_be_hidden()
    visible = page.locator("#sv_bans .player-row:visible")
    expect(visible.locator('button[data-action="unban"]')).to_have_attribute("data-player", "Player_27")
    search.fill(malformed)
    expect(visible).to_contain_text("格式异常")
    expect(visible.locator("button")).to_have_count(0)
    search.fill(address)
    expect(visible.locator('button[data-action="unban_ip"]')).to_have_attribute("data-player", address)
    expect(visible.locator("button"), "R5 IP 封禁记录只提供解封操作").to_have_count(1)
    search.fill("匹配不到的记录")
    expect(page.locator("#sv_ban_no_matches")).to_be_visible()
    expect(rows).to_have_count(0)
    expect(pager).to_be_hidden()

    page.locator("#sv_players").get_by_role("button", name="将IP填入封禁名单", exact=True).press("Enter")
    expect(page.locator("#sv_ban_ip")).to_have_value(IPV4)
    expect(page.locator("#sv_ban_ip")).to_be_focused()
    assert scenario.posts == [], "R5 填入地址之前或之后均不得自动发送命令"
    page.locator("#sv_ban_ip").press("Enter")
    expect(page.locator("#player_target")).to_have_text(IPV4)
    expect(page.locator("#player_dialog")).to_be_visible()
    assert scenario.posts[0]["preview"] and scenario.posts[0]["player"] == IPV4
    page.locator("#player_cancel").press("Enter")

    search.fill("")
    expect(page_number).to_have_text("第 1 / 6 页")
    for _ in range(5):
        next_page.click()
    scenario.bans = {"state": "ok", "items": items[:7]}
    scenario.refresh()
    expect(page_number).to_have_text("第 2 / 2 页")
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text("Player_05")
    scenario.bans = {"state": "empty", "items": []}
    scenario.refresh()
    expect(page.locator("#sv_bans")).to_contain_text("当前没有封禁记录")
    expect(page.locator("#sv_ban_no_matches")).to_be_hidden()
    expect(pager).to_be_hidden()
    scenario.bans = {"state": "unreachable", "items": [], "note": "读取失败，请刷新重试"}
    scenario.refresh()
    expect(page.locator("#sv_bans")).to_contain_text("读取失败，请刷新重试")
    print("[PASS] R5 每页 5 条、全表搜索、名单缩短时回退页码、IP 操作、空名单和读失败")


def check_workflow_single_writer(scenario):
    """P23：两个页面共用即时保存，不覆盖其他设置草稿，批量保存不写这两项。"""
    scenario.workflow_config = {"agent_workflow_enabled": True, "enable_mc_workflow": False,
                                "feedback_name": "原有反馈署名"}
    scenario.open()
    page = scenario.page
    page.locator('button.tab[data-page="settings"]').click()
    expect(page.locator("#cfg_feedback_name")).to_have_value("原有反馈署名")
    controls = ("#cfg_wf_enabled", "#cfg_wf_tool", "#sw_wf_enabled", "#sw_wf_tool")
    for selector in controls[:2]:
        expect(page.locator(selector), "P23 设置页两个工作流开关必须可操作").to_be_enabled()
    expect(page.locator("#cfg_wf_save_hint")).to_contain_text("立即保存")
    expect(page.locator("#cfg_wf_enabled")).to_be_checked()
    expect(page.locator("#cfg_wf_tool")).not_to_be_checked()
    jump = page.locator("#cfg_wf_jump")
    expect(jump, "P23 设置页必须提供工作流详情入口").to_be_visible()
    expect(jump).to_contain_text("查看工作流")
    draft = "不能因工作流开关丢失的署名草稿"
    page.locator("#cfg_feedback_name").fill(draft)
    settings_reads = scenario.settings_reads

    def toggle(selector, mirror, key, value):
        control = page.locator(selector)
        expect(control, "P23 开关必须可写").to_be_enabled()
        scenario.workflow_hold = True
        before = len(scenario.settings_saves)
        with page.expect_request("**/settings/save"):
            page.locator("label.sw").filter(has=control).click()
        for other in controls:
            assert page.locator(other).is_disabled(), "P23 保存期间两页开关必须共同禁用"
        assert page.locator(mirror).is_checked() is value, "P23 保存中两页显示必须同步"
        assert len(scenario.workflow_held) == 1, "P23 一次切换只能提交一个保存请求"
        with page.expect_response("**/settings/save"):
            scenario.finish_workflow_save(*scenario.workflow_held.pop())
        scenario.workflow_hold = False
        expect(control).to_be_enabled()
        assert len(scenario.settings_saves) == before + 1, "P23 一次切换只能提交一个保存请求"
        assert scenario.settings_saves[-1] == {key: value}, \
            f"P23 工作流切换必须单独提交对应开关：{scenario.settings_saves[-1]}"
        assert control.is_checked() is value, "P23 工作流开关保存后显示不符"
        assert page.locator(mirror).is_checked() is value, "P23 两页保存状态未同步"
        assert scenario.settings_reads == settings_reads, "P23 工作流保存不得重载整张设置表"
        expect(page.locator("#cfg_feedback_name"), "P23 工作流保存不得覆盖无关草稿").to_have_value(draft)

    toggle("#cfg_wf_enabled", "#sw_wf_enabled", "agent_workflow_enabled", False)
    expect(page.locator("#cfg_notice_top")).to_contain_text("工作流总开关已关闭并保存")
    toggle("#cfg_wf_tool", "#sw_wf_tool", "enable_mc_workflow", True)
    expect(page.locator("#cfg_notice_top")).to_contain_text("mc_workflow 工具已开启并保存")
    jump.click()
    expect(page.locator("#page_workflow"), "P23 跳转必须打开工作流页").to_be_visible()
    expect(page.locator("#wf_refresh")).to_be_enabled()
    expect(page.locator("#sw_wf_enabled")).not_to_be_checked()
    expect(page.locator("#sw_wf_tool")).to_be_checked()
    for enabled in (True, False):
        toggle("#sw_wf_enabled", "#cfg_wf_enabled", "agent_workflow_enabled", enabled)
        toggle("#sw_wf_tool", "#cfg_wf_tool", "enable_mc_workflow", not enabled)
    expect(page.locator("#wf_banner")).to_contain_text("agent_workflow_enabled")
    expect(page.locator("#cfg_wf_tip")).to_contain_text("工作流总开关")
    assert "改动未保存" not in page.locator("#cfg_wf_tip").inner_text(), "P23 即时保存后不得提示批量保存"

    page.reload()
    page.locator('button.tab[data-page="workflow"]').click()
    expect(page.locator("#wf_refresh")).to_be_enabled()
    expect(page.locator("#sw_wf_enabled"), "P23 总开关重载后必须保留保存值").not_to_be_checked()
    expect(page.locator("#sw_wf_tool"), "P23 工具开关重载后必须保留保存值").to_be_checked()
    page.locator('button.tab[data-page="settings"]').click()
    expect(page.locator("#cfg_feedback_name")).to_have_value("原有反馈署名")
    expect(page.locator("#cfg_wf_enabled")).not_to_be_checked()
    expect(page.locator("#cfg_wf_tool")).to_be_checked()
    # 即使直接改写 DOM，批量保存也不得把它当成第二个写入口。
    page.locator("#cfg_wf_enabled").evaluate("el => { el.checked = true; }")
    page.locator("#cfg_wf_tool").evaluate("el => { el.checked = false; }")
    page.locator("#cfg_feedback_name").fill("正常批量设置")
    with page.expect_response("**/settings/save"):
        page.locator("#btn_save_cfg_top").click()
    submitted = scenario.settings_saves[-1]
    assert not ({"agent_workflow_enabled", "enable_mc_workflow"} & set(submitted)), \
        "P23 设置页批量保存不得包含工作流开关"
    assert scenario.workflow_config["agent_workflow_enabled"] is False \
        and scenario.workflow_config["enable_mc_workflow"] is True, "P23 批量保存改写了工作流状态"
    expect(page.locator("#cfg_feedback_name")).to_have_value("正常批量设置")
    expect(page.locator("#cfg_wf_enabled")).not_to_be_checked()
    expect(page.locator("#cfg_wf_tool")).to_be_checked()
    scenario.workflow_reject = True
    with page.expect_response("**/settings/save"):
        page.locator("#cfg_wf_tool + .sl").click()
    expect(page.locator("#cfg_notice_top")).to_contain_text("模拟保存失败")
    for item in ("#cfg_wf_tool", "#sw_wf_tool"):
        assert page.locator(item).is_checked(), "P23 设置页写入被拒时两页必须回滚"
        expect(page.locator(item)).to_be_enabled()
    page.locator("#cfg_wf_jump").click()
    expect(page.locator("#wf_refresh")).to_be_enabled()
    with page.expect_response("**/settings/save"):
        page.locator("label.sw").filter(has=page.locator("#sw_wf_enabled")).click()
    expect(page.locator("#wf_notice")).to_contain_text("模拟保存失败")
    expect(page.locator("#sw_wf_enabled")).not_to_be_checked()
    expect(page.locator("#sw_wf_enabled")).to_be_enabled()
    assert not scenario.errors, f"P23 页面异常：{scenario.errors}"
    print("[PASS] P23 两页开关即时保存、重载保留、草稿不丢、批量不覆写及失败回滚")


def check_workflow_replies(scenario):
    """P23R：保存前发出的两个读取都不得覆盖新值，写盘失败不能显示保存成功。"""
    key = "enable_mc_workflow"
    scenario.workflow_config = {"agent_workflow_enabled": True, key: False}
    page = scenario.page
    page.goto(PAGE_URL)
    page.locator('button.tab[data-page="workflow"]').click()
    expect(page.locator("#wf_refresh")).to_be_enabled()
    held_status, held_settings = [], []
    page.route("**/workflow/status", lambda route: held_status.append(route), times=1)
    page.route("**/settings", lambda route: held_settings.append(route), times=1)
    with page.expect_request("**/workflow/status"):
        page.locator("#wf_refresh").click()
    with page.expect_request("**/settings"):
        page.locator('button.tab[data-page="settings"]').click()
    control = page.locator("#cfg_wf_tool")
    mirror = page.locator("#sw_wf_tool")
    notice = page.locator("#cfg_notice_top")
    with page.expect_response("**/settings/save"):
        page.locator("#cfg_wf_tool + .sl").click()
    expect(control).to_be_enabled()
    assert scenario.settings_saves == [{key: True}]
    with page.expect_response("**/workflow/status"):
        fulfill(held_status.pop(), dict(F.workflow_status(), tool_setting_enabled=False, tool_enabled=False))
    page.wait_for_timeout(320)  # 等过工作流刷新指示的 280ms 最短显示时间
    assert control.is_checked() and mirror.is_checked(), "P23R 迟到的工作流读取不得覆盖单项保存"
    old = F.settings()
    old["settings"].update(agent_workflow_enabled=True, enable_mc_workflow=False, feedback_name="旧设置已返回")
    fulfill(held_settings.pop(), old)
    expect(page.locator("#cfg_feedback_name")).to_have_value("旧设置已返回")
    assert control.is_checked() and mirror.is_checked(), "P23R 迟到的设置读取不得覆盖单项保存"

    def disk_error(route):
        scenario.workflow_config[key] = False
        fulfill(route, {"ok": True, "applied": {key: False}, "config_saved": False, "save_warning": "磁盘已满"})

    page.route("**/settings/save", disk_error, times=1)
    with page.expect_response("**/settings/save"):
        page.locator("#cfg_wf_tool + .sl").click()
    expect(control).to_be_enabled()
    assert "磁盘已满" in notice.inner_text() and "err" in notice.get_attribute("class"), \
        "P23R 落盘失败必须显示错误"
    assert not control.is_checked() and not mirror.is_checked(), "P23R 写盘失败仍要反映内存中的生效值"
    page.route("**/settings/save", lambda route: fulfill(route, {"ok": True, "applied": {}, "ignored": [key]}), times=1)
    with page.expect_response("**/settings/save"):
        page.locator("#cfg_wf_tool + .sl").click()
    expect(control).to_be_enabled()
    assert "未确认" in notice.inner_text() and not control.is_checked() and not mirror.is_checked(), \
        "P23R 未接受的字段必须回滚并提示"
    print("[PASS] P23R 延迟读取、落盘告警和忽略字段")


def check_workflow_history(scenario):
    scenario.workflow_config = {"agent_workflow_enabled": True, "enable_mc_workflow": True}
    scenario.workflow_logs = [
        {"status": "running", "historical": True, "request": "历史任务 · Alex",
         "detail": "复杂任务进入后台流水线", "ts": "2026-11-19 10:00:00"},
        {"status": "running", "request": "当前任务", "ts": "10:00:10"},
    ]
    scenario.open()
    page = scenario.page
    page.locator('button.tab[data-page="workflow"]').click()
    history = page.locator("#wf_logs .wf").filter(has_text="历史任务 · Alex")
    expect(history).to_contain_text("历史 · 未记录结果")
    expect(page.locator("#wf_stats"), "P24 恢复的历史任务不得计为正在执行").to_contain_text("1 执行中")
    print("[PASS] P24 历史摘要回显，历史运行条目不计入当前执行数")


def check_player_avatars(scenario):
    page = scenario.page
    fixture = json.loads((PLUGIN_DIR / "tests/fixtures/minotar_avatars.json").read_text(encoding="utf-8"))
    account, placeholder, equal_length = (fixture[key] for key in ("account", "placeholder", "equal_length"))
    names = [account["name"], placeholder["name"], "Alex_Craft", equal_length["name"]]
    account_key, missing_key, corrupt_key, equal_key = [name.lower() for name in names]
    models = dict(zip(names, ("steve", "alex", "steve", "steve")))
    avatar_fields = {name: {"default_model": model} for name, model in models.items()}
    scenario.online = {**ONLINE_OK, "players": names, "online": len(names), "avatars": avatar_fields}
    pngs = {
        account_key: b64decode(account["png"]),
        missing_key: b64decode(placeholder["png"]),
        corrupt_key: b"invalid image bytes",
        equal_key: b64decode(equal_length["png"]),
    }
    assert hashlib.sha256(pngs[account_key]).hexdigest() == account["sha256"]
    assert hashlib.sha256(pngs[missing_key]).hexdigest() == placeholder["sha256"]
    assert len(pngs[equal_key]) == len(pngs[missing_key]) == 394 and pngs[equal_key] != pngs[missing_key]
    account_source = "data:image/png;base64," + account["png"]
    equal_source = "data:image/png;base64," + equal_length["png"]
    steve = "f8fc0fe70194bb347dfdeb434975356810115c6cdc0da2acc0cdb14605966537"
    alex = "e3987fba58d1cd5ae5f0ca73a4802e3baeb25b87a285a5187c1177bc939096be"
    requests = []
    held = []
    delay = True

    def finish(route, key):
        cors = {"Access-Control-Allow-Origin": "*"}
        if urlsplit(route.request.url).hostname == "minotar.net":
            route.fulfill(status=200, content_type="image/png", headers=cors, body=pngs[key])
        else:
            # 真账号走旧源时收到的 nginx 403。
            route.fulfill(status=403, content_type="text/html", headers=cors, body="<h1>Forbidden</h1>")

    def route_avatar(route):
        key = urlsplit(route.request.url).path.split("/")[-2]
        requests.append(key)
        if delay:
            held.append((route, key))
        else:
            finish(route, key)

    page.route("https://minotar.net/helm/**", route_avatar)
    page.route("https://mc-heads.net/avatar/**", route_avatar)
    page.clock.install(time=datetime(2026, 11, 26, tzinfo=timezone.utc))
    page.add_init_script(f"""(() => {{
        try {{
            if (!sessionStorage.avatarSeeded) {{
                localStorage.setItem("mcavatar:" + {json.dumps(account_key)},
                    JSON.stringify({{state:"miss", expiresAt:Date.now() + 6 * 3600000}}));
                sessionStorage.avatarSeeded = "1";
            }}
        }} catch {{}}
    }})()""")
    page.add_init_script("""(() => {
        const NativeImage = window.Image;
        window.avatarReplies = [];
        window.avatarStarts = 0;
        window.avatarLookups = [];
        const nativeFetch = window.fetch.bind(window);
        window.fetch = (url, options) => {
            if (/^https:\\/\\/(minotar\\.net|mc-heads\\.net)\\//.test(String(url))) {
                window.avatarLookups.push(String(url));
            }
            return nativeFetch(url, options);
        };
        window.Image = function(...args) {
            ++window.avatarStarts;
            const image = new NativeImage(...args);
            for (const event of ["load", "error"]) {
                image.addEventListener(event, () => window.avatarReplies.push([image.src, event]));
            }
            return image;
        };
    })()""")
    scenario.open()
    host = page.locator("#sv_players")

    def image_for(name):
        return host.locator(".ply").filter(has_text=name).locator(".avatar img")

    def default_digest(source):
        assert source.startswith("data:image/png;base64,")
        return hashlib.sha256(b64decode(source.split(",", 1)[1])).hexdigest()

    correct = image_for(account["name"])
    missing = image_for(placeholder["name"])
    corrupt = image_for("Alex_Craft")
    same_size = image_for(equal_length["name"])
    expect(host.locator(".player-row .avatar img")).to_have_count(len(names))
    expect(page.locator("#sv_bans .avatar, #sv_audit .avatar")).to_have_count(0)
    defaults = [image.get_attribute("src") for image in (correct, missing, corrupt, same_size)]
    assert list(map(default_digest, defaults)) == [steve, alex, steve, steve], "AV8 先按后端模型显示内置头像"
    assert correct.evaluate("img => [img.width, img.height, getComputedStyle(img).imageRendering]") == [24, 24, "pixelated"]
    assert host.locator(".player-row").first.locator("button[data-action='kick']").is_visible()
    assert page.evaluate("key => window.avatarLookups.some(url => url.includes('/' + key + '/'))", account_key), \
        "AV17 旧源的 miss 不得拦截 Minotar 查询"
    while len(held) < len(names):
        page.wait_for_event("request", predicate=lambda request: urlsplit(request.url).hostname in (
            "minotar.net", "mc-heads.net",
        ), timeout=5000)
    delay = False
    for pending, key in held:
        finish(pending, key)
    try:
        page.wait_for_function(
            "source => window.avatarReplies.some(([url, state]) => url === source && state === 'load')",
            arg=account_source, timeout=5000,
        )
    except TimeoutError:
        raise AssertionError("AV15 有皮肤的正版名须经 Minotar 返回真皮肤") from None
    assert correct.get_attribute("src") == account_source, "AV6 头图成功后须替换默认头像"
    assert correct.evaluate("img => img.naturalWidth") == 32
    page.wait_for_function("window.avatarReplies.some(([, state]) => state === 'error')")

    def cached(key):
        return page.evaluate("key => JSON.parse(localStorage.getItem('mcavatar2:' + key))", key)

    page.wait_for_function("keys => keys.every(key => !!localStorage.getItem('mcavatar2:' + key))",
                           arg=[missing_key, equal_key], timeout=5000)
    missing_cache = cached(missing_key)
    corrupt_cache = cached(corrupt_key)
    assert corrupt.get_attribute("src") == defaults[2] and corrupt_cache and corrupt_cache["state"] == "miss", \
        "AV7 缺图须保留正确默认头像并记录 miss"
    assert missing.get_attribute("src") == defaults[1] and missing_cache["state"] == "miss", \
        "AV16 Minotar 的 200 占位图须保留内置默认头像"
    assert same_size.get_attribute("src") == equal_source and cached(equal_key)["state"] == "hit", \
        "AV19 同长异图不得判为占位图"
    hit = cached(account_key)
    assert hit["state"] == "hit"
    now = page.evaluate("Date.now()")
    half_hour = 30 * 60 * 1000
    assert half_hour - 60000 < missing_cache["expiresAt"] - now <= half_hour and (
        12 * half_hour - 60000 < hit["expiresAt"] - now <= 12 * half_hour
    ), "AV18 命中保留六小时，缺图半小时后复查"
    expiry = max(missing_cache["expiresAt"], corrupt_cache["expiresAt"])
    correct.evaluate("image => window.originalHead = image")
    scenario.event_detail = "进入监控后继续轮询"
    scenario.select("monitor")
    expect(page.locator("#sv_events")).to_contain_text(scenario.event_detail)
    with page.expect_request("**/page/server/status"):
        page.clock.fast_forward(11000)
    scenario.select("players")
    scenario.refresh()
    assert correct.evaluate("image => image === window.originalHead") and len(requests) == len(names), \
        "AV9 监控轮询和重绘须复用头图，不得重复请求"
    assert missing.get_attribute("src") == defaults[1]

    scenario.open()  # 新文档只剩 localStorage，浏览器测试路由会关闭 HTTP 缓存。
    assert page.evaluate("window.avatarStarts") == 2 and requests.count(missing_key) == requests.count(corrupt_key) == 1, \
        "AV10 有效的缓存 miss 跨文档不得再请求"
    page.clock.set_system_time(datetime.fromtimestamp((expiry + 5000) / 1000, timezone.utc))
    try:
        with page.expect_request(f"https://minotar.net/helm/{missing_key}/32.png", timeout=5000):
            scenario.open()
    except TimeoutError:
        raise AssertionError("AV11 缓存过期后须重新尝试") from None
    assert requests.count(missing_key) == 2, "AV11 缓存过期后须重新尝试"

    scenario.authorized = False
    invalid = '<b data-avatar-test="literal">玩家</b>'
    scenario.status_override = {
        "ok": True, "list": {"players": [*names, invalid, ""], "online": len(names) + 2, "avatars": avatar_fields},
    }
    scenario.refresh()
    assert missing.get_attribute("src") == defaults[1], "AV12 只读列表须使用后端模型"
    expect(host.locator("button[data-action]")).to_have_count(0)
    assert host.locator(".avatar-letter").count() == 2, "AV14 非法或空名字须显示字母瓦片"
    expect(host.locator(".avatar-letter").last).to_have_text("?")
    assert host.locator("[data-avatar-test]").count() == 0, "AV13 玩家名须按文本显示"
    expect(host.locator(".ply").filter(has_text=invalid)).to_have_count(1)
    color = host.locator(".avatar-letter").first.evaluate("tile => getComputedStyle(tile).backgroundColor")
    scenario.refresh()
    assert host.locator(".avatar-letter").first.evaluate("tile => getComputedStyle(tile).backgroundColor") == color
    print("[PASS] AV6–AV19 Minotar 真皮肤与占位图、升版缓存、只读名单和非法名字")


def check_remote_ban_details(scenario):
    stamp = "2026-12-01T19:57:32+08:00"
    scenario.bans = {
        "state": "ok", "items": [{
            "name": "MatrixAlpha", "reason": "服务端理由", "source": "Rcon", "created": "—", "expires": "—",
            "detail_sources": {"name": "服务端 banlist players", "reason": "服务端 banlist players",
                               "source": "服务端 banlist players", "created": "命令未提供封禁时间",
                               "expires": "命令未提供到期时间"},
            "recent_operation": {"ts": stamp, "actor": "dashboard-owner", "reason": "此前的理由",
                                 "source": "本插件审计"},
            "detail_conflict": "服务端理由与本插件历史操作不同，以服务端为准",
        }],
        "ip_readback": {"state": "empty", "state_label": "名单为空", "note": "IP 封禁名单为空",
                        "raw": "There are 0 total banned IP addresses:"},
    }
    scenario.open()
    page = scenario.page
    card = page.locator("#sv_ban_card")
    row = card.locator(".player-row")
    fields = row.locator(".player-ban-info > span")
    assert "服务端理由" in fields.nth(0).inner_text() and "服务端 banlist players" in fields.nth(0).inner_text()
    assert "—" in fields.nth(1).inner_text() and stamp not in fields.nth(1).inner_text(), \
        "V50 审计时间不得冒充封禁时间"
    assert "服务端署名" in fields.nth(2).inner_text() and "Rcon" in fields.nth(2).inner_text()
    assert "—" in fields.nth(3).inner_text() and "命令未提供到期时间" in fields.nth(3).inner_text()
    history = row.locator(".player-ban-history").inner_text()
    assert all(text in history for text in ("本插件最近确认操作", stamp, "dashboard-owner", "本插件审计",
                                             "此前的理由", "以服务端为准")), "V50 审计字段须标来源及冲突"
    assert "IP 封禁名单为空" in card.inner_text(), "V50 旧版 IP 空名单必须显示明确的空状态"

    raw = "There are 2 ban(s):MatrixAlpha was banned by Rcon: firstMatrixBeta was banned by Rcon: second"
    scenario.bans = {"state": "unrecognized", "state_label": "回执认不出", "raw": raw, "items": []}
    scenario.refresh()
    assert raw in card.inner_text() and card.locator(".player-row").count() == 0, "V50 黏连回包只显示原文"
    print("[PASS] V50 异地封禁详情按来源展示，旧版空名单与黏连回包保留各自状态")


def check_workflow_navigation(scenario):
    """长短提示切换后留在工作流，用户主动上滚或点击时照常切换分组。"""
    scenario.workflow_config = {"agent_workflow_enabled": True, "enable_mc_workflow": True}
    page = scenario.page
    page.set_viewport_size({"width": 1920, "height": 1080})
    page.goto(PAGE_URL)
    page.locator('button.tab[data-page="settings"]').click()
    expect(page.locator("#cfg_wf_tool")).to_be_enabled()
    # 等页内折叠和入场动画完成。上方内容还在收起时浏览器会自动补偿 scrollY。
    page.wait_for_function("""() => !document.querySelector('#page_settings').getAnimations({subtree:true})
        .some(a => a.playState === 'running' && Number.isFinite(a.effect.getComputedTiming().endTime))""")
    nav = page.locator("#settings_nav button")

    def state():
        # 等 ResizeObserver 和它调度的下一帧都处理完，避免只测到保存前的旧高亮。
        return page.evaluate("""async () => {
          for(let i=0;i<3;i++) await new Promise(requestAnimationFrame);
          return [document.querySelector('#settings_nav [aria-current]')?.textContent,
                  scrollY, document.documentElement.scrollHeight - innerHeight - scrollY];
        }""")

    for key in ("enabled", "tool"):
        if key == "enabled":
            nav.last.click()
            page.wait_for_function("document.documentElement.scrollHeight - innerHeight - scrollY <= 2", timeout=3000)
        else:
            page.evaluate("window.scrollTo(0,document.documentElement.scrollHeight)")
        active, y, remaining = state()
        assert active == "工作流" and abs(remaining) <= 2
        for checked in (False, True):
            with page.expect_response("**/settings/save"):
                page.locator(f"#cfg_wf_{key} + .sl").click()
            control = page.locator(f"#cfg_wf_{key}")
            expect(control).to_be_enabled()
            assert control.is_checked() is checked
            active, after, remaining = state()
            if not checked:
                assert remaining > 2, "测试必须覆盖说明展开后离开绝对页底的情形"
            assert active == "工作流" and abs(after - y) <= 1, "D14 提示高度变化不得挪动工作流高亮或滚动位置"
        page.evaluate("window.scrollBy(0,-100)")
        assert state()[0] == "外观", "D15 主动上滚须恢复外观高亮"

    # 高视口下两段同时完整可见，点选它们时可能根本不触发 scroll。
    page.set_viewport_size({"width": 1920, "height": 2400})
    state()
    for label in ("工作流", "外观", "工作流"):
        nav.filter(has_text=label).click()
        # 滚动期间导航会提前选中目的地，必须等卡片到位后再判断共用页底的归属。
        heading = f'.set-sec[data-short="{label}"]'
        page.locator(f"{heading} + .section-arrival, {heading} + .grid > .section-arrival").first.wait_for(timeout=3000)
        assert state()[0] == label, "D16 共用页底时须高亮实际点选的分组"
    print("[PASS] D14–D16 工作流说明增减、主动上滚、同位置分组切换")


def check_roster_filter(scenario):
    page = scenario.page
    scenario.online = dict(ONLINE_OK, players=["Alex", "Juniper_92", "Moss"], online=3)
    scenario.whitelist = {"state": "ok", "players": ["Steve", "Alex"]}
    page.goto(PAGE_URL)
    page.get_by_role("button", name="管理玩家", exact=True).click()
    online = page.locator("#sv_players .player-row:visible .ply")
    whitelist = page.locator("#sv_whitelist .player-row:visible")
    expect(online).to_have_count(3)
    expect(whitelist).to_have_count(2)
    # 同一帧量两列，避免两次跨进程读取之间入场动画已推进。
    cards = page.locator("#server_panel_players > .card:first-child, #sv_whitelist_card")
    bounds = "cards => cards.map(card => card.getBoundingClientRect().toJSON())"
    a, b = cards.evaluate_all(bounds)
    assert abs(a["y"] - b["y"]) < 2 and a["x"] + a["width"] <= b["x"], "D3 桌面名单应并排显示"

    query = page.locator("#roster_filter")
    query.fill(" aLeX ")
    assert online.all_text_contents() == ["Alex"], "D1 在线名单应按玩家 ID 筛选"
    expect(whitelist).to_have_count(1)
    expect(whitelist).to_contain_text("Alex")
    expect(page.locator("#roster_count")).to_have_text("在线 1/3 · 白名单 1/2")
    scenario.online = dict(ONLINE_OK, players=["Moss"])
    scenario.refresh()
    expect(page.locator("#roster_no_results")).to_be_visible()
    expect(online).to_have_count(0)
    expect(page.locator("#sv_ban_rows")).to_contain_text("Steve")
    query.fill("")
    expect(online).to_have_text(["Moss"])
    expect(whitelist).to_have_count(2)
    page.set_viewport_size({"width": 320, "height": 844})
    a, b = cards.evaluate_all(bounds)
    assert a["y"] + a["height"] <= b["y"] and page.evaluate(
        "document.documentElement.scrollWidth <= innerWidth"), "D3 窄屏名单应上下排列且无横向滚动"
    assert not scenario.posts and not scenario.batch_posts, "D1 筛选不得触发管理操作"
    print("[PASS] D1 D3 名单筛选、刷新和响应式排列")


CASES = {"D1": check_roster_filter, "D14": check_workflow_navigation,
         "P1": check_four_states, "P6": check_permission, "P8": check_disabled,
         "F4": check_unconfirmed_online,
         "P9": check_no_ip, "P10": check_rejection, "P11": check_ban_rendering, "P12": check_unban,
         "G1": check_verified_banlist,
         "P14": check_manual_ban, "P15": check_player_ip, "P16": check_online_actions,
         "WL": check_whitelist_management,
         "P18": check_console_notice, "P20": check_single_color_card,
         "P21": check_invalid_ip_bans, "P23": check_workflow_single_writer, "P23R": check_workflow_replies,
         "P24": check_workflow_history,
         "P25": check_ip_ban_audit,
         "R5": check_long_ban_list, "J5": check_remote_ip_search, "J7": check_ip_search_details,
         "AV6": check_player_avatars,
         "B1": check_ban_batch, "B3": check_ban_batch_targets_match, "B5": check_ban_batch_limit,
         "B8": check_ban_batch_availability, "V50": check_remote_ban_details, "F7": check_release_bans}


def main(args):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(**UI_LAUNCH_KWARGS)
        for key in args or CASES:
            page = browser.new_page(viewport=VIEWPORT, timezone_id="Asia/Shanghai", locale="zh-CN")
            try:
                scenario = Scenario(page)
                CASES[key](scenario)
                assert not scenario.errors, f"{key} 页面异常：{scenario.errors}"
            finally:
                page.close()
        browser.close()


if __name__ == "__main__":
    main(sys.argv[1:])
