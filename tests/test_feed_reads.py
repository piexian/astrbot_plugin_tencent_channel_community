"""在 JSON-RPC 传输边界验证只读工具，不依赖账号或外部 schema 文件。"""

from __future__ import annotations

import asyncio
import importlib
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

PACKAGE = Path(__file__).resolve().parents[1].name
main = importlib.import_module(f"{PACKAGE}.main")
reads = importlib.import_module(f"{PACKAGE}.app.services.feed_reads")
targets = importlib.import_module(f"{PACKAGE}.app.services.targets")
result = importlib.import_module(f"{PACKAGE}.app.utils.tool_result")

SIGN = {"guildId": "101", "channelId": "202"}
CALLER = main.Caller("member", "offline:GroupMessage:test", False, True)


def post(fid):
    return {
        "id": fid,
        "channelInfo": {"sign": SIGN},
        "poster": {"id": "42", "nick": "作者"},
        "contents": [{"type": 1, "textContent": {"text": "正文"}}],
        "createTime": "123",
        "feedType": 1,
        "images": [{"url": "https://media.invalid/image"}],
    }


def comment(cid, seed=None):
    return {
        "id": cid,
        "postUser": {"id": "51", "nick": "评论者"},
        "createTime": "125",
        "content": {"text": "评论"},
        "nextPageReply": bool(seed),
        "attachInfo": seed or "",
    }


def reply(rid):
    return {
        "id": rid,
        "postUser": {"id": "52", "nick": "回复者"},
        "createTime": "126",
        "content": {"text": "回复"},
        "targetReplyId": "r0",
        "targetUser": {"id": "53"},
    }


class Wire:
    def __init__(self):
        self.plugin = main.TencentChannelCommunityPlugin(
            main.Context.__new__(main.Context),
            {
                "account_settings": {"qq_ai_connect_token": "offline-test"},
                "connection_settings": {
                    "mcp_endpoint": "https://fixture.invalid/mcp",
                    "min_request_interval_ms": 0,
                },
                "tool_settings": {"write_allow_users": [CALLER.sender_id]},
            },
        )
        self.calls = []
        self.routes = {
            "get_my_join_guild_info": {
                "msgRspSortGuilds": [
                    {
                        "uint64GuildId": 101,
                        "msgGuildInfo": {
                            "bytesGuildName": "频道甲",
                            "bytesGuildNumber": "显示号",
                        },
                    }
                ]
            },
            "get_guild_channel_list": {
                "guildInfoList": [
                    {
                        "guildId": "101",
                        "channelList": [{"channelId": "202", "channelName": "讨论"}],
                    }
                ]
            },
            "get_feed_detail": lambda req: {"feed": post(req["feedId"])},
        }
        self.plugin._post_json = self.transport

    async def transport(self, url, payload, headers):
        assert payload["method"] == "tools/call"
        name, req = payload["params"]["name"], payload["params"]["arguments"]
        self.calls.append((name, req))
        response = self.routes[name]
        if callable(response):
            response = response(req)
        if "jsonrpc" in response:
            return response
        return {"jsonrpc": "2.0", "result": {"structuredContent": response}}

    def run(self, name, *, caller=CALLER, **args):
        response = asyncio.run(reads.dispatch(self.plugin, caller, name, args))
        assert {"ok", "items", "total", "next", "error"} <= response.keys()
        return response

    def sent(self, name):
        return [params for method, params in self.calls if method == name]


@pytest.fixture
def wire():
    return Wire()


def test_cursor_integrity_and_safe_json():
    scope = {"tool": "test", "route": "101", "order": "hot"}
    token = result.make_cursor("不透明+/=", scope=scope)
    assert result.read_cursor(token, scope=dict(reversed(scope.items()))) == "不透明+/="
    assert (
        result.read_cursor(None, scope=scope)
        == result.read_cursor("", scope=scope)
        == ""
    )
    assert result.make_cursor(None, scope=scope) is None
    changed = ("B" if token[0] == "A" else "A") + token[1:]
    for bad in (changed, token + "=", "!", {}, "中"):
        with pytest.raises(main.TencentChannelError):
            result.read_cursor(bad, scope=scope)
    with pytest.raises(main.TencentChannelError):
        result.read_cursor(token, scope={**scope, "order": "latest"})
    items = [{"feed_id": str(n), "content": '"\\汉字\n' * 1000} for n in range(3)]
    encoded = result.serialize(result.page(items, next=token), max_chars=1100)
    output = json.loads(encoded)
    assert len(encoded) <= 1100 and output["text_truncated"]
    assert output["next"] == token and output["total"] is None
    assert [r["feed_id"] for r in output["items"]] == ["0", "1", "2"]
    impossible = json.loads(
        result.serialize(result.page([{"id": "x" * 2000}]), max_chars=200)
    )
    assert not impossible["ok"] and impossible["next"] is None and impossible["error"]


