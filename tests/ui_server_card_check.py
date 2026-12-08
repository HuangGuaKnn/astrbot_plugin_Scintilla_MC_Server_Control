"""真浏览器核对「实时服务器卡」的四态渲染（v0.25.0 · 硬门禁）。

钉住的是**契约**，不是像素：
  · 四个字段（在线人数 / 游戏内时间 / TPS / 版本与世代）都要在，顺序固定；
  · 每个字段都显示采样来源；
  · 四种状态必须各自可见、措辞来自后端 ``state_label``（前端不许另写一份）；
  · 「回执认不出」必须把服务器原文摊开（``.sc-raw``），不许折叠；
  · 空服不许被说成错误（``#sv_online_tag`` 说「空服」，玩家卡说「当前没有玩家在线」）；
  · 连不上时**卡片仍然要画出来**（版本字段还能看），而不是只弹一句错误；
  · 接口没给 card 的旧形状仍能退回原来的三行 kv（不白屏）。

能红证据：把 index.html 里 ``renderServerCard`` 的 ``f.raw`` 那段删掉 → 本用例红；
把 ``sv_online_tag`` 的空服分支删掉 → 本用例红；把 ``if(r.card)`` 分支删掉 →
四态全红（页面只剩兜底 kv）。

运行：<AstrBot python> tests\\ui_server_card_check.py
"""
from __future__ import annotations

import json
import sys
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import parse_qsl, urljoin, urlsplit

import ui_theme_check as F
from _paths import UI_LAUNCH_KWARGS
from _ui_page import VIEWPORT, fulfill, split_url
from playwright.sync_api import Error, expect, sync_playwright

CAPS = {"known": True, "version": "1.20.6", "raw": "MC 1.20.6 · Forge 50.1.0",
        "source": "detected", "source_label": "服务端文件探测",
        "item_syntax": "components", "item_syntax_source": "detected",
        "supported": True, "support_note": "支持自动命令生成",
        "cutover": "1.20.5", "preflatten_cutover": "1.13", "min_supported": "1.7.10"}


def f(key, label, state, st_label, value, source, note="", raw=None) -> dict:
    d = {"key": key, "label": label, "state": state, "state_label": st_label,
         "value": value, "source": source, "note": note}
    if raw is not None:
        d["raw"] = raw
    return d


def card(overall, overall_label, summary, fields, connected=True) -> dict:
    return {"ok": True, "overall": overall, "overall_label": overall_label, "summary": summary,
            "degraded": overall != "ok", "rcon_connected": connected,
            "sampled_at": "01:50:00", "fields": fields, "legend": []}


ONLINE_OK = f("online", "在线人数", "ok", "正常", "2 / 20", "/list")
DAY_OK = f("daytime", "游戏内时间", "ok", "正常", "06:35", "time query daytime", "593 tick（0 tick = 清晨 06:00）")
TPS_OK = f("tps", "TPS", "ok", "正常", "20.0 / 19.9 / 19.8", "/tps（探针）", "1 分钟 / 5 分钟 / 15 分钟均值")
VER_OK = f("version", "版本与世代", "ok", "正常", "MC 1.20.6 · Forge 50.1.0",
           "服务端文件探测 / 手动声明", "服务端文件探测 · 物品组件世代（1.20.5+）")

CARD_OK = card("ok", "正常", "4 项全部正常", [ONLINE_OK, DAY_OK, TPS_OK, VER_OK])

CARD_EMPTY = card(
    "empty", "空服", "1 项正常 · 空服 1 项 · 该世代不支持 2 项",
    [
        f("online", "在线人数", "empty", "空服", "0 / 20", "/list",
          "服务器当前没有玩家在线 —— 空服是正常状态，不是错误"),
        f("daytime", "游戏内时间", "unsupported", "该世代不支持", "—", "time query daytime",
          "服务端回的是用法文本 —— 这条子命令在该世代不存在", raw="/time <set|add> <value>"),
        f("tps", "TPS", "unsupported", "该世代不支持", "—", "/tps（探针）",
          "服务端回了「命令不存在」（该世代没有这条命令）",
          raw="Unknown command. Try /help for a list of commands"),
        VER_OK,
    ],
)

UNRECOGNIZED_RAW = "Players online (2): Steve, Alex · <span>格式标记</span>"
CARD_UNRECOGNIZED = card(
    "unrecognized", "回执认不出", "3 项正常 · 回执认不出 1 项",
    [
        f("online", "在线人数", "unrecognized", "回执认不出", "—", "/list",
          "回包认不出（没有命中任何已知形态）", raw=UNRECOGNIZED_RAW),
        DAY_OK, TPS_OK, VER_OK,
    ],
)

CARD_UNREACHABLE = card(
    "unreachable", "连不上", "1 项正常 · 连不上 3 项",
    [
        f("online", "在线人数", "unreachable", "连不上", "—", "/list",
          "RCON 连接失败：ConnectionRefusedError: 拒绝连接"),
        f("daytime", "游戏内时间", "unreachable", "连不上", "—", "time query daytime",
          "RCON 连接失败：ConnectionRefusedError: 拒绝连接"),
        f("tps", "TPS", "unreachable", "连不上", "—", "/tps（探针）",
          "RCON 连接失败：ConnectionRefusedError: 拒绝连接"),
        VER_OK,
    ],
    connected=False,
)

#: 旧形状（接口没给 card）：只用来验「兜底不白屏」
LEGACY = {"ok": True, "version": "1.20.1", "daytime": "593",
          "list": {"online": 1, "max": 20, "players": ["Steve"]}, "version_caps": CAPS}


def payload_for(card_obj: dict | None, *, ok: bool = True, error: str = "") -> dict:
    """`/server/status` 的真实形状：卡片挂在 ``card`` 键上，不是整个响应本身。"""
    p = {"ok": ok, "version_caps": CAPS}
    if card_obj is not None:
        p["card"] = card_obj
    if error:
        p["error"] = error
    return p


def check_beta_tag(page):
    """v0.33.1：服务器页必须挂「Beta 实验性页面」明示标签。

    这两个页面还在打磨，标出来是为了让用户知道「撞到问题是预期内的」，
    而不是以为插件坏了。标签被删掉 → 这条红。
    """
    tag = page.locator("#server_beta_tag")
    assert tag.count() == 1, "服务器页应有一个 beta 标签"
    text = tag.inner_text()
    assert "Beta" in text and "实验性" in text, f"标签文案不对：{text!r}"


