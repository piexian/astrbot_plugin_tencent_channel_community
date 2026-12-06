"""通知已读、入群申请、频道私信和账号本人通知的写适配。"""

from __future__ import annotations

from ..core.errors import TencentChannelError
from ..core.permissions import Access, Caller
from ..utils.tool_result import error
from .account_pages import uint
from .write_common import WriteOperation

_BUSINESS_TYPES = (
    "sign_in",
    "schedule",
    "schedule_begin",
    "top_feeds",
    "manage",
    "new_voice",
    "new_live",
    "voice",
    "live",
    "vistor_interaction_notify",
    "member_interaction_notify",
    "commodity_interaction_notify",
    "feed_square",
    "guild_assistant",
    "account",
    "new_feed",
    "new_top_feeds",
    "sys_prompt",
    "essence_feed",
    "essence_feed_push",
    "platform_push",
    "package_push",
    "agent_push",
    "vistor_comment_interaction",
    "vistor_dolike_interaction",
    "member_comment_interaction",
    "member_dolike_interaction",
    "community_follow",
    "author_dolike_interaction",
    "author_commen_interaction",
    "author_assistant",
    "agg_author_interaction",
    "author_emoji_and_collect",
    "vistor_dolike_interaction_new",
    "vistor_comment_interaction_new",
)

_ACTIONS = {
    "txcm_notice": {
        "mark_read": ("scope", "business_type", "read_timestamp_ms", "guild_id"),
        "deal": ("notice_id", "decision"),
    },
    "txcm_message": {
        "send": ("source_guild_id", "peer_tiny_id", "text"),
        "notify_self": ("text",),
    },
}


def _string(description: str, choices=()) -> dict:
    field = {"type": "string", "description": description}
    if choices:
        field["enum"] = list(choices)
    return field


_FIELDS = {
    "scope": _string("明确上报单个频道或全频道范围。", ("guild", "global")),
    "business_type": _string(
        "取摘要的 businessType，去掉 BUSINESS_TYPE_ 并转成小写。", _BUSINESS_TYPES
    ),
    "read_timestamp_ms": _string("来自目标摘要的毫秒时间戳，正整数十进制字符串。"),
    "guild_id": _string("scope=guild 时必填的真实频道 ID；global 时省略。"),
    "notice_id": _string("系统通知返回的原始 noticeId，不是 CLI 的本地编号。"),
    "decision": _string("同意或拒绝该申请。", ("agree", "refuse")),
    "source_guild_id": _string("发件人所在的来源频道真实 ID，不是私信会话 ID。"),
    "peer_tiny_id": _string("唯一收件人的频道 Tiny ID，不接受昵称或收件人列表。"),
    "text": _string("要发送的非空正文。"),
}


def _spec(name: str, description: str) -> dict:
    actions = _ACTIONS[name]
    properties = {"action": _string("要执行的写操作。", actions)}
    for keys in actions.values():
        properties.update((key, _FIELDS[key]) for key in keys)
    return {
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": ["action"],
            "additionalProperties": False,
        },
    }


SPECS = {
    "txcm_notice": _spec(
        "txcm_notice",
        "管理员将指定业务摘要标为已读，不另发已读推送；处理指定申请还须开启高风险写入。",
    ),
    "txcm_message": _spec(
        "txcm_message",
        "发送一条频道私信需指定来源频道、收件人和正文；notify_self 仅管理员可向当前账号本人发送通知。",
    ),
}


def _text(args: dict, key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TencentChannelError(f"{key} 需要非空字符串。")
    return value


async def dispatch(plugin, caller: Caller, name: str, arguments: dict) -> dict:
    try:
        actions = _ACTIONS.get(name, {})
        if not isinstance(arguments, dict):
            raise TencentChannelError("参数必须是对象。")
        action = _text(arguments, "action")
        if action not in actions or arguments.keys() - {"action", *actions[action]}:
            raise TencentChannelError("不支持该写操作或含有与当前动作不符的参数。")
        op = WriteOperation(
            plugin, caller, Access.HIGH_RISK if action == "deal" else Access.WRITE
        )
        if action in ("mark_read", "notify_self"):
            caller.require(Access.ADMIN_ONLY, plugin._cfg)
        if action == "deal":
            notice_id, decision = (
                _text(arguments, "notice_id"),
                _text(arguments, "decision"),
            )
            if (
                notice_id != notice_id.strip()
                or notice_id.startswith("#")
                or decision not in ("agree", "refuse")
            ):
                raise TencentChannelError(
                    "请提供原始 notice_id 和明确的 agree 或 refuse。"
                )
            return await op.send(
                "deal_notice", {"noticeId": notice_id, "actionId": decision}
            )
        if action == "mark_read":
            scope = _text(arguments, "scope")
            business = _text(arguments, "business_type")
            if business not in _BUSINESS_TYPES or scope not in ("guild", "global"):
                raise TencentChannelError(
                    "已读上报需要明确的业务类型及 guild 或 global 范围。"
                )
            record = {
                "businessType": "BUSINESS_TYPE_" + business.upper(),
                "readTimestamp": uint(
                    _text(arguments, "read_timestamp_ms"), "read_timestamp_ms"
                ),
                "isAllGuild": scope == "global",
            }
            if scope == "guild":
                record["guildId"] = uint(_text(arguments, "guild_id"), "guild_id")
            elif "guild_id" in arguments:
                raise TencentChannelError("全频道上报不接受单个 guild_id。")
            return await op.send(
                "report_user_guild_read_digest",
                {"readDataReq": [record], "notSendMsg": True},
            )
        text = _text(arguments, "text")
        if action == "notify_self":
            return await op.send("push_qq_msg", {"text": text})
        return await op.send(
            "push_group_normal_dm_msg",
            {
                "sourceGuildId": uint(
                    _text(arguments, "source_guild_id"), "source_guild_id"
                ),
                "peerTinyId": uint(_text(arguments, "peer_tiny_id"), "peer_tiny_id"),
                "text": text,
            },
        )
    except TencentChannelError as exc:
        return error(str(exc), outcome="rejected")
