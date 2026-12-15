"""服务器世界页的浏览器契约，支持运行单项供变异使用。"""
from __future__ import annotations

import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

import ui_theme_check as fixtures
from _paths import UI_LAUNCH_KWARGS
from _ui_page import API_GLOB, PAGE_URL, VIEWPORT, fulfill, split_url


def field(value):
    return {"state": "ok", "value": value, "raw": ""}


class Scenario:
    def __init__(self, page):
        self.page = page
        self.admin = True
        self.remote = False
        self.recent = {}
        self.daylight = True
        self.clock = "07:00"
        self.world_status = {}
        self.raw_weather = ""
        self.write_eof = False
        self.rule_reads = 0
        self.advanced_rule_reads = 0
        self.rule_values = {"keepInventory": False, "randomTickSpeed": 0, "fireSpreadRadiusAroundPlayer": -1}
        self.reads = []
        self.actions = []
        self.errors = []
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.route(API_GLOB, self.route)

    def route(self, route):
        path = split_url(route)
        if path == "world/rules":
            group = parse_qs(urlsplit(route.request.url).query).get("group")
            if group == ["advanced"]:
                self.advanced_rule_reads += 1
                return fulfill(route, {"ok": True, "authorized": self.admin, "rules": [
                    {**field(self.rule_values["fireSpreadRadiusAroundPlayer"]), "key": "fireSpreadRadiusAroundPlayer",
                     "name": "minecraft:fire_spread_radius_around_player", "label": "玩家周围火焰蔓延半径",
                     "integer": True, "min": -1, "max": 2147483647},
                    {"state": "unrecognized", "state_label": "回执认不出", "raw": "<b>未知回执</b>",
                     "key": "doInsomnia", "name": "minecraft:spawn_phantoms", "label": "生成幻翼", "integer": False},
                ]})
            self.rule_reads += 1
            return fulfill(route, {"ok": True, "authorized": self.admin, "rules": [
                {**field(self.rule_values["keepInventory"]), "key": "keepInventory",
                 "name": "keepInventory", "label": "死亡保留物品", "integer": False,
                 "boundary_confirmed": False},
                {**field(self.rule_values["randomTickSpeed"]), "key": "randomTickSpeed",
                 "name": "randomTickSpeed", "label": "随机刻速度", "integer": True, "max": 2147483647},
                {"state": "unsupported", "state_label": "该世代不支持", "key": "playersSleepingPercentage",
                 "name": "playersSleepingPercentage", "label": "睡眠比例", "integer": True},
            ]})
        if path == "world/status":
            details = bool(parse_qs(urlsplit(route.request.url).query).get("details"))
            self.reads.append(details)
            status = {"ok": True, "authorized": self.admin, "remote": self.remote,
                      "daytime": {**field(1000), "clock": self.clock}, "daylight": field(self.daylight),
                      "recent": self.recent, "disabled": {}, **self.world_status}
            if details and not self.remote:
                status["info"] = {"seed": field("-4172144997902289642"),
                                  "size": field(24576), "saved": field(1795829416)}
            return fulfill(route, status)
        if path == "world/action":
            body = route.request.post_data_json
            self.actions.append(body)
            action, value = body["action"], body["value"]
            if action == "gamerule":
                key = body["rule"]
                name = "minecraft:fire_spread_radius_around_player" if key == "fireSpreadRadiusAroundPlayer" else key
                command = f"gamerule {name} {value}"
                if body.get("preview"):
                    return fulfill(route, {"ok": True, "command": command, "preview_token": "preview:" + command})
                self.rule_values[key] = value == "true" if key == "keepInventory" else int(value)
                return fulfill(route, {"ok": True, "authorized": True, "state": "ok", "confirmed": True})
            daylight_rule = self.world_status.get("daylight", {}).get("name", "doDaylightCycle")
            command = {
                "difficulty": f"difficulty {value}", "default_mode": f"defaultgamemode {value}",
                "time": f"time set {value}", "weather": f"weather {value}",
                "freeze": f"gamerule {daylight_rule} " + ("false" if value == "on" else "true"),
            }[action]
            if body.get("preview"):
                payload = {"ok": True, "command": command, "preview_token": "preview:" + command}
                if action == "default_mode":
                    payload["warning"] = "启用强制游戏模式（force-gamemode=true）时，也会立即切换在线玩家的游戏模式。"
                return fulfill(route, payload)
            if self.write_eof:
                return fulfill(route, {"ok": False, "state": "unreachable", "state_label": "连不上",
                                       "note": "写操作回执未确认：RCON 读取失败"})
            if action == "weather" and self.raw_weather:
                return fulfill(route, {"ok": False, "state": "unrecognized", "raw": self.raw_weather,
                                       "state_label": "回执认不出"})
            if action == "freeze":
                self.daylight = value == "off"
                if "daylight" in self.world_status:
                    self.world_status["daylight"]["value"] = self.daylight
            elif action == "time":
                self.clock = "12:00"
            else:
                self.recent[action] = value
            confirmed = action in ("time", "freeze")
            return fulfill(route, {"ok": True, "authorized": True, "state": "ok", "confirmed": confirmed,
                                   "note": "已回读确认" if confirmed else "命令回包符合预期，未回读"})
        if path == "server/status":
            return fulfill(route, {"ok": True, "list": {"online": 0, "players": []}})
        fixtures.route(route)

    def open(self):
        self.page.goto(PAGE_URL)
        self.page.locator('button.tab[data-page="server"]').click()
        self.page.get_by_role("tab", name="世界", exact=True).click()
        expect(self.page.locator("#world_daytime")).to_have_text("07:00")

    def action(self, action, value):
        return self.page.locator(f'[data-world-action="{action}"][data-world-value="{value}"]')

    def write(self, action, value, command, confirmed):
        page = self.page
        dlg = page.locator("#world_dialog")
        self.action(action, value).click()
        if confirmed:
            expect(dlg).to_be_visible()
            expect(dlg.locator("code")).to_have_text(command)
            assert self.actions[-1]["preview"] is True
            warning = dlg.locator("#world_warning")
            if action == "default_mode":
                assert warning.is_visible() and "force-gamemode=true" in warning.inner_text(), \
                    "F6 默认游戏模式确认框必须提示在线玩家受影响"
            else:
                expect(warning).to_be_hidden()
            assert not dlg.locator("input, select").count()
            with page.expect_response("**/world/action"):
                dlg.get_by_role("button", name="确认执行").click()
            assert self.actions[-1]["expected_command"] == command
            assert self.actions[-1].get("preview_token") == "preview:" + command, "F1 世界确认必须带回预览令牌"
        expect(dlg).to_be_hidden()


