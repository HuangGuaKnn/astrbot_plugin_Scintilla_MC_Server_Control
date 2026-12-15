"""服务器矩阵实测问题的定向变异。"""
import sys

from mutation_all import Case


def mutation_cases():
    def test(file, method):
        return sys.executable, "-B", "-X", "utf8", "tests/" + file + ".py", method

    def world(method):
        return test("test_v0450_world", "WorldCheck." + method)

    def receipt(method):
        return test("test_matrix_receipts", "LegacyReceipts." + method)

    return [
        Case("I1", "词典重新按展示表过滤", "core/item_dictionary.py",
             "exact = mc in _EXACT_LEGACY_REGISTRIES", "exact = False",
             test("test_matrix_registry", "RegistryChecks.test_search_and_plan"),
             "I1 搜索结果须属于实际版本"),
        Case("I2", "精确快照缺席时重用未来版本", "core/item_dictionary.py",
             "if exact and not self.legacy_item_registry:", "if False:",
             test("test_matrix_registry", "RegistryChecks.test_missing_or_wrong_snapshot"),
             "I2 不得用共享展示表兜底缺失或错版的快照"),
        Case("L1", "不认旧版难度回执", "core/world_admin.py",
             "Set game difficulty to|Set difficulty to", "Set difficulty to",
             world("test_legacy_fixed_templates"), "L1 旧版固定世界模板应可执行"),
        Case("L2", "通用命令误享世界模板特例", "main.py",
             'if source == "web_world_admin":', 'if source in ("web_world_admin", "mc_execute_command"):',
             world("test_legacy_template_scope"), "L2 世界模板不可放宽通用命令限制"),
        Case("L3", "旧版允许未引入的规则", "core/world_admin.py",
             "if rule is None or _rule_unavailable(rule, caps):", "if rule is None:",
             world("test_legacy_template_scope"), "L3 旧版世界模板须逐名逐值验证"),
        Case("L4", "把可配置探针当作固定世界模板", "core/player_admin.py",
             'source="web_world_probe" if source == "web_world_admin" else source', "source=source",
             world("test_legacy_template_scope"), "L4 探针不属于世界模板"),
        Case("L5", "预览放过被限制的操作", "core/world_admin.py",
             'blocked = player_admin._guard(plugin, command, source="web_world_admin")', 'blocked = ""',
             world("test_policy_blocks_preview"), "L5 被限制的世界命令不能通过预览"),
        Case("U1", "漏识别只读查询的完整用法行", "core/command_result.py",
             "if usage and any(usage.fullmatch", "if False and any(usage.fullmatch",
             receipt("test_query_usage"), "U1 完整旧版查询用法行应识别为语法拒绝"),
        Case("U2", "混合回执进入幂等兜底", "core/workflow.py",
             "if out_s or not (is_idempotent_command(cmd)", "if not (is_idempotent_command(cmd)",
             receipt("test_partial_or_mixed_reply_must_never_allow_retry"), "U2 边界不明或混合回包不可重发"),
        Case("U3", "任何命令都按时间查询处理", "core/command_result.py",
             "in _LEGACY_QUERY_USAGE if query.fullmatch(cmd)", "in _LEGACY_QUERY_USAGE",
             receipt("test_usage_in_other_output_is_not_retry_evidence"), "U3 无关用法文本不能授权重试"),
        Case("U4", "终端把不支持的写法判成缺少整条命令", "core/server_card.py",
             "if text and is_legacy_query_usage(command, text):", "if False:",
             receipt("test_query_usage"), "U4 区分查询写法无效和命令不存在"),
        Case("M1", "冻结开关与时间流逝方向相同", "core/world_admin.py",
             'requested = value == "off"', 'requested = value == "on"',
             test("test_v0450_world", "WorldCheck.test_freeze_12111_uses_exact_rule_and_readback"),
             "M1 预览须按新版时间流逝规则反转冻结值"),
        Case("M2", "新版冻结信任与请求相反的回读", "core/world_admin.py",
             "matches_readback = actual == requested", "matches_readback = True",
             world("test_freeze_12111_uses_exact_rule_and_readback"), "M2 回执和回读必须同时匹配新版规则"),
        Case("M3", "新版冻结再次无条件禁用", "pages/mc_control/index.html",
             'const reason = disabled?.[action]?.[value] || "";',
             'const reason = disabled?.[action]?.[value] || (action === "freeze" ? "只读" : "");',
             test("ui_world_check", "modern_freeze"), "M3 新版冻结按钮应跟随后端能力"),
        Case("N1", "NeoForge 标签退回 Forge", "main.py",
             'return f"MC {m[3]} · {m[1]} {m[2]}"', 'return f"MC {m[3]} · Forge {m[2]}"',
             (sys.executable, "-B", "-X", "utf8", "tests/test_v0237_log_archive_version.py"),
             "N1 当前和归档日志保留 NeoForge 名称"),
        Case("C1", "丢失 1.8.9 累计时间归一化", "core/command_result.py",
             "return divmod(ticks, 24000)", "return None, ticks",
             test("test_v0530_world", "WorldClockChecks.test_cumulative_time_189"),
             "C1 1.8.9 从累计时间读出天数和日内时间"),
        Case("C2", "概览卡片不传入版本", "core/server_card.py",
             "daytime = await _probe_daytime(rcon, plugin)", "daytime = await _probe_daytime(rcon)",
             test("test_v0530_world", "WorldClockChecks.test_cumulative_time_189"),
             "C2 服务器卡同步换算累计时间"),
        Case("K1", "踢出只即时读一次名单", "core/player_admin.py",
             "for delay in (0, 0.06, 0.12):", "for delay in (0,):",
             test("test_v0260_player_admin", "PlayerAdminCheck.test_kick_delayed_departure"),
             "K1 踢出后延迟离线应确认"),
        Case("K2", "重连后的空名单也用来确认之前的踢出", "core/player_admin.py",
             'and getattr(rcon, "_connected_at", None) == connected_at)', 'and True)',
             test("test_v0260_player_admin", "PlayerAdminCheck.test_kick_readback_stops_on_target_change"),
             "K2 变更目标或不完整名单不得确认踢出"),
        Case("K3", "踢出回执边界不明时仍信任空名单", "core/player_admin.py",
             'incomplete_kick = action == "kick" and reply.verdict.boundary_confirmed is not True',
             "incomplete_kick = False",
             test("test_v0260_player_admin", "PlayerAdminCheck.test_kick_readback_stops_on_target_change"),
             "K2 变更目标或不完整名单不得确认踢出"),
        Case("F1", "Forge 总计标签不认冒号前的空白", "core/tps_parse.py",
             r"Overall[ \t]*:", "Overall:",
             test("test_v0400_tps_probe", "TpsChecks.test_legacy_forge_overall"),
             "F1 旧 Forge 拼接回包必须读取带空格的总计"),
    ]
