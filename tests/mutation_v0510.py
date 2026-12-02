"""AstrBot 4.30 A 步的反向判据。"""
import sys

from mutation_all import Case


def mutation_cases():
    backend = (sys.executable, "-B", "-X", "utf8", "tests/test_v0510_astrbot_paths.py")
    paths = "core/astrbot_paths.py"

    def case(key, title, path, before, after, method, marker):
        command = (*backend, f"AstrbotCompatibilityChecks.{method}")
        return Case(key, title, path, before, after, command, marker, backend)

    return [
        case("A1", "只认公开目录接口", paths,
             "    except Exception:  # noqa: BLE001 - 接口不可用时沿用旧 SDK 的路径。\n        try:",
             "    except Exception:\n        raise\n        try:",
             "test_legacy_path_when_public_module_has_no_export", "A1 公开接口缺失时必须沿用旧版数据根目录"),
        case("A1", "跳过公开目录接口", paths,
             "from astrbot.api.util import get_astrbot_data_path",
             "from astrbot.core.utils.astrbot_path import get_astrbot_data_path",
             "test_public_api_takes_precedence_and_logs_source", "A1 同时有新旧接口时必须优先使用公开接口"),
        case("A3", "从插件专用目录反推时偏离原 data 根目录", paths,
             "root = plugin_data.parent.parent", "root = plugin_data.parent",
             "test_star_tools_fallback_keeps_all_three_paths", "A3 三处解析必须得到原有 config 路径"),
        case("A4", "市场元数据漏掉问题反馈链接", "metadata.yaml",
             "  issues: https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/issues", "",
             "test_market_metadata_declares_supported_fields", "A4 市场分类、真实项目链接与贡献者字段必须齐全"),
        case("A5", "配置 schema 恢复成旧 SDK 不认识的 dict", "_conf_schema.json",
             '        "type": "string",\n        "invisible": true,\n        "default": ""',
             '        "type": "dict",\n        "invisible": true,\n        "default": {}',
             "test_native_schema_keeps_session_preferences_without_dict_type", "A5 旧 SDK 必须能读取会话播报配置"),
        case("A6", "目录解析遗漏来源日志", paths,
             '    logger.debug("数据目录来源：%s", source)', "    pass",
             "test_public_api_takes_precedence_and_logs_source", "A6 debug 日志必须标明数据目录来源"),
    ]
