"""发版体检修复的反向判据。"""
import sys

from mutation_all import Case


def mutation_cases():
    python = (sys.executable, "-B", "-X", "utf8")
    backend = (*python, "tests/test_v0261_release_fixes.py")
    browser = (*python, "tests/ui_player_admin_check.py", "F7")
    admin, api, page = "core/player_admin.py", "core/web_api.py", "pages/mc_control/index.html"

    def unit(key, title, path, before, after, method, marker):
        return Case(key, title, path, before, after, (*backend, f"ReleaseBanChecks.{method}"), marker, backend)

    return [
        unit("F1", "IP 名单重新选取连接", admin,
             "_append_ip_bans(plugin, result, rcon, remote=remote, target_is_current=target_is_current)",
             "_append_ip_bans(plugin, result, None, remote=remote, target_is_current=target_is_current)",
             "test_ban_subsets_use_one_connection_even_with_new_lookup", "F1 玩家与 IP 名单必须来自同一连接"),
        unit("F2", "换代后的名单回包继续读取本地详情", admin,
             "    if target_is_current is not None and not target_is_current():\n"
             "        raise RconError(STALE_TARGET_NOTE, phase=RconError.PHASE_CONNECT)",
             "    if False:\n        raise RconError(STALE_TARGET_NOTE, phase=RconError.PHASE_CONNECT)",
             "test_refresh_invalidation_discards_rows_and_skips_file_read", "F2 读取中换代后不得再取另一份本地详情"),
        unit("F3", "用过期名单向新服务器生成预览", api,
             '            if not self._player_roster_matches(body.get("target_stamp"), token_for, target_is_current):',
             "            if False:",
             "test_preview_requires_the_stamp_of_the_displayed_roster", "F3 旧名单不得签发新目标的操作预览"),
        unit("F4", "单条回读耗尽批次预算后继续等待", admin,
             "budget = asyncio.timeout_at(deadline)", "budget = asyncio.timeout(None)",
             "test_timeout_on_roster_read_reports_all_unissued_and_unlocks", "F4 批量解封不得超过执行预算"),
        unit("F5", "超时后把已发解封归为未执行", admin,
             '        if batch_planned is not None and not result.get("_write_started"):',
             "        if batch_planned is not None:",
             "test_timeout_after_write_preserves_uncertain_receipt_and_never_resends",
             "F5 发包后超时必须保留未确认状态"),
        unit("F6", "用未执行的解封覆盖已确认封禁的审计", admin,
             '            if action not in _BAN_AUDIT_ACTIONS or row.get("state") == "not_run":',
             "            if action not in _BAN_AUDIT_ACTIONS:",
             "test_not_run_audit_keeps_last_verified_ban_metadata", "F6 未执行的解封不能撤销已确认的历史封禁"),
        Case("F7", "浏览器在一组到期后仍提交下一组", page,
             "}else if(reply?.budget_exhausted){", "}else if(false){", browser,
             "F7 一组超时后不得提交剩余组", browser),
        Case("F8", "旧 SDK 启动时缺少日志器回退", "main.py",
             '        if not hasattr(self, "logger"):\n            self.logger = astrbot_logger',
             "        pass", (*backend, "ReleaseSdkChecks.test_starts_on_sdk_without_instance_logger"),
             "F8 旧 SDK 缺少实例日志器时必须回退到 AstrBot 日志器", backend),
    ]