def test_targets_search_all_joined_pages_and_reject_ambiguity(wire):
    def guilds(req):
        second = req["bytesCookie"] == "next"
        return {
            "guilds": [
                {
                    "guildId": "102" if second else "101",
                    "guildName": "同名",
                    "guildNumber": "展示号" if second else "第一个",
                }
            ],
            "bytesCookie": "" if second else "next",
        }

    wire.routes["get_my_join_guild_info"] = guilds

    def resolve(ref):
        return asyncio.run(targets.resolve_guild_id(wire.plugin, CALLER, ref))

    assert resolve("展示号") == "102" and resolve("id:101") == "101"
    assert [x["bytesCookie"] for x in wire.sent("get_my_join_guild_info")] == [
        "",
        "next",
        "",
        "next",
    ]
    with pytest.raises(main.TencentChannelError, match="不唯一"):
        resolve("同名")
    with pytest.raises(main.TencentChannelError, match="没有找到"):
        resolve("同")
    wire.calls.clear()
    assert (
        asyncio.run(
            targets.resolve_guild_id(wire.plugin, CALLER, "id:987", allow_unjoined=True)
        )
        == "987"
    )
    assert wire.calls == []
    wire.routes["get_my_join_guild_info"] = {
        "guilds": [{"guildId": "101", "guildName": "同名"}],
        "bytesCookie": "loop",
    }
    with pytest.raises(main.TencentChannelError, match="重复"):
        resolve("同名")
    assert resolve("id:101") == "101"
    with pytest.raises(main.TencentChannelError, match="重复"):
        asyncio.run(targets.resolve_guild_id(wire.plugin, CALLER, "id:999"))


def test_target_channel_is_scoped_and_never_picks_first(wire):
    rows = [
        {"channelId": "202", "channelName": "同名"},
        {"channelId": "203", "channelName": "同名"},
    ]
    wire.routes["get_guild_channel_list"] = {
        "guildInfoList": [
            {
                "guildId": "999",
                "channelList": [{"channelId": "204", "channelName": "另一频道"}],
            },
            {"guildId": "101", "channelList": rows},
        ]
    }

    def resolve(ref):
        return asyncio.run(targets.resolve_channel_id(wire.plugin, CALLER, "101", ref))

    assert resolve("202") == "202"
    with pytest.raises(main.TencentChannelError, match="不唯一"):
        resolve("同名")
    with pytest.raises(main.TencentChannelError, match="没有找到"):
        resolve("204")
    assert all(
        req == {"guildIds": ["101"]} for req in wire.sent("get_guild_channel_list")
    )


@pytest.mark.parametrize(
    "by_channel, response_field",
    [
        (False, "feedAttachInfo"),
        (True, "feedAttchInfo"),
        (True, "feedAttachInfo"),
    ],
)
def test_timeline_wire_fields_and_order_binding(wire, by_channel, response_field):
    if by_channel:
        name, field, target = (
            "get_channel_timeline_feeds",
            "feedAttchInfo",
            {"channel": "讨论"},
        )
        base, actual_order = {"channelSign": SIGN, "sortOption": 1}, "latest"
    else:
        name, field, target = "get_guild_feeds", "feedAttachInfo", {}
        base, actual_order = {"guildId": "101", "getType": 1}, "hot"
    wire.routes[name] = lambda req: {
        "feeds": [post("a" if field not in req else "b")],
        response_field: "continue",
        "isFinish": field in req,
    }
    first = wire.run("txcm_feeds", guild="显示号", limit=2, **target)
    assert first["ok"] and first["total"] is None and first["order"] == actual_order
    second = wire.run(
        "txcm_feeds", guild="101", limit=2, cursor=first["next"], **target
    )
    assert second["items"][0]["feed_id"] == "b" and second["next"] is None
    assert (
        "游标"
        in wire.run(
            "txcm_feeds", guild="101", order="replied", cursor=first["next"], **target
        )["error"]
    )
    assert wire.sent(name) == [
        {**base, "count": 2},
        {**base, "count": 2, field: "continue"},
    ]


def test_search_paginates_oversized_server_page_without_losing_rows(wire):
    args = {
        "scope": "feeds",
        "query": "活动",
        "guild": "101",
        "channel": "202",
        "limit": 1,
    }
    wire.routes["get_search_guild_feed"] = lambda req: {
        "unionResult": {
            "guildFeeds": [
                post(i) for i in (["a", "b", "c"] if not req["cookie"] else ["d"])
            ],
            "feedTotal": "4",
            "feedIsEnd": int(bool(req["cookie"])),
            "feedCookie": "second",
        }
    }
    first = wire.run("txcm_search", **args)
    assert first["total"] == 4
    assert (
        "游标"
        in wire.run(
            "txcm_search", **{**args, "query": "另一个查询"}, cursor=first["next"]
        )["error"]
    )
    second = wire.run("txcm_search", **{**args, "limit": 2}, cursor=first["next"])
    third = wire.run("txcm_search", **args, cursor=second["next"])
    assert [
        row["feed_id"] for part in (first, second, third) for row in part["items"]
    ] == ["a", "b", "c", "d"]
    assert third["next"] is None
    base = {
        "guildId": "101",
        "query": "活动",
        "cond": {"channelIds": ["202"]},
        "searchType": {"type": 0, "feedType": 1},
    }
    assert wire.sent("get_search_guild_feed") == [
        {**base, "cookie": pos} for pos in ("", "", "second")
    ]
    wire.routes["get_search_guild_feed"] = {
        "unionResult": {"guildFeeds": [post("a"), post("c")], "feedCookie": "second"}
    }
    assert "变动" in wire.run("txcm_search", **args, cursor=first["next"])["error"]


