"""监控推送的浏览器降级与 URL 定向变异。"""
import sys

from mutation_all import Case


def mutation_cases():
    check = (sys.executable, "-B", "-X", "utf8", "tests/ui_server_card_check.py")
    browser = (*check, "stream")
    desktop = (*check, "desktop-stream")
    html = "pages/mc_control/index.html"
    return [
        Case("S4", "取消推送失败后的轮询降级", html,
             'if(unauthorized || !hasSample || failures >= 3){',
             'if(false){',
             browser, "S4 推送不可用时应降级轮询并提示认证失败", browser),
        Case("S9", "把登录 token 写入推送 URL", html,
             'const url = window.location.origin + DIRECT_PREFIX + "server/stream?" + new URLSearchParams(params);',
             'const url = window.location.origin + DIRECT_PREFIX + "server/stream?" + new URLSearchParams(params) + "&token=fixture-should-not-appear";',
             browser, "S9 推送 URL 只允许指标通道参数", browser),
        Case("S10", "取消 401 后的桌面会话补发", html,
             "if(response.status === 401 && !signal.aborted){",
             "if(false){",
             desktop, "S10 首次 401 后须用桌面会话取到推送", desktop),
    ]
