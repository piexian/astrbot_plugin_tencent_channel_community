"""解析账号只读结果，保留网关分页位置和本页未展示的条目。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from time import monotonic
from typing import Any

from ..core.errors import TencentChannelError
from ..utils import channel_data
from ..utils.tool_result import make_cursor, page, read_cursor
from .targets import next_value


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Window:
    scope: dict
    limit: int
    upstream: str = ""
    offset: int = 0
    fingerprint: str = ""

    @classmethod
    def open(cls, scope: dict, limit: int, cursor: str | None) -> Window:
        state = read_cursor(cursor, scope=scope)
        if not state:
            return cls(scope, limit)
        upstream, offset, fingerprint = json.loads(state)
        return cls(scope, limit, upstream, offset, fingerprint)

    def finish(self, items: list, *, following: str = "", total=None, **meta) -> dict:
        stop = self.offset + self.limit
        fingerprint = ""
        if self.offset or stop < len(items):
            fingerprint = _digest(_compact([items, following]))
        if self.offset and self.fingerprint != fingerprint:
            raise TencentChannelError("本页内容已经变化，请从首页重新查询。")
        if following and following == self.upstream:
            raise TencentChannelError("上游重复返回当前游标，无法继续分页。")
        state = None
        if stop < len(items):
            state = _compact([self.upstream, stop, fingerprint])
        elif following:
            state = _compact([following, 0, ""])
        return page(
            items[self.offset : stop],
            total=total,
            next=make_cursor(state, scope=self.scope),
            **meta,
        )


_SCHEMA_CHUNK = 4000
_SCHEMA_SNAPSHOT_LIMIT = 8
_SCHEMA_SNAPSHOT_MAX_CHARS = 128 * 1024
_SCHEMA_SNAPSHOT_TTL = 15 * 60
_SCHEMA_CURSOR_SCOPE = {"tool": "txcm_introspect", "kind": "schema"}


def schema_page(snapshots: dict, name: str, tool: dict) -> dict:
    schema = object_field(tool, "inputSchema", allow_empty=True)
    text = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= _SCHEMA_CHUNK:
        return page([{"name": name, "inputSchema": schema}], total=1)
    if len(text) > _SCHEMA_SNAPSHOT_MAX_CHARS:
        raise TencentChannelError(
            f"inputSchema 超过单份快照上限 {_SCHEMA_SNAPSHOT_MAX_CHARS} 字符，无法分段保存。"
        )
    digest = _digest(text)
    now = monotonic()
    for key, (expires, _) in list(snapshots.items()):
        if expires <= now:
            del snapshots[key]
    if digest not in snapshots:
        if len(snapshots) >= _SCHEMA_SNAPSHOT_LIMIT:
            del snapshots[next(iter(snapshots))]
        snapshots[digest] = (now + _SCHEMA_SNAPSHOT_TTL, text)
    return _schema_fragment(name, digest, snapshots[digest], 0)


def schema_continuation(snapshots: dict, name: str, cursor: str) -> dict:
    saved_name, digest, expires, offset = json.loads(
        read_cursor(cursor, scope=_SCHEMA_CURSOR_SCOPE)
    )
    if saved_name != name:
        raise TencentChannelError("此游标不属于所查询的工具，请从首页重新查询。")
    snapshot = snapshots.get(digest)
    if snapshot is not None and monotonic() >= snapshot[0]:
        del snapshots[digest]
        snapshot = None
    if snapshot is None or snapshot[0] != expires:
        raise TencentChannelError(
            "schema 快照已过期或被淘汰，请不带 cursor 从首页重新查询。"
        )
    return _schema_fragment(name, digest, snapshot, offset)


def _schema_fragment(
    name: str, digest: str, snapshot: tuple[float, str], offset: int
) -> dict:
    expires, text = snapshot
    stop = offset + _SCHEMA_CHUNK
    # 同一份内容失效后重新保存时，旧游标不能接到新快照上。
    state = _compact([name, digest, expires, stop]) if stop < len(text) else None
    return page(
        [{"offset": offset, "fragment": text[offset:stop]}],
        total=(len(text) + _SCHEMA_CHUNK - 1) // _SCHEMA_CHUNK,
        next=make_cursor(state, scope=_SCHEMA_CURSOR_SCOPE),
        name=name,
        schema_chars=len(text),
        format="json_fragments",
        note="保持 tool_name 不变，把 next 作为 cursor 续读；依次拼接 fragment 即为完整 inputSchema JSON。",
    )


def object_field(node: dict, key: str, *, allow_empty: bool = False) -> dict:
    value = node.get(key)
    if not isinstance(value, dict) or (not value and not allow_empty):
        raise TencentChannelError(f"上游缺少有效的 {key} 对象。")
    return value


def records(node: dict, key: str) -> list[dict]:
    value = node.get(key)
    if not isinstance(value, list):
        raise TencentChannelError(f"上游没有返回 {key} 列表。")
    if any(not isinstance(row, dict) or not row for row in value):
        raise TencentChannelError(f"{key} 含有无法识别的条目。")
    return value


def uint(value: Any, key: str, *, zero: bool = False) -> str:
    if type(value) not in (int, str):
        raise TencentChannelError(f"{key} 需要有效的十进制整数。")
    text = str(value)
    if (
        not text.isascii()
        or not text.isdecimal()
        or len(text) > 20
        or (text.startswith("0") and text != "0")
        or not (0 if zero else 1) <= int(text) < 2**64
    ):
        raise TencentChannelError(f"{key} 超出范围或不是有效的十进制整数。")
    return text


def guilds(data: dict, scope: str) -> list[dict]:
    keys = [
        k for k in ("msgRspSortGuilds", "rptMsgGuildInfos", "guildInfos") if k in data
    ]
    if len(keys) != 1:
        raise TencentChannelError("上游没有返回唯一可识别的已加入频道列表。")
    key = keys[0]
    result = []
    for row in records(data, key):
        guild = channel_data.normalize_guild(row)
        guild["guild_id"] = uint(guild["guild_id"], "guild_id")
        info = row.get("msgGuildInfo", row.get("guildInfo", row))
        if not isinstance(info, dict):
            raise TencentChannelError("频道资料不是对象。")
        count = info.get("uint32MemberNum", info.get("memberNum"))
        guild["member_count"] = (
            int(uint(count, "memberNum", zero=True)) if count is not None else None
        )
        user = row.get("guildUserInfo", {})
        if not isinstance(user, dict):
            raise TencentChannelError("频道的 guildUserInfo 不是对象。")
        role = user.get("uint32Role", row.get("uint32Role"))
        category = {"0": "joined", "1": "managed", "2": "created"}.get(str(role))
        if scope != "all" and category is None:
            raise TencentChannelError("缺少可识别的频道角色，无法按范围筛选。")
        if scope == "all" or category == scope:
            guild.update(role=role, category=category)
            result.append(guild)
    return result


def guild_details(data: dict, guild_id: str) -> dict:
    rows = records(data, "rspGuildInfo")
    if len(rows) != 1:
        raise TencentChannelError("未返回所请求频道的唯一资料。")
    row = rows[0]
    info = object_field(row, "msgGuildInfo")
    guild = channel_data.normalize_guild(row)
    if guild["guild_id"] and uint(guild["guild_id"], "guild_id") != guild_id:
        raise TencentChannelError("上游返回的频道 ID 与请求不符。")
    return {
        "guild_id": guild_id,
        "name": guild["name"],
        "guild_number": guild["guild_number"],
        "profile": channel_data.decode_bytes_text(info.get("bytesProfile", "")),
        "info": info,
    }


def channels(data: dict, guild_id: str) -> list[dict]:
    result = []
    for group in records(data, "guildInfoList"):
        if "guildId" in group and uint(group["guildId"], "guildId") != guild_id:
            raise TencentChannelError("上游返回了其他频道的版块。")
        for row in records(group, "channelList"):
            channel = channel_data.normalize_channel(row)
            channel["channel_id"] = uint(channel["channel_id"], "channel_id")
            result.append({"guild_id": guild_id, **channel})
    return result


def member(row: dict) -> dict:
    tiny_id = next(
        (row[k] for k in ("uint64Tinyid", "tinyId", "tinyid") if k in row), None
    )
    result = {**row, "tiny_id": uint(tiny_id, "tiny_id")}
    for key, label in (
        ("bytesMemberName", "member_name"),
        ("bytesNickName", "nickname"),
    ):
        if key in row:
            result[label] = channel_data.decode_bytes_text(row[key])
    return result


def user_profile(data: dict, target: str | None) -> dict:
    info = object_field(data, "msgUserInfo") if "msgUserInfo" in data else data
    fields = {
        "nickname": ("bytesNickName", "nickName"),
        "member_name": ("bytesMemberName", "memberName"),
        "country": ("bytesCountry", "country"),
        "province": ("bytesProvince", "province"),
        "city": ("bytesCity", "city"),
        "gender": ("uint32Gender", "gender"),
        "is_guild_author": ("uint32IsGuildAuthor", "isGuildAuthor"),
    }
    result = {}
    for field, keys in fields.items():
        for key in keys:
            if key in info:
                value = info[key]
                result[field] = (
                    channel_data.decode_bytes_text(value)
                    if key.startswith("bytes")
                    else value
                )
                break
    for key in ("uint64Tinyid", "tinyId", "tinyid"):
        if key in info:
            result["tiny_id"] = uint(info[key], key)
            if target is not None and result["tiny_id"] != target:
                raise TencentChannelError("上游返回的成员 ID 与请求不符。")
            break
    if not result:
        raise TencentChannelError("上游没有返回可识别的成员资料。")
    return result


def member_list(data: dict) -> list[dict]:
    result = []
    if "roleMemberList" in data:
        for group in records(data, "roleMemberList"):
            role = {k: v for k, v in group.items() if k != "rptMemberList"}
            for row in records(group, "rptMemberList"):
                result.append({**member(row), "role_group": role})
    for key in ("rptMsgRobotList", "rptMsgNormalMemberList"):
        if key in data:
            result.extend({**member(row), "group": key} for row in records(data, key))
    if not any(
        key in data
        for key in ("roleMemberList", "rptMsgRobotList", "rptMsgNormalMemberList")
    ):
        raise TencentChannelError("上游没有返回可识别的成员分组列表。")
    return result


def member_position(data: dict) -> str:
    if not next_value({**data, "position": "present"}, "position"):
        return ""
    if data.get("bytesTransBuf"):
        raise TencentChannelError(
            "成员续页需要 bytesTransBuf，但网关 inputSchema 未声明该入参。"
        )
    index = uint(
        data.get("uint64NextIndex", data.get("nextIndex", 0)), "nextIndex", zero=True
    )
    role = (
        uint(data["nextRoleIdIndex"], "nextRoleIdIndex", zero=True)
        if "nextRoleIdIndex" in data
        else ""
    )
    if index != "0" or role not in ("", "0", "1"):
        return _compact([index, role])
    return next_value(data)


def sessions(data: dict) -> list[dict]:
    result = []
    for row in records(data, "rptMyDirectMessageInfo"):
        session = {
            "guild_id": uint(row.get("guildId"), "guildId"),
            "channel_id": uint(row.get("channelId"), "channelId"),
        }
        if "lastestMsgSeq" in row:
            latest = object_field(row, "lastestMsgSeq")
            if "uint64Seq" in latest:
                session["latest_seq"] = uint(
                    latest["uint64Seq"], "uint64Seq", zero=True
                )
            if "uint64Time" in latest:
                session["latest_time"] = latest["uint64Time"]
        result.append(session)
    return result