@pytest.fixture
def ask_http(wire, monkeypatch):
    """保留实际 MCP 客户端，只在 HTTP 会话边界返回离线响应。"""
    monkeypatch.delattr(wire.plugin, "_post_json")

    @asynccontextmanager
    async def post_request(url, **request):
        async def text():
            data = await wire.transport(url, request["json"], request["headers"])
            return json.dumps(data)

        yield SimpleNamespace(status=200, text=text)

    async def get_session():
        return SimpleNamespace(post=post_request)

    monkeypatch.setattr(wire.plugin, "_get_session", get_session)
    return wire


@pytest.mark.parametrize("limit, count", [(1, 1), (None, 5), (30, 8)])
def test_ask_ranks_before_post_and_comment_limits(ask_http, limit, count):
    wire = ask_http
    query = "自习室 位置"
    posts = [post(str(i)) for i in range(9)]
    posts[7]["title"] = "自习室"
    posts[8]["title"] = "位置"
    posts[8]["contents"][0]["textContent"]["text"] = "自习室"
    wire.routes["get_search_guild_feed"] = {
        "unionResult": {
            "guildFeeds": [{"originFeed": p} for p in posts],
            "feedTotal": "90",
            "feedCookie": "unused-search-page",
        }
    }
    comments = [comment(str(i)) for i in range(20)]
    comments[18]["content"] = {"text": "自习室"}
    comments[19]["content"] = {"text": "自习室位置在二楼"}
    wire.routes["get_feed_comments"] = {
        "vecComment": [*comments, {"content": {"text": "窗口外的自习室位置"}}],
        "attchInfo": "unused-comment-page",
    }

    args = {} if limit is None else {"limit": limit}
    answer = wire.run(
        "txcm_search", scope="ask", guild="显示号", channel="讨论", query=query, **args
    )
    assert answer["ok"] and answer["next"] is None and answer["total"] == 90
    assert "首页" in answer["note"] and "全文" in answer["note"]
    expected = ["8", "7", "0", "1", "2", "3", "4", "5"][:count]
    assert [item["feed_id"] for item in answer["items"]] == expected
    for item in answer["items"]:
        assert (item["guild_id"], item["channel_id"]) == ("101", "202")
        assert (item["author"], item["author_id"]) == ("作者", "42")
        assert item["create_time"] == 123
        ids = [c["comment_id"] for c in item["comments"]]
        assert ids == ["19", "18", "0", "1", "2"]
        best = item["comments"][0]
        assert best["content"] == "自习室位置在二楼"
        assert (best["author"], best["author_id"]) == ("评论者", "51")
        assert best["create_time"] == 125
    assert wire.sent("get_search_guild_feed") == [
        {
            "guildId": "101",
            "query": query,
            "searchType": {"type": 0, "feedType": 1},
            "cond": {"channelIds": ["202"]},
            "cookie": "",
        }
    ]
    assert wire.sent("get_feed_comments") == [
        {
            "feedId": fid,
            "channelSign": SIGN,
            "pageSize": 20,
            "rankType": 0,
            "replyListNum": 1,
        }
        for fid in expected
    ]
    assert not wire.sent("get_feed_detail") and not wire.sent("get_next_page_replies")


def test_ask_only_reads_verified_routes_and_reports_per_post_failures(ask_http):
    wire = ask_http
    missing = {"id": "missing", "title": "待确认版块", "guildId": "101"}
    wire.routes["get_search_guild_feed"] = {
        "guildFeeds": [
            missing,
            {"id": "recovered"},
            {"id": "wrong-detail"},
            {"id": "foreign-guild", "guildId": "909", "title": "其他频道"},
            {"id": "foreign-channel", "channelId": "909", "title": "其他版块"},
            {"id": "moved", "channelId": "202"},
            post("unreadable"),
            post("last"),
        ]
    }
    details = {
        "missing": missing,
        "recovered": post("recovered"),
        "wrong-detail": post("another"),
        "moved": {"id": "moved", "guildId": "909", "channelId": "202"},
    }
    wire.routes["get_feed_detail"] = lambda req: {"feed": details[req["feedId"]]}
    wire.routes["get_feed_comments"] = lambda req: (
        {"retCode": 7, "errMsg": "评论不可用"}
        if req["feedId"] == "unreadable"
        else {"vecComment": [comment("readable")]}
    )
    answer = wire.run(
        "txcm_search", scope="ask", guild="101", channel="202", query="主题", limit=8
    )
    assert answer["ok"] and answer["next"] is None
    items = {item["feed_id"]: item for item in answer["items"]}
    for fid, reason in {
        "missing": "路由",
        "wrong-detail": "ID 匹配",
        "foreign-guild": "不一致",
        "foreign-channel": "不一致",
        "moved": "不一致",
        "unreadable": "评论不可用",
    }.items():
        assert items[fid]["comments"] == [] and reason in items[fid]["comments_error"]
    assert items["missing"]["channel_id"] == ""
    assert items["missing"]["title"] == "待确认版块"
    for fid in ("foreign-guild", "foreign-channel", "moved"):
        assert "title" not in items[fid] and "content" not in items[fid]
    for fid in ("recovered", "last"):
        assert items[fid]["comments"][0]["comment_id"] == "readable"
    assert wire.sent("get_feed_detail") == [{"feedId": fid} for fid in details]
    reads = wire.sent("get_feed_comments")
    assert [req["feedId"] for req in reads] == ["recovered", "unreadable", "last"]
    assert all(req["channelSign"] == SIGN for req in reads)