def check_server_tabs(page) -> None:
    content = {
        "monitor": ("#sv_status", "#sv_events"),
        "world": ("#world_dimensions", "#world_settings", "#world_info"),
        "players": ("#sv_players", "#sv_ban_card"),
        "tools": ("#bc_modes", "#bc_text_color"),
        "audit": ("#sv_audit_card",),
    }
    tabs = page.locator('#page_server button[role="tab"][data-server-tab]')
    assert tabs.evaluate_all("elements => elements.map(tab => tab.dataset.serverTab)") == list(content)
    selected_tab = page.locator('#page_server button[role="tab"][aria-selected="true"]')
    for category, selectors in content.items():
        panel = page.locator(f"#server_panel_{category}")
        for selector in selectors:
            assert panel.locator(selector).count() == 1, f"{selector} 未放在 {category} 分类"
    assert page.locator("#page_settings #srv_color_card").count() == 1, "文本颜色卡应放在设置页"

    def check_selection(selected):
        expect(selected_tab).to_have_count(1)
        expect(selected_tab).to_have_attribute("data-server-tab", selected)
        expect(page.locator('#page_server [role="tabpanel"]:visible')).to_have_count(1)
        expect(page.locator(f"#server_panel_{selected}")).to_be_visible()

    check_selection("monitor")
    tabs.first.press("ArrowRight")
    check_selection("world")
    expect(tabs.nth(1)).to_be_focused()
    tabs.nth(1).press("End")
    check_selection("audit")
    expect(tabs.last).to_be_focused()
    tabs.last.press("ArrowLeft")
    check_selection("tools")
    expect(tabs.nth(3)).to_be_focused()
    tabs.nth(3).press("Home")
    check_selection("monitor")
    expect(tabs.first).to_be_focused()

    tabs.nth(3).click()
    check_selection("tools")
    page.locator('button.tab[data-page="overview"]').click()
    page.locator("#page_overview").get_by_role("button", name="查看全部 →").click()
    check_selection("monitor")
    print("[PASS] 服务器分类默认打开监控，支持键盘切换，概览的最近事件入口返回监控")


def check_monitor_polling(page):
    interval = "10"
    hold_status = False
    held_status = []
    hold_events = False
    held_events = []
    events = [{"type": "join", "player": "Alex", "ts": "08:30:00", "detail": "加入游戏"}]
    payload = payload_for(CARD_OK)

    def route(request):
        nonlocal interval
        endpoint = split_url(request)
        if endpoint == "server/status":
            if hold_status:
                held_status.append(request)
                return
            return fulfill(request, payload)
        if endpoint == "events":
            if hold_events:
                held_events.append(request)
                return
            return fulfill(request, {"ok": True, "events": events})
        if endpoint == "settings":
            settings = F.settings()
            settings["settings"]["server_monitor_poll_seconds"] = interval
            return fulfill(request, settings)
        if endpoint == "settings/save":
            applied = request.request.post_data_json["settings"]
            interval = applied["server_monitor_poll_seconds"]
            return fulfill(request, {"ok": True, "applied": applied})
        return F.route(request)

    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route(F.API_GLOB, route)
    start = datetime(2026, 11, 21, tzinfo=timezone.utc)
    page.clock.install(time=start)
    page.clock.pause_at(start + timedelta(seconds=1))
    page.add_init_script("""(() => {
        window.monitorRequests = [];
        window.monitorReplies = [];
        window.monitorReadSequence = 0;
        const original = window.fetch.bind(window);
        window.fetch = (url, options) => {
            const endpoint = String(url).split("/page/")[1]?.split("?")[0];
            if (["server/status", "events", "player/bans", "player/audit"].includes(endpoint)) {
                window.monitorRequests.push([endpoint, Date.now()]);
            }
            const sequence = ++window.monitorReadSequence;
            const monitoring = document.querySelector("#page_server.active") &&
                !document.getElementById("server_panel_monitor").hidden;
            return original(url, options).then(response => {
                if (["server/status", "events"].includes(endpoint)) {
                    const json = response.json.bind(response);
                    response.json = () => json().then(value => {
                        window.monitorReplies.push([
                            endpoint, value?.card?.overall || value?.events?.[0]?.detail, sequence, Boolean(monitoring)
                        ]);
                        return value;
                    });
                }
                return response;
            });
        };
    })()""")
    page.goto(F.PAGE_URL)
    server = page.locator('button.tab[data-page="server"]')
    server.click()
    expect(page.locator("#sv_status .sc-head")).to_contain_text("正常")
    expect(page.locator("#sv_events")).to_contain_text("加入游戏")
    expect(page.locator("#sv_refresh")).to_be_enabled()

    def requests():
        return page.evaluate("window.monitorRequests.map(([name]) => name)")

    poll_jump = page.locator("#sv_poll_jump")

    def return_to_monitor(button):
        previous_read = page.evaluate("window.monitorReadSequence")
        button.click()
        expect(page.locator("#sv_stream_mode")).to_have_text("轮询模式")
        expect(poll_jump).to_be_visible()
        page.wait_for_function("""previous => ["events", "server/status"].every(endpoint =>
            window.monitorReplies.some(([name, , sequence, monitoring]) =>
                name === endpoint && sequence > previous && monitoring))""", arg=previous_read)

    page.evaluate("window.monitorRequests = []")
    page.clock.run_for(9999)
    assert requests() == [], "默认档位应等待完整 10 秒"
    events[0]["detail"] = "自动刷新后的事件"
    payload = payload_for(CARD_EMPTY)
    page.clock.run_for(1)
    expect(page.locator("#sv_status .sc-head")).to_contain_text("空服")
    expect(page.locator("#sv_events")).to_contain_text("自动刷新后的事件")
    assert sorted(requests()) == ["events", "server/status"], "自动刷新只读监控数据"

    page.locator("#server_tab_players").click()
    expect(page.locator("#sv_players_refresh")).to_be_enabled()
    page.evaluate("window.monitorRequests = []")
    page.clock.run_for(30000)
    assert requests() == [], "切出监控应停止轮询"
    return_to_monitor(page.locator("#server_tab_monitor"))
    with page.expect_response("**/page/settings"):
        poll_jump.press("Enter")
    page.clock.run_for(40)
    select = page.locator("#cfg_monitor_poll")
    expect(select).to_be_focused()
    assert page.locator("#card_console_poll").evaluate(
        'card => !!card.previousElementSibling?.querySelector("#cfg_feedback_name")'
    ), "页面刷新应与反馈署名并排"
    select.select_option("5")
    save = page.locator("#btn_save_cfg_top")
    save.click()
    expect(save).to_be_enabled()
    assert interval == "5"

    return_to_monitor(server)
    expect(poll_jump).to_have_text("每 5 秒刷新")
    expect(page.locator("#sv_refresh")).to_be_enabled()
    page.evaluate("window.monitorRequests = []")
    hold_status = True
    hold_events = True
    page.clock.run_for(4999)
    assert requests() == [], "应按新保存的间隔刷新"
    page.clock.run_for(1)
    page.wait_for_function('window.monitorRequests.some(([name]) => name === "server/status")')
    page.clock.run_for(20000)
    assert requests().count("server/status") == 1, "慢请求尚未返回时不应堆叠自动刷新"
    page.locator("#sv_refresh").click()
    assert requests().count("server/status") == 1, "手动刷新应复用进行中的状态请求"

    hold_status = False
    page.evaluate("""() => {
        window.monitorReplies = [];
        window.monitorRenders = 0;
        for (const id of ["sv_status", "sv_events"]) {
            new MutationObserver(() => ++window.monitorRenders).observe(document.getElementById(id),
                {childList:true, subtree:true, characterData:true});
        }
    }""")
    page.locator("#server_tab_players").click()
    assert requests().count("server/status") == 2, "玩家页应发起当前世代的状态查询"
    assert len(held_status) == len(held_events) == 1
    fulfill(held_status.pop(), payload_for(CARD_UNREACHABLE))
    fulfill(held_events.pop(), {"ok": True, "events": [{**events[0], "detail": "已经离开的旧请求"}]})
    expect(page.locator("#sv_refresh")).to_be_enabled()
    page.wait_for_function("""() => {
        const replies = window.monitorReplies;
        return replies.some(([name, mark]) => name === "server/status" && mark === "unreachable") &&
            replies.some(([name, mark]) => name === "events" && mark === "已经离开的旧请求");
    }""")
    assert page.evaluate("window.monitorRenders") == 0, "H1 切页后的在飞响应不得重绘隐藏监控"

    hold_status = hold_events = False
    events[0]["detail"] = "切回后立即刷新"
    page.evaluate("window.monitorRequests = []")
    page.locator("#server_tab_monitor").click()
    expect(page.locator("#sv_status .sc-head")).to_contain_text("空服")
    expect(page.locator("#sv_events")).to_contain_text("切回后立即刷新")
    assert sorted(requests()) == ["events", "server/status"], "切回监控时应立即采样一次"

    page.evaluate("""() => {
        Object.defineProperty(document, "hidden", {configurable:true, value:true});
        document.dispatchEvent(new Event("visibilitychange"));
    }""")
    page.evaluate("window.monitorRequests = []")
    page.clock.run_for(30000)
    assert requests() == [], "浏览器页签进入后台后应停止轮询"
    events[0]["detail"] = "恢复前台后刷新"
    page.evaluate("""() => {
        Object.defineProperty(document, "hidden", {configurable:true, value:false});
        document.dispatchEvent(new Event("visibilitychange"));
    }""")
    expect(page.locator("#sv_events")).to_contain_text("恢复前台后刷新")
    assert sorted(requests()) == ["events", "server/status"], "回到前台后应恢复监控刷新"
    assert not errors, errors
    print("[PASS] 监控按保存间隔刷新状态与事件，切页与后台暂停，慢请求不堆叠")


