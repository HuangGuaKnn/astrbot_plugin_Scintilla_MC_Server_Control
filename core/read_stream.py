"""按订阅启停的只读通道。每个节奏只有一个调度任务。"""
import asyncio
import time
from collections import defaultdict
from dataclasses import dataclass

from astrbot.api import logger

from .monitor_stream import _PING, event_frame, sampling_delay, stream_updates


@dataclass(eq=False)
class _Listener:
    queue: asyncio.Queue
    cursor: str
    pending: bool = False
    last: dict | None = None


class ReadStream:
    def __init__(self, name, interval, sample, generation):
        self.name = name
        self._interval = interval
        self._sample = sample
        self._generation = generation
        self._listeners = set()
        self._consumers = 0
        self._latest = None
        self._task = None
        self._closed = False

    def _start(self):
        if (self._listeners or self._consumers) and self._task is None and not self._closed:
            self._task = asyncio.create_task(self._run(), name=f"mc-stream-{self.name}")

    def retain(self):
        """另一个只读通道也需要最近一次快照。"""
        self._consumers += 1
        self._start()

    async def release(self):
        self._consumers -= 1
        await self._stop_if_idle()

    def latest(self):
        if self._latest is not None and self._latest[0] == self._generation():
            return self._latest[1]
        return None

    async def _run(self):
        loop = asyncio.get_running_loop()
        failures = 0
        sample_generation = None
        try:
            while (self._listeners or self._consumers) and not self._closed:
                started = loop.time()
                generation = self._generation()
                if generation != sample_generation:
                    sample_generation = generation
                    failures = 0
                ready = defaultdict(list)
                for listener in self._listeners:
                    if not listener.pending:
                        ready[listener.cursor].append(listener)
                if self._consumers:
                    ready.setdefault("", [])
                if ready:
                    success = await self._read(ready, generation, log_error=failures == 0)
                    if success is not None:
                        failures = 0 if success else failures + 1
                await asyncio.sleep(sampling_delay(self._interval, failures, loop.time() - started))
        finally:
            self._task = None
            self._start()

    async def _read(self, ready, generation, *, log_error):
        try:
            results = await self._sample(tuple(ready))
        except Exception:
            if log_error:
                logger.exception("只读推送采样失败：%s", self.name)
            results = {cursor: {"ok": False, "cursor": cursor, "error": "采样暂不可用"} for cursor in ready}
        if self._closed or generation != self._generation():
            return
        if "" in results:
            self._latest = generation, results[""]
        success = False
        for cursor, listeners in ready.items():
            payload = results[cursor]
            if payload.get("ok") is not False and payload.get("sampled_at", True) is not None:
                success = True
            for listener in listeners:
                if listener in self._listeners and payload != listener.last:
                    listener.pending = True
                    listener.queue.put_nowait((generation, payload))
        return success

    async def events(self, expires_at, cursor=""):
        if self._closed or time.time() >= expires_at:
            return
        listener = _Listener(asyncio.Queue(1), cursor)
        if self.name == "world" and (latest := self.latest()) is not None:
            listener.pending = True
            listener.queue.put_nowait((self._generation(), latest))
        self._listeners.add(listener)
        self._start()
        try:
            async for update in stream_updates(listener.queue, expires_at):
                if self._closed:
                    break
                if update is _PING:
                    yield ": ping\n\n"
                    continue
                generation, payload = update
                if generation == self._generation():
                    yield event_frame(self.name, payload)
                    # 发送后再推进。慢消费者不会用被覆盖的游标跳过尚未发送的数据。
                    listener.cursor = payload.get("cursor", listener.cursor)
                    listener.last = payload
                listener.pending = False
        finally:
            self._listeners.discard(listener)
            await self._stop_if_idle()

    async def _stop_if_idle(self):
        if not (self._listeners or self._consumers):
            self._latest = None
            await self._stop()

    async def _stop(self):
        task = self._task
        if task is not None:
            if not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def close(self):
        self._closed = True
        for listener in self._listeners:
            if listener.queue.full():
                listener.queue.get_nowait()
            listener.queue.put_nowait(None)
        await self._stop()
        self._latest = None
