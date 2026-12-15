"""MC控制插件 WebUI 后端 API。

页面位于 pages/mc_control/，通过 AstrBot 插件页面机制（PluginPageService）
自动挂载到左侧导航。前端经 bridge (window.AstrBotPluginPage) 调用本模块
注册的接口（route 前缀: astrbot_plugin_Scintilla_MC_Server_Control/page/...）。
"""
from __future__ import annotations

import hmac
import json
import re
import secrets
import tempfile
import time
from functools import wraps
from pathlib import Path

from astrbot.api import logger
from astrbot.api.web import request, json_response

from .agent_prompts import AGENT_ORDER, AGENT_SPECS, describe_agents
from .astrbot_paths import astrbot_data_dir
from .command_result import classify_command_output, parse_daytime_reply
from . import player_admin, server_card, web_console, world_admin
from .knowledge_base import knowledge_length_error, normalize_status
from .log_watcher import run_blocking
from .monitor_stream import MonitorStream
from .read_stream import ReadStream
from . import stream_feeds
from .strict_bool import parse_bool, strict_bool
from .rcon import IDLE_PROBE, RconError, STALE_TARGET_NOTE
from .server_dir_check import format_check, inspect_server_dir
from .tool_guard import HINT_MODES, HINT_TOPIC_KEYWORDS
from .version_caps import ITEM_SYNTAX_CHOICES

#: v0.24.7（GPT 第二轮复核 P2-1）：广播**算送达**的判定状态。
#:
#: 界面上的「已发送」以前只代表「RCON 没抛异常」—— 服务端回 `Unknown command` /
#: `No player was found` 也照样弹绿字成功。这里改成看统一判定（`command_result`）：
#: `success` = 有明确成功证据（tellraw 属静默命令，空响应即成功）；
#: `inferred_success` = 没证据也没错误标记（不冒充成功，但也不该拿它当失败）；
#: `dispatched_unconfirmed` = 已发出、结束边界没确认（idle 降级模式下的合法结果）。
#: 其余（failed / syntax_error / unknown / skipped）一律视为**没送达**。
#:
#: v0.24.8（GPT 第三轮复核 P3）：「没证据」不等于「送达」—— 后两种不再算成功，
#: 而是单独成组：接口回 `ok=True` + ``confirmed=False`` + warning，前端显示黄字
#: 「已发出 · 未确认」。把 `boundary_confirmed` 传进判定后，这条区分才有意义。
_BROADCAST_OK_STATUSES = frozenset({"success"})
#: 已发出、但**没有可靠送达证据**的判定（不算失败，也绝不冒充成功）。
_BROADCAST_UNCONFIRMED_STATUSES = frozenset({"inferred_success", "dispatched_unconfirmed"})

PAGE_PREFIX = "astrbot_plugin_Scintilla_MC_Server_Control/page"
_STALE_PLAYER_ROSTER = "RCON 目标或配置已变化，请刷新名单后重新预览"

# 插件展示信息（与 metadata.yaml 保持一致）
# v0.21.22 开源卫生：# _cfg_path 不再写死本机路径（与 main.py 同款自适应写法），
# 个人文案（昵称 / QQ 号示例）已换成中性示例，_backup/ 与测试产物已清理。
def _metadata_version(fallback: str = "0.21.40") -> str:
    """v0.21.14：version 直接从 metadata.yaml 读，不再手抄。

    以前这里硬编码 "v0.21.11"，metadata 都升到 0.21.13 了它还是旧的 ——
    顶栏与「插件信息」卡片就会显示过期版本号。页面自己会补 "v" 前缀，故此处不带前缀。
    """
    try:
        path = Path(__file__).resolve().parents[1] / "metadata.yaml"
        m = re.search(r"^version:\s*(\S+)", path.read_text(encoding="utf-8"), re.M)
        if m:
            return m.group(1).strip().lstrip("v")
    except Exception:
        pass
    # v0.24.6（P3）：兜底分支此前**没有 return** —— 声明了 fallback 形参却用不上，
    # metadata.yaml 缺失 / 读不动 / 正则没命中时函数返回 None，顶栏版本号变成
    # 「vNone」。现在如实返回 fallback（并与「读到了 v 前缀」同口径剥掉 v）。
    return str(fallback or "").strip().lstrip("v")
# ================= `version` 命令回包的可用性判定（v0.23.8） =================

#: `version` 命令回包里**属于占位符 / 报错、不是版本原文**的形态（v0.23.8）。
#:
#:   · ``Unknown command. Type "/help" for help.`` —— 命令本身不存在
#:     （原版 / Fabric 一律如此，Forge 视构建而定）；
#:   · ``Unknown or incomplete command`` —— 服务端尚未就绪时的半截回包；
#:   · ``Checking version, please wait...`` —— **Paper 系列是异步回包**：命令当场只回
#:     这一句占位符，真版本号由服务端稍后异步补写进控制台，RCON 这条通道**拿不到**。
#:     少排这一个，设置页「版本原文」就会把整句英文当成版本号展示出去。
_VERSION_REPLY_PLACEHOLDERS = (
    "unknown",
    "incomplete",
    "checking version",
    "please wait",
)


def is_version_reply_text(raw: str) -> bool:
    """`version` 命令回包能否当「版本原文」用（v0.23.8）。

    判据是**保守白名单**：回包里只要出现占位符 / 报错特征词，就当这一趟没拿到。
    宁可显示「未检测到（请检查 server_dir 配置）」，也不把一个英文句子当版本号贴出去 ——
    后者会让用户以为自己填错了配置，实际是自己填对了、只是服务端换了种回法。
    """
    text = (raw or "").strip()
    if not text:
        return False
    low = text.lower()
    return not any(m in low for m in _VERSION_REPLY_PLACEHOLDERS)


# ================= 严格布尔解析（唯一实现，见 core/strict_bool.py） =================
# v0.24.8（GPT 第三轮复核 P4）：实现已上移到 core/strict_bool.py —— 此前
# main._cfg_bool / web_api.parse_bool / workflow / knowledge_base 各有一套布尔判定，
# 同一个配置文件能读出不同结论，方向还都是 fail-open。此处只做再导出，
# 保留 `web_api.parse_bool` 这条既有引用路径（main.py 与测试都在用）。


PLUGIN_INFO = {
    "name": "astrbot_plugin_Scintilla_MC_Server_Control",
    "display_name": "Minecraft Server 智控台",
    "version": _metadata_version(),
    "author": "HuangGuaKnn",
    "desc": "通过 RCON 用自然语言操控 Minecraft 服务器并具备高度完备的 WebUI：内置多 Agent 工作流处理整合包复杂任务；转发玩家进出/聊天/死亡/成就/对话/指令；平台指令组 mcs 支持绑定、喊话、状态查询与踢人封禁（管理员）。",
}


def _parse_authorization(web_request) -> tuple[str, str]:
    scheme, _, credentials = web_request.headers.get("Authorization", "").strip().partition(" ")
    return scheme.lower(), credentials.strip()


def _same_origin_dashboard_request(web_request) -> bool:
    return web_request.headers.get("Sec-Fetch-Site") not in {"cross-site", "same-site"}


class _DashboardSessionError(Exception):
    """插件层收到的会话无法通过 JWT 校验。"""


def _dashboard_session_unauthorized():
    return json_response({"ok": False, "authorized": False, "error": "请登录 AstrBot 管理面板"}, status_code=401)


