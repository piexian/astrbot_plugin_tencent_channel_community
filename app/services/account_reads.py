"""频道、成员、通知、私信及网关元信息的只读适配。"""

from __future__ import annotations

import json

from ..core.constants import DEFAULT_GUILD_LIST_ARGUMENTS, PLUGIN_VERSION, SKILL_VERSION
from ..core.errors import TencentChannelError
from ..core.permissions import Access, Caller
from ..models.cli_reference import CLI_COMMANDS
from ..utils.mcp_protocol import normalize_tool_name, redact_token
from ..utils.tool_result import account_scope, error, page
from . import account_pages as rows
from .targets import call_read, next_value, resolve_guild_id

_LIST = ("limit", "cursor")
_FIELDS = {
    "txcm_guild": {
        "list": ("scope", *_LIST),
        "info": ("guild",),
        "channels": ("guild", *_LIST),
        "join_setting": ("guild",),
    },
    "txcm_members": {
        "list": ("guild", "scope", "tiny_ids", *_LIST),
        "search": ("guild", "keyword", *_LIST),
        "info": ("guild", "tiny_id"),
    },
    "txcm_notice": {
        "interactions": ("guild", *_LIST),
        "system": _LIST,
        "digest": _LIST,
    },
    "txcm_message": {
        "sessions": _LIST,
        "history": ("guild_id", "channel_id", "begin_seq", "end_seq", *_LIST),
    },
    "txcm_introspect": {
        "status": (),
        "tools": ("query", *_LIST),
        "schema": ("tool_name", "cursor"),
        "cli": ("query", *_LIST),
        "map": ("command",),
        "endpoints": ("topic", *_LIST),
    },
}


def _string(description: str, **extra) -> dict:
    return {"type": "string", "description": description, **extra}


_PARAMS = {
    "guild": _string("已加入频道的真实 ID、展示号或完整名称。"),
    "tiny_id": _string("目标成员的十进制 Tiny ID；不填表示当前账号。"),
    "tiny_ids": {
        "type": "array",
        "items": {"type": "string"},
        "minItems": 1,
        "description": "specified 范围必填的成员 Tiny ID 列表。",
    },
    "keyword": _string("要在指定频道内搜索的成员昵称。"),
    "guild_id": _string("私信会话返回的 guild_id，不是发私信时的来源频道。"),
    "channel_id": _string("同一私信会话返回的 channel_id。"),
    "begin_seq": _string("漫游窗口的起始消息序号，用十进制字符串传入。"),
    "end_seq": _string("漫游窗口的结束消息序号，不小于 begin_seq。"),
    "limit": {
        "type": "integer",
        "minimum": 1,
        "maximum": 100,
        "default": 20,
        "description": "本页最多返回几条；有网关数量入参时也用作请求数量。",
    },
    "cursor": _string("上次相同查询返回的 next；首次省略，其余参数保持不变。"),
    "query": _string("按名称或描述筛选，CLI 也可按工具、分组、风险和说明筛选。"),
    "tool_name": _string("kind=schema 必填的 MCP 工具名；大 schema 用 cursor 续读。"),
    "command": _string("kind=map 必填，例如 manage.get-guild-info。"),
    "topic": _string("端点主题；省略时列出所有主题。"),
}


def _spec(name: str, description: str, scope: dict | None = None) -> dict:
    selector = "kind" if name == "txcm_introspect" else "action"
    actions = _FIELDS[name]
    properties = {selector: _string("选择查询方式。", enum=list(actions))}
    for fields in actions.values():
        for field in fields:
            properties[field] = scope if field == "scope" else _PARAMS[field]
    return {
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": [selector],
            "additionalProperties": False,
        },
    }


SPECS = {
    "txcm_guild": _spec(
        "txcm_guild",
        "列出已加入的频道；查资料、版块或加入设置时必须指定 guild。",
        _string(
            "频道列表范围：全部、我创建的、我管理的或我是普通成员的。",
            enum=["all", "created", "managed", "joined"],
            default="all",
        ),
    ),
    "txcm_members": _spec(
        "txcm_members",
        "在 guild 内列出或按 keyword 搜索成员；info 可用 guild 和 tiny_id 查询频道内或全局资料。",
        _string(
            "成员列表范围；specified 还须提供 tiny_ids。",
            enum=["all", "admin", "specified"],
            default="all",
        ),
    ),
    "txcm_notice": _spec(
        "txcm_notice",
        "管理员读取互动、系统通知或摘要。仅 interactions 支持按频道筛选；system 只查最近的 limit 条。",
    ),
    "txcm_message": _spec(
        "txcm_message",
        "管理员查看私信会话。history 必须指定会话的 guild_id、channel_id、begin_seq 和 end_seq。",
    ),
    "txcm_introspect": _spec(
        "txcm_introspect",
        "查看公共状态、工具、完整 schema、CLI 命令、映射或端点说明。长 schema 可用 next 逐段读完。",
    ),
}


