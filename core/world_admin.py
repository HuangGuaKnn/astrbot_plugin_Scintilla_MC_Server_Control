"""世界页的固定命令、回读与只读采样。"""
from __future__ import annotations

import asyncio
import io
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from . import player_admin, server_card
from .command_result import daytime_clock, parse_daytime_sample
from .log_watcher import run_blocking

TIME_QUERY = "time query daytime"
DAY_QUERY = "time query day"
SEED_QUERY = "seed"
_TIME_RANGES = {"day": (0, 12000), "noon": (6000, 12000),
                "night": (12000, 18000), "midnight": (18000, 24000)}
_WEATHER = {
    "clear": r"(?:set the weather to clear|changing to clear weather|changed the weather to clear)",
    "rain": r"(?:set the weather to rain|changing to rainy weather|changed the weather to rain)",
    "thunder": r"(?:set the weather to (?:thunder|rain & thunder)|changing to rain and thunder|changed the weather to thunder)",
}
_DIFFICULTIES = ("peaceful", "easy", "normal", "hard")
_MODES = ("survival", "creative", "adventure", "spectator")
_ACTIONS = {
    "time": ("time set", _TIME_RANGES),
    "weather": ("weather", _WEATHER),
    "difficulty": ("difficulty", _DIFFICULTIES),
    "default_mode": ("defaultgamemode", _MODES),
    "freeze": (None, ("on", "off")),  # 走版本化的游戏规则路径
}
CONFIRM_ACTIONS = frozenset(("difficulty", "default_mode", "freeze", "gamerule"))
_GAME_RULE_READ_TIMEOUT = 10.0
_DEFAULT_MODE_WARNING = "启用强制游戏模式（force-gamemode=true）时，也会立即切换在线玩家的游戏模式。"
_RECENT = ("weather", "difficulty", "default_mode")
_WORLD_DAY = re.compile(r"(?:(?:the\s+)?time\s+is\s+)?([0-9]{1,10})", re.I)
_DAYLIGHT_CACHE_SECONDS = 30.0
_SEED = re.compile(r"Seed:\s*(?:\[(-?[0-9]{1,19})\]|(-?[0-9]{1,19}))", re.I)

_INT_MAX = 2**31 - 1
_NAMESPACED_RULES = (1, 21, 11)


@dataclass(frozen=True)
class _GameRule:
    label: str
    namespaced: str | None
    minimum: tuple[int, ...] = (1, 7)
    integer: bool = False
    min_value: int = 0
    modern_max: int = _INT_MAX


_DAYLIGHT_RULE = _GameRule("昼夜循环", "advance_time")


@dataclass
class _WorldClockCache:
    target: tuple
    previous: tuple[int | None, int | None] | None = None
    daylight: dict | None = None
    expires_at: float = 0.0