def check_monitor_stream(page):
    held_status = []
    hold_status = False
    status_payload = payload_for(CARD_EMPTY)
    errors = []

    def route(request):
        if split_url(request) == "server/status":
            if hold_status:
                held_status.append(request)
                return
            return fulfill(request, status_payload)
        if split_url(request) == "player/bans":
            return fulfill(request, {"ok": False, "authorized": False})
        return F.route(request)

    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route(F.API_GLOB, route)
    start = datetime(2026, 12, 6, tzinfo=timezone.utc)
    page.clock.install(time=start)
    page.clock.pause_at(start + timedelta(seconds=1))
    page.add_init_script(r"""(() => {
        const request = window.fetch.bind(window), encoder = new TextEncoder();
        window.streamRequests = [];
        window.streamAborts = [];
        window.streams = new Map();
        window.statusReads = window.statusReplies = 0;
        window.sendStreamFrame = (id, payload) => {
            const controller = window.streams.get(id);
            const bytes = encoder.encode("event: status\r\ndata: " + JSON.stringify(payload) + "\r\n\r\n");
            const cut = Math.floor(bytes.length / 2);
            controller.enqueue(bytes.slice(0, cut));
            controller.enqueue(bytes.slice(cut));
        };
        window.fetch = (url, options) => {
            const endpoint = new URL(url, location.href).pathname.split("/page/")[1];
            if (endpoint === "server/stream") {
                const id = window.streamRequests.push({url, credentials: options.credentials,
                                                       authorization: new Headers(options.headers).get("Authorization")}) - 1;
                options.signal.addEventListener("abort", () => {
                    window.streamAborts.push(id);
                    const controller = window.streams.get(id);
                    if (controller) {
                        window.streams.delete(id);
                        controller.close();
                    }
                }, {once:true});
                if (id === 0) return Promise.resolve(new Response("", {status:401}));
                const stream = new ReadableStream({start(controller) { window.streams.set(id, controller); }});
                return Promise.resolve(new Response(stream, {headers:{"Content-Type":"text/event-stream"}}));
            }
            if (endpoint === "server/status") {
                ++window.statusReads;
                return request(url, options).then(response => {
                    const json = response.json.bind(response);
                    response.json = () => json().then(payload => { ++window.statusReplies; return payload; });
                    return response;
                });
            }
            return request(url, options);
        };
    })()""")
    page.goto(F.PAGE_URL)
    assert page.evaluate("window.streamRequests.length") == 0, "离开监控时不得订阅推送"
    page.locator('button.tab[data-page="server"]').click()
    page.wait_for_function("window.streamAborts.length === 1")
    badge = page.locator("#sv_stream_mode")
    assert badge.inner_text() == "轮询模式 · 推送未授权", "S4 推送不可用时应降级轮询并提示认证失败"

    def assert_requests_safe():
        for request in page.evaluate("window.streamRequests"):
            url = urlsplit(request["url"])
            assert url.query == "channel=metrics" and not url.fragment, "S9 推送 URL 只允许指标通道参数"
            assert request["credentials"] == "same-origin" and request["authorization"] is None, \
                "S9 直连推送无桌面会话时只使用同源 cookie"

    assert_requests_safe()
    expect(page.locator("#sv_status .sc-head")).to_contain_text("空服")
    page.clock.run_for(10000)
    page.wait_for_function("window.statusReplies === 2")

    def send_sample(id_, *, stale=False):
        page.wait_for_function("id => window.streams.has(id)", arg=id_)
        sampled_at = page.evaluate("Math.floor(Date.now() / 1000)") - (45 if stale else 0)
        page.evaluate("([id, payload]) => window.sendStreamFrame(id, payload)",
                      arg=[id_, {**payload_for(CARD_OK), "stale": stale, "sampled_at": sampled_at,
                                  "list": {"online": 1, "max": 20, "players": ["OldPlayer"]}}])
        expect(badge).to_have_text("实时推送")

    def disconnect(id_):
        page.evaluate("""id => {
            window.streams.get(id).close();
            window.streams.delete(id);
        }""", arg=id_)

    page.clock.run_for(5000)
    send_sample(1)
    expect(page.locator("#sv_status .sc-head")).to_contain_text("正常")
    expect(page.locator("#sv_poll_jump")).to_be_hidden()
    page.locator("#sv_refresh").click()
    page.clock.run_for(20000)
    page.evaluate(r"""() => window.streams.get(1).enqueue(new TextEncoder().encode(": ping\n\n"))""")
    page.clock.run_for(8000)
    expect(badge).to_have_text("实时推送")
    assert page.evaluate("window.statusReads") == 2, "推送恢复后不得继续轮询状态"

    disconnect(1)
    expect(badge).to_have_text("正在重连")
    page.clock.run_for(1500)
    send_sample(2)
    disconnect(2)
    expect(badge).to_have_text("正在重连")
    page.clock.run_for(1500)
    page.wait_for_function("window.streams.has(3)")
    hold_status = True
    disconnect(3)
    expect(badge).to_have_text("轮询模式")
    page.wait_for_function("window.statusReads === 3")

    page.clock.run_for(15000)
    send_sample(4, stale=True)
    expect(page.locator("#sv_stream_stale")).to_have_text("数据已过期 · 上次采样距今 45 秒")
    expect(page.locator("#sv_status .sc-head")).to_contain_text("正常")
    fulfill(held_status.pop(), payload_for(CARD_EMPTY))
    page.wait_for_function("window.statusReplies === 3")
    expect(page.locator("#sv_status .sc-head")).to_contain_text("正常")
    assert_requests_safe()

    page.evaluate("""() => {
        Object.defineProperty(document, "hidden", {configurable:true, value:true});
        document.dispatchEvent(new Event("visibilitychange"));
    }""")
    page.clock.run_for(30000)
    assert page.evaluate("window.streamAborts.includes(4) && window.streamRequests.length === 5"), \
        "后台应结束推送，且不重连"
    page.evaluate("""() => {
        Object.defineProperty(document, "hidden", {configurable:true, value:false});
        document.dispatchEvent(new Event("visibilitychange"));
    }""")
    send_sample(5)
    expect(page.locator("#sv_stream_stale")).to_be_hidden()
    page.evaluate('window.dispatchEvent(new PageTransitionEvent("pagehide", {persisted:true}))')
    page.clock.run_for(30000)
    assert page.evaluate("window.streamAborts.includes(5) && window.streamRequests.length === 6"), \
        "pagehide 应结束推送，且不重连"

    page.evaluate('window.dispatchEvent(new PageTransitionEvent("pageshow", {persisted:true}))')
    send_sample(6)
    hold_status = False
    status_payload = {**payload_for(CARD_OK), "list": {"online": 1, "max": 20, "players": ["FreshPlayer"]}}
    page.locator("#server_tab_players").click()
    expect(page.locator("#sv_players .ply")).to_have_text("FreshPlayer", timeout=2500)
    assert not errors, errors
    print("[PASS] 监控推送按帧更新，401 与连续断连自动回退，恢复时停止状态轮询，URL 无 token")