def test_settings_and_empty(scenario):
    scenario.open()
    page = scenario.page
    panel = page.locator("#server_panel_world")
    assert page.locator(".tabs .tab").count() == 7
    assert panel.locator("[data-world-action]:enabled").count() == 17, "W7 空服的全部世界操作应可用"
    assert panel.locator("input,select").count() == 0
    assert panel.get_by_role("button", name="立即保存").count() == 0
    expect(panel.get_by_text("启用强制游戏模式时也会立即影响在线玩家")).to_be_visible()
    expect(panel.get_by_text("固定", exact=True)).to_have_count(2)
    for action, value, command in (("difficulty", "hard", "difficulty hard"),
                                   ("default_mode", "creative", "defaultgamemode creative")):
        scenario.write(action, value, command, True)
        receipt = page.locator("#world_settings_result")
        expect(receipt).to_contain_text("未回读")
        assert "已确认" not in receipt.inner_text(), "W3 没有回读的操作不可显示已确认"
        expect(page.locator(f"#world_{action}")).to_contain_text("未回读")
    scenario.write("freeze", "on", "gamerule doDaylightCycle false", True)
    expect(page.locator("#world_settings_result .badge")).to_have_text("已确认")
    expect(scenario.action("freeze", "on")).to_have_attribute("aria-pressed", "true")
    scenario.write("time", "noon", "time set noon", False)
    expect(page.locator("#world_result .badge")).to_have_text("已确认")
    expect(page.locator("#world_daytime")).to_have_text("12:00")
    assert "preview" not in scenario.actions[-1]
    scenario.write_eof = True
    scenario.write("time", "night", "time set night", False)
    receipt = page.locator("#world_result")
    expect(receipt).to_contain_text("写操作回执未确认")
    assert "已确认" not in receipt.inner_text(), "R3 写入断开后不可显示已确认"