_COMMON_GAME_RULES = {
    "keepInventory": _GameRule("死亡保留物品", "keep_inventory"),
    "mobGriefing": _GameRule("生物破坏地形", "mob_griefing"),
    "doMobSpawning": _GameRule("生物自然生成", "spawn_mobs"),
    "doWeatherCycle": _GameRule("天气自然变化", "advance_weather", (1, 11)),
    "randomTickSpeed": _GameRule("随机刻速度", "random_tick_speed", (1, 8), integer=True),
    "playersSleepingPercentage": _GameRule("跳过夜晚所需睡眠比例", "players_sleeping_percentage", (1, 17), integer=True),
    "naturalRegeneration": _GameRule("生命值自然恢复", "natural_health_regeneration"),
    "doMobLoot": _GameRule("生物战利品掉落", "mob_drops"),
    "doTileDrops": _GameRule("方块掉落", "block_drops"),
    "doFireTick": _GameRule("火焰蔓延", None),
    "doImmediateRespawn": _GameRule("死亡后立即重生", "immediate_respawn", (1, 15)),
    "showDeathMessages": _GameRule("显示死亡消息", "show_death_messages", (1, 8)),
}
_ADVANCED_GAME_RULES = {
    "doEntityDrops": _GameRule("非生物实体掉落", "entity_drops", (1, 8)),
    "announceAdvancements": _GameRule("广播进度", "show_advancement_messages", (1, 12)),
    "commandBlockOutput": _GameRule("命令方块输出", "command_block_output"),
    "sendCommandFeedback": _GameRule("发送命令反馈", "send_command_feedback", (1, 8)),
    "doInsomnia": _GameRule("生成幻翼", "spawn_phantoms", (1, 15)),
    "doPatrolSpawning": _GameRule("生成灾厄巡逻队", "spawn_patrols", (1, 15, 2)),
    "doTraderSpawning": _GameRule("生成流浪商人", "spawn_wandering_traders", (1, 15, 2)),
    "doWardenSpawning": _GameRule("生成监守者", "spawn_wardens", (1, 19)),
    "maxEntityCramming": _GameRule("实体挤压上限", "max_entity_cramming", (1, 11), integer=True),
    "spawnRadius": _GameRule("重生半径", "respawn_radius", (1, 9), integer=True),
    "maxCommandChainLength": _GameRule("命令链长度上限", "max_command_sequence_length", (1, 12), integer=True),
    "freezeDamage": _GameRule("冰冻伤害", "freeze_damage", (1, 17)),
    "snowAccumulationHeight": _GameRule("积雪层数上限", "max_snow_accumulation_height", (1, 19, 3),
                                        integer=True, modern_max=8),
    "doVinesSpread": _GameRule("藤蔓蔓延", "spread_vines", (1, 19, 4)),
    "tntExplodes": _GameRule("允许 TNT 爆炸", "tnt_explodes", (1, 21, 5)),
    "locatorBar": _GameRule("玩家定位栏", "locator_bar", (1, 21, 6)),
    "pvp": _GameRule("玩家间伤害", "pvp", (1, 21, 9)),
    "commandBlocksEnabled": _GameRule("启用命令方块", "command_blocks_work", (1, 21, 9)),
    "spawnerBlocksEnabled": _GameRule("启用刷怪笼", "spawner_blocks_work", (1, 21, 9)),
    "fireSpreadRadiusAroundPlayer": _GameRule("玩家周围火焰蔓延半径", "fire_spread_radius_around_player",
                                              _NAMESPACED_RULES, integer=True, min_value=-1),
}
_GAME_RULE_GROUPS = {"common": _COMMON_GAME_RULES, "advanced": _ADVANCED_GAME_RULES}
_GAME_RULES = _COMMON_GAME_RULES | _ADVANCED_GAME_RULES


def _fixed_command(action, value) -> str | None:
    """校验快捷操作。游戏规则的命令需要等到规则名确定后再生成。"""
    if not isinstance(action, str) or action not in _ACTIONS:
        raise ValueError("不支持的世界操作")
    prefix, choices = _ACTIONS[action]
    if not isinstance(value, str) or value not in choices:
        raise ValueError("世界操作参数必须是受支持的枚举值")
    if prefix is None:
        return None
    return f"{prefix} {value}"


def _unsupported_reason(caps, action: str, value: str) -> str:
    if action == "time" and caps.mc and not caps.at_least((1, 8)):
        return "该世代无法回读游戏时间"
    if action == "time" and value in ("noon", "midnight") and caps.mc and not caps.at_least((1, 13)):
        return "该世代不支持正午或午夜预设"
    if action == "default_mode" and value == "spectator" and caps.mc and not caps.at_least((1, 8)):
        return "该世代不支持旁观模式"
    return ""


def _lock(plugin):
    if not hasattr(plugin, "_world_admin_lock"):
        plugin._world_admin_lock = asyncio.Lock()
    return plugin._world_admin_lock


async def _send(plugin, command, rcon=None, *, sample=False, target_is_current=None):
    return await player_admin._send(
        plugin, command, rcon, source="web_world_admin", sample=sample, target_is_current=target_is_current,
    )


def _status(state, note="", raw="", *, value=None) -> dict:
    return {**player_admin._status(state, note, raw), "value": value}


