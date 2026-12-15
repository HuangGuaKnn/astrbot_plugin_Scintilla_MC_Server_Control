"""v0.7.0 多 Agent 工作流 · 流水线编排。

流水线（全部 Agent 为独立提示词的 LLM 调用，无人格，与主会话隔离）：

  入口 mc_workflow 工具
    ├─ Agent#1 分类器：simple（原版指令）→ 直接执行，同步秒回
    │                 complex（模组任务）→ 后台流水线 + 完成通知
    ├─ Agent#2 模板判断器：现有知识库模板够用？
    │    够 → 直接进入实现
    │    不够 → Agent#3 模板工程师（前瞻建库，写回知识库）
    ├─ Agent#4 实现器：套模板构造命令 → RCON 执行 → 验证（多轮修正）
    │    成功 → 结束，回传简短结果
    │    失败 → Agent#5 纠错器（根因分析 → 修正模板写库 → 重试）
    └─ 最终结果：主动推送「完成通知」（后台任务路径）
"""
from __future__ import annotations

import asyncio
import json
import re
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Any

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import Plain
from astrbot.core.message.message_event_result import MessageChain

from .strict_bool import strict_bool
from .agent_llm import AgentLLM
from .agent_prompts import AGENT_DEFINITIONS
from .command_result import (
    KNOWN_STATUSES,
    STATUS_LABEL,
    CommandResult,
    classify_command_output,
    format_results,
    is_idempotent_command,
    is_non_idempotent_command,
    is_silent_command,
    looks_like_complex_task,
)
from .player_admin import _audit_path, _redact
from .rcon import RconError, RconTimeoutError
from .text_outbound import RCON_SAFE_BYTES, fit_command_to_budget
from .version_caps import ITEM_PREFLATTEN_CUTOVER, preflatten_block_reason

MAX_IMPLEMENT_ROUNDS = 3      # 实现器单次最多尝试轮数
MAX_CORRECT_ROUNDS = 2        # 纠错循环最多轮数
KB_RESULT_LIMIT = 6           # 知识库检索条数
RECENT_LOG_LIMIT = 200        # 最近任务只留记录；超出后删除最旧的一半
_RECENT_LOG_FIELDS = ("ts", "kind", "target", "status", "detail_excerpt")


def _recent_log_path() -> Path:
    """与玩家审计放在同一个插件数据目录；路径不来自任务入参。"""
    return _audit_path().with_name("workflow_recent.jsonl")

# ---- v0.24.7（GPT 第二轮复核 P1-5）：工作流资源边界默认值 ----
#: 单批（实现器一次返回）命令数上限。挡住「一口气返回几百条命令」的批次。
DEFAULT_MAX_BATCH_COMMANDS = 40
#: 单任务累计**发送**条数上限（跨实现轮 + 纠错轮一起算）。
DEFAULT_MAX_TASK_COMMANDS = 120
#: 单任务累计**发送**字节上限（UTF-8）。条数少但每条都是巨型 NBT 的场合靠它兜。
DEFAULT_MAX_TASK_BYTES = 256 * 1024

#: v0.22.8（核验 P1）：**结果不确定**的判定状态 —— 命令可能已经在服务器上生效了。
#:
#: 出现其中任何一种，工作流就必须停下来问人：既不进下一轮实现（实现器会重新生成同一条
#: 命令并再发一次），也不交给纠错 Agent「换个写法重发」。
#:
#: 不在本集合里的失败口径（``failed`` / ``syntax_error``）含义是**确定没生效**，
#: 重发不会产生第二份后果 —— 那才是允许自动重试的场合。
UNCERTAIN_STATUSES = frozenset({"unknown", "inferred_success", "dispatched_unconfirmed"})

# v0.22.6：非幂等命令清单已迁到 core/command_result.py（唯一实现），此处仅转发引用。
# 不要再在本文件里维护第二份 —— 两份清单迟早会分叉，而分叉的代价是重复副作用。


def _cmd_text(item: Any) -> str:
    """从「命令条目」（dict 或纯字符串）里取出要发送的命令原文。"""
    if isinstance(item, dict):
        return str(item.get("command", "") or "")
    return str(item or "")


class SendBudget:
    """单任务发送预算（v0.24.7 · GPT 第二轮复核 P1-5）。

    为什么要有它：命令是 LLM 现编的，**条数与体积此前没有任何上限** ——
    一句「把这片地铺满 600 个方块」「给全服每人发一套装备」就足以让流水线连着
    跑几百次 RCON 往返，把共享连接和任务资源一起占满（RCON 是单连接串行的，
    期间所有人的指令都排在后面）。三类上限缺一不可：

      · **单批条数** —— 挡住「实现器一次返回几百条命令」的批次；
      · **单任务累计条数** —— 挡住「每轮都合法、轮数叠起来失控」；
      · **单任务累计字节** —— 条数不多但每条都是巨型 NBT 的场合，只有字节数看得见。

    动作口径：**超限的命令一条都不发**（fail-closed），并把原因原样回传给实现器 /
    用户。故意不做「截断到上限就发」—— 截断会让实现器以为「已经做完了」，
    那是最坏的一种「成功」；而明确报错能让人把任务拆小再来。
    """

    def __init__(
        self,
        *,
        max_batch: int = DEFAULT_MAX_BATCH_COMMANDS,
        max_commands: int = DEFAULT_MAX_TASK_COMMANDS,
        max_bytes: int = DEFAULT_MAX_TASK_BYTES,
    ) -> None:
        self.max_batch = max(1, int(max_batch))
        self.max_commands = max(1, int(max_commands))
        self.max_bytes = max(1, int(max_bytes))
        self.used_commands = 0
        self.used_bytes = 0
        #: 用尽原因（非空 = 之后一条都不再放行）
        self.exhausted = ""

    # ---- 单批：整批要么全放行、要么一条都不发 ----

    def check_batch(self, commands: list) -> str:
        """本轮命令数超上限则返回拒绝文案（调用方必须**一条都不发**），否则返回空串。"""
        n = 0
        for item in commands or []:
            text = _cmd_text(item).strip()
            if text.startswith("/"):
                text = text[1:]
            if text.strip():
                n += 1
        if n > self.max_batch:
            return (
                f"本轮命令数 {n} 条，超过单批上限 {self.max_batch} 条 —— 为避免把共享 RCON "
                f"连接和任务资源占满，这一批**一条都没有发送**。"
                f"请拆成多次任务（每次不超过 {self.max_batch} 条）后重试。"
            )
        return ""

    # ---- 单条：逐条记账，用尽后一律拒发 ----

    def take(self, cmd: str) -> str:
        """为一条命令申请发送额度：返回空串 = 放行，否则返回**拒发原因**。"""
        if self.exhausted:
            return f"未发送：{self.exhausted}。"
        nbytes = len(str(cmd).encode("utf-8"))
        if self.used_commands + 1 > self.max_commands:
            self.exhausted = f"本任务累计发送已达 {self.max_commands} 条上限"
            return (
                f"未发送：{self.exhausted}（把任务拆小，或调高「工作流 · 单任务命令条数上限」）。"
            )
        if self.used_bytes + nbytes > self.max_bytes:
            self.exhausted = (
                f"本任务累计命令体积已达 {self.max_bytes} 字节上限（这一条 {nbytes} 字节）"
            )
            return (
                f"未发送：{self.exhausted}（巨型 NBT / 批量命令请拆成多次任务，"
                "或调高「工作流 · 单任务命令字节上限」）。"
            )
        self.used_commands += 1
        self.used_bytes += nbytes
        return ""

    def snapshot(self) -> dict:
        """预算用量（日志 / 回执用）。"""
        return {
            "commands": int(self.used_commands),
            "max_commands": int(self.max_commands),
            "bytes": int(self.used_bytes),
            "max_bytes": int(self.max_bytes),
            "max_batch": int(self.max_batch),
            "exhausted": self.exhausted,
        }


