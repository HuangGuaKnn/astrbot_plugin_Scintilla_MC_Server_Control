"""后置哨兵、只读取样与批量隔离的反向验证。"""
import sys

from mutation_all import Case


def mutation_cases():
    python = (sys.executable, "-B", "-X", "utf8")
    transport = (*python, "tests/test_v0460_rcon.py")
    world = (*python, "tests/test_v0450_world.py")
    runtime_ui = (*python, "tests/ui_fp_notice_check.py")
    world_ui = (*python, "tests/ui_world_check.py")
    rcon, admin, page = "core/rcon.py", "core/world_admin.py", "pages/mc_control/index.html"
    read_row = "        return await _read_game_rule(plugin, key, rule, caps, rcon, sample=True)"
    command_locked = "return await self._command_locked(command, timeout, sample=sample, target_is_current=target_is_current)"
    read_budget = ("                data, rcon = await asyncio.wait_for(\n"
                   "                    _sample_game_rule(plugin, key, rule, caps, rcon), timeout=deadline - loop.time(),\n"
                   "                )")

    def wire(key, label, before, after, test, marker):
        return Case(key, label, rcon, before, after, (*transport, f"RconChecks.{test}"), marker, transport)

    def world_case(key, label, before, after, test, marker):
        return Case(key, label, admin, before, after, (*world, f"WorldCheck.{test}"), marker, world)

    return [
        wire("R1", "正式响应到达前先发送哨兵",
             "        discarded_samples = 0\n\n        while True:",
             "        discarded_samples = 0\n"
             "        if probe_id is not None:\n"
             "            await self._send_command_packet(probe_id, self.probe_command, budget)\n"
             "            command_seen = True\n\n"
             "        while True:",
             "test_probe_waits_for_first_frame_and_keeps_the_tail", "R1 收到首帧之前不能发送哨兵"),
        Case("R2", "隐藏已自动降级的标记", page, "⚠ 已自动降级</span>", "⚠ 静默窗口</span>",
             runtime_ui, "自动降级：显示「已自动降级」", runtime_ui),
        wire("R3", "读失败后重发已发送的命令",
             "                " + command_locked,
             "                try:\n"
             "                    " + command_locked + "\n"
             "                except RconError:\n"
             "                    " + command_locked,
             "test_write_eof_is_never_replayed_and_records_diagnostics", "R3 发出后遇到 EOF 不得重复发送写命令"),
        world_case("R3", "删除写操作回执未确认的提示",
                   '        ack["note"] = f"写操作回执未确认：{ack[\'note\']}"',
                   '        ack["note"] = "已送达"',
                   "test_write_eof_is_visible_and_audited_as_unconfirmed", "R3 读回现状不能替代原写入回执"),
         world_case("R4", "恢复首条读失败后的整组短路",
                    read_budget, read_budget + '\n'
                    '                if data["state"] == server_card.STATE_UNREACHABLE:\n'
                    '                    deadline = loop.time()',
                   "test_rule_batch_reads_past_disconnect_and_unsupported_rule", "R4 读取失败之后的规则必须独立查询"),
        wire("R5", "EOF 日志丢失读侧关闭状态",
             'parts.append(f"at_eof={self._reader.at_eof() if self._reader is not None else None}")',
             'parts.append("at_eof=unknown")',
             "test_write_eof_is_never_replayed_and_records_diagnostics", "R5 关连接前的 EOF 诊断必须保留 at_eof=True"),
        world_case("R6", "遗漏 1.21.11 冻结时间的命名提示",
                   'return "该世代已将 doDaylightCycle 更名为 minecraft:advance_time"',
                   'return "该世代的冻结时间规则已改名"',
                   "test_degraded_states_and_command_guard", "R6 新版冻结时间必须提示改名"),
        world_case("R6", "跳过旧世代的最低版本门控",
                   "if caps.mc and not caps.at_least(rule.minimum):", "if False:",
                   "test_game_rules_reads_current_values_and_respects_version", "R6 旧版规则仍须受最低版本门控"),
        Case("R6", "监控把 tick query 的目标速率当成实测 TPS", "core/server_card.py",
             '                values["boundary_confirmed"] = False',
             '                values["boundary_confirmed"] = False\n'
             '                if source == "tick query":\n'
             '                    values["tps_1m"] = 20.0',
             (*transport, "RconChecks.test_tick_sample_preserves_mspt_only"),
             "R6 监控取样的 tick query 只提供 MSPT", transport),
        wire("R8", "把首帧展示值标成可靠边界",
             '                        self._sample_ids.append(req_id)\n                        return payload',
             '                        self._sample_ids.append(req_id)\n'
             '                        self.last_boundary_confirmed = True\n                        return payload',
             "test_samples_have_no_probe_and_late_chunks_do_not_enter_other_replies", "R8 只读取样不能标为已确认"),
        wire("R8", "让迟到的采样分片打断下一条命令",
             "if resp_type == PACKET_RESPONSE and resp_id in self._sample_ids:", "if False:",
             "test_samples_have_no_probe_and_late_chunks_do_not_enter_other_replies", "R8 迟到的只读分片不得影响"),
        wire("R8", "允许写命令进入仅展示的短查询",
             "if command not in _SAMPLE_COMMANDS and _SAMPLE_RULE.fullmatch(command) is None:", "if False:",
             "test_samples_have_no_probe_and_late_chunks_do_not_enter_other_replies", "R8 写命令不能进入只读取样"),
        Case("R8", "世界规则批量回到逐条发哨兵", admin, read_row, read_row.replace("sample=True", "sample=False"),
             (*transport, "RconChecks.test_world_rules_sample_but_writes_and_readback_require_boundary"),
             "R8 世界页仍要显示成功解析的只读值", transport),
        Case("R8", "将封禁名单错误切到首帧取样", "core/player_admin.py",
             'listed = await _read_roster(plugin, "banlist players", rcon, audit_scope=remote, target_is_current=target_is_current)',
             'listed = await _read_roster(plugin, "banlist players", rcon, sample=True, audit_scope=remote, target_is_current=target_is_current)',
             (*transport, "RconChecks.test_players_sample_only_for_display_and_fall_back_on_incomplete_list"),
             "R8 封禁名单必须走完整回读", transport),
        Case("R8", "世界规则隐藏边界未确认", page,
             '? \'<span class="muted">响应边界未确认</span>\' : "";',
             '? \'\' : "";',
             (*world_ui, "advanced_gamerules"), "R8 只读规则必须提示边界未确认", world_ui),
    ]