def test_weather(scenario):
    scenario.open()
    page = scenario.page
    expect(page.locator("#world_weather")).to_have_text("未知（无查询命令）")
    scenario.write("weather", "rain", "weather rain", False)
    expect(page.locator("#world_result .badge")).to_have_text("未回读")
    expect(page.locator("#world_weather")).to_have_text("最近一次设置 · 雨")
    scenario.raw_weather = "<img src=x onerror=alert(1)> malformed"
    scenario.write("weather", "thunder", "weather thunder", False)
    expect(page.locator("#world_result .badge")).to_have_text("回执认不出")
    expect(page.locator("#world_result")).to_contain_text(scenario.raw_weather)
    assert page.locator("#world_result img").count() == 0


def test_permissions_remote_and_layout(scenario):
    scenario.open()
    page = scenario.page
    panel = page.locator("#server_panel_world")
    expect(page.locator("#world_seed")).to_have_text("-4172144997902289642")
    expect(page.locator("#world_size")).to_have_text("24 KiB")
    columns = panel.locator('[aria-labelledby="world_dimensions"], [aria-labelledby="world_info"]')
    dimensions, info = columns.evaluate_all("cards => cards.map(card => card.getBoundingClientRect().toJSON())")
    assert abs(dimensions["y"] - info["y"]) < 2 and dimensions["x"] + dimensions["width"] <= info["x"], \
        "D4 桌面维度和只读信息应并排显示"
    expect(panel.locator("#world_actions_column .instant-note")).to_be_visible()
    scenario.remote = True
    page.locator("#world_refresh").click()
    for key in ("seed", "size", "saved"):
        expect(page.locator(f"#world_{key}")).to_have_text("异地不可用")
    assert panel.locator("[data-world-action]:enabled").count() == 17, "W8 异地仍提供所有受支持的世界操作"
    for width in (390, 320):
        page.set_viewport_size({"width": width, "height": 850})
        assert panel.evaluate("node => node.scrollWidth <= node.clientWidth"), f"世界页在 {width}px 不应横向溢出"
        expect(panel.locator("#world_actions_cell .instant-note")).to_be_visible()
        expect(panel.locator(".world-dimensions thead th:visible")).to_have_text(["维度", "时间", "天气"])
    page.set_viewport_size(VIEWPORT)
    scenario.admin = False
    scenario.clock = "07:01"
    page.locator("#world_refresh").click()
    expect(page.locator("#world_daytime")).to_have_text("07:01")
    assert panel.locator("button, [role=button]").count() == 0, "W6 只读世界页不可渲染按钮"
    expect(panel.locator(".instant-note:visible")).to_have_count(0)


