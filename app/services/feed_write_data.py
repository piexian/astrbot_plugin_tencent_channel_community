"""从原对象取得写入路由，并组装腾讯帖子 JSON 中的富文本和媒体。"""

from __future__ import annotations

import json

from ..core.constants import DEFAULT_GUILD_LIST_ARGUMENTS
from ..core.errors import TencentChannelError
from .account_pages import uint
from .feed_reads import get_raw_feed
from .targets import call_read, next_value, resolve_channel_id, resolve_guild_id


def compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _object(value, label):
    if not isinstance(value, dict):
        raise TencentChannelError(f"上游 {label} 不是对象。")
    return value


def _rows(value, label):
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise TencentChannelError(f"上游 {label} 不是对象列表。")
    return value


def _one(values, label, *, required=True, numeric=False):
    found = set()
    for value in values:
        if value is None or value == "":
            continue
        if numeric:
            value = uint(value, label)
        elif not isinstance(value, str) or not value.strip():
            raise TencentChannelError(f"上游 {label} 不是有效字符串。")
        found.add(value)
    if len(found) > 1 or (required and not found):
        raise TencentChannelError(f"上游缺少唯一的 {label}。")
    return next(iter(found), None)


async def _read(op, name, args):
    op.check()
    data = await call_read(op.plugin, op.caller, name, args)
    op.check()
    return _object(data, name)


async def guild_id(op, ref):
    value = await resolve_guild_id(op.plugin, op.caller, ref)
    op.check()
    return value


async def channel_id(op, guild, ref):
    value = await resolve_channel_id(op.plugin, op.caller, guild, ref)
    op.check()
    return value


async def account_id(op, guild):
    """只读取该频道中绑定账号自己的成员记录，访客使用不指定成员的本人资料。"""
    cookie, seen = "", set()
    while cookie not in seen and len(seen) < 100:
        seen.add(cookie)
        data = await _read(
            op,
            "get_my_join_guild_info",
            {**DEFAULT_GUILD_LIST_ARGUMENTS, "bytesCookie": cookie},
        )
        keys = ("msgRspSortGuilds", "rptMsgGuildInfos", "guildInfos", "guilds")
        groups = next((data[k] for k in keys if k in data), None)
        own_ids = []
        for row in _rows(groups, "已加入频道"):
            if str(row.get("uint64GuildId", row.get("guildId"))) == guild:
                own = _object(row.get("guildUserInfo", {}), "guildUserInfo")
                own_ids.extend((own.get("uint64Tinyid"), own.get("tinyId")))
        if own_id := _one(own_ids, "绑定账号 tiny_id", required=False, numeric=True):
            return own_id
        cookie = next_value(data, "bytesCookie", "cookie")
        if not cookie:
            break
    else:
        raise TencentChannelError("已加入频道分页未能完成，无法确认绑定账号。")
    profile = await _read(op, "get_user_info", {"guildId": guild})
    own = _object(profile.get("msgUserInfo", profile), "本人资料")
    return _one(
        (own.get(k) for k in ("uint64Tinyid", "tinyId", "tinyid")),
        "绑定账号 tiny_id",
        numeric=True,
    )


def _sign(raw, *, required):
    info = _object(raw.get("channelInfo", {}), "channelInfo")
    share = _object(raw.get("share", {}), "share")
    sources = [
        raw,
        _object(raw.get("channelSign", {}), "channelSign"),
        _object(info.get("sign", {}), "sign"),
    ]
    for key in ("channelShareInfo", "feedShareInfo"):
        part = _object(share.get(key, {}), key)
        sources.append(_object(part.get("channelSign", {}), "channelSign"))
    sign = {}
    for field, aliases in (
        ("guildId", ("guildId", "uint64GuildId", "guild_id")),
        ("channelId", ("channelId", "channel_id")),
    ):
        value = _one(
            (s.get(k) for s in sources for k in aliases),
            field,
            numeric=True,
            required=required,
        )
        if value:
            sign[field] = value
    return sign