def test_ask_empty_page_and_invalid_scope_arguments(ask_http):
    wire = ask_http
    args = {"scope": "ask", "query": "主题", "guild": "101"}
    for extra in (
        {"cursor": "x"},
        {"cursor": ""},
        {"kind": "guild"},
        {"kind": "all"},
        {"guild": ""},
        {"query": " "},
    ):
        denied = wire.run("txcm_search", **{**args, **extra})
        assert denied == result.error(denied["error"])
    wire.plugin._set_cfg("write_allow_users", [])
    assert "白名单" in wire.run("txcm_search", **args)["error"]
    assert wire.calls == []
    wire.plugin._set_cfg("write_allow_users", [CALLER.sender_id])
    wire.routes["get_search_guild_feed"] = {
        "unionResult": {"guildFeeds": [], "feedTotal": 0}
    }
    empty = wire.run("txcm_search", **args, kind="feed")
    assert empty["ok"] and empty["items"] == []
    assert empty["total"] == 0 and empty["next"] is None
    assert [name for name, _ in wire.calls] == [
        "get_my_join_guild_info",
        "get_search_guild_feed",
    ]
    assert "cond" not in wire.sent("get_search_guild_feed")[0]


@pytest.mark.parametrize("change", ["account", "revoke"])
@pytest.mark.parametrize(
    "stage", ["guild-page", "search", "detail", "last-comment", "failed-comment"]
)
def test_ask_discards_material_on_revocation_or_switch(ask_http, change, stage):
    wire = ask_http
    private = "不应返回的问答材料"
    search = {
        "guildFeeds": [{**post("private-feed"), "title": private}, {"id": "last"}]
    }
    comments = {
        "vecComment": [{**comment("private-comment"), "content": {"text": private}}]
    }
    wire.routes["get_search_guild_feed"] = search
    wire.routes["get_feed_comments"] = comments

    def changed(response):
        if change == "account":
            wire.plugin._set_cfg("qq_ai_connect_token", "second-offline-account")
        else:
            wire.plugin._set_cfg("write_allow_users", [])
        return response

    if stage == "guild-page":
        wire.routes["get_my_join_guild_info"] = lambda req: changed(
            {"guilds": [], "bytesCookie": "old-account-page"}
        )
    elif stage == "search":
        wire.routes["get_search_guild_feed"] = lambda req: changed(search)
    elif stage == "detail":
        wire.routes["get_feed_detail"] = lambda req: changed({"feed": post("last")})
    else:
        last = (
            comments if stage == "last-comment" else {"retCode": 7, "errMsg": private}
        )
        wire.routes["get_feed_comments"] = lambda req: (
            changed(last) if req["feedId"] == "last" else comments
        )

    failed = wire.run("txcm_search", scope="ask", guild="101", query="问答")
    assert failed == result.error(failed["error"])
    assert ("切换" if change == "account" else "白名单") in failed["error"]
    assert private not in json.dumps(failed, ensure_ascii=False)
    methods = [
        "get_my_join_guild_info",
        "get_search_guild_feed",
        "get_feed_comments",
        "get_feed_detail",
        "get_feed_comments",
    ]
    stop = {
        "guild-page": 1,
        "search": 2,
        "detail": 4,
        "last-comment": 5,
        "failed-comment": 5,
    }[stage]
    assert [name for name, _ in wire.calls] == methods[:stop]


@pytest.mark.parametrize("window", ["throttle", "session", "backoff", "rate_limit"])
def test_ask_rechecks_caller_before_http_post(ask_http, monkeypatch, window):
    wire = ask_http
    plugin = wire.plugin
    wire.routes["get_search_guild_feed"] = {"guildFeeds": [post("private")]}
    transient = {"jsonrpc": "2.0", "error": {"message": "timeout"}}
    limited = {
        "jsonrpc": "2.0",
        "result": {
            "isError": True,
            "content": [{"type": "text", "text": "code(0):153"}],
        },
    }
    retry = window in ("rate_limit", "backoff")
    wire.routes["get_feed_comments"] = lambda req: (
        (limited if window == "rate_limit" else transient)
        if retry and len(wire.sent("get_feed_comments")) == 1
        else {"vecComment": [comment("private-comment")]}
    )
    if window == "throttle":
        plugin._set_cfg("min_request_interval_ms", 60_000)

    session = plugin._get_session

    async def get_session():
        if window == "session" and wire.sent("get_search_guild_feed"):
            plugin._set_cfg("write_allow_users", [])
        return await session()

    async def sleep(delay):
        if wire.sent("get_search_guild_feed"):
            plugin._set_cfg("write_allow_users", [])

    monkeypatch.setattr(plugin, "_get_session", get_session)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    denied = wire.run("txcm_search", scope="ask", guild="101", query="主题")
    assert denied == result.error(denied["error"]) and "白名单" in denied["error"]
    posted = [r["feedId"] for r in wire.sent("get_feed_comments")]
    assert posted == (["private"] if retry else [])


def test_global_search_resumes_with_session_and_rejects_missing_cursor(wire):
    args = {"scope": "global", "kind": "author", "query": "作者"}
    wire.routes["search_guild_content"] = lambda req: {
        "tabContentResult": [{"resultItems": [{"id": "42", "name": "作者甲"}]}],
        "sessionInfo": "global-next",
        "isEnd": "1" if "sessionInfo" in req else "0",
    }
    first = wire.run("txcm_search", **args)
    assert first["items"][0]["author_id"] == "42" and first["total"] is None
    assert (
        "游标"
        in wire.run("txcm_search", **{**args, "kind": "guild"}, cursor=first["next"])[
            "error"
        ]
    )
    assert wire.run("txcm_search", **args, cursor=first["next"])["next"] is None
    base = {"keyWord": "作者", "tab": {"tabMask": "5"}}
    assert wire.sent("search_guild_content") == [
        base,
        {**base, "sessionInfo": "global-next"},
    ]
    wire.routes["search_guild_content"] = {"tabContentResult": [], "isEnd": 0}
    assert "没有返回续页游标" in wire.run("txcm_search", **args)["error"]


