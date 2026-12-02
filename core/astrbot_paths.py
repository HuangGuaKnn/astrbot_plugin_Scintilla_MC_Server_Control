"""AstrBot 数据根目录的版本兼容入口。"""
from pathlib import Path

from astrbot.api import logger
from astrbot.api.star import StarTools


def astrbot_data_dir() -> Path:
    """按公共 API、旧 SDK 路径和插件数据目录的顺序解析 data/。"""
    try:
        from astrbot.api.util import get_astrbot_data_path

        root = Path(get_astrbot_data_path())
        source = "astrbot.api.util"
    except Exception:  # noqa: BLE001 - 接口不可用时沿用旧 SDK 的路径。
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            root = Path(get_astrbot_data_path())
            source = "legacy"
        except Exception:  # noqa: BLE001 - 保留从插件专用数据目录反推的兼容分支。
            plugin_data = Path(StarTools.get_data_dir("astrbot_plugin_Scintilla_MC_Server_Control"))
            root = plugin_data.parent.parent
            source = "StarTools"
    logger.debug("数据目录来源：%s", source)
    return root
