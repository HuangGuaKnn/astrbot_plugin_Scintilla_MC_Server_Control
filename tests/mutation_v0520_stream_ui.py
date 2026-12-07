"""监控推送的浏览器降级与 URL 定向变异。"""
import sys

from mutation_all import Case


def mutation_cases():
    browser = (sys.executable, "-B", "-X", "utf8", "tests/ui_server_card_check.py", "stream")
    html = "pages/mc_control/index.html"
    return [
        Case("S4", "取消推送失败后的轮询降级", html,
             'if(unauthorized || !monitorLatestSample || monitorStreamFailures >= 3){',
             'if(false){',
             browser, "S4 推送不可用时应降级轮询并提示认证失败", browser),
        Case("S9", "把登录 token 写入推送 URL", html,
             'fetch(DIRECT_PREFIX + "server/stream", {',
             'fetch(DIRECT_PREFIX + "server/stream?token=fixture-should-not-appear", {',
             browser, "S9 推送 URL 必须没有查询参数", browser),
    ]