@pytest.mark.parametrize(
    "kind, target, enum",
    [
        ("guild", {}, "GUILD"),
        ("feed", {}, "ALL_FEEDS"),
        ("feed", {"guild": "101", "channel": "202"}, "CHANNEL_FEEDS"),
    ],
)
def test_semantic_enum_and_actual_gateway_errors(wire, kind, target, enum):
    args = {"scope": "semantic", "query": "主题", "kind": kind, "limit": 99, **target}
    wire.routes["vector_search"] = {
        ("feedIds" if kind == "feed" else "guildIds"): ["99"]
    }
    assert wire.run("txcm_search", **args)["items"] == [{kind + "_id": "99"}]
    expected = {
        "query": "主题",
        "searchType": "VECTOR_SEARCH_TYPE_" + enum,
        "limit": 20,
    }
    if target:
        expected.update(guildId="101", channelIds=["202"])
    assert wire.sent("vector_search") == [expected]
    wire.routes["vector_search"] = {
        "jsonrpc": "2.0",
        "result": {"isError": True, "_meta": {"AdditionalFields": {"retCode": 130001}}},
    }
    failed = wire.run("txcm_search", **args)
    assert (
        not failed["ok"] and "130001" in failed["error"] and "不可用" in failed["error"]
    )
    wire.routes["vector_search"] = {"retCode": 151, "errMsg": "登录态无效"}
    assert "登录态无效" in wire.run("txcm_search", **args)["error"]
    assert len(wire.sent("vector_search")) == 3


def test_raw_detail_verifies_id_and_preserves_media(wire):
    assert asyncio.run(reads.get_raw_feed(wire.plugin, CALLER, "f1")) == post("f1")
    detail = wire.run("txcm_feed", action="detail", feed_id="f1")["items"][0]
    assert (
        detail["feed_id"],
        detail["guild_id"],
        detail["channel_id"],
        detail["author_id"],
        detail["create_time"],
    ) == ("f1", "101", "202", "42", 123)
    wire.routes["get_feed_detail"] = {"feed": post("other")}
    with pytest.raises(main.TencentChannelError, match="ID 匹配"):
        asyncio.run(reads.get_raw_feed(wire.plugin, CALLER, "f1"))
    wire.routes["get_feed_detail"] = {"feed": {"id": "f1", "poster": {"id": "42"}}}
    assert (
        "完整的频道和版块"
        in wire.run("txcm_feed", action="comments", feed_id="f1")["error"]
    )
    assert not wire.sent("get_feed_comments")


def test_comments_and_replies_have_separate_scoped_cursors(wire):
    ext = {"mapBytesInfo": [{"key": "opaque", "value": "AQ=="}]}
    c2 = {**comment("c2", "only-c2"), "vecReply": [reply("preview")], "replyCount": 2}
    wire.routes["get_feed_comments"] = lambda req: {
        "vecComment": [comment("c1", "only-c1"), c2] if "attachInfo" not in req else [],
        "attchInfo": "comment-page",
        "extInfo": ext,
        "isFinish": "attachInfo" in req,
        "totalCommentCount": "2",
    }
    wire.routes["get_next_page_replies"] = lambda req: {
        "replies": [reply("r1")],
        "hasMore": req["attachInfo"] == "only-c2",
        "attachInfo": "reply-page",
    }
    args = {"feed_id": "f1", "order": "oldest", "action": "comments"}
    first = wire.run("txcm_feed", **args)
    assert first["total"] == 2 and [c["comment_id"] for c in first["items"]] == [
        "c1",
        "c2",
    ]
    selected = first["items"][1]
    assert (
        selected["author_id"],
        selected["create_time"],
        selected["replies_preview"][0]["reply_id"],
    ) == ("51", 125, "preview")
    assert wire.run("txcm_feed", **args, cursor=first["next"])["next"] is None
    assert wire.sent("get_feed_comments")[1] == {
        "channelSign": SIGN,
        "feedId": "f1",
        "rankType": 1,
        "replyListNum": 1,
        "pageSize": 20,
        "attachInfo": "comment-page",
        "extInfo": ext,
    }
    replies = {"action": "replies", "feed_id": "f1", "comment_id": "c2"}
    for bad_args, cursor in [
        ({**replies, "comment_id": "c1"}, selected["reply_cursor"]),
        ({**replies, "feed_id": "f2"}, selected["reply_cursor"]),
        (replies, first["next"]),
    ]:
        assert "游标" in wire.run("txcm_feed", **bad_args, cursor=cursor)["error"]
    r1 = wire.run("txcm_feed", **replies, cursor=selected["reply_cursor"])
    r2 = wire.run("txcm_feed", **replies, cursor=r1["next"])
    row = r1["items"][0]
    assert (
        row["reply_id"],
        row["author_id"],
        row["create_time"],
        row["target_reply_id"],
        row["target_user_id"],
    ) == ("r1", "52", 126, "r0", "53")
    assert r2["next"] is None and r1["total"] is None
    params = {"feedId": "f1", "channelSign": SIGN, "commentId": "c2", "pageSize": 20}
    assert wire.sent("get_next_page_replies") == [
        {**params, "attachInfo": s} for s in ("only-c2", "reply-page")
    ]


