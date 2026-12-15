"""v0.21.40 回归：设置页 DOM 结构完整性（真浏览器实跑）。

为什么要有它：
  给设置页加卡片时**多写/少写一个 `</div>`**，会让 `#page_settings` 容器提前闭合 ——
  后面的分组（「外观」/「自动化」）整段掉到容器外面。危害是**静默**的：
    · 页面不报错、控制台无异常、肉眼看到的卡片也都还在；
    · 只是那两段「不属于设置页」，切页签时不会跟着隐藏，设置页看起来少了两截；
    · 首当其冲的是截图脚本 make_docs_images.py（按 .set-sec 的顺序切图，直接 IndexError 崩掉）。
  手工很难发现，所以这里用真浏览器数一遍 .set-sec，并与 HTML 静态出现次数对齐。

覆盖：
  1) 静态：HTML 里 `class="set-sec"` 的出现次数 = 截图脚本 SECTIONS 的长度（切图不会越界）；
  2) 动态：真浏览器里 `#page_settings .set-sec` 数量 = 静态次数（没有掉出容器）；
  3) 动态：设置页六大分组标题按序齐全（连接 / 播报 / 指令 / 工具 / 知识库 / 外观 / 自动化全都在）；
  4) 动态：新增的「检索引擎」下拉真的渲染出来、且两档选项齐全；
  5) 动态：工具总开关的范围说明与重载插件开关，后者从配置回填且能保存。
  6) 动态：页面无 JS 异常（pageerror）。
"""
from __future__ import annotations

import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import ui_theme_check as F  # noqa: E402  复用同一套假后端夹具与驱动补丁

from playwright.sync_api import sync_playwright  # noqa: E402
from _paths import UI_CHANNEL, UI_LAUNCH_KWARGS  # noqa: E402  # 浏览器通道见 _paths（本机 Edge / CI bundled）

HTML = F.PLUGIN / "pages" / "mc_control" / "index.html"
SHOT_TOOL = pathlib.Path(__file__).resolve().parent / "make_docs_images.py"

FAILED: list[str] = []


def check(desc: str, cond: bool, extra: str = "") -> None:
    print(f"  {'✓' if cond else '✗'} {desc}{('  ← ' + str(extra)) if (extra and not cond) else ''}")
    if not cond:
        FAILED.append(desc)


def _settings_route(route) -> None:
    url = route.request.url.split("?", 1)[0]
    if url.endswith("/settings"):
        payload = F.settings()
        payload["settings"]["enable_mc_reload_plugin"] = True
        route.fulfill(json=payload)
    elif url.endswith("/settings/save"):
        route.fulfill(json={"ok": True, "applied": route.request.post_data_json["settings"]})
    else:
        F.route(route)


def check_savebar(pg) -> None:
    # 在滚动吸顶时触发真实的模式提示，再重放成功、长错误和带操作入口的常驻提醒。
    for width in (1920, 1360, 901, 768, 320):
        pg.set_viewport_size({"width": width, "height": 900})
        # 跨过导航换行断点时等待 ResizeObserver 同步吸顶偏移，随后同一帧比对所有消息。
        pg.evaluate("""() => new Promise(done => {
          window.scrollTo(0, 800);
          requestAnimationFrame(() => requestAnimationFrame(done));
        })""")
        failures = pg.evaluate(r"""() => {
          const byId = id => document.getElementById(id);
          const bar = byId('savebar'), save = byId('btn_save_cfg_top'), note = byId('cfg_notice_top');
          const desktop = innerWidth > 900;
          const nav = byId(desktop ? 'settings_nav' : 'settings_jump');
          const start = save.getBoundingClientRect(), height = bar.offsetHeight;
          const errors = [];
          function measure(state) {
            const s = save.getBoundingClientRect(), b = bar.getBoundingClientRect(), n = nav.getBoundingClientRect();
            if (s.x !== start.x || s.y !== start.y || s.width !== start.width || b.right - s.right > 16 ||
                document.elementFromPoint(s.x + s.width/2, s.y + s.height/2) !== save)
              errors.push([state, '按钮位置或命中范围', s.x, s.y, b.right - s.right]);
            if (innerWidth >= 1360 && ['模式','保存中','成功'].includes(state) && bar.offsetHeight !== height)
              errors.push([state, '单行消息改变栏高']);
            for (const msg of [note, byId('cfg_save_warn')]) {
              if (!msg.offsetWidth) continue;
              const r = msg.getBoundingClientRect();
              if (msg.scrollWidth > msg.clientWidth || r.left < b.left || r.right > b.right ||
                  (desktop ? r.right > s.left || r.left < n.right : r.top < Math.max(s.bottom,n.bottom)))
                errors.push([state, '提示越界或遮挡控件', r.x, r.width]);
            }
          }
          measure('初始');
          byId('cfg_remote_rcon_mode').dispatchEvent(new Event('change'));
          if (!note.offsetWidth || !note.textContent.includes('保存全部设置')) errors.push('缺少模式提示');
          measure('模式');
          note.textContent = '保存中…';
          measure('保存中');
          note.textContent = '✓ 已保存 82 项并即时生效（服务器事件转发已关闭）';
          measure('成功');
          note.classList.add('err');
          note.textContent = '保存失败\n' + 'example_path_'.repeat(16);
          measure('错误');
          window.renderSaveWarn([{text:'请补充服务器版本', action:'fill_server_version'}]);
          measure('错误和提醒');
          note.className = 'notice';
          measure('常驻提醒');
          window.clearSaveWarn();
          measure('清空');
          return errors;
        }""")
        check(f"D13 保存提示不应挤动或遮挡右侧按钮 ({width}px)", not failures, str(failures))
    pg.set_viewport_size({"width": 1360, "height": 950})
    pg.evaluate("window.scrollTo(0, 0)")