def test_tab_memory_and_visibility(scenario):
    page = scenario.page
    page.add_init_script("""
        window.worldFetches = 0;
        const fetchWorld = window.fetch;
        window.fetch = (url, ...args) => {
            if (String(url).includes("/page/world/status")) ++window.worldFetches;
            return fetchWorld(url, ...args);
        };
    """)
    start = datetime(2026, 11, 28, tzinfo=timezone.utc)
    page.clock.install(time=start)
    page.clock.pause_at(start + timedelta(seconds=1))
    scenario.open()
    assert scenario.reads == [True], "W9 进入世界页须加载完整详情"
    with page.expect_request("**/world/status"):
        page.clock.run_for(10100)
    page.wait_for_function('() => !document.querySelector("#world_refresh").disabled')
    assert scenario.reads == [True, False], "W9 轮询只读实时字段"

    page.get_by_role("tab", name="玩家", exact=True).click()
    page.clock.run_for(30000)
    assert page.evaluate("window.worldFetches") == 2, "W9 切走世界后轮询必须停止"
    page.get_by_role("tab", name="世界", exact=True).click()
    page.wait_for_function('() => !document.querySelector("#world_refresh").disabled')
    assert scenario.reads[-1] is True
    page.locator('button.tab[data-page="overview"]').click()
    page.clock.run_for(30000)
    assert page.evaluate("window.worldFetches") == 3, "W9 离开服务器顶层页后轮询必须停止"
    page.locator('button.tab[data-page="server"]').click()
    expect(page.get_by_role("tab", name="世界", exact=True)).to_have_attribute("aria-selected", "true")
    page.wait_for_function('() => !document.querySelector("#world_refresh").disabled')
    assert scenario.reads == [True, False, True, True], "W9 返回服务器应保留世界页并重新加载"


def test_compact_settings_and_game_rules(scenario):
    scenario.open()
    page = scenario.page
    settings = page.locator(".world-settings-grid .world-setting")
    tops = "() => [...document.querySelectorAll('.world-setting')].map(el => el.getBoundingClientRect().top)"
    assert settings.count() == 3 and len(set(page.evaluate(tops))) == 1, "G4 宽屏世界设置应横向并排"
    page.set_viewport_size({"width": 390, "height": 850})
    assert len(set(page.evaluate(tops))) == 3, "G4 窄屏世界设置应换行"
    page.set_viewport_size(VIEWPORT)

    group = page.locator("#world_rules")
    assert scenario.rule_reads == 0
    group.locator(":scope > summary").click()
    keep = group.locator('[data-rule="keepInventory"]')
    speed = group.locator('[data-rule="randomTickSpeed"]')
    expect(keep.locator(".world-rule-value")).to_have_text("当前 关")
    expect(speed.locator(".world-rule-value")).to_have_text("当前 0")
    expect(group.locator('[data-rule="playersSleepingPercentage"]')).to_contain_text("该世代不支持")
    assert group.locator('[data-rule="playersSleepingPercentage"] button').count() == 0

    dialog = page.locator("#world_dialog")
    for key, value, control in (
        ("keepInventory", "true", keep.get_by_role("button", name="开")),
        ("randomTickSpeed", "4", speed.get_by_role("button", name="设置")),
    ):
        if key == "randomTickSpeed":
            speed.get_by_role("spinbutton").fill(value)
        control.click()
        cmd = f"gamerule {key} {value}"
        expect(dialog.locator("code")).to_have_text(cmd)
        assert scenario.actions[-1]["preview"] is True
        dialog.get_by_role("button", name="确认执行").click()
        expect(group.locator("#world_rules_result .badge")).to_have_text("已确认")
        expect(group.locator(f'[data-rule="{key}"] .world-rule-value')).to_have_text(
            "当前 开" if key == "keepInventory" else "当前 4")
        assert scenario.actions[-1]["expected_command"] == cmd

    scenario.admin = False
    scenario.rule_values["randomTickSpeed"] = 5
    group.get_by_role("button", name="刷新规则").click()
    expect(speed.locator(".world-rule-value")).to_have_text("当前 5")
    expect(group.locator("button,input")).to_have_count(0)