def check_monitor_desktop_auth(page):
    token = "fixture-desktop-dashboard-session"
    received = []
    outcome = "accepted"
    sample = payload_for({**CARD_OK, "overall_label": "桌面推送样本"})

    def route(request):
        endpoint = split_url(request)
        if endpoint not in ("server/stream", "server/stream-redirected"):
            return F.route(request)
        http = request.request
        authorization = http.header_value("authorization")
        received.append((endpoint, urlsplit(http.url).query, http.header_value("cookie"),
                         http.header_value("referer"), authorization))
        if endpoint == "server/stream" and authorization == f"Bearer {token}":
            if outcome == "accepted":
                return request.fulfill(status=200, content_type="text/event-stream",
                                       body=f"event: status\ndata: {json.dumps(sample)}\n\n")
            if outcome == "redirected":
                return request.fulfill(status=302, headers={"Location": http.url.split("?", 1)[0] + "-redirected"})
        return request.fulfill(status=401, content_type="application/json", body='{"ok":false}')

    page.route(F.API_GLOB, route)
    page.add_init_script(f'localStorage.setItem("token", {json.dumps(token)});')
    start = datetime(2026, 12, 8, tzinfo=timezone.utc)
    page.clock.install(time=start)
    page.clock.pause_at(start + timedelta(seconds=1))
    page_url = F.PAGE_URL + "?asset_token=fixture-irrelevant-page-token"
    expected = [("server/stream", "channel=metrics", None, None, None),
                ("server/stream", "channel=metrics", None, None, f"Bearer {token}")]

    page.goto(page_url)
    page.locator('button.tab[data-page="server"]').click()
    expect(page.locator("#sv_status .sc-head"), "S10 首次 401 后须用桌面会话取到推送").to_contain_text(
        "桌面推送样本", timeout=4000)
    assert received == expected, "S10 桌面端仅补发 Authorization，查询只带通道且无 Referer"

    for outcome, label in (("rejected", "轮询模式 · 推送未授权"), ("redirected", "轮询模式")):
        received.clear()
        page.reload()
        page.locator('button.tab[data-page="server"]').click()
        expect(page.locator("#sv_stream_mode")).to_have_text(label)
        assert received == expected, "S10 补发失败后须回退轮询，且不能继续补发或跟随重定向"
    print("[PASS] 桌面会话在无 cookie 时补发一次，同源 URL 仅带指标通道，拒绝和重定向均回退")


