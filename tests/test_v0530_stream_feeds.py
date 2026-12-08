"""终端与聊天读流的增量、截断和续传契约。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from _paths import add_sys_paths

add_sys_paths()

from astrbot_plugin_Scintilla_MC_Server_Control.core import stream_feeds, web_console


class FeedChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        self.log = root / "logs" / "latest.log"
        self.log.parent.mkdir()
        self.log.touch()
        self.plugin = SimpleNamespace(_cfg=lambda key, default=None: str(root) if key == "server_dir" else default)

    def append(self, lines):
        with self.log.open("ab") as out:
            for line in lines:
                out.write((line + "\r\n").encode("utf-8"))

    def expect_exact_resume(self, expected, actual):
        if expected != actual:
            raise AssertionError("L2 按旧游标续传时每行恰好返回一次")

    async def test_terminal_resumes_fifty_lines_without_drops_or_duplicates(self):
        self.append(["已显示的日志"])
        before = await web_console.log_delta(self.plugin)
        self.assertEqual(before["lines"], ["已显示的日志"])
        new = [f"期间的日志 #{i:02} 192.0.2.17" for i in range(48)] + ["重复的原文", "重复的原文"]
        self.append(new)
        recovered = await web_console.log_delta(self.plugin, before["cursor"])
        self.expect_exact_resume(new, recovered["lines"])
        self.assertFalse(recovered["reset"])
        retried = await web_console.log_delta(self.plugin, before["cursor"])
        self.assertEqual(recovered, retried)
        steady = await web_console.log_delta(self.plugin, recovered["cursor"])
        self.expect_exact_resume([], steady["lines"])
        self.assertEqual(steady["cursor"], recovered["cursor"])

    async def test_a_single_scan_serves_current_and_older_read_positions(self):
        before = await web_console.log_delta(self.plugin)
        self.append(["一"])
        newer = await web_console.log_delta(self.plugin, before["cursor"])
        self.append(["二"])
        original_open = Path.open
        opened = []

        def record_open(path, *args, **kwargs):
            opened.append(path)
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", record_open):
            result = await web_console.log_delta_batch(self.plugin, [before["cursor"], newer["cursor"], before["cursor"]])
            idle = await web_console.log_delta_batch(self.plugin, [])
        self.assertEqual(opened, [self.log.resolve()])
        self.assertEqual(idle, {})
        self.assertEqual(result[before["cursor"]]["lines"], ["一", "二"])
        self.assertEqual(result[newer["cursor"]]["lines"], ["二"])

    async def test_terminal_partial_line_and_rotated_file(self):
        self.log.write_bytes("第一行\n没有写完".encode("utf-8"))
        first = await web_console.log_delta(self.plugin)
        self.assertEqual(first["lines"], ["第一行"])
        partial = await web_console.log_delta(self.plugin, first["cursor"])
        self.assertEqual(partial["lines"], [])
        self.assertEqual(partial["cursor"], first["cursor"])
        self.append(["已写完"])
        complete = await web_console.log_delta(self.plugin, partial["cursor"])
        self.assertEqual(complete["lines"], ["没有写完已写完"])
        rotated = self.log.with_name("replacement.log")
        rotated.write_text("新日志\n", encoding="utf-8")
        rotated.replace(self.log)
        new_file = await web_console.log_delta(self.plugin, complete["cursor"])
        self.assertEqual(new_file["lines"], ["新日志"])
        self.assertTrue(new_file["reset"])
        self.assertTrue(new_file["truncated"])

    async def test_terminal_line_cap_and_following_batch(self):
        start = await web_console.log_delta(self.plugin)
        rows = [f"读流行 {i:04}" for i in range(235)]
        self.append(rows)
        first = await web_console.log_delta(self.plugin, start["cursor"])
        if len(first["lines"]) != 200 or not first["truncated"]:
            raise AssertionError("L4 最多返回 200 行且须标明截断")
        final = await web_console.log_delta(self.plugin, first["cursor"])
        self.assertEqual(first["lines"] + final["lines"], rows)
        self.assertFalse(final["truncated"])

    async def test_terminal_wire_cap_counts_json_escapes(self):
        start = await web_console.log_delta(self.plugin)
        rows = [f"{i:03} " + "\\" * 400 for i in range(110)]
        self.append(rows)  # 原始文件小于 64 KiB，转成 SSE 后转义使大小倍增。
        first = await web_console.log_delta(self.plugin, start["cursor"])
        frame = "event: console_log\ndata: " + json.dumps(first, ensure_ascii=False) + "\n\n"
        if len(frame.encode("utf-8")) > 65536 or not first["truncated"]:
            raise AssertionError("L4 SSE 帧上限按编码字节和转义后大小执行")
        rest = await web_console.log_delta(self.plugin, first["cursor"])
        self.assertEqual(first["lines"] + rest["lines"], rows)
        self.assertFalse(rest["truncated"])

    async def test_terminal_oversized_line_signals_loss_and_recovers_next_line(self):
        start = await web_console.log_delta(self.plugin)
        self.append(["x" * 90000, "仍然完整的下一行"])
        cut = await web_console.log_delta(self.plugin, start["cursor"])
        self.assertTrue(cut["truncated"])
        self.assertEqual(cut["lines"], [])
        self.assertNotEqual(cut["cursor"], start["cursor"])
        after = await web_console.log_delta(self.plugin, cut["cursor"])
        self.assertTrue(after["truncated"])
        self.assertEqual(after["lines"], ["仍然完整的下一行"])

    async def test_chat_resumes_across_old_snapshot_capacity(self):
        feed = stream_feeds.ChatFeed()
        self.plugin._recent_chat_events = feed
        old = {"ts": "12-08 02:25:00", "type": "chat", "player": "Steve", "detail": "先前已经见到"}
        feed.appendleft(old)
        start = await stream_feeds.chat_delta(self.plugin)
        self.assertEqual(start["lines"], [old])
        rows = [{**old, "detail": f"新消息 {i:03}"} for i in range(248)] + [{**old, "detail": "完全相同"}] * 2
        for row in rows:
            feed.appendleft(row)
        self.assertEqual(list(feed), list(reversed(rows[-50:])))
        first = await stream_feeds.chat_delta(self.plugin, start["cursor"])
        final = await stream_feeds.chat_delta(self.plugin, first["cursor"])
        if first["lines"] + final["lines"] != rows:
            raise AssertionError("M2 聊天续传严格越过上次收到的单调序号")
        self.assertTrue(first["truncated"])
        self.assertFalse(final["truncated"])
        idle = await stream_feeds.chat_delta(self.plugin, final["cursor"])
        self.assertEqual(idle["lines"], [])
        self.assertEqual(idle["cursor"], final["cursor"])

    async def test_chat_eviction_and_reset_report_missing_history(self):
        with patch.object(stream_feeds, "_CHAT_REPLAY", 3):
            feed = stream_feeds.ChatFeed()
        self.plugin._recent_chat_events = feed
        start = await stream_feeds.chat_delta(self.plugin)
        for i in range(6):
            feed.appendleft({"detail": str(i)})
        lost = await stream_feeds.chat_delta(self.plugin, start["cursor"])
        self.assertEqual(lost["lines"], [{"detail": str(i)} for i in range(3, 6)])
        self.assertTrue(lost["truncated"])
        self.assertFalse(lost["reset"])
        feed.clear()
        feed.appendleft({"detail": "新目标"})
        reset = await stream_feeds.chat_delta(self.plugin, lost["cursor"])
        self.assertEqual(reset["lines"], [{"detail": "新目标"}])
        self.assertTrue(reset["reset"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