def _reply_status(command, reply, value=None) -> dict:
    if reply.blocked:
        return {**_status(server_card.STATE_UNSUPPORTED, reply.blocked, reply.raw), "state_label": "插件限制"}
    complete = reply.verdict is not None and reply.verdict.boundary_confirmed is not False
    parsed = value is not None and (complete or reply.sampled)
    state, note = server_card.judge_reply(command, reply.raw, parsed=parsed, error=reply.error)
    if not complete and reply.verdict is not None:
        note = "服务端响应边界未确认"
    result = _status(state, note, reply.raw, value=value if parsed else None)
    if reply.sampled:
        result["boundary_confirmed"] = False
    return result


def _rule_name_pattern(name: str) -> str:
    if name.startswith("minecraft:"):
        return rf"(?:minecraft:)?{re.escape(name.removeprefix('minecraft:'))}"
    return re.escape(name)


def _parse_rule_value(name: str, rule: _GameRule, text: str):
    ident = _rule_name_pattern(name)
    literal = r"(-?[0-9]{1,10})" if rule.integer else r"(true|false)"
    match = re.fullmatch(rf"(?:Game ?rule {ident} is currently set to:\s*|{ident}\s*=\s*){literal}", text, re.I)
    if match is None:
        return None
    if not rule.integer:
        return match[1].lower() == "true"
    number = int(match[1])
    return number if -_INT_MAX - 1 <= number <= _INT_MAX else None


async def _read(plugin, command, rcon=None, *, rule: _GameRule | None = None, sample=False) -> tuple[dict, object]:
    reply = await _send(plugin, command, rcon, sample=sample)
    text = server_card.strip_color_codes(reply.raw).strip()
    if rule is not None:
        value = _parse_rule_value(command.removeprefix("gamerule "), rule, text)
    elif command == TIME_QUERY:
        day, value = parse_daytime_sample(text, mc=plugin._resolve_version_info().mc)
        data = _reply_status(command, reply, value)
        if day is not None and data["state"] == server_card.STATE_OK:
            data["day"] = day
        return data, reply.rcon
    elif command == DAY_QUERY:
        match = _WORLD_DAY.fullmatch(text)
        number = int(match[1]) if match else None
        value = number if number is not None and number <= _INT_MAX else None
    else:
        match = _SEED.fullmatch(text)
        value = (match[1] or match[2]) if match else None
    return _reply_status(command, reply, value), reply.rcon


def _versioned_rule_name(key: str, rule: _GameRule, caps) -> str:
    if rule.namespaced and (caps.at_least(_NAMESPACED_RULES) or rule.minimum >= _NAMESPACED_RULES):
        return f"minecraft:{rule.namespaced}"
    return key


def _rule_unavailable(rule: _GameRule, caps) -> str:
    if caps.mc and not caps.at_least(rule.minimum):
        version = ".".join(map(str, rule.minimum))
        return f"Java {version} 起支持"
    if rule.namespaced is None and caps.at_least(_NAMESPACED_RULES):
        return "此版本已改用「更多规则」中的火焰蔓延半径"
    return ""


def _rule_max(rule: _GameRule, name: str) -> int:
    return rule.modern_max if name.startswith("minecraft:") else _INT_MAX


def is_legacy_world_template(command: str, caps) -> bool:
    """仅核准世界页在旧版上生成的固定格式，不接受自由命令或未知规则。"""
    if not caps.at_least((1, 7, 10)) or caps.at_least((1, 13)):
        return False
    parts = command.split(" ")
    if len(parts) == 2:
        for action in ("difficulty", "default_mode"):
            prefix, choices = _ACTIONS[action]
            if parts[0] == prefix and parts[1] in choices:
                return not _unsupported_reason(caps, action, parts[1])
    if parts[0] != "gamerule" or len(parts) not in (2, 3):
        return False
    key = parts[1]
    rule = _DAYLIGHT_RULE if key == "doDaylightCycle" else _GAME_RULES.get(key)
    if rule is None or _rule_unavailable(rule, caps):
        return False
    if len(parts) == 3:
        try:
            _validate_rule_value(rule, parts[2])
        except ValueError:
            return False
    return True


