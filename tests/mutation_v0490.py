"""封禁页批量解封的反向判据。"""
import sys

from mutation_all import Case


def mutation_cases():
    python = (sys.executable, "-B", "-X", "utf8")
    backend = (*python, "tests/test_v0490_ban_batch.py")
    browser = (*python, "tests/ui_player_admin_check.py")
    page, admin, api = "pages/mc_control/index.html", "core/player_admin.py", "core/web_api.py"

    def unit(key, title, path, before, after, method, marker):
        return Case(key, title, path, before, after, (*backend, f"BanBatchChecks.{method}"), marker, backend)

    def ui(key, title, before, after, method, marker):
        command = (*browser, method)
        return Case(key, title, page, before, after, command, marker, command)

    failed_read = "test_one_failed_readback_does_not_impair_other_rows"
    interval = "                await asyncio.sleep(BATCH_UNBAN_INTERVAL)"
    return [
        ui("B1", "全选将其他页条目一并勾选",
           "setBanBatchSelection(new Set(event.target.checked ? banPageTargets.keys() : []));",
           "setBanBatchSelection(new Set(event.target.checked ? banItems.map(item => banBatchKind(item) + ':' + item.name.toLowerCase()) : []));",
           "B1", "B1 全选只能选当前页"),
        unit("B2", "回读失败后中断后续解封", admin, interval,
             '                if result["state"] == server_card.STATE_UNREACHABLE:\n                    break\n' + interval,
             failed_read, "B2 单条回读失败不能把错误扩散到其他行"),
        unit("B3", "旧确认跳过目标和命令组校验", api,
             "            if not hmac.compare_digest(token, token_for([kind, requested, commands])):",
             "            if False:", "test_confirmation_rejects_changed_target",
             "B3 配置换代必须使旧批量确认失效"),
        ui("B3", "允许两组预览来自不同 RCON 目标",
           "if(new Set(previews.map(preview => preview.target_stamp)).size !== 1){", "if(false){",
           "B3", "B3 两组预览目标不一致时必须暂停确认"),
        unit("B4", "跳过项目时不写审计", admin,
             '        if "batch_kind" in result:\n            record["params"] = {"kind": result["batch_kind"]}',
             '        if "batch_kind" in result:\n            if result["state"] == "skipped":\n                return\n'
             '            record["params"] = {"kind": result["batch_kind"]}',
             "test_absent_targets_are_audited_without_sending_and_ips_use_their_roster",
             "B4 跳过项也必须各有一条审计"),
        unit("B4", "玩家管理审计漏脱敏", admin,
             '            "confirmed": result["confirmed"],\n            "raw_excerpt": _redact(result["raw"])[:200],',
             '            "confirmed": result["confirmed"],\n            "raw_excerpt": result["raw"][:200],',
             failed_read, "B4 审计摘要中的地址必须脱敏"),
        unit("B5", "去掉后端批量条目上限", admin, "if len(names) > BATCH_UNBAN_LIMIT:", "if False:",
             "test_batch_validates_count_and_target_format_before_rcon", "B5 后端必须拒绝 51 条"),
        ui("B5", "浏览器全选绕过上限", "if(next.size > banBatchOptions.limit){", "if(false){",
           "B5", "B5 本页超限必须在浏览器拦截"),
        unit("B5", "移除批次发包间隔", admin, interval, "                pass",
             "test_batch_paces_writes", "B5 每条之间必须留出最小间隔"),
        unit("B6", "批量路由跳过管理员检查", api,
             "    async def player_ban_batch(self):\n        actor = self._player_admin_username()\n        if not actor:",
             "    async def player_ban_batch(self):\n        actor = self._player_admin_username()\n        if False:",
             "test_batch_routes_require_dashboard_admin", "B6 无权限直接 POST 必须 403"),
        ui("B7", "未回读标成已确认",
           'const label = confirmed ? "已确认" : row.state === "ok" ? "未回读" : row.state_label;',
           'const label = confirmed ? "已确认" : row.state === "ok" ? "已确认" : row.state_label;',
           "B1", "B7 未回读不许标已确认"),
        unit("B8", "名单不可读也签发批量预览", admin,
             '    if not _confirmed_ban_roster(listed):\n        return {"ok": False, "error": "封禁名单不可读',
             '    if False:\n        return {"ok": False, "error": "封禁名单不可读',
             "test_unreadable_roster_refuses_preview_and_stops_only_its_row", "B8 名单不可读必须暂停预览"),
        ui("B8", "未核实的名单允许批量选择",
           "if(canAct && banBatchOptions?.[kind] === true) banPageTargets.set(key, item);",
           "if(canAct) banPageTargets.set(key, item);",
           "B8", "B8 名单不可读必须暂停批量选择"),
    ]
