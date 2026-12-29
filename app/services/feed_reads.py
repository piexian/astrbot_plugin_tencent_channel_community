"""搜索、帖子流、讨论和分享的只读 MCP 适配。"""

from __future__ import annotations

import hashlib
import json
from contextvars import ContextVar
from urllib.parse import parse_qsl, urlsplit

from ..core.errors import TencentChannelError
from ..core.permissions import Access
from ..utils import channel_data as cd
from ..utils.tool_result import account_scope, error, make_cursor, page, read_cursor
from .feed_routes import check_discussion_parent, feed_sign
from .targets import call_read, next_value, resolve_channel_id, resolve_guild_id


def _text(description, *choices):
    field = {"type": "string", "description": description}
    if choices:
        field["enum"] = list(choices)
    return field


def _spec(description, properties, required):
    return {
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    }


_GUILD = _text("已加入频道的真实 ID、展示号或完整名称")
_CHANNEL = _text("该频道内的版块 ID 或完整名称")
_PAGING = {
    "limit": {
        "type": "integer",
        "minimum": 1,
        "description": "每页条数；受对应接口上限约束",
    },
    "cursor": _text("本次查询返回的 next；楼中楼也可以使用该评论的 reply_cursor"),
}
SPECS = {
    "txcm_search": _spec(
        "搜索频道内帖子、全局内容或语义匹配的 ID。ask 从频道搜索首页选取相关帖子和评论作为问答素材。",
        {
            "scope": _text("搜索范围", "feeds", "ask", "global", "semantic"),
            "query": _text("关键词或问题"),
            "kind": _text(
                "全局搜索的分类；语义搜索支持 guild 或 feed；频道内搜索只支持 feed",
                "all",
                "guild",
                "feed",
                "author",
            ),
            "guild": _GUILD,
            "channel": _CHANNEL,
            "limit": {
                **_PAGING["limit"],
                "description": "每页条数；ask 默认选 5 帖，最多 8 帖",
            },
            "cursor": _text("本次搜索返回的 next；ask 只读首页，不接受 cursor"),
        },
        ["scope", "query"],
    ),
    "txcm_feeds": _spec(
        "浏览频道主页或指定版块。主页默认热门，版块按发布时间或回复时间排序。",
        {
            "guild": _GUILD,
            "channel": _CHANNEL,
            "order": _text("排序", "hot", "latest", "replied"),
            **_PAGING,
        },
        ["guild"],
    ),
    "txcm_feed": _spec(
        "读取帖子、评论或某条评论的回复。评论预览后的回复使用该评论的 reply_cursor。",
        {
            "action": _text("读取内容", "detail", "comments", "replies"),
            "image_index": {
                "type": "integer",
                "minimum": 1,
                "description": "detail 原帖或 replies 当前页指定回复按需读取第几张配图，管理员使用，从1起，返回 image_path 供文件读取工具查看。省略不下载。",
            },
            "feed_id": _text("帖子 ID"),
            "comment_id": _text("读取回复时必填的评论 ID"),
            "reply_id": _text(
                "仅 replies 读取配图时与 image_index 同传，须为当前页回复 ID"
            ),
            "guild": _GUILD,
            "channel": _CHANNEL,
            "order": _text("评论排序", "default", "oldest", "newest"),
            **_PAGING,
        },
        ["action", "feed_id"],
    ),
    "txcm_share": _spec(
        "获取频道或帖子的分享链接，或解析 pd.qq.com 分享链接。",
        {
            "action": _text("分享操作", "guild", "feed", "resolve"),
            "guild": _GUILD,
            "channel": _CHANNEL,
            "feed_id": _text("帖子 ID"),
            "url": _text("待解析的 pd.qq.com 链接"),
        },
        ["action"],
    ),
}


def _need(args, key):
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TencentChannelError(f"需要非空的 {key}。")
    return value.strip()


def _rows(data, *keys):
    rows = data
    if isinstance(data, dict):
        rows = next((data[k] for k in keys if k in data), None)
    if not isinstance(rows, list):
        raise TencentChannelError(f"上游未返回可识别的 {keys[0]} 列表。")
    return rows