def test_advanced_game_rules(scenario):
    scenario.open()
    page = scenario.page
    group = page.locator("#world_rules")
    advanced = page.locator("#world_rules_advanced")
    more = advanced.locator(":scope > summary")
    group.locator(":scope > summary").click()
    expect(group.locator('[data-rule="keepInventory"] .world-rule-value')).to_have_text("当前 关")
    assert "响应边界未确认" in group.locator("#world_rules_status").inner_text(), "R8 只读规则必须提示边界未确认"
    expect(more).to_be_visible()
    assert not advanced.evaluate("details => details.open"), "G5 更多规则默认收起"
    assert scenario.advanced_rule_reads == 0, "G5 未展开更多规则时不查询"
    assert advanced.locator("[data-rule]").count() == 0, "G5 未展开时不渲染更多规则"

    more.click()
    radius = advanced.locator('[data-rule="fireSpreadRadiusAroundPlayer"]')
    insomnia = advanced.locator('[data-rule="doInsomnia"]')
    expect(radius.locator(".world-rule-value")).to_have_text("当前 -1")
    expect(insomnia).to_contain_text("<b>未知回执</b>")
    assert not insomnia.locator("button,input").count()
    assert not insomnia.locator(".bc-out b").get_by_text("未知回执").count()
    assert scenario.advanced_rule_reads == 1
    tops = "elements => elements.map(el => el.getBoundingClientRect().top)"
    rows = advanced.locator(".world-rule-compact")
    assert len(set(rows.evaluate_all(tops))) == 1, "G5 更多规则宽屏使用紧凑双栏"
    assert radius.locator("form").evaluate("""form => {
        const [input, button] = [...form.children].map(el => el.getBoundingClientRect());
        return input.top < button.bottom && button.top < input.bottom && input.right <= button.left;
    }"""), "G5 数值和设置按钮应在同一行"
    page.set_viewport_size({"width": 320, "height": 850})
    assert len(set(rows.evaluate_all(tops))) == 2, "G5 更多规则窄屏逐行换行"
    assert advanced.evaluate("node => node.scrollWidth <= node.clientWidth"), "G5 更多规则在窄屏不外溢"
    page.set_viewport_size(VIEWPORT)

    number = radius.get_by_role("spinbutton")
    expect(number).to_have_attribute("min", "-1")
    expect(number).to_have_value("-1")
    number.fill("3")
    radius.get_by_role("button", name="设置").click()
    dialog = page.locator("#world_dialog")
    cmd = "gamerule minecraft:fire_spread_radius_around_player 3"
    expect(dialog.locator("code")).to_have_text(cmd)
    dialog.get_by_role("button", name="确认执行").click()
    expect(advanced.locator("#world_rules_advanced_result .badge")).to_have_text("已确认")
    expect(radius.locator(".world-rule-value")).to_have_text("当前 3")
    assert scenario.actions[-1]["expected_command"] == cmd
    assert (scenario.rule_reads, scenario.advanced_rule_reads) == (1, 2), "G5 修改后仅刷新所属规则组"

    scenario.admin = False
    scenario.rule_values["fireSpreadRadiusAroundPlayer"] = 2
    advanced.get_by_role("button", name="刷新更多规则").click()
    expect(radius.locator(".world-rule-value")).to_have_text("当前 2")
    expect(group.locator("button,input")).to_have_count(0)