async def original(op, args):
    fid = args["feed_id"]
    raw = await get_raw_feed(op.plugin, op.caller, fid)
    op.check()
    if _one((raw.get("id"), raw.get("feedId")), "feed_id") != fid:
        raise TencentChannelError("原帖 ID 与请求不一致。")
    sign = _sign(raw, required=True)
    if "guild" in args and await guild_id(op, args["guild"]) != sign["guildId"]:
        raise TencentChannelError("指定频道与原帖不一致。")
    if (
        "channel" in args
        and await channel_id(op, sign["guildId"], args["channel"]) != sign["channelId"]
    ):
        raise TencentChannelError("指定版块与原帖不一致。")
    return raw, sign


def feed_ref(fid, raw, sign):
    poster = _object(raw.get("poster", {}), "poster")
    author = _one(
        (poster.get("id"), poster.get("tinyId"), raw.get("authorId")),
        "帖子作者 ID",
        numeric=True,
    )
    created = _one(
        (raw.get("createTime"), raw.get("create_time")), "帖子发表时间", numeric=True
    )
    return {
        "id": fid,
        "poster": {"id": author},
        "createTime": created,
        "channelInfo": {"sign": sign},
    }


def _check_parent(row, feed, sign, comment=None):
    if ("feedId" in row and row["feedId"] != feed) or (
        comment is not None and "commentId" in row and row["commentId"] != comment
    ):
        raise TencentChannelError("评论或回复的上游归属与指定目标不一致。")
    if any(value != sign[key] for key, value in _sign(row, required=False).items()):
        raise TencentChannelError("评论或回复的频道、版块与原帖不一致。")


def _match(rows, kind, target):
    matches = [
        row
        for row in _rows(rows, kind)
        if _one((row.get("id"), row.get(kind + "Id")), kind + "_id") == target
    ]
    if len(matches) > 1:
        raise TencentChannelError(f"上游返回重复的 {kind} ID。")
    return matches[0] if matches else None


def _comment_ext(value):
    ext = _object(value, "extInfo")
    if ext.keys() - {"attachInfo", "mapBytesInfo", "mapInfo"} or not isinstance(
        ext.get("attachInfo", ""), str
    ):
        raise TencentChannelError("评论分页 extInfo 不符合网关协议。")
    for key in ("mapInfo", "mapBytesInfo"):
        for item in _rows(ext.get(key, []), key):
            if item.keys() - {"key", "value"} or not all(
                isinstance(v, str) for v in item.values()
            ):
                raise TencentChannelError(f"评论分页 {key} 不是字符串键值对。")
    return ext


async def discussion(op, feed, sign, cid, rid=None):
    """只在原帖的评论页和指定评论的回复页中查找目标。"""
    query = {"feedId": feed, "channelSign": sign, "pageSize": 20}
    extra, seen = {}, set()
    while len(seen) < 50:
        data = await _read(
            op,
            "get_feed_comments",
            {**query, "replyListNum": 1, "rankType": 0, **extra},
        )
        _check_parent(data, feed, sign)
        comment = _match(data.get("vecComment", data.get("comments")), "comment", cid)
        if comment is not None:
            _check_parent(comment, feed, sign)
            break
        pos = next_value(data, "attchInfo", "attachInfo")
        if not pos:
            raise TencentChannelError("原帖下没有找到指定评论。")
        if pos in seen:
            raise TencentChannelError("评论列表返回重复游标。")
        seen.add(pos)
        extra = {"attachInfo": pos}
        if data.get("extInfo") is not None:
            extra["extInfo"] = _comment_ext(data["extInfo"])
    else:
        raise TencentChannelError("评论查询达到分页上限，未确认目标。")
    if rid is None:
        return comment, None
    reply = _match(comment.get("vecReply", []), "reply", rid)
    page = {
        "hasMore": comment.get("nextPageReply"),
        "attachInfo": comment.get("attachInfo"),
    }
    seen.clear()
    while reply is None:
        pos = next_value(page, "attachInfo")
        if not pos:
            raise TencentChannelError("该评论下没有找到指定回复。")
        if pos in seen or len(seen) >= 50:
            raise TencentChannelError("回复分页未能完成，无法确认目标。")
        seen.add(pos)
        page = await _read(
            op, "get_next_page_replies", {**query, "commentId": cid, "attachInfo": pos}
        )
        _check_parent(page, feed, sign, cid)
        reply = _match(page.get("replies", page.get("vecReply")), "reply", rid)
    _check_parent(reply, feed, sign, cid)
    return comment, reply