def _object_field(data, key):
    value = data.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TencentChannelError(f"上游 {key} 字段不是对象。")
    return value


def _total(data, *keys):
    for key in keys:
        value = data.get(key)
        if type(value) is int and value >= 0:
            return value
        if (
            isinstance(value, str)
            and value.isascii()
            and value.isdecimal()
            and len(value) <= 20
        ):
            return int(value)
    return None


def _cursor(scope, position, **replay):
    state = json.dumps({"pos": position, **replay}, separators=(",", ":"))
    return make_cursor(state, scope=scope)


def _snapshot(items, after):
    data = json.dumps(
        [items, after], sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(data.encode()).hexdigest()


class _AccountPages:
    """在一次分页操作中使用同一账号和宿主身份。"""

    def __init__(self, plugin, caller):
        self.plugin = plugin
        self.caller = caller
        self.binding = account_scope(plugin, caller, {})

    def scope(self, query: dict) -> dict:
        return {**query, **self.binding}

    def check(self):
        self.caller.require(Access.ACCOUNT_READ, self.plugin._cfg)
        if self.binding != account_scope(self.plugin, self.caller, {}):
            raise TencentChannelError("频道账号已切换或身份已变更，请从首页重新查询。")

    async def call_mcp_tool(self, name, arguments, *, caller):
        self.check()
        try:
            return await self.plugin.call_mcp_tool(name, arguments, caller=caller)
        finally:
            self.check()

    async def read(self, name, arguments):
        return await call_read(self, self.caller, name, arguments)


async def _paged(account, fetch, args, scope, *, maximum, default=10):
    """上游多返条目时重读同一页；页内容变动时拒绝跳项。"""
    limit = min(args.get("limit", default), maximum)
    scope = account.scope(scope)
    token = read_cursor(args.get("cursor"), scope=scope)
    state = json.loads(token) if token else {"pos": ""}
    position = state["pos"]
    size = state.get("size", limit)
    start = state.get("offset", 0)
    previous = state.get("previous", 0)
    result = await fetch(position, size)
    items = result["items"]
    if start and _snapshot(items, result["next"]) != state["snapshot"]:
        raise TencentChannelError("上游页内容已变动，不能安全续读；请从首页重新查询。")
    following = result["next"]
    if position and following == position:
        raise TencentChannelError("上游返回重复游标，无法继续分页。")
    end = start + limit
    if end < len(items):
        token = _cursor(
            scope,
            position,
            offset=end,
            size=size,
            previous=previous,
            snapshot=_snapshot(items, following),
        )
    else:
        returned = previous + len(items)
        token = _cursor(scope, following, previous=returned) if following else None
        if not token and result["total"] is not None and returned < result["total"]:
            result["pagination_note"] = (
                f"上游报告总数 {result['total']}，累计只返回 {returned} 条，且没有续页游标。"
            )
    return {**result, "items": items[start:end], "next": token}


def _feed_source(raw):
    if not isinstance(raw, dict):
        raise TencentChannelError("上游帖子条目不是对象。")
    source = raw
    if not (raw.get("feedId") or raw.get("id")):
        source = raw.get("originFeed") or raw.get("origineFeed") or raw
    if not isinstance(source, dict) or not any(
        source.get(k) for k in ("feedId", "id", "feed_id")
    ):
        raise TencentChannelError("上游帖子缺少稳定的帖子 ID。")
    return source


def _feed_item(source, guild="", channel=""):
    item = cd.normalize_feed(source)
    item["comment_count"] = _total(
        source, "commentCount", "totalCommentCount", "comment_count"
    )
    item["guild_id"] = item["guild_id"] or guild
    item["channel_id"] = item["channel_id"] or channel
    return item


async def get_raw_feed(plugin, caller, feed_id: str) -> dict:
    """只返回 ID 与请求一致的原帖，保留编辑所需的路由、类型和媒体。"""
    fid = _need({"feed_id": feed_id}, "feed_id")
    data = await call_read(plugin, caller, "get_feed_detail", {"feedId": fid})
    if isinstance(data, dict) and "feed" in data:
        candidates = [data["feed"]]
    else:
        candidates = _rows(data, "feeds")
    matches = [
        item
        for item in candidates
        if isinstance(item, dict)
        and str(item.get("id") or item.get("feedId") or "") == fid
    ]
    if len(matches) != 1:
        raise TencentChannelError("上游没有返回唯一且 ID 匹配的原帖。")
    return matches[0]


async def _route(plugin, caller, args, raw=None):
    """只补充缺失的路由；用户指定的目标与原帖冲突时拒绝。"""
    original = cd.normalize_feed(raw) if raw else {}
    guild, channel = original.get("guild_id", ""), original.get("channel_id", "")
    if args.get("guild"):
        supplied = await resolve_guild_id(plugin, caller, args["guild"])
        if guild and guild != supplied:
            raise TencentChannelError("指定频道与原帖频道不一致。")
        guild = supplied
    if args.get("channel"):
        if not guild:
            raise TencentChannelError("指定版块时需要频道。")
        supplied = await resolve_channel_id(plugin, caller, guild, args["channel"])
        if channel and channel != supplied:
            raise TencentChannelError("指定版块与原帖版块不一致。")
        channel = supplied
    return guild, channel


async def _feeds(plugin, caller, args):
    account = _AccountPages(plugin, caller)
    guild, channel = await _route(plugin, caller, args)
    order = args.get("order", "latest" if channel else "hot")
    if channel and order == "hot":
        raise TencentChannelError("版块没有热门排序，请使用 latest 或 replied。")
    if channel:
        name, field = "get_channel_timeline_feeds", "feedAttchInfo"
        base = {
            "channelSign": {"guildId": guild, "channelId": channel},
            "sortOption": 1 if order == "latest" else 2,
        }
    else:
        name, field = "get_guild_feeds", "feedAttachInfo"
        base = {"guildId": guild, "getType": 1 if order == "hot" else 2}
        if order != "hot":
            base["sortOption"] = 1 if order == "latest" else 2

    async def fetch(pos, size):
        req = {**base, "count": size}
        if pos:
            req[field] = pos
        data = await account.read(name, req)
        rows = [
            _feed_item(_feed_source(row), guild, channel)
            for row in _rows(data, "feeds")
        ]
        header = data if isinstance(data, dict) else {}
        return page(
            rows,
            total=_total(header, "totalFeedsCount", "totalCount"),
            next=next_value(header, "feedAttchInfo", "feedAttachInfo")
            if channel
            else next_value(header, "feedAttachInfo"),
            guild_id=guild,
            channel_id=channel,
            order=order,
        )

    return await _paged(
        account,
        fetch,
        args,
        {
            "tool": "txcm_feeds",
            "action": name,
            "guild": guild,
            "channel": channel,
            "order": order,
        },
        maximum=50,
    )


def _global_items(data, kind):
    groups = data.get("tabContentResult", data) if isinstance(data, dict) else data
    if isinstance(groups, dict):
        groups = [groups]
    if not isinstance(groups, list):
        raise TencentChannelError("上游没有返回全局搜索结果列表。")
    items = []
    for group in groups:
        if not isinstance(group, dict):
            raise TencentChannelError("上游全局搜索分组格式异常。")
        for row in _rows(group, "resultItems"):
            if not isinstance(row, dict):
                raise TencentChannelError("上游全局搜索条目格式异常。")
            id_field = {"guild": "guildId", "feed": "feedId", "author": "authorId"}.get(
                kind
            )
            item_id = row.get(id_field) or row.get("id")
            if item_id is None or item_id == "":
                raise TencentChannelError("全局搜索条目缺少 ID。")
            item = {
                "id": str(item_id),
                "name": row.get("name") or row.get("title") or "",
            }
            if id_field:
                item[kind + "_id"] = str(item_id)
            else:
                item["type"] = row.get("type")
            items.append(item)
    return items


async def _guild_search_page(account, guild, channel, query, pos):
    req = {
        "guildId": guild,
        "query": query,
        "searchType": {"type": 0, "feedType": 1},
        "cookie": pos,
    }
    if channel:
        req["cond"] = {"channelIds": [channel]}
    data = await account.read("get_search_guild_feed", req)
    union = data.get("unionResult", data) if isinstance(data, dict) else data
    rows = [_feed_source(raw) for raw in _rows(union, "guildFeeds", "feeds")]
    header = (
        {**data, **union} if isinstance(data, dict) and isinstance(union, dict) else {}
    )
    return rows, header


def _question_route(post, raw, guild, channel):
    """只合并搜索条目和原帖详情给出的路由；冲突时不展示该帖内容。"""
    try:
        sign = feed_sign(raw, required=False)
        for key, target in (("guildId", guild), ("channelId", channel)):
            if target and key in sign and sign[key] != target:
                raise TencentChannelError("帖子路由与指定频道、版块或搜索条目不一致。")
    except TencentChannelError as exc:
        return {"feed_id": post["feed_id"], "comments": [], "comments_error": str(exc)}
    return {
        **post,
        "guild_id": sign.get("guildId", post["guild_id"]),
        "channel_id": sign.get("channelId", post["channel_id"]),
    }


async def _question_item(account, post, guild, channel, query):
    feed = post["feed_id"]
    try:
        if "comments_error" not in post and not (
            post["guild_id"] and post["channel_id"]
        ):
            raw = await get_raw_feed(account, account.caller, feed)
            post = _question_route(
                post, raw, post["guild_id"] or guild, post["channel_id"] or channel
            )
        if "comments_error" in post:
            return post
        if not (post["guild_id"] and post["channel_id"]):
            raise TencentChannelError("原帖缺少完整的频道和版块路由，无法读取评论。")
        sign = {"guildId": post["guild_id"], "channelId": post["channel_id"]}
        data = await _read_comments(account, feed, sign, 0, "", 20)
        if isinstance(data, dict):
            check_discussion_parent(data, feed, sign)
        comments = []
        for raw in _rows(data, "vecComment", "comments")[:20]:
            item = _discussion(raw, "comment")
            check_discussion_parent(raw, feed, sign)
            comments.append(item)
        ranked = cd.rank_by_relevance(comments, query, text_keys=("content",))
        return {**post, "comments": [row["item"] for row in ranked[:5]]}
    except TencentChannelError as exc:
        account.check()
        return {**post, "comments": [], "comments_error": str(exc)}


async def _question(account, guild, channel, query, limit):
    rows, header = await _guild_search_page(account, guild, channel, query, "")
    posts = [_question_route(_feed_item(raw), raw, guild, channel) for raw in rows]
    ranked = cd.rank_by_relevance(posts, query, text_keys=("title", "content"))
    items = [
        await _question_item(account, row["item"], guild, channel, query)
        for row in ranked[:limit]
    ]
    account.check()
    return page(
        items,
        total=_total(header, "feedTotal", "totalCount"),
        guild_id=guild,
        channel_id=channel,
        query=query,
        order="relevance",
        note="只从搜索首页选帖，每帖从前 20 条评论中最多选 5 条。这些素材不是所有搜索命中的全文。",
    )


async def _search(plugin, caller, args):
    mode, query = args["scope"], _need(args, "query")
    kind = args.get("kind", "all" if mode == "global" else "feed")
    if mode == "global" and (args.get("guild") or args.get("channel")):
        raise TencentChannelError("全局搜索不接受频道或版块限制。")
    if mode in ("ask", "feeds") and (not args.get("guild") or kind != "feed"):
        raise TencentChannelError("频道内搜索需要 guild，且只搜索帖子。")
    if mode == "ask" and "cursor" in args:
        raise TencentChannelError("频道问答只读首页，不接受 cursor 游标。")
    if mode == "semantic" and (
        kind not in ("guild", "feed") or (kind == "guild" and args.get("guild"))
    ):
        raise TencentChannelError("语义搜索可查频道、全局帖子或指定频道内的帖子。")
    account = _AccountPages(plugin, caller)
    guild, channel = await _route(account, caller, args)
    if mode == "ask":
        return await _question(
            account, guild, channel, query, min(args.get("limit", 5), 8)
        )
    order = {"feeds": "latest", "global": "smart", "semantic": "relevance"}[mode]
    scope = {
        "tool": "txcm_search",
        "action": mode,
        "query": query,
        "kind": kind,
        "guild": guild,
        "channel": channel,
        "order": order,
    }

    async def fetch(pos, size):
        if mode == "feeds":
            rows, header = await _guild_search_page(account, guild, channel, query, pos)
            return page(
                [_feed_item(raw, guild, channel) for raw in rows],
                total=_total(header, "feedTotal", "totalCount"),
                next=next_value(header, "feedCookie", "cookie"),
                order="latest",
            )
        if mode == "global":
            mask = {"all": "1", "guild": "3", "feed": "4", "author": "5"}[kind]
            req = {"keyWord": query, "tab": {"tabMask": mask}}
            if pos:
                req["sessionInfo"] = pos
            data = await account.read("search_guild_content", req)
            header = data if isinstance(data, dict) else {}
            return page(
                _global_items(data, kind),
                total=_total(header, "totalCount"),
                next=next_value(header, "sessionInfo"),
            )
        search_type = (
            "GUILD" if kind == "guild" else "CHANNEL_FEEDS" if guild else "ALL_FEEDS"
        )
        req = {
            "query": query,
            "searchType": "VECTOR_SEARCH_TYPE_" + search_type,
            "limit": size,
        }
        if guild:
            req["guildId"] = guild
        if channel:
            req["channelIds"] = [channel]
        try:
            data = await account.read("vector_search", req)
        except TencentChannelError as exc:
            failure = exc.data if isinstance(exc.data, dict) else {}
            meta = (failure.get("raw", {}).get("_meta") or {}).get(
                "AdditionalFields"
            ) or {}
            if "130001" in (str(failure.get("code")), str(meta.get("retCode"))):
                raise TencentChannelError(
                    "语义搜索当前不可用：网关返回 130001。"
                ) from exc
            raise
        key = "guildId" if kind == "guild" else "feedId"
        ids = _rows(data, key + "s", "ids")
        if any(type(item) not in (int, str) or not str(item) for item in ids):
            raise TencentChannelError("语义搜索未返回可识别的 ID 列表。")
        return page(
            [{"guild_id" if kind == "guild" else "feed_id": str(item)} for item in ids]
        )

    return await _paged(
        account, fetch, args, scope, maximum=20 if mode == "semantic" else 50
    )


def _reply_scope(feed, sign, comment):
    return {
        "tool": "txcm_feed",
        "action": "replies",
        "feed": feed,
        **sign,
        "comment": comment,
        "order": "thread",
    }


_capture = ContextVar("txcm_reply_capture", default=None)


def _pictures(raw):
    rich = raw.get("richContents")
    if (
        isinstance(rich, dict)
        and isinstance(rich.get("images"), list)
        and any(isinstance(x, dict) for x in rich["images"])
    ):
        return [x for x in rich["images"] if isinstance(x, dict)]
    found = {}

    def visit(obj, depth=0):
        if depth > 7:
            return
        if isinstance(obj, list):
            for v in obj[:100]:
                visit(v, depth + 1)
        elif isinstance(obj, dict):
            for k, v in obj.items():
                if (
                    k
                    in (
                        "picUrl",
                        "imageUrl",
                        "imgUrl",
                        "url",
                        "originUrl",
                        "originalUrl",
                    )
                    and isinstance(v, str)
                    and v.startswith("https://channel.qpic.cn/")
                ):
                    found.setdefault(v, {"picUrl": v})
                elif k not in (
                    "postUser",
                    "targetUser",
                    "author",
                    "avatar",
                    "icon",
                    "targetReply",
                    "quote",
                    "replyTo",
                    "face",
                    "emoji",
                    "vecReply",
                ):
                    visit(v, depth + 1)

    for k, v in raw.items():
        if k in ("content", "contents", "richText") or any(
            a in k.lower() for a in ("image", "pic", "img")
        ):
            visit({k: v})
    return list(found.values())


def _discussion(raw, key):
    if not isinstance(raw, dict) or not (
        item_id := raw.get("id") or raw.get(key + "Id")
    ):
        raise TencentChannelError(f"上游 {key} 缺少稳定 ID。")
    item = cd.normalize_comment(raw)
    item[key + "_id"] = str(item_id)
    if key == "reply":
        cap = _capture.get()
        if cap is not None and cap[0] == str(item_id):
            cap[1].append((dict(item), _pictures(raw)))
        item["target_reply_id"] = str(raw.get("targetReplyId") or "")
        target = _object_field(raw, "targetUser")
        item["target_user_id"] = str(target.get("id") or target.get("tinyId") or "")
    return item


def _comment(account, raw, feed, sign):
    item = _discussion(raw, "comment")
    item["replies_preview"] = (
        [_discussion(reply, "reply") for reply in _rows(raw, "vecReply")]
        if "vecReply" in raw
        else []
    )
    item["reply_count"] = _total(raw, "replyCount")
    seed = next_value(
        {"hasMore": raw.get("nextPageReply"), "cursor": raw.get("attachInfo")}, "cursor"
    )
    scope = account.scope(_reply_scope(feed, sign, item["comment_id"]))
    item["reply_cursor"] = (
        _cursor(scope, seed, previous=len(item["replies_preview"])) if seed else None
    )
    count = item["reply_count"]
    missing_status = count is None and raw.get("nextPageReply") is None
    missing_replies = count is not None and count > len(item["replies_preview"])
    if not seed and (missing_status or missing_replies):
        item["reply_error"] = "上游未提供该评论的回复游标，无法确认已读完全部回复。"
    return item


async def _read_comments(account, feed, sign, order, pos, size):
    req = {
        "feedId": feed,
        "channelSign": sign,
        "pageSize": size,
        "replyListNum": 1,
        "rankType": order,
    }
    if pos:
        attach, ext = json.loads(pos)
        req["attachInfo"] = attach
        if ext is not None:
            req["extInfo"] = ext
    return await account.read("get_feed_comments", req)


async def _comment_page(account, feed, sign, order, pos, size):
    data = await _read_comments(account, feed, sign, order, pos, size)
    if isinstance(data, dict) and not (data.keys() & {"vecComment", "comments"}):
        counts = [
            data[key] for key in ("totalCommentCount", "commentCount") if key in data
        ]
        if (
            counts
            and all(type(n) in (str, int) and n in (0, "0") for n in counts)
            and not any(
                data.get(key)
                for key in (
                    "error",
                    "code",
                    "ret",
                    "hasMore",
                    "attachInfo",
                    "attchInfo",
                )
            )
            and data.get("isFinish", True) is True
        ):
            data = dict(data, vecComment=[])
        elif not counts:
            raise TencentChannelError("未返回评论列表或总数，可能暂无评论，无法确认。")
    comments = [
        _comment(account, raw, feed, sign)
        for raw in _rows(data, "vecComment", "comments")
    ]
    header = data if isinstance(data, dict) else {}
    attach = next_value(header, "attchInfo", "attachInfo")
    ext = header.get("extInfo")
    if ext is not None and not isinstance(ext, dict):
        raise TencentChannelError("上游返回的评论续页 extInfo 格式异常。")
    after = (
        json.dumps([attach, ext], sort_keys=True, separators=(",", ":"))
        if attach
        else None
    )
    return page(
        comments,
        total=_total(header, "totalCommentCount", "commentCount"),
        next=after,
        feed_id=feed,
        guild_id=sign["guildId"],
        channel_id=sign["channelId"],
    )


async def _find_comment(account, feed, sign, comment_id):
    pos, seen = "", set()
    while pos not in seen and len(seen) < 50:
        seen.add(pos)
        result = await _comment_page(account, feed, sign, 0, pos, 20)
        for comment in result["items"]:
            if comment["comment_id"] == comment_id:
                return comment
        pos = result["next"]
        if not pos:
            raise TencentChannelError("该帖子下没有找到指定评论。")
    raise TencentChannelError("评论分页未能完成，请从目标评论所在页取得 reply_cursor。")


async def _feed(plugin, caller, args):
    action, feed = args["action"], _need(args, "feed_id")
    if "reply_id" in args and (action != "replies" or "image_index" not in args):
        raise TencentChannelError("reply_id 只用于读取回复配图。")
    if "image_index" in args and (
        action not in ("detail", "replies") or not caller.is_admin
    ):
        raise TencentChannelError("仅管理员可读取原帖或回复配图。")
    if action == "replies" and "image_index" in args:
        _need(args, "reply_id")
    if action != "comments" and "order" in args:
        raise TencentChannelError("只有评论列表支持指定排序。")
    if action != "replies" and args.get("comment_id"):
        raise TencentChannelError("只有回复页需要 comment_id。")
    if action == "detail":
        if args.get("cursor"):
            raise TencentChannelError("帖子详情不接受分页游标。")
        raw = await get_raw_feed(plugin, caller, feed)
        guild, channel = await _route(plugin, caller, args, raw)
        item = _feed_item(raw, guild, channel)
        if "image_index" in args:
            from .feed_image import preview

            item["image_path"] = await preview(raw, args["image_index"])
        return page([item], total=1)
    comment_id = _need(args, "comment_id") if action == "replies" else ""
    account = _AccountPages(plugin, caller)
    raw = (
        None
        if args.get("guild") and args.get("channel")
        else await get_raw_feed(plugin, caller, feed)
    )
    guild, channel = await _route(plugin, caller, args, raw)
    if not guild or not channel:
        raise TencentChannelError(
            "原帖没有完整的频道和版块 ID，请指定 guild 和 channel。"
        )
    sign = {"guildId": guild, "channelId": channel}
    if action == "comments":
        order = args.get("order", "default")
        scope = {
            "tool": "txcm_feed",
            "action": action,
            "feed": feed,
            **sign,
            "order": order,
        }

        async def fetch(pos, size):
            ranks = {"default": 0, "oldest": 1, "newest": 2}
            return await _comment_page(account, feed, sign, ranks[order], pos, size)

        return await _paged(account, fetch, args, scope, maximum=20, default=20)
    scope = _reply_scope(feed, sign, comment_id)

    async def replies(pos, size):
        if not pos:
            comment = await _find_comment(account, feed, sign, comment_id)
            if comment.get("reply_error"):
                raise TencentChannelError(comment["reply_error"])
            seed = read_cursor(comment["reply_cursor"], scope=account.scope(scope))
            pos = json.loads(seed)["pos"] if seed else ""
            if comment["replies_preview"] or not pos:
                return page(
                    comment["replies_preview"],
                    total=comment["reply_count"],
                    next=pos or None,
                )
        req = {
            "feedId": feed,
            "channelSign": sign,
            "commentId": comment_id,
            "pageSize": size,
            "attachInfo": pos,
        }
        data = await account.read("get_next_page_replies", req)
        rows = [_discussion(raw, "reply") for raw in _rows(data, "replies", "vecReply")]
        header = data if isinstance(data, dict) else {}
        after = next_value(header, "attachInfo")
        if after == pos:
            raise TencentChannelError("上游重复返回同一评论的回复游标。")
        return page(rows, total=_total(header, "totalReplyCount"), next=after)

    rid = args.get("reply_id")
    matches = []
    token = _capture.set((rid, matches) if rid else None)
    try:
        result = await _paged(account, replies, args, scope, maximum=50, default=20)
    finally:
        _capture.reset(token)
    if rid:
        if len(matches) != 1:
            raise TencentChannelError(
                "当前页未唯一匹配目标回复，请核对回复编号和分页游标。"
            )
        target_item, pics = matches[0]
        if not pics:
            raise TencentChannelError("未识别到该回复的配图。")
        from .feed_image import preview

        result["items"] = [
            {
                **target_item,
                "image_path": await preview({"images": pics}, args["image_index"]),
                "image_count": len(pics),
            }
        ]
    return {
        **result,
        "feed_id": feed,
        "comment_id": comment_id,
        "guild_id": guild,
        "channel_id": channel,
    }


def _url(value):
    if not isinstance(value, str) or any(ch.isspace() or ch == "\\" for ch in value):
        return None
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme in ("http", "https")
            and parsed.hostname
            and not parsed.username
            and not parsed.password
        ):
            return parsed
    except ValueError:
        return None
    return None


