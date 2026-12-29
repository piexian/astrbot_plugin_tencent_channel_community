"""把频道和版块的精确引用解析为网关 ID。"""

from __future__ import annotations

from typing import Any

from ..core.constants import DEFAULT_GUILD_LIST_ARGUMENTS
from ..core.errors import TencentChannelError
from ..utils import channel_data


async def call_read(plugin, caller, name: str, arguments: dict) -> dict | list:
    """从统一授权出口读取业务数据，拒绝只有传输成功的错误响应。"""
    result = await plugin.call_mcp_tool(name, arguments, caller=caller)
    payload = result.get("structured")
    if payload is None:
        payload = result.get("message")
    if payload is None:
        payload = result.get("raw", {}).get("structuredContent")
    meta = (result.get("raw", {}).get("_meta") or {}).get("AdditionalFields") or {}
    codes = [result.get("code"), meta.get("retCode")]
    if isinstance(payload, dict):
        codes.extend((payload.get("retCode"), payload.get("code")))
    for code in codes:
        if code not in (None, 0, "0"):
            detail = meta.get("errMsg") or (
                payload.get("errMsg") if isinstance(payload, dict) else payload
            )
            raise TencentChannelError(
                f"{name} 返回业务错误 {code}：{detail or '无详细信息'}", {"code": code}
            )
    if not isinstance(payload, (dict, list)):
        raise TencentChannelError(f"{name} 没有返回可识别的业务数据。")
    return payload


def next_value(data: dict, *keys: str) -> str:
    """只读取本页顶层的续页字段，不借用条目或子列表的游标。"""
    flags = []
    for key in ("isEnd", "isFinish", "feedIsEnd", "hasMore"):
        value = data.get(key)
        if value is None:
            continue
        if value not in (0, 1, "0", "1"):
            raise TencentChannelError(f"上游分页标记 {key} 无效。")
        flag = value in (True, "1")
        flags.append(flag if key == "hasMore" else not flag)
    if True in flags and False in flags:
        raise TencentChannelError("上游分页标记互相矛盾。")
    if False in flags:
        return ""
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            if not isinstance(value, str):
                raise TencentChannelError(f"上游分页字段 {key} 不是字符串。")
            return value
    if True in flags:
        raise TencentChannelError("上游声明还有下一页，但没有返回续页游标。")
    return ""


def _reference(value: Any) -> tuple[str, str]:
    if not isinstance(value, str) or not value.strip():
        raise TencentChannelError("需要明确的频道或版块引用。")
    ref = value.strip()
    kind, sep, key = ref.partition(":")
    if sep and kind in ("id", "number", "name"):
        if not key.strip():
            raise TencentChannelError("引用不能为空。")
        return kind, key.strip()
    return "", ref


def _is_id(value: str) -> bool:
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isdecimal()
        and not value.startswith("0")
        and len(value) <= 20
        and int(value) < 2**64
    )


def _unique(ids: set[str], ref: str, kind: str) -> str:
    if len(ids) > 1:
        raise TencentChannelError(f"{kind}引用「{ref}」不唯一，请指定真实 ID。")
    if not ids:
        raise TencentChannelError(f"没有找到{kind}「{ref}」。")
    return ids.pop()


async def resolve_guild_id(
    plugin, caller, guild: str, *, allow_unjoined: bool = False
) -> str:
    """匹配已加入频道；允许加入时裸数字和 id: 是真实 ID，展示号可用 number: 指定。"""
    kind, ref = _reference(guild)
    if kind == "id" and not _is_id(ref):
        raise TencentChannelError("频道 ID 必须是有效的正整数。")
    if allow_unjoined and kind in ("", "id") and _is_id(ref):
        return ref
    matches: set[str] = set()
    cookie = ""
    seen = set()
    while cookie not in seen:
        seen.add(cookie)
        data = await call_read(
            plugin,
            caller,
            "get_my_join_guild_info",
            {**DEFAULT_GUILD_LIST_ARGUMENTS, "bytesCookie": cookie},
        )
        rows = channel_data.extract_guilds(data)
        if (
            not rows
            and isinstance(data, dict)
            and not any(
                isinstance(data.get(k), list)
                for k in (
                    "guilds",
                    "msgRspSortGuilds",
                    "rptMsgGuildInfos",
                    "guildInfos",
                )
            )
        ):
            raise TencentChannelError("上游没有返回可识别的已加入频道列表。")
        for raw in rows:
            row = channel_data.normalize_guild(raw)
            fields = {
                "id": row["guild_id"],
                "number": row["guild_number"],
                "name": row["name"],
            }
            if ref in ([fields[kind]] if kind else fields.values()) and _is_id(
                row["guild_id"]
            ):
                matches.add(row["guild_id"])
        cookie = (
            next_value(data, "bytesCookie", "cookie") if isinstance(data, dict) else ""
        )
        if not cookie:
            return _unique(matches, ref, "频道")
        if len(seen) >= 100:
            raise TencentChannelError("频道列表未查完，无法确定引用是否唯一。")
    if kind == "id" and matches == {ref}:
        return ref
    raise TencentChannelError("频道列表重复返回相同游标，无法确认目标。")


async def resolve_channel_id(plugin, caller, guild_id: str, channel: str) -> str:
    """在指定频道内按版块 ID 或完整名称匹配，重名不选第一个。"""
    kind, ref = _reference(channel)
    if not _is_id(guild_id) or kind == "number" or (kind == "id" and not _is_id(ref)):
        raise TencentChannelError("需要有效的频道 ID 和版块 ID 或名称。")
    data = await call_read(
        plugin, caller, "get_guild_channel_list", {"guildIds": [guild_id]}
    )
    if isinstance(data, dict) and "guildInfoList" in data:
        groups = data["guildInfoList"]
        if not isinstance(groups, list) or any(
            not isinstance(group, dict) for group in groups
        ):
            raise TencentChannelError("上游频道版块列表格式异常。")
        data = [
            group for group in groups if str(group.get("guildId", guild_id)) == guild_id
        ]
    matches = set()
    for raw in channel_data.extract_channels(data):
        row = channel_data.normalize_channel(raw)
        channel_id, name = row["channel_id"], row["name"]
        if _is_id(channel_id) and (
            (kind != "name" and channel_id == ref) or (kind != "id" and name == ref)
        ):
            matches.add(channel_id)
    return _unique(matches, ref, "版块")
