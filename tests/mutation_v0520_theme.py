"""三态主题的反向判据。"""
import sys

from mutation_all import Case


def mutation_cases():
    backend = (sys.executable, "-B", "-X", "utf8", "tests/test_v0520_theme.py")
    ui = (sys.executable, "-B", "-X", "utf8", "tests/ui_theme_follow_check.py")
    api = "core/web_api.py"
    page = "pages/mc_control/index.html"
    return [
        Case("T1", "不再接受跟随主题", api,
             'UI_THEMES = ("light", "dark", "follow")', 'UI_THEMES = ("light", "dark")',
             (*backend, "ThemeChecks.test_theme_modes_and_legacy_clear"),
             "T1 三种主题必须原样保存并恢复", backend),
        Case("T1", "非法值浅色回落时不记录告警", api,
             'logger.warning("界面主题值无效，已回落到浅色")', "pass",
             (*backend, "ThemeChecks.test_invalid_theme_uses_light_and_warns"),
             "T1 非法主题必须记录告警", backend),
        Case("T2", "忽略 Bridge 的主题优先级", page,
             "if(hostTheme) return hostTheme;", "if(false) return hostTheme;",
             ui, "T2 跟随时 Bridge 优先于父页面和系统"),
        Case("T3", "不订阅 Bridge 主题通知", page,
             "try{ bridge?.onContext?.(paintTheme); }catch(e){}", "",
             ui, "T3 Bridge 通知必须实时更新主题"),
        Case("T4", "主题未解析前便让页面显示", page,
             'const pageSignal = pageRequests.signal;\n  const lifetime = new AbortController();',
             'themeRoot.classList.remove("theme-pending");\n  const pageSignal = pageRequests.signal;\n  const lifetime = new AbortController();',
             ui, "T4 首屏必须先解析主题再揭幕"),
    ]
