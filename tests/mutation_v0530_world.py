"""世界校准字段、实际钟速、冻结及展示标签的反向判据。"""
from __future__ import annotations

import sys

from mutation_all import Case


def mutation_cases():
    python = (sys.executable, "-B", "-X", "utf8")
    backend = (*python, "tests/test_v0530_world.py", "WorldClockChecks.test_world_payload_uses_real_ticks_day_and_daylight")
    day_read = (*python, "tests/test_v0530_world.py", "WorldClockChecks.test_world_day_uses_the_complete_read_path")
    browser = (*python, "tests/ui_world_check.py", "clock")
    world, html = "core/world_admin.py", "pages/mc_control/index.html"
    return [
        Case("W1", "世界校准事件漏发昼夜循环状态", world,
             '"daylight_cycle": daylight["value"],', '"daylight_cycle": None,',
             backend, "W1 世界校准事件必须携带服务端读到的昼夜循环规则", backend),
        Case("W1", "天数查询跑到不支持它的 RCON 首帧采样", world,
             'day, _ = await _read(plugin, DAY_QUERY, rcon)',
             'day, _ = await _read(plugin, DAY_QUERY, rcon, sample=True)',
             day_read, "W1 天数查询须经过 RCON 完整只读模式", day_read),
        Case("W2", "世界时钟只按 1 tick/s 推算", html,
             'advances ? seconds * 20 : 0', 'advances ? seconds * 1 : 0',
             browser, "W2 昼夜钟须以 20 tick/s 按游戏时钟推算 30 秒", browser),
        Case("W3", "忽略世界昼夜循环冻结", html,
             'const advances = worldStream.mode !== "poll" && sample.daylight_cycle === true;',
             'const advances = worldStream.mode !== "poll";',
             browser, "W3 昼夜循环关闭时世界时钟不得推算", browser),
        Case("W4", "世界时钟丢失推算口径", html,
             'const origin = advances ? "按 20 tick/s 推算"',
             'const origin = advances ? "服务端时间"',
             browser, "W4 世界时间须同时标注推算口径和校准年龄", browser),
    ]