def test_world_reads_do_not_retry_in_bridge(scenario):
    page = scenario.page
    page.route("**/world-test-bridge", lambda route: route.fulfill(
        content_type="text/html",
        body=f'<iframe style="width:100%;height:800px" src="{PAGE_URL}"></iframe>',
    ))
    page.route("**/bridge-sdk.js", lambda route: route.fulfill(content_type="application/javascript", body="""
      window.worldBridgeReads = [];
      window.AstrBotPluginPage = {
        ready: async () => {},
        apiGet: async path => {
          if(path.startsWith("page/world/")){
            window.worldBridgeReads.push(path);
            throw new Error("等待桥接回执超时");
          }
          return {ok:false};
        },
        apiPost: async () => ({ok:false})
      };
    """))
    page.goto(PAGE_URL.rsplit("/", 1)[0] + "/world-test-bridge")
    frame = page.frame_locator("iframe")
    expect(frame.locator("#mode_tag")).to_contain_text("桥接")
    frame.locator('button.tab[data-page="server"]').click()
    frame.get_by_role("tab", name="世界", exact=True).click()
    expect(frame.locator("#world_daytime_note"), "F3 世界页桥接超时后不能重复读").to_have_text("无法读取世界状态")
    frame.locator("#world_rules > summary").click()
    expect(frame.locator("#world_rules_status"), "F3 世界页桥接超时后不能重复读").to_have_text("无法读取游戏规则")
    assert not scenario.reads and not scenario.rule_reads, "F3 世界页桥接超时后不能重复读"
    assert page.frame(url=PAGE_URL).evaluate("window.worldBridgeReads") == ["page/world/status", "page/world/rules"]


def install_world_feed(page):
    start = datetime(2026, 12, 8, tzinfo=timezone.utc)
    page.clock.install(time=start)
    page.clock.pause_at(start + timedelta(seconds=1))
    page.add_init_script(r"""(() => {
      const fetchOrig = window.fetch.bind(window), encoder = new TextEncoder();
      window.fetch = (input, options) => {
        const url = new URL(input, location.href);
        if (!url.pathname.endsWith('/server/stream') || url.searchParams.get('channel') !== 'world') {
          return fetchOrig(input, options);
        }
        const stream = new ReadableStream({start(controller) { window.worldFeed = controller; }});
        return Promise.resolve(new Response(stream, {headers:{'Content-Type':'text/event-stream'}}));
      };
      window.pushWorld = (daytime, day, daylight_cycle, type = 'world', age = 0) => window.worldFeed.enqueue(encoder.encode(
        'event: ' + type + '\ndata: ' + JSON.stringify({daytime, day, daylight_cycle, sampled_at: Date.now() / 1000 - age}) + '\n\n'
      ));
      window.pingWorld = () => window.worldFeed.enqueue(encoder.encode(': ping\n\n'));
    })()""")


def test_world_stream_clock(scenario):
    page = scenario.page
    install_world_feed(page)
    scenario.open()
    page.wait_for_function("Boolean(window.worldFeed)")
    clock = page.locator("#world_daytime")
    note = page.locator("#world_clock_note")
    page.evaluate("window.pushWorld(0, 900, true, 'foreign')")
    page.evaluate("window.pushWorld(0, 128, true)")
    expect(clock).to_have_text("Day 128 · 06:00")
    expect(page.locator("#world_clock_mode")).to_have_text("实时校准")
    page.clock.run_for(15000)
    page.evaluate("window.pingWorld()")
    page.clock.run_for(15000)
    if clock.inner_text() != "Day 128 · 06:36":
        raise AssertionError("W2 昼夜钟须以 20 tick/s 按游戏时钟推算 30 秒")
    if "按 20 tick/s 推算" not in note.inner_text() or "30 秒前校准" not in note.inner_text():
        raise AssertionError("W4 世界时间须同时标注推算口径和校准年龄")
    expect(note).to_have_attribute("title", re.compile("服务端校准时间"))

    page.evaluate("window.pushWorld(23990, 128, true)")
    expect(clock).to_have_text("Day 128 · 05:59")
    page.clock.run_for(1000)
    expect(clock).to_have_text("Day 129 · 06:00")

    page.evaluate("window.pushWorld(6000, 130, false)")
    expect(clock).to_have_text("Day 130 · 12:00")
    page.clock.run_for(6000)
    if clock.inner_text() != "Day 130 · 12:00":
        raise AssertionError("W3 昼夜循环关闭时世界时钟不得推算")
    expect(note).to_contain_text("昼夜循环已冻结")

    page.evaluate("window.pushWorld(null, null, null)")
    expect(clock).to_have_text("—")
    expect(note).to_be_hidden()


