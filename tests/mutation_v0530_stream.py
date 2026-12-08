"""四档调度的反向判据。"""
import sys

from mutation_all import Case


def mutation_cases():
    backend = (sys.executable, "-B", "-X", "utf8", "tests/test_v0530_stream.py")
    cadence = (*backend, "StreamChannelChecks.test_four_event_names_and_independent_cadences")
    return [
        Case("X1", "终端日志改用指标采样的两秒节奏", "core/web_api.py",
             'ReadStream("console_log", 0.5,', 'ReadStream("console_log", 2.0,', cadence,
             "X1 终端必须用独立节奏，不等待下一次指标周期", backend),
    ]
