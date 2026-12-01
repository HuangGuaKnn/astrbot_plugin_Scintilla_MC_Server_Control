"""TPS/MSPT 并排、只读补跳和采样说明的反向验证。"""
import sys

from mutation_all import Case


def mutation_cases():
    python = (sys.executable, "-B", "-X", "utf8")
    backend = (*python, "tests/test_v0400_tps_probe.py")
    browser = (*python, "tests/ui_server_card_check.py")
    path = "core/server_card.py"
    tps_value = 'tps = f"{result.tps_1m:.1f}" if result.tps_1m is not None else "—"'
    mspt_value = 'mspt = f"{result.mspt:.1f} ms" if result.mspt is not None else "—"'
    guard = '        if tps_only is not None and source != "mspt":\n            continue'
    cases = [
        ("V1", "主值改成带空格的分隔符",
         'return f"{tps}/{mspt}"', 'return f"{tps} / {mspt}"',
         "test_forge_both_entries", "V1 两个指标按指定格式并排"),
        ("V2", "用零显示缺失的 MSPT", mspt_value, mspt_value.replace('"—"', '"0"'),
         "test_failed_supplement_preserves_tps_and_states", "V2 MSPT 缺失必须显示全角破折号"),
        ("V3", "由 MSPT 给缺失的 TPS 补数", tps_value,
         tps_value.replace('else "—"', 'else (f"{min(20.0, 1000 / result.mspt):.1f}" if result.mspt else "—")'),
         "test_mspt_only_has_its_own_value_and_window", "V3 MSPT 有值时 TPS 也必须保持缺失"),
        ("V4", "由 MSPT 覆盖已经实测的 TPS", tps_value,
         'tps = f"{min(20.0, 1000 / result.mspt):.1f}" if result.mspt else "20.0"',
         "test_mspt_does_not_change_tps_and_has_independent_health_warning", "V4 MSPT 变化不能修改实测 TPS"),
        ("V5", "补探针时额外发送写命令（假 RCON）", guard,
         guard + '\n        if tps_only is not None:\n            await rcon.command("time set day")',
         "test_mspt_supplement_keeps_separate_sources_and_windows", "V5 补跳只能额外发一次只读 /mspt"),
        ("V5", "遗漏补跳失败说明",
         'note=f"/mspt 补跳失败（{attempts[-1].note}）"', 'note=attempts[-1].note',
         "test_failed_supplement_preserves_tps_and_states", "V5 补跳失败保留明确说明"),
        ("V6", "隐藏独立的高 MSPT 说明", "        if result.mspt > 50:", "        if False:",
         "test_mspt_does_not_change_tps_and_has_independent_health_warning", "V6 高 MSPT 独立提示"),
    ]
    return [
        Case(key, label, path, before, after, (*backend, f"TpsChecks.{test}"), marker, backend)
        for key, label, before, after, test, marker in cases
    ] + [
        Case("P3-ui", "用单一命令覆盖两个采样来源", "pages/mc_control/index.html",
             '? `TPS ${f.tps_source} · MSPT ${f.mspt_source}`', '? f.source',
             browser, "监控 TPS/MSPT 必须分别标明不同命令来源", browser),
        Case("V6-ui", "取消高 MSPT 的独立强调", "pages/mc_control/index.html",
             "f.mspt_high === true", "f.mspt_high === false",
             browser, "监控 MSPT 高负载须有独立强调", browser),
    ]
