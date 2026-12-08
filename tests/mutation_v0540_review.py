"""静态审查的反向判据。"""
import sys

from mutation_all import Case


def mutation_cases():
    python = (sys.executable, "-B", "-X", "utf8")
    backend = (*python, "tests/test_v0540_review.py")
    browser = (*python, "tests/ui_world_check.py")
    api, world, html = "core/web_api.py", "core/world_admin.py", "pages/mc_control/index.html"
    parser_call = "scheme, credentials = _parse_authorization(request)"
    inline_parser = ('scheme, _, credentials = request.headers.get("Authorization", "").strip().partition(" ")\n'
                     '            scheme, credentials = scheme.lower(), credentials.strip()')
    jwt_error = "except (jwt.PyJWTError, TypeError, ValueError, OverflowError):"
    narrow_jwt_error = jwt_error.replace("PyJWTError", "InvalidTokenError")
    backoff = "    if failures:\n        return min(30.0, interval * 2 ** min(failures, 4))\n"
    rows = """async def _sample_game_rule(plugin, key, rule, caps):
    async with _lock(plugin):
        return await _read_game_rule(plugin, key, rule, caps, sample=True)


async def game_rules(plugin, *, admin: bool, group: str = "common") -> dict:
    caps = plugin._resolve_version_info()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _GAME_RULE_READ_TIMEOUT
    timed_out = False
    rules = []
    for key, rule in _GAME_RULE_GROUPS[group].items():
        remain = deadline - loop.time()
        if remain <= 0:
            timed_out = True
        if not timed_out:
            try:
                data, _ = await asyncio.wait_for(
                    _sample_game_rule(plugin, key, rule, caps), timeout=remain,"""
    old_rows = (rows.replace("key, rule, caps)", "key, rule, caps, rcon)")
                .replace("caps, sample=True", "caps, rcon, sample=True")
                .replace("    timed_out = False", "    rcon = None\n    timed_out = False")
                .replace("data, _ =", "data, rcon ="))
    status_calibration = """        worldCalibration = worldClockCalibration({
          daytime:result.daytime.value, day:result.day, sampled_at:sampledAt,
          daylight_cycle:result.daylight?.state === "ok" ? result.daylight.value : null,
          daytime_status:result.daytime, daylight_status:result.daylight,
        });"""

    def check(key, label, path, before, after, method, marker):
        command = (*backend, f"ReviewChecks.{method}")
        return Case(key, label, path, before, after, command, marker, command)

    def ui(key, label, before, after, scenario, marker):
        command = (*browser, scenario)
        return Case(key, label, html, before, after, command, marker, command)

    return [
        check("A1", "管理写接口绕过公共解析", api, parser_call + "\n            token =",
              inline_parser + "\n            token =", "test_a1_shared_parser",
              "A1 管理写接口必须调用共用 Authorization 解析"),
        check("A1", "推送入口绕过公共解析", api, parser_call + "\n        except",
              inline_parser + "\n        except", "test_a1_shared_parser",
              "A1 每个推送通道必须调用一次共用 Authorization 解析"),
        check("A2", "把标准 Bearer 大小写当成固定值", api, "return scheme.lower(), credentials.strip()",
              'return ("bearer" if scheme == "Bearer" else ""), credentials.strip()', "test_a2_lowercase_and_stream_scope",
              "A2 小写桌面 Bearer 必须通过三个通道"),
        check("A3", "推送只捕获 InvalidTokenError", api,
              jwt_error + "\n                continue", narrow_jwt_error + "\n                continue",
              "test_a3_invalid_key_is_401", "A3 JWT 密钥异常必须返回 401"),
        check("A3", "写入口只捕获 InvalidTokenError", api,
              jwt_error + "\n                raise _DashboardSessionError",
              narrow_jwt_error + "\n                raise _DashboardSessionError",
              "test_a3_invalid_key_is_401", "A3 JWT 密钥异常必须返回 401"),
        check("A4", "错误地让管理写接口也只认桌面会话", api,
              'if claims.get("token_type") is None and claims.get("username") == username:',
              'if claims.get("token_type") is None and claims.get("username") == username and claims.get("auth_source") == "desktop":',
              "test_a4_dashboard_bearer_can_confirm_write", "A4 普通 Dashboard Bearer 必须能预览和确认写入"),
        ui("W1", "缓存帧按浏览器收到时刻起算", "return {...payload, received:performance.now() - age};",
           "return {...payload, received:performance.now()};", "calibration", "W1 缓存帧必须扣除 5 秒采样年龄"),
        ui("W2", "GET 更新的状态清空世界校准", status_calibration, "        worldCalibration = undefined;",
           "calibration", "W2 切回后更鲜的状态快照须重建校准"),
        ui("W2", "浏览器切后台丢弃世界校准",
           "if(!worldTabSelected() || pageRequests.signal.aborted) worldCalibration = undefined;",
           "if(!worldTabSelected() || document.hidden || pageRequests.signal.aborted) worldCalibration = undefined;",
           "calibration", "W2 后台切回时须保留 Day 与推算"),
        ui("H1", "直连首帧前忽略心跳续期",
           "    if(attempt !== stream) return;\n    clearTimeout(attempt.watchdog);",
           "    if(attempt !== stream) return;\n"
           '    if(channel !== "metrics" && attempt.watchdog !== undefined && attempt.firstSampleAt === undefined) return;\n'
           "    clearTimeout(attempt.watchdog);",
           "direct_heartbeat", "H1 直连收到心跳须继续等待首个业务帧"),
        ui("H1", "只靠 onOpen 就取消桥接非指标通道的首帧看门狗",
           'onOpen:() => { if(channel === "metrics") clearTimeout(attempt.watchdog); },',
           "onOpen:() => clearTimeout(attempt.watchdog),",
           "bridge_handshake", "H1 桥接没有对应通道首帧须退回轮询"),
        check("G1", "游戏规则批次跨行复用 RCON", world, rows, old_rows,
              "test_g1_rules_take_current_link_inside_lock", "G1 每条规则都须在锁内取得当前连接"),
        check("G1", "游戏规则预算耗尽仍调用 wait_for", world,
              "        if remain <= 0:\n            timed_out = True\n", "",
              "test_g1_expired_budget_skips_wait_for", "G1 耗尽的预算不能进入 wait_for"),
        check("B1", "两种采样器失败后仍用固定间隔", "core/monitor_stream.py", backoff, "",
              "test_b1_backoff_both_samplers_and_success_reset", "B1 两种采样器都须退避"),
        check("C1", "状态接口不读新版规则", world,
              '            daylight, daylight_rcon = await _read_game_rule(\n'
              '                plugin, "doDaylightCycle", _DAYLIGHT_RULE, caps, rcon, sample=True,\n'
              '            )',
              '            daylight = _status(server_card.STATE_UNSUPPORTED, freeze_reason)\n'
              '            daylight_rcon = rcon',
              "test_c1_modern_snapshot_reads_namespaced_rule", "C1 状态接口须回读新版昼夜规则"),
        ui("C1", "新版只读观测仍显示为已回读", 'freezeReadOnly ? playerBadge("unrecognized", "只读观测")',
           'freezeReadOnly ? playerBadge("ok", "已回读")', "modern_freeze", "C1 新版冻结规则只能标为只读观测"),
    ]