def discussion_ref(row, kind, *, need_time=False):
    user = _object(row.get("postUser", row.get("poster", {})), "postUser")
    author = _one((user.get("id"), user.get("tinyId")), f"{kind} 作者 ID", numeric=True)
    ref = {
        "id": _one((row.get("id"), row.get(kind + "Id")), kind + "_id"),
        "postUser": {"id": author},
    }
    created = _one(
        (row.get("createTime"), row.get("create_time")),
        f"{kind} 发表时间",
        required=need_time,
        numeric=True,
    )
    if created:
        ref["createTime"] = created
    return ref


def text_body(text):
    return {"contents": [{"type": 1, "pattern_id": "", "text_content": {"text": text}}]}


def _media_fields(raw, *, strings=(), numbers=()):
    fields = {}
    for key in strings:
        if key in raw:
            fields[key] = _one([raw[key]], key)
    for key in numbers:
        if key in raw:
            fields[key] = int(uint(raw[key], key, zero=True))
    return fields


def _image(raw):
    image = _media_fields(raw, strings=("picId",), numbers=("width", "height"))
    if raw.get("vecImageUrl") is not None:
        image["vecImageUrl"] = []
        for version in _rows(raw["vecImageUrl"], "图片档位"):
            entry = _media_fields(version, numbers=("levelType", "width", "height"))
            entry["url"] = _one([version.get("url")], "图片档位 URL")
            image["vecImageUrl"].append(entry)
    versions = image.get("vecImageUrl", [])
    originals = [v["url"] for v in versions if v.get("levelType") == 0]
    previews = {v["url"] for v in versions if v.get("levelType") not in (None, 0)}
    primary = _one([raw.get("picUrl")], "picUrl", required=False)
    if primary and primary not in previews:
        originals.append(primary)
    image["picUrl"] = _one(originals, "原图 URL")
    return image


def _video(raw):
    video = _media_fields(
        raw, strings=("playUrl",), numbers=("width", "height", "duration")
    )
    video["fileId"] = _one([raw.get("fileId")], "原视频 fileId")
    if raw.get("cover"):
        video["cover"] = _image(_object(raw["cover"], "视频封面"))
    return video


def _keep_images(body, old):
    if old.get("images") is not None:
        body["images"] = [_image(row) for row in _rows(old["images"], "富文本图片")]
    return body


def _rich_input(raw, label):
    if isinstance(raw, str):
        return text_body(raw)
    if isinstance(raw, list):
        return {"contents": raw}
    return _object(raw, label)


def _plain_original(raw):
    """保留可识别的纯文本分段；不能还原富文本节点时拒绝仅改标题。"""
    result = []
    for node in _rows(raw.get("contents"), "原富文本节点"):
        value = node.get("textContent", node.get("text_content"))
        if (
            type(node.get("type")) is not int
            or node["type"] != 1
            or not isinstance(value, dict)
            or not isinstance(value.get("text"), str)
        ):
            raise TencentChannelError("不能无损还原原富文本节点，请明确提供替换内容。")
        pattern = node.get("patternId", node.get("pattern_id", ""))
        if not isinstance(pattern, str):
            raise TencentChannelError("原富文本节点的 patternId 无效。")
        result.append(
            {"type": 1, "pattern_id": pattern, "text_content": {"text": value["text"]}}
        )
    return {"contents": result}


def _body(args, feed=None):
    if feed is None:
        if "markdown_content" in args:
            return {"is_markdown": True, "source_markdown": args["markdown_content"]}
        return text_body(args["content"])
    old = _rich_input(feed.get("contents", feed.get("content")), "原帖正文")
    if old.get("videos") or old.get("files"):
        raise TencentChannelError("原帖正文内含有不能无损保留的附件。")
    source = _one(
        (r.get(k) for r in (old, feed) for k in ("sourceMarkdown", "source_markdown")),
        "Markdown 源码",
        required=False,
    )
    flags = [r[k] for r in (old, feed) for k in ("isMarkdown", "is_markdown") if k in r]
    if any(type(flag) is not bool or flag != flags[0] for flag in flags):
        raise TencentChannelError("原帖的 Markdown 标记无效或不一致。")
    markdown = flags[0] if flags else bool(source)
    if not markdown and (source or not isinstance(old.get("contents"), list)):
        raise TencentChannelError("不能确认原帖的正文格式。")
    if (markdown and "content" in args) or (
        not markdown and "markdown_content" in args
    ):
        raise TencentChannelError("编辑不能改变原帖的纯文本或 Markdown 格式。")
    if markdown:
        source = args.get("markdown_content", source)
        if not source:
            raise TencentChannelError("原帖缺少可保留的 Markdown 源码。")
        body = {"is_markdown": True, "source_markdown": source}
    elif "content" in args:
        body = text_body(args["content"])
    else:
        body = _plain_original(old)
    return _keep_images(body, old)


