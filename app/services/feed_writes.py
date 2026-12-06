"""发帖、评论、反应和帖子管理的单目标写操作。"""

from __future__ import annotations

from ..core.errors import TencentChannelError
from ..core.permissions import Access, Caller
from ..utils.tool_result import error
from . import feed_write_data as data
from .write_common import WriteOperation


def _string(description, *choices):
    field = {"type": "string", "description": description}
    if choices:
        field["enum"] = list(choices)
    return field


_ROUTE = {
    "guild": _string("已加入频道的 ID、展示号或完整名称；提供时核对原频道。"),
    "channel": _string("频道内的版块 ID 或完整名称；编辑已有内容时用于核对原版块。"),
}
_FEED = {"feed_id": _string("原帖 ID。"), **_ROUTE}
_THREAD = {
    **_FEED,
    "comment_id": _string("该帖子下的评论 ID。"),
    "reply_id": _string("该评论下的回复 ID。"),
}


def _spec(description, actions, fields, *required):
    return {
        "description": description,
        "parameters": {
            "type": "object",
            "properties": {"action": _string("操作", *actions), **fields},
            "required": ["action", *required],
            "additionalProperties": False,
        },
    }


SPECS = {
    "txcm_publish": _spec(
        "以绑定账号发帖或编辑自己的帖子。publish 需要 guild、channel 和正文；有标题为长帖，"
        "Markdown 长帖必须有标题。edit 需要 feed_id，保留原类型、正文格式及媒体。",
        ("publish", "edit"),
        {
            **_FEED,
            "title": _string("长帖标题；编辑时不填则保留。"),
            "content": _string("纯文本正文，与 markdown_content 互斥。"),
            "markdown_content": _string("Markdown 源码，与 content 互斥。"),
        },
    ),
    "txcm_comment": _spec(
        "comment 评论帖子；reply 回复 comment_id，可再用 reply_id 指定某条回复。"
        "delete_own 自删，delete_admin 管理删除；删除时必须提供 comment_id，另有 reply_id 时只删该回复。"
        "管理删除回复需要绑定账号是帖主。",
        ("comment", "reply", "delete_own", "delete_admin"),
        {**_THREAD, "content": _string("发表时必填的纯文本。")},
        "feed_id",
    ),
    "txcm_react": _spec(
        "给一条帖子、评论或回复点赞或取消点赞。评论需要 comment_id，回复同时需要 comment_id 和 reply_id。",
        ("like", "unlike"),
        {**_THREAD, "target": _string("目标类型", "feed", "comment", "reply")},
        "feed_id",
        "target",
    ),
    "txcm_feed_admin": _spec(
        "管理单个帖子：删除、频道置顶/取消、加精/取消、推送已有精华帖或移至同频道其他版块。"
        "网关置顶参数不能指定版块，仅支持全局置顶。",
        ("delete", "pin", "unpin", "essence", "unessence", "push", "move"),
        {**_FEED, "target_channel": _string("move 的目标版块 ID 或完整名称。")},
        "feed_id",
    ),
}


def _need(args, *keys):
    for key in keys:
        if key not in args:
            raise TencentChannelError(f"此操作需要 {key}。")


def _forbid(args, *keys):
    for key in keys:
        if key in args:
            raise TencentChannelError(f"此操作不接受 {key}。")


async def _publish(op, args):
    if "content" in args and "markdown_content" in args:
        raise TencentChannelError("content 与 markdown_content 只能提供一个。")
    if args["action"] == "publish":
        _need(args, "guild", "channel")
        _forbid(args, "feed_id")
        if "content" not in args and "markdown_content" not in args:
            raise TencentChannelError("发布需要 content 或 markdown_content。")
        guild = await data.guild_id(op, args["guild"])
        channel = await data.channel_id(op, guild, args["channel"])
        poster = await data.account_id(op, guild)
        route = {
            "channelInfo": {"sign": {"guildId": guild, "channelId": channel}},
            "poster": {"id": poster},
        }
        return await op.send("publish_feed", data.publish_request(args, route))
    _need(args, "feed_id")
    if not {"title", "content", "markdown_content"}.intersection(args):
        raise TencentChannelError("编辑需要新的标题或正文。")
    raw, sign = await data.original(op, args)
    route = data.feed_ref(args["feed_id"], raw, sign)
    if route["poster"]["id"] != await data.account_id(op, sign["guildId"]):
        raise TencentChannelError("只能编辑绑定账号自己发表的帖子。")
    return await op.send("alter_feed", data.publish_request(args, route, raw))


