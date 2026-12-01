"""Mutations for the old IP roster and remote ban evidence."""
import sys

from mutation_all import Case


def mutation_cases():
    suite = (sys.executable, "-B", "-X", "utf8", "tests/test_v0500_ban_details.py")
    core = "core/player_admin.py"

    def case(key, title, before, after, method, marker):
        return Case(key, title, core, before, after, (*suite, f"BanDetailsChecks.{method}"), marker, suite)

    parse_legacy = "    legacy = _LEGACY_IP_BANS.fullmatch(clean)\n    if legacy:\n"
    normalize = "            addresses = [normalize_ip(part) for part in _joined_names(legacy[2])]"
    count = "        if len(addresses) != expected or len(set(addresses)) != expected:"
    parse_modern = "    modern = _MODERN_BANS.fullmatch(text)\n    if not modern:\n        return None\n    names = []"
    conflict = '            item["detail_conflict"] = "服务端理由与本插件历史操作不同，以服务端为准"'
    hint = '                    readback.update(note=f"疑似 {name} 格式（未核验），已保留服务器原文", note_tone="warn")'

    return [
        case("D1", "旧版 0 条被当成认不出", parse_legacy,
             parse_legacy + "        if not legacy[2]:\n            return None\n",
             "test_legacy_empty_reports_empty", "D1 实包确认的旧版 IP 空名单必须显示名单为空"),
        case("D2", "旧版名单把 and 当成地址的一部分", normalize,
             '            addresses = [normalize_ip(part) for part in legacy[2].split(",")]',
             "test_legacy_list_normalizes_all_targets", "D2 旧版 IP 名单缺失或截断"),
        case("D3", "旧版名单跳过声明数量", count,
             "        if len(addresses) != len(set(addresses)):",
             "test_legacy_bad_count_preserves_raw", "D3 地址数与声明不符时必须整条认不出"),
        case("D4", "旧版名单悄悄丢弃非法地址", normalize,
             "            addresses = []\n"
             "            for part in _joined_names(legacy[2]):\n"
             "                try:\n"
             "                    addresses.append(normalize_ip(part))\n"
             "                except ValueError:\n"
             "                    continue",
             "test_legacy_invalid_entry_is_never_dropped", "D4 非法或重复地址不得静默过滤后报成功"),
        case("D5", "按词组硬拆黏连玩家名单", parse_modern,
             parse_modern.replace("    names = []", '    if int(modern[1]) > 1 and "\\n" not in modern[2]:\n'
                                  "        return _BAN_ENTRY_NAME.findall(modern[2])\n    names = []"),
             "test_glued_multiple_only_preserves_raw", "D5 黏连名单无法核对时只准保留原文"),
        case("D6", "把审计操作时间填进封禁时间", '        item["recent_operation"] = operation',
             '        item["recent_operation"] = operation\n        item["created"] = operation["ts"]',
             "test_audit_reports_operation_time_separately", "D6 审计操作时间不得进入服务器封禁或到期字段"),
        case("D7", "发生冲突时用台账覆盖服务器理由", conflict,
             conflict + '\n            item["reason"] = operation["reason"]',
             "test_server_reason_prevails_on_conflict", "D7 冲突应保留服务端理由并提示差异"),
        case("D8", "把未核验第三方格式当成成功", hint,
             hint.replace("readback.update(note=", "readback.update(state=server_card.STATE_OK, note="),
             "test_unverified_plugin_shape_is_only_a_hint", "D8 未核验第三方只准显示格式提示和原文"),
    ]
