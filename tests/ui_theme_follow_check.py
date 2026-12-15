"""用真实页面验证三态主题、显示偏好和 AstrBot 4.30 Bridge 的通知契约。"""
from pathlib import Path

from _paths import UI_LAUNCH_KWARGS
from _pw_compat import patch_pw_driver

patch_pw_driver()

from playwright.sync_api import expect, sync_playwright


PAGE = Path(__file__).resolve().parents[1] / "pages" / "mc_control" / "index.html"
ORIGIN = "http://scintilla-theme.test"
BRIDGE = """
let context = null;
const listeners = [];
let receiveContext;
const ready = new Promise(resolve => { receiveContext = resolve; });
window.themePosts = [];
window.changeBridgeTheme = isDark => {
  context = { isDark };
  if (typeof isDark === "boolean") {
    const theme = isDark ? "dark" : "light";
    // AstrBot 4.30 SDK 在分发 onContext 前同步更新 <html>。
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.colorScheme = theme;
  }
  receiveContext(context);
  listeners.forEach(listener => listener(context));
};
window.AstrBotPluginPage = {
  ready: () => ready,
  getContext: () => context,
  onContext: listener => listeners.push(listener),
  apiGet: async url => url.endsWith("ui/theme") ? {ok: true, theme: "follow"} : {ok: true},
  apiPost: async (url, body) => {
    if (url.endsWith("ui/theme/save")) window.themePosts.push(body.theme);
    return {ok: true};
  },
};
window.firstVisibleTheme = new Promise(resolve => {
  function check() {
    const root = document.documentElement;
    if (document.body && getComputedStyle(document.body).visibility === "visible") {
      resolve(root.dataset.theme);
    } else {
      requestAnimationFrame(check);
    }
  }
  requestAnimationFrame(check);
});
"""


def open_case(browser, *, hold=False, sandbox=False, parent_theme="dark", system="light", legacy_signals=False):
    context = browser.new_context(color_scheme=system)
    page = context.new_page()
    if legacy_signals:
        page.add_init_script("delete AbortSignal.any; delete AbortSignal.timeout;")
    sandbox_attr = ' sandbox="allow-scripts"' if sandbox else ""
    host = f'<html data-theme="{parent_theme}"><iframe{sandbox_attr} src="/plugin"></iframe></html>'

    def route_request(route):
        path = route.request.url.removeprefix(ORIGIN)
        if path == "/host":
            route.fulfill(body=host, content_type="text/html; charset=utf-8")
        elif path == "/plugin":
            route.fulfill(path=PAGE, content_type="text/html; charset=utf-8")
        elif path.endswith("/bridge-sdk.js"):
            sdk = BRIDGE if hold else BRIDGE + "\nwindow.changeBridgeTheme(undefined);"
            route.fulfill(body=sdk, content_type="application/javascript; charset=utf-8")
        else:
            route.fulfill(json={"ok": True})

    page.route("**/*", route_request)
    page.goto(ORIGIN + "/host")
    frame = page.frames[1]
    frame.wait_for_function("window.changeBridgeTheme !== undefined")
    return context, page, frame


def expect_actual(frame, theme, label):
    expect(frame.locator("html"), label).to_have_attribute("data-theme", theme, timeout=1700)


