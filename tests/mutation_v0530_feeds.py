"""v0.53.0 只读终端和聊天增量反向判据。"""
import sys

from mutation_all import Case


def mutation_cases():
    check = (sys.executable, "-B", "-X", "utf8", "tests/test_v0530_stream_feeds.py")
    console = "core/web_console.py"

    def case(key, title, path, before, after, method, failure):
        return Case(key, title, path, before, after, (*check, f"FeedChecks.{method}"), failure, check)

    return [
        case("L2", "终端增量忽略上次提供的读取位置", console,
             "    if continuing:\n        start = last\n", "    if continuing:\n        start = 0\n",
             "test_terminal_resumes_fifty_lines_without_drops_or_duplicates", "L2 按旧游标续传时每行恰好返回一次"),
        case("L4", "终端推送每批不限行数", console,
             "        if len(lines) >= _STREAM_LOG_LINES:", "        if False:",
             "test_terminal_line_cap_and_following_batch", "L4 最多返回 200 行且须标明截断"),
        case("L4", "假设 JSON 转义后的终端行不会超预算", console,
             '        size = len(json.dumps(line, ensure_ascii=False).encode("utf-8")) + 2',
             '        size = len(raw) + 2',
             "test_terminal_wire_cap_counts_json_escapes", "L4 SSE 帧上限按编码字节和转义后大小执行"),
        case("M2", "聊天重连再次发上次已见的那条", "core/stream_feeds.py",
             "            pending = [(sequence, event) for sequence, event in self._history if sequence > offset]",
             "            pending = [(sequence, event) for sequence, event in self._history if sequence >= offset]",
             "test_chat_resumes_across_old_snapshot_capacity", "M2 聊天续传严格越过上次收到的单调序号"),
    ]