def check_section_jump(pg) -> None:
    pg.emulate_media(reduced_motion="no-preference")
    result = pg.evaluate("""async () => {
      const next = () => new Promise(requestAnimationFrame);
      const buttons = document.querySelectorAll('#settings_nav button');
      const section = document.querySelectorAll('#page_settings .set-sec')[2];
      const card = section.nextElementSibling;
      const bottom = () => document.querySelector('#savebar').getBoundingClientRect().bottom;
      const y = scrollY;
      const samples = [], started = performance.now();
      buttons[2].click();
      const focus = document.activeElement === section;
      do {
        samples.push([scrollY, buttons[2].hasAttribute('aria-current'), card.matches('.section-arrival')]);
        if (samples.at(-1)[2]) break;
        await next();
      } while (performance.now() - started < 1300);
      const effect = card.getAnimations({subtree:true}).find(a=>a.animationName === 'section-arrive');
      // 起点处保存条尚未吸顶，须在滚动完成后测量实际间隔。
      const gap = section.getBoundingClientRect().top - bottom();
      return {focus, gap, elapsed:performance.now()-started, frames:samples.length,
        intermediate:samples.some(([pos])=>pos > y + 1 && pos < scrollY - 1),
        locked:samples.every(([,active])=>active),
        arrived:samples.at(-1)[2] && Math.abs(gap-12)<=2 && effect?.effect.getTiming().iterations===1 &&
          document.querySelectorAll('.section-arrival').length===1 && getComputedStyle(card,'::before').pointerEvents==='none'};
    }""")
    check("D5 桌面分组跳转后聚焦对应标题", result["focus"])
    check("D29 分组滚动经过中间帧并锁定所选分类", result["intermediate"] and result["locked"], str(result))
    check("D30 到位后仅目标卡片高亮一次", result["arrived"], str(result))
    # 连点两类时第二次要接管。主动滚动后，不能被未执行完的帧拉回原目标。
    stopped = pg.evaluate("""async () => {
      const buttons = document.querySelectorAll('#settings_nav button');
      buttons[0].click();
      buttons[5].click();
      await new Promise(requestAnimationFrame);
      window.dispatchEvent(new WheelEvent("wheel"));
      window.scrollBy(0, -90);
      const y = scrollY;
      await new Promise(resolve=>setTimeout(resolve,450));
      return Math.abs(scrollY-y)<2 && !document.querySelector('.section-arrival');
    }""")
    check("D31 滚轮中断后不能回拉或高亮旧目标", stopped)
    pg.emulate_media(reduced_motion="reduce")
    check("D32 减少动态效果时原地定位并保留静态提示", pg.evaluate("""() => {
        document.querySelectorAll('#settings_nav button')[3].click();
        const title = document.querySelectorAll('#page_settings .set-sec')[3];
        const cards = title.nextElementSibling.querySelectorAll('.card.section-arrival');
        return Math.abs(title.getBoundingClientRect().top - document.querySelector('#savebar').getBoundingClientRect().bottom - 12) <= 2 &&
          cards.length === 2 && [...cards].every(c=>getComputedStyle(c,'::before').animationName==='none');
    }"""))
    pg.emulate_media(reduced_motion="no-preference")


