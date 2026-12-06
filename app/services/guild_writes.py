"""按明确的频道、版块和成员目标发送管理请求。"""

from __future__ import annotations

import base64
import re
from copy import deepcopy
from time import time

from ..core.errors import TencentChannelError
from ..core.permissions import Caller, tool_access
from ..utils.mcp_protocol import redact_token
from ..utils.tool_result import error
from . import account_pages as rows
from . import guild_write_data as data
from .targets import call_read, resolve_channel_id, resolve_guild_id
from .write_common import WriteOperation

SPECS = data.SPECS


def _encoded_name(name: str) -> str:
    try:
        return base64.b64encode(name.encode("utf-8")).decode("ascii")
    except UnicodeEncodeError as exc:
        raise TencentChannelError("名称不是有效的 UTF-8 文本。") from exc


def _member_ids(values: list[str]) -> list[str]:
    members = [rows.uint(value, "tiny_id") for value in values]
    data.distinct(members, "tiny_ids")
    return members


def _role_changes(action: str, changes: list[dict]) -> dict:
    field = "addTinyids" if action == "add" else "removeTinyids"
    details = [
        {
            "roleId": rows.uint(item["role_id"], "role_id"),
            field: _member_ids(item["tiny_ids"]),
        }
        for item in changes
    ]
    data.distinct([item["roleId"] for item in details], "changes.role_id")
    return {"changeDetails": details}


def _guild_edit(action: str, args: dict, guild_id: str) -> dict:
    if action == "number":
        if not re.fullmatch(r"[A-Za-z0-9]{10,14}", args["new_number"]):
            raise TencentChannelError("新频道号必须是 10 至 14 位英文字母或数字。")
        return {"guildId": guild_id, "guildNum": args["new_number"]}
    if action == "join_setting":
        return {"guildId": guild_id, "setting": data.new_join_setting(args)}
    fields, info = {}, {}
    for key, flag, field in (
        ("new_name", "uint32GuildName", "name"),
        ("new_profile", "uint32Profile", "profile"),
    ):
        if key in args:
            fields[flag] = 1
            info[field] = args[key]
    if not fields:
        raise TencentChannelError("修改频道资料需要 new_name 或 new_profile。")
    return {
        "uint64GuildId": guild_id,
        "filter": {"filter": fields},
        "updateInfo": {"guildInfo": info},
    }


async def _channel_edit(
    plugin, caller, op, action: str, args: dict, guild_id: str
) -> dict:
    channel_id = None
    if action != "create":
        channel_id = await resolve_channel_id(plugin, caller, guild_id, args["channel"])
        op.check()
    if action == "delete":
        return {"uint64GuildId": guild_id, "uint64ChannelId": [channel_id]}

    listing = await call_read(
        plugin, caller, "get_guild_channel_list", {"guildIds": [guild_id]}
    )
    op.check()
    if not isinstance(listing, dict) or not listing.get("guildInfoList"):
        raise TencentChannelError("未取得该频道的版块列表，不能检查新名称。")
    names = [row["name"] for row in rows.channels(listing, guild_id)]
    if not all(names):
        raise TencentChannelError("版块列表缺少名称，不能判断是否重名。")
    if args["new_name"] in names:
        raise TencentChannelError("频道内已经有同名版块，请指定其他新名称。")
    encoded = _encoded_name(args["new_name"])
    if action == "create":
        return {
            "uint64GuildId": guild_id,
            "msgChannel": [{"bytesName": encoded, "uint32ChannelType": 7}],
        }
    return {
        "uint64GuildId": guild_id,
        "msgChannel": {"uint64ChannelId": channel_id, "bytesName": encoded},
        "msgChannelFilter": {"uint32IsNeedName": 1},
    }


def _join_mode(value) -> str:
    if type(value) is int:
        mode = data.JOIN_TYPES.get(value)
    elif isinstance(value, str) and value in data.JOIN_TYPES.values():
        mode = value
    elif isinstance(value, str) and len(value) == 1 and value in "1234567":
        mode = data.JOIN_TYPES[int(value)]
    else:
        mode = None
    if mode is None:
        raise TencentChannelError("频道没有返回受支持的加入方式，不能提交加入请求。")
    return mode


def _current_setting(reply, guild_id: str) -> tuple[str, dict]:
    if not isinstance(reply, dict):
        raise TencentChannelError("频道加入设置不是对象。")
    setting = reply.get("setting", reply)
    if not isinstance(setting, dict):
        raise TencentChannelError("无法识别频道的加入设置。")
    for node in (reply, setting):
        if "guildId" in node and rows.uint(node["guildId"], "guildId") != guild_id:
            raise TencentChannelError("加入设置属于其他频道。")
    modes = {
        _join_mode(node[key])
        for node in (reply, setting)
        for key in ("joinType", "joinGuildType")
        if key in node
    }
    if len(modes) != 1:
        raise TencentChannelError("频道的加入方式缺失或不一致。")
    return modes.pop(), setting