def _arguments(name: str, arguments: dict) -> tuple[str, dict]:
    if name not in SPECS or not isinstance(arguments, dict):
        raise TencentChannelError("未知工具或参数不是 JSON 对象。")
    selector = "kind" if name == "txcm_introspect" else "action"
    action = arguments.get(selector)
    if not isinstance(action, str) or action not in _FIELDS[name]:
        raise TencentChannelError(
            f"{name} 不支持此 {selector}，可选：{', '.join(_FIELDS[name])}。"
        )
    options = dict(arguments)
    del options[selector]
    if extra := options.keys() - _FIELDS[name][action]:
        raise TencentChannelError(f"{action} 不支持参数：{', '.join(sorted(extra))}。")
    for key, value in options.items():
        if key == "limit":
            if type(value) is not int or not 1 <= value <= 100:
                raise TencentChannelError("limit 必须是 1 到 100 的整数。")
        elif key == "tiny_ids":
            if (
                not isinstance(value, list)
                or not value
                or not all(isinstance(v, str) for v in value)
            ):
                raise TencentChannelError("tiny_ids 需要非空的 Tiny ID 字符串列表。")
            options[key] = [rows.uint(v, key) for v in value]
        elif not isinstance(value, str) or (
            not value.strip() and key not in ("cursor", "query", "topic")
        ):
            raise TencentChannelError(f"{key} 需要有效的字符串。")
        elif (
            key == "scope"
            and value not in SPECS[name]["parameters"]["properties"][key]["enum"]
        ):
            raise TencentChannelError("不支持该列表范围 scope。")
        elif key != "cursor":
            options[key] = value.strip()
    if name == "txcm_members":
        if action == "search":
            _need(options, "keyword")
        if (options.get("scope") == "specified") != ("tiny_ids" in options):
            raise TencentChannelError(
                "scope=specified 必须提供 tiny_ids，其他范围不能带 tiny_ids。"
            )
        if "tiny_id" in options:
            options["tiny_id"] = rows.uint(options["tiny_id"], "tiny_id")
    return action, options


def _need(options: dict, key: str) -> str:
    if key not in options:
        raise TencentChannelError(f"缺少必要参数 {key}。")
    return options[key]


async def _read(plugin, caller: Caller, name: str, arguments: dict) -> dict:
    data = await call_read(plugin, caller, name, arguments)
    if not isinstance(data, dict):
        raise TencentChannelError(f"{name} 未返回可识别的业务对象。")
    return data


async def _guild(plugin, caller, action, options, window, guild_id):
    if action == "list":
        data = await _read(
            plugin,
            caller,
            "get_my_join_guild_info",
            {**DEFAULT_GUILD_LIST_ARGUMENTS, "bytesCookie": window.upstream},
        )
        scope = options.get("scope", "all")
        return window.finish(
            rows.guilds(data, scope),
            following=next_value(data, "bytesCookie", "cookie"),
            scope=scope,
        )
    if action == "channels":
        data = await _read(
            plugin, caller, "get_guild_channel_list", {"guildIds": [guild_id]}
        )
        return window.finish(rows.channels(data, guild_id))
    if action == "info":
        fields = {
            **DEFAULT_GUILD_LIST_ARGUMENTS["filter"]["filter"],
            "uint32VistorInteractionAllSwitch": 1,
        }
        data = await _read(
            plugin,
            caller,
            "get_guild_info",
            {"filter": {"info": fields}, "reqGuildInfos": [{"guildId": guild_id}]},
        )
        return page([rows.guild_details(data, guild_id)])
    data = await _read(plugin, caller, "get_join_guild_setting", {"guildId": guild_id})
    if "setting" in data:
        setting = rows.object_field(data, "setting")
    elif "joinGuildType" in data:
        setting = {
            k: data[k] for k in ("joinGuildType", "question", "quiz") if k in data
        }
    else:
        raise TencentChannelError("上游没有返回可识别的加入设置。")
    return page([{"guild_id": guild_id, "setting": setting}])