def check_bridge_and_manual(browser):
    context, _, frame = open_case(browser, hold=True, system="dark")
    try:
        root = frame.locator("html")
        follow = frame.locator("#theme_follow")
        # 等过旧版本 CSS 的 500 ms 兜底，Bridge 仍未返回首份上下文。
        frame.wait_for_timeout(650)
        if frame.locator("body").evaluate("body => getComputedStyle(body).visibility") != "hidden":
            raise AssertionError("T4 首屏必须先解析主题再揭幕")

        frame.evaluate("window.changeBridgeTheme(false)")
        expect(follow).to_have_attribute("aria-pressed", "true")
        expect_actual(frame, "light", "T2 跟随时 Bridge 优先于父页面和系统")
        if frame.evaluate("window.firstVisibleTheme") != "light":
            raise AssertionError("T4 首屏必须先解析主题再揭幕")
        expect(root).not_to_have_class("theme-pending")
        expect(follow).to_have_attribute("aria-label", "跟随主题（当前：浅色）")
        expect(follow).to_have_attribute("title", "跟随主题（当前：浅色）")

        frame.evaluate("window.changeBridgeTheme(true)")
        expect_actual(frame, "dark", "T3 Bridge 通知必须实时更新主题")
        expect(follow, "T3 Bridge 通知必须实时更新主题").to_have_attribute(
            "aria-label", "跟随主题（当前：深色）", timeout=1700,
        )
        assert frame.evaluate("window.themePosts") == []

        frame.locator("#theme_txt").click()
        expect_actual(frame, "light", "T4 手动切换必须退出跟随")
        expect(follow, "T4 手动切换必须退出跟随").to_have_attribute("aria-pressed", "false")
        frame.evaluate("window.changeBridgeTheme(true)")
        expect_actual(frame, "light", "T4 手动切换必须退出跟随")
        assert root.evaluate("element => element.style.colorScheme") == "light"

        follow.click()
        expect_actual(frame, "dark", "T2 再次开启跟随时应用 Bridge 主题")
        assert frame.evaluate('localStorage.getItem("mcctrl_theme_manual")') == "light"
        follow.click()
        expect_actual(frame, "dark", "T4 退出跟随必须锁定当前主题")
        expect(follow).to_have_attribute("aria-pressed", "false")
        frame.evaluate("window.changeBridgeTheme(false)")
        expect_actual(frame, "dark", "T4 退出跟随必须锁定当前主题")
        frame.wait_for_function('JSON.stringify(window.themePosts) === \'["light","follow","dark"]\'')
    finally:
        context.close()


def check_fallbacks(browser):
    context, page, frame = open_case(browser, legacy_signals=True)
    try:
        expect(frame.locator("#theme_follow"), "T4 旧浏览器必须能解析主题并显示页面").to_have_attribute(
            "aria-pressed", "true", timeout=1700,
        )
        expect_actual(frame, "dark", "T2 无 Bridge 主题时使用同源父页面")
        page.evaluate('document.documentElement.dataset.theme = "light"')
        expect_actual(frame, "light", "T3 父页面 data-theme 变化必须实时更新")
    finally:
        context.close()

    context, page, frame = open_case(browser, sandbox=True, parent_theme="light", system="dark")
    try:
        expect_actual(frame, "dark", "T2 不透明 iframe 回退系统主题")
        expect(frame.locator("#theme_follow")).to_have_attribute("aria-pressed", "true")
        page.emulate_media(color_scheme="light")
        expect_actual(frame, "light", "T3 系统主题变化必须实时更新")
    finally:
        context.close()