def test_replies_without_cursor_locates_exact_comment_across_pages(wire):
    def comments(req):
        if "attachInfo" not in req:
            return {
                "vecComment": [comment("another", "wrong-thread")],
                "attchInfo": "comment-next",
            }
        assert req["attachInfo"] == "comment-next"
        return {"vecComment": [comment("target", "target-seed")]}

    wire.routes["get_feed_comments"] = comments
    wire.routes["get_next_page_replies"] = {
        "vecReply": [reply("r")],
        "totalReplyCount": 1,
    }
    args = {"action": "replies", "feed_id": "f1", "comment_id": "target"}
    r = wire.run("txcm_feed", **args)
    assert r["items"][0]["reply_id"] == "r" and r["total"] == 1
    assert wire.sent("get_next_page_replies")[0]["attachInfo"] == "target-seed"
    assert (
        "没有找到"
        in wire.run("txcm_feed", **{**args, "comment_id": "unknown"})["error"]
    )
    wire.routes["get_feed_comments"] = {
        "vecComment": [{**comment("target"), "nextPageReply": True}]
    }
    assert "游标" in wire.run("txcm_feed", **args)["error"]
    wire.routes["get_feed_comments"] = {
        "vecComment": [{"id": "target", "replyCount": 5}]
    }
    assert "游标" in wire.run("txcm_feed", **args)["error"]
    assert len(wire.sent("get_next_page_replies")) == 1


def test_sharing_uses_original_link_or_opaque_business_param(wire):
    url = "https://pd.qq.com/s/abc"
    wire.routes["get_share_url"] = {"shareInfo": {"url": url}}
    assert wire.run("txcm_share", action="guild", guild="显示号")["items"] == [
        {"url": url}
    ]
    wire.routes["get_feed_detail"] = {
        "feed": {**post("f1"), "url": "https://media.invalid/image"}
    }
    assert (
        "businessParam" in wire.run("txcm_share", action="feed", feed_id="f1")["error"]
    )
    wire.routes["get_feed_detail"] = {
        "feed": {**post("f1"), "share": {"feedShareInfo": {"url": url}}}
    }
    assert wire.run("txcm_share", action="feed", feed_id="f1")["items"] == [
        {"url": url}
    ]
    wire.routes["get_feed_detail"] = {
        "feed": {**post("f1"), "share": {"businessParam": "AQIDBA=="}}
    }
    assert wire.run("txcm_share", action="feed", feed_id="f1")["items"] == [
        {"url": url}
    ]
    assert wire.sent("get_share_url") == [
        {"guildId": "101", "isShortLink": True},
        {**SIGN, "isShortLink": True, "businessParam": "AQIDBA=="},
    ]


def test_resolve_share_short_and_long_use_exclusive_fields(wire):
    wire.routes["get_share_info"] = {
        "shareGuildInfo": {"guildId": "101"},
        "shareFeedInfo": {"feedId": "f1", "channelId": "202"},
    }
    for url in [
        "https://pd.qq.com/s/abc",
        "https://pd.qq.com/share?invite_code=a%2Bb&contentID=f1",
    ]:
        item = wire.run("txcm_share", action="resolve", url=url)["items"][0]
        assert (item["guild_id"], item["channel_id"], item["feed_id"]) == (
            "101",
            "202",
            "f1",
        )
    for url in [
        "https://wrong.invalid/x",
        "https://pd.qq.com@other.invalid/x",
        "https://pd.qq.com/share?contentId=1&content_id=2",
    ]:
        assert not wire.run("txcm_share", action="resolve", url=url)["ok"]
    assert wire.sent("get_share_info") == [
        {"shortUrl": "https://pd.qq.com/s/abc"},
        {"contentId": "f1", "inviteCode": "a+b"},
    ]


def test_denial_and_bad_pages_never_look_like_empty_success(wire):
    wire.plugin._set_cfg("write_allow_users", [])
    for name, args in [
        ("txcm_search", {"scope": "global", "query": "key"}),
        ("txcm_feeds", {"guild": "101"}),
        ("txcm_feed", {"action": "detail", "feed_id": "f1"}),
        ("txcm_share", {"action": "guild", "guild": "101"}),
    ]:
        fail = wire.run(name, **args)
        assert fail == result.error(fail["error"]) and "白名单" in fail["error"]
    assert wire.calls == []
    wire.plugin._set_cfg("write_allow_users", [CALLER.sender_id])
    wire.routes["get_guild_feeds"] = {"feeds": [], "hasMore": True}
    assert "续页游标" in wire.run("txcm_feeds", guild="101")["error"]
    wire.routes["get_guild_feeds"] = {"unrecognized": []}
    assert "列表" in wire.run("txcm_feeds", guild="101")["error"]
    wire.routes["get_guild_feeds"] = {"feeds": []}
    empty = wire.run("txcm_feeds", guild="101", order="latest")
    assert (
        empty["ok"]
        and empty["items"] == []
        and empty["total"] is None
        and empty["order"] == "latest"
    )
    assert wire.sent("get_guild_feeds")[-1]["getType"] == 2
    wire.routes["get_guild_feeds"] = {"feeds": [post("a")], "totalFeedsCount": 4}
    incomplete = wire.run("txcm_feeds", guild="101")
    assert incomplete["total"] == 4 and incomplete["next"] is None
    assert [item["feed_id"] for item in incomplete["items"]] == ["a"]
    assert "没有续页游标" in incomplete["pagination_note"]