def check_monitor_bridge(page):
    parent = urljoin(F.PAGE_URL, "/monitor-bridge-fixture")
    page.route(parent, lambda route: route.fulfill(
        content_type="text/html",
        body=f'<iframe sandbox="allow-scripts" name="monitor_bridge" src="{escape(F.PAGE_URL, quote=True)}"></iframe>',
    ))
    fixtures = {
        "page/overview": F.overview(),
        "page/settings": F.settings(),
        "page/events": {"ok": True, "events": []},
    }
    page.add_init_script("""(fixtures => {
        if (window === window.top) return;
        window.bridgeReads = [];
        window.bridgeStreams = [];
        window.bridgeUnsubscribed = [];
        window.AstrBotPluginPage = {
            getContext: () => ({isDark: true}),
            ready: async () => {},
            apiGet: async endpoint => {
                window.bridgeReads.push(endpoint);
                return fixtures[endpoint] || {ok: false};
            },
            subscribeSSE: async (endpoint, handlers, params) => {
                const id = window.bridgeStreams.push({endpoint, params, handlers});
                handlers.onOpen();
                return id;
            },
            unsubscribeSSE: async id => { window.bridgeUnsubscribed.push(id); },
        };
    })(""" + json.dumps(fixtures) + ")")
    start = datetime(2026, 12, 6, tzinfo=timezone.utc)
    page.clock.install(time=start)
    page.clock.pause_at(start + timedelta(seconds=1))
    page.goto(parent)
    frame = page.frame(name="monitor_bridge")
    assert frame is not None
    frame.locator('button.tab[data-page="server"]').click()
    frame.wait_for_function("window.bridgeStreams.length === 1")
    assert frame.evaluate("""() => {
        const [{endpoint, params}] = window.bridgeStreams;
        return endpoint === "page/server/stream" && params.channel === "metrics" && Object.keys(params).length === 1;
    }"""), "S9 桥接订阅端点只允许指标通道参数"

    # 真父页会消费 : ping 注释，iframe 看不到心跳。
    page.clock.run_for(31000)
    badge = frame.locator("#sv_stream_mode")
    expect(badge).to_have_text("正在连接")
    frame.evaluate("""payload => window.bridgeStreams[0].handlers.onMessage({eventType:"status", parsed:payload})""",
                   arg=payload_for(CARD_OK))
    expect(badge).to_have_text("实时推送")
    page.clock.run_for(31000)
    expect(badge).to_have_text("实时推送")
    assert frame.evaluate('!window.bridgeReads.includes("page/server/status")')
    frame.evaluate("window.bridgeStreams[0].handlers.onClose()")
    expect(badge).to_have_text("正在重连")
    page.clock.run_for(1500)
    frame.wait_for_function("window.bridgeStreams.length === 2")
    frame.evaluate('window.dispatchEvent(new PageTransitionEvent("pagehide", {persisted:true}))')
    frame.wait_for_function("window.bridgeUnsubscribed.includes(2)")
    print("[PASS] sandbox 桥接订阅指标通道，父页消费心跳时不误降级，关闭后重连和退订")