async def _read_game_rule(plugin, key: str, rule: _GameRule, caps, rcon=None, *, sample=False) -> tuple[dict, object]:
    name = _versioned_rule_name(key, rule, caps)
    reason = _rule_unavailable(rule, caps)
    if reason:
        return {**_status(server_card.STATE_UNSUPPORTED, reason), "name": name}, rcon
    data, link = await _read(plugin, f"gamerule {name}", rcon, rule=rule, sample=sample)
    if not caps.mc and rule.namespaced and name == key and data["state"] == server_card.STATE_UNSUPPORTED:
        name = f"minecraft:{rule.namespaced}"
        data, link = await _read(plugin, f"gamerule {name}", link or rcon, rule=rule, sample=sample)
    return {**data, "name": name}, link or rcon


async def _sample_game_rule(plugin, key, rule, caps):
    async with _lock(plugin):
        return await _read_game_rule(plugin, key, rule, caps, sample=True)


async def game_rules(plugin, *, admin: bool, group: str = "common") -> dict:
    caps = plugin._resolve_version_info()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _GAME_RULE_READ_TIMEOUT
    timed_out = False
    rules = []
    for key, rule in _GAME_RULE_GROUPS[group].items():
        remain = deadline - loop.time()
        if remain <= 0:
            timed_out = True
        if not timed_out:
            try:
                data, _ = await asyncio.wait_for(
                    _sample_game_rule(plugin, key, rule, caps), timeout=remain,
                )
            except asyncio.TimeoutError:
                timed_out = True
        if timed_out:
            reason = _rule_unavailable(rule, caps)
            data = _status(server_card.STATE_UNSUPPORTED, reason) if reason else _status(
                server_card.STATE_UNREACHABLE, "本组查询超时，未读取当前值。可按组刷新重试",
            )
            data["name"] = _versioned_rule_name(key, rule, caps)
        controls = {"min": rule.min_value, "max": _rule_max(rule, data["name"])} if rule.integer else {}
        rules.append({"key": key, "label": rule.label, "integer": rule.integer, **controls, **data})
    return {"ok": True, "authorized": admin, "rules": rules}


def _validate_rule_value(rule: _GameRule, value) -> bool | int:
    if rule.integer:
        if isinstance(value, str) and re.fullmatch(r"0|-?[1-9][0-9]{0,9}", value):
            number = int(value)
            if rule.min_value <= number <= _INT_MAX:
                return number
        raise ValueError(f"游戏规则需要 {rule.min_value} 到 {_INT_MAX} 的整数")
    if isinstance(value, str) and value in ("true", "false"):
        return value == "true"
    raise ValueError("游戏规则需要 true 或 false")


def _rule_ack(name: str, value: str, raw: str) -> bool:
    ident = _rule_name_pattern(name)
    text = server_card.strip_color_codes(raw).strip()
    pattern = rf"(?:Game ?rule {ident} is now set to:\s*{value}|Game ?rule {ident} has been updated to {value}|Game rule has been updated)"
    return re.fullmatch(pattern, text, re.I) is not None


def _is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _world_files(server_dir: str) -> tuple[int, float | None]:
    roots = []
    for path in Path(server_dir).glob("world*"):
        st = path.lstat()
        if stat.S_ISDIR(st.st_mode) and not _is_link(st):
            roots.append(path)
    if not roots:
        raise FileNotFoundError("未找到 world* 世界目录")
    timestamps = []
    for path in roots:
        try:
            st = (path / "level.dat").lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(st.st_mode) and not _is_link(st):
            timestamps.append(st.st_mtime)

    total = 0
    pending = roots[:]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                st = entry.stat(follow_symlinks=False)
                if _is_link(st):
                    continue
                if stat.S_ISDIR(st.st_mode):
                    pending.append(entry.path)
                elif stat.S_ISREG(st.st_mode):
                    total += st.st_size
    return total, max(timestamps, default=None)


def _remote_info() -> dict:
    return {key: _status(server_card.STATE_UNSUPPORTED, "异地不可用")
            for key in ("seed", "size", "saved")}


