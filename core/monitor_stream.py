"""共享监控采样与 SSE 订阅的生命周期。"""
import asyncio
import json
import time

from astrbot.api import logger

from . import server_card


SAMPLE_INTERVAL = 2.0
HEARTBEAT_INTERVAL = 15.0
_MSPT_WINDOWS = {"/mspt": "1 分钟均值", "/tick query": "约 5 秒样本", "/forge tps": "全服平均 tick 耗时"}
_PING = object()


def sampling_delay(interval, failures, elapsed):
    if failures:
        return min(30.0, interval * 2 ** min(failures, 4))
    return max(0, interval - elapsed)


async def stream_updates(queue, expires_at):
    """在数据之外独立发心跳，并按原会话到期时间关闭。"""
    ping_at = time.monotonic() + HEARTBEAT_INTERVAL
    while time.time() < expires_at:
        now = time.monotonic()
        if now >= ping_at:
            ping_at = now + HEARTBEAT_INTERVAL
            yield _PING
            continue
        try:
            async with asyncio.timeout(min(ping_at - now, expires_at - time.time())):
                update = await queue.get()
        except TimeoutError:
            continue
        if update is None or time.time() >= expires_at:
            break
        yield update


def event_frame(name, payload):
    return f"event: {name}\ndata: " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n\n"


def _metrics(status):
    card = status.get("card") or {}
    fields = {field["key"]: field for field in card.get("fields", [])}
    tps = fields.get("tps", {})
    online = fields.get("online", {})
    values = tps.get("tps") or {}
    tps_source = tps.get("tps_source") or tps.get("source")
    mspt_source = tps.get("mspt_source") or (tps.get("source") if tps.get("mspt") is not None else None)
    windows = {}
    if values and tps_source:
        windows["tps"] = ("全服汇总（Overall）" if tps_source == "/forge tps" else
                          " / ".join(label for key, label in (("1m", "1 分钟"), ("5m", "5 分钟"), ("15m", "15 分钟"))
                                     if values.get(key) is not None))
    if tps.get("mspt") is not None:
        windows["mspt"] = _MSPT_WINDOWS.get(mspt_source)
    boundaries = [field.get("boundary_confirmed") for field in (tps, online)]
    return {
        "tps_1m": values.get("1m"), "tps_5m": values.get("5m"), "tps_15m": values.get("15m"),
        "mspt": tps.get("mspt"), "source": tps_source, "mspt_source": mspt_source, "window": windows or None,
        "online": online.get("online"), "max": online.get("max"),
        "state": card.get("overall") or server_card.STATE_UNREACHABLE,
        "boundary_confirmed": False if False in boundaries else (True if True in boundaries else None),
    }


class MonitorStream:
    def __init__(self, sample, generation):
        self._sample = sample
        self._generation = generation
        self._subscribers = set()
        self._task = None
        self._closed = False
        self._latest = None
        self._last_success = None
        self._sample_generation = None
        self.channels = {}

    def latest(self):
        if self._subscribers and self._sample_generation == self._generation():
            return self._latest
        return None

    @staticmethod
    def _offer(queue, value):
        if queue.full():
            queue.get_nowait()
        queue.put_nowait(value)

    def _start(self):
        if self._task is None and self._subscribers and not self._closed:
            self._task = asyncio.create_task(self._run(), name="mc-monitor-sampler")

    async def _run(self):
        loop = asyncio.get_running_loop()
        failures = 0
        try:
            while self._subscribers and not self._closed:
                started = loop.time()
                generation = self._generation()
                if generation != self._sample_generation:
                    self._latest = self._last_success = None
                    self._sample_generation = generation
                    failures = 0
                try:
                    status = await self._sample()
                except Exception:
                    if failures == 0:
                        logger.exception("监控采样异常")
                    status = {"ok": False, "error": "监控采样失败"}
                if generation == self._generation() and self._subscribers and not self._closed:
                    failures = 0 if self._publish(status) else failures + 1
                await asyncio.sleep(sampling_delay(SAMPLE_INTERVAL, failures, loop.time() - started))
        finally:
            self._task = None
            self._start()

    def _publish(self, status):
        values = _metrics(status)
        measured = any(values[key] is not None for key in ("online", "tps_1m", "mspt"))
        success = status.get("ok") is True and measured
        if success:
            payload = {**status, **values, "stale": False, "sampled_at": time.time()}
            self._last_success = payload
        elif self._last_success is not None:
            payload = {**self._last_success, "stale": True, "state": values["state"]}
        else:
            payload = {**status, **values, "stale": True, "sampled_at": None}
        self._latest = payload
        for queue in self._subscribers:
            self._offer(queue, (self._sample_generation, payload))
        return success

    async def events(self, expires_at, *, event_name="status"):
        if self._closed or time.time() >= expires_at:
            return
        queue = asyncio.Queue(maxsize=1)
        if latest := self.latest():
            queue.put_nowait((self._sample_generation, latest))
        self._subscribers.add(queue)
        self._start()
        try:
            async for update in stream_updates(queue, expires_at):
                if self._closed:
                    break
                if update is _PING:
                    yield ": ping\n\n"
                    continue
                generation, payload = update
                if generation == self._generation():
                    yield event_frame(event_name, payload)
        finally:
            self._subscribers.discard(queue)
            if not self._subscribers and not self._closed:
                self._latest = None
                await self._stop_sampler()

    async def _stop_sampler(self):
        task = self._task
        if task is not None:
            if not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def close(self):
        self._closed = True
        for queue in self._subscribers:
            self._offer(queue, None)
        await self._stop_sampler()
        await asyncio.gather(*(channel.close() for channel in self.channels.values()))
        self._latest = self._last_success = None