def check_console_chat_streams(page):
    polls = []

    def route(request):
        endpoint = split_url(request)
        if endpoint == "settings/console-log":
            return fulfill(request, {"ok": True, "interval": 1500})
        if endpoint in ("console/log", "events/chat"):
            polls.append((endpoint, dict(parse_qsl(urlsplit(request.request.url).query))))
            if endpoint == "console/log":
                return fulfill(request, {"ok": True, "state": "ok", "state_label": "正常", "reset": False,
                                         "lines": ["轮询期间日志"], "cursor": "console-poll"})
            return fulfill(request, {"ok": True, "reset": False, "cursor": "chat-poll", "lines": [
                {"ts": "12:00:05", "type": "chat", "player": "Alex", "detail": "轮询期间对话"},
            ]})
        return F.route(request)

    page.route(F.API_GLOB, route)
    start = datetime(2026, 12, 8, tzinfo=timezone.utc)
    page.clock.install(time=start)
    page.clock.pause_at(start + timedelta(seconds=1))
    page.add_init_script(r"""(() => {
        const fetchOriginal = window.fetch.bind(window), encoder = new TextEncoder();
        window.feedRequests = [];
        window.feedControllers = new Map();
        window.failFeed = false;
        window.feedAbort = [];
        window.feedClose = id => {
            window.feedControllers.get(id).close();
            window.feedControllers.delete(id);
        };
        window.feedFrame = ([id, type, payload]) => window.feedControllers.get(id).enqueue(
            encoder.encode("event: " + type + "\ndata: " + JSON.stringify(payload) + "\n\n")
        );
        window.fetch = (url, options) => {
            const u = new URL(url, location.href);
            if (!u.pathname.endsWith("/server/stream")) return fetchOriginal(url, options);
            const channel = u.searchParams.get("channel");
            if (channel !== "console_log" && channel !== "chat") return fetchOriginal(url, options);
            const id = window.feedRequests.push(Object.fromEntries(u.searchParams)) - 1;
            if (window.failFeed) return Promise.resolve(new Response("", {status:503}));
            const stream = new ReadableStream({start(c) { window.feedControllers.set(id, c); }});
            options.signal.addEventListener("abort", () => {
                window.feedAbort.push(id);
                if (window.feedControllers.has(id)) window.feedClose(id);
            }, {once:true});
            return Promise.resolve(new Response(stream, {headers:{"Content-Type":"text/event-stream"}}));
        };
    })()""")
    page.goto(F.PAGE_URL)
    console_tab = page.locator('button.tab[data-page="console"]')
    overview_tab = page.locator('button.tab[data-page="overview"]')
    server_tab = page.locator('button.tab[data-page="server"]')
    tools_tab = page.locator("#server_tab_tools")
    console_badge = page.locator("#console_stream_mode")
    chat_badge = page.locator("#sv_chat_stream_mode")
    log = page.locator("#console_log_lines")
    chat = page.locator("#sv_chat .server-chat-row p")

    def request_at(idx):
        page.wait_for_function("id => id < window.feedRequests.length", arg=idx)
        return page.evaluate("id => window.feedRequests[id]", idx)

    def frame(idx, channel, cursor, lines, **metadata):
        payload = {"ok": True, "state": "ok", "state_label": "正常", "reset": False,
                   "cursor": cursor, "lines": lines, **metadata}
        page.evaluate("window.feedFrame", [idx, channel, payload])

    assert page.evaluate("window.feedRequests") == [], "M3 非活跃聊天与终端不能订阅"
    console_tab.click()
    assert request_at(0) == {"channel": "console_log"}
    frame(0, "chat", "wrong", ["未知通道内容"])
    frame(0, "console_log", "c0", [f"已有日志 {i}" for i in range(80)], reset=True)
    expect(log).to_contain_text("已有日志 79")
    expect(console_badge).to_have_text("实时推送")
    at = log.evaluate("log => (log.scrollTop = 20)")
    frame(0, "console_log", "c1", ["刚追加的日志"])
    expect(log).to_contain_text("刚追加的日志")
    assert log.evaluate("log => log.scrollTop") == at, "L1 上滚时新日志不能把位置跳到底端"
    assert "未知通道内容" not in log.text_content(), "未知 SSE 事件必须忽略"

    page.evaluate("window.feedClose(0)")
    expect(console_badge).to_have_text("正在重连")
    page.clock.run_for(1500)
    assert request_at(1) == {"channel": "console_log", "cursor": "c1"}, "L2 重连必须携带末次日志游标"
    missed = [f"断开期间日志 {i:02d}" for i in range(50)]
    frame(1, "console_log", "c2", missed)
    frame(1, "console_log", "c2", missed)
    frame(1, "console_log", "c3", [f"后续批次 {i:03d}" for i in range(200)], truncated=True)
    expect(log).to_contain_text("后续批次 199")
    assert [line for line in log.text_content().splitlines() if line.startswith("断开期间")] == missed, \
        "L2 掉线期间的 50 行必须按序收到一次"
    detail = page.locator("#console_log_detail")
    assert "已截断" in detail.inner_text(), "L4 终端必须显示已截断"
    frame(1, "console_log", "c3", [], note="下一次没有新行")
    expect(detail).to_contain_text("下一次没有新行")
    assert "已截断" in detail.inner_text(), "L4 无新行的推送不得抹掉截断提示"
    assert polls == [], "正常推送时终端不得轮询"

    server_tab.click()
    assert page.evaluate("window.feedAbort.includes(1)"), "L3 离开终端页必须关闭推送"
    assert page.evaluate("window.feedRequests.length") == 2, "M3 未激活聊天不能订阅"
    tools_tab.click()
    assert request_at(2) == {"channel": "chat"}
    earlier = {"ts": "12:00:01", "type": "chat", "player": "Alex", "detail": "第一条对话"}
    frame(2, "chat", "m1", [earlier], reset=True)
    expect(chat).to_have_text(["第一条对话"])
    expect(chat_badge).to_have_text("实时推送")
    page.evaluate("window.feedClose(2)")
    expect(chat_badge).to_have_text("正在重连")
    page.clock.run_for(1500)
    assert request_at(3) == {"channel": "chat", "cursor": "m1"}, "M2 重连必须携带末次聊天游标"
    late = {**earlier, "ts": "12:00:02", "detail": "断开期间对话"}
    tail = {**earlier, "ts": "12:00:03", "detail": "最新对话"}
    frame(3, "chat", "m2", [late])
    frame(3, "chat", "m2", [late])
    frame(3, "chat", "m3", [tail])
    expect(chat, "M2 补发的对话只显示一份").to_have_text(["第一条对话", "断开期间对话", "最新对话"])
    assert polls == [], "正常推送时聊天不得轮询"
    overview_tab.click()
    assert page.evaluate("window.feedAbort.includes(3)"), "M3 离开聊天页必须关闭推送"

    page.evaluate("window.failFeed = true")
    console_tab.click()
    assert request_at(4) == {"channel": "console_log", "cursor": "c3"}, "L3 切回终端页必须续传"
    expect(console_badge).to_have_text("轮询模式")
    expect(log).to_contain_text("轮询期间日志")
    assert polls[-1] == ("console/log", {"incremental": "1", "cursor": "c3"})
    server_tab.click()
    assert request_at(5) == {"channel": "chat", "cursor": "m3"}
    expect(chat_badge).to_have_text("轮询模式")
    expect(chat.last).to_have_text("轮询期间对话")
    assert polls[-1] == ("events/chat", {"incremental": "1", "cursor": "m3"})

    page.evaluate("window.failFeed = false")
    console_tab.click()
    assert request_at(6) == {"channel": "console_log", "cursor": "console-poll"}
    for _ in range(3):
        frame(6, "status", "ignored", [])
        page.clock.run_for(8000)
        expect(console_badge).to_have_text("正在连接")
    page.clock.run_for(1000)
    expect(console_badge, "旧服务器只发送 status 时，终端须结束握手等待并降级").to_have_text("轮询模式")
    print("[PASS] 终端和聊天真实浏览器推送、断流游标续传、切页退订、截断提示及增量轮询兜底")


