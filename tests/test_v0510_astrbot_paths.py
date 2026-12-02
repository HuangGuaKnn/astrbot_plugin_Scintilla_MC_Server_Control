"""Regression checks for SDK path compatibility and marketplace metadata."""
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import Mock, patch

import yaml

from _paths import PLUGIN_DIR, add_sys_paths, require_app

require_app()
add_sys_paths()

from astrbot.core.config.astrbot_config import AstrBotConfig, DEFAULT_VALUE_MAP
from astrbot_plugin_Scintilla_MC_Server_Control import main
from astrbot_plugin_Scintilla_MC_Server_Control.core import astrbot_paths, web_api

PUBLIC = "astrbot.api.util"
LEGACY = "astrbot.core.utils.astrbot_path"
DATA = Path("AstrBot with spaces") / "data"
PLUGIN = "astrbot_plugin_Scintilla_MC_Server_Control"


def sdk_path_module(name, root=None):
    module = ModuleType(name)
    if root is not None:
        module.get_astrbot_data_path = Mock(return_value=os.fspath(root))
    return module


class AstrbotCompatibilityChecks(unittest.TestCase):
    def test_public_api_takes_precedence_and_logs_source(self):
        public = sdk_path_module(PUBLIC, DATA)
        legacy = sdk_path_module(LEGACY, DATA.parent / "old_data")
        with patch.dict(sys.modules, {PUBLIC: public, LEGACY: legacy}), \
             patch.object(astrbot_paths.logger, "debug") as debug:
            actual = astrbot_paths.astrbot_data_dir()
        if actual != DATA or legacy.get_astrbot_data_path.called:
            raise AssertionError("A1 同时有新旧接口时必须优先使用公开接口")
        public.get_astrbot_data_path.assert_called_once_with()
        if debug.call_args is None or debug.call_args.args != ("数据目录来源：%s", PUBLIC):
            raise AssertionError("A6 debug 日志必须标明数据目录来源")

    def test_legacy_path_when_public_module_has_no_export(self):
        public = sdk_path_module(PUBLIC)
        legacy = sdk_path_module(LEGACY, DATA)
        with patch.dict(sys.modules, {PUBLIC: public, LEGACY: legacy}), \
             patch.object(astrbot_paths.logger, "debug") as debug:
            try:
                actual = astrbot_paths.astrbot_data_dir()
            except ImportError as exc:
                raise AssertionError("A1 公开接口缺失时必须沿用旧版数据根目录") from exc
        if os.fsencode(actual) != os.fsencode(DATA):
            raise AssertionError("A1 公开接口缺失时必须沿用旧版数据根目录")
        legacy.get_astrbot_data_path.assert_called_once_with()
        debug.assert_called_once_with("数据目录来源：%s", "legacy")

    def test_star_tools_fallback_keeps_all_three_paths(self):
        plugin_dir = DATA / "plugin_data" / PLUGIN
        config = DATA / "config"
        api = web_api.McControlWebApi(None)
        with patch.dict(sys.modules, {PUBLIC: None, LEGACY: None}), \
             patch.object(astrbot_paths.StarTools, "get_data_dir", return_value=plugin_dir) as get_plugin_dir, \
             patch.object(astrbot_paths.logger, "debug") as debug:
            resolved = (
                main.McControlPlugin._cfg_path(None),
                api._cfg_path(),
                api._legacy_ui_pref_path(),
            )
        expected = (
            config / f"{PLUGIN}_config.json",
            config / f"{PLUGIN}_config.json",
            config / api.UI_PREF_NAME,
        )
        if resolved != expected or tuple(map(os.fsencode, resolved)) != tuple(map(os.fsencode, expected)):
            raise AssertionError("A3 三处解析必须得到原有 config 路径")
        self.assertEqual([call.args for call in get_plugin_dir.call_args_list], [(PLUGIN,)] * 3)
        self.assertEqual([call.args for call in debug.call_args_list], [("数据目录来源：%s", "StarTools")] * 3)

    def test_market_metadata_declares_supported_fields(self):
        metadata = yaml.safe_load((PLUGIN_DIR / "metadata.yaml").read_text(encoding="utf-8"))
        repo = f"https://github.com/HuangGuaKnn/{PLUGIN}"
        if (metadata.get("category") != "game" or metadata.get("contributors") != []
                or metadata.get("links") != {"homepage": repo, "issues": f"{repo}/issues"}):
            raise AssertionError("A4 市场分类、真实项目链接与贡献者字段必须齐全")
        self.assertEqual(metadata["astrbot_version"], ">=4.26.0")

    def test_native_schema_keeps_session_preferences_without_dict_type(self):
        schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8"))
        item = schema["notify"]["items"]["notify_target_events"]
        schema = {"notify": {"type": "object", "items": {"notify_target_events": item}}}
        preferences = {"Example:GroupMessage:100000001": [], "Example:FriendMessage:100000002": ["command"]}
        with TemporaryDirectory() as directory, patch.dict(DEFAULT_VALUE_MAP):
            DEFAULT_VALUE_MAP.pop("dict", None)
            config_path = Path(directory) / "saved.json"
            config_path.write_text(json.dumps({"notify": {"notify_target_events": preferences}}), encoding="utf-8")
            try:
                config = AstrBotConfig(str(config_path), schema=schema)
            except TypeError as exc:
                raise AssertionError("A5 旧 SDK 必须能读取会话播报配置") from exc
            config.save_config()
            reloaded = AstrBotConfig(str(config_path), schema=schema)
            self.assertEqual(reloaded["notify"]["notify_target_events"], preferences)


if __name__ == "__main__":
    unittest.main(verbosity=2)