def check_display(browser):
    """每次都新建浏览器上下文。只有后端状态跨页面保留，不能靠旧 DOM 通过。"""
    defaults = {"inset": None, "plain": False, "sceneBlur": 0, "cardBlur": 18}
    saved = None
    posts = []
    reject = False

    def backend(changes=None):
        nonlocal saved
        if changes is not None:
            posts.append(changes)
            if reject:
                return {"ok": False}
            saved = {**(saved or defaults), **changes}
        return {"ok": True, "display": saved}

    sdk = BRIDGE + """
    window.changeBridgeTheme(true);
    const sdk = window.AstrBotPluginPage;
    const read = sdk.apiGet;
    sdk.apiGet = async path => {
      if(path !== "page/ui/display") return read(path);
      const initial = await displayTest();
      if(window.deferDisplay) await new Promise(resolve=>window.finishRead=resolve);
      return initial;
    };
    sdk.apiPost = async (path, changes) => {
      if(path !== "page/ui/display/save") return {ok:false};
      if(window.deferPost) await new Promise(resolve=>window.finishPost=resolve);
      return displayTest(changes);
    };
    """

    def route_request(route):
        path = route.request.url.removeprefix(ORIGIN)
        if path == "/host":
            route.fulfill(body='<iframe sandbox="allow-scripts allow-forms allow-downloads" '
                               'width="1180" height="750" src="/plugin"></iframe>', content_type="text/html")
        elif path == "/plugin":
            route.fulfill(path=PAGE, content_type="text/html; charset=utf-8")
        elif path.endswith("/bridge-sdk.js"):
            route.fulfill(body=sdk, content_type="application/javascript; charset=utf-8")
        elif path.endswith("/page/ui/display"):
            route.fulfill(json=backend())
        elif path.endswith("/page/ui/display/save"):
            route.fulfill(json=backend(route.request.post_data_json))
        else:
            route.fulfill(json={"ok": True})

    def fresh(*, direct=False, defer=False):
        page = browser.new_page(viewport={"width": 1340, "height": 800}, reduced_motion="reduce")
        page.expose_function("displayTest", backend)
        page.route("**/*", route_request)
        if direct:
            page.add_init_script("""localStorage.setItem("mcctrl_theme","light");
                localStorage.setItem("mcctrl_display_v1",'{"inset":3,"sceneBlur":1,"cardBlur":25}');""")
        if defer:
            page.add_init_script("window.deferDisplay = true;")
        page.goto(ORIGIN + ("/plugin" if direct else "/host"))
        frame = page.main_frame if direct else page.frames[1]
        frame.locator("#display_toggle").click()
        return page, frame

    page, f = fresh()
    assert f.evaluate("()=>{try{ localStorage.length;return false; }catch(e){return e.name==='SecurityError'}}")
    f.locator("#display_inset").press("End")
    f.locator("#display_scene_blur").press("End")
    f.locator("#display_card_blur").press("Home")
    f.locator(".display-switch .sl").click()
    expect(f.locator("#display_scope"), "D23 沙箱调整须收到后端存档回执").to_have_text("已保存到 AstrBot")
    if saved != {"plain": True, "inset": 24, "sceneBlur": 24, "cardBlur": 0}:
        raise AssertionError("D23 沙箱调整须收到后端存档回执")
    page.close()

    page, f = fresh()
    expect(f.locator("#display_scope")).to_have_text("已从 AstrBot 恢复")
    assert not f.locator("#display_scene").is_checked()
    f.locator(".display-switch .sl").click()
    expect(f.locator("#display_scope")).to_have_text("已保存到 AstrBot")
    assert posts[-1] == {"plain": False}
    page.close()
    page, f = fresh(direct=True)
    expect(f.locator("#display_scope")).to_have_text("已从 AstrBot 恢复")
    if [f.locator("#display_" + name).input_value() for name in ("inset", "scene_blur", "card_blur")] != [
        "24", "24", "0"
    ]:
        raise AssertionError("D24 独立窗口应恢复后端存档并覆盖旧缓存")
    f.locator("#display_auto").click()
    expect(f.locator("#display_scope")).to_have_text("已保存到 AstrBot")
    assert saved["inset"] is None
    page.close()

    page, f = fresh(defer=True)
    f.wait_for_function("!!window.finishRead")
    f.locator("#display_scene_blur").press("ArrowRight")
    expect(f.locator("#display_scope")).to_have_text("已保存到 AstrBot")
    f.evaluate("window.finishRead()")
    expect(f.locator("#display_card_blur")).to_have_value("0")
    if f.locator("#display_scene_blur").input_value() != "1":
        raise AssertionError("D25 迟到的偏好读取不能覆盖正在编辑的值")
    f.evaluate("window.deferPost=true")
    f.locator("#display_inset").press("End")
    f.wait_for_function("!!window.finishPost")
    for key in ("Home", "End", "ArrowLeft"):
        f.locator("#display_card_blur").press(key)
    f.evaluate("window.deferPost=false;window.finishPost()")
    expect(f.locator("#display_scope")).to_have_text("已保存到 AstrBot")
    assert posts[-2:] == [{"inset": 24}, {"cardBlur": 35}]
    reject = True
    f.locator("#display_blur_reset").click()
    expect(f.locator("#display_retry"), "D26 写入失败应明确提示并支持重试").to_be_visible()
    assert f.locator("#display_scope").inner_text() == "未保存至 AstrBot"
    assert saved["cardBlur"] == 35
    reject = False
    f.locator("#display_retry").click()
    expect(f.locator("#display_scope")).to_have_text("已保存到 AstrBot")
    assert saved == {**defaults, "inset": 24}
    page.close()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**UI_LAUNCH_KWARGS)
        check_bridge_and_manual(browser)
        check_fallbacks(browser)
        check_display(browser)
        browser.close()
    print("T2–T4、D23–D26 通过，含跨上下文恢复、直连及沙箱、并发编辑和写入重试")