async def _local_files(server_dir: str) -> dict:
    if not server_dir:
        unavailable = _status(server_card.STATE_UNRECOGNIZED, "未配置服务器目录")
        return {"size": unavailable, "saved": unavailable}
    ok, data = await run_blocking(_world_files, server_dir, timeout=4, what="读取世界目录")
    if not ok:
        unavailable = _status(server_card.STATE_UNRECOGNIZED, "未找到可读取的世界目录，或扫描未完成")
        return {"size": unavailable, "saved": unavailable}
    size, saved = data
    return {
        "size": _status(server_card.STATE_OK, value=size),
        "saved": (_status(server_card.STATE_OK, value=saved) if saved is not None
                  else _status(server_card.STATE_UNRECOGNIZED, "未找到可读取的 level.dat")),
    }


def _recent(plugin, rcon) -> dict:
    # 切换服务端或重建连接后，从未知状态重新开始。
    owner, values = getattr(plugin, "_world_recent", (None, {}))
    if owner is not rcon:
        values = {}
        plugin._world_recent = (rcon, values)
    return values


def _world_clock_cache(plugin, rcon) -> _WorldClockCache:
    target = (rcon, getattr(plugin, "_cfg_gen", lambda: None)(), getattr(plugin, "_rcon_generation", None))
    cache = getattr(plugin, "_world_clock_cache", None)
    if cache is None or cache.target != target:
        cache = plugin._world_clock_cache = _WorldClockCache(target)
    return cache


def _remember_daylight(cache: _WorldClockCache, daylight: dict) -> None:
    cache.daylight = daylight
    cache.expires_at = time.monotonic() + _DAYLIGHT_CACHE_SECONDS if daylight["state"] == server_card.STATE_OK else 0.0


async def sample_world(plugin) -> dict:
    """读取推送用的校准点，共用守卫及游戏规则解析。"""
    async with _lock(plugin):
        daytime, rcon = await _read(plugin, TIME_QUERY, sample=True)
        sampled_at = time.time() if daytime["state"] == server_card.STATE_OK else None
        if rcon is None:
            return {"daytime": None, "day": None, "daylight_cycle": None, "sampled_at": None,
                    "daytime_status": daytime, "daylight_status": None}

        # 1.8.9 没有 day 子命令，天数和日内时间来自同一份累计回包。
        if "day" in daytime:
            day = {"value": daytime["day"]}
        else:
            day, _ = await _read(plugin, DAY_QUERY, rcon)
        cache = _world_clock_cache(plugin, rcon)
        current = daytime["value"], day["value"]
        daylight = cache.daylight
        previous = cache.previous
        # 停走或恢复的观测与缓存矛盾时，在本轮重新回读规则。
        contradicted = (previous is not None and previous[0] is not None and current[0] is not None
                        and daylight is not None and daylight["state"] == server_card.STATE_OK
                        and (current != previous) != daylight["value"])
        if daylight is None or time.monotonic() >= cache.expires_at or contradicted:
            caps = plugin._resolve_version_info()
            daylight, _ = await _read_game_rule(plugin, "doDaylightCycle", _DAYLIGHT_RULE, caps, rcon, sample=True)
            _remember_daylight(cache, daylight)
        cache.previous = current
        return {"daytime": current[0], "day": current[1], "daylight_cycle": daylight["value"],
                "sampled_at": sampled_at, "daytime_status": daytime, "daylight_status": daylight}