class MCWorkflow:
    """多 Agent 工作流编排器。"""

    def __init__(self, plugin):
        self.plugin = plugin
        # 使用 AstrBot 管理的插件 logger（带 plugin_tag，避免日志格式化崩溃）
        self.logger = plugin.logger
        self.agent = AgentLLM(plugin.context, plugin.config, plugin._cfg, logger=plugin.logger)
        self._tasks: set[asyncio.Task] = set()
        self.logs: deque[dict] = deque()  # 最近任务日志（WebUI 展示，保留上限见 _trim_logs）
        self._recent_path: Path | None = None
        self._recent_log_warned = False
        try:
            self._recent_path = _recent_log_path()
            self._load_recent_logs()
        except Exception as exc:                              # 日志故障不得阻止工作流初始化
            self._warn_recent_logs(exc)
        # v0.23.2：已知服务端 < 1.13 的标记（发送前守门用，见 _refresh_version_context）
        self._preflatten = False

    def _log(self, **kw) -> None:
        """记录一条任务日志。"""
        self.logs.appendleft({
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            **kw,
        })
        self._trim_logs()
        self._persist_recent_logs()

    def _trim_logs(self) -> None:
        if len(self.logs) > RECENT_LOG_LIMIT:
            for _ in range(len(self.logs) // 2):
                self.logs.pop()

    @staticmethod
    def _recent_record(row: dict) -> dict:
        """只落五个最小字段；全部文本沿用玩家审计脱敏，详情最多 200 字符。"""
        return {
            "ts": _redact(str(row.get("ts", ""))),
            "kind": _redact(str(row.get("kind", ""))),
            "target": _redact(str(row.get("player", row.get("target", "")))),
            "status": _redact(str(row.get("status", ""))),
            "detail_excerpt": _redact(str(row.get("detail", row.get("detail_excerpt", ""))))[:200],
        }

    def _warn_recent_logs(self, exc: Exception) -> None:
        """每个实例只告警一次；日志落盘故障不升级为任务失败。"""
        if not getattr(self, "_recent_log_warned", False):
            self._recent_log_warned = True
            self.logger.warning("最近任务记录读写失败，任务仍正常执行：%s: %s",
                                type(exc).__name__, _redact(str(exc)))

    def _load_recent_logs(self) -> None:
        """启动时仅恢复展示记录，不恢复协程、不调用任何任务执行入口。"""
        try:
            with self._recent_path.open("r", encoding="utf-8") as stream:
                for line in stream:
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict) or not all(
                            isinstance(row.get(key), str) for key in _RECENT_LOG_FIELDS
                        ):
                            raise ValueError("最近任务记录字段不完整")
                    except (ValueError, TypeError) as exc:
                        self._warn_recent_logs(exc)
                        continue
                    record = self._recent_record(row)
                    # 保持现有 WebUI 的 request / player / detail 消费字段。原始请求
                    # 不在最小留档字段里，重载后明确说明，不能把摘要伪装成原始请求。
                    self.logs.appendleft({
                        **record,
                        "request": "历史任务" + (f" · {record['target']}" if record["target"] else ""),
                        "player": record["target"],
                        "detail": record["detail_excerpt"],
                        "historical": True,
                    })
                    self._trim_logs()
        except FileNotFoundError:
            pass

    def _persist_recent_logs(self) -> None:
        # 未经过 __init__ 的隔离替身继续只记内存；绝不在 _log 懒解析真实数据目录。
        path = getattr(self, "_recent_path", None)
        if path is None:
            return
        temporary = None
        try:
            # 最多 200 行的小快照。先写临时文件再替换，失败时仍保留上一份完整记录。
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="\n", dir=path.parent,
                prefix=path.name + ".", suffix=".tmp", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                for row in reversed(self.logs):
                    stream.write(json.dumps(self._recent_record(row), ensure_ascii=False) + "\n")
            temporary.replace(path)
        except Exception as exc:                              # 不干扰任务执行与完成通知
            self._warn_recent_logs(exc)
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def recent_logs(self, limit: int = 12) -> list[dict]:
        return list(self.logs)[:limit]

    # =============== 配置 ===============

    def _cfg(self, key: str, default: Any = None) -> Any:
        """读一条插件配置；**读不到就回默认值**，绝不让配置读取炸掉执行路径。

        v0.24.7（GPT 第二轮复核 P1-5 的连带）：`_send_budget()` 让**命令执行路径**
        第一次依赖配置读取，而 `tests/test_simple_workflow_result.py` 用 `__new__`
        造了个只带 rcon 的替身宿主（配置不在它的判据范围内）—— 于是「读配置」这件
        小事的失败面被放大成「连命令都执行不了」。默认值本身就是安全边界，回落即可。
        """
        getter = getattr(self.plugin, "_cfg", None)
        if getter is None:
            return default
        try:
            return getter(key, default)
        except Exception:                                        # noqa: BLE001
            return default

    @property
    def enabled(self) -> bool:
        return strict_bool(self._cfg("agent_workflow_enabled", True), True)

    def _cfg_int(self, key: str, default: int, lo: int, hi: int) -> int:
        """读一个整数配置项，坏值 fail-closed 回落到默认值并夹在 [lo, hi] 内。

        v0.24.7（GPT 第二轮复核 P1-5）：手工编辑的配置文件里写 ``"abc"`` / ``null``
        / 负数都很常见，而这三个上限是**安全边界** —— 解析不出来时只能回默认值，
        绝不能因为「值是坏的就变成 0」，那等于把闸门整个拆掉。
        """
        try:
            value = int(self._cfg(key, default))
        except (TypeError, ValueError):
            value = int(default)
        return max(lo, min(hi, value))

    def _send_budget(self) -> SendBudget:
        """按配置创建一个**单任务**发送预算（v0.24.7）。"""
        return SendBudget(
            max_batch=self._cfg_int("agent_max_batch_commands",
                                    DEFAULT_MAX_BATCH_COMMANDS, 1, 1000),
            max_commands=self._cfg_int("agent_max_task_commands",
                                       DEFAULT_MAX_TASK_COMMANDS, 1, 10000),
            max_bytes=self._cfg_int("agent_max_task_bytes",
                                    DEFAULT_MAX_TASK_BYTES, 512, 64 * 1024 * 1024),
        )

    # =============== 工具入口（主 LLM 调用） ===============

    async def dispatch(
        self, event: AstrMessageEvent, request: str, player: str = ""
    ) -> str:
        """mc_workflow 工具入口。返回给主 LLM 的简短文本。"""
        # v0.23.9：世代标记必须**每次入口重算** —— 热切服务端（设置页保存）不走重载，
        # 缓存在 __init__ 的 _preflatten 会残留旧世代的判断。
        self._refresh_version_context()
        if not self.enabled:
            return "[MC工作流] 多Agent工作流未启用。"
        if not request or not request.strip():
            return "[MC工作流] 请求内容为空，请描述要执行的任务。"

        umo = event.unified_msg_origin
        # ---- v0.22.6（批次 2）：注入服务端版本上下文 ----
        # 必须**在分类器之前**注入：分类器是第一个 LLM 调用，且 simple 路径的
        # 命令就是它生成的 —— 事故里 1.21 组件语法正是分类器写出来的。
        self._refresh_version_context()

        # ---- Agent#1 分类（同步，快速）----
        cls = await self.agent.classify(request, umo=umo)
        if not cls:
            self._log(request=request, player=player, status="error", detail="分类器无响应")
            return "[MC工作流] 分类器无响应，请稍后重试或直接使用具体工具。"
        ctype = str(cls.get("type", "complex")).strip().lower()

        # ---- 玩家决策守门（v0.9.0）：指令声明 > 绑定id > 终止任务并通知 ----
        decided = await self._decide_player(event, request, player, cls)
        if decided["abort"]:
            self._log(request=request, player=player, status="aborted",
                      detail=decided["reason"], kind="player_missing")
            return f"[MC工作流·终止] {decided['reason']}"
        player = decided["player"]
        player_source = str(decided.get("source", ""))

        # ---- v0.22.6 确定性路由守门 ----
        # 不能只依赖分类器 prompt：agent_prompts.py 里「原版物品 = simple」与
        # 「复杂 NBT 结构（附魔…）= complex」两条规则在「附魔原版剑」上**重叠**，
        # 实测 LLM 选了 simple —— 而 simple 恰恰是防护最弱的一条路径。
        # 命中复杂特征时**强制转 complex**；绝不「先跑一次 simple 再转」。
        if ctype == "simple" and looks_like_complex_task(request, cls.get("commands")):
            self._log(request=request, player=player, status="running",
                      detail="分类器判定 simple，但命中复杂 NBT 特征，已强制转 complex",
                      kind="complex")
            ctype = "complex"

        if ctype == "simple":
            # 简单路径：同步执行，秒回
            result, wf_status = await self._run_simple(cls, request, player, event)
            self._log(request=request, player=player, status=wf_status,
                      detail=f"simple：{result}", kind="simple")
            tag = {"done": "完成", "unknown": "结果未知"}.get(wf_status, "失败")
            return f"[MC工作流·{tag}] {result}"

        # 复杂路径：后台流水线 + 完成通知
        self._log(request=request, player=player, status="running",
                  detail="复杂任务进入后台流水线", kind="complex")
        # v0.23.x：登记进插件任务册（policy="parallel" —— 多个复杂任务可以同时在跑），
        # 插件卸载 / 重载时随任务册一起取消；否则流水线会活过一个已终止的插件。
        # 本地 _tasks 集合保留：流水线内部要拿它判断「还有没有在跑的任务」。
        reg = getattr(self.plugin, "_bg", None)
        coro = self._run_complex_async(request, player, event, umo, player_source=player_source)
        task = reg.spawn("workflow", coro, policy="parallel") if reg is not None \
            else asyncio.create_task(coro)
        if task is None:
            self._log(request=request, player=player, status="failed",
                      detail="插件正在卸载，复杂任务未启动", kind="complex")
            return "[MC工作流·终止] 插件正在卸载，本次复杂任务未启动。"
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return f"[MC工作流·已开始] 复杂任务已进入后台流水线：{request.strip()[:60]}，完成后将自动通知。"

    # =============== 版本上下文（v0.22.6 批次 2） ===============

    def _refresh_version_context(self) -> None:
        """把当前服务端版本能力注入 Agent（失败不得影响主流程）。

        版本来源优先级：手动声明 > 文件探测 > 未知（见 core/version_caps.py）。
        探测失败**不是**异常路径：会注入「版本未知 → 禁止构造带数据命令」的
        显式降级指令，而不是默默让 LLM 猜。
        """
        try:
            text = self.plugin._version_context_text()
        except Exception as e:  # noqa: BLE001
            self.logger.warning("版本上下文注入失败（按未注入处理）: %s", e)
            text = ""
        try:
            self.agent.set_version_context(text)
        except Exception as e:  # noqa: BLE001
            self.logger.warning("版本上下文写入 Agent 失败: %s", e)

        # ---- v0.23.2（GPT 续单裁决 Q4）：记录「已知服务端 < 1.13」标记 ----
        # 提示词只是**软约束**，裁决要求代码侧硬拦（「1.12.2 + 附魔请求 →
        # 不调用 rcon.command()」）。这里算一次，供两条执行路径的发送前守门复用。
        self._preflatten = False
        try:
            _info = self.plugin._resolve_version_info()
            self._preflatten = bool(
                _info.mc is not None and tuple(_info.mc) < ITEM_PREFLATTEN_CUTOVER
            )
        except Exception as e:  # noqa: BLE001
            self.logger.warning("预扁平化标记解析失败（按放行处理）: %s", e)

    #: B5：预扁平化世代的 give —— 只接受「玩家 + 物品名 + 数量? + 数据值? + NBT?」
    _B5_GIVE_RE = re.compile(
        r"^give\s+(\S+)\s+(\S+)(?:\s+(\d+))?(?:\s+(\d+))?(?:\s+(\{.*\}))?\s*$",
        re.IGNORECASE,
    )

    def _b5_reroute_give(self, cmd: str) -> tuple:
        """B5（< 1.13）：把 ``give`` 交生成器重构；返回 ``(命令, 拒绝原因, 是否已验证)``。

        - 非预扁平化世代 / 非 ``give`` → 原样返回（后续照旧走既有版本拦，语义不变）；
        - 生成器放行 → 返回**重构后的家族名命令**并标记「已验证」（域内数据值由域表校验）；
        - 生成器拒绝（扁平名 / 域外数据值 / 越界数量 / 非法 NBT / 玩家名不合语法）
          → 返回 ``None`` + 原因（fail-closed：绝不把 LLM 手写的命令直接下发）。
        """
        if not getattr(self, "_preflatten", False):
            return cmd, "", False
        m = self._B5_GIVE_RE.match(cmd)
        if not m:
            return cmd, "", False
        player, item = m.group(1), m.group(2)
        count = int(m.group(3)) if m.group(3) else 1
        damage = int(m.group(4)) if m.group(4) else None
        nbt = m.group(5) or ""
        plan_fn = getattr(self.plugin, "_legacy_give_plan", None)
        if plan_fn is None:
            # 环境里没有 B5 生成器（替身 / 降级装配）：交回既有版本拦，绝不给未验证命令开口子
            return cmd, "", False
        plan = plan_fn(player, item, count, damage=damage, nbt=nbt)
        # 替身 / 降级装配里可能没有 logger：缺了就不记，绝不因为写日志把转交器炸掉
        _lg = getattr(self, "logger", None)
        if _lg is not None:
            _lg.info(
                "[B5] give 转交生成器: %r → ok=%s %r", cmd, plan.ok, plan.command or plan.reason
            )
        if not plan.ok:
            return None, f"{plan.reason}（预扁平化世代：物品「{item}」未能安全构造）", False
        return plan.command, "", True

    def _preflatten_block(self, cmd: str) -> str:
        """已知服务端 < 1.13 时该命令是否被拦（v0.23.2）；返回原因或空串。

        只作用于**自动构造**路径（工作流 / mc_give_item）；
        用户显式写下的命令（mc_execute_command）不由它拦。
        """
        if not getattr(self, "_preflatten", False):
            return ""
        return preflatten_block_reason(cmd)

    # =============== 简单路径 ===============

    async def _run_simple(
        self, cls: dict, request: str, player: str, event: AstrMessageEvent
    ) -> tuple[str, str]:
        """simple：执行分类器给出的建议命令。返回 ``(回执正文, 工作流状态)``。

        v0.22.6：**不得**再以「``rcon.command()`` 没抛异常」当作成功。
        服务器回一句报错文本，在 RCON 层面同样算「收到了响应」—— 旧实现因此把

            Expected whitespace to end one argument, but found trailing data

        计成 1/1 成功；而成功分支 ``if ok_count == len(commands): return summary``
        又把明细整段丢弃，服务器原文就此消失，回执写「已执行 1/1 条命令」，
        游戏里什么都没有。

        现在每条命令都过 :func:`classify_command_output`：
        明细**无论成败都回传**，并给出整体状态供上层写工作流日志（不再固定 ``done``）。
        """
        commands = cls.get("commands") or []
        if not commands:
            return (
                f"任务「{request.strip()[:40]}」无需执行命令（已由分类器判定为简单查询类）。",
                "done",
            )
        # v0.9.0：把命令中的玩家目标替换为决策后的玩家名（绑定兜底/@选择器除外）
        commands = self._apply_player_to_commands(commands, player)

        # v0.24.7（GPT 第二轮复核 P1-5）：simple 路径与本文件复杂路径**同一套资源边界**。
        # 分类器也是 LLM，「一口气给出几百条命令」在这里同样可能发生；旧实现只按
        # 单条长度把关，对**条数**与**累计体积**完全没有闸门。
        budget = self._send_budget()
        batch_deny = budget.check_batch(commands)
        if batch_deny:
            self.logger.warning("[资源边界] simple 路径拒绝整批：%s", batch_deny)
            return batch_deny, "failed"

        rcon = await self.plugin._get_rcon()
        reports: list[CommandResult] = []
        for cmd in commands:
            cmd = str(cmd).strip()
            if cmd.startswith("/"):
                cmd = cmd[1:]  # 防呆：去掉多余的斜杠
            if not cmd:
                continue
            denied = await self.plugin._safe_command(event, cmd)
            if denied:
                reports.append(CommandResult(
                    command=cmd, status="failed",
                    reason=f"被权限闸门拒绝：{denied}",
                ))
                continue
            # v0.23.2（裁决 Q4）：已知服务端 < 1.13 → 该命令族不自动构造（代码侧硬拦）
            # v0.23.9（B5 接线）：唯一例外 —— give 先交生成器重构，域表校验通过才算「已验证」
            _orig = cmd
            cmd, _b5_reason, _b5_ok = self._b5_reroute_give(cmd)
            if cmd is None:
                reports.append(CommandResult(
                    command=_orig, status="skipped", reason=_b5_reason,
                ))
                continue
            _pf = "" if _b5_ok else self._preflatten_block(cmd)
            if _pf:
                reports.append(CommandResult(
                    command=cmd, status="skipped", reason=_pf,
                ))
                continue
            # v0.24.6（P1）：同 _exec_commands —— 先按字节压进单包预算再发
            cmd, _byte_note = fit_command_to_budget(
                cmd, RCON_SAFE_BYTES, mode="truncate", log=self.logger
            )
            if _byte_note:
                self.logger.warning("[字节闸门] %s", _byte_note)
            # v0.24.7（GPT 第二轮复核 P1-5）：单任务累计条数 / 字节预算。
            # 超出即在**本地拒发**并如实上报（skipped），绝不放宽成「发一半」。
            _deny = budget.take(cmd)
            if _deny:
                reports.append(CommandResult(
                    command=cmd, status="skipped", reason=_deny,
                ))
                continue
            try:
                out = await rcon.command(cmd)
                reports.append(classify_command_output(
                    cmd,
                    str(out),
                    # 两个维度分别取事实，缺一不可（见 core/command_result.py docstring）
                    boundary_confirmed=getattr(rcon, "last_boundary_confirmed", None),
                    response_received=bool(
                        getattr(rcon, "last_response_received", False)
                    ),
                ))
            except RconTimeoutError as e:
                # v0.22.2：结果未知 —— 不计入成功，也绝不自动重发（防重复副作用）
                reports.append(CommandResult(
                    command=cmd, status="unknown",
                    reason=f"未收到响应（结果未知，不会自动重发）：{e}",
                ))
            except Exception as e:
                reports.append(CommandResult(
                    command=cmd, status="unknown",
                    reason=f"执行异常（结果未知）：{e}",
                ))

        ok = sum(1 for r in reports if r.ok)
        # v0.22.7：inferred_success 单列 —— 它既不算成功（不谎报），
        # 也不算失败（命令确实发出去了），必须让用户看见这一档。
        inferred = sum(1 for r in reports if r.status == "inferred_success")
        dispatched = sum(1 for r in reports if r.status == "dispatched_unconfirmed")
        syntax = sum(1 for r in reports if r.status == "syntax_error")
        unknown = sum(1 for r in reports if r.status == "unknown")
        failed = sum(1 for r in reports if r.status == "failed")
        skipped = sum(1 for r in reports if r.status == "skipped")   # v0.23.2

        # 工作流日志状态：不再无条件写 done
        if reports and all(r.ok for r in reports):
            wf_status = "done"
        elif unknown or inferred:
            # 未确认（inferred_success）也算「没能确认成功」，但它不是 failed
            wf_status = "unknown"
        else:
            wf_status = "failed"

        head = f"已成功 {ok}/{len(reports)} 条命令"
        for n, label in (
            (inferred, "已执行但未确认"),
            (dispatched, "已发送但边界未确认"),
            (syntax, "语法错误（未执行）"),
            (failed, "失败"),
            (unknown, "结果未知"),
            (skipped, "因服务端版本不支持自动生成而未发送"),
        ):
            if n:
                head += f"；{n} 条{label}"

        # 明细**永远**回传 —— 旧实现在「全部成功」时把它整段丢弃，错误文本就此消失
        detail = format_results(reports)
        nl = chr(10)   # 不写反斜杠 n 转义：避免被编辑工具还原成真实换行
        text = f"{head}{nl}{nl}{detail}" if detail else head

        if syntax and ok == 0 and not (failed or unknown or dispatched):
            # 全是语法错误：按修订单 §六「第一批不自动重试」——
            # 如实上报服务器原文，**绝不**宣称成功，也不原样重发。
            text += (
                nl + nl
                + "检测到服务器命令语法错误，本次**未自动重发**。"
                "已保留服务器返回原文，建议转入复杂工作流修正。"
            )
        return text, wf_status

    # =============== 复杂路径（后台） ===============

    async def _run_complex_async(
        self, request: str, player: str, event: AstrMessageEvent, umo: str,
        player_source: str = "",
    ) -> None:
        """后台执行完整复杂流水线，完成后主动推送通知。"""
        t0 = time.time()
        # 总超时兜底（防止 LLM 挂起导致任务永久卡死）
        total_timeout = max(60, int(self._cfg("workflow_total_timeout", 1800)))
        try:
            result_text, ok = await asyncio.wait_for(
                self._run_complex(request, player, umo, player_source=player_source), timeout=total_timeout
            )
        except asyncio.TimeoutError:
            result_text, ok = (
                f"工作流执行超时（超过 {total_timeout}s），请稍后重试或拆分请求。",
                False,
            )
        except Exception as e:
            self.logger.exception("复杂工作流执行异常")
            result_text, ok = f"工作流内部异常: {e}", False
        self._log(request=request, player=player,
                  status="done" if ok else "failed",
                  detail=result_text[:120], kind="complex",
                  cost=f"{time.time()-t0:.1f}s")

        # 推送完成通知（平台消息）
        try:
            head = "完成" if ok else "失败"
            await event.send(
                MessageChain([Plain(f"[MC工作流·{head}] {result_text}")])
            )
        except Exception as e:
            self.logger.warning("推送完成通知失败: %s", e)

    async def _run_complex(
        self, request: str, player: str, umo: str, player_source: str = ""
    ) -> tuple[str, bool]:
        """复杂路径核心逻辑。返回 (结果文本, 是否成功)。"""
        # 玩家名规范化：把 explicit 的聊天昵称/别名映射成服务器真实在线玩家名（bound 已是真实名）
        try:
            player, online_players = await self._resolve_player(player, request, player_source=player_source)
        except TypeError:
            player, online_players = await self._resolve_player(player, request)
        online_text = ", ".join(online_players) if online_players else ""
        # v0.24.9（外部复核 P1）：多 Agent 路径原先**直读** plugin 的两个对象，绕过了总开关 ——
        # 关掉「词典与知识库」之后，工具已经停手，工作流却照旧检索知识库、用词典反查 ID。
        # 这里与工具闸门同口径：总开关关着就当这两个对象不存在（AI 侧一视同仁）。
        # 替身/降级装配里可能没有这个方法 —— 按「开」处理（总开关是可用性闸门，不是安全边界）
        _master_fn = getattr(self.plugin, "_knowledge_master_enabled", None)
        _kb_ok = bool(_master_fn()) if callable(_master_fn) else True
        kb = self.plugin._knowledge if _kb_ok else None
        dictionary = self.plugin._dictionary if _kb_ok else None

        # ---- 检索知识库 ----
        kb_entries = []
        if kb is not None:
            try:
                kb_entries = await kb.asearch(request, limit=KB_RESULT_LIMIT)
            except Exception as e:
                self.logger.warning("知识库检索失败: %s", e)
        kb_text = self._fmt_entries(kb_entries, "知识库检索结果")

        # ---- Agent#2 模板判断 ----
        judge = await self.agent.judge(request, kb_text, umo=umo)
        sufficient = bool(judge and judge.get("sufficient"))

        if not sufficient:
            # ---- Agent#3 模板工程师（前瞻建库）----
            dict_text = ""
            if dictionary is not None:
                try:
                    hits = dictionary.search_items(request, limit=5)
                    # v0.24.2（F08）：与 mc_search_item 出口同一口径 —— 命中变体时
                    # 必须把数据值带上，否则工程师只知道 minecraft:wool，
                    # 「先搜准 ID 再发放」的推荐流程会静默丢颜色/材质。
                    def _fmt_hit(h):
                        s = f"{h.get('zh','') or h.get('en','')}={h.get('id','')}"
                        if h.get("variant_damage") is not None:
                            s += f" 数据值{h['variant_damage']}"
                            if h.get("variant_display"):
                                s += f"（{h['variant_display']}）"
                        return s
                    dict_text = "；".join(_fmt_hit(h) for h in hits)
                except Exception:
                    pass
            eng = await self.agent.engineer(
                request, kb_text, dict_text, umo=umo
            )
            created = []
            #: v0.23.5 第三轮：写进了内存但**没落盘**的条目（重启即失 → 不能报成功）
            unsaved: list[str] = []
            if eng and eng.get("templates"):
                for tpl in eng["templates"]:
                    topic = str(tpl.get("topic", "")).strip()
                    content = str(tpl.get("content", "")).strip()
                    if topic and content and kb is not None:
                        try:
                            kb.save_entry(topic, content, source="agent_engineer")
                            if getattr(kb, "last_save_ok", True):
                                created.append(topic)
                            else:
                                unsaved.append(topic)
                                self.logger.warning(
                                    "模板写库未落盘 %s: %s", topic,
                                    getattr(kb, "last_save_error", ""),
                                )
                        except Exception as e:
                            self.logger.warning("模板写库失败 %s: %s", topic, e)
                if created:
                    kb_text = (
                        f"{kb_text}\n\n【模板工程师新建/更新】\n"
                        + "\n---\n".join(
                            f"topic: {t}\ncontent: {c}"
                            for t, c in [
                                (str(x.get("topic", "")), str(x.get("content", "")))
                                for x in eng["templates"]
                            ]
                        )
                    )
                if unsaved:
                    kb_text = (
                        f"{kb_text}\n\n【⚠ 以下模板只写进了内存、未落盘（重启后会丢失）】\n"
                        + "\n".join(f"- {t}" for t in unsaved)
                    )
            self.logger.info("模板工程师产出: %s", created or eng)

        # ---- Agent#4 实现器循环 ----
        max_impl = max(1, int(self._cfg("agent_max_implement_rounds", MAX_IMPLEMENT_ROUNDS)))
        max_corr = max(0, int(self._cfg("agent_max_correct_rounds", MAX_CORRECT_ROUNDS)))
        # v0.24.7（GPT 第二轮复核 P1-5）：**单任务**发送预算。实现轮与纠错轮共用同一本账
        # —— 分开记账的话，纠错循环每轮都能把额度重新拿满，等于没有上限。
        budget = self._send_budget()
        failures = ""
        retry_hint = ""
        last_out = None
        #: v0.22.9（P1-b）：本任务内**已确认成功**的命令（规范化文本），跨轮记账 ——
        #: 同一任务里绝不重发，避免重复副作用。
        confirmed: set[str] = set()
        for rnd in range(1, max_impl + 1):
            out = await self.agent.implement(
                request, player, kb_text, failures, retry_hint, umo=umo,
                online_players=online_text,
            )
            if not out:
                failures = "实现器无响应。"
                break
            last_out = out
            commands = out.get("commands") or []
            if not commands:
                failures = f"实现器未给出命令（第{rnd}轮）。reasoning: {out.get('reasoning','')}"
                continue

            # v0.22.9（P1-b）：本轮不许重发**已经确认生效过**的命令 ——
            # 触发场景：上一轮命令全部成功、但实现器自评「没做完」，
            # 于是它重新生成同一批命令（原实现会照发 → 重复副作用）。
            fresh, dups = self._split_confirmed(commands, confirmed)
            if not fresh:
                # 整批都是已生效命令 → 停手问人，一条都不重发
                return self._confirmed_halt_text(dups), False
            if dups:
                self.logger.info(
                    "跳过已确认生效的命令 %d 条（避免重复副作用）：%s", len(dups), dups
                )
            # v0.24.7（P1-5）：整批超上限 → **一条都不发**，把原因回给实现器让它拆小
            batch_deny = budget.check_batch(fresh)
            if batch_deny:
                self.logger.warning("[资源边界] 实现器第 %d 轮整批拒绝：%s", rnd, batch_deny)
                failures = batch_deny
                continue
            exec_reports = await self._exec_commands(fresh, player, online_players, budget)
            # v0.22.10：记账同样 fail-closed —— 报告与命令对不上就停手，不拿半截账往下跑
            newly, contract_err = self._newly_confirmed(fresh, exec_reports)
            if contract_err:
                return self._contract_halt_text(contract_err), False
            confirmed |= newly
            # v0.22.8：熔断判据收口到 _halt_on_uncertain（全文件唯一实现）——
            # 结果不确定（unknown / inferred_success / dispatched_unconfirmed）一律停手：
            # 既不进下一轮实现，也不交给纠错 Agent 重发。
            halt = self._halt_on_uncertain(exec_reports)
            if halt:
                return halt
            all_ok = all(r["ok"] for r in exec_reports)
            failures = self._fmt_results(exec_reports)
            if all_ok and out.get("success"):
                return self._success_text(out, fresh, exec_reports), True
            # v0.22.9（P1-b）：命令全成功但实现器自评未完成 —— 下一轮先把「既成事实」
            # 明确告诉实现器（真正的守门在 _split_confirmed，这里只是省一次白跑）。
            if confirmed:
                failures = self._with_confirmed_note(failures, confirmed)

        # ---- Agent#5 纠错循环 ----
        for cnd in range(1, max_corr + 1):
            corr = await self.agent.correct(
                request, kb_text, failures, kb_text, umo=umo
            )
            if not corr:
                break
            # 修正模板写库（判据与实现见 _apply_corrections）
            fixed = self._apply_corrections(corr, kb)
            if fixed:
                # v0.24.2（F11）：把**完整修正正文**交回实现器 —— 只给 topic 名等于让
                # 实现器自己再猜一遍，纠错等于没生效。
                blocks = "\n\n".join(f"【{t}】\n{body}" for t, body in fixed)
                kb_text = (
                    f"{kb_text}\n\n【纠错专家已修正模板】\n{blocks}\n"
                    f"教训：{corr.get('lessons','')}"
                )
            # 用修正后的模板重试实现
            retry_hint = str(corr.get("retry_hint", ""))
            for rnd in range(1, max_impl + 1):
                out = await self.agent.implement(
                    request, player, kb_text, failures, retry_hint, umo=umo,
                    online_players=online_text,
                )
                if not out:
                    break
                last_out = out
                commands = out.get("commands") or []
                if not commands:
                    failures = f"实现器未给出命令（纠错后第{rnd}轮）"
                    continue
                # v0.22.9（P1-b）：纠错循环同样不许重发已确认生效的命令
                fresh, dups = self._split_confirmed(commands, confirmed)
                if not fresh:
                    return self._confirmed_halt_text(dups), False
                if dups:
                    self.logger.info(
                        "跳过已确认生效的命令 %d 条（避免重复副作用）：%s",
                        len(dups), dups,
                    )
                # v0.24.7（P1-5）：纠错轮同样受单批上限约束（不许用「换个写法重发」绕过）
                batch_deny = budget.check_batch(fresh)
                if batch_deny:
                    self.logger.warning(
                        "[资源边界] 纠错第 %d 轮整批拒绝：%s", cnd, batch_deny
                    )
                    failures = batch_deny
                    continue
                exec_reports = await self._exec_commands(fresh, player, online_players, budget)
                # v0.22.10：纠错循环同样 fail-closed 记账
                newly, contract_err = self._newly_confirmed(fresh, exec_reports)
                if contract_err:
                    return self._contract_halt_text(contract_err), False
                confirmed |= newly
                # 纠错循环同样熔断：绝不让纠错 Agent 把「结果未确认」当普通失败重发
                halt = self._halt_on_uncertain(exec_reports)
                if halt:
                    return halt
                failures = self._fmt_results(exec_reports)
                if all(r["ok"] for r in exec_reports) and out.get("success"):
                    return self._success_text(out, fresh, exec_reports), True
                if confirmed:
                    failures = self._with_confirmed_note(failures, confirmed)

        # ---- 兜底 ----
        detail = ""
        if last_out:
            detail = f" 实现器最后说明：{str(last_out.get('reasoning',''))[:100]}"
        # v0.24.7（P1-5）：把这次任务的资源用量一并说出来 —— 上限到底有没有撞上，
        # 不能只留在日志里（用户看回执才知道该不该把任务拆小）。
        _snap = budget.snapshot()
        if _snap["commands"]:
            detail += (
                f" 本次任务已实际发送 {_snap['commands']} 条 / {_snap['bytes']} 字节"
                f"（上限 {_snap['max_commands']} 条 / {_snap['max_bytes']} 字节）。"
            )
        return f"复杂任务未能完成（已尝试实现{max_impl}轮+纠错{max_corr}轮）。{detail}", False

    # =============== 工具方法 ===============

    async def _online_players(self) -> list[str]:
        """RCON list 获取当前真实在线玩家名列表。失败返回空列表。"""
        try:
            rcon = await self.plugin._get_rcon()
            out = str(await rcon.command("list")).strip()
            # 形如 "There are 2 of a max of 20 players online: a, b" 或 "There are 0 ..."
            m = re.search(r"players online:\s*(.*)$", out)
            if not m:
                return []
            names = m.group(1).strip()
            if not names or names.lower() in ("none", "无", "0"):
                return []
            return [n.strip() for n in names.split(",") if n.strip()]
        except Exception:
            return []

    async def _decide_player(
        self, event: AstrMessageEvent, request: str, explicit_player: str, cls: dict
    ) -> dict:
        """玩家决策守门（v0.9.0）。

        优先级：指令明确声明 > 绑定 id > 终止任务并通知。
        - 用户明确指名（target=named/all 或 LLM 提取的 player 参数）→ 用指令声明（优先级最高）；
        - 未指名但任务需要玩家（给我/发我/送我…）→ 回落到绑定 id；
        - 绑定也没有 → 终止（abort=True），绝不猜测玩家名。
        返回 {"player", "source", "abort", "reason"}。
        """
        requires = bool(cls.get("requires_player"))
        target = str(cls.get("target", "") or "").strip().lower()
        named = str(cls.get("player_name", "") or "").strip()

        # 启发式兜底：请求明显指向「我」但分类器漏判 → 视为 self
        if not (requires and target):
            t = (request or "").lower()
            if any(p in t for p in ("给我", "发我", "送我", "给我发", "发给我", "我要", "我想要")):
                requires, target = True, "self"

        # 不需要玩家 → 不干预（保留 LLM 传入的 player 参数）
        if not requires or target == "none":
            return {"player": (explicit_player or "").strip(), "source": "none",
                    "abort": False, "reason": ""}

        # 1) 指令明确声明（最高优先级：用户指令 > 绑定）
        if target in ("named", "all") and named:
            return {"player": named, "source": "explicit", "abort": False, "reason": ""}
        if explicit_player and explicit_player.strip():
            return {"player": explicit_player.strip(), "source": "explicit",
                    "abort": False, "reason": ""}

        # 2) 绑定 id
        bound = ""
        try:
            if self.plugin._bindings is not None:
                bound = self.plugin._bindings.get(str(self.plugin._sender_id(event)))
        except Exception:
            bound = ""
        if bound:
            return {"player": bound, "source": "bound", "abort": False, "reason": ""}

        # 3) 未指名且未绑定 → 终止任务并通知（不猜测、不执行）
        return {
            "player": "", "source": "missing", "abort": True,
            "reason": (
                "该任务需要指定玩家，但请求中未指名目标玩家，且当前账号未绑定MC玩家ID。"
                f"请先在聊天平台使用 {self.plugin._wake_prefix()}mcs 绑定 <你的MC游戏名> 绑定后再试，"
                "或在请求中直接指明目标玩家。"
            ),
        }

    @staticmethod
    def _apply_player_to_commands(commands: list, player: str) -> list[str]:
        """把玩家目标命令中的目标替换为决策后的玩家名（@选择器除外）。

        适用 give/kick/ban/pardon/op/deop 及 item give|replace entity。
        """
        player = (player or "").strip()
        out = []
        for cmd in commands:
            c = str(cmd).strip()
            if player:
                m = re.match(
                    r"^(give|kick|ban|pardon|op|deop)\s+(\S+)(.*)$", c, re.IGNORECASE
                )
                if m and not m.group(2).startswith("@"):
                    c = f"{m.group(1)} {player}{m.group(3)}"
                else:
                    m2 = re.match(
                        r"^item (give|replace) entity\s+(\S+)(.*)$", c, re.IGNORECASE
                    )
                    if m2 and not m2.group(2).startswith("@"):
                        c = f"item {m2.group(1)} entity {player}{m2.group(3)}"
            out.append(c)
        return out

    async def _resolve_player(
        self, player: str, request: str, player_source: str = ""
    ) -> tuple[str, list[str]]:
        """把聊天昵称/别名解析成服务器真实在线玩家名。

        匹配优先级：精确（忽略大小写）→ 唯一包含匹配（昵称是某在线名的子串）。
        返回 (解析后的玩家名, 在线玩家名列表)。解析不到时返回原值（实现器会结合在线名单修正）。
        """
        online = await self._online_players()
        if not online:
            return (player or "").strip(), online
        low = {n.lower(): n for n in online}

        def sub_match(text: str) -> str | None:
            """文本与在线名互为子串（短昵称⊂在线名，或在线名⊂长文本），唯一匹配才返回。"""
            t = text.lower().strip()
            if not t:
                return None
            cands = [n for n in online if (t in n.lower() or n.lower() in t)]
            if len(cands) == 1:
                return cands[0]
            return None

        # 1) 精确匹配（忽略大小写）
        if player and player.strip():
            p = player.strip().lower()
            if p in low:
                return low[p], online
        # 2) v0.24.4（Issue #9 / P1-4）：绑定账号 (source == "bound") 是已绑定的确定真实玩家ID，
        # 离线时绝不做子串模糊提升（避免 Steve 离线时被子串匹配篡改为在线的 Steve2 误发给他人）！
        if player_source == "bound":
            return (player or "").strip(), online
        # 3) 昵称是某在线名的子串 → 唯一则映射（如 Xiaoming → Xiaoming_233）
        if player and player.strip():
            r = sub_match(player)
            if r:
                return r, online
        # 4) 从 request 里提取：request 文本包含某在线名
        if request:
            r = sub_match(request)
            if r:
                return r, online
        return (player or "").strip(), online

    async def _exec_commands(
        self,
        commands: list[dict],
        player: str,
        online_players: list[str] | None = None,
        budget: "SendBudget | None" = None,
    ) -> list[dict]:
        """执行命令列表（复杂流水线专用；入口 mc_workflow 已限管理员，故此处不重复判定策略）。

        ``budget``（v0.24.7 · P1-5）：单任务发送预算。传了就在**真正下发前**逐条申请额度
        —— 超限的命令本地拒发，并补一份 ``skipped`` 报告（**报告与命令保持一一对应**，
        否则 ``_newly_confirmed`` 的等长校验会把整笔账判为不可信而停手）。
        默认 ``None`` = 不设预算（老调用方 / 单测直调行为不变）。
        """
        rcon = await self.plugin._get_rcon()
        if online_players is None:
            online_players = await self._online_players()
        online_low = {n.lower(): n for n in online_players}
        reports: list[dict] = []
        for idx, c in enumerate(commands):
            cmd = str(c.get("command", "")).strip()
            if cmd.startswith("/"):
                cmd = cmd[1:]  # 防呆：去掉多余的斜杠
            fb = str(c.get("feedback", "")).strip()
            if not cmd:
                reports.append({
                    "command": "(空)", "ok": False, "status": "failed", "output": "命令为空",
                    # v0.24.3（N01）：本地校验就判定「没发出去」→ 重试安全
                    "retry_safe": True,
                })
                continue
            # 目标玩家存在性校验：give/item replace 等针对实体的命令
            target = self._command_target(cmd)
            if target and not target.startswith("@") and online_low:
                if target.lower() not in online_low:
                    reports.append({
                        "command": cmd, "ok": False, "status": "failed",
                        # v0.24.3（N01）：本地校验就判定「命令根本没发出去」→ 重试安全
                        "retry_safe": True,
                        "output": f"目标玩家「{target}」不在线或不存在（当前在线：{', '.join(online_players) or '无'}）。请使用真实游戏名。",
                    })
                    continue
            # v0.23.2（裁决 Q4）：已知服务端 < 1.13 → 该命令族不自动构造
            # v0.23.9（B5 接线）：give 先交生成器重构；重构成功即视为已验证
            _orig = cmd
            cmd, _b5_reason, _b5_ok = self._b5_reroute_give(cmd)
            if cmd is None:
                reports.append({
                    "command": _orig, "ok": False, "status": "skipped",
                    "output": f"{_b5_reason}。可先用 mc_search_item 确认展示名与数据值。",
                })
                continue
            _pf = "" if _b5_ok else self._preflatten_block(cmd)
            if _pf:
                reports.append({
                    "command": cmd, "ok": False, "status": "skipped",
                    "output": (
                        f"{_pf}。本插件**暂不支持该版本的自动命令生成**："
                        "请手动执行适配该版本的命令，或把服务端升级到 1.13 及以上。"
                    ),
                })
                continue
            # v0.24.6（P1）：命令体按**字节**压进 RCON 单包预算。
            # 流水线的命令是 Agent 现编的，没法回头问用户 → 截断后照发（发得出去、
            # 且必然报错，比服务端静默拔线留下「结果未知」更好排查），并把说明写进日志。
            cmd, _byte_note = fit_command_to_budget(
                cmd, RCON_SAFE_BYTES, mode="truncate", log=self.logger
            )
            if _byte_note:
                self.logger.warning("[字节闸门] %s", _byte_note)
            # v0.24.7（GPT 第二轮复核 P1-5）：单任务累计条数 / 字节预算。
            # 位置选在**真正下发之前**、单条字节闸门之后：只记「实际会发出去的东西」，
            # 本地就被拦下的命令（目标不在线 / B5 拒绝 / 预扁平化拦）不占额度。
            if budget is not None:
                deny = budget.take(cmd)
                if deny:
                    reports.append({
                        "command": cmd, "ok": False, "status": "skipped",
                        # 一个字节都没发出去 → 重试安全（与其它本地校验口径一致）
                        "retry_safe": True,
                        "output": deny,
                    })
                    continue
            try:
                out = await rcon.command(cmd)
                out_s = str(out).strip()
                # v0.22.6：判定收口到 core/command_result.py（全仓唯一实现）。
                # 三个维度分别取事实：结果 / 有没有收到响应 / 边界是否可靠。
                # 旧实现此处用 `if not out_s and self._is_non_idempotent(cmd)`
                # 只兜住「空响应」一种情况，非空但报错的输出仍被判成成功。
                res = classify_command_output(
                    cmd, out_s,
                    boundary_confirmed=getattr(rcon, "last_boundary_confirmed", None),
                    response_received=bool(getattr(rcon, "last_response_received", False)),
                )
                # v0.22.6 / v0.24.4（Issue #9 / P1-2）：熔断与未知结果判定。
                # fail-closed 原则：只有明确处于幂等 / 静默白名单内的命令，重发才无额外副作用。
                # 其余所有命令（give、tp、模组命令、未知自定义命令等）只要结果未知，
                # 一律视为可能有副作用：单列 unknown 并立刻停止后续命令，绝不标 retry_safe。
                if res.status == "unknown":
                    # 仅空回包能走下方的幂等兜底。混合或残缺的非空回包不提供重试证据。
                    if out_s or not (is_idempotent_command(cmd) or is_silent_command(cmd)):
                        self._unknown_and_skip(reports, commands, idx, cmd, res.reason)
                        break
                ok = res.status == "success"
                status = res.status
                # v0.24.3（N01）/ v0.24.4（Issue #9）：结构化重试许可，只认证据不认状态字面：
                #   · 分类器给出的「确定没生效」（命令不存在 / 解析阶段被拒 / 动手前被拒）；
                #   · 明确幂等/静默命令拿到空响应（重发无副作用）—— 非明确幂等的命令已在上面熔断 break。
                retry_safe = bool(getattr(res, "confirmed_not_run", False))
                if status == "unknown":
                    # 走到这里的仅限明确幂等/静默命令（如 time/weather/gamerule 等），
                    # 按普通失败口径上报，允许安全重试。
                    status = "failed"
                    retry_safe = True
                reports.append({
                    "command": cmd, "ok": ok, "unknown": False,
                    "status": status,
                    "retry_safe": retry_safe,
                    "output": (out_s or res.reason)[:300],
                })
                if ok and fb and player:
                    # 命令**确认成功**且给了反馈文案 → 游戏内署名提示。
                    # 未确认成功一律不发：报喜不报忧的提示本身就是假回执。
                    await self.plugin._send_feedback(rcon, fb)
            except RconTimeoutError as e:
                # v0.22.2：结果未知单列（ok=False 但标注 unknown，别当成"失败可重试"）
                # v0.22.3：三态化（status="unknown"）+ **立刻停止后续命令**。
                # 命令可能已经在服务器上生效了，剩下的命令一条都不许再发，
                # 更不许上层把它当普通失败去重试 —— give / summon / effect / item
                # 这类非幂等命令重发就是重复副作用。
                self._unknown_and_skip(reports, commands, idx, cmd,
                                       f"结果未知（未收到响应）: {e}")
                break
            except RconError as e:
                # v0.24.2（GPT 全面复核 F01）：RconError 混着两种**相反**语义，必须按阶段分。
                # 判据不靠异常文本猜，用 core/rcon.py 构造时标注的阶段（与单工具 _exec_checked 同源）。
                # 注意 command_may_have_run 是 **property**（不是方法）——回归用例当场咬过这一口。
                if not e.command_may_have_run:
                    # 建连 / 认证阶段失败 = 命令根本没发出去 → 判 failed 安全，后续照旧
                    reports.append({
                        "command": cmd, "ok": False, "status": "failed",
                        # v0.24.3（N01）：**结构化证据** —— 一个字节都没发出去，重试安全
                        "retry_safe": True,
                        "output": f"未建立连接 / 未发送，命令未执行：{e}",
                    })
                    continue
                self._unknown_and_skip(reports, commands, idx, cmd,
                                       f"RCON 通信异常（阶段：{getattr(e, 'phase', 'unknown')}），"
                                       f"命令可能已执行，结果未知（不会自动重发）：{e}")
                break
            except Exception as e:
                # v0.24.2（F01）：这里原来判 failed ✗ —— 而 failed 在 _halt_on_uncertain 里
                # 是「确定没生效、重发安全」的那一档，等于把通信中断/内部异常变成了自动重发。
                # 本地异常同样**无法证明命令没发出去**，一律按结果未知熔断（保守方向）。
                # 注意与 main.py:_exec_checked 的口径一致：判不了就 unknown，绝不 failed。
                self._unknown_and_skip(reports, commands, idx, cmd,
                                       f"执行时出现内部异常，无法确认命令是否已送达"
                                       f"（不会自动重发）：{e}")
                break
        return reports

    def _apply_corrections(self, corr: dict, kb) -> list:
        """把纠错 Agent 的 corrections 写进知识库，返回**真正落盘**的 ``[(topic, 正文)]``。

        v0.24.2（GPT 全面复核 F11）：提示词给的 schema 是 ``new_content``，消费方原来读
        ``content`` —— 两边对不上，于是**修正正文永远为空**、整段被静默跳过：任务照样报
        成功，错误模板下次继续进流水线，纠错 Agent 每轮都在白跑。
        现在两个键都认（迁移期兼容），并且「有 topic 没正文」必须留痕 —— 静默跳过正是
        这个洞最坏的地方。没落盘的纠正同样不算「已修正」（重启后错误条目会原样复活）。
        """
        fixed: list = []
        for c in (corr or {}).get("corrections") or []:
            topic = str(c.get("topic", "")).strip()
            content = str(c.get("new_content") or c.get("content") or "").strip()
            if topic and not content:
                self.logger.warning(
                    "纠错返回的修正正文为空（topic=%s）：拒绝当成已修正，keys=%s",
                    topic, sorted(c),
                )
                continue
            if not (topic and content and kb is not None):
                continue
            try:
                kb.save_entry(topic, content, source="agent_corrector")
                if getattr(kb, "last_save_ok", True):
                    fixed.append((topic, content))
                else:
                    self.logger.warning(
                        "纠错写库未落盘 %s: %s", topic,
                        getattr(kb, "last_save_error", ""),
                    )
            except Exception as e:                                    # noqa: BLE001
                self.logger.warning("纠错写库失败 %s: %s", topic, e)
        return fixed

    @staticmethod
    def _unknown_and_skip(reports: list, commands: list, idx: int, cmd: str, reason: str) -> None:
        """结果未知的统一收尾：本条记 ``unknown``，**其余命令一律记为未发送**。

        v0.24.2（GPT 全面复核 F01）：超时 / 通信异常 / 内部异常三条路共用它，
        口径只有一句 —— 「是否生效不确定，就不许继续发、也不许自动重试」。
        此前超时走这条、其余异常却判 ``failed``（= 确定没生效 → 可重发），自相矛盾。
        """
        reports.append({
            "command": cmd, "ok": False, "unknown": True, "status": "unknown",
            "output": reason[:300],
        })
        for rest in commands[idx + 1:]:
            rc = str(rest.get("command", "")).strip().lstrip("/")
            reports.append({
                "command": rc or "(空)", "ok": False, "status": "skipped",
                "output": "因前一条命令结果未知，为避免重复副作用，本条未发送。",
            })

    @staticmethod
    def _command_target(cmd: str) -> str:
        """从命令里提取目标玩家名（无则返回空）。支持 give / item replace entity / kill / kick 等。"""
        c = cmd.strip()
        m = re.match(r"^(\S+)\s+(\S+)", c)
        if not m:
            return ""
        first, second = m.group(1), m.group(2)
        if first == "give":
            return second
        if first == "item" and second == "replace":
            m2 = re.match(r"^item replace entity\s+(\S+)", c)
            return m2.group(1) if m2 else ""
        if first == "item":
            m2 = re.match(r"^item give entity\s+(\S+)", c)
            return m2.group(1) if m2 else ""
        return ""

    @staticmethod
    def _status_of(report: dict) -> str:
        """取一条执行报告的判定状态 —— **缺字段 / 未知值一律 ``unknown``**（v0.22.9）。

        旧实现缺 ``status`` 时按 ``ok`` 回推（``ok=True`` → ``success``）：
        只要有一条报告漏填状态、又恰好带 ``ok=True``，它就能绕过
        ``_halt_on_uncertain`` 的熔断 —— 那是「默认成功」，正是 v0.22.5
        假成功事故的同一种坏默认值。

        现在只认 ``core/command_result.py::KNOWN_STATUSES`` 里的状态；
        其余（缺字段 / 拼写错误 / 将来新增状态忘了登记）一律 ``unknown``
        → 交给熔断判据：宁可停手问人，也不默认成功。
        """
        status = report.get("status")
        return status if status in KNOWN_STATUSES else "unknown"

    @staticmethod
    def _norm_cmd(cmd: Any) -> str:
        """命令规范化（**只用于「是不是同一条命令」的比对**，不改发出去的内容）。

        折叠空白、去掉前导斜杠。**保留大小写**：宁可把「大小写不同的两条」
        当成不同命令放行，也不要把语义不同的命令误判成同一条而白停一次手。
        """
        return " ".join(str(cmd or "").strip().lstrip("/").split())

    def _split_confirmed(
        self, commands: list[dict], confirmed: set[str]
    ) -> tuple[list[dict], list[str]]:
        """把本轮命令拆成「还没发过的」与「已经确认生效过的」（v0.22.9 / P1-b）。

        同一任务里重复下发一条**已确认成功**的命令没有任何好处：
          · 非幂等（give / summon / 模组命令）→ 重复副作用；
          · 幂等（time set day / weather clear…）→ 状态早已一致，重发等于白做。
        所以一律不重发。返回 ``(可执行的命令, 被拦下的命令原文)``。
        """
        fresh: list[dict] = []
        dups: list[str] = []
        for c in commands:
            cmd_raw = c.get("command", "")
            key = self._norm_cmd(cmd_raw)
            if key and key in confirmed:
                dups.append(str(cmd_raw).strip())
                continue
            # v0.24.4（Issue #9 / P1-3）：若命令经 B5 预重构后的规范命令已在 confirmed 中，同样判定重复
            rerouted_cmd, _, _ = self._b5_reroute_give(cmd_raw)
            r_key = self._norm_cmd(rerouted_cmd)
            if r_key and r_key in confirmed:
                dups.append(str(cmd_raw).strip())
                continue
            fresh.append(c)
        return fresh, dups

    @staticmethod
    def _newly_confirmed(
        commands: list[dict], exec_reports: list[dict]
    ) -> tuple[set[str], str | None]:
        """本轮新**确认成功**的命令 —— 记账进 ``confirmed``（v0.22.10）。

        返回 ``(已确认命令集合, 结构异常说明)``：第二个元素非空表示**这笔账不可信**，
        调用方必须停手问人，不许拿半截账继续跑。

        两条口径在本版收口：

        * **判据同源**：只认 ``_status_of(r) == "success"``。
          旧实现按 ``r.get("ok")`` 记账 —— 那是**第二套成功口径**：报告只要漏填
          ``status`` 又带 ``ok=True``（v0.22.9 刚在熔断判据里堵掉的那种坏形状），
          就会被记成「已生效」→ 下一轮同一条命令被当成重复而**跳过** →
          用户要的东西少执行一次。记账和熔断必须用同一双眼睛看。
        * **显式等长校验**：``commands`` 与 ``exec_reports`` 必须一一对应。
          旧实现靠 ``zip()`` 隐式配对，长度不一致时它**静默截断** ——
          多出来的命令既没记账、也没人发现。结构对不上就 fail-closed。
        """
        if len(commands) != len(exec_reports):
            return set(), (
                f"命令与执行报告数量不一致：{len(commands)} 条命令 / "
                f"{len(exec_reports)} 份报告"
            )
        got: set[str] = set()
        for c, r in zip(commands, exec_reports):
            if MCWorkflow._status_of(r) == "success":
                # v0.24.4（Issue #9 / P1-3）：原始命令与实际下发执行的重写命令均记入账本，
                # 确保次轮无论输出简写还是规范名，均能准确去重。
                for candidate in (c.get("command", ""), r.get("command", "")):
                    key = MCWorkflow._norm_cmd(candidate)
                    if key:
                        got.add(key)
        return got, None

    @staticmethod
    def _with_confirmed_note(failures: str, confirmed: set[str]) -> str:
        """给实现器的「既成事实」提示：这些命令已生效，不要再生成一遍。"""
        note = (
            "【已确认生效的命令（本任务内禁止重复生成）】\n"
            + "\n".join(f"- {c}" for c in sorted(confirmed))
            + "\n以上命令已经在服务器上生效过，重复下发就是重复副作用（例如再发一份物品）。"
            "本轮只生成**还没做过**的部分；若确实没有可补充的，请如实说明任务已完成。"
        )
        return f"{failures}\n\n{note}" if failures else note

    @staticmethod
    def _confirmed_halt_text(dups: list[str]) -> str:
        """整批命令都已确认生效 → 停手问人（v0.22.9 / P1-b）。

        触发场景：上一轮命令**全部成功**，但实现器自评「没做完」，
        于是重新生成同一批命令。此时重发就是重复副作用 ——
        既不许自动重试，也不该悄悄跳过：必须让用户看见并裁决。
        """
        return (
            "工作流已暂停：本轮实现器重新生成的命令**都已经确认生效过**"
            f"（共 {len(dups)} 条），为避免重复副作用，插件一条都没有重发。\n"
            + "\n".join(f"[已生效·未重发] {c}" for c in dups)
            + "\n请先在游戏内确认实际结果：已完成就不必再管；"
            "确实还差什么，请换一种说法重新发起（或直接说明还差哪一步）。"
        )

    @staticmethod
    def _contract_halt_text(err: str) -> str:
        """命令与执行报告对不上 → 停手问人（v0.22.10 / 核验取舍 6）。

        这是**插件内部结构异常**，不是服务器的问题：哪几条真正发出去过无从判断。
        继续跑只会有两种坏结果 —— 少发一条（用户要的东西没做）或重发一条
        （重复副作用），所以既不自动重试、也不静默跳过，把事实摊开给用户看。
        对外措辞（v0.22.11 / 核验取舍 3 软化）：不写「插件缺陷」这类开发者口吻，
        改用「内部执行状态异常」，但**安全信息一字不减** ——
        仍要说明「本次没有继续发送命令，也不会自动重试」与「重复执行 / 漏发」两种风险。
        """
        return (
            "工作流已暂停：内部执行状态异常，无法安全确认命令对应关系。\n"
            f"（{err}）\n"
            "为避免重复执行或漏发，本次没有继续发送命令，也不会自动重试。\n"
            "请先在游戏内确认实际结果，再决定是否重新发起；若持续出现，请反馈此提示。"
        )

    def _halt_on_uncertain(self, exec_reports: list[dict]) -> tuple[str, bool] | None:
        """本轮出现「结果不确定 / 无法证明没生效」的命令 → 返回 ``(暂停回执, False)``。

        v0.22.8（核验 P1）：**判据只有这一处** —— 实现器循环与纠错循环共用它。
        此前两处各写一段「结果未知就熔断」，而 ``inferred_success`` 两边都没管到：
        它 ``ok=False``，于是 ``all_ok`` 为假 → 工作流判定本轮没做完 → 实现器重新生成
        命令再发一次。对未被 ``NON_IDEMPOTENT_COMMANDS`` 覆盖的模组命令，这就是重复副作用。

        现在的口径只有一句话：**「是否生效」不确定，就不许自动重试。**

        v0.24.3（GPT v0.24.2 复核 N01）：**重试许可改看结构化证据，不再看 ``status`` 字面。**
        ``failed`` / ``syntax_error`` 曾经被当成「确定没生效、重发安全」的同义词，可这两个
        字面里还混着「文本分类猜出来的失败」—— 自定义物品名叫 ``Unknown command…`` 的
        **成功回执**就落在这里，工作流照常进下一轮重发（离线实证：同一条命令发了两次）。
        现在只有三类**证据**能放行（见 ``_retry_safe_report``）：``retry_safe=True``
        （建连失败 / 解析拒绝 / 命令不存在 / 动手前被拒）、本地校验未发送、
        命令已成功。缺字段一律当「不确定」—— fail-closed，与 ``_status_of`` 同源。

        注意 ``CommandResult.accepted`` 与这里**无关**：``accepted`` 管的是
        「同批次后续命令要不要继续发」，它不构成任何自动重试的依据。
        """
        uncertain = [r for r in exec_reports if not self._retry_safe_report(r)]
        if not uncertain:
            return None
        kinds = {self._status_of(r) for r in uncertain}
        if "unknown" in kinds:
            lead = "工作流已暂停：有命令执行结果未知（可能已生效、也可能没有）。"
        elif kinds & {"inferred_success", "dispatched_unconfirmed"}:
            lead = ("工作流已暂停：有命令已下发，但服务器没有返回可识别的成功反馈"
                    "（结果未确认）。")
        else:
            lead = ("工作流已暂停：有命令被判失败，但**没有证据**能证明它没有生效"
                    "（文本分类出的失败 ≠ 确定没执行）。")
        return (
            lead
            + "为避免重复副作用，本次不会自动重试、也不交给纠错 Agent 重发；"
            + "请先用 状态 / 在线列表 等查询命令确认后再手动发起。\n"
            + self._fmt_results(exec_reports),
            False,
        )

    @staticmethod
    def _retry_safe_report(r: dict) -> bool:
        """这条执行报告是否提供**自动重试安全**的结构化证据（v0.24.3 · N01）。

        判据只有三条，都不依赖 ``status`` 与 ``ok`` 的自由组合：

        * ``success`` —— 已经成功，没有要重试的东西；
        * ``skipped`` —— 因前一条熔断 / 改道而**根本没发送**，本就没有副作用；
        * ``retry_safe=True`` —— 由**证据**给出的重试许可（见 ``_exec_commands`` 的
          各条写入点：建连失败 / 解析拒绝 / 命令不存在 / 本地校验未发送 / 幂等命令空响应）。

        其余（含缺字段、未知状态、以及一切「文本分类说是失败」）一律 False。
        这条 fail-closed 与 ``_status_of`` 的「缺字段 → unknown」同源：
        **宁可停手问人，也不默认成功、更不默认「没生效」。**
        """
        status = MCWorkflow._status_of(r)
        if status == "success":
            return True
        if status == "skipped":
            return True
        return bool(r.get("retry_safe"))


    @staticmethod
    def _fmt_results(reports: list[dict]) -> str:
        """回执渲染（v0.22.10：展示标签统一走 ``command_result.STATUS_LABEL``）。

        此前这里自带一份 ``_tag``（``OK`` / ``FAIL`` / ``未知``…），与
        ``STATUS_LABEL``（``成功`` / ``失败`` / ``结果未知``…）是**两套措辞**：
        同一份判定在回执里和别处显示成不同字样，用户对不上号。
        现在全仓只留一份标签表 —— 改措辞就改 ``STATUS_LABEL``，
        工作流回执、单命令明细、日志一起变。

        兜底也写成「结果未知」：``_status_of`` 已保证状态合法，这里的兜底
        只是防御，绝不允许退回能被读成成功的措辞。
        """
        lines = []
        for r in reports:
            # v0.22.9：状态回推收口到 _status_of（与熔断判据同源，不再各写一份回推）
            status = MCWorkflow._status_of(r)
            # v0.22.10：标签单一真相（STATUS_LABEL）
            label = STATUS_LABEL.get(status, STATUS_LABEL["unknown"])
            # v0.22.8：output 缺失不该让整条回执崩掉（回执是熔断时的唯一出口）
            lines.append(
                f"[{label}] {r.get('command', '(空)')}"
                f" → {r.get('output', '')}"
            )
        return "\n".join(lines)

    @staticmethod
    def _fmt_entries(entries: list[dict], title: str) -> str:
        if not entries:
            return f"{title}：（无）"
        lines = [f"{title}（{len(entries)}条）："]
        for e in entries:
            kind = e.get("kind", "?")
            mod = e.get("mod", "?")
            topic = e.get("topic", "")
            content = str(e.get("content", ""))[:1200]
            lines.append(f"--- [{kind}/{mod}] {topic}\n{content}")
        return "\n".join(lines)

    @staticmethod
    def _success_text(
        out: dict, commands: list[dict], exec_reports: list[dict]
    ) -> str:
        n_ok = sum(1 for r in exec_reports if r["ok"])
        n_unconf = sum(
            1 for r in exec_reports if r.get("status") == "dispatched_unconfirmed"
        )
        # v0.22.7：没拿到成功证据的那一档也要报出来 —— 它既不算生效、
        # 也不算失败，含糊带过就等于把「未确认」伪装成「已生效」。
        n_inferred = sum(
            1 for r in exec_reports if r.get("status") == "inferred_success"
        )
        summary = str(out.get("reasoning", "")).strip()[:80]
        head = f"任务执行成功（{n_ok}/{len(commands)} 条命令生效）"
        if n_unconf:
            # 消息发出去了但边界不可靠 —— 不许含糊带过，必须让用户看得见
            head += (
                f"；另有 {n_unconf} 条已发送但响应边界未确认"
                "（不保证响应完整，如需绝对可靠请把 rcon_end_mode 设回 sentinel）"
            )
        if n_inferred:
            head += (
                f"；另有 {n_inferred} 条已下发但未确认（服务器未返回可识别的成功反馈，"
                "请以游戏内实际结果为准）"
            )
        return f"{head}。{summary}"