async def _comment(op, args):
    action, fid = args["action"], args["feed_id"]
    publishing = action in ("comment", "reply")
    if publishing:
        _need(args, "content")
    else:
        _forbid(args, "content")
    if action == "comment":
        _forbid(args, "comment_id", "reply_id")
    else:
        _need(args, "comment_id")
    raw, sign = await data.original(op, args)
    req = {"feed": data.feed_ref(fid, raw, sign)}
    if action == "comment":
        sender = await data.account_id(op, sign["guildId"])
        req.update(
            commentType=1,
            comment={"postUser": {"id": sender}, "content": args["content"]},
            jsonComment=data.compact(data.text_body(args["content"])),
        )
        return await op.send("do_comment", req)
    comment, reply = await data.discussion(
        op, fid, sign, args["comment_id"], args.get("reply_id")
    )
    is_reply = action == "reply" or reply is not None
    req["comment"] = data.discussion_ref(comment, "comment", need_time=is_reply)
    if action == "reply":
        sender = await data.account_id(op, sign["guildId"])
        message = {"postUser": {"id": sender}}
        if reply is not None:
            target = data.discussion_ref(reply, "reply")
            message.update(targetReplyId=target["id"], targetUser=target["postUser"])
        req.update(
            replyType=1,
            reply=message,
            jsonReply=data.compact(data.text_body(args["content"])),
        )
        return await op.send("do_reply", req)
    if is_reply:
        req["reply"] = data.discussion_ref(reply, "reply")
    target = req["reply"] if is_reply else req["comment"]
    if action == "delete_own" and target["postUser"]["id"] != await data.account_id(
        op, sign["guildId"]
    ):
        raise TencentChannelError("自删目标不属于当前绑定账号。")
    if action == "delete_admin" and is_reply:
        owner = req["feed"]["poster"]["id"]
        if owner != await data.account_id(op, sign["guildId"]):
            raise TencentChannelError("管理删除回复需要绑定账号是原帖帖主。")
    req["replyType" if is_reply else "commentType"] = 0 if action == "delete_own" else 2
    return await op.send("do_reply" if is_reply else "do_comment", req)


async def _react(op, args):
    fid, target = args["feed_id"], args["target"]
    like = args["action"] == "like"
    if target == "feed":
        _forbid(args, "comment_id", "reply_id")
    elif target == "comment":
        _need(args, "comment_id")
        _forbid(args, "reply_id")
    else:
        _need(args, "comment_id", "reply_id")
    raw, sign = await data.original(op, args)
    if target == "feed":
        return await op.send(
            "do_feed_prefer", {"feedId": fid, "action": 1 if like else 3, **sign}
        )
    feed = data.feed_ref(fid, raw, sign)
    comment, reply = await data.discussion(
        op, fid, sign, args["comment_id"], args.get("reply_id")
    )
    req = {"feed": feed, "comment": data.discussion_ref(comment, "comment")}
    if target == "reply":
        req["reply"] = data.discussion_ref(reply, "reply")
    reaction = {"id": req[target]["id"], "status": int(like)}
    source = reply if target == "reply" else comment
    current = source.get("likeInfo", {})
    if (
        not isinstance(current, dict)
        or current.get("id", reaction["id"]) != reaction["id"]
    ):
        raise TencentChannelError("原对象的点赞信息不匹配。")
    info = dict(reaction)
    if "count" in current:
        if type(current["count"]) is not int or current["count"] < 0:
            raise TencentChannelError("上游返回的点赞数无效。")
        info["count"] = current["count"]
    req[target]["likeInfo"] = info
    if target == "comment":
        req["likeType"] = 3 if like else 4
    else:
        req["likeType"] = 5 if like else 6
    req["like"] = reaction
    return await op.send("do_like", req)


async def _admin(op, args):
    action, fid = args["action"], args["feed_id"]
    if action == "move":
        _need(args, "target_channel")
    else:
        _forbid(args, "target_channel")
    if action in ("essence", "unessence", "push"):
        if "guild" in args or "channel" in args:
            await data.original(op, args)
        if action == "push":
            return await op.send("push_essence_feed", {"feedId": fid})
        return await op.send(
            "batch_essence",
            {"feedIds": [fid], "action": 1 if action == "essence" else 2},
        )
    raw, sign = await data.original(op, args)
    if action == "move":
        target = await data.channel_id(op, sign["guildId"], args["target_channel"])
        if target == sign["channelId"]:
            raise TencentChannelError("目标版块与原版块相同。")
        return await op.send(
            "move_feed",
            {
                "guildId": sign["guildId"],
                "originalChannelId": sign["channelId"],
                "channelId": target,
                "feedId": fid,
            },
        )
    route = data.feed_ref(fid, raw, sign)
    if action == "delete":
        return await op.send("del_feed", {"feed": route})
    return await op.send(
        "top_feed_action",
        {
            "feedId": fid,
            "userId": route["poster"]["id"],
            "createTime": route["createTime"],
            "guildId": sign["guildId"],
            "topType": 1,
            "action": 1 if action == "pin" else 2,
        },
    )


_HANDLERS = {
    "txcm_publish": _publish,
    "txcm_comment": _comment,
    "txcm_react": _react,
    "txcm_feed_admin": _admin,
}


async def dispatch(plugin, caller: Caller, name: str, arguments: dict) -> dict:
    try:
        if name not in SPECS or not isinstance(arguments, dict):
            raise TencentChannelError("未知内容写工具或参数不是对象。")
        schema = SPECS[name]["parameters"]
        fields = schema["properties"]
        action = arguments.get("action")
        if action not in fields["action"]["enum"]:
            raise TencentChannelError("需要明确指定当前工具支持的 action。")
        destructive = action in ("delete", "delete_own", "delete_admin")
        risk = Access.HIGH_RISK if destructive else Access.WRITE
        op = WriteOperation(plugin, caller, risk)
        if arguments.keys() - fields.keys():
            raise TencentChannelError("工具参数含有未知字段。")
        _need(arguments, *schema["required"])
        args = {}
        for key, value in arguments.items():
            if (
                not isinstance(value, str)
                or not value.strip()
                or ("enum" in fields[key] and value not in fields[key]["enum"])
            ):
                raise TencentChannelError(f"{key} 参数无效。")
            is_text = key in ("title", "content", "markdown_content")
            args[key] = value if is_text else value.strip()
        return await _HANDLERS[name](op, args)
    except TencentChannelError as exc:
        return error(str(exc))