async def snapshot(plugin, *, admin: bool, details: bool = False) -> dict:
    async with _lock(plugin):
        caps = plugin._resolve_version_info()
        remote = plugin.is_remote_mode()
        daytime, rcon = await _read(plugin, TIME_QUERY, sample=True)
        daytime_sampled_at = time.time() if daytime["state"] == server_card.STATE_OK else None
        day = daytime.get("day")
        if day is None and daytime_sampled_at is not None:
            day_status, _ = await _read(plugin, DAY_QUERY, rcon)
            day = day_status["value"]
        daylight, daylight_rcon = await _read_game_rule(
            plugin, "doDaylightCycle", _DAYLIGHT_RULE, caps, rcon, sample=True,
        )
        rcon = daylight_rcon if daylight_rcon is not None else rcon
        if rcon is not None:
            _remember_daylight(_world_clock_cache(plugin, rcon), daylight)
        recent = dict(_recent(plugin, rcon)) if rcon is not None else {}
        if daytime["state"] == server_card.STATE_OK:
            daytime["clock"] = daytime_clock(daytime["value"])
        disabled = {}
        for action in ("time", "default_mode", "freeze"):
            reasons = {}
            probe = {"time": daytime, "freeze": daylight}.get(action)
            for value in _ACTIONS[action][1]:
                reason = _unsupported_reason(caps, action, value)
                if action == "freeze" and daylight["state"] != server_card.STATE_OK:
                    reason = f"无法核实 {daylight['name']}，请刷新后重试"
                if not reason and probe is not None and probe["state"] == server_card.STATE_UNSUPPORTED:
                    reason = probe["note"]
                if reason:
                    reasons[value] = reason
            disabled[action] = reasons
        result = {"ok": True, "authorized": admin, "remote": remote, "daytime": daytime, "day": day,
                  "daytime_sampled_at": daytime_sampled_at, "daylight": daylight, "recent": recent, "disabled": disabled}
        if remote:
            return {**result, "info": _remote_info()}
        if not details:
            return result
        server_dir = str(plugin._cfg("server_dir", "") or "").strip()
        if not admin:
            seed = _status(server_card.STATE_UNRECOGNIZED, "读取种子需要管理员权限")
        elif caps.mc and not caps.at_least((1, 13)):
            seed = _status(server_card.STATE_UNSUPPORTED, "本页从 1.13 起支持读取种子")
        else:
            seed, _ = await _read(plugin, SEED_QUERY, rcon, sample=True)
    files = await _local_files(server_dir)
    if plugin.is_remote_mode():
        return {**result, "remote": True, "info": _remote_info()}
    if server_dir != str(plugin._cfg("server_dir", "") or "").strip():
        missing = _status(server_card.STATE_UNRECOGNIZED, "服务器目录已变更，请刷新")
        return {**result, "info": {key: missing for key in ("seed", "size", "saved")}}
    return {**result, "info": {"seed": seed, **files}}


def _ack_matches(action: str, value: str, raw: str) -> bool:
    text = server_card.strip_color_codes(raw).strip()
    if action == "weather":
        pattern = _WEATHER[value]
    elif action == "difficulty":
        pattern = rf"(?:The difficulty has been set to|Set game difficulty to|Set difficulty to|Set difficulty to:|The difficulty did not change; it is already set to) {value}"
    elif action == "default_mode":
        pattern = rf"(?:The (?:world's )?default game mode is now|Default game mode set to) {value}(?: Mode)?"
    elif action == "time":
        pattern = r"Set (?:the )?time to [0-9]+"
    else:
        return False
    return re.fullmatch(pattern, text, re.I) is not None


def _readback_matches(action: str, value: str, actual) -> bool:
    if action == "time":
        low, high = _TIME_RANGES[value]
        return low <= actual < high
    return False


async def _apply(plugin, action, value, command, result, *, game_rule=None, rcon=None, target_is_current=None):
    reply = await _send(plugin, command, rcon, target_is_current=target_is_current)
    query = TIME_QUERY if action == "time" else None
    if game_rule is not None:
        rule, name, requested = game_rule
        query = f"gamerule {name}"
        matches_ack = _rule_ack(name, str(requested).lower(), reply.raw)
    else:
        rule = None
        matches_ack = _ack_matches(action, value, reply.raw)
    ack = _reply_status(command, reply, True if matches_ack else None)
    if reply.error and reply.may_have_run:
        ack["note"] = f"写操作回执未确认：{ack['note']}"
    result.update(ack)
    if query and not reply.blocked and (not reply.error or reply.may_have_run):
        readback, _ = await _read(plugin, query, reply.rcon, rule=rule)
        result["readback"] = readback
        if action == "freeze" and reply.rcon is not None:
            # 刷新后续时钟推送。当前值与本次操作是否成功是两项独立证据。
            readback["name"] = name
            _remember_daylight(_world_clock_cache(plugin, reply.rcon), readback)
        if ack["state"] == server_card.STATE_OK:
            if readback["state"] != server_card.STATE_OK:
                result.update(_status(readback["state"], "回读未确认：" + readback["note"], reply.raw))
            else:
                actual = readback["value"]
                matches_readback = actual == requested if game_rule is not None else _readback_matches(action, value, actual)
                if matches_readback:
                    result.update(confirmed=True, note="已回读确认")
                else:
                    result.update(_status(server_card.STATE_UNRECOGNIZED, "回读值与本次设置不符", reply.raw))
    if result["state"] == server_card.STATE_OK:
        result["ok"] = True
        if not result["confirmed"]:
            result["note"] = "命令回包符合预期，未回读"
    if action in _RECENT and reply.rcon is not None:
        values = _recent(plugin, reply.rcon)
        if result["ok"]:
            values[action] = value
        elif not reply.blocked and (not reply.error or reply.may_have_run):
            values.pop(action, None)


