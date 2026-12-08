"""终端和聊天推送的浏览器反向判据。"""
import sys

from mutation_all import Case


def mutation_cases():
    command = (sys.executable, "-B", "-X", "utf8", "tests/ui_server_card_check.py", "feeds-stream")
    html = "pages/mc_control/index.html"
    return [
        Case("L2", "重接推送时丢弃续传游标", html,
             "    if(attempt.cursor) params.cursor = attempt.cursor;", "    // 忽略上次游标。",
             command, "L2 重连必须携带末次日志游标", command),
        Case("L3", "切出终端以后保留日志订阅", html,
             "    consoleStream.stop();", "    // 连接保持打开。",
             command, "L3 离开终端页必须关闭推送", command),
        Case("L4", "终端收到了截断事件但隐藏提示", html,
             "  if(response.truncated) consoleLogTruncated = true;", "  consoleLogTruncated = false;",
             command, "L4 终端必须显示已截断", command),
        Case("M3", "切出聊天以后继续订阅", html,
             "    chatStream.stop();", "    // 连接保持打开。",
             command, "M3 离开聊天页必须关闭推送", command),
    ]