def check_page_lifecycle(page):
    started = []
    warnings = []
    errors = []
    held_actions = []
    page.on("console", lambda message: warnings.append(message.text) if message.type == "warning" else None)
    page.on("pageerror", lambda error: errors.append(str(error)))

    def route(request):
        endpoint = split_url(request)
        started.append(endpoint)
        if endpoint == "console/execute":
            # 保持请求在飞，直到 pagehide 用 AbortController 取消。
            held_actions.append(request)
            return
        if endpoint == "server/status":
            return fulfill(request, payload_for(CARD_OK))
        if endpoint == "settings/console-log":
            return fulfill(request, {"ok": True, "interval": 5000})
        if endpoint == "console/log":
            return fulfill(request, {"ok": True, "state": "ok", "lines": ["正常日志"]})
        if endpoint == "events/chat":
            return fulfill(request, {"ok": True, "events": []})
        return F.route(request)

    page.add_init_script("""(() => {
        window.lifecycleAborts = [];
        window.pollTimers = new Map();
        const callbacks = new Set(["refreshServerMonitor", "pollServerChat", "pollConsoleLog"]);
        const timeout = window.setTimeout.bind(window), clear = window.clearTimeout.bind(window);
        window.setTimeout = (fn, delay, ...args) => {
            if (!callbacks.has(fn?.name)) return timeout(fn, delay, ...args);
            const id = timeout(() => { window.pollTimers.delete(id); fn(...args); }, delay);
            window.pollTimers.set(id, fn.name);
            return id;
        };
        window.clearTimeout = id => { window.pollTimers.delete(id); clear(id); };
        const fetch = window.fetch.bind(window);
        window.fetch = (url, options) => {
            if (String(url).endsWith("/console/execute")) {
                options.signal?.addEventListener("abort", () => window.lifecycleAborts.push("console/execute"));
            }
            return fetch(url, options);
        };
    })()""")
    page.route(F.API_GLOB, route)
    page.goto(F.PAGE_URL)
    page.locator('button.tab[data-page="server"]').click()

    def wait_timer(name):
        page.wait_for_function("name => Array.from(window.pollTimers.values()).includes(name)", arg=name)

    def leave():
        before = warnings[:]
        page.evaluate("""() => {
            window.dispatchEvent(new PageTransitionEvent("pagehide", {persisted:true}));
            document.dispatchEvent(new Event("visibilitychange"));
            window.dispatchEvent(new PageTransitionEvent("pagehide", {persisted:true}));
        }""")
        assert page.evaluate("window.pollTimers.size") == 0, "H2 pagehide 须清空轮询定时器"
        assert warnings == before and not errors, (warnings, errors)

    def restore(timer):
        page.evaluate("""() => {
            window.dispatchEvent(new PageTransitionEvent("pageshow", {persisted:true}));
            window.dispatchEvent(new PageTransitionEvent("pageshow", {persisted:true}));
        }""")
        wait_timer(timer)
        assert page.evaluate("window.pollTimers.size") == 1

    for tab, timer in ((None, "refreshServerMonitor"), ("#server_tab_tools", "pollServerChat")):
        if tab:
            page.locator(tab).click()
        wait_timer(timer)
        leave()
        restore(timer)

    page.locator('button.tab[data-page="console"]').click()
    wait_timer("pollConsoleLog")
    page.locator("#console_command").fill("list")
    with page.expect_request(lambda request: request.url.endswith("/console/execute")):
        page.locator("#console_execute").click()
    try:
        leave()
        assert page.evaluate("window.lifecycleAborts") == ["console/execute"], "H2 在飞 fetch 须取消且只取消一次"
        expect(page.locator("#console_feedback")).to_contain_text("页面已离开，操作是否已执行尚未确认")
        restore("pollConsoleLog")
    finally:
        for request in held_actions:
            with suppress(Error):
                request.abort()
    assert started.count("console/execute") == 1, "离开和恢复均不得重发操作"
    assert not errors, errors
    print("[PASS] pagehide 取消在飞请求、停止轮询，pageshow 恢复当前面板")


def check_tps_mspt_pairs(page, show) -> None:
    cases = (
        (
            {**f("tps", "TPS", "ok", "正常", "20.0/7.0 ms", "/forge tps",
                 "全服汇总 TPS（Overall） · MSPT 平均 tick 耗时"),
             "tps_source": "/forge tps", "mspt_source": "/forge tps"},
            "/forge tps",
        ),
        (
            {**f("tps", "TPS", "ok", "正常", "20.0/99.0 ms", "/tps",
                 "TPS 1 分钟 20.0 · 5 分钟 19.9 · 15 分钟 19.8 · MSPT 1 分钟均值 · MSPT 高于 50 ms"),
             "tps_source": "/tps", "mspt_source": "/mspt", "mspt_high": True},
            "TPS /tps · MSPT /mspt",
        ),
        (
            {**f("tps", "TPS", "ok", "正常", "20.0/—", "/tps",
                 "TPS 1 分钟 20.0 · 5 分钟 19.9 · 15 分钟 19.8 · /mspt 补跳失败"),
             "tps_source": "/tps"},
            "/tps",
        ),
        (
            {**f("tps", "TPS", "ok", "正常", "—/1.7 ms", "/tick query", "TPS 暂无读数 · MSPT 约 5 秒样本"),
             "mspt_source": "/tick query"},
            "/tick query",
        ),
        (
            f("tps", "TPS", "unsupported", "该世代不支持", "—/—", "/tps",
              "该世代不支持 TPS 查询。已试：/tps、/forge tps、/mspt、/tick query"),
            "/tps",
        ),
    )
    tps = page.locator('#sv_status .sc-row[data-key="tps"]')
    for field, expected_source in cases:
        show(payload_for(card("ok", "正常", "服务器状态", [ONLINE_OK, DAY_OK, field, VER_OK])),
             '#sv_status .sc-row[data-key="tps"]')
        expect(tps.locator(".sc-val"), "监控 TPS/MSPT 必须保持后端成对主值").to_have_text(field["value"])
        expect(tps.locator(".sc-k b")).to_have_text("TPS/MSPT")
        expect(tps.locator(".sc-src"), "监控 TPS/MSPT 必须分别标明不同命令来源").to_have_text(expected_source)
        expect(tps.locator(".sc-note")).to_have_text(field["note"])
        expect(tps.locator(".badge")).to_have_text(field["state_label"])
        assert tps.evaluate("node => node.hasAttribute('data-mspt-high')") is field.get("mspt_high", False), \
            "监控 MSPT 高负载须有独立强调"


