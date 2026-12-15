"""WebUI 玩家操作、服务端名单回读和 JSONL 审计。"""
from __future__ import annotations

import asyncio
import hashlib
import io
import ipaddress
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from . import server_card
from .command_result import CommandResult, classify_command_output
from .log_watcher import LoginIpResult, LogWatcher, run_blocking
from .rcon import AsyncRcon, RconError, STALE_TARGET_NOTE
from .skins import avatar_metadata
from .strict_bool import strict_bool
from .version_caps import ITEM_PREFLATTEN_CUTOVER, VersionInfo


ACTIONS = ("kick", "ban", "unban", "whitelist_add", "whitelist_remove", "ban_ip", "unban_ip")
#: IP 封禁动作：目标是 IP 而不是玩家名，校验与回读都另走一条
_IP_ACTIONS = frozenset({"ban_ip", "unban_ip"})
_BAN_AUDIT_ACTIONS = _IP_ACTIONS | {"ban", "unban"}
_WRITE_PREFIX = {
    "kick": "kick",
    "ban": "ban",
    "unban": "pardon",
    "whitelist_add": "whitelist add",
    "whitelist_remove": "whitelist remove",
    "ban_ip": "ban-ip",
    "unban_ip": "pardon-ip",
}
_READBACK_COMMAND = {
    "kick": "list",
    "ban": "banlist players",
    "unban": "banlist players",
    "whitelist_add": "whitelist list",
    "whitelist_remove": "whitelist list",
    "ban_ip": "banlist ips",
    "unban_ip": "banlist ips",
}
BATCH_UNBAN_LIMIT = 50
BATCH_UNBAN_INTERVAL = 0.075
_BATCH_BASE_TIMEOUT = 10.0
_BATCH_TIMEOUT_PER_TARGET = 0.5
_BATCH_TIMEOUT_NOTE = "已达到批量解封等待上限"
_BATCH_UNBAN_ACTIONS = {"players": "unban", "ips": "unban_ip"}
_ALREADY_UNBANNED = {
    "unban": "Nothing changed. The player isn't banned",
    "unban_ip": "Nothing changed. That IP isn't banned",
}
_BATCH_ABSENT = "已不在名单（跳过）"
_PLAYER_NAME = re.compile(r"[A-Za-z0-9_]{1,16}")
_LAN_IPV4 = tuple(ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
#: `banlist ips` 的确定形态：`<ip> was banned by <source>: <reason>`。
#: 只认这种，不单独抓「看起来像 IP 的串」—— 理由里可能就写着别人的 IP。
_IP_ENTRY = re.compile(r"(?P<ip>[0-9A-Fa-f:.]+)\s+was banned by\s+(?P<src>[^:]+):\s*(?P<reason>.*)", re.I)
_BAN_COUNT = re.compile(r"There are\s+(\d+)\b", re.I)
_NO_BANS = re.compile(r"There are no (?:IP )?bans?|There are (?:0 )?total banned IPs:\s*", re.I)
_LEGACY_IP_BANS = re.compile(r"There are (\d+) total banned IP addresses:\s*(.*)", re.I | re.DOTALL)


def normalize_ip(text: str) -> str:
    """校验并规范化 IP。原版 `ban-ip` 只接受单个地址，不支持 CIDR 网段。"""
    if not isinstance(text, str):
        raise ValueError("IP 需要字符串")
    value = text.strip()
    if not value:
        raise ValueError("IP 不能为空")
    if "/" in value:
        raise ValueError("原版 ban-ip 只接受单个地址，不支持 CIDR 网段")
    try:
        return str(ipaddress.ip_address(value))
    except ValueError as exc:
        raise ValueError("不是合法的 IPv4 / IPv6 地址") from exc


def _parse_ip_bans(text: str) -> list[str] | None:
    """解析现代 IP 封禁回包及旧版有明确分隔符的纯地址名单。

    声明数量与条目数不符时返回 None（沿用 v0.26 对 `/list` 的口径）：
    少一条 IP 就意味着页面显示不全，而 IP 列表是拿来做安全判断的，宁可报「认不出」。
    """
    clean = server_card.strip_color_codes(text or "").strip()
    if not clean:
        return None
    if _NO_BANS.fullmatch(clean):
        return []
    legacy = _LEGACY_IP_BANS.fullmatch(clean)
    if legacy:
        try:
            expected = int(legacy[1])
            addresses = [normalize_ip(part) for part in _joined_names(legacy[2])]
        except ValueError:
            return None
        if len(addresses) != expected or len(set(addresses)) != expected:
            return None
        return addresses
    # 先取声明数量，再把「There are N bans:」这类前缀剥掉再扫 IP。
    # 不剥的话，IP 字符类 `[0-9A-Fa-f:.]+` 会把前缀末尾那个**冒号**吞进候选
    # （拿到 ":203.0.113.99"）→ ip_address() 报错 → 跳过 → 声明数与实际数对不上
    # → 整段被判 None。实测 1.13.2 的 `banlist ips` 就是
    # `There are 1 bans:203.0.113.99 was banned by Recon: ...`，
    # 于是每次 IP 封禁的回读都拿不到名单，界面永远显示「已发出但未确认」。
    declared = _BAN_COUNT.search(clean)
    body = re.sub(r"^There are\s+\d+\b[^:]*:\s*", "", clean, flags=re.I)

    found: list[str] = []
    for line in body.splitlines():
        match = _IP_ENTRY.fullmatch(line.strip())
        if match is None:
            return None
        try:
            address = normalize_ip(match["ip"])
        except ValueError:
            return None
        if address in found:
            return None
        found.append(address)
    if declared and int(declared.group(1)) != len(found):
        return None
    return found or None
_IPV4 = re.compile(r"(?<!\d)\d+(?:\.\d+){3}")
_IP_CANDIDATE = re.compile(r"(?<![\w:])[a-fA-F0-9:.]+(?:%[A-Za-z0-9_.-]+)?(?![\w:])")
_LEGACY_BANS = re.compile(r"There are (\d+) total banned players:\s*(.*)", re.DOTALL)
_MODERN_BANS = re.compile(r"There are (\d+) ban(?:s|\(s\)):\s*(.*)", re.DOTALL)
_BAN_ENTRY_NAME = re.compile(r"([A-Za-z0-9_]{1,16}) was banned by ")
_BAN_ENTRY_IP = re.compile(r"([0-9A-Fa-f:.]+(?:%[A-Za-z0-9_.-]+)?) was banned by ")
_BAN_ENTRY = re.compile(r"([A-Za-z0-9_]{1,16}) was banned by [^:\r\n]+: [^\r\n]*")
_SINGLE_BAN_DETAIL = re.compile(r"(\S+) was banned by ([^:\r\n]+): ([^\r\n]+)")
_BAN_FORMAT_HINTS = (
    ("LiteBans", re.compile(
        r"Target \[[^\]\r\n]+\] is banned:\s*Banned by:[^\r\n]+\r?\n"
        r"Reason:[^\r\n]+\r?\nBanned on:[^\r\n]+\r?\nBanned until:", re.I)),
    ("AdvancedBan", re.compile(r"AdvancedBan[ \t]+»[ \t]+Banlist:[ \t]*(?:\r?\n|$)", re.I)),
    ("EssentialsX", re.compile(
        r"Player [^\r\n]+ has been offline since [^\r\n]+\r?\n(?s:.*?)^[ \t]*- Banned: [^\r\n]+",
        re.I | re.M)),
)
_WHITELIST = re.compile(
    r"There are (\d+)(?: \(out of \d+ seen\))? whitelisted player(?:s|\(s\)):\s*(.*)",
    re.DOTALL,
)
_UNKNOWN = "未知"
_DETAIL_FIELDS = ("reason", "created", "expires", "source")
_AUDIT_FIELDS = ("ts", "actor", "action", "player", "command", "state", "confirmed", "raw_excerpt")
_AUDIT_LIMIT = 100
_AUDIT_READ_BYTES = 64 * 1024


def _redact(text: str) -> str:
    clean = server_card.strip_color_codes(text)

    def redact_ipv6(match: re.Match) -> str:
        value = match.group()
        candidate = value.rstrip(".")
        if ":" in candidate:
            host, _, port = candidate.rpartition(":")
            alternatives = (candidate,)
            if candidate.endswith(":"):
                alternatives += (candidate[:-1],)
            if len(port) <= 5 and port.isdecimal() and int(port) <= 65535:
                alternatives += (host,)
            for address in alternatives:
                try:
                    if isinstance(ipaddress.ip_address(address), ipaddress.IPv6Address):
                        return "[IP 已隐藏]" + value[len(address):]
                except ValueError:
                    continue
        return value

    return _IPV4.sub("[IP 已隐藏]", _IP_CANDIDATE.sub(redact_ipv6, clean))


def build_command(action, player, reason, caps: VersionInfo) -> str:
    if not isinstance(action, str) or action not in ACTIONS:
        raise ValueError("不支持的玩家操作")
    if action in _IP_ACTIONS:
        target = normalize_ip(player)          # 非法地址在这里抛 ValueError
    elif not isinstance(player, str) or not _PLAYER_NAME.fullmatch(player):
        raise ValueError("玩家名须由 1–16 个字母、数字或下划线组成")
    else:
        target = player
    if not isinstance(reason, str):
        raise ValueError("reason 需要字符串")
    if any(unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"} for char in reason):
        raise ValueError("理由不能包含换行或控制字符")
    # 理由里允许出现 IP：本版起支持 IP 封禁，管理员写「封掉 192.0.2.9 的挂」是正常需求。
    # 控制字符仍然禁止（上面一步已挡），因为那会破坏命令行的单行语义。
    if "\u00a7" in reason:
        raise ValueError("理由不能包含颜色控制码")
    reason = reason.strip()
    if len(reason) > 200:
        raise ValueError("理由最多 200 个字符")
    command = f"{_WRITE_PREFIX[action]} {target}"
    # 2026-11-17 矩阵：1.7.10/1.12.2 的无理由 kick 可进入目标查询，ban 实际也接受理由。
    # MVP 对这两个旧版本省略理由；1.13.2 起已验证 kick 带理由进入目标查询、ban 带理由可保存。
    # 八台均接受 pardon；较新版本均拒绝 unban 别名，旧世代由版本守卫拒绝该别名。
    if action in ("kick", "ban", "ban_ip") and reason and caps.at_least(ITEM_PREFLATTEN_CUTOVER):
        command += f" {reason}"
    return command


def batch_unban_targets(kind, names, caps: VersionInfo) -> dict[str, str]:
    """按请求顺序返回规范化的目标和对应解封命令。"""
    if not isinstance(kind, str) or kind not in _BATCH_UNBAN_ACTIONS:
        raise ValueError("批量解封类型需要 players 或 ips")
    if not isinstance(names, list) or not names:
        raise ValueError("至少选择一条封禁记录")
    if len(names) > BATCH_UNBAN_LIMIT:
        raise ValueError(f"请分片，本页最多 {BATCH_UNBAN_LIMIT} 条")
    targets = {}
    seen = set()
    action = _BATCH_UNBAN_ACTIONS[kind]
    for name in names:
        if kind == "ips" and (not isinstance(name, str) or not re.fullmatch(r"[0-9A-Fa-f:.]+", name.strip())):
            raise ValueError("批量解封仅支持单个 IPv4 / IPv6 地址")
        command = build_command(action, name, "", caps)
        target = command.partition(" ")[2]
        key = target.casefold()
        if key in seen:
            raise ValueError("批量解封名单包含重复目标")
        seen.add(key)
        targets[target] = command
    return targets


@dataclass
class _Reply:
    rcon: object | None = None
    raw: str = ""
    error: str = ""
    blocked: str = ""
    may_have_run: bool = False
    verdict: CommandResult | None = None
    sampled: bool = False


def _guard(plugin, command: str, *, source="web_player_admin") -> str:
    return plugin._guard_command_for_version(command, source=source)


def _guard_probe(plugin, rcon, *, source):
    # 非空探针由用户配置，不享有世界页固定指令的版本特例。
    probe = getattr(rcon, "probe_command", "")
    if not probe or getattr(rcon, "end_mode", "") != "sentinel":
        return ""
    return _guard(plugin, probe, source="web_world_probe" if source == "web_world_admin" else source)


async def _send(
    plugin, command: str, rcon=None, *, source="web_player_admin", sample=False, target_is_current=None,
) -> _Reply:
    if target_is_current is not None and not target_is_current():
        return _Reply(rcon=rcon, error=STALE_TARGET_NOTE)
    blocked = _guard(plugin, command, source=source)
    if blocked:
        return _Reply(blocked=blocked)
    try:
        if rcon is None:
            rcon = await plugin._get_rcon()
        sampler = getattr(rcon, "sample", None) if sample else None
        # 默认空哨兵是 RCON 帧的结束标记。配置了非空命令时同样过版本守卫。
        if sampler is None:
            blocked = _guard_probe(plugin, rcon, source=source)
            if blocked:
                return _Reply(blocked=blocked)
        if target_is_current is not None and isinstance(rcon, AsyncRcon):
            output = await rcon.command(command, target_is_current=target_is_current)
        else:
            output = await (sampler or rcon.command)(command)
        raw = str(output or "")
    except Exception as exc:  # RCON 连接、认证、超时均可能抛出异常。
        may_have_run = rcon is not None and (
            not isinstance(exc, RconError) or exc.command_may_have_run
        )
        return _Reply(
            rcon=rcon, raw=getattr(exc, "partial", ""),
            error=str(exc) or type(exc).__name__, may_have_run=may_have_run,
        )
    verdict = classify_command_output(
        command,
        raw,
        boundary_confirmed=getattr(rcon, "last_boundary_confirmed", None),
        response_received=bool(getattr(rcon, "last_response_received", False)),
    )
    return _Reply(rcon=rcon, raw=raw, verdict=verdict, sampled=sampler is not None)


def _status(state: str, note: str, raw: str) -> dict:
    """构造管理员 WebUI 使用的状态字典，保留服务器原文。"""
    return {
        "state": state,
        "state_label": server_card.STATE_LABEL[state],
        "note": note,
        "raw": raw,
    }


def _valid_names(names: list[str], expected_count: int) -> bool:
    return (
        len(names) == expected_count
        and len({name.casefold() for name in names}) == expected_count
        and all(_PLAYER_NAME.fullmatch(name) for name in names)
    )


def _joined_names(tail: str) -> list[str]:
    return [part.strip() for part in re.split(r"\s+and\s+|,\s*", tail)] if tail else []


def _parse_bans(text: str) -> list[str] | None:
    # 旧 Forge 是逗号 / and 分隔的纯名单。新世代是带描述的条目。
    # 矩阵上只有 NeoForge 在多条现代记录间保留换行。其余服务端会粘合理由和下一条
    # 玩家名，无法可靠确定边界；这类回包交给 judge_reply 说明「认不出」。
    if text == "There are no bans":
        return []
    legacy = _LEGACY_BANS.fullmatch(text)
    if legacy:
        names = _joined_names(legacy[2])
        return names if _valid_names(names, int(legacy[1])) else None
    modern = _MODERN_BANS.fullmatch(text)
    if not modern:
        return None
    names = []
    for line in modern[2].splitlines():
        entry = _BAN_ENTRY.fullmatch(line.strip())
        if entry is None:
            return None
        names.append(entry[1])
    return names if _valid_names(names, int(modern[1])) else None


def _parse_whitelist(text: str) -> list[str] | None:
    if text == "There are no whitelisted players":
        return []
    match = _WHITELIST.fullmatch(text)
    if not match:
        return None
    names = _joined_names(match[2])
    return names if _valid_names(names, int(match[1])) else None


async def _read_roster(plugin, command: str, rcon=None, *, sample=False, display=False, audit_scope=False,
                       target_is_current=None) -> dict:
    reply = await _send(plugin, command, rcon, sample=sample, target_is_current=target_is_current)
    if target_is_current is not None and not target_is_current():
        raise RconError(STALE_TARGET_NOTE, phase=RconError.PHASE_CONNECT)
    players = None
    online = None
    legacy_ip_empty = False
    complete = reply.verdict is not None and reply.verdict.boundary_confirmed is not False
    if (reply.verdict is not None and (complete or reply.sampled or display)
            and reply.verdict.status not in ("failed", "syntax_error")):
        text = server_card.strip_color_codes(reply.raw).strip()
        if command == "list":
            online = server_card.parse_list_reply(text)
            if online is not None and _valid_names(online["players"], online["online"]):
                players = online["players"]
        elif command == "banlist players":
            players = _parse_bans(text)
        elif command == "banlist ips":
            players = _parse_ip_bans(text)
            legacy_ip_empty = players == [] and _LEGACY_IP_BANS.fullmatch(text) is not None
        else:
            players = _parse_whitelist(text)

    if reply.sampled and players is None:
        # 单帧的在线名单无法与头部人数核对时，回读整条响应。
        return await _read_roster(plugin, command, reply.rcon, display=display, target_is_current=target_is_current)

    if reply.blocked:
        state, note = server_card.STATE_UNSUPPORTED, reply.blocked
    else:
        state, note = server_card.judge_reply(
            command, reply.raw, parsed=players is not None, error=reply.error
        )
        if state == server_card.STATE_UNRECOGNIZED and not complete and reply.verdict is not None:
            note = "服务端响应边界未确认，名单可能不完整"
        if command == "list" and state == server_card.STATE_OK and not players:
            state, note = server_card.STATE_EMPTY, "服务器当前没有玩家在线"
        if legacy_ip_empty and state == server_card.STATE_OK:
            state, note = server_card.STATE_EMPTY, "IP 封禁名单为空"

    result = {"command": command, "players": players or [], **_status(state, note, reply.raw)}
    if command == "list":
        result.update(online=online["online"] if online else None, max=online["max"] if online else None)
        if reply.sampled:
            result["boundary_confirmed"] = False
        elif reply.verdict is not None:
            result["boundary_confirmed"] = reply.verdict.boundary_confirmed
    elif command in ("banlist players", "banlist ips"):
        result["boundary_confirmed"] = complete and reply.verdict.boundary_confirmed is True
        if legacy_ip_empty and state == server_card.STATE_EMPTY:
            result["state_label"] = "名单为空"
        if audit_scope and result["boundary_confirmed"]:
            result["_audit_scope"] = _rcon_audit_scope(reply.rcon)
    return result


def _player_ip_details(record: LoginIpResult) -> dict:
    scope = ""
    if record.ip:
        address = ipaddress.ip_address(record.ip)
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if address.is_loopback:
            scope = "loopback"
        elif address.is_link_local:
            scope = "link_local"
        elif any(address in net for net in _LAN_IPV4):
            scope = "private"
    # v0.35.2：回环 / 内网 / 链路本地地址**允许**封禁 —— 服务端的 banned-ips.json 随时可 pardon-ip
    # 撤销，不影响 RCON 控制面板（走的是另一个端口），所以「封了就把自己关在门外」是错的判断。
    # scope 保留下来只用于前端提示影响范围，不再作为拦截条件。
    return {**record._asdict(), "scope": scope, "can_ban": bool(record.ip)}


async def _lookup_player_ips(plugin, players: list[str], *, force: bool = False) -> dict:
    if strict_bool(plugin._cfg("remote_rcon_mode", False), False, key="remote_rcon_mode"):
        return {name: _player_ip_details(LoginIpResult("remote")) for name in players}
    server_dir = str(plugin._cfg("server_dir", "") or "").strip()
    if not server_dir:
        return {name: _player_ip_details(LoginIpResult("unreadable")) for name in players}
    log_path = Path(server_dir) / "logs" / "latest.log"
    watcher = getattr(plugin, "_watcher", None)
    if not isinstance(watcher, LogWatcher) or watcher.log_path != log_path:
        # 关闭实时播报时仍可搜索本地日志。按目录复用缓存，不启动监听任务。
        watcher = getattr(plugin, "_web_ip_lookup", None)
        if watcher is None or watcher.log_path != log_path:
            watcher = plugin._web_ip_lookup = LogWatcher(server_dir, getattr(plugin, "_on_server_event", None))
    records = await watcher.lookup_player_ips(players, force=force)
    if strict_bool(plugin._cfg("remote_rcon_mode", False), False, key="remote_rcon_mode"):
        return {name: _player_ip_details(LoginIpResult("remote")) for name in players}
    if str(plugin._cfg("server_dir", "") or "").strip() != server_dir:
        return {name: _player_ip_details(LoginIpResult("incomplete")) for name in players}
    return {name: _player_ip_details(record) for name, record in records.items()}


async def search_player_ip(plugin, player: str) -> dict:
    if not isinstance(player, str) or not _PLAYER_NAME.fullmatch(player):
        raise ValueError("玩家名须为 1–16 个字母、数字或下划线")
    return (await _lookup_player_ips(plugin, [player], force=True))[player]


def online_avatars(names: list[str]) -> dict[str, dict[str, str]]:
    """按原名单的名字提供头像属性，供管理与只读入口共用。"""
    return {name: avatar_metadata(name) for name in names if _PLAYER_NAME.fullmatch(name)}


async def get_online(plugin, rcon=None, *, management=False, target_is_current=None) -> dict:
    """在线名单及最近进服 IP。监听索引未命中时批量查询本地日志。"""
    result = await _read_roster(plugin, "list", rcon, sample=not management, display=True,
                                target_is_current=target_is_current)
    players = result.get("players") or []
    if not players:
        return result
    result["avatars"] = online_avatars(players)
    if management and result.get("boundary_confirmed") is not True:
        return result
    details = await _lookup_player_ips(plugin, players)
    result["ip_details"] = details
    watcher = getattr(plugin, "_watcher", None)
    if not isinstance(watcher, LogWatcher) and callable(getattr(watcher, "recent_ip", None)):
        # 兼容只实现旧索引接口的监听器。
        result["ips"] = {name: watcher.recent_ip(name) for name in players}
    elif isinstance(watcher, LogWatcher) or any(record["ip"] for record in details.values()):
        result["ips"] = {name: record["ip"] for name, record in details.items()}
    return result


async def get_whitelist(plugin, rcon=None, *, target_is_current=None) -> dict:
    """读取完整的服务器白名单，保留失败状态及 RCON 原文。"""
    result = await _read_roster(plugin, "whitelist list", rcon, target_is_current=target_is_current)
    if result["state"] == server_card.STATE_OK and not result["players"]:
        result.update(_status(server_card.STATE_EMPTY, "白名单暂无玩家", result["raw"]))
    return result


async def _snapshot_ip_matches(plugin, target: str, rcon=None) -> dict:
    """在写入前核对在线名单和这些玩家最近一次进服的地址。"""
    roster = await _read_roster(plugin, "list", rcon)
    if roster["state"] not in (server_card.STATE_OK, server_card.STATE_EMPTY):
        return {"state": "unavailable", "players": []}
    players = roster["players"]
    if not players:
        return {"state": "complete", "players": []}

    # 主动读本地日志，避免玩家刚重连时只看到上一轮的缓存地址。
    details = await _lookup_player_ips(plugin, players, force=True)
    known = {
        name: record["ip"] for name, record in details.items()
        if record["state"] == "found" and record["ip"] and not record["limited"]
    }
    if not known:
        return {"state": "unavailable", "players": []}
    return {
        "state": "complete" if len(known) == len(players) else "partial",
        "players": [name for name in players if known.get(name) == target],
    }


def _ban_details(plugin) -> tuple[dict[str, dict] | None, str]:
    server_dir = str(plugin._cfg("server_dir", "") or "").strip()
    if not server_dir:
        return None, "未知（server_dir 未配置，读不到 banned-players.json）"
    if strict_bool(plugin._cfg("remote_rcon_mode", False), False, key="remote_rcon_mode"):
        return None, "未知（异地 RCON 模式下读不到 banned-players.json）"
    path = Path(server_dir) / "banned-players.json"
    try:
        if path.is_symlink():
            return None, "未知（banned-players.json 是符号链接）"
        with io.open(path, encoding="utf-8-sig") as stream:
            records = json.load(stream)
    except (OSError, ValueError):
        return None, "未知（无法读取 banned-players.json）"
    if not isinstance(records, list):
        return None, "未知（banned-players.json 格式无法识别）"

    details = {}
    for record in records:
        name = record.get("name") if isinstance(record, dict) else None
        if not isinstance(name, str) or not _PLAYER_NAME.fullmatch(name) or name.casefold() in details:
            return None, "未知（banned-players.json 格式无法识别）"
        details[name.casefold()] = record
    return details, ""


def _verify_glued_roster(listed: dict, records) -> None:
    """本地条目能完整重建黏连回包时，补上回包中的顺序和状态。"""
    if listed["state"] != server_card.STATE_UNRECOGNIZED or listed.get("boundary_confirmed") is not True:
        return
    raw = listed["raw"]
    match = _MODERN_BANS.fullmatch(server_card.strip_color_codes(raw).strip())
    if not match or int(match[1]) < 2 or records is None or len(records) != int(match[1]):
        return

    is_ip = listed["command"] == "banlist ips"
    field, entry_pattern, filename = (
        ("ip", _BAN_ENTRY_IP, "banned-ips.json") if is_ip
        else ("name", _BAN_ENTRY_NAME, "banned-players.json")
    )
    details = {}
    for record in records:
        value = record.get(field) if isinstance(record, dict) else None
        if not isinstance(value, str):
            return
        try:
            key = normalize_ip(value) if is_ip else value.casefold()
        except ValueError:
            return
        if key in details:
            return
        details[key] = record

    body = match[2]
    offset = 0
    names = []
    while details:
        entry = entry_pattern.match(body, offset)
        if not entry:
            return
        name = entry[1]
        try:
            name_key = normalize_ip(name) if is_ip else name.casefold()
        except ValueError:
            return
        record = details.pop(name_key, None)
        if record is None:
            return
        source, reason = record.get("source"), record.get("reason")
        if not isinstance(source, str) or not isinstance(reason, str):
            return
        expected = server_card.strip_color_codes(f"{name} was banned by {source}: {reason}")
        if not body.startswith(expected, offset):
            return
        names.append(name_key if is_ip else name)
        offset += len(expected)
        while offset < len(body) and body[offset].isspace():
            offset += 1
    if offset == len(body):
        listed.update(_status(server_card.STATE_OK, f"回包与本地 {filename} 一致", raw),
                      players=names, roster_source=filename)


def _ip_bans(plugin) -> tuple[list | None, str]:
    """读 `banned-ips.json` —— IP 封禁的权威名单。

    v0.28.0 起**解锁**：这个文件以前被列进禁区（含 IP），但 WebUI 是管理员专属页面，
    而 `ban-ip` 是服主真实会用的功能 —— 藏起来只会让人去翻文件、或者靠肉眼认日志。

    保留每条原始记录（包括缺失 IP、非对象和重复记录），由展示层标注格式异常，
    不因为单条脏数据藏掉整行；但整个文件读不出来时如实返回 None。
    """
    server_dir = str(plugin._cfg("server_dir", "") or "").strip()
    if not server_dir:
        return None, "未知（server_dir 未配置，读不到 banned-ips.json）"
    if strict_bool(plugin._cfg("remote_rcon_mode", False), False, key="remote_rcon_mode"):
        return None, "未知（异地 RCON 模式下读不到 banned-ips.json）"
    path = Path(server_dir) / "banned-ips.json"
    try:
        if path.is_symlink():
            return None, "未知（banned-ips.json 是符号链接）"
        with io.open(path, encoding="utf-8-sig") as stream:
            records = json.load(stream)
    except (OSError, ValueError):
        return None, "未知（无法读取 banned-ips.json）"
    if not isinstance(records, list):
        return None, "未知（banned-ips.json 格式无法识别）"
    return records, ""


async def _append_ip_bans(plugin, result: dict, rcon=None, *, remote=False, target_is_current=None) -> None:
    """把 IP 封禁名单并进 `get_bans` 的结果。以文件为准，回包只作交叉验证。"""
    listed = await _read_roster(plugin, "banlist ips", rcon, audit_scope=remote, target_is_current=target_is_current)
    records, detail_note = (None, "") if remote else _ip_bans(plugin)
    _verify_glued_roster(listed, records)
    result["ip_readback"] = listed
    from_reply = list(listed.get("players") or [])
    from_file = bool(records)
    if from_file:
        source = "banned-ips.json"
    else:
        records = [{"ip": ip} for ip in from_reply]
        source = "banlist ips"
        if not records:
            hint = _remote_unverified_hint(plugin, listed, "banned-ips.json")
            if hint:
                result["note"] = f"{result['note']}；{hint}" if result.get("note") else hint
                result["note_tone"] = "warn"
            return
    valid_ips = set()
    malformed = 0
    for record in records:
        raw_ip = record.get("ip") if isinstance(record, dict) else None
        try:
            ip = normalize_ip(raw_ip)
            removable = True
            valid_ips.add(ip)
        except ValueError:
            ip = raw_ip if isinstance(raw_ip, str) and raw_ip else json.dumps(record, ensure_ascii=False)
            removable = False
            malformed += 1
        item = {
            "kind": "ip",
            "name": ip,
            "detail_available": from_file and isinstance(record, dict),
            "removable": removable,
        }
        if not removable:
            item["raw_record"] = json.dumps(record, ensure_ascii=False)
            item["note"] = "格式异常，不能在这里解封；原记录：" + item["raw_record"]
        for field in _DETAIL_FIELDS:
            value = record.get(field) if isinstance(record, dict) else None
            item[field] = value if isinstance(value, str) and value.strip() else _UNKNOWN
        result["items"].append(item)
    if malformed:
        detail_note = f"{malformed} 条记录格式异常，已保留原记录，不能在这里解封"
    if from_file:
        notes = [detail_note] if detail_note else []
        if listed["state"] in (server_card.STATE_OK, server_card.STATE_EMPTY):
            reply_ips = set(from_reply)
            if reply_ips - valid_ips:
                notes.append(f"RCON 回包里有 {len(reply_ips - valid_ips)} 个地址不在文件中")
            if valid_ips - reply_ips:
                notes.append(f"本地文件中有 {len(valid_ips - reply_ips)} 个地址未出现在 RCON 回包中")
        else:
            notes.append("IP 名单来源：banned-ips.json")
        detail_note = "；".join(notes)
    result["ip_count"] = len(records)
    result["ip_source"] = source
    if detail_note:
        result["ip_note"] = detail_note


def unavailable_bans(note: str) -> dict:
    status = _status(server_card.STATE_UNREACHABLE, note, "")
    return {**status, "items": [], "boundary_confirmed": False,
            "ip_readback": {**status, "players": [], "boundary_confirmed": False},
            "batch": {"limit": BATCH_UNBAN_LIMIT, "players": False, "ips": False}}


async def get_bans(plugin, rcon=None, *, target_is_current=None) -> dict:
    """封禁名单 = 玩家封禁 + IP 封禁（v0.28.0 起两者并列，用 `kind` 区分）。"""
    remote = strict_bool(plugin._cfg("remote_rcon_mode", False), False, key="remote_rcon_mode")
    if rcon is None:
        try:
            rcon = await plugin._get_rcon()
        except Exception as exc:  # 与名单读取相同，连接配置错误也保留失败状态。
            return unavailable_bans(str(exc) or type(exc).__name__)
    result = await _player_bans(plugin, rcon, remote=remote, target_is_current=target_is_current)
    await _append_ip_bans(plugin, result, rcon, remote=remote, target_is_current=target_is_current)
    result["batch"] = {
        "limit": BATCH_UNBAN_LIMIT,
        "players": _confirmed_ban_roster(result),
        "ips": _confirmed_ban_roster(result["ip_readback"]),
    }
    if remote:
        await _fill_remote_ban_details(result)
    return result


def _remote_unverified_hint(plugin, listed: dict, filename: str) -> str:
    """异地 RCON 模式下读不到本机名单文件 —— 认不出时把原因摆到明面上。

    只在「确实是异地模式 + 回包确实认不出」时给这句话：普通解析失败仍按原口径报「认不出」。
    2026-11-26 现场：主人打开异地 RCON 后封禁页只剩「回执认不出」，关掉后还以为没生效，
    实际上就是模式开着头、读不到本机 ``banned-players.json`` —— 不给说明用户只会当插件坏了。
    """
    if not strict_bool(plugin._cfg("remote_rcon_mode", False), False, key="remote_rcon_mode"):
        return ""
    if listed.get("state") != server_card.STATE_UNRECOGNIZED:
        return ""
    match = _MODERN_BANS.fullmatch(server_card.strip_color_codes(listed.get("raw") or "").strip())
    count = int(match.group(1)) if match else 0
    if count >= 2:
        return (f"当前为异地 RCON 模式：读不到本机 {filename}，{count} 条记录黏连在同一行，"
                "无法逐条核对，故不列出名单（原文见下）")
    return f"当前为异地 RCON 模式：读不到本机 {filename}，回包无法核对（原文见下）"


async def _player_bans(plugin, rcon, *, remote=False, target_is_current=None) -> dict:
    """封禁名单：RCON 的 ``banlist`` 为准，``banned-players.json`` 只补详情。

    v0.26.1（2026-11-17 现场发现）：RCON 回包**多条封禁粘连**时
    （``... 演示用：看看封禁名单块123 was banned by Server: ...``）切分点无法确定 ——
    旧实现直接整卡空着，用户只看到一段原始回包，哪怕 ``banned-players.json``
    就在手边、名单精确到人。主人当时一句「感觉有问题」，说的就是这个。

    现在改为：**回包认不出但文件可读时，名单改用文件里的记录**。
    文件是确定性数据（不需要猜边界），因此每一条都能单独解封；
    仅在文件和完整回包逐条一致时确认回包，其他情况保留原回包状态。
    """
    listed = await _read_roster(plugin, "banlist players", rcon, audit_scope=remote, target_is_current=target_is_current)
    details, detail_note = (None, "") if remote else _ban_details(plugin)
    _verify_glued_roster(listed, details.values() if details is not None else None)
    result = {key: listed[key] for key in ("state", "state_label", "note", "raw", "boundary_confirmed")}
    result.update(items=[], detail_note=detail_note, mismatch_count=0,
                  roster_source=listed.get("roster_source", "banlist players"))
    if remote:
        result["_audit_scope"] = listed.get("_audit_scope")

    if listed["state"] == server_card.STATE_OK:
        names = list(listed["players"])
        if details is not None:
            keys = {name.casefold() for name in names}
            result["mismatch_count"] = len(keys.symmetric_difference(details))
    elif details:
        names = [str(record["name"]) for record in details.values()
                 if isinstance(record.get("name"), str)]
        result["roster_source"] = "banned-players.json"
        if listed["state"] == server_card.STATE_EMPTY:
            reason = "RCON 回包显示没有封禁记录，但文件里有记录"
        else:
            reason = f"{listed['note'] or '回执认不出'}；RCON 回包无法可靠切分"
        result["note"] = f"{reason} —— 名单改用 banned-players.json（文件里的记录是确定的，逐条可解封）"
    else:
        # 回包认不出、文件也读不到：这时只能如实认输，别猜。
        # 但得给个看得懂的由头（异地 RCON 模式下读不到本机文件），否则用户只当插件坏了。
        hint = _remote_unverified_hint(plugin, listed, "banned-players.json")
        if hint:
            result["note"] = hint
            result["note_tone"] = "warn"          # 前端据此用设置页那套琥珀色警示样式
        return result

    for name in names:
        detail = (details or {}).get(name.casefold())
        item = {
            "name": name,
            "detail_available": detail is not None,
            # 能不能点「解封」：名字本身要合法。前端据此启停按钮，后端另有校验（双保险）
            "removable": bool(_PLAYER_NAME.fullmatch(name)),
        }
        for field in _DETAIL_FIELDS:
            value = detail.get(field) if detail is not None else None
            item[field] = value if isinstance(value, str) and value.strip() else _UNKNOWN
        result["items"].append(item)

    if listed["state"] == server_card.STATE_EMPTY and details is not None:
        result["state"] = server_card.STATE_EMPTY
        result["state_label"] = server_card.STATE_LABEL[server_card.STATE_EMPTY]
    if not remote and not result["detail_note"] and any(not item["detail_available"] for item in result["items"]):
        result["detail_note"] = "未知（文件中缺少对应的玩家记录）"
    return result


def _audit_path() -> Path:
    from astrbot.api.star import StarTools

    return Path(StarTools.get_data_dir("astrbot_plugin_Scintilla_MC_Server_Control")) / "player_audit.jsonl"


def _rcon_audit_scope(rcon) -> str | None:
    """将操作历史限定到实际使用的 RCON 连接地址。"""
    host, port = getattr(rcon, "host", None), getattr(rcon, "port", None)
    if not isinstance(host, str) or not host or type(port) is not int or not 1 <= port <= 65535:
        return None
    endpoint = json.dumps([host, port]).encode("utf-8")
    return hashlib.sha256(endpoint).hexdigest()


def _audit_target(row: dict) -> tuple[str, str]:
    action, player, command = row["action"], row["player"], row["command"]
    if action in _IP_ACTIONS:
        try:
            address = normalize_ip(player)
        except ValueError:
            pass  # 兼容旧记录中的 [IP 已隐藏]。
        else:
            prefix = f"{_WRITE_PREFIX[action]} {address}"
            if command == prefix or command.startswith(prefix + " "):
                return address, prefix + _redact(command[len(prefix):])
            return address, _redact(command)
    return _redact(player), _redact(command)


def _write_audit(stream, actor: str, result: dict, *, rcon=None) -> None:
    ts = datetime.now().astimezone().isoformat(timespec="seconds")
    actor = _redact(actor)
    if "mode" in result:
        record = {
            "ts": ts,
            "actor": actor,
            "mode": result["mode"],
            "command": _redact(result["command"]),
            "state": result["state"],
            "accepted": result["accepted"],
            "warnings": [warning["code"] for warning in result["warnings"]],
            "raw_excerpt": _redact(result["raw"])[:200],
        }
    else:
        player, command = _audit_target(result)
        record = {
            "ts": ts,
            "actor": actor,
            "action": result["action"],
            "player": player,
            "command": command,
            "state": result["state"],
            "confirmed": result["confirmed"],
            "raw_excerpt": _redact(result["raw"])[:200],
        }
        if result["action"] in _BAN_AUDIT_ACTIONS and (scope := _rcon_audit_scope(rcon)):
            record["rcon_scope"] = scope
        if "ip_matches" in result:
            record["ip_matches"] = result["ip_matches"]
        if "batch_kind" in result:
            record["params"] = {"kind": result["batch_kind"]}
            record["target"] = player
        if "params" in result:
            record["params"] = {"value": _redact(result["params"]["value"])}
            if "rule" in result["params"]:
                record["params"]["rule"] = _redact(result["params"]["rule"])
    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    stream.flush()


def _audit_lines_from_end(stream):
    """按块逆序读取完整行，跨块拼接后才解码 UTF-8。"""
    position = stream.seek(0, io.SEEK_END)
    fragments = []
    followed_by_lf = False
    while position:
        size = min(position, _AUDIT_READ_BYTES)
        position -= size
        stream.seek(position)
        block = stream.read(size)
        if followed_by_lf and block.endswith(b"\r"):
            block = block[:-1]
        followed_by_lf = block.startswith(b"\n")
        lines = block.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
        fragments.append(lines[-1])
        if len(lines) > 1:
            yield b"".join(reversed(fragments))
            yield from reversed(lines[1:-1])
            fragments = [lines[0]]
    yield b"".join(reversed(fragments))


_BanAuditKey = tuple[str, str, str]


@lru_cache(maxsize=4)
def _find_ban_operations(path: Path, _revision: tuple, targets: frozenset[_BanAuditKey]) -> dict:
    """从日志末尾取出各目标最近一条封禁或解封记录。"""
    pending = set(targets)
    operations = {}
    with io.open(path, "rb") as stream:
        for line in _audit_lines_from_end(stream):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            scope, target, action = row.get("rcon_scope"), row.get("player"), row.get("action")
            if not isinstance(scope, str) or not isinstance(target, str) or not isinstance(action, str):
                continue
            if action not in _BAN_AUDIT_ACTIONS or row.get("state") == "not_run":
                continue
            kind = "ip" if action in _IP_ACTIONS else "player"
            key = (scope, kind, target.casefold())
            if key not in pending:
                continue
            pending.remove(key)
            # 后续解封或结果未确认的动作结束旧记录与名单行的关联。
            if action in ("ban", "ban_ip") and row.get("confirmed") is True and row.get("state") == "ok":
                ts, actor, command = row.get("ts"), row.get("actor"), row.get("command")
                if all(isinstance(value, str) and value for value in (ts, actor, command)):
                    try:
                        timestamp = datetime.fromisoformat(ts)
                    except ValueError:
                        timestamp = None
                    parts = command.split(" ", 2)
                    if (timestamp is not None and timestamp.utcoffset() is not None
                            and len(parts) >= 2 and parts[:2] == [_WRITE_PREFIX[action], target]):
                        operations[key] = {"ts": ts, "actor": _redact(actor),
                                           "reason": _redact(parts[2]) if len(parts) == 3 else "",
                                           "source": "本插件审计"}
            if not pending:
                break
    return operations


def _recent_ban_operations(targets: frozenset[_BanAuditKey]) -> dict:
    path = _audit_path()
    try:
        stat = path.stat()
        return _find_ban_operations(path, (stat.st_ino, stat.st_size, stat.st_mtime_ns), targets)
    except FileNotFoundError:
        return {}


async def _fill_remote_ban_details(result: dict) -> None:
    targets = {}
    for kind, command, readback in (
        ("player", "banlist players", result), ("ip", "banlist ips", result["ip_readback"]),
    ):
        scope = readback.pop("_audit_scope", None)
        raw = server_card.strip_color_codes(readback["raw"]).strip()
        if readback["state"] == server_card.STATE_UNRECOGNIZED and readback["boundary_confirmed"]:
            for name, pattern in _BAN_FORMAT_HINTS:
                if pattern.match(raw):
                    readback.update(note=f"疑似 {name} 格式（未核验），已保留服务器原文", note_tone="warn")
                    break

        items = [item for item in result["items"] if item.get("kind", "player") == kind]
        verified = _confirmed_ban_roster(readback)
        if verified and len(items) > 1:
            readback["show_raw"] = True
        header = _MODERN_BANS.fullmatch(raw) if verified and len(items) == 1 else None
        detail = _SINGLE_BAN_DETAIL.fullmatch(header[2]) if header and header[1] == "1" else None
        for item in items:
            reason = source = ""
            if detail:
                target = normalize_ip(detail[1]) if kind == "ip" else detail[1]
                if target.casefold() == item["name"].casefold():
                    source, reason = detail[2].strip(), detail[3].strip()
            item.update(reason=reason or "—", source=source or "—", created="—", expires="—")
            origin = f"服务端 {command}"
            item["detail_sources"] = {
                "name": origin,
                "reason": origin if reason else "回包未提供可核对的单条原因",
                "source": origin if source else "回包未提供可核对的单条署名",
                "created": f"{command} 未提供封禁时间",
                "expires": f"{command} 未提供到期时间",
            }
            item["detail_available"] = bool(reason or source)
            item["audit_note"] = "本插件无可核验的操作记录"
            if verified and scope:
                targets[(scope, kind, item["name"].casefold())] = item

    if not targets:
        return
    ok, operations = await run_blocking(_recent_ban_operations, frozenset(targets), what="读取封禁操作审计")
    if not ok:
        for item in targets.values():
            item["audit_note"] = "本插件审计暂不可读"
        return
    for key, operation in operations.items():
        item = targets[key]
        item.pop("audit_note", None)
        item["recent_operation"] = operation
        if item["reason"] != "—" and operation["reason"] and _redact(item["reason"]) != operation["reason"]:
            item["detail_conflict"] = "服务端理由与本插件历史操作不同，以服务端为准"


def get_audit(limit: int = 20) -> list[dict]:
    count = min(max(limit, 1), _AUDIT_LIMIT)
    rows = []
    try:
        with io.open(_audit_path(), "rb") as stream:
            for line in _audit_lines_from_end(stream):
                text = line.decode("utf-8")
                try:
                    row = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("confirmed"), bool):
                    continue
                if not all(isinstance(row.get(field), str) for field in _AUDIT_FIELDS if field != "confirmed"):
                    continue
                record = {field: row[field] for field in _AUDIT_FIELDS}
                record["player"], record["command"] = _audit_target(row)
                record["actor"] = _redact(row["actor"])
                record["raw_excerpt"] = _redact(row["raw_excerpt"])
                params = row.get("params")
                if row["action"].startswith("world_") and isinstance(params, dict) and isinstance(params.get("value"), str):
                    record["params"] = {"value": _redact(params["value"])}
                    if isinstance(params.get("rule"), str):
                        record["params"]["rule"] = _redact(params["rule"])
                if isinstance(params, dict) and isinstance(kind := params.get("kind"), str):
                    if _BATCH_UNBAN_ACTIONS.get(kind) == row["action"]:
                        record["params"] = {"kind": kind}
                        record["target"] = record["player"]
                matches = row.get("ip_matches")
                if row["action"] == "ban_ip" and isinstance(matches, dict):
                    state, names = matches.get("state"), matches.get("players")
                    if (state in ("complete", "partial", "unavailable") and isinstance(names, list)
                            and all(isinstance(name, str) for name in names)
                            and _valid_names(names, len(names))):
                        record["ip_matches"] = {"state": state, "players": names}
                rows.append(record)
                if len(rows) >= count:
                    break
    except FileNotFoundError:
        pass
    return rows


def _verify_ban_readback(plugin, readback: dict) -> None:
    if readback["state"] != server_card.STATE_UNRECOGNIZED or readback.get("boundary_confirmed") is not True:
        return
    if readback["command"] == "banlist ips":
        records, _ = _ip_bans(plugin)
    else:
        details, _ = _ban_details(plugin)
        records = details.values() if details is not None else None
    _verify_glued_roster(readback, records)


async def _read_after_kick(plugin, rcon, player: str, target_is_current) -> dict:
    """服务端可先回 Kicked 再移除玩家。只复查完整名单，绝不重发踢出。"""
    connected_at = getattr(rcon, "_connected_at", None)

    def same_connection():
        # 同一 AsyncRcon 也可能在 list 前自动重连。新连接的空名单不能证明旧操作。
        return ((target_is_current is None or target_is_current())
                and getattr(rcon, "_connected_at", None) == connected_at)

    for delay in (0, 0.06, 0.12):
        if delay:
            await asyncio.sleep(delay)
        try:
            roster = await _read_roster(plugin, "list", rcon, target_is_current=same_connection)
        except RconError:
            return {"command": "list", "players": [], "boundary_confirmed": False,
                    **_status(server_card.STATE_UNRECOGNIZED, "踢出后连接或目标已变化，请刷新名单", "")}
        if roster["state"] not in (server_card.STATE_OK, server_card.STATE_EMPTY):
            break
        if roster.get("boundary_confirmed") is not True:
            roster.update(_status(server_card.STATE_UNRECOGNIZED, "名单响应边界未确认", roster["raw"]))
            break
        if not any(name.casefold() == player.casefold() for name in roster["players"]):
            break
    return roster


async def _apply_action(plugin, result: dict, rcon=None, *, target_is_current=None) -> None:
    command = result["command"]
    reply = await _send(plugin, command, rcon, target_is_current=target_is_current)
    action = result["action"]
    if reply.blocked:
        result.update(_status(server_card.STATE_UNSUPPORTED, reply.blocked, reply.raw))
        return
    if reply.error:
        note = reply.error
        if reply.may_have_run:
            note = f"写操作回执未确认：{note}"
            result["readback"] = await _read_roster(plugin, _READBACK_COMMAND[action], reply.rcon)
        result.update(_status(server_card.STATE_UNREACHABLE, note, reply.raw))
        return

    result["raw"] = reply.raw
    incomplete_kick = action == "kick" and reply.verdict.boundary_confirmed is not True
    if action == "kick" and reply.verdict.ok and not incomplete_kick:
        readback = await _read_after_kick(plugin, reply.rcon, result["player"], target_is_current)
    else:
        readback = await _read_roster(plugin, _READBACK_COMMAND[action], reply.rcon)
    result["readback"] = readback
    if not reply.verdict.ok:
        state, note = server_card.judge_reply(command, reply.raw, parsed=False)
        if reply.verdict.status not in ("failed", "syntax_error") and state != server_card.STATE_UNSUPPORTED:
            note = f"已发出但未确认：{reply.verdict.reason}"
        result.update(_status(state, note, reply.raw))
        return

    if incomplete_kick:
        result.update(_status(server_card.STATE_UNRECOGNIZED, "已发出但未确认：踢出回执边界未确认", reply.raw))
        return
    if action in ("ban", "unban") or action in _IP_ACTIONS:
        _verify_ban_readback(plugin, readback)
    if readback["state"] not in (server_card.STATE_OK, server_card.STATE_EMPTY):
        result.update(_status(readback["state"], f"已发出但未确认：{readback['note']}", reply.raw))
        return
    # IP 动作要比规范化后的地址（`::1` 与 `0:0:0:0:0:0:0:1` 是同一个地址，
    # 而服务端与用户写法未必一致）；玩家名仍按大小写不敏感比较。
    if action in _IP_ACTIONS:
        try:
            wanted = normalize_ip(result["player"])
        except ValueError:
            wanted = result["player"]
        present = wanted in set(readback["players"])
    else:
        present = result["player"].casefold() in {name.casefold() for name in readback["players"]}
    if present != (action in ("ban", "ban_ip", "whitelist_add")):
        result.update(_status(server_card.STATE_UNRECOGNIZED, "已发出但未确认：回读名单未证实操作生效", reply.raw))
        return

    note = "已回读确认"
    if readback.get("roster_source"):
        note += f"（{readback['note']}）"
    result.update(_status(server_card.STATE_OK, note, reply.raw), ok=True, confirmed=True)


def _confirmed_ban_roster(listed: dict) -> bool:
    return listed.get("boundary_confirmed") is True and listed["state"] in (server_card.STATE_OK, server_card.STATE_EMPTY)


async def _read_batch_bans(plugin, kind, rcon) -> dict:
    listed = await _read_roster(plugin, _READBACK_COMMAND[_BATCH_UNBAN_ACTIONS[kind]], rcon)
    _verify_ban_readback(plugin, listed)
    return listed


def _ban_members(listed: dict) -> set[str]:
    return {name.casefold() for name in listed["players"]}


async def preview_ban_batch(plugin, kind, targets: dict[str, str], rcon) -> dict:
    listed = await _read_batch_bans(plugin, kind, rcon)
    if not _confirmed_ban_roster(listed):
        return {"ok": False, "error": "封禁名单不可读，暂不可批量解封。" + listed["note"],
                "state": listed["state"], "raw_excerpt": _redact(listed["raw"])[:200]}
    members = _ban_members(listed)
    return {"ok": True, "commands": [command for name, command in targets.items() if name.casefold() in members],
            "skipped": [{"name": name, "why": _BATCH_ABSENT} for name in targets if name.casefold() not in members]}


def _batch_skip(result: dict, note: str) -> None:
    result.update(state="skipped", state_label="已跳过", note=note, ok=False, confirmed=False)


def _batch_not_run(result: dict, note: str) -> None:
    result.update(state="not_run", state_label="未执行", note=note, ok=False, confirmed=False)


async def _apply_batch_unban(plugin, result: dict, rcon, *, planned: bool, target_is_current) -> None:
    if not target_is_current():
        result.update(_status(server_card.STATE_UNREACHABLE, STALE_TARGET_NOTE, ""))
        return
    if not planned:
        _batch_skip(result, "预览时" + _BATCH_ABSENT)
        return

    listed = await _read_batch_bans(plugin, result["batch_kind"], rcon)
    if not target_is_current():
        result.update(_status(server_card.STATE_UNREACHABLE, STALE_TARGET_NOTE, ""))
        return
    if not _confirmed_ban_roster(listed):
        state = listed["state"]
        if state in (server_card.STATE_OK, server_card.STATE_EMPTY):
            state = server_card.STATE_UNRECOGNIZED
        result.update(_status(state, "封禁名单未核实，本条未发送。" + listed["note"], listed["raw"]))
        return
    name = result["player"].casefold()
    if name not in _ban_members(listed):
        _batch_skip(result, _BATCH_ABSENT)
        return

    result["_write_started"] = True
    await _apply_action(plugin, result, rcon, target_is_current=target_is_current)
    # 名单可能在发命令前一刻被其他管理员改动。只有明确的服务端回包加上完整回读才按跳过记。
    readback = result["readback"]
    if readback and server_card.strip_color_codes(result["raw"]).strip() == _ALREADY_UNBANNED[result["action"]]:
        _verify_ban_readback(plugin, readback)
        if _confirmed_ban_roster(readback) and name not in _ban_members(readback):
            _batch_skip(result, _BATCH_ABSENT)


def _player_action_lock(plugin):
    lock = getattr(plugin, "_player_admin_lock", None)
    if lock is None:
        lock = plugin._player_admin_lock = asyncio.Lock()
    return lock


def _action_result(action, player, command) -> dict:
    return {
        "action": action, "player": player, "command": command, "confirmed": False,
        "ok": False, "readback": None,
        **_status(server_card.STATE_UNRECOGNIZED, "", ""),
    }


async def run_action(
    plugin, action, player, reason="", *, actor="webui", expected_command=None,
    rcon=None, target_is_current=None,
) -> dict:
    """在同一条 RCON 连接上执行、回读并记录审计。"""
    async with _player_action_lock(plugin):
        command = build_command(action, player, reason, plugin._resolve_version_info())
        if expected_command is not None and expected_command != command:
            raise ValueError("服务端能力或命令已变化，请重新预览")
        result = _action_result(action, player, command)
        return await _run_audited_action(plugin, result, actor, rcon, target_is_current=target_is_current)


async def _run_audited_action(plugin, result, actor, rcon, *, target_is_current, batch_planned=None) -> dict:
    try:
        audit = io.open(_audit_path(), "a", encoding="utf-8", newline="\n")
    except OSError:
        result.update(_status(server_card.STATE_UNRECOGNIZED, "审计文件不可写，操作未发送", ""))
        return result
    try:
        if batch_planned is not None:
            await _apply_batch_unban(plugin, result, rcon, planned=batch_planned, target_is_current=target_is_current)
        else:
            if result["action"] == "ban_ip":
                result["ip_matches"] = {"state": "unavailable", "players": []}
                try:
                    result["ip_matches"] = await asyncio.wait_for(
                        _snapshot_ip_matches(plugin, normalize_ip(result["player"]), rcon), timeout=8,
                    )
                except (asyncio.TimeoutError, OSError):
                    pass  # 关联未能完成，继续封禁并记录「无法核对」。
            await _apply_action(plugin, result, rcon, target_is_current=target_is_current)
    except asyncio.CancelledError:
        if batch_planned is not None and not result.get("_write_started"):
            _batch_not_run(result, "请求中断，本条未发送")
        else:
            result.update(_status(server_card.STATE_UNREACHABLE, "请求中断，操作结果未确认", result["raw"]))
        raise
    finally:
        try:
            with audit:
                _write_audit(audit, actor, result, rcon=rcon)
        except OSError:
            result["audit_recorded"] = False
            result["note"] = f"{result['note']}；审计记录写入失败"
    return result


def _batch_receipt(result: dict) -> dict:
    readback = result["readback"] or {}
    return {"name": result["player"], "state": result["state"], "state_label": result["state_label"],
            "note": result["note"], "confirmed": result["confirmed"],
            "raw_excerpt": _redact(result["raw"])[:200],
            "readback_excerpt": _redact(readback.get("raw", ""))[:200]}


def _audit_batch_not_started(rows: list[dict], actor: str, rcon) -> None:
    written = 0
    try:
        with io.open(_audit_path(), "a", encoding="utf-8", newline="\n") as stream:
            for row in rows:
                _write_audit(stream, actor, row, rcon=rcon)
                written += 1
    except OSError:
        for row in rows[written:]:
            row["note"] += "。审计记录写入失败"


async def run_ban_batch(plugin, kind, targets: dict[str, str], commands: list[str], *, actor, rcon,
                        target_is_current) -> dict:
    planned = set(commands)
    results = []
    exhausted = False
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _BATCH_BASE_TIMEOUT + _BATCH_TIMEOUT_PER_TARGET * len(targets)
    lock = _player_action_lock(plugin)
    try:
        async with asyncio.timeout_at(deadline):
            await lock.acquire()
    except TimeoutError:
        exhausted = True
    else:
        try:
            if not target_is_current():
                return {"ok": False, "error": STALE_TARGET_NOTE}
            for name, command in targets.items():
                if loop.time() >= deadline:
                    exhausted = True
                    break
                result = _action_result(_BATCH_UNBAN_ACTIONS[kind], name, command)
                result["batch_kind"] = kind
                budget = asyncio.timeout_at(deadline)
                try:
                    async with budget:
                        await _run_audited_action(plugin, result, actor, rcon, target_is_current=target_is_current,
                                                  batch_planned=command in planned)
                except TimeoutError:
                    if not budget.expired():
                        raise
                    exhausted = True
                    result["note"] = f"{_BATCH_TIMEOUT_NOTE}。{result['note']}"
                results.append(_batch_receipt(result))
                # 到期时也完成本条间隔，下一批仍按顺序进入同一把锁。
                await asyncio.sleep(BATCH_UNBAN_INTERVAL)
                if exhausted:
                    break
        finally:
            lock.release()
    if exhausted:
        unsent = []
        for name, command in list(targets.items())[len(results):]:
            row = _action_result(_BATCH_UNBAN_ACTIONS[kind], name, command)
            row["batch_kind"] = kind
            _batch_not_run(row, f"{_BATCH_TIMEOUT_NOTE}，本条未发送")
            unsent.append(row)
        if unsent:
            _audit_batch_not_started(unsent, actor, rcon)
            results.extend(_batch_receipt(row) for row in unsent)
        return {"ok": True, "results": results, "budget_exhausted": True}
    return {"ok": True, "results": results}
