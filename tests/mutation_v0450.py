"""世界页判据的定向反向验证。"""
import sys

from mutation_all import Case


def mutation_cases():
    python = (sys.executable, "-B", "-X", "utf8")
    api = (*python, "tests/test_v0450_world.py")
    ui = (*python, "tests/ui_world_check.py")
    world, page = "core/world_admin.py", "pages/mc_control/index.html"

    def backend(key, label, path, before, after, method, marker):
        return Case(key, label, path, before, after, (*api, f"WorldCheck.{method}"), marker, api)

    def browser(key, label, before, after, method, marker):
        return Case(key, label, page, before, after, (*ui, method), marker, ui)

    return [
        backend("W1", "忽略时间回读区间", world,
                "return low <= actual < high", "return True",
                "test_w1_time_checks_returned_tick_range", "W1 白天写入须回读并核对"),
        backend("W2", "将任意天气回包当成成功", world,
                "pattern = _WEATHER[value]", 'pattern = r".*"',
                "test_w2_weather_receipts_and_w5_default_duration", "W2 只有符合请求值"),
        browser("W3-ui", "未回读写成已确认",
                'const label = state === "ok" ? (verified ? "已确认" : "未回读")',
                'const label = state === "ok" ? "已确认"',
                "settings", "W3 没有回读的操作不可显示已确认"),
        backend("W3-map", "把困难映射成简单", world,
                '    return f"{prefix} {value}"',
                '    if action == "difficulty" and value == "hard":\n        value = "easy"\n    return f"{prefix} {value}"',
                "test_w3_settings_preview_exact_command_and_no_readback", "W3 预览必须还原所选难度"),
        backend("W4", "冻结规则不再回读", world,
                '        query = f"gamerule {name}"',
                '        query = None if action == "freeze" else f"gamerule {name}"',
                "test_w4_daylight_rule_must_match", "W4 冻结时间必须查询规则"),
        backend("W5", "天气带上时长", world,
                '    return f"{prefix} {value}"',
                '    if action == "weather":\n        value += " 300"\n    return f"{prefix} {value}"',
                "test_w2_weather_receipts_and_w5_default_duration", "W5 天气实际发送的命令不带时长"),
        backend("W6-api", "世界写接口放行非管理员", "core/web_api.py",
                "    async def world_action(self):\n        actor = self._player_admin_username()\n        if not actor:",
                "    async def world_action(self):\n        actor = self._player_admin_username()\n        if False:",
                "test_w6_permission_gate", "W6 非管理员 POST 必须被拒绝"),
        browser("W6-ui", "只读仍渲染操作按钮",
                'function renderWorld(data){\n  const admin = data?.authorized === true;',
                'function renderWorld(data){\n  const admin = true;',
                "permission", "W6 只读世界页不可渲染按钮"),
        browser("W7", "依赖在线玩家才能操作",
                'function renderWorld(data){\n  const admin = data?.authorized === true;',
                'function renderWorld(data){\n  const admin = data?.authorized === true && data.online > 0;',
                "settings", "W7 空服的全部世界操作应可用"),
        backend("W8", "异地仍查种子和磁盘", world,
                '        if remote:\n            return {**result, "info": _remote_info()}',
                '        if False:\n            return {**result, "info": _remote_info()}',
                "test_w8_remote_and_local_facts", "W8 异地不查种子或读取世界文件"),
        browser("W9", "切离子页继续轮询",
                'return $("page_server").classList.contains("active") && !$("server_panel_world").hidden;',
                'return $("page_server").classList.contains("active") && (worldActive || !$("server_panel_world").hidden);',
                "lifecycle", "W9 切走世界后轮询必须停止"),
        backend("W10", "参数白名单不再检查", world,
                "if not isinstance(value, str) or value not in choices:",
                "if not isinstance(value, str):",
                "test_w10_parameters_reject_injection_before_dispatch", "W10 参数白名单必须拒绝"),
        backend("W11", "世界操作审计不记录参数", "core/player_admin.py",
                '        if "params" in result:\n            record["params"] = {"value": _redact(result["params"]["value"])}',
                '        if "params" in result:\n            pass',
                "test_w11_uses_shared_audit_with_params_and_redaction", "W11 共享审计必须保留操作参数"),
        backend("G1", "游戏规则丢掉读到的零值", world,
                "return number if -_INT_MAX - 1 <= number <= _INT_MAX else None",
                "return number if number and -_INT_MAX - 1 <= number <= _INT_MAX else None",
                "test_game_rules_reads_current_values_and_respects_version", "G1 必须展示服务端回读的整数 0"),
        backend("G2", "游戏规则回读不一致也确认", world,
                "matches_readback = actual == requested if game_rule is not None else _readback_matches(action, value, actual)",
                "matches_readback = True if game_rule is not None else _readback_matches(action, value, actual)",
                "test_game_rule_write_is_confirmed_by_its_readback", "G2 规则回读不符时不能报已确认"),
        backend("G3", "接受无效的负数规则值", world,
                "if rule.min_value <= number <= _INT_MAX:",
                "if number <= _INT_MAX:",
                "test_game_rules_validate_inputs_and_negotiate_unknown_version", "G3 规则和值必须分别通过白名单与类型检查"),
        browser("G4", "世界设置重新占满整行",
                ".world-settings-grid,.world-rules-grid{display:grid;",
                ".world-settings-grid,.world-rules-grid{display:block;",
                "gamerules", "G4 宽屏世界设置应横向并排"),
        backend("G5", "常用请求同时探测更多规则", world,
                "for key, rule in _GAME_RULE_GROUPS[group].items():",
                "for key, rule in _GAME_RULES.items():",
                "test_rule_groups_separate_requests_and_respect_new_versions", "G5 常用规则的请求不得包含更多规则"),
        backend("G6", "新版保留已移除的旧火焰规则", world,
                "if rule.namespaced is None and caps.at_least(_NAMESPACED_RULES):",
                "if False:",
                "test_modern_replacement_has_its_own_value_range", "G6 新版不得继续发送已移除的火焰蔓延开关"),
        browser("G7", "展开常用区时也自动打开更多规则",
                'if(event.currentTarget.open) loadWorldRules("common");',
                'if(event.currentTarget.open){ $("world_rules_advanced").open = true; loadWorldRules("common"); }',
                "advanced_gamerules", "G5 更多规则默认收起"),
    ]
