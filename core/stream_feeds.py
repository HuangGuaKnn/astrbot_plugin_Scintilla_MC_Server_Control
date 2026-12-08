"""游标可续传的聊天只读数据源。"""
from __future__ import annotations

import re
from collections import deque
from secrets import token_hex


_CHAT_TAIL = 50
_CHAT_REPLAY = 1000
_CHAT_BATCH = 200
_CHAT_CURSOR = re.compile(r"([0-9a-f]{16})\.([0-9]{1,20})")


class ChatFeed(deque):
    """保留既有 50 条快照，另为断线续传保留有序的短期记录。"""

    def __init__(self):
        super().__init__(maxlen=_CHAT_TAIL)
        self._history = deque(maxlen=_CHAT_REPLAY)
        self._sequence = 0
        self._epoch = token_hex(8)

    def appendleft(self, event):
        super().appendleft(event)
        self._sequence += 1
        self._history.append((self._sequence, event))

    def clear(self):
        super().clear()
        self._history.clear()
        self._epoch = token_hex(8)

    def delta(self, cursor: str) -> dict:
        parsed = _CHAT_CURSOR.fullmatch(cursor)
        offset = int(parsed[2]) if parsed else 0
        continuing = bool(parsed and parsed[1] == self._epoch and offset <= self._sequence)
        reset = bool(cursor and not continuing)
        truncated = reset
        if continuing:
            if self._history:
                truncated |= offset < self._history[0][0] - 1
            pending = [(sequence, event) for sequence, event in self._history if sequence > offset]
        else:
            pending = list(self._history)[-_CHAT_TAIL:]
            truncated |= len(self._history) > len(pending)
            offset = self._sequence if not pending else pending[0][0] - 1
        if len(pending) > _CHAT_BATCH:
            pending = pending[:_CHAT_BATCH]
            truncated = True
        if pending:
            offset = pending[-1][0]
        return {
            "ok": True, "authorized": True, "incremental": True,
            "lines": [event for _, event in pending],
            "cursor": f"{self._epoch}.{offset}", "reset": reset, "truncated": truncated,
        }


async def chat_delta(plugin, cursor: str = "") -> dict:
    feed = getattr(plugin, "_recent_chat_events", None)
    if isinstance(feed, ChatFeed):
        return feed.delta(cursor)
    return {"ok": False, "authorized": True, "incremental": True, "lines": [],
            "cursor": "", "reset": False, "truncated": False, "error": "聊天记录暂不可读取。"}