def test_clock_reuses_fresh_calibration(scenario):
    page = scenario.page
    install_world_feed(page)
    scenario.open()
    page.wait_for_function("Boolean(window.worldFeed)")
    clock = page.locator("#world_daytime")
    note = page.locator("#world_clock_note")
    page.evaluate("window.pushWorld(0, 128, true, 'world', 5)")
    expect(clock, "W1 缓存帧必须扣除 5 秒采样年龄").to_have_text("Day 128 · 06:06")
    expect(note).to_contain_text("5 秒前校准")

    def set_visibility(hidden):
        return page.evaluate("""hidden => {
            Object.defineProperty(document, 'hidden', {configurable:true, value:hidden});
            document.dispatchEvent(new Event('visibilitychange'));
            return document.getElementById('world_daytime').textContent;
        }""", hidden)

    def set_status(day, ticks):
        scenario.world_status = {"daytime": {**field(ticks), "clock": "07:00"}, "day": day,
                                 "daytime_sampled_at": page.evaluate("Date.now() / 1000")}

    set_visibility(True)
    page.clock.fast_forward(5000)
    set_status(128, 240)
    assert set_visibility(False) == "Day 128 · 06:12", "W2 后台切回时须保留 Day 与推算"
    expect(clock, "W2 切回后更鲜的状态快照须重建校准").to_have_text("Day 128 · 06:14")
    expect(note).to_contain_text("按 20 tick/s 推算")
    page.clock.run_for(1000)
    page.evaluate("window.pushWorld(0, 99, true, 'world', 3)")
    expect(page.locator("#world_clock_mode")).to_have_text("实时校准")
    expect(clock).to_have_text("Day 128 · 06:15")

    set_status(130, 6000)
    page.locator("#world_refresh").click()
    expect(clock, "W2 SSE 中刷新状态须重建校准").to_have_text("Day 130 · 12:00")
    expect(note).to_contain_text("按 20 tick/s 推算")
    page.clock.run_for(5000)
    expect(clock).to_have_text("Day 130 · 12:06")

    held = []
    route_pattern = re.compile(r"/world/status(?:\?|$)")
    page.route(route_pattern, lambda route: held.append(route))
    set_status(130, 6100)
    with page.expect_request(route_pattern):
        page.locator("#world_refresh").click()
    page.wait_for_function("document.getElementById('world_refresh').disabled")
    page.clock.run_for(1000)
    page.evaluate("window.pushWorld(12000, 131, true)")
    expect(clock).to_have_text("Day 131 · 18:00")
    assert len(held) == 1, "须拦住一条尚未返回的世界状态请求"
    scenario.route(held[0])
    expect(page.locator("#world_refresh")).to_be_enabled()
    expect(clock, "W2 较旧状态回包不能覆盖更新的推送").to_have_text("Day 131 · 18:00")


def test_modern_freeze(scenario):
    page = scenario.page
    reason = "无法核实 minecraft:advance_time，暂不支持写入"
    scenario.world_status = {"daylight": {**field(False), "name": "minecraft:advance_time", "boundary_confirmed": False},
                             "disabled": {"freeze": {"on": reason, "off": reason}}}
    scenario.open()
    rendered = page.locator("#world_freeze")
    expect(rendered, "C1 新版冻结规则只能标为只读观测").to_have_text("开 只读观测")
    expect(rendered).not_to_contain_text("已回读")
    note = page.locator("#world_daylight_note")
    expect(note).to_contain_text("来源 minecraft:advance_time")
    expect(note).to_contain_text("暂不支持")
    for value in ("on", "off"):
        button = scenario.action("freeze", value)
        expect(button).to_be_disabled()
        expect(button).to_have_attribute("title", reason)
    assert not scenario.actions
    scenario.world_status["disabled"] = {"freeze": {}}
    page.locator("#world_refresh").click()
    expect(scenario.action("freeze", "off"), "M3 新版冻结按钮应跟随后端能力").to_be_enabled()
    expect(rendered).to_have_text("开 边界未确认")
    scenario.write("freeze", "off", "gamerule minecraft:advance_time true", True)
    expect(scenario.action("freeze", "off")).to_have_attribute("aria-pressed", "true")
    scenario.write("freeze", "on", "gamerule minecraft:advance_time false", True)
    expect(scenario.action("freeze", "on")).to_have_attribute("aria-pressed", "true")
    assert len(scenario.actions) == 4