async def run_action(
    plugin, action, value, *, actor: str, preview: bool, expected_command=None, rule_key=None,
    rcon=None, target_is_current=None,
) -> dict:
    params = {"value": value}
    rule = None
    if action == "gamerule":
        if not isinstance(rule_key, str) or rule_key not in _GAME_RULES:
            raise ValueError("游戏规则不在可管理列表中")
        rule = _GAME_RULES[rule_key]
        requested = _validate_rule_value(rule, value)
        params["rule"] = rule_key
    else:
        command = _fixed_command(action, value)
        if action == "freeze":
            rule_key, rule = "doDaylightCycle", _DAYLIGHT_RULE
            # 快捷开关是“冻结”，游戏规则表示“时间流逝”。
            requested = value == "off"
    async with _lock(plugin):
        caps = plugin._resolve_version_info()
        game_rule = None
        if rule is not None:
            name = _versioned_rule_name(rule_key, rule, caps)
            reason = _rule_unavailable(rule, caps)
            if reason:
                return {"ok": False, "authorized": True, **_status(server_card.STATE_UNSUPPORTED, reason)}
            # 旧版可创建自定义规则。必须先确认同名规则存在并且当前值可读。
            if not caps.at_least((1, 13)):
                detected, _ = await _read_game_rule(plugin, rule_key, rule, caps, rcon)
                if detected["state"] != server_card.STATE_OK:
                    return {"ok": False, "authorized": True, **detected}
                name = detected["name"]
            maximum = _rule_max(rule, name)
            if rule.integer and requested > maximum:
                raise ValueError(f"游戏规则需要 {rule.min_value} 到 {maximum} 的整数")
            command = f"gamerule {name} {str(requested).lower()}"
            game_rule = (rule, name, requested)
        reason = _unsupported_reason(caps, action, value)
        result = {"ok": False, "authorized": True, "action": f"world_{action}", "player": "",
                  "params": params, "command": command, "confirmed": False, "readback": None,
                  **_status(server_card.STATE_UNRECOGNIZED)}
        if reason:
            return {**result, **_status(server_card.STATE_UNSUPPORTED, reason)}
        if preview:
            blocked = player_admin._guard(plugin, command, source="web_world_admin")
            if not blocked:
                blocked = player_admin._guard_probe(plugin, rcon, source="web_world_admin")
            if blocked:
                return {**result, **_status(server_card.STATE_UNSUPPORTED, blocked), "state_label": "插件限制"}
            if action == "default_mode":
                result["warning"] = _DEFAULT_MODE_WARNING
            return {**result, "ok": True}
        if (action in CONFIRM_ACTIONS or expected_command is not None) and expected_command != command:
            raise ValueError("命令尚未确认或已变化，请重新确认")
        try:
            audit = io.open(player_admin._audit_path(), "a", encoding="utf-8", newline="\n")
        except OSError:
            return {**result, **_status(server_card.STATE_UNRECOGNIZED, "审计文件不可写，操作未发送")}
        try:
            await _apply(plugin, action, value, command, result, game_rule=game_rule,
                         rcon=rcon, target_is_current=target_is_current)
        except asyncio.CancelledError:
            result.update(_status(server_card.STATE_UNREACHABLE, "请求中断，操作结果未确认", result["raw"]))
            raise
        finally:
            try:
                with audit:
                    player_admin._write_audit(audit, actor, result)
            except OSError:
                result["audit_recorded"] = False
                result["note"] += "；审计记录写入失败"
        return result