def test_account_binding_is_private_and_does_not_change_public_scopes(wire):
    query = {"tool": "txcm_test", "action": "page"}
    public = result.make_cursor("public-position", scope=query)
    bound = result.account_scope(wire.plugin, CALLER, query)
    assert result.account_scope(wire.plugin, CALLER, query) == bound
    assert query == {"tool": "txcm_test", "action": "page"}
    for private in (wire.plugin._token(), CALLER.sender_id, CALLER.umo):
        assert private not in json.dumps(bound)
    wire.plugin._set_cfg("qq_ai_connect_token", "second-offline-account")
    assert result.account_scope(wire.plugin, CALLER, query) != bound
    assert result.read_cursor(public, scope=query) == "public-position"


@pytest.mark.parametrize("change", ["account", "sender", "umo"])
def test_changed_principal_cannot_forward_old_page_or_thread_cursors(wire, change):
    def listing(rows, items, field):
        return {rows: items, field: "old-position"}

    wire.routes.update(
        {
            "get_guild_feeds": listing("feeds", [post("f1")], "feedAttachInfo"),
            "get_channel_timeline_feeds": listing(
                "feeds", [post("f1")], "feedAttchInfo"
            ),
            "get_search_guild_feed": {
                "unionResult": listing("guildFeeds", [post("f1")], "feedCookie")
            },
            "search_guild_content": listing(
                "tabContentResult", [{"resultItems": [{"id": "101"}]}], "sessionInfo"
            ),
            "vector_search": {"feedIds": ["f1", "f2"]},
            "get_feed_comments": listing(
                "vecComment", [comment("c1", "old-seed")], "attchInfo"
            ),
            "get_next_page_replies": listing("replies", [reply("r1")], "attachInfo"),
        }
    )
    cases = [
        ("txcm_feeds", {"guild": "101"}),
        ("txcm_feeds", {"guild": "101", "channel": "202"}),
        ("txcm_search", {"scope": "feeds", "query": "x", "guild": "101"}),
        ("txcm_search", {"scope": "global", "query": "x"}),
        ("txcm_search", {"scope": "semantic", "query": "x", "limit": 1}),
        ("txcm_feed", {"action": "comments", "feed_id": "f1"}),
    ]
    attempts = []
    for name, args in cases:
        old = wire.run(name, **args)
        assert old["ok"] and old["next"]
        attempts.append((name, {**args, "cursor": old["next"]}))
        if args.get("action") == "comments":
            seed = old["items"][0]["reply_cursor"]
            thread = {**args, "action": "replies", "comment_id": "c1"}
            following = wire.run(name, **thread, cursor=seed)["next"]
            assert seed and following
            attempts.extend(
                (name, {**thread, "cursor": token}) for token in (seed, following)
            )

    caller = CALLER
    if change == "account":
        wire.plugin._set_cfg("qq_ai_connect_token", "second-offline-account")
    elif change == "sender":
        caller = main.Caller("other", CALLER.umo, False, True)
        wire.plugin._set_cfg("write_allow_users", [CALLER.sender_id, caller.sender_id])
    else:
        caller = main.Caller(
            CALLER.sender_id, "offline:GroupMessage:other", False, True
        )
    for name, args in attempts:
        wire.calls.clear()
        denied = wire.run(name, caller=caller, **args)
        assert not denied["ok"] and "游标" in denied["error"]
        assert all(
            method
            in {"get_my_join_guild_info", "get_guild_channel_list", "get_feed_detail"}
            for method, _ in wire.calls
        )
        assert "old-position" not in json.dumps(
            wire.calls
        ) and "old-seed" not in json.dumps(wire.calls)
    # 身份变化后的首页仍有正常的读取权限。
    assert wire.run("txcm_search", caller=caller, scope="global", query="x")["ok"]


def test_valid_cursor_still_requires_current_whitelist(wire):
    wire.routes["search_guild_content"] = {
        "tabContentResult": [],
        "sessionInfo": "old-position",
    }
    args = {"scope": "global", "query": "x"}
    token = wire.run("txcm_search", **args)["next"]
    wire.calls.clear()
    wire.plugin._set_cfg("write_allow_users", [])
    denied = wire.run("txcm_search", **args, cursor=token)
    assert "白名单" in denied["error"] and wire.calls == []


def test_inflight_comment_response_cannot_mint_cursors_for_new_account(wire):
    def switch_before_response(req):
        wire.plugin._set_cfg("qq_ai_connect_token", "second-offline-account")
        return {"vecComment": [comment("c1", "old-seed")], "attchInfo": "old-position"}

    wire.routes["get_feed_comments"] = switch_before_response
    failed = wire.run("txcm_feed", action="comments", feed_id="f1")
    assert not failed["ok"] and "变更" in failed["error"]
    assert failed["items"] == [] and failed["next"] is None
    assert not wire.sent("get_next_page_replies")