def test_direct_heartbeats_before_first_frame(scenario):
    page = scenario.page
    install_world_feed(page)
    scenario.open()
    page.wait_for_function("Boolean(window.worldFeed)")
    badge = page.locator("#world_clock_mode")
    for _ in range(2):
        page.clock.run_for(15000)
        expect(badge, "H1 直连收到心跳须继续等待首个业务帧").to_have_text("正在连接")
        page.evaluate("window.pingWorld()")
    page.evaluate("window.pushWorld(0, 128, true)")
    expect(badge).to_have_text("实时校准")


def test_bridge_waits_for_supported_frame(scenario):
    page = scenario.page
    start = datetime(2026, 12, 9, tzinfo=timezone.utc)
    page.clock.install(time=start)
    page.clock.pause_at(start + timedelta(seconds=1))
    page.route("**/review-bridge", lambda route: route.fulfill(
        content_type="text/html",
        body=f'<iframe style="width:100%;height:800px" name="review_bridge" src="{PAGE_URL}"></iframe>',
    ))
    page.route("**/bridge-sdk.js", lambda route: route.fulfill(content_type="application/javascript", body="""
      window.AstrBotPluginPage = {
        ready: async () => {},
        apiGet: async () => ({ok:false}),
        subscribeSSE: async (_endpoint, handlers, params) => {
          if(params.channel === 'world') window.worldHandlers = handlers;
          handlers.onOpen();
          return params.channel;
        },
        unsubscribeSSE: async () => {},
      };
    """))
    page.goto(PAGE_URL.rsplit("/", 1)[0] + "/review-bridge")
    frame = page.frame(name="review_bridge")
    frame.locator('button.tab[data-page="server"]').click()
    frame.get_by_role("tab", name="世界", exact=True).click()
    frame.wait_for_function("Boolean(window.worldHandlers)")
    badge = frame.locator("#world_clock_mode")
    page.clock.run_for(15000)
    frame.evaluate("window.worldHandlers.onMessage({eventType:'status', parsed:{ok:true}})")
    expect(badge).to_have_text("正在连接")
    page.clock.run_for(10000)
    expect(badge, "H1 桥接没有对应通道首帧须退回轮询").to_have_text("轮询模式")


CASES = {"settings": test_settings_and_empty, "weather": test_weather,
         "permission": test_permissions_remote_and_layout, "lifecycle": test_tab_memory_and_visibility,
         "gamerules": test_compact_settings_and_game_rules, "advanced_gamerules": test_advanced_game_rules,
         "bridge_timeout": test_world_reads_do_not_retry_in_bridge, "clock": test_world_stream_clock,
         "calibration": test_clock_reuses_fresh_calibration, "modern_freeze": test_modern_freeze,
         "direct_heartbeat": test_direct_heartbeats_before_first_frame, "bridge_handshake": test_bridge_waits_for_supported_frame}


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(**UI_LAUNCH_KWARGS)
        for case in sys.argv[1:] or CASES:
            page = browser.new_page(viewport=VIEWPORT, timezone_id="Asia/Shanghai", locale="zh-CN")
            try:
                scenario = Scenario(page)
                CASES[case](scenario)
                assert not scenario.errors, scenario.errors
                print(f"[PASS] 世界页 {case}")
            finally:
                page.close()
        browser.close()


if __name__ == "__main__":
    main()