def _prompts(setting: dict, mode: str) -> tuple[dict, int]:
    is_quiz = mode == data.QUIZ
    form = rows.object_field(setting, "quiz" if is_quiz else "question")
    prompts = {}
    for item in rows.records(form, "items"):
        text = item.get("question")
        if not isinstance(text, str) or not text.strip() or text in prompts:
            raise TencentChannelError("验证题目为空或重名，无法确定答案对应哪道题。")
        prompt = {"question": text}
        if is_quiz:
            choices = item.get("answers")
            if (
                not isinstance(choices, list)
                or len(choices) < 2
                or not all(isinstance(v, str) and v.strip() for v in choices)
            ):
                raise TencentChannelError("测验没有返回完整的题目选项。")
            data.distinct(choices, "测验选项")
            prompt["choices"] = choices
        prompts[text] = prompt
    minimum = form.get("minAnswerNum", len(prompts)) if is_quiz else len(prompts)
    if type(minimum) is not int or not 1 <= minimum <= len(prompts):
        raise TencentChannelError("频道缺少验证题目或最低答题数无效。")
    return prompts, minimum


async def _join(plugin, caller, op, tool: str, args: dict, guild_id: str) -> dict:
    reply = await call_read(
        plugin, caller, "get_join_guild_setting", {"guildId": guild_id}
    )
    op.check()
    mode, setting = _current_setting(reply, guild_id)
    payload = {"uint64GuildId": guild_id}
    if mode == data.DISABLED:
        raise TencentChannelError("该频道不允许加入。")
    if mode == data.DIRECT:
        if "comment" in args or "answers" in args:
            raise TencentChannelError("该频道当前为直接加入，请不要携带附言或答案。")
    elif mode in (data.AUDIT, data.QUESTION, data.QUESTION_AUDIT):
        prompts = {} if mode == data.AUDIT else _prompts(setting, mode)[0]
        if "comment" not in args or "answers" in args:
            return error(
                "请向用户收集附言或单题答案，并用 comment 提交。",
                need_verification=True,
                questions=list(prompts.values()),
                guild_id=guild_id,
            )
        payload["joinGuildComment"] = args["comment"]
    else:
        prompts, minimum = _prompts(setting, mode)
        submitted = args.get("answers", [])
        answers = {row["question"]: row["answer"] for row in submitted}
        if (
            "comment" in args
            or len(answers) < minimum
            or len(answers) != len(submitted)
            or any(
                q not in prompts
                or (mode == data.QUIZ and a not in prompts[q]["choices"])
                for q, a in answers.items()
            )
        ):
            return error(
                "请向用户收集当前题目的答案，并用 answers 逐题提交。",
                need_verification=True,
                questions=list(prompts.values()),
                min_answers=minimum,
                guild_id=guild_id,
            )
        payload["joinGuildAnswers"] = [
            {"question": q, "answer": answers[q]} for q in prompts if q in answers
        ]
    return await op.send(tool, payload, guild_id=guild_id, action="join")


def _moderate(action: str, args: dict, guild_id: str) -> dict:
    if action == "kick":
        members = _member_ids(args["tiny_ids"])
        payload = {
            "uint64GuildId": guild_id,
            "rptMemberTinyid": members,
            "uint32IsBlacklist": int(args.get("blacklist", False)),
        }
        if "revoke" in args:
            if len(members) != 1:
                raise TencentChannelError("撤回消息只适用于踢出单个成员。")
            payload["revokeOptions"] = {"msgRevokeType": data.REVOKE[args["revoke"]]}
        return payload
    until = int(time()) + args["duration_seconds"] if action == "mute" else 0
    if until >= 2**63:
        raise TencentChannelError("禁言到期时间超出时间戳范围。")
    return {
        "guildId": guild_id,
        "modifyMemberShutUp": {
            "tinyId": rows.uint(args["tiny_id"], "tiny_id"),
            "timeStamp": str(until),
        },
    }


def _role_info(action: str, args: dict, guild_id: str) -> dict:
    name = args["new_name"]
    if sum(1 if c.isascii() else 2 for c in name) > 30:
        raise TencentChannelError("身份组名称不能超过 30 个字符，中文按两个字符计算。")
    payload = {
        "guildId": guild_id,
        "filter": {"name": 1},
        "info": {"name": _encoded_name(name)},
    }
    if action == "update":
        payload["roleId"] = rows.uint(args["role_id"], "role_id")
    return payload


async def dispatch(plugin, caller: Caller, name: str, arguments: dict) -> dict:
    """先按完整动作鉴权，再解析目标并发送一次写请求。"""
    try:
        arguments = deepcopy(arguments)
        route = data.select_action(name, arguments)
        action = arguments["action"]
        payload = (
            _role_changes(action, arguments["changes"])
            if route.tool == "change_role_member"
            else {}
        )
        op = WriteOperation(plugin, caller, tool_access(route.tool, payload))
        guild = arguments["guild"]
        joining = route.tool == "join_guild"
        if joining:
            guild = rows.uint(
                guild.strip().removeprefix("id:"), "加入目标的真实频道 ID"
            )
        guild_id = await resolve_guild_id(plugin, caller, guild, allow_unjoined=joining)
        op.check()
        if joining:
            return await _join(plugin, caller, op, route.tool, arguments, guild_id)
        if name == "txcm_guild_edit":
            payload = _guild_edit(action, arguments, guild_id)
        elif name == "txcm_channel_edit":
            payload = await _channel_edit(
                plugin, caller, op, action, arguments, guild_id
            )
        elif name == "txcm_moderate":
            payload = _moderate(action, arguments, guild_id)
        elif name == "txcm_role" and action in ("create", "update"):
            payload = _role_info(action, arguments, guild_id)
        else:
            payload["guildId"] = guild_id
        return await op.send(route.tool, payload, guild_id=guild_id, action=action)
    except TencentChannelError as exc:
        return error(redact_token(str(exc)))