def _title(args, raw, kind):
    old = _rich_input(raw["title"], "原帖标题") if raw.get("title") else {}
    if "title" in args:
        if kind == 1:
            raise TencentChannelError("不能为短帖添加长帖标题。")
        title = text_body(args["title"])
    elif old.get("contents"):
        title = _plain_original(old)
        if kind == 2 and not any(
            n["text_content"]["text"].strip() for n in title["contents"]
        ):
            raise TencentChannelError("长帖缺少可保留的标题。")
    elif kind == 2:
        raise TencentChannelError("长帖需要标题。")
    else:
        title = {"contents": None}
    return _keep_images(title, old)


def _existing_media(raw, key, project, count_key):
    entries = raw.get(key)
    rows = _rows(entries if entries is not None else [], key)
    if count_key in raw:
        count = int(uint(raw[count_key], count_key, zero=True))
        if len(rows) != count:
            raise TencentChannelError(f"原帖 {key} 不完整，不能无损编辑。")

    media = []
    for row in rows:
        item = project(row)
        positions = {
            uint(row[k], "display_index", zero=True)
            for k in ("display_index", "displayIndex")
            if row.get(k) is not None
        }
        if len(positions) > 1 or (not positions and len(rows) > 1):
            raise TencentChannelError(f"不能确认原帖 {key} 的展示位置。")
        # CLI 在只有一个同类附件且没有显式位置时写入 display_index: 0。
        item["display_index"] = int(positions.pop()) if positions else 0
        media.append(item)
    if key == "images":
        ids = [_one([image.get("picId")], "原图 picId") for image in media]
        if len(ids) != len(set(ids)):
            raise TencentChannelError("原图 picId 重复，无法确认每张图片。")
    return media


def publish_request(args, route, raw=None):
    """外层只传 StFeed 路由；jsonFeed 内保留官方 CLI 的内容字段拼写。"""
    if raw is None:
        kind = 2 if "title" in args else 1
        if kind == 1 and "markdown_content" in args:
            raise TencentChannelError("发布 Markdown 长帖需要 title。")
        body = _body(args)
    else:
        kind = int(
            _one((raw.get("feedType"), raw.get("feed_type")), "原帖类型", numeric=True)
        )
        if kind not in (1, 2) or raw.get("files"):
            raise TencentChannelError("原帖类型或附件不支持无损编辑。")
        body = _body(args, raw)
    text = args.get("content", args.get("markdown_content", ""))
    maximum = 1000 if kind == 1 else 10000
    if sum(1 if ch.isascii() else 2 for ch in text) > 2 * maximum:
        raise TencentChannelError(f"正文超过{maximum}个加权字，不能自动拆帖。")
    sign = route["channelInfo"]["sign"]
    full = {
        "id": route["id"] if raw is not None else "",
        "createTime": int(route["createTime"]) if raw is not None else 0,
        "channelInfo": {
            "sign": {"guild_id": sign["guildId"], "channel_id": sign["channelId"]}
        },
        "poster": route["poster"],
        "feed_type": kind,
        "title": _title(args, raw or {}, kind),
        "contents": body,
    }
    if raw is not None:
        for key, project, count_key in (
            ("images", _image, "imageCount"),
            ("videos", _video, "videoCount"),
        ):
            media = _existing_media(raw, key, project, count_key)
            if media:
                full[key] = media
        if raw.get("cover"):
            full["cover"] = _image(_object(raw["cover"], "帖子封面"))
    return {"feed": route, "jsonFeed": compact(full)}