@pytest.mark.parametrize("pause_at", ["throttle", "backoff", "rate_limit", "session"])
@pytest.mark.parametrize("switch", [True, False], ids=["changed", "unchanged"])
def test_account_at_pagination_post(wire, monkeypatch, caplog, pause_at, switch):
    plugin = wire.plugin
    args = {"scope": "global", "query": "活动"}
    wire.routes["search_guild_content"] = {
        "tabContentResult": [],
        "sessionInfo": "old-page",
    }
    first = wire.run("txcm_search", **args)
    assert first["ok"] and first["next"]
    args["cursor"] = first["next"]
    monkeypatch.delattr(plugin, "_post_json")
    if pause_at == "throttle":
        plugin._set_cfg("min_request_interval_ms", 60_000)
    posts = []

    @asynccontextmanager
    async def post_request(url, **request):
        posts.append(request["json"]["params"]["arguments"]["sessionInfo"])

        async def text():
            if pause_at == "backoff" and len(posts) == 1:
                return json.dumps({"error": {"message": f"timeout: {plugin._token()}"}})
            if pause_at == "rate_limit" and len(posts) == 1:
                return '{"result":{"isError":true,"content":[{"type":"text","text":"code(0):153"}]}}'
            return '{"result":{"structuredContent":{"tabContentResult":[],"isEnd":1}}}'

        yield SimpleNamespace(status=200, text=text)

    async def check():
        waiting, resume = asyncio.Event(), asyncio.Event()

        async def pause():
            waiting.set()
            await resume.wait()

        async def sleep(delay):
            assert (delay == 70) == (pause_at == "rate_limit")
            await pause()

        async def get_session():
            if pause_at == "session":
                await pause()
            return SimpleNamespace(post=post_request)

        monkeypatch.setattr(asyncio, "sleep", sleep)
        monkeypatch.setattr(plugin, "_get_session", get_session)
        task = asyncio.create_task(reads.dispatch(plugin, CALLER, "txcm_search", args))
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            before = ["old-page"] if pause_at in ("backoff", "rate_limit") else []
            assert posts == before
            if switch:
                plugin._set_cfg("qq_ai_connect_token", "second-offline-account")
        finally:
            resume.set()
        outcome = await asyncio.wait_for(task, 2)
        if switch:
            assert posts == before
            assert not outcome["ok"] and "账号已切换" in outcome["error"]
        else:
            assert posts == [*before, "old-page"] and outcome["ok"]

    asyncio.run(check())
    for marker in ("offline-test", "second-offline-account"):
        assert marker not in caplog.text


def test_empty_comments_with_zero_count(wire):
    for payload, ok in [
        ({"totalCommentCount": "0"}, True),
        ({"commentCount": 0}, True),
        ({}, False),
        ({"commentCount": 3}, False),
        ({"commentCount": 0, "error": "denied"}, False),
        ({"vecComment": None}, False),
    ]:
        wire.routes["get_feed_comments"] = lambda req: payload
        result = wire.run("txcm_feed", action="comments", feed_id="f1")
        assert result["ok"] is ok
        if ok:
            assert result["items"] == [] and result["total"] == 0


def test_reply_image_by_id(wire, monkeypatch):
    from astrbot_plugin_tencent_channel_community.app.services import feed_image

    url = "https://channel.qpic.cn/test"

    async def stub(raw, index):
        assert raw["images"] == [{"picUrl": url}] and index == 1
        return "private-preview"

    monkeypatch.setattr(feed_image, "preview", stub)
    wire.routes["get_feed_comments"] = lambda req: {
        "vecComment": [
            {
                **comment("c1", "seed"),
                "vecReply": [{**reply("r1"), "images": [{"picUrl": url}]}],
                "replyCount": 1,
            }
        ]
    }
    args = dict(
        action="replies", feed_id="f1", comment_id="c1", reply_id="r1", image_index=1
    )
    admin = main.Caller("admin", "offline:FriendMessage:test", True, True)
    assert not wire.run("txcm_feed", **args)["ok"]
    res = wire.run("txcm_feed", caller=admin, **args)
    assert res["ok"], res
    assert res["items"][0]["image_path"] == "private-preview"
    args["reply_id"] = "wrong"
    assert not wire.run("txcm_feed", caller=admin, **args)["ok"]


def test_rich_reply_pictures():
    img = {
        "picUrl": "https://channel.qpic.cn/full",
        "vecImageUrl": [{"url": "https://channel.qpic.cn/thumb"}],
    }
    assert reads._pictures({"richContents": {"images": [img]}}) == [img]


def test_detail_image_by_index_admin_only(wire, monkeypatch):
    from astrbot_plugin_tencent_channel_community.app.services import feed_image

    async def stub(raw, index):
        assert raw["images"][0]["picUrl"].endswith("/a") and index == 1
        return "/tmp/preview-test.jpg"

    monkeypatch.setattr(feed_image, "preview", stub)
    wire.routes["get_feed_detail"] = {
        "feed": {**post("f1"), "images": [{"picUrl": "https://channel.qpic.cn/a"}]}
    }
    admin = main.Caller("admin", "offline:FriendMessage:test", True, True)
    denied = wire.run("txcm_feed", action="detail", feed_id="f1", image_index=1)
    assert not denied["ok"]
    ok = wire.run(
        "txcm_feed", caller=admin, action="detail", feed_id="f1", image_index=1
    )
    assert ok["ok"] and ok["items"][0]["image_path"] == "/tmp/preview-test.jpg"
    bad = wire.run(
        "txcm_feed", caller=admin, action="detail", feed_id="f1", image_index=0
    )
    assert not bad["ok"]
