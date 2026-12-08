"""监控 SSE 服务端的反向判据。"""
import sys

from mutation_all import Case


def mutation_cases():
    backend = (sys.executable, "-B", "-X", "utf8", "tests/test_v0520_monitor_stream.py")
    stream = "core/monitor_stream.py"
    api = "core/web_api.py"

    def case(key, title, path, before, after, method, marker):
        command = (*backend, f"MonitorStreamChecks.{method}")
        return Case(key, title, path, before, after, command, marker, backend)

    return [
        case("S1", "每个连接启动独立采样器", api,
             "        if stream is None:\n            stream = self.plugin._monitor_stream = MonitorStream",
             "        if True:\n            stream = self.plugin._monitor_stream = MonitorStream",
             "test_one_sampler_for_three_authenticated_connections", "S1 三个连接必须共享一次采样"),
        case("S2", "末个订阅关闭后继续采样", stream,
             "                self._latest = None\n                await self._stop_sampler()",
             "                self._latest = None\n                pass",
             "test_idle_stops_and_first_subscriber_restarts", "S2 末个订阅关闭后必须停止采样"),
        case("S3", "插件停用未收口监控流", "main.py",
             "        if monitor is not None:\n            await monitor.close()",
             "        if monitor is not None:\n            pass",
             "test_real_termination_closes_stream_and_guards_old_route", "S3 停用必须关闭监控流和采样任务"),
        case("S5", "确认写入后直接把回执推到监控流", api,
             "        return json_response(result)\n\n    async def player_audit(self):",
             "        if monitor := getattr(self.plugin, '_monitor_stream', None):\n"
             "            monitor._publish({'ok': True, 'write_result': result})\n"
             "        return json_response(result)\n\n    async def player_audit(self):",
             "test_confirmed_write_does_not_publish_an_event", "S5 确认写入不得直接发布监控事件"),
        case("S8", "用零填充不可用的 5 分钟 TPS", stream,
             '"tps_5m": values.get("5m")', '"tps_5m": values.get("5m") or 0',
             "test_missing_fields_are_null_and_failures_have_real_stale_time", "S8 缺失测值必须是 null"),
        case("S9", "监控流把任意 Dashboard Bearer 当成桌面会话", api,
             '                if via_bearer and claims.get("auth_source") != "desktop":',
             '                if False:',
             "test_auth_and_headers_for_sdk_and_native_fallback", "S9 监控流必须拒绝普通 Bearer、越权、过期和页面资源凭据"),
        case("S9", "监控流只接收 cookie，丢弃桌面会话", api,
             '        for token, via_bearer in ((cookie, False), (bearer, True)):',
             '        for token, via_bearer in ((cookie, False),):',
             "test_desktop_bearer_without_valid_cookie_gets_status", "S9 无有效 cookie 的桌面会话 Bearer 必须收到实时事件"),
        case("S9", "监控流允许带资源类型的令牌冒充桌面会话", api,
             '                if "token_type" in claims or claims["username"] != username:',
             '                if claims["username"] != username:',
             "test_auth_and_headers_for_sdk_and_native_fallback", "S9 监控流必须拒绝普通 Bearer、越权、过期和页面资源凭据"),
    ]