def main() -> None:
    state = {"payload": {**LEGACY, "version_caps": CAPS}}

    def route(route_obj):
        endpoint = route_obj.request.url.split("/page/", 1)[-1].split("?")[0]
        if endpoint == "server/status":
            route_obj.fulfill(status=200, content_type="application/json",
                              body=json.dumps(state["payload"], ensure_ascii=False))
            return
        F.route(route_obj)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(**UI_LAUNCH_KWARGS)
        page = browser.new_page(viewport=VIEWPORT)
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route(F.API_GLOB, route)
        page.goto(F.PAGE_URL)
        page.locator('button.tab[data-page="server"]').click()
        check_server_tabs(page)
        check_beta_tag(page)
        monitor_tab = page.locator('[data-server-tab="monitor"]')
        players_tab = page.locator('[data-server-tab="players"]')

        def show(payload: dict, wait_selector: str) -> None:
            state["payload"] = payload
            page.locator("#sv_refresh").click()
            page.locator(wait_selector).wait_for(timeout=8000)

        def row(key: str):
            return page.locator(f'#sv_status .sc-row[data-key="{key}"]')

        def badge(key: str) -> str:
            return row(key).locator(".badge").inner_text().strip()

        # ---- 1) 全正常：四字段齐全、顺序固定、来源可见、无原文块 ----
        show(payload_for(CARD_OK),
             '#sv_status .sc-row[data-key="online"][data-state="ok"]')
        keys = page.locator("#sv_status .sc-row").evaluate_all(
            "els => els.map(e => e.dataset.key)")
        assert keys == ["online", "daytime", "tps", "version"], f"字段顺序不对：{keys}"
        assert page.locator("#sv_status .sc-head").inner_text().strip().startswith("正常"), \
            page.locator("#sv_status .sc-head").inner_text()
        for key in ("online", "daytime", "tps", "version"):
            assert badge(key) == "正常", f"{key} 应为正常，实际 {badge(key)}"
        assert row("tps").locator(".sc-src").inner_text().strip() == "/tps（探针）", \
            "TPS 字段必须标采样来源"
        assert page.locator("#sv_status .sc-raw").count() == 0, "全正常时不该出现原文块"
        players_tab.click()
        expect(page.locator("#sv_online_tag")).not_to_contain_text("空服")
        monitor_tab.click()

        # ---- 2) 空服 + 该世代不支持：两种状态必须分开说，原文必须摊开 ----
        show(payload_for(CARD_EMPTY),
             '#sv_status .sc-row[data-key="online"][data-state="empty"]')
        assert badge("online") == "空服", badge("online")
        assert "空服" in page.locator("#sv_status .sc-head").inner_text()
        assert badge("daytime") == "该世代不支持", badge("daytime")
        assert badge("tps") == "该世代不支持", badge("tps")
        assert badge("version") == "正常"
        assert page.locator("#sv_status .sc-raw").count() == 2, "不支持的两项都要带原文"
        raws = page.locator("#sv_status .sc-raw").all_inner_texts()
        assert any("/time <set|add> <value>" in t for t in raws), raws
        assert any("Unknown command" in t for t in raws), raws
        players_tab.click()
        expect(page.locator("#sv_online_tag")).to_contain_text("空服")
        expect(page.locator("#sv_players")).to_contain_text("当前没有玩家在线")
        monitor_tab.click()

        # ---- 3) 回执认不出：必须带原文，且不许把「认不出」说成「没人」----
        show(payload_for(CARD_UNRECOGNIZED),
             '#sv_status .sc-row[data-key="online"][data-state="unrecognized"]')
        assert badge("online") == "回执认不出", badge("online")
        assert "回执认不出" in page.locator("#sv_status .sc-head").inner_text()
        raw = page.locator("#sv_status .sc-raw").first
        raw_text = raw.inner_text()
        assert UNRECOGNIZED_RAW in raw_text and raw.locator("span").count() == 0, \
            "监控未识别回执须按纯文本显示"
        players_tab.click()
        expect(page.locator("#sv_players")).to_contain_text("拿不到")
        expect(page.locator("#sv_players")).not_to_contain_text("当前没有玩家在线")
        monitor_tab.click()

        # 同一卡上，0 人在线与 TPS 回包为空使用各自的措辞。
        empty_tps = f("tps", "TPS", "empty", "答案未返回", "—", "/tps",
                      "命令已回应，但答案为空。请在服务端控制台核对该命令")
        show(payload_for(card("empty", "空服", "空服 1 项 · 答案未返回 1 项",
                              [CARD_EMPTY["fields"][0], DAY_OK, empty_tps, VER_OK])),
             '#sv_status .sc-row[data-key="tps"][data-state="empty"]')
        assert badge("online") == "空服"
        assert badge("tps") == "答案未返回"
        expect(row("tps").locator(".sc-note")).to_contain_text("请在服务端控制台")

        forge_tps = f("tps", "TPS", "ok", "正常", "20.0", "/forge tps",
                      "全服汇总 TPS（Overall） · MSPT 7.032 ms",
                      "上一条回执 <span>样本</span>")
        show(payload_for(card("ok", "正常", "4 项全部正常", [ONLINE_OK, DAY_OK, forge_tps, VER_OK])),
             '#sv_status .sc-row[data-key="tps"][data-state="ok"]')
        expect(row("tps").locator(".sc-src")).to_have_text("/forge tps")
        expect(row("tps").locator(".sc-val")).to_have_text("20.0")
        expect(row("tps").locator(".sc-note")).to_contain_text("7.032 ms")
        expect(row("tps").locator(".sc-raw")).to_contain_text("<span>样本</span>")
        assert row("tps").locator(".sc-raw span").count() == 0
        check_tps_mspt_pairs(page, show)

        # ---- 4) 连不上：卡片照样画，版本字段仍可用 ----
        show(payload_for(CARD_UNREACHABLE, ok=False, error="RCON 连接失败：拒绝连接"),
             '#sv_status .sc-row[data-key="online"][data-state="unreachable"]')
        assert page.locator("#sv_status .sc-row").count() == 4, "连不上也要有四个字段"
        for key in ("online", "daytime", "tps"):
            assert badge(key) == "连不上", f"{key} 应为连不上，实际 {badge(key)}"
        assert badge("version") == "正常", "版本字段与 RCON 无关，连不上也得能看"
        assert "拒绝连接" in page.locator("#sv_status").inner_text()

        # ---- 5) 旧形状兜底：没有 card 就退回三行 kv，且不许报错 ----
        show(dict(LEGACY),
             "#sv_status .kv >> nth=0")
        page.wait_for_function(
            "document.querySelectorAll('#sv_status .kv').length === 3", timeout=8000)
        assert page.locator("#sv_status .sc-row").count() == 0, "旧形状不该冒出卡片行"

        assert not errors, f"页面抛错：{errors}"
        check_monitor_polling(browser.new_page(viewport=VIEWPORT, reduced_motion="reduce"))
        check_page_lifecycle(browser.new_page(viewport=VIEWPORT, reduced_motion="reduce"))
        check_monitor_stream(browser.new_page(viewport=VIEWPORT, reduced_motion="reduce"))
        check_monitor_desktop_auth(browser.new_page(viewport=VIEWPORT, reduced_motion="reduce"))
        check_monitor_bridge(browser.new_page(viewport=VIEWPORT, reduced_motion="reduce"))
        check_console_chat_streams(browser.new_page(viewport=VIEWPORT, reduced_motion="reduce"))
        browser.close()

    print("[PASS] 实时服务器卡：四字段齐全、五态分开说、认不出带原文、连不上仍出卡、旧形状可兜底")


if __name__ == "__main__":
    focused = {"stream": check_monitor_stream, "desktop-stream": check_monitor_desktop_auth,
               "feeds-stream": check_console_chat_streams}
    if len(sys.argv) == 2 and sys.argv[1] in focused:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(**UI_LAUNCH_KWARGS)
            focused[sys.argv[1]](browser.new_page(viewport=VIEWPORT, reduced_motion="reduce"))
            browser.close()
    else:
        main()