async def _members(plugin, caller, action, options, window, guild_id):
    if action == "info":
        fields = dict.fromkeys(
            (
                "uint32NickName",
                "uint32Gender",
                "uint32Country",
                "uint32Province",
                "uint32City",
                "uint32IsGuildAuthor",
            ),
            1,
        )
        params = {"msgFilter": fields}
        if guild_id:
            fields["uint32MemberName"] = 1
            params["guildId"] = guild_id
        if "tiny_id" in options:
            params["uint64MemberTinyid"] = options["tiny_id"]
        data = await _read(plugin, caller, "get_user_info", params)
        return page(
            [rows.user_profile(data, options.get("tiny_id"))],
            guild_id=guild_id or None,
            target=options.get("tiny_id", "self"),
        )
    if action == "search":
        params = {
            "guildId": guild_id,
            "keyword": options["keyword"],
            "num": window.limit,
            "pos": window.upstream or "0",
            "fillOption": {"avatar": True},
            "sourceId": "ALL_MEMBER_LIST",
        }
        data = await _read(plugin, caller, "guild_member_search", params)
        items = [rows.member(row) for row in rows.records(data, "rptMemberList")]
        pos = data.get("nextPos")
        pos = rows.uint(pos, "nextPos", zero=True) if pos not in (None, "") else "0"
        following = next_value(
            {**data, "nextPos": "" if pos == "0" else pos}, "nextPos"
        )
        return window.finish(
            items, following=following, member_num=data.get("memberNum")
        )

    scope = options.get("scope", "all")
    params = {
        "uint64GuildId": guild_id,
        "uint32GetType": {
            "all": "GET_ALL",
            "admin": "GET_ADMIN",
            "specified": "GET_SPEC_MEMBER",
        }[scope],
        "uint32GetNum": window.limit,
        "uint32SortType": "ROLE_AND_JOIN_TIME",
        "msgMemberInfoFilter": dict.fromkeys(
            (
                "uint32NeedMemberName",
                "uint32NeedNickName",
                "uint32NeedRole",
                "uint32NeedType",
                "uint32NeedJoinTime",
            ),
            1,
        ),
    }
    if "tiny_ids" in options:
        params["uint64TinyidList"] = options["tiny_ids"]
    if window.upstream:
        index, role = json.loads(window.upstream)
        params["uint64StartIndex"] = index
        if role:
            params["roleIdIndex"] = role
    else:
        params["roleIdIndex"] = "2"
    data = await _read(plugin, caller, "get_guild_member_list", params)
    items = rows.member_list(data)
    if scope == "specified" and any(
        item["tiny_id"] not in options["tiny_ids"] for item in items
    ):
        raise TencentChannelError("上游返回了指定范围以外的成员。")
    try:
        following = rows.member_position(data)
    except TencentChannelError as exc:
        partial = window.finish(items, scope=scope)
        return {**partial, "ok": False, "error": str(exc), "partial": True}
    return window.finish(items, following=following, scope=scope)


async def _notice(plugin, caller, action, window, guild_id):
    if action == "interactions":
        params = {"pageNum": window.limit}
        if guild_id:
            params["guildID"] = guild_id
        if window.upstream:
            params["attachInfo"] = window.upstream
        data = await _read(plugin, caller, "get_interact_notice", params)
        return window.finish(
            rows.records(data, "notices"), following=next_value(data, "attachInfo")
        )
    if action == "system":
        data = await _read(plugin, caller, "get_notice_list", {"limit": window.limit})
        return window.finish(rows.records(data, "noticeList"))
    data = await _read(plugin, caller, "query_user_guild_digest", {})
    return window.finish(
        rows.records(data, "datas"), next_call_timestamp=data.get("nextCallTimeStamp")
    )


