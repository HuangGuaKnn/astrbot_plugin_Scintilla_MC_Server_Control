"""收尾修复的反向判据。"""
import sys

from mutation_all import Case


def mutation_cases():
    python = (sys.executable, "-B", "-X", "utf8")
    backend = (*python, "tests/test_closeout_repairs.py")
    world = (*python, "tests/ui_world_check.py")
    player = (*python, "tests/ui_player_admin_check.py")
    api, rcon = "core/web_api.py", "core/rcon.py"
    card, page = "core/server_card.py", "pages/mc_control/index.html"
    package = "run_release_verify.py"
    binding_test = "test_both_confirmations_are_bound_to_the_preview_target"
    package_test = "test_release_archive_checks_real_runtime_dependencies_and_assets"

    def regression(key, label, path, before, after, method, marker, cls="CloseoutChecks"):
        return Case(key, label, path, before, after, (*backend, f"{cls}.{method}"), marker, backend)

    return [
        regression("F1", "确认签名忽略配置代次", api, "command, id(rcon), generation]", "command, id(rcon)]",
                   binding_test, "F1 配置换代后旧确认必须失效"),
        regression("F1", "世界确认跳过签名核对", api,
                   "                if not preview and not hmac.compare_digest(token, token_for(expected)):",
                   "                if False:", binding_test, "F1 配置换代后旧确认必须失效"),
        regression("F1", "玩家确认跳过签名核对", api,
                   "            if not hmac.compare_digest(token, token_for(expected)):",
                   "            if False:", binding_test, "F1 配置换代后旧确认必须失效"),
        regression("F1", "认证完成后不再检查写入目标", rcon,
                   '        if target_is_current is not None and not target_is_current():\n'
                   '            raise RconError(STALE_TARGET_NOTE, phase=RconError.PHASE_CONNECT)\n'
                   '        assert self._writer is not None',
                   '        assert self._writer is not None',
                   "test_setting_change_during_connection_prevents_socket_write",
                   "F1 认证后目标已变更时必须在写 socket 前拒绝"),
        Case("F1", "世界确认不送回预览令牌", page, "expected_command:command, preview_token:token",
             "expected_command:command", (*world, "settings"), "F1 世界确认必须带回预览令牌", (*world, "settings")),
        Case("F1", "玩家确认不送回预览令牌", page, "      preview_token: selection.token,\n", "",
             (*player, "P10"), "F1 玩家确认必须带回预览令牌", (*player, "P10")),
        regression("F2", "规则读取恢复无限整组等待", "core/world_admin.py",
                   "timeout=deadline - loop.time()", "timeout=None",
                   "test_rule_group_deadline_releases_world_lock_and_marks_unread_rules",
                   "F2 规则组必须在总预算内结束"),
        regression("F2", "取消认证时遗留 socket", rcon,
                   "        except asyncio.CancelledError:\n            self._close_socket()\n            raise\n"
                   "        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as e:",
                   "        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as e:",
                   "test_cancelled_rcon_login_closes_the_socket", "F2 批次取消认证后不能遗留半开连接"),
        Case("F3", "世界页桥接失败后重发查询", page,
             '  if(mode === "bridge") return bridgeRequest("GET", endpoint, params, 15000);',
             '  if(false) return bridgeRequest("GET", endpoint, params, 15000);',
             (*world, "bridge_timeout"), "F3 世界页桥接超时后不能重复读", (*world, "bridge_timeout")),
        regression("F4", "管理名册重新采用首帧名字", api,
                   "self.plugin, rcon, management=True, target_is_current=target_is_current,",
                   "self.plugin, rcon, management=False, target_is_current=target_is_current,",
                   "test_management_roster_reads_full_names_and_keeps_idle_read_only",
                   "F4 管理名单必须读取完整名字"),
        Case("F4", "未确认名单也开放行内操作", page,
             "const actionable = admin && online.boundary_confirmed === true;", "const actionable = admin;",
             (*player, "F4"), "F4 未确认的名字不能用于行内管理", (*player, "F4")),
        regression("F5", "完整命令丢失 idle 边界状态", card,
                   'return False if sampled else getattr(rcon, "last_boundary_confirmed", None)',
                   "return False if sampled else None", "test_monitor_and_chat_report_idle_reply_boundary",
                   "F5 idle 读数须保留未确认边界"),
        regression("F5", "忽略 MSPT 补跳返回的边界", card,
                   "boundary_confirmed=False if boundary is False else tps_only.boundary_confirmed",
                   "boundary_confirmed=tps_only.boundary_confirmed", "test_monitor_and_chat_report_idle_reply_boundary",
                   "F5 MSPT 补跳的未确认边界不能被 TPS 覆盖"),
        regression("F6", "旧 WebUI 处理器跳过终止态检查", api,
                   '            if getattr(self.plugin, "_terminated", False):', '            if False:',
                   "test_old_web_routes_are_gated_and_new_registration_works", "F6 停用后保留的旧路由必须拒绝请求"),
        regression("F7", "默认模式预览遗漏在线玩家提示", "core/world_admin.py",
                   '                result["warning"] = _DEFAULT_MODE_WARNING', "                pass",
                   "test_default_mode_preview_includes_active_player_scope", "F7 默认游戏模式预览须提示作用范围"),
        regression("F8", "归档放过缺失的导入模块", package,
                   "            missing.extend(path for path in imports_missing if path not in missing)",
                   "            pass", package_test, "F8 缺运行依赖的包必须判红", cls="PackageChecks"),
        regression("F8", "归档放过缺失的依赖清单", package,
                   '"_conf_schema.json", "requirements.txt",\n                 "core/__init__.py"',
                   '"_conf_schema.json",\n                 "core/__init__.py"',
                   package_test, "F8 缺运行依赖的包必须判红", cls="PackageChecks"),
        regression("F8", "归档放过内审目录", package,
                   'return (name.startswith("_internal/") or name.startswith("VERIFY_")',
                   'return (name.startswith("VERIFY_")',
                   "test_archive_rejects_nested_internal_documents", "F8 发布包内的内部目录必须判红",
                   cls="PackageChecks"),
    ]