def main() -> int:
    src = HTML.read_text(encoding="utf-8")

    print("[1] 静态：.set-sec 数量 vs 截图脚本 SECTIONS 长度")
    static_n = len(re.findall(r'class="set-sec"', src))
    tool = SHOT_TOOL.read_text(encoding="utf-8")
    m = re.search(r"SECTIONS\s*=\s*\[(.*?)\]", tool, re.S)
    sections = re.findall(r'"([^"]+)"', m.group(1)) if m else []
    print(f"      HTML 静态 {static_n} 个 / 截图脚本期望 {len(sections)} 个 {sections}")
    check("数量一致（截切图不会越界）", static_n == len(sections),
          f"HTML={static_n} SECTIONS={len(sections)}")

    print("\n[2] 动态：真浏览器里没掉出容器")
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(**UI_LAUNCH_KWARGS)
        except Exception as e:  # noqa: BLE001 —— 兜底必须说出原因，否则真错误会被静默吞掉
            print(f"⚠ 通道 {UI_CHANNEL!r} 起不来（{e}），退回 playwright 自带 Chromium")
            browser = pw.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1360, "height": 950})
        pg = ctx.new_page()
        errs: list[str] = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.route(F.API_GLOB, _settings_route)
        pg.goto(F.PAGE_URL)
        pg.wait_for_timeout(1000)
        pg.click('button.tab[data-page="settings"]')
        pg.wait_for_timeout(600)
        # v0.24.11（CI 红了才发现）：慢 runner 上「设置页绑定还没挂完」就点保存 → 点了没反应，
        # 30s 后 expect_request 超时。这里显式等「保存按钮已挂上 onclick」再往下走，
        # 避免把加载竞态误判成功能 bug（本机快、CI 慢，所以只有 CI 红）。
        pg.wait_for_function(
            "() => { const b = document.getElementById('btn_save_cfg_top');"
            " return !!(b && typeof b.onclick === 'function'); }", timeout=20000)

        live = pg.evaluate(
            "() => [...document.querySelectorAll('#page_settings .set-sec')].map(e => e.textContent)")
        check(f"浏览器内 .set-sec 数量 = 静态（实际 {len(live)}）", len(live) == static_n)
        check("六大分组标题齐全",
              len(live) == 6 and all(k in " ".join(live) for k in
                                     ("连接与安全", "播报与桥接", "mcs 指令组",
                                      "LLM 工具与知识库", "外观", "多Agent 工作流")),
              str(live))
        check("最后一段是「自动化 · 多Agent 工作流」（旧 bug 会丢它）",
              bool(live) and "多Agent" in live[-1], str(live[-1:]))

        headings = pg.locator("#page_settings .set-sec")
        nav = pg.locator("#settings_nav button")
        jump = pg.locator("#settings_jump")
        check("分组导航与设置标题一一对应", nav.count() == static_n == jump.locator("option").count() - 1)
        check_section_jump(pg)
        pg.set_viewport_size({"width": 320, "height": 844})
        jump.select_option("1")
        pg.locator('.set-sec[data-short="消息互通"] + .grid .section-arrival').first.wait_for(timeout=3000)
        check("窄屏分组跳转后标题在保存栏下方", headings.nth(1).evaluate("""el => {
            const top = el.getBoundingClientRect().top;
            return document.activeElement === el && top < innerHeight &&
                   top >= document.getElementById('savebar').getBoundingClientRect().bottom - 1;
        }"""))
        check_savebar(pg)

        print("\n[3] 新卡片：检索引擎下拉真的渲染出来")
        info = pg.evaluate("""() => {
            const s = document.getElementById('cfg_kb_engine');
            if(!s) return null;
            return {visible: !!(s.offsetWidth||s.offsetHeight),
                    options: [...s.options].map(o => o.value),
                    inSettings: !!s.closest('#page_settings')};
        }""")
        check("下拉存在", info is not None)
        if info:
            check("下拉可见（不是 hidden / display:none）", info["visible"], str(info))
            check(f"两档选项齐全（实际 {info['options']}）", info["options"] == ["bm25", "legacy"])
            check("挂在设置页容器内（没掉出去）", info["inSettings"], str(info))

        print("\n[4] LLM 工具总开关说明范围，重载插件开关参与设置读写")
        tool_card = pg.locator("#cfg_tools_master").locator("xpath=ancestor::div[contains(@class,'card')]")
        caption = tool_card.locator(".master-row .sw-t > span").inner_text()
        check("总开关说明列明 12 个单项、插件重载、工作流和词典重建",
              all(name in caption for name in ("12 个工具", "mc_reload_plugin", "mc_workflow", "mc_rescan_dictionary")),
              caption)
        tool_count = tool_card.locator(".sw-grid input[type=checkbox]").count()
        check("工具栏显示 12 个单项开关", tool_count == 12, str(tool_count))

        toggle = tool_card.locator(".sw-grid #cfg_tool_reload[type=checkbox]")
        check("工具栏有重载插件单项开关 cfg_tool_reload", toggle.count() == 1)
        fields = re.search(r"const CFG_FIELDS\s*=\s*\[(.*?)\n\];", src, re.S)
        check("CFG_FIELDS 以布尔字段关联 enable_mc_reload_plugin",
              bool(fields and re.search(r'\["cfg_tool_reload"\s*,\s*"enable_mc_reload_plugin"\s*,\s*"b"\s*,\s*true\]',
                                        fields.group(1))))
        if toggle.count() == 1:
            check("读取 enable_mc_reload_plugin=True 回填为开启", toggle.is_checked())
            if toggle.is_checked():
                toggle.locator("xpath=ancestor::label[1]").click()
            with pg.expect_request(lambda request: request.method == "POST" and "/settings/save" in request.url) as sent:
                pg.locator("#btn_save_cfg_top").click()
            settings = sent.value.post_data_json["settings"]
            check("关闭重载插件开关后保存发送 enable_mc_reload_plugin=False",
                  settings.get("enable_mc_reload_plugin") is False, str(settings.get("enable_mc_reload_plugin")))

        print("\n[5] 页面无 JS 异常")
        check("pageerror 为空", not errs, str(errs[:2]))

        ctx.close()
        browser.close()

    print()
    if FAILED:
        print(f"❌ {len(FAILED)} 项未通过：" + "、".join(FAILED))
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