async def _message(plugin, caller, action, options, window):
    if action == "sessions":
        data = await _read(plugin, caller, "query_normal_dm_list", {})
        return window.finish(rows.sessions(data))
    guild_id = rows.uint(_need(options, "guild_id"), "guild_id")
    channel_id = rows.uint(_need(options, "channel_id"), "channel_id")
    begin = rows.uint(_need(options, "begin_seq"), "begin_seq", zero=True)
    end = rows.uint(_need(options, "end_seq"), "end_seq", zero=True)
    if int(begin) > int(end):
        raise TencentChannelError("begin_seq 不能大于 end_seq。")
    params = {
        "guildId": guild_id,
        "channelId": channel_id,
        "beginSeq": begin,
        "endSeq": end,
    }
    data = await _read(
        plugin,
        caller,
        "query_guild_channel_msg",
        {"directMessageFlag": 1, "guildChannelParam": params},
    )
    messages = rows.object_field(data, "guildChannelMsg")
    return window.finish(rows.records(messages, "msgs"))


def _matching(items: list[dict], query: str) -> list[dict]:
    keyword = query.casefold()
    return [
        row for row in items if any(keyword in str(v).casefold() for v in row.values())
    ]


async def _introspect(plugin, kind, options):
    if kind == "map":
        return page([plugin._cli_mapping_payload(_need(options, "command"))], total=1)
    if kind == "schema":
        tool_name = normalize_tool_name(_need(options, "tool_name"))
        if cursor := options.get("cursor"):
            return rows.schema_continuation(plugin._schema_snapshots, tool_name, cursor)
    if kind in ("tools", "schema", "status"):
        tools = await plugin._list_mcp_tools()
        if not tools or any(
            not isinstance(t, dict)
            or not isinstance(t.get("name"), str)
            or not t["name"]
            for t in tools
        ):
            raise TencentChannelError("网关没有返回有效的工具目录。")
        if kind == "schema":
            for tool in tools:
                if normalize_tool_name(tool["name"]) == tool_name:
                    return rows.schema_page(plugin._schema_snapshots, tool_name, tool)
            raise TencentChannelError(f"未找到 MCP 工具：{tool_name}。")
        if kind == "status":
            return page(
                [
                    {
                        "plugin_version": PLUGIN_VERSION,
                        "skill_version": SKILL_VERSION,
                        "tool_count": len(tools),
                        "cli_command_count": len(CLI_COMMANDS),
                        "write_tools_enabled": plugin._cfg("enable_write_tools")
                        is True,
                        "high_risk_tools_enabled": plugin._cfg("enable_high_risk_tools")
                        is True,
                    }
                ],
                total=1,
            )
        items = [
            {"name": t["name"], "description": t.get("description", "")} for t in tools
        ]
    elif kind == "cli":
        items = [{"command": k, **v} for k, v in CLI_COMMANDS.items()]
    else:
        items = [
            {"topic": k, **v}
            for k, v in plugin._endpoint_payload(options.get("topic", "")).items()
        ]
    items = _matching(items, options.get("query", ""))
    window = _window(plugin, None, "txcm_introspect", kind, options)
    return window.finish(items, total=len(items))


def _window(
    plugin, caller: Caller | None, name: str, action: str, options: dict, **context
) -> rows.Window:
    query = {key: value for key, value in options.items() if key != "cursor"}
    scope = {"tool": name, "action": action, "query": query, **context}
    if caller is not None:
        scope = account_scope(plugin, caller, scope)
    return rows.Window.open(scope, options.get("limit", 20), options.get("cursor"))


async def dispatch(plugin, caller: Caller, name: str, arguments: dict) -> dict:
    """根据本次宿主身份执行只读动作，返回统一分页结果。"""
    try:
        action, options = _arguments(name, arguments)
        if name == "txcm_introspect":
            return await _introspect(plugin, action, options)
        if not isinstance(caller, Caller):
            raise TencentChannelError("缺少可信的调用者身份。")
        private = name in ("txcm_notice", "txcm_message")
        caller.require(
            Access.ADMIN_ONLY if private else Access.ACCOUNT_READ, plugin._cfg
        )
        guild_id = ""
        if (
            "guild" in options
            or (name == "txcm_guild" and action != "list")
            or (name == "txcm_members" and action != "info")
        ):
            guild_id = await resolve_guild_id(plugin, caller, _need(options, "guild"))
        window = _window(plugin, caller, name, action, options, guild_id=guild_id)
        if name == "txcm_guild":
            return await _guild(plugin, caller, action, options, window, guild_id)
        if name == "txcm_members":
            return await _members(plugin, caller, action, options, window, guild_id)
        if name == "txcm_notice":
            return await _notice(plugin, caller, action, window, guild_id)
        return await _message(plugin, caller, action, options, window)
    except TencentChannelError as exc:
        return error(redact_token(str(exc)))