class McControlWebApi:
    """WebUI 后端：状态开关、知识库管理、基础设置。"""

    def __init__(self, plugin) -> None:
        self.plugin = plugin
        self._confirmation_key = secrets.token_bytes(32)

    @staticmethod
    def _str_field(data: dict, key: str, *, required: bool = False) -> tuple[str, str]:
        """取一个字符串字段，返回 ``(值, 错误)``（v0.24.7 · GPT 第二轮复核 P2-5）。

        旧写法 ``(data.get("topic") or "").strip()`` 在字段是数字 / 对象 / 数组时
        直接抛 ``AttributeError``（没有 .strip）—— 异常冲出路由，界面只看到
        「请求失败」，日志里也没说清哪个字段。这里改为：非字符串**直接说清楚**，
        不静默 ``str()`` 转换后当成有效主题入库（那会造出 `{'a': 1}` 这种主题）。
        缺省 / null 视为空串（由调用方按「必填」处理）。

        v0.24.8（GPT 第三轮复核 P5）：预设接口也统一走这里 —— 它们此前
        各写各的，``get(str(...))`` 把对象静默变成 ``"{'a': 1}"``
        塞进注册表（查不到、删不掉），``name.strip()`` 则对数字直接 500。
        ``required=True`` 时空串直接判错，省得调用方再写一遍。
        """
        if key not in data or data.get(key) is None:
            return ("", f"{key} 必填") if required else ("", "")
        raw = data.get(key)
        if not isinstance(raw, str):
            return "", f"{key} 需要字符串（收到 {type(raw).__name__}）"
        val = raw.strip()
        if required and not val:
            return "", f"{key} 必填"
        return val, ""

    @staticmethod
    async def _body() -> tuple[dict, str]:
        """读 POST 请求体，**保证拿到 dict**；不是对象就说清楚（v0.24.8 · GPT 第四轮 P3）。

        旧写法一律 ``data = await request.json() or {}``：请求体是 JSON 数组 / 字符串 /
        数字时，``or {}`` **不会**把它变成字典（非空数组是真值），紧接着的
        ``data.get(...)`` 就 AttributeError → 接口 500，界面只看到「请求失败」。
        现在统一在入口收口：不是对象直接回一句人话，绝不带着错类型往下走。

        返回 ``(data, error)``；``error`` 非空时调用方直接回错误即可。
        """
        try:
            data = await request.json()
        except Exception:                                    # noqa: BLE001
            return {}, "请求体不是合法 JSON"
        if data is None:
            return {}, ""
        if not isinstance(data, dict):
            return {}, f"请求体需要 JSON 对象（收到 {type(data).__name__}）"
        return data, ""

    # ================= 注册 =================

    def _while_active(self, handler):
        @wraps(handler)
        async def guarded(*args, **kwargs):
            # AstrBot 停用时可能保留注册项，旧实例必须自己拒绝迟到请求。
            if getattr(self.plugin, "_terminated", False):
                return json_response({"ok": False, "error": "插件已停用或正在重载"}, status_code=503)
            try:
                return await handler(*args, **kwargs)
            except _DashboardSessionError:
                return _dashboard_session_unauthorized()

        return guarded

    def register(self) -> None:
        def reg(path, handler, methods, description):
            self.plugin.context.register_web_api(path, self._while_active(handler), methods, description)

        reg(f"{PAGE_PREFIX}/state", self.get_state, ["GET"], "获取知识库状态")
        reg(f"{PAGE_PREFIX}/state/set", self.set_state, ["POST"], "修改知识库开关")
        reg(f"{PAGE_PREFIX}/settings", self.get_settings, ["GET"], "读取基础设置")
        reg(f"{PAGE_PREFIX}/settings/save", self.save_settings, ["POST"], "保存基础设置")
        reg(f"{PAGE_PREFIX}/kb/entry", self.save_entry, ["POST"], "新增/编辑知识条目")
        reg(f"{PAGE_PREFIX}/kb/toggle", self.toggle_entry, ["POST"], "启用/禁用条目")
        reg(f"{PAGE_PREFIX}/kb/delete", self.delete_entry, ["POST"], "删除条目")
        reg(f"{PAGE_PREFIX}/kb/approve", self.approve_entry, ["POST"], "审批条目")
        reg(f"{PAGE_PREFIX}/kb/clear", self.clear_kb, ["POST"], "清空知识库")
        reg(f"{PAGE_PREFIX}/kb/presets", self.get_presets, ["GET"], "知识库预设列表")
        reg(f"{PAGE_PREFIX}/kb/presets/switch", self.switch_preset, ["POST"], "切换激活预设")
        reg(f"{PAGE_PREFIX}/kb/presets/create", self.create_preset, ["POST"], "新建预设")
        reg(f"{PAGE_PREFIX}/kb/presets/rename", self.rename_preset, ["POST"], "重命名预设")
        reg(f"{PAGE_PREFIX}/kb/presets/delete", self.delete_preset, ["POST"], "删除预设")
        reg(f"{PAGE_PREFIX}/kb/presets/bind", self.bind_preset, ["POST"], "绑定/解绑预设指纹")
        reg(f"{PAGE_PREFIX}/kb/presets/transfer", self.transfer_preset, ["POST"], "复制/移动预设知识")
        reg(f"{PAGE_PREFIX}/kb/presets/notice", self.preset_notice, ["POST"], "指纹变化提醒操作")
        reg(f"{PAGE_PREFIX}/kb/models", self.get_kb_models, ["GET"], "知识库可选的嵌入/重排序模型")
        reg(f"{PAGE_PREFIX}/wf/models", self.get_wf_models, ["GET"], "工作流多Agent可选模型（对话类 Provider）")
        reg(f"{PAGE_PREFIX}/rescan", self.rescan, ["POST"], "重建词典与知识库")
        reg(f"{PAGE_PREFIX}/workflow/status", self.get_workflow_status, ["GET"], "多Agent工作流状态")
        reg(f"{PAGE_PREFIX}/prompts", self.get_prompts, ["GET"], "读取多Agent提示词")
        reg(f"{PAGE_PREFIX}/prompts/save", self.save_prompts, ["POST"], "保存多Agent提示词")
        reg(f"{PAGE_PREFIX}/prompts/reset", self.reset_prompt, ["POST"], "恢复内置默认提示词")
        reg(f"{PAGE_PREFIX}/overview", self.get_overview, ["GET"], "概览信息")
        reg(f"{PAGE_PREFIX}/rcon/test", self.test_rcon, ["POST"], "测试RCON连接")
        reg(f"{PAGE_PREFIX}/rcon/reset", self.reset_rcon, ["POST"], "重建RCON连接（清除自动降级）")
        reg(f"{PAGE_PREFIX}/events", self.get_events, ["GET"], "最近服务器事件")
        reg(f"{PAGE_PREFIX}/events/chat", self.get_chat_events, ["GET"], "读取管理员对话事件")
        reg(f"{PAGE_PREFIX}/server/status", self.get_server_status, ["GET"], "服务器实时状态")
        reg(f"{PAGE_PREFIX}/server/stream", self.get_server_stream, ["GET"], "只读监控状态推送")
        reg(f"{PAGE_PREFIX}/server/card", self.get_server_card, ["GET"], "实时服务器卡（四字段 · 四态）")
        reg(f"{PAGE_PREFIX}/server/broadcast", self.broadcast, ["POST"], "服务器广播")
        reg(f"{PAGE_PREFIX}/world/status", self.world_status, ["GET"], "读取世界状态")
        reg(f"{PAGE_PREFIX}/world/rules", self.world_rules, ["GET"], "按组读取游戏规则")
        reg(f"{PAGE_PREFIX}/world/action", self.world_action, ["POST"], "执行或预览固定世界操作")
        reg(f"{PAGE_PREFIX}/player/action", self.player_action, ["POST"], "执行或预览玩家管理操作")
        reg(f"{PAGE_PREFIX}/player/audit", self.player_audit, ["GET"], "最近玩家操作审计")
        reg(f"{PAGE_PREFIX}/player/bans", self.player_bans, ["GET"], "封禁名单与玩家管理名单")
        reg(f"{PAGE_PREFIX}/player/bans/batch", self.player_ban_batch, ["POST"], "预览或执行批量解封")
        reg(f"{PAGE_PREFIX}/player/ip/search", self.player_ip_search, ["POST"], "重新搜索玩家进服 IP")
        reg(f"{PAGE_PREFIX}/console/preview", self.console_preview, ["POST"], "检查终端命令与风险提示")
        reg(f"{PAGE_PREFIX}/console/execute", self.console_execute, ["POST"], "执行终端命令")
        reg(f"{PAGE_PREFIX}/console/log", self.console_log, ["GET"], "读取服务端日志尾")
        reg(f"{PAGE_PREFIX}/settings/console-log", self.get_console_log_setting, ["GET"], "读取日志刷新间隔")
        reg(f"{PAGE_PREFIX}/settings/console-log/save", self.save_console_log_setting, ["POST"], "保存日志刷新间隔")
        reg(f"{PAGE_PREFIX}/colors", self.get_colors, ["GET"], "读取文本颜色")
        reg(f"{PAGE_PREFIX}/colors/save", self.save_colors, ["POST"], "保存文本颜色")
        reg(f"{PAGE_PREFIX}/ui/theme", self.get_ui_theme, ["GET"], "读取界面主题偏好")
        reg(f"{PAGE_PREFIX}/ui/theme/save", self.save_ui_theme, ["POST"], "保存界面主题偏好")
        reg(f"{PAGE_PREFIX}/ui/display", self.get_ui_display, ["GET"], "读取显示偏好")
        reg(f"{PAGE_PREFIX}/ui/display/save", self.save_ui_display, ["POST"], "保存显示偏好")

    # ================= 工具 =================

    def _kb(self):
        # v0.24.2（F03）防御门：异地 RCON 模式下本地知识库按设计不可用 ——
        # 即便某个路径下还留着存量对象，也不许再被读/写（免得把旧服务端的知识当成当前的）。
        try:
            if getattr(self.plugin, "is_remote_mode", lambda: False)():
                return None
        except Exception:                                             # noqa: BLE001
            pass
        current = getattr(self.plugin, "_knowledge", None)
        active = getattr(getattr(self.plugin, "_kbman", None), "kb", None)
        kb = active if active is not None else current
        refresh = getattr(kb, "refresh_from_disk", None)
        if callable(refresh):
            refresh()
        apply_active = getattr(self.plugin, "_apply_active_knowledge", None)
        if kb is None or self._kb_read_health().get("ok") is False:
            if active is not None and current is active and callable(apply_active):
                apply_active()
            return None
        if active is not None and current is not active and callable(apply_active):
            apply_active()
        return kb

    def _kb_read_health(self) -> dict:
        for source in (getattr(self.plugin, "_kbman", None), getattr(self.plugin, "_knowledge", None)):
            read_health = getattr(source, "read_health", None)
            if callable(read_health):
                return read_health()
        return {}

    def _cfg_path(self) -> Path:
        """插件配置文件路径（随 AstrBot 数据目录走，不写死本机路径）。"""
        return astrbot_data_dir() / "config" / "astrbot_plugin_Scintilla_MC_Server_Control_config.json"

    def _cfg(self, key: str, default=None):
        return self.plugin._cfg(key, default)

    @staticmethod
    def _parse_list_output(out: str) -> dict:
        """解析 RCON list 输出 → {online, max, players:[...]}。

        v0.25.0：解析实现上移到 ``core/server_card.parse_list_reply`` ——
        实时服务器卡与这里解析的是**同一句回包**，两处各写一份的话，
        1.7.10 / 1.12.2 的 ``There are 2/20 players online:`` 迟早只在一处被认出来
        （旧实现只认 1.16+ 的 ``of a max of``，旧世代会被读成 0 人 —— 而 0 人
        在新口径里是「空服」，会被当成一个**结论**显示出去）。

        认不出时仍返回旧形状（0 / 0 / []）并附 ``unparsed=True``：调用方按既有契约
        工作即可；需要「认不出」这件事本身的（实时服务器卡）走 ``server_card`` 那条路。
        """
        parsed = server_card.parse_list_reply(out)
        if parsed is not None:
            return parsed
        return {"online": 0, "max": 0, "players": [], "unparsed": True}

    # ================= 状态 =================

    async def get_kb_models(self):
        """设置页用：列出可指定的嵌入 / 重排序模型 + 当前实际生效的那个。

        v0.21.43 新增。choices 直接来自 AstrBot **已加载**的 Provider 实例（不读配置文件），
        所以「配置里有、但没启用 / 加载失败」的模型不会出现在下拉里 —— 下拉能选的一定可用。
        semantic_stats / rerank_stats 是两条通道的运行态（向量是否就绪、待补算多少条）。
        """
        try:
            status = self.plugin.kb_model_status()
        except Exception as e:                            # noqa: BLE001
            return json_response({"ok": False, "error": f"读取模型列表失败：{e}"})
        kb = self._kb()
        return json_response({
            "ok": True,
            **status,
            "semantic_stats": kb.semantic_stats() if kb is not None else {},
            "rerank_stats": kb.rerank_stats() if kb is not None else {},
        })

    async def get_wf_models(self):
        """设置页用：工作流区 6 个 Provider 位的可选模型清单（v0.23.7 · B7）。

        choices 与 /kb/models 同源：直接来自 AstrBot **已加载**的对话类
        Provider 实例（不读配置文件）—— 下拉里能选的就一定可用；
        留空 = 运行时自动回退（会话默认 / 主 Provider）。
        """
        try:
            choices = self.plugin._provider_choices("chat")
        except Exception as e:                            # noqa: BLE001
            return json_response({"ok": False, "error": f"读取模型列表失败：{e}"})
        return json_response({"ok": True, "choices": choices})

    async def get_state(self):
        man = self._kbman()
        presets = man.list_presets() if man is not None else None
        kb = self._kb()
        if kb is None:
            return json_response(self._kb_uninit())
        payload = {
            "ok": True,
            "state": kb.state.as_dict(),
            "stats": kb.stats(),
            "entries": kb.list_entries(),
            "pending": kb.pending_entries(),
            "server_id": kb.server_id,
            "read_health": self._kb_read_health(),
            # v0.23.5 第四轮：落盘健康度也要随 GET 给出去。写接口回包里的
            # `save_warning` 刷新一次页面就没了 —— 「最近一次落盘失败」此前
            # 在 GET 里完全看不见（GPT 第四轮）。
            "save_health": kb.save_health(),
            # 开关状态那一份（knowledge_state.json）的告警：与写接口**同一判据**，
            # 不另写一份（判据只允许一处实现）
            "state_save_warning": self._state_save_warning(kb),
        }
        if man is not None:
            payload["presets"] = presets
            payload["active_preset"] = man.reg.get("active")
            payload["notice"] = man.notice()
            # v0.24.3（GPT v0.24.2 复核 N10）：**预设侧那本聚合账也要随 GET 给出去**。
            # 此前它只出现在 `kb/presets*` 系列接口的回包里，而「重新加载知识库页」
            # 走的是本接口 —— 于是「非活动预设写失败」只有写那一次的提示条看得见，
            # 一刷新就彻底消失（写失败的文件照旧带回退版知识）。
            # 口径只有一处实现：直接取管理器自己的账本（含 parts_detail 归属信息）。
            payload["preset_save_health"] = self._preset_save_health(man)
        return json_response(payload)

    @staticmethod
    def _preset_save_health(man) -> dict:
        """预设侧聚合落盘健康度（v0.24.3 · GPT v0.24.2 复核 N10）。

        取不到就回 `{}`：告警是锦上添花，绝不能反过来把 GET /state 炸了
        （与 `_kb_save_warning` / `_state_save_warning` 同一口径）。
        """
        try:
            info = man.save_health()
        except Exception:                                  # noqa: BLE001
            return {}
        if not isinstance(info, dict):
            return {}
        out = dict(info)
        out.setdefault("parts", {})
        out.setdefault("parts_detail", [])
        return out

    async def set_state(self):
        kb = self._kb()
        if kb is None:
            return json_response(self._kb_uninit())
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        # v0.23.5 外部复核：本接口此前把外部值**直传** `KnowledgeState.set()`，
        # 而它内部是裸 `bool()` —— `bool("false")` 仍是 True，等于把「关」读成「开」。
        # 四个入口当时都改了，偏偏漏了这一处；现在一律走严格解析：无法判定就报错。
        # 缺省 / 空串视为「本次不动这一项」（与前端不提交该键同义）。
        parsed: dict = {}
        for key in ("enabled", "learning", "auto_apply"):
            if key not in data:
                continue
            raw = data.get(key)
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                continue
            try:
                parsed[key] = parse_bool(raw)
            except ValueError as e:
                return json_response({
                    "ok": False,
                    "error": f"{key} 需要布尔值（{e}）",
                })
        if not parsed:
            # 什么都不改也照旧回成功 + 当前状态（不改动语义，避免旧前端白屏）
            return json_response({"ok": True, "state": kb.state.as_dict()})
        st = kb.state.set(**parsed)
        return json_response({
            "ok": True, "state": st,
            "save_warning": self._state_save_warning(kb),
        })

    @staticmethod
    def _state_save_warning(kb) -> str:
        """知识库开关状态的落盘告警（v0.23.5 外部复核补充）。

        开关状态也落盘（`knowledge_state.json`）：写失败时界面显示「已切换」，
        重启后却退回旧值 —— 与知识库条目那条告警同一个道理。

        取不到 `kb.state` 的老对象一律当健康（与 `_kb_save_warning` 同一口径）：
        告警是**锦上添花**，绝不能反过来把接口炸了。
        """
        st = getattr(kb, "state", None)
        if st is None or bool(getattr(st, "last_save_ok", True)):
            return ""
        err = str(getattr(st, "last_save_error", "") or "")
        return (
            "知识库开关已在内存生效，但**状态落盘失败**（" + (err or "未知原因")
            + "）—— AstrBot 重启后会退回旧设置，请检查数据目录权限。"
        )

    # ================= 基础设置 =================

    async def get_settings(self):
        """返回全部设置项（v0.14.0：配置按分组存储，此处统一摊平给前端）。"""
        try:
            flat = self.plugin._cfg_flat()
        except Exception:
            flat = {}
        if not flat:
            cfg = self._cfg_path()
            if not cfg.exists():
                return json_response({"ok": False, "error": "配置文件不存在"})
            try:
                flat = self._flatten(json.loads(cfg.read_text(encoding="utf-8-sig")))
            except Exception as e:
                return json_response({"ok": False, "error": f"配置读取失败: {e}"})
        # 多 Agent 提示词正文由「提示词」页单独读取（v0.15.0），
        # 这里剔除，避免设置页一次性搬运近 2 万字提示词。
        flat = {k: v for k, v in flat.items() if not str(k).startswith("agent_prompt_")}
        # 旧 SDK 以空字符串作会话映射的 schema 默认值，设置 API 仍返回对象。
        if flat.get("notify_target_events") == "":
            flat["notify_target_events"] = {}
        # 沿用 AI 闸门的解析规则，回填时使用本次从内存或磁盘读取的配置。
        flat["enable_all_tools"] = self.plugin._tools_master_enabled(flat)
        flat["enable_all_knowledge"] = self.plugin._knowledge_master_enabled(flat)
        # v0.23.5：RCON 密码是「只写」配置 —— 永不回传给前端。
        # 此前这里把整个摊平配置抛出去，密码明文落进页面输入框：任何能打开
        # 本页面 / 直接打这个接口的人，凭据就跟着走了。现在只回一个布尔，
        # 前端留空即代表「保持原值」（后端也据此跳过写入，见 _validate_settings）。
        rcon_pwd_configured = bool(str(flat.get("rcon_password") or "").strip())
        flat.pop("rcon_password", None)
        # mcs 指令组的前缀跟随 AstrBot 唤醒词设置，一并给前端用于文案展示
        # （纯反斜杠唤醒词会被 _wake_prefix() 归一成空串：展示成 \mcs 只会误导人）
        try:
            wake_prefix = self.plugin._wake_prefix()
        except Exception:
            wake_prefix = ""
        # 会话目标选择器需要平台列表（v0.16.1）：前端据此生成「平台ID:消息类型:会话ID」
        try:
            platforms = self.plugin._platforms()
        except Exception:
            platforms = []
        return json_response({
            "ok": True,
            "settings": flat,
            # 只写字段的「是否已配置」——前端据此渲染占位提示，而不是回填密文
            "rcon_password_configured": rcon_pwd_configured,
            # v0.23.3：内置话题词表（前端「恢复内置词表」按钮的填充源，
            # 免得前端再手抄一份 33 个词、两边慢慢漂移）
            "hint_keywords_default": list(HINT_TOPIC_KEYWORDS),
            "platforms": platforms,
            "wake_prefix": wake_prefix,
        })

    @staticmethod
    def _flatten(raw: dict) -> dict:
        """把分组配置摊平成扁平字典（仅展开一层 object 分组）。

        含嵌套结构的键（如 notify_target_events 的 会话→列表 映射）作为
        独立键整体保留，不会被误当作分组展开。
        """
        out: dict = {}
        if not isinstance(raw, dict):
            return out
        for k, v in raw.items():
            if isinstance(v, dict) and v and not any(
                isinstance(x, dict) for x in v.values()
            ):
                out.update(v)
            elif isinstance(v, dict):
                for kk, vv in v.items():
                    out[kk] = vv
            else:
                out[k] = v
        return out

    # ---- 设置项分类型白名单（与 _conf_schema.json 全量对齐） ----
    BOOL_SETTING_KEYS = (
        # v0.24.9：两栏各自的栏级总开关（用户实测反馈 2026-10-22）。漏登记的话前端每次都提交、
        # 后端每次都判成「不认识」→ 界面长期误报「后端未接受」，而总开关其实没保存。
        # test_settings_whitelist_contract.py 会把「前端提交键 ⊆ 后端接受键」钉死。
        "enable_all_tools", "enable_all_knowledge",
        "web_console_whitelist_mode",
        "enable_event_listener", "notify_join_leave", "notify_chat",
        "notify_death", "notify_advancement", "notify_command",
        "chat_bridge_enabled", "chat_bridge_receipt",
        "chat_bridge_case_sensitive",
        "enable_mc_execute_command", "enable_mc_list_players",
        "enable_mc_server_status", "enable_mc_broadcast",
        "enable_mc_give_item", "enable_mc_kick", "enable_mc_ban",
        "enable_mc_connection_status", "enable_mc_search_item",
        "enable_mc_get_recipes", "enable_mc_list_mods",
        # v0.23.7（活体验收发现）：GET /settings 会全量回显本键，白名单漏登记 → 保存时
        # 长期误报「后端未识别」（与 v0.23.5 say_max_chars 同类）。补齐。
        "enable_mc_reload_plugin",
        "enable_bind_command", "enable_say_command", "say_command_public",
        "enable_status_command", "enable_kick_command", "enable_ban_command",
        "enable_unban_command", "enable_banlist_command",
        "enable_help_command", "enable_title_command",
        "feedback_tellraw", "dictionary_enabled", "knowledge_enabled",
        "knowledge_semantic_search",
        "knowledge_rerank",
        "enable_mc_search_knowledge", "enable_mc_save_knowledge",
        "enable_mc_correct_knowledge", "agent_workflow_enabled",
        "enable_mc_workflow", "gradient_enabled",
        # v0.23.7（B6）：旧版字符洗白开关
        "legacy_text_wash",
        "permission_hint_injection", "permission_latch",
        # v0.23.5：黑名单下未知命令的闸门（bool，默认 false = 拒绝）
        "allow_unknown_commands",
        # v0.21.15：异地 RCON 模式（开关本身也是设置项，务必进白名单）
        "remote_rcon_mode",
    )
    INT_RANGES = {
        "rcon_port": (1, 65535),
        "agent_max_implement_rounds": (1, 10),
        "agent_max_correct_rounds": (0, 10),
        "permission_latch_ttl": (10, 3600),
        # v0.23.5 外部复核：喊话闸门既然做到界面上，就必须进白名单 ——
        # 否则前端每次都提交、后端每次都判成「不认识」，界面长期误报「后端未接受」，
        # 而设置其实压根没保存。0 = 不限（见 _conf_schema.json 的 commands 分组）。
        "say_max_chars": (0, 10000),
        # v0.24.7（P1-5）：工作流发送预算的三条闸门 —— 上下限与 core/workflow.py
        # `_send_budget()` 里 `_cfg_int(key, default, lo, hi)` 的参数**同源**
        # （tests/test_v0247_review_round2_p2.py [8] 会拿源码逐条对账）。
        # 这些是安全边界：它们不是「越大越好」的旋钮，调高就是放大一次任务能灌给
        # 服务端的量，所以上限刻意留着（要放宽得改代码，不是随手拖滑块）。
        # 注意：这里一律写**字面量**（不要写 64 * 1024 * 1024）—— 这张表是数据表，
        # 外部审查脚本 / 老判据会用 ast.literal_eval 静态读它，带表达式的值会让整张表
        # 解析失败、静默退化成空字典（v0.23.5 round2 的 `say_max_chars` 判据就是这么炸的）。
        "agent_max_batch_commands": (1, 1000),
        "agent_max_task_commands": (1, 10000),
        "agent_max_task_bytes": (512, 67108864),   # = 64 * 1024 * 1024（64 MB）
    }
    FLOAT_RANGES = {
        "rcon_timeout": (0.1, 300.0),
        "rcon_idle_probe": (0.05, 5.0),
        "say_cooldown_seconds": (0.0, 3600.0),
    }
    LIST_SETTING_KEYS = ("admin_ids", "notify_targets", "chat_bridge_targets",
                         # v0.23.3：MC 话题关键词（按需注入用；默认值即内置词表）
                         "permission_hint_keywords")
    # 会话 → 事件组列表（v0.17.0：每个会话单独配置播报内容）
    DICT_SETTING_KEYS = ("notify_target_events",)
    # 会话目标类列表：允许「私聊:123456789 / 群聊:987654321」简写，落盘前统一规范化
    SESSION_TARGET_KEYS = ("notify_targets", "chat_bridge_targets")
    # v0.23.0 修复：v0.22.7 新增的「手动声明版本 / 语法世代」两个键**只加了 schema、
    # 漏加了这里的白名单** —— 前端每次保存都会带上它们，后端 `_validate_settings`
    # 认不出 → 一律回给前端 `ignored`，界面于是长期误报「2 项后端未接受：
    # 请到 AstrBot「插件管理」重载本插件后重新保存」。重载当然没用（代码里就缺），
    # 用户白重载了好几回。别再手工同步两份清单 —— tests/test_settings_whitelist_contract.py
    # 会把「前端提交键 ⊆ 后端接受键」钉死。
    STR_SETTING_KEYS = (
        # v0.23.5：rcon_password 已移出本表，改由 _validate_settings 的「只写字段」
        # 块单独处理 —— 否则通用文本分支会把空串写回，一次普通保存就抹掉已配密码。
        "rcon_host", "rcon_end_mode", "rcon_probe_command", "server_dir", "chat_bridge_prefix",
        "chat_bridge_format", "ban_default_reason", "feedback_name",
        "server_version_override",
        "llm_provider_id", "agent_classifier_provider_id",
        "agent_judge_provider_id", "agent_engineer_provider_id",
        "agent_implementer_provider_id", "agent_corrector_provider_id",
        # v0.21.43：知识库两条可选通道各自指定用哪个 Provider（留空 = 自动取第一个）
        "knowledge_embed_provider_id", "knowledge_rerank_provider_id",
    )
    ENUM_SETTING_KEYS = {
        "server_monitor_poll_seconds": ("5", "10", "30", "60"),
        # 与 _conf_schema.json / main.py 的闸门实现保持一致
        "danger_command_policy": ("whitelist", "blacklist"),
        # v0.23.7（B2④）：单色颜色格式（hex=客户端 1.16+ 精确 / named=固定格式化色·全世代）
        "plain_color_format": ("hex", "named"),
        # v0.23.3：权限前置提醒的触发时机（默认 on_demand，日常闲聊不注入）
        "permission_hint_mode": HINT_MODES,
        # v0.21.40：知识库检索引擎（bm25=默认 / legacy=旧版兼容）
        "knowledge_search_engine": ("bm25", "legacy"),
        # v0.22.7 新增（v0.23.0 补白名单）：直接引用 version_caps 里的合法取值，
        # 免得枚举值再出现第三份手抄清单。
        "item_syntax_override": ITEM_SYNTAX_CHOICES,
    }

    def _validate_settings(self, settings: dict):
        """校验 + 规范化全部设置项。返回 (parsed, error)。"""
        parsed: dict = {}
        for k in self.BOOL_SETTING_KEYS:
            if k in settings:
                try:
                    parsed[k] = parse_bool(settings[k])
                except ValueError as e:
                    return None, f"{k} 需要布尔值（{e}）"
        for k, (lo, hi) in self.INT_RANGES.items():
            if k in settings:
                try:
                    v = int(settings[k])
                except (TypeError, ValueError):
                    return None, f"{k} 需要整数（收到 {settings[k]!r}）"
                if not (lo <= v <= hi):
                    return None, f"{k} 超出范围（{lo} ~ {hi}）"
                parsed[k] = v
        for k, (lo, hi) in self.FLOAT_RANGES.items():
            if k in settings:
                try:
                    v = float(settings[k])
                except (TypeError, ValueError):
                    return None, f"{k} 需要数字（收到 {settings[k]!r}）"
                if not (lo <= v <= hi):
                    return None, f"{k} 超出范围（{lo} ~ {hi}）"
                parsed[k] = v
        for k in self.LIST_SETTING_KEYS:
            if k in settings:
                raw = settings[k]
                if isinstance(raw, str):
                    raw = re.split(r"[,，]", raw)
                if not isinstance(raw, (list, tuple)):
                    return None, f"{k} 需要列表"
                items = [str(x).strip() for x in raw if str(x).strip()]
                if k in self.SESSION_TARGET_KEYS:
                    # 简写 → 标准标识（群聊:123 → GroupMessage:123），状态与格式统一
                    items = [self.plugin._normalize_umo(x) for x in items]
                    items = [x for x in items if x]
                parsed[k] = items
        for k in self.DICT_SETTING_KEYS:
            if k in settings:
                raw = settings[k]
                if isinstance(raw, str):
                    try:
                        raw = json.loads(raw or "{}")
                    except Exception:
                        return None, f"{k} 需要 JSON 对象"
                if not isinstance(raw, dict):
                    return None, f"{k} 需要对象（会话 → 列表）"
                allowed_groups = {g for g, _ in self.plugin.NOTIFY_EVENT_GROUPS}
                clean: dict = {}
                for umo_key, groups in raw.items():
                    if isinstance(groups, str):
                        groups = [x.strip() for x in groups.replace("，", ",").split(",")]
                    if not isinstance(groups, (list, tuple, set)):
                        return None, f"{k} 的 {umo_key!r} 需要列表"
                    umo = self.plugin._normalize_umo(str(umo_key)) or str(umo_key)
                    picked = [str(x).strip() for x in groups]
                    picked = [x for x in picked if x in allowed_groups]
                    clean[umo] = picked
                parsed[k] = clean
        # ---- 只写字段（v0.23.5）：提交了才写，留空 = 保持原值 ----
        # 密码从不回传，前端那个框永远是空的；若照通用文本分支处理，一次
        # 「只想改个端口」的保存就会把密码写成空串，RCON 当场断掉。
        # 所以：非空才写入，空 / 纯空白一律**跳过该键**（不是写空值）。
        if "rcon_password" in settings:
            _pwd = str(settings["rcon_password"] or "").strip()
            if _pwd:
                parsed["rcon_password"] = _pwd
        for k in self.STR_SETTING_KEYS:
            if k in settings:
                raw = settings[k]
                # v0.24.8（GPT 第四轮复核 P5）：**不再静默 str() 转换**。
                # 旧写法 `str(settings[k] or "")` 会把对象变成 "{'a': 1}" 原样写进
                # 配置 —— 界面显示「保存成功」，配置里躺着一个字符串化的字典，
                # 之后所有按字符串用它的地方都拿到这串垃圾（而且看不出是哪一步坏的）。
                # 这里明确要求字符串（数字也拒收：端口那类走 INT_RANGES）。
                if raw is not None and not isinstance(raw, str):
                    return None, f"{k} 需要字符串（收到 {type(raw).__name__}）"
                parsed[k] = (raw or "").strip()
        for k, allowed in self.ENUM_SETTING_KEYS.items():
            if k in settings:
                v = str(settings[k] or "").strip().lower()
                if v not in allowed:
                    return None, f"{k} 取值无效（可选：{' / '.join(allowed)}）"
                parsed[k] = v
        if "gradient_format" in settings:
            fmt = str(settings["gradient_format"] or "").strip().lower()
            if fmt not in self.plugin.GRADIENT_FORMATS:
                return None, (
                    f"未知的渐变输出格式：{fmt!r}，可选："
                    f"{', '.join(self.plugin.GRADIENT_FORMATS)}"
                )
            parsed["gradient_format"] = fmt
        for k in self.COLOR_KEYS:
            if k in settings:
                pv = self.plugin._parse_color(settings.get(k), "")
                if not pv:
                    return None, (
                        f"{k} 颜色无法识别：{settings.get(k)!r}，"
                        "支持 #RRGGBB / RGB(255,0,0) / 十进制 / 色名 / 格式化符号（§6 或 &6）"
                    )
                parsed[k] = pv
        for k in self.GRADIENT_COLOR_KEYS:
            if k in settings:
                clean = []
                for it in self._split_stops(settings.get(k)):
                    c = self.plugin._parse_color(it, "")
                    if not c:
                        return None, f"{k} 中存在无法识别的颜色：{it!r}"
                    clean.append(c)
                if len(clean) < 2:
                    return None, f"{k} 至少需要 2 个渐变颜色（当前 {len(clean)} 个）"
                parsed[k] = ",".join(clean)
        return parsed, None

    def _settings_save_warnings(self) -> list:
        """保存成功后的**软提醒**（结构化；A 方案）。

        只提醒「真会产生后果」的组合 —— 避免误报是第一原则，否则就成了狼来了：

        1. 异地 RCON 模式（本地模式留空是正常用法，不提醒）；
        2. ``server_version_override`` 去空格后为空；
        3. ``item_syntax_override == "auto"`` —— 用户手填了语法世代时，附魔 / NBT
           其实**能放行**（补丁 3 的合法逃生出口），此时不按「会被拒绝」说，
           只降级成一句「建议补上版本」；
        4. 只在**保存动作**的回包里带一次（不常驻、不弹窗、不阻断保存）。

        任何异常一律吞掉返回空列表：提醒绝不能反过来把保存搞砸。
        """
        try:
            if not strict_bool(self.plugin._cfg("remote_rcon_mode", False), False,
                                 key="remote_rcon_mode"):
                return []
            if str(self.plugin._cfg("server_version_override", "") or "").strip():
                return []
            syntax = str(self.plugin._cfg("item_syntax_override", "auto") or "auto").strip().lower()
            if syntax and syntax != "auto":
                return [{
                    "code": "remote_version_missing_with_syntax",
                    "text": ("异地 RCON 模式下未填服务端版本：当前按你手填的语法世代放行，"
                             "建议补上版本，以免带数据命令被误放行。"),
                    "action": "fill_server_version",
                }]
            return [{
                "code": "remote_version_missing",
                "text": "异地 RCON 模式下手填信息为空：附魔 / NBT / 物品组件类命令会被拒绝。",
                "action": "fill_server_version",
            }]
        except Exception:                                   # noqa: BLE001
            return []

    async def save_settings(self):
        """保存全部设置：校验 → 写盘 → 热应用到运行中的插件。"""
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        settings = data.get("settings")
        if not isinstance(settings, dict):
            return json_response({"ok": False, "error": "参数错误"})
        if "web_console_whitelist_mode" in settings:
            if not self._console_admin_username():
                return self._player_admin_forbidden()
            content_type = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                return json_response({"ok": False, "error": "需要 JSON 请求"}, status_code=415)
        parsed, err = self._validate_settings(settings)
        if err:
            return json_response({"ok": False, "error": err})
        if not parsed:
            return json_response({"ok": False, "error": "没有可保存的设置项"})

        # ---------- v0.21.15 硬校验：server_dir 必须真的像「服务端根目录」 ----------
        # 误配（空壳目录 / 父级目录 / 客户端 .minecraft）会让指纹退化成空集合、
        # 词典 0 mod、日志永远读不到 —— 界面看着配好了，实际全是空数据。
        # 于是在保存这一步直接拦住：宁可报错，也不写盘、不给「看起来成功」的假象。
        # v0.24.8 自审（S1）：这是**写接口**，按 core/strict_bool.py 的契约走 parse_bool ——
        # 传进来的不是布尔就明确拒收。此前用 strict_bool 静默回落 False，等于把
        # 「客户端传了垃圾」当成「用户关了异地模式」，还会顺带把下面的 server_dir
        # 硬校验打开（`not remote_mode and eff_dir`）—— 一个拼错的布尔值能改道整条校验。
        if "remote_rcon_mode" in parsed:
            try:
                remote_mode = parse_bool(parsed["remote_rcon_mode"])
            except ValueError as e:
                return json_response({
                    "ok": False,
                    "error": "「异地 RCON 模式」不是合法布尔值（只认 true/false、"
                             f"yes/no、on/off、1/0）：{e}",
                })
        else:
            remote_mode = strict_bool(self.plugin._cfg("remote_rcon_mode", False), False,
                                      key="remote_rcon_mode")
        eff_dir = (
            str(parsed["server_dir"] or "").strip() if "server_dir" in parsed
            else str(self.plugin._cfg("server_dir", "") or "").strip()
        )
        if not remote_mode and eff_dir:
            try:
                chk = inspect_server_dir(eff_dir)
            except Exception as e:                       # noqa: BLE001
                chk = {"ok": False, "errors": [f"目录校验异常：{e}"],
                       "warnings": [], "suggest_path": "", "summary": ""}
            if not chk.get("ok"):
                lines = [format_check(chk)]
                if chk.get("suggest_path"):
                    lines.append(f"→ 建议「服务器目录」改填：{chk['suggest_path']}")
                lines.append(
                    "已拒绝保存（配置保持原样）。若服务端确实在另一台机器上、本机只映射了 "
                    "RCON 端口，请打开「异地 RCON 模式」开关：该模式下可以不填目录，"
                    "但物品词典 / 知识库 / 服务器事件播报 / 版本与进程指标会一并禁用。"
                )
                return json_response({
                    "ok": False, "error": chr(10).join(lines),
                    "server_dir_check": chk,
                })
        # v0.17.1：前端已更新、插件却没热重载时，新版键会被旧代码静默忽略
        # （保存看着成功、实际不落盘），这里把「后端不认识的键」回传给前端提示。
        # 只写字段（rcon_password）留空时会被上面有意跳过，不该算「后端未识别」——
        # 否则每次不填密码的保存，前端都会弹「1 项后端未接受，请重载插件」的假警报。
        ignored = sorted(
            k for k in settings.keys()
            if k not in parsed and k != "rcon_password"
        )
        # 仅对「真正发生变化的键」触发副作用，避免无变化的保存白重启监听器
        try:
            current = self.plugin._cfg_flat()
        except Exception:
            current = {}
        changed = {k for k, v in parsed.items() if current.get(k) != v}
        # v0.14.0：按分组写回内存并落盘（AstrBotConfig.save_config）
        try:
            self.plugin._set_cfg_batch(parsed)
        except Exception as e:
            return json_response({"ok": False, "error": f"配置保存失败: {e}"})
        # v0.23.5：_set_cfg_batch 内部把 _save_config() 的返回值丢掉了 ——
        # 配置只进了内存、没落盘，这里照样回 ok:True，界面显示「已保存」，
        # 重启后改动凭空消失。现在把落盘结果捞出来一起报。
        cfg_save_ok = bool(getattr(self.plugin, "_last_cfg_save_ok", True))
        cfg_save_error = str(getattr(self.plugin, "_last_cfg_save_error", "") or "")

        # ---------- 热应用（无需重启） ----------
        # v0.24.3（GPT v0.24.2 复核 N02）：记下本次保存的**本地上下文签名**。
        # 底下每一处 await（RCON 重置 / 监听器重启 / 服务端识别刷新）都是一个窗口 ——
        # 窗口里可能挤进一次更新的保存；那次说了算，这一次只许作废，不许盖回去。
        _sig0 = self._plugin_ctx_sig()

        def _superseded() -> str:
            if self._plugin_ctx_sig() == _sig0:
                return ""
            return "检测到更新的保存：本次热应用已作废（一切以最新一次配置为准）"

        effects: list[str] = []

        if "admin_ids" in changed:
            try:
                self.plugin._admins = set(str(x) for x in parsed["admin_ids"])
                effects.append("管理员列表已刷新")
            except Exception:
                pass
        if {"rcon_host", "rcon_port", "rcon_password", "rcon_timeout",
                "rcon_end_mode", "rcon_probe_command", "rcon_idle_probe"} & changed:
            try:
                # v0.22.5：走带锁的 reset_rcon（旧实例显式退役并关闭，避免 socket 泄漏）
                await self.plugin.reset_rcon()
                effects.append("RCON 连接已重置（下次调用自动重建）")
            except Exception as e:
                effects.append(f"RCON 连接重置失败：{e}")
        # v0.24.2（GPT 全面复核 F03）：异地模式开关必须进这两个触发集 ——
        # 关了它要把本地能力停掉、开了它要把词典/知识库清空，**否则界面说「已禁用」、
        # 实际旧监听器还在播报、旧知识库还能写**（方法本身早支持，只是入口不调用）。
        if {"enable_event_listener", "server_dir", "remote_rcon_mode"} & changed:
            try:
                msg = await self.plugin._restart_event_listener()
                effects.append(msg)
            except Exception as e:
                effects.append(f"服务器事件转发重启失败：{e}")

        # v0.21.7：换服务端 / 词典·知识库启停 → 就地重算指纹、重建词典、刷新知识库基准
        # （此前只在插件初始化时算一次，改 server_dir 后必须重载插件才更新）
        if {"server_dir", "dictionary_enabled", "knowledge_enabled", "remote_rcon_mode"} & changed:
            try:
                msg = await self.plugin._sync_server_context(rebuild_dictionary=True)
                effects.append(msg)
            except Exception as e:
                effects.append(f"服务端识别刷新失败：{e}")

        # v0.24.3（N02）：两处 await 走完，复核一次 —— 已被更新的保存取代，
        # 后面的同步热应用一律不再执行（它们的依据是**本次**的 changed 集，
        # 照做就是把旧值盖回新配置上去）。
        superseded = _superseded()
        if superseded:
            effects.append(superseded)
        if not superseded and remote_mode and ({"remote_rcon_mode", "server_dir"} & changed):
            effects.append(
                "异地 RCON 模式已开启：只走 RCON —— 物品词典 / 知识库 / 服务器事件播报 / "
                "版本探测 / 进程指标已按设计禁用"
            )


        # v0.21.40：切换知识库检索引擎 → 立即换引擎（不必重建库实例、不必重载插件）
        if not superseded and "knowledge_search_engine" in changed:

            try:
                eng = self.plugin._kb_engine()
                if self.plugin._kbman is not None:
                    self.plugin._kbman.set_search_engine(eng)
                effects.append(
                    f"知识库检索引擎已切换为「{'BM25（推荐）' if eng == 'bm25' else '旧版（兼容）'}」"
                )
            except Exception as e:
                effects.append(f"检索引擎切换失败：{e}")

        # v0.21.41：开关语义增强检索 → 立即切换通道，并把缺向量后台补齐
        if not superseded and "knowledge_semantic_search" in changed:

            try:
                on = self.plugin._kb_semantic()
                if self.plugin._kbman is not None:
                    self.plugin._kbman.set_semantic_enabled(on)
                if on:
                    ok = self.plugin._inject_embed_fn()
                    if not ok:
                        effects.append(
                            "⚠ 语义增强检索已开启，但没有找到可用的嵌入模型 —— "
                            "请先在 AstrBot「服务提供商」里添加一个 Embedding 模型，"
                            "否则本通道会安静退化为纯 BM25"
                        )
                    else:
                        # policy="replace"：用户明确按了开关，后一次覆盖前一次
                        # v0.23.5 第三轮：走统一轮次入口（delay=0：用户刚按开关，不攒批）
                        self.plugin._spawn_bg(
                            self.plugin.KB_VECTORS_TASK,
                            self.plugin._kb_vector_rounds(delay=0.0),
                            policy="replace",
                        )
                        effects.append("语义增强检索已开启：向量索引正在后台补齐（新增条目才会重算）")
                else:
                    effects.append("语义增强检索已关闭：检索回到纯 BM25")
            except Exception as e:
                effects.append(f"语义增强检索切换失败：{e}")

        # v0.21.42：开关重排序精排 → 立即生效（注入/撤销 rerank 调用）
        if not superseded and "knowledge_rerank" in changed:

            try:
                on = self.plugin._kb_rerank()
                if self.plugin._kbman is not None:
                    self.plugin._kbman.set_rerank_enabled(on)
                if on:
                    ok = self.plugin._inject_rerank_fn()
                    if not ok:
                        effects.append(
                            "⚠ 重排序精排已开启，但没有找到可用的 Rerank 模型 —— "
                            "请先在 AstrBot「服务提供商」里添加一个 Rerank 模型，"
                            "否则检索会安静退化为召回顺序"
                        )
                    else:
                        effects.append("重排序精排已开启：检索升级为「召回 → 精排」两段式")
                else:
                    effects.append("重排序精排已关闭：检索回到召回顺序")
            except Exception as e:
                effects.append(f"重排序精排切换失败：{e}")

        # v0.21.43：改「指定嵌入 / 重排序模型」→ 立即重新注入调用
        # 注意：换了嵌入模型，旧向量是**别的模型**算出来的（维度与语义空间都不通用），
        # 必须整库重算，不能留着串味 —— 所以这里用 force 重建而不是增量补齐。
        if not superseded and {"knowledge_embed_provider_id", "knowledge_rerank_provider_id"} & changed:

            try:
                if "knowledge_rerank_provider_id" in changed:
                    if self.plugin._inject_rerank_fn():
                        label = self.plugin.kb_effective_label("rerank")
                        effects.append(
                            f"重排序模型已切换为「{label}」" if label
                            else "重排序模型已切换"
                        )
                    elif self.plugin._kb_rerank():
                        effects.append(
                            "⚠ 重排序精排开着，但没有可用的 Rerank 模型 —— "
                            "检索会安静退化为召回顺序"
                        )
                if "knowledge_embed_provider_id" in changed:
                    # 换了嵌入模型配置 → 旧模型算出的向量在维度与语义空间均已失效。
                    # v0.24.4 P2-3 修复：无论此时注入是否成功、语义开关是否开启，
                    # 必须【无条件作废全部预设磁盘向量与内存索引】，防止关闭状态切换或坏配置残留旧模型缓存。
                    try:
                        self.plugin._kb_invalidate_all_vector_caches()
                    except Exception as e:
                        self.plugin.logger.warning("清理多预设旧向量缓存失败: %s", e)

                    if self.plugin._inject_embed_fn():
                        label = self.plugin.kb_effective_label("embedding")
                        if self.plugin._kb_semantic():
                            # 这里必须 replace：可能正有一轮「旧模型」构建在跑，先取消它，
                            # 否则两个协程会同时改同一个 SemanticIndex。
                            self.plugin._spawn_bg(
                                self.plugin.KB_VECTORS_TASK,
                                self.plugin._kb_vector_rounds(delay=0.0, force=True),
                                policy="replace",
                            )
                            effects.append(
                                f"嵌入模型已切换为「{label or '（未指明）'}」："
                                "旧向量已全量作废，当前预设向量正在后台整库重算"
                            )
                        else:
                            effects.append(
                                f"嵌入模型已切换为「{label or '（未指明）'}」："
                                "旧向量已全量作废（语义增强检索未开启，暂时用不上）"
                            )
                    elif self.plugin._kb_semantic():
                        effects.append(
                            "⚠ 嵌入模型配置已变更但无可用模型（旧向量已全量作废）—— "
                            "本通道会安静退化为纯 BM25"
                        )
                    else:
                        effects.append("嵌入模型配置已变更但无可用模型，旧向量已全量作废")
            except Exception as e:                        # noqa: BLE001
                effects.append(f"模型切换失败：{e}")

        notice = f"已保存 {len(parsed)} 项并即时生效"
        if effects:
            notice += "（" + "；".join(effects) + "）"
        if ignored:
            notice = (
                f"⚠ 有 {len(ignored)} 项后端未识别：{'、'.join(ignored[:4])}"
                "（多为插件未重载所致，请到 AstrBot「插件管理」重载本插件后重新保存）；" + notice
            )
        # v0.23.5：applied 会原样回给前端 —— 密码必须在这里再抹一次，
        # 否则「刚保存的密码」又跟着响应明文返回一趟，等于绕回同一个泄露口。
        applied = dict(parsed)
        applied.pop("rcon_password", None)
        # 落盘失败：内存已生效（功能照用），但重启会丢 —— 必须显著告警而不是报成功
        if not cfg_save_ok:
            notice = (
                "⚠ 设置已写入内存并即时生效，但**配置文件落盘失败**（"
                + (cfg_save_error or "未知原因")
                + "）—— AstrBot 重启后这次改动会丢失，请检查磁盘空间与配置目录权限。" + notice
            )
        return json_response({
            "ok": True, "notice": notice, "applied": applied, "ignored": ignored,
            "config_saved": cfg_save_ok,
            "warnings": self._settings_save_warnings(),
            "save_warning": ("" if cfg_save_ok else cfg_save_error),
        })

    # ================= 多Agent工作流 =================

    def _workflow_tool_status(self) -> dict:
        master_enabled = self.plugin._tools_master_enabled()
        tool_setting_enabled = self.plugin._tool_single_enabled("mc_workflow")
        return {
            "master_enabled": master_enabled,
            # 页面上的单项开关需要回填存储值。
            "tool_setting_enabled": tool_setting_enabled,
            "tool_enabled": tool_setting_enabled and master_enabled,
        }

    async def get_workflow_status(self):
        wf = getattr(self.plugin, "_workflow", None)
        if wf is None:
            return json_response({"ok": False, "error": "工作流未初始化"})
        return json_response({
            "ok": True,
            "enabled": strict_bool(self._cfg("agent_workflow_enabled", True), True),
            **self._workflow_tool_status(),
            "main_provider": self._cfg("llm_provider_id", ""),
            "agents": {
                "classifier": self._cfg("agent_classifier_provider_id", ""),
                "judge": self._cfg("agent_judge_provider_id", ""),
                "engineer": self._cfg("agent_engineer_provider_id", ""),
                "implementer": self._cfg("agent_implementer_provider_id", ""),
                "corrector": self._cfg("agent_corrector_provider_id", ""),
            },
            "rounds": {
                "implement": self._cfg("agent_max_implement_rounds", 3),
                "correct": self._cfg("agent_max_correct_rounds", 2),
            },
            "logs": wf.recent_logs(15),
        })

    # ================= 多Agent提示词（v0.15.0） =================
    #
    # 与 _conf_schema.json 的「⑩ 多 Agent 提示词」分组共用同一份配置：
    # 原生插件配置页与本 WebUI 任改其一，另一处刷新后即可看到。

    MAX_PROMPT_LEN = 40000

    async def get_prompts(self):
        """返回五个 Agent 的当前生效提示词 + 内置默认（编辑器数据源）。"""
        try:
            agents = describe_agents(self.plugin._cfg)
        except Exception as e:
            return json_response({"ok": False, "error": f"提示词读取失败: {e}"})
        return json_response({
            "ok": True,
            "agents": agents,
            "custom_count": sum(1 for a in agents if a.get("custom")),
            "total": len(agents),
        })

    async def save_prompts(self):
        """保存提示词。支持单条 {role, content} 或批量 {values: {role: content}}。"""
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        payload: dict = {}
        if isinstance(data.get("values"), dict):
            payload = {str(k): v for k, v in data["values"].items()}
        elif data.get("role"):
            payload = {str(data["role"]): data.get("content", "")}
        else:
            return json_response({"ok": False, "error": "参数错误：缺少 role / content"})

        updates: dict = {}
        warn: list[str] = []
        for role, raw in payload.items():
            spec = AGENT_SPECS.get(role)
            if not spec:
                return json_response({"ok": False, "error": f"未知的 Agent 角色：{role}"})
            text = str(raw if raw is not None else "")
            if not text.strip():
                # 留空 = 回退内置默认（写回内置正文，保证原生配置页也能看到内容）
                text = spec["default"]
            if len(text) > self.MAX_PROMPT_LEN:
                return json_response({
                    "ok": False,
                    "error": f"{spec['name']} 提示词过长（{len(text)} 字符，上限 {self.MAX_PROMPT_LEN}）",
                })
            if "json" not in text.lower():
                warn.append(spec["short"])
            updates[spec["cfg_key"]] = text

        try:
            self.plugin._set_cfg_batch(updates)
        except Exception as e:
            return json_response({"ok": False, "error": f"配置写入失败: {e}"})

        notice = f"已保存 {len(updates)} 个 Agent 的提示词，下一次任务即刻生效"
        if warn:
            notice += f"（注意：{'、'.join(warn)} 的提示词里没有出现 JSON 输出约定，可能解析失败）"
        # v0.23.5 外部复核：提示词同样落盘，写失败必须浮出水面
        return json_response({
            "ok": True, "notice": notice,
            "save_warning": self._cfg_save_warning(),
        })

    async def reset_prompt(self):
        """把某个 Agent（或全部）的提示词恢复为内置默认。"""
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        role = str(data.get("role") or "").strip()
        if data.get("all"):
            roles = list(AGENT_ORDER)
        elif role:
            if role not in AGENT_SPECS:
                return json_response({"ok": False, "error": f"未知的 Agent 角色：{role}"})
            roles = [role]
        else:
            return json_response({"ok": False, "error": "参数错误：需要 role 或 all=true"})

        updates = {AGENT_SPECS[r]["cfg_key"]: AGENT_SPECS[r]["default"] for r in roles}
        try:
            self.plugin._set_cfg_batch(updates)
        except Exception as e:
            return json_response({"ok": False, "error": f"配置写入失败: {e}"})
        names = "、".join(AGENT_SPECS[r]["short"] for r in roles)
        return json_response({
            "ok": True,
            "notice": f"已把「{names}」恢复为内置默认提示词（下次任务生效）",
            # v0.23.5 外部复核：恢复默认也是写盘，失败要能看见
            "save_warning": self._cfg_save_warning(),
        })

    # ================= 概览 / 服务器 =================

    async def get_overview(self):
        """概览页：插件信息 + 关键模块状态 + 最近事件。"""
        plugin = self.plugin

        knowledge_master_enabled = plugin._knowledge_master_enabled()

        # 词典
        dict_info = {
            "enabled": strict_bool(self._cfg("dictionary_enabled", True), True),
            "master_enabled": knowledge_master_enabled,
        }
        d = getattr(plugin, "_dictionary", None)
        if d is not None:
            try:
                dict_info.update(mods=len(d.mods), items=len(d.items), recipes=len(d.recipes))
            except Exception:
                dict_info["error"] = "词典数据读取失败"

        # 知识库
        kb = self._kb()
        kb_info = {
            "enabled": strict_bool(self._cfg("knowledge_enabled", True), True),
            "master_enabled": knowledge_master_enabled,
        }
        if kb is not None:
            try:
                st = kb.stats()
                kb_info.update({
                    "server_id": kb.server_id,
                    "state": kb.state.as_dict(),
                    "stats": st,
                    "preset_name": st.get("preset_name"),
                    "fingerprint": st.get("fingerprint"),
                    "match": st.get("match"),
                    "server_content": self.plugin.server_content_text(),
                })
                man = self._kbman()
                if man is not None:
                    n = man.notice()
                    kb_info["notice_show"] = n["show"]              # 本轮「还没弹过」的全屏提示
                    kb_info["fingerprint_mismatch"] = n["changed"]   # 只要不匹配就一直为 True（概览常驻标记）
            except Exception as e:
                kb_info["error"] = str(e)
        else:
            unavailable = self._kb_uninit()
            if unavailable.get("read_health"):
                kb_info.update(read_health=unavailable["read_health"], error=unavailable["error"])

        # 工作流
        wf = getattr(plugin, "_workflow", None)
        wf_info = None
        if wf is not None:
            logs = wf.recent_logs(20)
            done = [l for l in logs if l.get("status") == "done"]
            failed = [l for l in logs if l.get("status") in ("failed", "error")]
            running = [l for l in logs if l.get("status") == "running"]
            wf_info = {
                "enabled": strict_bool(self._cfg("agent_workflow_enabled", True), True),
                **self._workflow_tool_status(),
                "main_provider": self._cfg("llm_provider_id", ""),
                "agents": {
                    "classifier": self._cfg("agent_classifier_provider_id", ""),
                    "judge": self._cfg("agent_judge_provider_id", ""),
                    "engineer": self._cfg("agent_engineer_provider_id", ""),
                    "implementer": self._cfg("agent_implementer_provider_id", ""),
                    "corrector": self._cfg("agent_corrector_provider_id", ""),
                },
                "rounds": {
                    "implement": self._cfg("agent_max_implement_rounds", 3),
                    "correct": self._cfg("agent_max_correct_rounds", 2),
                },
                "recent_total": len(logs),
                "recent_done": len(done),
                "recent_failed": len(failed),
                "recent_running": len(running),
            }

        # 服务器事件转发
        # v0.23.5 外部复核：此前 `running` 判的是「_watcher 对象在不在」——
        # 对象还挂着、监听循环却已经死了（连续读盘异常 / 文件被删）时，概览页照样亮绿灯。
        # 现在直接问 watcher 本人（health() 会核对监听任务是否真的还活着），并附上健康度明细。
        _w = getattr(plugin, "_watcher", None)
        try:
            _whealth = _w.health() if _w is not None else {}
        except Exception:                                # noqa: BLE001
            _whealth = {}
        listener = {
            "enabled": strict_bool(self._cfg("enable_event_listener", False), False),
            "running": bool(_whealth.get("running", False)),
            "health": _whealth,
            "server_dir": str(self._cfg("server_dir", "") or ""),
            "targets": self._cfg("notify_targets", []) or [],
            # v0.17.0：会话级播报内容 + 全局类型闸门状态（供 WebUI 渲染子菜单）
            "target_events": self._cfg("notify_target_events", {}) or {},
            "type_switches": {
                "join_leave": strict_bool(self._cfg("notify_join_leave", True), True),
                "chat": strict_bool(self._cfg("notify_chat", False), False),
                "death": strict_bool(self._cfg("notify_death", True), True),
                "advancement": strict_bool(self._cfg("notify_advancement", True), True),
                "command": strict_bool(self._cfg("notify_command", True), True),
            },
            "event_groups": [
                {"key": k, "label": lbl} for k, lbl in plugin.NOTIFY_EVENT_GROUPS
            ],
        }

        # 最近事件
        events = []
        try:
            for e in list(getattr(plugin, "_recent_events", []))[:15]:
                events.append(dict(e))
        except Exception:
            events = []

        return json_response({
            "ok": True,
            "plugin": PLUGIN_INFO,
            "config": {
                "rcon_host": self._cfg("rcon_host", "127.0.0.1"),
                "rcon_port": self._cfg("rcon_port", 25575),
                "rcon_configured": bool(self._cfg("rcon_password", "")),
                "rcon_timeout": self._cfg("rcon_timeout", 5.0),
                "rcon_end_mode": self._cfg("rcon_end_mode", "sentinel"),
                "rcon_runtime": self._rcon_runtime(),
                "server_dir": str(self._cfg("server_dir", "") or ""),
                # v0.21.15：概览页据此把本地文件类模块标成「异地模式禁用」
                "remote_rcon_mode": strict_bool(self._cfg("remote_rcon_mode", False), False),
                "admin_ids": self._cfg("admin_ids", []) or [],
                "feedback_name": self._cfg("feedback_name", "RCON"),
                "danger_command_policy": self._cfg("danger_command_policy", "whitelist"),
                "feedback_tellraw": strict_bool(self._cfg("feedback_tellraw", True), True),
            },
            "dictionary": dict_info,
            "knowledge": kb_info,
            "workflow": wf_info,
            "listener": listener,
            "events": events,
        })

    def _rcon_runtime(self) -> dict:
        """RCON 运行态（v0.22.4）：当前**实际生效**的结束边界方式可能已被自动降级。

        · end_mode  ：实例当下用的方式（sentinel / idle）
        · configured：配置里写的方式（用户意图）
        · degraded  ：两者不一致 = 已自动降级（长响应完整性保证变弱，需人工关注）
        """
        configured = str(self._cfg("rcon_end_mode", "sentinel") or "sentinel").strip().lower()
        configured = "idle" if configured == "idle" else "sentinel"
        rcon = getattr(self.plugin, "_rcon", None)
        if rcon is None:
            return {"end_mode": configured, "configured": configured,
                    "degraded": False, "probe_misses": 0, "connected": False,
                    "boundary_confirmed": None, "idle_unconfirmed": 0,
                    "idle_probe": IDLE_PROBE}
        mode = "idle" if str(getattr(rcon, "end_mode", configured)) == "idle" else "sentinel"
        return {
            "end_mode": mode,
            "configured": configured,
            "degraded": mode != configured,
            "probe_misses": int(getattr(rcon, "_probe_misses", 0) or 0),
            "connected": bool(getattr(rcon, "connected", False)),
            # v0.22.5（复审 P2 整改）：三态透传，**不能**把「暂无结果」默认成 True，
            # 否则页面在一条命令都没跑过时也会显示「边界可靠」。
            "boundary_confirmed": getattr(rcon, "last_boundary_confirmed", None),
            "idle_unconfirmed": int(getattr(rcon, "_idle_unconfirmed_count", 0) or 0),
            # 页面要如实写出「静默窗口多少秒」才谈得上「响应完整性未保证」有多严重
            "idle_probe": float(getattr(rcon, "idle_probe", IDLE_PROBE) or IDLE_PROBE),
        }

    async def reset_rcon(self):
        """重建 RCON 连接：丢掉已自动降级的实例，按配置重新开始（回到 sentinel）。"""
        try:
            # v0.22.5（核验 P2）：交给插件的带锁重建 —— 旧实例显式退役并关闭，
            # 不会在有在途命令 / 连点按钮 / 自动降级叠加时泄漏旧连接。
            await self.plugin.reset_rcon()
            runtime = self._rcon_runtime()
            return json_response({
                "ok": True,
                "message": "RCON 连接已重建（按当前配置：%s）" % runtime["configured"],
                "runtime": runtime,
            })
        except Exception as e:  # noqa: BLE001
            return json_response({"ok": False, "error": f"重建 RCON 连接失败：{e}"})

    async def test_rcon(self):
        """测试 RCON 连接，返回在线玩家信息 + 当前结束边界运行态。"""
        plugin = self.plugin
        try:
            rcon = await plugin._get_rcon()
            out = await rcon.command("list")
            parsed = self._parse_list_output(out)
            return json_response({
                "ok": True,
                "output": out,
                "online": parsed["online"],
                "max": parsed["max"],
                "players": parsed["players"],
                "runtime": self._rcon_runtime(),
            })
        except Exception as e:  # noqa: BLE001
            return json_response({"ok": False, "error": str(e), "runtime": self._rcon_runtime()})

    async def get_events(self):
        """返回最近服务器事件列表。"""
        events = []
        try:
            for e in list(getattr(self.plugin, "_recent_events", []))[:50]:
                events.append(dict(e))
        except Exception:
            events = []
        return json_response({"ok": True, "events": events})

    async def get_chat_events(self):
        if not self._console_admin_username():
            return self._player_admin_forbidden()
        if request.query.get("incremental") == "1":
            return self._console_response(await stream_feeds.chat_delta(self.plugin, request.query.get("cursor", "")))
        chat = getattr(self.plugin, "_recent_chat_events", None)
        if chat is not None:
            return self._console_response({"ok": True, "events": list(chat)})
        response = await self.get_events()
        response.headers["Cache-Control"] = "no-store"
        return response

    # ================= 玩家管理 =================

    def _player_admin_username(self) -> str:
        """管理请求用 Dashboard Bearer 或 cookie，长连接的无 cookie 入口专供原生桌面会话。"""
        # AstrBot 仅用一个 dashboard.username 签发密码/桌面会话。
        # 扩展 API 还允许带 plugin scope 的密钥，它们没有管理权限。
        try:
            username = request.username
            dashboard = self.plugin.context.get_config()["dashboard"]
            if not isinstance(username, str) or not username or username.startswith("api_key:"):
                return ""
            if username != dashboard.get("username"):
                return ""
            if request.path.startswith("/api/plug/"):
                return username
            # 旧路由中间件已校验资源令牌作用域。v1 ScopeDependency 还接受同一把
            # 密钥签名的资源令牌，因此需要额外区分仪表盘会话和资源令牌。
            import jwt

            scheme, credentials = _parse_authorization(request)
            token = credentials if scheme == "bearer" else ""
            token = token or request.cookies.get("astrbot_dashboard_jwt", "")
            if not token:
                return ""
            try:
                claims = jwt.decode(
                    token, dashboard.get("jwt_secret"), algorithms=["HS256"], options={"require": ["exp"]},
                )
            except (jwt.PyJWTError, TypeError, ValueError, OverflowError):
                raise _DashboardSessionError from None
            if claims.get("token_type") is None and claims.get("username") == username:
                return username
        except (AttributeError, KeyError, RuntimeError, TypeError, ValueError):
            return ""
        return ""

    @staticmethod
    def _player_admin_forbidden():
        return json_response(
            {"ok": False, "authorized": False, "error": "仅 AstrBot WebUI 管理员可访问"},
            status_code=403,
        )

    async def world_status(self):
        return json_response(await world_admin.snapshot(
            self.plugin, admin=bool(self._player_admin_username()),
            details=request.query.get("details") == "1",
        ))

    async def world_rules(self):
        group = request.query.get("group", "common")
        if group not in ("common", "advanced"):
            return json_response({"ok": False, "error": "游戏规则分组无效"}, status_code=400)
        return json_response(await world_admin.game_rules(
            self.plugin, admin=bool(self._player_admin_username()), group=group,
        ))

    def _target_generation(self):
        return (getattr(self.plugin, "_cfg_gen", lambda: 0)(),
                getattr(self.plugin, "_rcon_generation", 0))

    async def _action_target(self, scope, actor):
        rcon = await self.plugin._get_rcon()
        generation = self._target_generation()

        def token_for(command):
            # 旧插件实例、旧连接或旧配置签下的预览不会在当前目标上通过。
            domain = "player/roster" if command is None else scope
            payload = json.dumps([domain, actor, command, id(rcon), generation]).encode("utf-8")
            return hmac.new(self._confirmation_key, payload, "sha256").hexdigest()

        def target_is_current():
            return (not getattr(self.plugin, "_terminated", False)
                    and self._target_generation() == generation
                    and getattr(self.plugin, "_rcon", rcon) is rcon)

        return rcon, token_for, target_is_current

    @staticmethod
    def _player_roster_matches(stamp, token_for, target_is_current):
        return (isinstance(stamp, str) and re.fullmatch(r"[0-9a-f]{64}", stamp) is not None
                and target_is_current() and hmac.compare_digest(stamp, token_for(None)))

    @staticmethod
    def _stale_player_roster():
        return json_response({"ok": False, "error": _STALE_PLAYER_ROSTER, "refresh_required": True})

    @staticmethod
    def _preview_request(body, *, required):
        preview = body.get("preview", False)
        expected = body.get("expected_command")
        token = body.get("preview_token")
        if (not isinstance(preview, bool) or (expected is not None and not isinstance(expected, str))
                or (token is not None and (not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token)))):
            raise ValueError("预览参数格式无效")
        if not preview and (required or expected is not None or token is not None) and not (expected and token):
            raise ValueError("请先预览并确认操作。本次操作未发送")
        return preview, expected, token

    async def world_action(self):
        actor = self._player_admin_username()
        if not actor:
            return self._player_admin_forbidden()
        body, error = await self._body()
        if error:
            return json_response({"ok": False, "error": error}, status_code=400)
        action = body.get("action")
        try:
            required = isinstance(action, str) and action in world_admin.CONFIRM_ACTIONS
            preview, expected, token = self._preview_request(body, required=required)
            rcon, token_for, target_is_current = None, None, None
            if preview or token:
                rcon, token_for, target_is_current = await self._action_target("world", actor)
                if not preview and not hmac.compare_digest(token, token_for(expected)):
                    return json_response({"ok": False, "error": STALE_TARGET_NOTE})
            result = await world_admin.run_action(
                self.plugin, action, body.get("value"), actor=actor,
                preview=preview, expected_command=expected, rule_key=body.get("rule"),
                rcon=rcon, target_is_current=target_is_current,
            )
            if preview and result["ok"]:
                if not target_is_current():
                    return json_response({"ok": False, "error": STALE_TARGET_NOTE})
                result["preview_token"] = token_for(result["command"])
        except ValueError as exc:
            return json_response({"ok": False, "error": str(exc)}, status_code=400)
        except RconError as exc:
            return json_response({"ok": False, "error": str(exc)})
        return json_response(result)

    async def player_action(self):
        actor = self._player_admin_username()
        if not actor:
            return self._player_admin_forbidden()
        body, error = await self._body()
        if error:
            return json_response({"ok": False, "error": error}, status_code=400)

        action = body.get("action")
        player = body.get("player")
        reason = body.get("reason", "")
        try:
            preview, expected, token = self._preview_request(body, required=True)
            rcon, token_for, target_is_current = await self._action_target("player", actor)
            if "target_stamp" in body and not self._player_roster_matches(
                body["target_stamp"], token_for, target_is_current,
            ):
                return self._stale_player_roster()
            if preview:
                command = player_admin.build_command(action, player, reason, self.plugin._resolve_version_info())
                return json_response({"ok": True, "action": action, "player": player, "command": command,
                                      "preview_token": token_for(command)})
            if not hmac.compare_digest(token, token_for(expected)):
                return json_response({"ok": False, "error": STALE_TARGET_NOTE})
            result = await player_admin.run_action(
                self.plugin, action, player, reason, actor=actor, expected_command=expected,
                rcon=rcon, target_is_current=target_is_current,
            )
        except ValueError as exc:
            return json_response({"ok": False, "error": str(exc)}, status_code=400)
        except RconError as exc:
            return json_response({"ok": False, "error": str(exc)})
        return json_response(result)

    async def player_audit(self):
        if not self._player_admin_username():
            return self._player_admin_forbidden()
        try:
            limit = int(request.query.get("limit", "20"))
        except (TypeError, ValueError):
            return json_response({"ok": False, "authorized": True, "error": "limit 需要整数"}, status_code=400)
        ok, items = await run_blocking(player_admin.get_audit, limit, what="读取玩家操作审计")
        if not ok:
            return json_response({"ok": False, "authorized": True, "error": "无法读取玩家操作审计"}, status_code=500)
        return json_response({"ok": True, "authorized": True, "items": items})

    async def player_bans(self):
        actor = self._player_admin_username()
        if not actor:
            return self._player_admin_forbidden()
        try:
            rcon, token_for, target_is_current = await self._action_target("player/roster", actor)
            result = await player_admin.get_bans(self.plugin, rcon, target_is_current=target_is_current)
            result["online"] = await player_admin.get_online(
                self.plugin, rcon, management=True, target_is_current=target_is_current,
            )
            result["whitelist"] = await player_admin.get_whitelist(self.plugin, rcon, target_is_current=target_is_current)
            if target_is_current():
                return json_response({"ok": True, "authorized": True, "target_stamp": token_for(None), **result})
            note = _STALE_PLAYER_ROSTER
        except RconError as exc:
            note = _STALE_PLAYER_ROSTER if str(exc) == STALE_TARGET_NOTE else str(exc)
        except (OSError, TypeError, ValueError) as exc:
            note = str(exc) or type(exc).__name__
        return json_response({"ok": False, "authorized": True, **player_admin.unavailable_bans(note)})

    async def player_ban_batch(self):
        actor = self._player_admin_username()
        if not actor:
            return self._player_admin_forbidden()
        body, error = await self._body()
        if error:
            return json_response({"ok": False, "error": error}, status_code=400)
        preview = body.get("preview", "preview_token" not in body)
        token = body.get("preview_token")
        kind = body.get("kind")
        try:
            if not isinstance(preview, bool):
                raise ValueError("预览参数格式无效")
            targets = player_admin.batch_unban_targets(kind, body.get("names"), self.plugin._resolve_version_info())
            requested = list(targets.values())
            commands = body.get("commands")
            if not preview:
                if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token):
                    raise ValueError("请先预览并确认批量解封")
                if (not isinstance(commands, list) or len(commands) > len(requested)
                        or not all(isinstance(command, str) for command in commands)):
                    raise ValueError("批量解封命令清单格式无效")
                approved = set(commands)
                if commands != [command for command in requested if command in approved]:
                    raise ValueError("命令清单已变化，请重新预览")
            rcon, token_for, target_is_current = await self._action_target("player/bans/batch", actor)
            if not self._player_roster_matches(body.get("target_stamp"), token_for, target_is_current):
                return self._stale_player_roster()
            if preview:
                result = await player_admin.preview_ban_batch(self.plugin, kind, targets, rcon)
                if not target_is_current():
                    return self._stale_player_roster()
                if result["ok"]:
                    result["preview_token"] = token_for([kind, requested, result["commands"]])
                    result["target_stamp"] = token_for(None)
                return json_response(result)
            if not hmac.compare_digest(token, token_for([kind, requested, commands])):
                return json_response({"ok": False, "error": STALE_TARGET_NOTE})
            return json_response(await player_admin.run_ban_batch(
                self.plugin, kind, targets, commands, actor=actor, rcon=rcon, target_is_current=target_is_current,
            ))
        except ValueError as exc:
            return json_response({"ok": False, "error": str(exc)}, status_code=400)
        except RconError as exc:
            return json_response({"ok": False, "error": str(exc)})

    async def player_ip_search(self):
        if not self._console_admin_username():
            return self._player_admin_forbidden()
        body, error = await self._body()
        if error:
            return self._console_response({"ok": False, "error": error}, status_code=400)
        try:
            details = await player_admin.search_player_ip(self.plugin, body.get("player"))
        except ValueError as exc:
            return self._console_response({"ok": False, "error": str(exc)}, status_code=400)
        return self._console_response({"ok": True, "authorized": True, "details": details})

    # ================= 终端控制台 =================

    def _console_admin_username(self) -> str:
        actor = self._player_admin_username()
        if actor and _same_origin_dashboard_request(request):
            return actor
        return ""

    @staticmethod
    def _console_response(data: dict, *, status_code: int = 200):
        return json_response(data, status_code=status_code, headers={"Cache-Control": "no-store"})

    async def _console_command(self, *, send: bool):
        actor = self._console_admin_username()
        if not actor:
            return self._player_admin_forbidden()
        request_type = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if request_type != "application/json":
            return self._console_response({"ok": False, "error": "需要 application/json 请求"}, status_code=415)
        # 20 条 256 字符命令，即使每个字符都用 JSON 的代理对转义，仍在此限制内。
        limit = 64 * 1024
        try:
            declared_size = int(request.headers.get("Content-Length", "0"))
            body_size = 0 if declared_size > limit else len(await request.body())
        except (RuntimeError, ValueError):
            return self._console_response({"ok": False, "error": "请求体读取失败"}, status_code=400)
        if max(declared_size, body_size) > limit:
            return self._console_response({"ok": False, "error": "终端请求过大"}, status_code=413)
        body, error = await self._body()
        if error:
            return self._console_response({"ok": False, "error": error}, status_code=400)
        command = body.get("command")
        try:
            if send:
                result = await web_console.execute(self.plugin, command, actor=actor)
            else:
                result = web_console.preview(self.plugin, command)
        except ValueError as exc:
            return self._console_response({"ok": False, "error": str(exc)}, status_code=400)
        return self._console_response(result)

    async def console_preview(self):
        return await self._console_command(send=False)

    async def console_execute(self):
        return await self._console_command(send=True)

    async def console_log(self):
        if not self._console_admin_username():
            return self._player_admin_forbidden()
        read = web_console.log_delta if request.query.get("incremental") == "1" else web_console.log_tail
        result = await read(self.plugin, request.query.get("cursor", ""))
        return self._console_response(result)

    async def get_console_log_setting(self):
        if not self._console_admin_username():
            return self._player_admin_forbidden()
        return self._console_response(web_console.log_poll_setting(self.plugin))

    async def save_console_log_setting(self):
        if not self._console_admin_username():
            return self._player_admin_forbidden()
        content_type = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            return self._console_response({"ok": False, "error": "需要 application/json 请求"}, status_code=415)
        body, error = await self._body()
        if error:
            return self._console_response({"ok": False, "error": error}, status_code=400)
        return self._console_response(web_console.save_log_poll_setting(self.plugin, body.get("interval")))

    async def get_server_card(self):
        """实时服务器卡（v0.25.0）：四个字段 + 每个字段自己的状态。

        单独开一个入口而不是只塞进 ``/server/status`` 的理由：这张卡的判据
        （四字段 · 四态 · 采样来源 · 认不出必带原文）将来要被玩家管理页复用，
        有一个**只回答这一件事**的接口，验收时 curl 一次就能取证。
        """
        return json_response(await server_card.sample(self.plugin))

    async def get_server_status(self):
        stream = getattr(self.plugin, "_monitor_stream", None)
        latest = stream.latest() if stream is not None else None
        return json_response(latest if latest is not None else await self._sample_server_status())

    def _monitor_session_expiry(self) -> float | None:
        """推送以 cookie 为主，长连接的 Bearer 兼容无 cookie 的原生桌面会话。"""
        import jwt

        try:
            dashboard = self.plugin.context.get_config()["dashboard"]
            username = request.username
            secret = dashboard["jwt_secret"]
            cookie = request.cookies.get("astrbot_dashboard_jwt", "")
            scheme, credentials = _parse_authorization(request)
        except (AttributeError, KeyError, RuntimeError, TypeError):
            return None
        if (not isinstance(username, str) or not username or username.startswith("api_key:")
                or username != dashboard.get("username")):
            return None

        # 桌面宿主通过原生会话引导签发 Dashboard Bearer，WebView 可以没有会话 cookie。
        bearer = credentials if scheme == "bearer" else ""
        for token, via_bearer in ((cookie, False), (bearer, True)):
            if not token:
                continue
            try:
                claims = jwt.decode(token, secret, algorithms=["HS256"], options={"require": ["exp", "username"]})
                if "token_type" in claims or claims["username"] != username:
                    continue
                if via_bearer and claims.get("auth_source") != "desktop":
                    continue
                return float(claims["exp"])
            except (jwt.PyJWTError, TypeError, ValueError, OverflowError):
                continue
        return None

    async def get_server_stream(self):
        """用 Dashboard cookie 或原生桌面会话生成只读事件流。"""
        expires_at = self._monitor_session_expiry()
        if expires_at is None or not _same_origin_dashboard_request(request):
            return _dashboard_session_unauthorized()

        channel = request.query.get("channel", "")
        cursor = request.query.get("cursor", "")
        if channel not in ("", "metrics", "world", "console_log", "chat") or len(cursor) > 256:
            return json_response({"ok": False, "error": "无效的推送通道或游标"}, status_code=400)
        stream = getattr(self.plugin, "_monitor_stream", None)
        if stream is None:
            stream = self.plugin._monitor_stream = MonitorStream(self._sample_stream_status, self._target_generation)
            stream.channels.update({
                "world": ReadStream("world", 6.0, self._read_stream_world, self._target_generation),
                "console_log": ReadStream("console_log", 0.5, self._read_stream_console, self._target_generation),
                "chat": ReadStream("chat", 1.0, self._read_stream_chat, self._target_generation),
            })
        headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"}
        if channel in stream.channels:
            events = stream.channels[channel].events(expires_at, cursor if channel != "world" else "")
        else:
            events = self._metric_stream_events(stream, expires_at, channel or "status")
        try:
            from astrbot.api.web import stream_response
        except ImportError:
            # 4.26+ 的 ASGI 兼容层会缓冲 Quart Response.get_data()，无限事件流须直接交给 ASGI。
            from starlette.responses import StreamingResponse

            return StreamingResponse(events, media_type="text/event-stream", headers=headers)
        return stream_response(events, content_type="text/event-stream", headers=headers)

    async def _read_stream_world(self, cursors):
        payload = await world_admin.sample_world(self.plugin)
        return {cursor: payload for cursor in cursors}

    async def _read_stream_console(self, cursors):
        return await web_console.log_delta_batch(self.plugin, cursors)

    async def _read_stream_chat(self, cursors):
        return {cursor: await stream_feeds.chat_delta(self.plugin, cursor) for cursor in cursors}

    async def _metric_stream_events(self, stream, expires_at, event_name):
        # 监控页也显示游戏内时间，使用同一份 6 秒校准，不在指标循环发时间探针。
        world = stream.channels["world"]
        world.retain()
        events = stream.events(expires_at, event_name=event_name)
        try:
            async for frame in events:
                yield frame
        finally:
            try:
                await events.aclose()
            finally:
                await world.release()

    def _stream_daytime_field(self):
        stream = getattr(self.plugin, "_monitor_stream", None)
        clock = stream.channels["world"].latest() if stream is not None else None
        read = clock.get("daytime_status") if clock else None
        if read is None:
            return None
        ticks = read["value"]
        shown = server_card.daytime_clock(ticks) if ticks is not None else "—"
        extra = {"ticks": ticks, "boundary_confirmed": read.get("boundary_confirmed")}
        note = read["note"] if ticks is None else f"{ticks} tick（6 秒校准）"
        if ticks is not None and extra["boundary_confirmed"] is False:
            note += " · 响应边界未确认"
        return server_card._field("daytime", read["state"], shown, note=note, raw=read["raw"], extra=extra)

    async def _sample_stream_status(self):
        return await self._sample_server_status(probe_version=False)

    async def _sample_server_status(self, *, probe_version=True):
        """服务器实时状态：在线玩家、游戏时间、版本 + 实时服务器卡。

        v0.25.0 结构变更：原先这里自己发 ``list`` / ``time query daytime`` 两条探针、
        再把结果拍平成字符串；现在改为**一次采样喂两个消费者** ——
        ``server_card.sample_with()`` 采一次，历史字段（``list`` / ``daytime``）
        与卡片（``card``）都从同一份采样里取。理由有两条：
        采样两遍等于对服务端连打 6 条探针；更要紧的是两个消费者会看到**不同时刻**的数据
        （卡片说 3 人、上面的 kv 说 4 人，用户没法判断哪个是真的）。
        """
        plugin = self.plugin
        # v0.22.7：**版本能力与 RCON 无关**（读的是配置 + 服务端本地文件），
        # 所以先算好、连不上服务器也照样返回 —— 否则用户会在 RCON 掉线时
        # 连「Agent 到底按哪个版本构造命令」都看不见。
        info: dict = {}
        try:
            caps = plugin._version_capabilities()
            info["version_caps"] = caps
            if caps.get("source") == "override" and caps.get("raw"):
                # 手动声明优先于文件探测 —— UI 要跟 Agent 看到的一致
                info["version"] = f"{caps['raw']}（手动声明）"
            elif not caps.get("known"):
                info["version_hint"] = (
                    "版本未知：附魔 / NBT / 物品组件类请求会被拒绝。"
                    "异地 RCON 模式下探测必然失败：请在「设置 → RCON 连接 → 进阶设置 → "
                    "手动声明服务端版本」里填写 —— 留空也能保存，但要用这类功能就得先填上。"
                )
        except Exception as e:  # noqa: BLE001
            info["version_caps_error"] = str(e)

        try:
            rcon = await plugin._get_rcon()
        except Exception as e:
            # v0.25.0：连不上也要给卡 —— 「连不上」是这张卡的**第一种状态**，
            # 不是「没有卡」。旧写法只回一句 error，四个字段各自为什么拿不到
            # （以及版本字段其实与 RCON 无关）全都看不见。
            return {
                "ok": False,
                "error": str(e),
                **info,
                "card": server_card.unreachable_payload(plugin, f"RCON 连接失败：{e}"),
            }

        try:
            if probe_version:
                card = await server_card.sample_with(rcon, plugin)
            else:
                card = await server_card.sample_with(rcon, plugin, daytime=self._stream_daytime_field())
            info["card"] = card
            fields = {f["key"]: f for f in card.get("fields", [])}

            online = fields.get("online", {})
            if online.get("state") in (server_card.STATE_OK, server_card.STATE_EMPTY):
                players = online.get("players", [])
                info["list"] = {
                    "online": online.get("online"),
                    "max": online.get("max"),
                    "players": players,
                }
                if players:
                    info["list"]["avatars"] = player_admin.online_avatars(players)
            else:
                # 不再伪装成「0 人在线」：认不出就把原话交出去（卡片里已有原文）。
                info["list_error"] = online.get("note") or "list 回包认不出"

            day = fields.get("daytime", {})
            if day.get("state") == server_card.STATE_OK:
                info["daytime"] = str(day.get("ticks"))
                info["daytime_clock"] = day.get("value")
            else:
                info["daytime_note"] = day.get("note") or "游戏内时间拿不到"
                if day.get("raw"):
                    info["daytime_raw"] = day["raw"]

            # 版本原文：原版/Forge 无 version 命令，优先从服务端文件探测。
            # 已由 version_caps 给出结论时不覆盖（那是 Agent 真正使用的事实）。
            if "version" not in info:
                try:
                    ver = plugin.detect_server_version()
                    if not ver and probe_version:
                        # 兜底：Paper/Spigot 等才支持 version 命令；报错文本与占位符一并过滤
                        # （v0.23.8：旧写法只排 `Unknown` / `incomplete`，Paper 的异步占位符
                        #  `Checking version, please wait...` 会被当成版本原文贴到设置页）
                        try:
                            raw = (await rcon.command("version")).strip()
                            if is_version_reply_text(raw):
                                ver = raw
                        except Exception:
                            pass
                    info["version"] = ver or "未检测到（请检查 server_dir 配置）"
                except Exception as e:
                    info["version"] = f"检测失败：{e}"
            return {"ok": True, **info}
        except Exception as e:
            return {"ok": False, "error": str(e), **info}

    async def broadcast(self):
        """向服务器广播消息（chat/title），或模拟任务输出（task）。"""
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        message = str(data.get("message", "")).strip()
        mode = str(data.get("mode", "chat")).strip() or "chat"
        if not message:
            return json_response({"ok": False, "error": "消息不能为空"})
        plugin = self.plugin
        # v0.23.5 外部复核：`mcs 喊话` 加了限长，WebUI 这条广播却还是想发多长发多长 ——
        # 走的是同一条 tellraw / 同一个共享 RCON，超长文本照样只显示半句、照样挤住别人的指令。
        # 这里复用喊话那道闸门（is_admin=True → 只吃长度上限，不吃冷却：WebUI 本就是管理员在操作）。
        gate = plugin._say_gate(message, "webui", is_admin=True)
        if gate:
            return json_response({"ok": False, "error": gate})
        try:
            rcon = await plugin._get_rcon()
            # v0.23.7：两种署名分家 ——
            #   · 「聊天栏」= 正常输出 → 固定 [Server]（谁都能拿它跟玩家闲聊，
            #     顶着机器人昵称说话会像 Bot 本人在发言）；
            #   · 「模拟任务输出」= 任务反馈的复刻 → 仍用 feedback_name。
            # 「全屏标题」是标题，本来就不带前缀。署名常量见 McControlPlugin.BROADCAST_NAME。
            # getattr 兜底：WebUI 与插件可能正处在「换代码的重载窗口」，
            # 那种时候宁可发出一句署名正确的广播，也不要整个接口 500。
            say_name = str(getattr(plugin, "BROADCAST_NAME", "") or "Server")
            fb_name = str(self._cfg("feedback_name", "RCON") or "RCON")
            # v0.23.7（B2/B6）：统一走插件的出站文本构建 —— 洗白 + 字节预算 +
            # 渐变门控；超长自动切段（title 类改为截断兜底）。
            if mode == "title":
                cmds = plugin._build_text_cmds(
                    message, "title @a title ", "color_title", "gradient_colors_title",
                    "gold", allow_multi=False,
                )
            elif mode == "task":
                # 模拟任务输出：与命令执行反馈同款署名（feedback_name）+ 任务输出色
                cmds = plugin._build_text_cmds(
                    f"[{fb_name}] {message}", "tellraw @a ",
                    "color_feedback", "gradient_colors_feedback", "gold",
                )
            else:
                # v0.23.7：聊天栏 = 「正常输出」→ 固定 [Server]
                cmds = plugin._build_text_cmds(
                    f"[{say_name}] {message}", "tellraw @a ",
                    "color_say", "gradient_colors_say", "white",
                )
            # v0.24.7（GPT 第二轮复核 P2-1）：**逐条判定**服务端回包，不再「没抛异常就算发送成功」。
            # 旧写法把 `Unknown command` / `No player was found` 也报成 ok=true（界面绿字「已发送」），
            # 而那句提示恰恰是「谁都没收到」的证据。现在第一条非送达就停下并如实回错误体
            # —— 继续发后面的段落只会让「半句消息」更难解释。
            results = []
            confirmed = True
            for idx, c in enumerate(cmds, start=1):
                out = await rcon.command(c)
                # v0.24.8（GPT 第三轮复核 P3）：RCON 一直在算「这次读到可靠结束
                # 边界了吗」（`last_boundary_confirmed`），只是这里没传 —— 于是 idle
                # 降级模式下「已发出、没读干净」被判成确定的成功。
                verdict = classify_command_output(
                    c, out, response_received=True,
                    boundary_confirmed=getattr(rcon, "last_boundary_confirmed", None),
                )
                results.append({
                    "command": c,
                    "status": verdict.status,
                    "output": str(out).strip(),
                })
                if verdict.status in _BROADCAST_OK_STATUSES:
                    continue
                if verdict.status in _BROADCAST_UNCONFIRMED_STATUSES:
                    confirmed = False
                    continue
                raw = str(out).strip()[:200] or "（服务端无输出）"
                hint = ""
                low = raw.lower()
                if "no player was found" in low or "no entity was found" in low:
                    hint = "服务端里可能没有玩家在线 —— 这句话没有被任何人收到。"
                return json_response({
                    "ok": False,
                    "mode": mode,
                    "results": results,
                    "failed_command": c,
                    "error": (
                        f"第 {idx}/{len(cmds)} 条广播命令没有送达（判定 {verdict.status}）：{raw}"
                        + (("\n" + hint) if hint else "")
                    ),
                })
            chat = getattr(plugin, "_recent_chat_events", None)
            if chat is not None and results:
                chat.appendleft({
                    "ts": time.strftime("%m-%d %H:%M:%S"),
                    "type": "broadcast",
                    "mode": mode if mode in ("title", "task") else "chat",
                    "player": fb_name if mode == "task" else say_name,
                    "detail": message,
                    "confirmed": confirmed,
                })
            return json_response({
                "ok": True, "mode": mode, "message": message,
                # v0.24.8：confirmed=False 表示「命令发出去了，但没有可靠回执」。
                # 前端据此显示黄字，不再拿 var(--ok) 的绿字糊过去。
                "confirmed": confirmed,
                "warning": "" if confirmed else (
                    "服务端没有给出可靠的『已读完整』回执，这条广播可能只发出了一部分；"
                    "请以游戏内实际画面为准。"
                ),
                "results": results,
            })
        except Exception as e:
            return json_response({"ok": False, "error": str(e)})

    # ================= 文本颜色 =================

    COLOR_KEYS = ("color_title", "color_say", "color_feedback")
    GRADIENT_COLOR_KEYS = (
        "gradient_colors_title",
        "gradient_colors_say",
        "gradient_colors_feedback",
    )
    COLOR_DEFAULTS = {"color_title": "gold", "color_say": "white", "color_feedback": "gold"}
    GRADIENT_COLOR_DEFAULTS = {
        "gradient_colors_title": "#FFAA00,#FF00FF",
        "gradient_colors_say": "#FFFFFF,#55FFFF",
        "gradient_colors_feedback": "#FFAA00,#55FF55",
    }
    DEFAULT_FORMAT = "json"

    @staticmethod
    def _split_stops(raw):
        """把逗号/空格/分号分隔的颜色串或列表拆成锚点列表。"""
        if isinstance(raw, (list, tuple)):
            return [str(x) for x in raw if str(x).strip()]
        return [p for p in re.split(r"[,，;；\s]+", str(raw or "")) if p.strip()]

    # ================= 界面主题偏好 =================
    #
    # v0.23.4 新增。为什么不用 localStorage？
    # AstrBot 的插件页是嵌在 iframe 里的（bridge 通信），这套环境下页面可能拿到的是
    # 不透明源（opaque origin）或每次都是全新的存储分区 —— localStorage / cookie
    # 全部抛 SecurityError，前端 catch 吞掉后只能回退「跟随系统偏好」，
    # 于是用户每次进来都被打回浅色（2026-10-01 实测复现）。
    # 故把主题偏好落到插件数据目录，由后端做权威存储；前端仍会尽力用本地存储做
    # 首帧加速，本地拿不到就以本接口为准。
    UI_PREF_NAME = "mc_control_ui.json"
    UI_THEMES = ("light", "dark", "follow")

    def _ui_pref_path(self) -> Path:
        """界面偏好文件路径（优先 AstrBot 插件数据目录，取不到则退回插件 data/）。

        v0.23.6 市场审核（持久化审计建议）后：落点由 ``data/config/`` 迁移到
        ``data/plugin_data/<插件名>/`` —— 它是插件运行期偏好、不是用户配置；
        旧位置的存量文件由 ``_legacy_ui_pref_path`` 兜底读取并一次性迁移。
        """
        try:
            from astrbot.api.star import StarTools
            base = Path(StarTools.get_data_dir("astrbot_plugin_Scintilla_MC_Server_Control"))
        except Exception:                                     # noqa: BLE001
            base = Path(__file__).resolve().parents[1] / "data"
        return base / self.UI_PREF_NAME

    def _legacy_ui_pref_path(self):
        """v0.23.5~v0.23.6 的旧落点（``data/config/``），仅供一次性迁移读取。"""
        try:
            return astrbot_data_dir() / "config" / self.UI_PREF_NAME
        except Exception:                                     # noqa: BLE001
            return None

    def _migrate_ui_pref(self, old: Path, data: dict) -> None:
        """把旧落点的偏好一次性搬到插件数据目录；失败不抛（下次读取会再试）。"""
        try:
            new = self._ui_pref_path()
            if new == old:
                return
            new.parent.mkdir(parents=True, exist_ok=True)
            new.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            old.unlink(missing_ok=True)
        except Exception:                                     # noqa: BLE001
            pass

    def _read_ui_pref(self) -> dict:
        for p, is_current in ((self._ui_pref_path(), True), (self._legacy_ui_pref_path(), False)):
            if p is None or not p.exists():
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:                                 # noqa: BLE001
                continue
            if not isinstance(data, dict):
                continue
            if not is_current:
                self._migrate_ui_pref(p, data)
            return data
        return {}

    @classmethod
    def _ui_theme_value(cls, raw) -> str | None:
        theme = str(raw).strip().lower() if raw is not None else ""
        if not theme:
            return None
        if theme not in cls.UI_THEMES:
            logger.warning("界面主题值无效，已回落到浅色")
            return "light"
        return theme

    async def get_ui_theme(self):
        """读取界面主题偏好。返回的 theme 为 null 表示「没存过，请前端自行跟随系统」。"""
        return json_response({
            "ok": True,
            "theme": self._ui_theme_value(self._read_ui_pref().get("theme")),
        })

    async def save_ui_theme(self):
        """保存界面主题偏好。传入 null 或空串保留旧客户端的清除口径。"""
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        theme = self._ui_theme_value(data.get("theme"))
        pref = self._read_ui_pref()
        previous = pref.get("theme")
        if theme == "follow" and previous in ("light", "dark"):
            pref["manual_theme"] = previous
        elif theme != "follow":
            pref.pop("manual_theme", None)
        if theme:
            pref["theme"] = theme
        else:
            pref.pop("theme", None)
        try:
            p = self._ui_pref_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(pref, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:                                # noqa: BLE001
            return json_response({"ok": False, "error": f"写入主题偏好失败：{e}"})
        return json_response({"ok": True, "theme": theme})

    # 控制台和 Desktop 的插件页使用不透明来源的 iframe，无法依赖浏览器存储。
    # 显示偏好由同一 AstrBot 实例共享，与主题及服务器配置分开写入。
    DISPLAY_DEFAULTS = {"inset": None, "plain": False, "sceneBlur": 0, "cardBlur": 18}

    @staticmethod
    def _valid_display_patch(data: object) -> bool:
        if not isinstance(data, dict) or not data:
            return False
        limits = {"inset": 24, "sceneBlur": 24, "cardBlur": 36}
        for key, value in data.items():
            if key == "plain" and isinstance(value, bool):
                continue
            if key == "inset" and value is None:
                continue
            if key not in limits or type(value) is not int or not 0 <= value <= limits[key]:
                return False
        return True

    def _display_path(self) -> Path:
        return self._ui_pref_path().with_name("mc_control_display.json")

    def _read_display(self) -> dict | None:
        try:
            saved = json.loads(self._display_path().read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if not self._valid_display_patch(saved):
            raise ValueError("显示偏好文件内容无效")
        return {**self.DISPLAY_DEFAULTS, **saved}

    async def get_ui_display(self):
        try:
            display = self._read_display()
        except (OSError, ValueError):
            return json_response({"ok": False, "error": "无法读取显示偏好"})
        return json_response({"ok": True, "display": display})

    async def save_ui_display(self):
        changes, body_err = await self._body()
        if body_err or not self._valid_display_patch(changes):
            return json_response({"ok": False, "error": body_err or "显示偏好字段或取值无效"})
        # 只合并本次操作的字段，避免另一窗口的旧快照覆盖刚保存的值。
        # 读、合并和替换之间没有 await。读坏时保留原件，写入失败时不报告成功。
        temporary = None
        try:
            display = {**(self._read_display() or self.DISPLAY_DEFAULTS), **changes}
            path = self._display_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent,
                prefix=path.name + ".", suffix=".tmp", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump(display, stream, ensure_ascii=False, indent=2)
            temporary.replace(path)
        except (OSError, ValueError):
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
            return json_response({"ok": False, "error": "未能保存显示偏好，原文件已保留"})
        return json_response({"ok": True, "display": display})

    async def get_colors(self):
        """读取三项文本颜色 + 渐变色设置（多锚点列表 + 输出格式）。"""
        return json_response({
            "ok": True,
            "colors": {
                k: self._cfg(k, self.COLOR_DEFAULTS[k]) for k in self.COLOR_KEYS
            },
            "gradient": {
                "enabled": strict_bool(self._cfg("gradient_enabled", False), False),
                "format": self._cfg("gradient_format", self.DEFAULT_FORMAT),
                "stops": {
                    k: self._cfg(k, self.GRADIENT_COLOR_DEFAULTS[k])
                    for k in self.GRADIENT_COLOR_KEYS
                },
                "formats": self.plugin.GRADIENT_FORMATS,
            },
            "plain": {
                "format": self._cfg("plain_color_format", "hex"),
                "formats": self.plugin.PLAIN_FORMATS,
            },
        })

    async def save_colors(self):
        """保存文本颜色 + 渐变色（多锚点列表 / 输出格式）：即时生效无需重启。"""
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        parsed = {}
        for k in self.COLOR_KEYS:
            if k in data:
                pv = self.plugin._parse_color(data.get(k), "")
                if not pv:
                    return json_response({
                        "ok": False,
                        "error": f"{k} 颜色无法识别：{data.get(k)!r}，支持 #RRGGBB / RGB(255,0,0) / 十进制 / 色名 / 格式化符号（§6 或 &6）",
                    })
                parsed[k] = pv
        for k in self.GRADIENT_COLOR_KEYS:
            if k in data:
                clean = []
                for it in self._split_stops(data.get(k)):
                    c = self.plugin._parse_color(it, "")
                    if not c:
                        return json_response({
                            "ok": False,
                            "error": f"{k} 中存在无法识别的颜色：{it!r}",
                        })
                    clean.append(c)
                if len(clean) < 2:
                    return json_response({
                        "ok": False,
                        "error": f"{k} 至少需要 2 个渐变颜色（当前 {len(clean)} 个）",
                    })
                parsed[k] = ",".join(clean)
        if "plain_color_format" in data:
            plain = str(data.get("plain_color_format") or "").strip().lower()
            if plain not in self.plugin.PLAIN_FORMATS:
                return json_response({
                    "ok": False,
                    "error": (f"未知的单色格式：{plain!r}，可选："
                              f"{', '.join(self.plugin.PLAIN_FORMATS)}"),
                })
            parsed["plain_color_format"] = plain
        if "gradient_format" in data:
            fmt = str(data.get("gradient_format") or "").strip().lower()
            if fmt not in self.plugin.GRADIENT_FORMATS:
                return json_response({
                    "ok": False,
                    "error": f"未知的输出格式：{fmt!r}，可选：{', '.join(self.plugin.GRADIENT_FORMATS)}",
                })
            parsed["gradient_format"] = fmt
        if "gradient_enabled" in data:
            try:
                parsed["gradient_enabled"] = parse_bool(data["gradient_enabled"])
            except ValueError as e:
                return json_response({
                    "ok": False,
                    "error": f"gradient_enabled 需要布尔值（{e}）",
                })
        if not parsed:
            return json_response({
                "ok": False,
                "error": "参数错误：需要颜色或渐变设置之一",
            })
        # v0.14.0：按分组写回内存并落盘
        # v0.23.5 外部复核：这里此前连 try 都没有，落盘失败也回 ok:True —— 与 save_settings 对齐。
        try:
            self.plugin._set_cfg_batch(parsed)
        except Exception as e:
            return json_response({"ok": False, "error": f"配置写入失败: {e}"})
        grad = strict_bool(self._cfg("gradient_enabled", False), False)
        fmt_now = self._cfg("gradient_format", self.DEFAULT_FORMAT)
        plain_now = self._cfg("plain_color_format", "hex")
        return json_response({
            "ok": True,
            "save_warning": self._cfg_save_warning(),
            "colors": {
                k: self._cfg(k, self.COLOR_DEFAULTS[k])
                for k in self.COLOR_KEYS
            },
            "gradient": {
                "enabled": grad,
                "format": fmt_now,
                "stops": {
                    k: self._cfg(k, self.GRADIENT_COLOR_DEFAULTS[k])
                    for k in self.GRADIENT_COLOR_KEYS
                },
            },
            "plain": {
                "format": plain_now,
                "formats": self.plugin.PLAIN_FORMATS,
            },
            "notice": (
                f"设置已保存并即时生效，渐变色已{'开启' if grad else '关闭'}"
                + (f"（格式：{self.plugin.GRADIENT_FORMATS.get(fmt_now, fmt_now)}）" if grad
                   else f"（单色格式：{self.plugin.PLAIN_FORMATS.get(plain_now, plain_now)}）")
            ),
        })

    # ================= 知识库管理 =================

    def _cfg_save_warning(self) -> str:
        """配置类写接口的落盘告警（空串 = 落盘成功）。

        v0.23.5 外部复核补充：`save_settings` 之外的三个配置写接口
        （`save_colors` / `save_prompts` / `reset_prompt`）同样调 `_set_cfg_batch()`，
        却没人看落盘结果 —— 磁盘写失败时它们照样回 `ok:True`，界面显示「已保存」，
        重启后改动凭空消失。落盘状态由 `main._save_config()` 记在插件实例上。
        """
        if bool(getattr(self.plugin, "_last_cfg_save_ok", True)):
            return ""
        err = str(getattr(self.plugin, "_last_cfg_save_error", "") or "")
        return (
            "已写入内存但**配置落盘失败**（" + (err or "未知原因")
            + "）—— AstrBot 重启后这次改动会丢失，请检查磁盘空间与配置目录权限。"
        )

    def _kb_save_warning(self, kb) -> str:
        """v0.23.5：知识库最近一次落盘失败 → 告警文案（否则空串）。

        这些写接口以前一律只回 ok:True —— 条目进了内存、磁盘却没写成功时，
        界面看着一切正常，重启后新增 / 启停 / 删除全部回滚。落盘健康度由
        ModKnowledgeBase.save_health() 提供。
        """
        try:
            info = kb.save_health()
        except Exception:
            return ""
        if info.get("ok"):
            return ""
        return (
            "已写入内存但**知识库落盘失败**（" + (info.get("error") or "未知原因")
            + "）—— AstrBot 重启后这次改动会丢失，请检查磁盘空间与数据目录权限。"
        )

    async def save_entry(self):
        kb = self._kb()
        if kb is None:
            return json_response(self._kb_uninit())
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        # v0.24.7（GPT 第二轮复核 P2-5）：字段校验收敛在一处 ——
        #   · topic / content / old_topic 必须是字符串（收到数字 / 对象时旧写法
        #     `.strip()` 直接 AttributeError → 接口 500，界面只显示「请求失败」）；
        #   · status 走白名单收敛，并把「已回落」这件事回给界面（不再静默改档）。
        topic, err = self._str_field(data, "topic")
        if err:
            return json_response({"ok": False, "error": err})
        content, err = self._str_field(data, "content")
        if err:
            return json_response({"ok": False, "error": err})
        old_topic, err = self._str_field(data, "old_topic")
        if err:
            return json_response({"ok": False, "error": err})
        old_topic = old_topic or topic
        status, status_note = normalize_status(data.get("status"))
        if not topic or not content:
            return json_response({"ok": False, "error": "topic 与 content 必填"})
        # v0.24.8（GPT 第四轮复核 P5）：**超长知识不入库**。上限在 knowledge_base
        # 里定义（与 LLM 工具共用同一处），这里只负责把话说清楚。
        over = knowledge_length_error(topic, content)
        if over:
            return json_response({"ok": False, "error": over})
        # v0.21.11：详情弹窗支持「改名 + 改内容」；改名撞到已有主题就拒绝，避免静默覆盖别人的条目
        renaming = old_topic != topic
        if renaming:
            if kb.rename_exists(old_topic, topic):
                return json_response({"ok": False,
                                      "error": f"主题「{topic}」已存在，换个名字或先删除它"})
            if not kb.get_entry(old_topic):
                return json_response({"ok": False, "error": "原条目已不存在（可能刚被改名或删除）"})
        entry = kb.save_entry(topic, content, source="webui", status=status,
                              rename_from=old_topic if renaming else "", manual=True)
        return json_response({"ok": True, "entry": entry,
                              "renamed_from": old_topic if renaming else "",
                              # v0.24.7（P2-5）：状态被回落时说清楚（空串 = 一切照原样）
                              "status_note": status_note,
                              "save_warning": self._kb_save_warning(kb)})

    async def toggle_entry(self):
        kb = self._kb()
        if kb is None:
            return json_response(self._kb_uninit())
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        # v0.24.8（GPT 第四轮复核 P5）：topic 也必须过 `_str_field` ——
        # 数字 / 对象 / 数组此前会一路下沉到 `_topic_key()` 的 `.strip()` 上抛
        # AttributeError（接口 500）。`if not topic` 拦不住非空 dict/list/数字。
        topic, err = self._str_field(data, "topic", required=True)
        if err:
            return json_response({"ok": False, "error": err})
        enabled = data.get("enabled")
        if enabled is None:
            return json_response({"ok": False, "error": "topic 与 enabled 必填"})
        try:
            flag = parse_bool(enabled)
        except ValueError as e:
            return json_response({"ok": False, "error": f"enabled 需要布尔值（{e}）"})
        entry = kb.set_enabled(topic, flag)
        if entry is None:
            return json_response({"ok": False, "error": "条目不存在"})
        return json_response({"ok": True, "entry": entry,
                              "save_warning": self._kb_save_warning(kb)})

    async def delete_entry(self):
        kb = self._kb()
        if kb is None:
            return json_response(self._kb_uninit())
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        topic, err = self._str_field(data, "topic", required=True)
        if err:
            return json_response({"ok": False, "error": err})
        ok = kb.delete_entry(topic)
        return json_response({"ok": ok, "deleted": ok,
                              "save_warning": self._kb_save_warning(kb)})

    async def approve_entry(self):
        kb = self._kb()
        if kb is None:
            return json_response(self._kb_uninit())
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        topic, err = self._str_field(data, "topic", required=True)
        if err:
            return json_response({"ok": False, "error": err})
        try:
            approve = parse_bool(data.get("approve", True))
        except ValueError as e:
            return json_response({"ok": False, "error": f"approve 需要布尔值（{e}）"})
        entry = kb.approve_entry(topic, approve)
        if entry is None:
            return json_response({"ok": False, "error": "条目不存在"})
        return json_response({"ok": True, "entry": entry,
                              "save_warning": self._kb_save_warning(kb)})

    async def clear_kb(self):
        kb = self._kb()
        if kb is None:
            return json_response(self._kb_uninit())
        stats = kb.clear()
        return json_response({"ok": True, "stats": stats,
                              "save_warning": self._kb_save_warning(kb)})

    # ================= 知识库预设（v0.18.0） =================

    def _plugin_ctx_sig(self) -> tuple:
        """插件当前的本地上下文签名（老装配 / 替身没有这个方法 → 空元组 = 永不作废）。"""
        fn = getattr(self.plugin, "_ctx_sig", None)
        try:
            return tuple(fn()) if callable(fn) else ()
        except Exception:                                             # noqa: BLE001
            return ()

    def _kbman(self):
        """知识库管理器入口（v0.24.3 · GPT v0.24.2 复核 N02）。

        旧对象可能是**上一代配置**留下的（异地模式已开、目录已换，某次旧刷新又把
        它塞了回来）。这里按**当前模式**兜底：本地文件能力当前不可用时一律视为
        「没有管理器」—— 免得被复活的对象重新开放本地读写。
        """
        reason = ""
        try:
            reason_fn = getattr(self.plugin, "local_files_degraded_reason", None)
            reason = reason_fn() if callable(reason_fn) else ""
        except Exception:                                             # noqa: BLE001
            reason = ""
        if reason:
            return None
        man = getattr(self.plugin, "_kbman", None)
        if getattr(man, "registry_read_health", {}).get("ok") is False:
            return None
        return man


    def _kb_uninit(self) -> dict:
        """知识库不可用时的统一错误体（v0.21.15）。

        以前一律答「知识库未初始化」，用户看到只会一脸问号；现在把**真正的原因**
        一并说清：异地 RCON 模式（按设计禁用本地文件类能力）／服务端目录校验未通过。
        """
        reason = ""
        try:
            reason = self.plugin.local_files_degraded_reason() or ""
        except Exception:
            reason = ""
        if reason:
            return {
                "ok": False, "kb_unavailable": True,
                "error": f"知识库不可用 —— {reason}。"
                         "请到设置页修正「服务器目录」，或关闭「异地 RCON 模式」。",
            }
        health = self._kb_read_health()
        if health.get("ok") is False:
            return {"ok": False, "kb_unavailable": True, "error": health["error"], "read_health": health}
        return {"ok": False, "kb_unavailable": True, "error": "知识库未初始化"}

    @staticmethod
    def _save_fail_note(r: dict) -> str:
        """预设落盘失败时的界面提示（v0.23.5 第三轮）。

        预设动作**在内存里已经生效**（预设真的换了 / 建了 / 删了），所以业务上仍报
        ok=True —— 报 False 是另一种谎言。但「没写进磁盘」必须说出来，否则用户看到
        「已切换」、重启后却回到原预设，只会把这件事当成玄学。
        """
        if not isinstance(r, dict) or r.get("save_ok", True):
            return ""
        err = r.get("save_error") or "未知原因"
        return f"（⚠ 写入磁盘失败：{err}；重启后会回退到改动前的状态）"

    def _presets_payload(self, man) -> dict:
        """预设状态 + 服务端内容来源（v0.21.20：说明指纹是按 mods/ 还是 plugins/ 算的）。"""
        payload = dict(man.status())
        try:
            payload["server_content"] = self.plugin.server_content_text()
            payload["server_kind"] = self.plugin.server_identity().get("kind") or ""
        except Exception:
            payload["server_content"] = ""
            payload["server_kind"] = ""
        return payload

    async def get_presets(self):
        man = self._kbman()
        if man is None:
            return json_response(self._kb_uninit())
        payload = self._presets_payload(man)
        if self._kb_read_health().get("ok") is False:
            return json_response(self._kb_uninit())
        return json_response({"ok": True, **payload})

    async def switch_preset(self):
        man = self._kbman()
        if man is None:
            return json_response(self._kb_uninit())
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        pid, err = self._str_field(data, "id", required=True)
        if err:
            return json_response({"ok": False, "error": err})
        r = man.switch(pid)
        if not r.get("ok"):
            return json_response(r)
        self.plugin._apply_active_knowledge()
        p = man.active_preset() or {}
        return json_response({
            "ok": True, **self._presets_payload(man),
            "notice_text": (
                f"已切换到预设「{p.get('name')}」（指纹 {p.get('fingerprint') or '未绑定'}）"
                + self._save_fail_note(r)
            ),
        })

    async def create_preset(self):
        man = self._kbman()
        if man is None:
            return json_response(self._kb_uninit())
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        if not isinstance(data, dict):
            return json_response({"ok": False, "error": "参数错误"})
        name, err = self._str_field(data, "name")
        if err:
            return json_response({"ok": False, "error": err})
        copy_from, err = self._str_field(data, "copy_from")
        if err:
            return json_response({"ok": False, "error": err})
        copy_from = copy_from or None
        if copy_from is not None and man.get(copy_from) is None:
            return json_response({"ok": False, "error": "源预设不存在"})
        preset = man.create(
            name=name,
            copy_from=copy_from,
        )
        if preset.get("ok") is False:
            return json_response(preset)
        return json_response({
            "ok": True, **self._presets_payload(man),
            "created": preset,
            "notice_text": (
                f"已新建预设「{preset['name']}」（未绑定指纹，首次写入知识时自动绑定）"
                + self._save_fail_note(preset)
            ),
        })

    async def rename_preset(self):
        man = self._kbman()
        if man is None:
            return json_response(self._kb_uninit())
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        pid, err = self._str_field(data, "id", required=True)
        if err:
            return json_response({"ok": False, "error": err})
        name, err = self._str_field(data, "name", required=True)
        if err:
            return json_response({"ok": False, "error": err})
        p = man.rename(pid, name)
        if p is None:
            return json_response({"ok": False, "error": "预设不存在或名称为空"})
        return json_response({
            "ok": True, **self._presets_payload(man),
            "notice_text": "预设已重命名" + self._save_fail_note(p),
        })

    async def delete_preset(self):
        man = self._kbman()
        if man is None:
            return json_response(self._kb_uninit())
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        pid, err = self._str_field(data, "id", required=True)
        if err:
            return json_response({"ok": False, "error": err})
        was_active = pid == man.reg.get("active")
        r = man.remove(pid)
        if not r.get("ok"):
            return json_response(r)
        if was_active:
            self.plugin._apply_active_knowledge()
        return json_response({
            "ok": True, **self._presets_payload(man),
            "notice_text": "预设已删除" + self._save_fail_note(r),
        })

    async def bind_preset(self):
        """绑定/解绑预设指纹。target=server 表示绑定到当前服务端指纹。"""
        man = self._kbman()
        if man is None:
            return json_response(self._kb_uninit())
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        pid, err = self._str_field(data, "id", required=True)
        if err:
            return json_response({"ok": False, "error": err})
        target = data.get("target")
        if target == "server":
            fp: str | None = man.server_id
        elif target == "none":
            fp = None
        else:
            fp_raw, err = self._str_field(data, "fingerprint")
            if err:
                return json_response({"ok": False, "error": err})
            fp = fp_raw or None
        p = man.bind(pid, fp)
        if p is None:
            return json_response({"ok": False, "error": "预设不存在"})
        return json_response({
            "ok": True, **self._presets_payload(man),
            "notice_text": ((f"预设「{p['name']}」已绑定指纹 {p['fingerprint']}"
                             if p["fingerprint"] else f"预设「{p['name']}」已解绑指纹")
                            + self._save_fail_note(p)),
        })

    async def transfer_preset(self):
        """把知识整体复制/移动到另一个预设。"""
        man = self._kbman()
        if man is None:
            return json_response(self._kb_uninit())
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        src, dst = data.get("from", ""), data.get("to", "")
        mode = "move" if data.get("mode") == "move" else "copy"
        # v0.24.7（GPT 第二轮复核 P2-6）：id 必须是字符串再往下走 —— 收到数字 / 对象时
        # 此前会一路穿到 preset_path() 里抛 ValueError，接口直接 500。
        if not isinstance(src, str) or not isinstance(dst, str):
            return json_response({"ok": False, "error": "from / to 需要字符串"})
        src, dst = src.strip(), dst.strip()
        if not src or not dst:
            return json_response({"ok": False, "error": "from / to 必填"})
        r = man.transfer(src, dst, mode)
        if not r.get("ok"):
            return json_response(r)
        self.plugin._apply_active_knowledge()
        verb = "移动" if mode == "move" else "复制"
        extra = f"，{r['conflicts']} 条同名已保留目标版本" if r.get("conflicts") else ""
        # v0.23.5 第五轮：管理器早就把「源库清空失败」说出来了，这里却把它丢了 ——
        # 界面照样显示「移动成功」，源库条目其实原样躺在那里（GPT 第五轮 P1/P2）。
        # 两处都带上：notice_text 给人看，独立 `warning` 字段留给会读它的调用方。
        note = f"已把「{r['from']}」的 {r['count']} 条知识{verb}到「{r['to']}」{extra}"
        warn = str(r.get("warning") or "")
        if warn:
            note += f"（⚠ {warn}）"
        return json_response({
            "ok": True, **self._presets_payload(man),
            "notice_text": note,
            "warning": warn,
        })

    async def preset_notice(self):
        """指纹不匹配提醒：action = seen（弹窗已显示）/ ack（知道了）/ suppress（本次不再提醒）/ enable（重新开启提醒）。"""
        man = self._kbman()
        if man is None:
            return json_response(self._kb_uninit())
        data, body_err = await self._body()
        if body_err:
            return json_response({"ok": False, "error": body_err})
        action = data.get("action", "ack")
        if action == "seen":
            # v0.21.8：弹窗只要真的显示过就记账 —— 同一轮（预设 × 服务端指纹）不再重复弹，
            # 指纹下次变动后重新拥有一次弹窗机会。
            man.mark_notice_shown()
            return json_response({"ok": True, **self._presets_payload(man), "notice_text": ""})
        if action == "suppress":
            man.ack_notice(suppress=True)
            text = "已关闭本轮指纹不匹配提醒（服务端指纹下次变动时会重新提示，也可在知识库页重新开启）"
        elif action == "enable":
            man.set_suppress(False)
            text = "已重新开启指纹不匹配提醒"
        else:
            man.ack_notice(suppress=False)
            text = "已了解指纹不匹配提醒"
        return json_response({"ok": True, **self._presets_payload(man), "notice_text": text})

    async def rescan(self):
        """重建物品词典 + 重算服务端指纹（换服 / 排障用）。"""
        plugin = self.plugin
        try:
            note = await plugin._sync_server_context(rebuild_dictionary=True)
        except Exception as e:
            return json_response({"ok": False, "error": f"重建失败：{e}"})
        d = getattr(plugin, "_dictionary", None)
        stats = (
            {"mods": len(d.mods), "items": len(d.items), "recipes": len(d.recipes)}
            if d is not None else {}
        )
        return json_response({"ok": True, "dict_stats": stats, "notice_text": note})