def _share_request(url):
    parsed = _url(url)
    if parsed is None or parsed.netloc.lower() not in (
        "pd.qq.com",
        "pd.qq.com:443" if parsed.scheme == "https" else "pd.qq.com:80",
    ):
        raise TencentChannelError("只能解析 pd.qq.com 分享链接。")
    fields = {
        "content_id": "contentId",
        "contentId": "contentId",
        "contentID": "contentId",
        "invite_code": "inviteCode",
        "inviteCode": "inviteCode",
    }
    result = {}
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        if key in fields:
            field = fields[key]
            if not value or field in result:
                raise TencentChannelError("分享链接的长链参数为空或重复。")
            result[field] = value
    return result or {"shortUrl": url}


def _share_url(data):
    if not isinstance(data, dict):
        return ""
    for key in ("url", "feedShareUrl", "shareUrl", "shortUrl", "share_url"):
        if _url(data.get(key)):
            return data[key]
    return ""


async def _share(plugin, caller, args):
    action = args["action"]
    if action == "resolve":
        req = _share_request(_need(args, "url"))
        data = await call_read(plugin, caller, "get_share_info", req)
        if not isinstance(data, dict) or not data:
            raise TencentChannelError("上游没有返回分享信息。")
        guild = _object_field(data, "shareGuildInfo")
        feed = _object_field(data, "shareFeedInfo")
        item = {
            "guild_id": str(guild.get("guildId") or data.get("guildId") or ""),
            "channel_id": str(feed.get("channelId") or data.get("channelId") or ""),
            "feed_id": str(feed.get("feedId") or data.get("feedId") or ""),
            "guild_name": guild.get("guildName"),
            "title": feed.get("title"),
            "business_param": data.get("businessParam"),
        }
        if not any(item.values()):
            raise TencentChannelError("上游未返回可识别的频道或帖子分享信息。")
        return page([item], total=1)
    raw = (
        await get_raw_feed(plugin, caller, _need(args, "feed_id"))
        if action == "feed"
        else None
    )
    guild, channel = await _route(plugin, caller, args, raw)
    req = {"guildId": guild, "isShortLink": True}
    if channel:
        req["channelId"] = channel
    if raw is not None:
        share = _object_field(raw, "share")
        feed_share = _object_field(share, "feedShareInfo")
        feed_links = {
            key: raw[key]
            for key in ("feedShareUrl", "shareUrl", "share_url", "shortUrl")
            if key in raw
        }
        for data in (feed_share, share, feed_links):
            if url := _share_url(data):
                return page([{"url": url}], total=1)
        param = (
            feed_share.get("businessParam")
            or share.get("businessParam")
            or raw.get("businessParam")
        )
        if not isinstance(param, str) or not param:
            raise TencentChannelError(
                "原帖没有分享链接或上游 businessParam，暂不支持生成该帖子链接。"
            )
        req["businessParam"] = param
    if not guild:
        raise TencentChannelError("生成分享链接需要真实频道 ID。")
    data = await call_read(plugin, caller, "get_share_url", req)
    if isinstance(data, dict):
        url = _share_url(data) or _share_url(data.get("shareInfo") or {})
        if url:
            return page([{"url": url}], total=1)
    raise TencentChannelError("上游没有返回可用的分享链接。")


_HANDLERS = {
    "txcm_search": _search,
    "txcm_feeds": _feeds,
    "txcm_feed": _feed,
    "txcm_share": _share,
}


async def dispatch(plugin, caller, name: str, arguments: dict) -> dict:
    try:
        if name not in SPECS:
            raise TencentChannelError(f"未知只读工具：{name}。")
        schema = SPECS[name]["parameters"]
        fields = schema["properties"]
        if not isinstance(arguments, dict) or arguments.keys() - fields.keys():
            raise TencentChannelError("工具参数不是对象或含有未知字段。")
        for key in schema["required"]:
            _need(arguments, key)
        for key, value in arguments.items():
            if key in ("limit", "image_index"):
                if type(value) is not int or value < 1:
                    raise TencentChannelError(f"{key} 必须是正整数。")
            elif not isinstance(value, str) or (
                "enum" in fields[key] and value not in fields[key]["enum"]
            ):
                raise TencentChannelError(f"{key} 参数无效。")
        return await _HANDLERS[name](plugin, caller, arguments)
    except TencentChannelError as exc:
        return error(str(exc))
