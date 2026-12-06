"""通过真实插件的 JSON-RPC 边界检查内容写操作，不使用腾讯账号。"""

from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1].name
main = importlib.import_module(f"{PACKAGE}.main")
writes = importlib.import_module(f"{PACKAGE}.app.services.feed_writes")
reads = importlib.import_module(f"{PACKAGE}.app.services.feed_reads")
constants = importlib.import_module(f"{PACKAGE}.app.core.constants")

SIGN = {"guildId": "101", "channelId": "202"}
ME, MEMBER, OTHER = "100000000000000001", "100000000000000002", "100000000000000003"
LISTED = main.Caller("9001", "offline:GroupMessage:room", False, True)
ADMIN = main.Caller("9002", "offline:GroupMessage:room", True, True)
ROUTE = {
    "id": "f1",
    "createTime": "110",
    "poster": {"id": ME},
    "channelInfo": {"sign": SIGN},
}


def thread_entry(item_id, author, created, **more):
    return {
        "id": item_id,
        "postUser": {"tinyId": author, "nick": "示例"},
        "createTime": created,
        "likeInfo": {"id": item_id, "count": 8, "status": 0},
        **more,
    }


class Gateway:
    def __init__(self):
        self.plugin = main.TencentChannelCommunityPlugin(
            main.Context.__new__(main.Context),
            {
                "qq_ai_connect_token": "offline-fixture",
                "mcp_endpoint": "https://offline.invalid/mcp",
                "min_request_interval_ms": 0,
                "enable_write_tools": True,
                "enable_high_risk_tools": True,
                "write_allow_users": [LISTED.sender_id],
            },
        )
        self.calls = []
        self.guild = {
            "uint64GuildId": "101",
            "msgGuildInfo": {"bytesGuildName": "频道甲", "bytesGuildNumber": "展示号"},
            "guildUserInfo": {"uint64Tinyid": ME},
        }
        self.feed = {
            "feedId": "f1",
            "createTime": 110,
            "feedType": 2,
            "poster": {"tinyId": ME, "nick": "甲", "badges": ["只读"]},
            "share": {"channelShareInfo": {"channelSign": SIGN}},
            "contents": [{"type": 1, "textContent": {"text": "旧正文"}}],
            "title": "原题",
            "statistics": {"unknown": 42},
        }
        self.reply = thread_entry("r2", OTHER, "113", targetReplyId="earlier")
        self.comment = thread_entry(
            "c1",
            MEMBER,
            "111",
            vecReply=[thread_entry("r1", ME, "112")],
            attachInfo="only-c1",
            nextPageReply=True,
            replyCount=2,
        )
        self.routes = {
            "get_my_join_guild_info": {"msgRspSortGuilds": [self.guild]},
            "get_guild_channel_list": {
                "guildInfoList": [
                    {
                        "guildId": "101",
                        "channelList": [
                            {"channelId": "202", "channelName": "讨论"},
                            {"channelId": "203", "channelName": "归档"},
                        ],
                    }
                ]
            },
            "get_feed_detail": {"feed": self.feed},
            "get_feed_comments": {"vecComment": [self.comment]},
            "get_next_page_replies": {"replies": [self.reply], "isEnd": True},
            "get_user_info": {"msgUserInfo": {"uint64Tinyid": ME}},
            "alter_feed": {"retCode": 0},
            "del_feed": {"retCode": 0},
            "move_feed": {"retCode": 0},
            "batch_essence": {"retCode": 0},
            "top_feed_action": {"retCode": 0},
            "do_like": {"retCode": 0},
            "publish_feed": {"feedId": "published", "createTime": "300"},
            "do_comment": {"commentId": "confirmed-comment"},
            "do_reply": {"replyId": "confirmed-reply"},
            "do_feed_prefer": {"preferCount": 10},
            "push_essence_feed": {"remainCount": 2},
        }
        self.plugin._post_json = self.post

    async def post(self, url, payload, headers):
        assert payload["method"] == "tools/call" and payload["jsonrpc"] == "2.0"
        name, params = payload["params"]["name"], payload["params"]["arguments"]
        self.calls.append((name, params))
        response = self.routes[name]
        response = response(params) if callable(response) else response
        return {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {
                "content": [
                    {"type": "text", "text": "code(0):0"},
                    {
                        "type": "text",
                        "text": "message(返回信息):" + json.dumps(response),
                    },
                ]
            },
        }

    def run(self, tool, *, caller=LISTED, **args):
        result = asyncio.run(writes.dispatch(self.plugin, caller, tool, args))
        assert {"ok", "error", "items", "next", "total"} <= result.keys()
        return result

    def sent(self, name):
        return [req for method, req in self.calls if method == name]

    @property
    def write_calls(self):
        return [call for call in self.calls if call[0] in constants.WRITE_TOOLS]

    def only_write(self, name):
        ((method, args),) = self.write_calls
        assert method == name
        return args


@pytest.fixture
def gw():
    return Gateway()


def plain(body):
    return "".join(node["text_content"]["text"] for node in body["contents"])


@pytest.mark.parametrize(
    "content, kind",
    [
        ({"content": "plain text"}, 1),
        ({"title": "题", "content": "正文"}, 2),
        ({"title": "主题", "markdown_content": "## markdown"}, 2),
    ],
)
def test_publish_uses_bound_author_and_gateway_route(gw, content, kind):
    """短帖和 Markdown 的正文片段取自 CLI 1.0.10 回环请求，外层路由按网关字段检查。"""
    result = gw.run(
        "txcm_publish", action="publish", guild="展示号", channel="讨论", **content
    )
    assert result["ok"] and result["items"][0]["feedId"] == "published"
    request = gw.only_write("publish_feed")
    assert request["feed"] == {"poster": {"id": ME}, "channelInfo": {"sign": SIGN}}
    full = json.loads(request["jsonFeed"])
    assert full["id"] == "" and full["createTime"] == 0
    assert full["poster"]["id"] == ME != LISTED.sender_id
    assert full["channelInfo"]["sign"] == {"guild_id": "101", "channel_id": "202"}
    assert full["feed_type"] == kind
    if kind == 1:
        assert full["title"] == {"contents": None}
    else:
        assert plain(full["title"]) == content["title"]
    if "content" in content:
        assert full["contents"] == {
            "contents": [
                {
                    "pattern_id": "",
                    "text_content": {"text": content["content"]},
                    "type": 1,
                }
            ]
        }
    else:
        assert full["contents"] == {
            "is_markdown": True,
            "source_markdown": content["markdown_content"],
        }


def test_edit_projects_response_and_preserves_media_and_order(gw):
    image_url = "https://offline.invalid/image"
    video_url = "https://offline.invalid/video"
    image = {"picUrl": image_url, "picId": "pid", "width": 88, "displayIndex": 1}
    video = {"fileId": "vid", "playUrl": video_url, "displayIndex": 0}
    gw.feed.update(
        images=[{**image, "other": "read-only"}],
        videos=[{**video, "cover": {"picUrl": image_url}}],
        contents={"contents": gw.feed["contents"], "images": [{"picUrl": image_url}]},
    )
    assert gw.run("txcm_publish", action="edit", feed_id="f1", content="新正文")["ok"]
    req = gw.only_write("alter_feed")
    assert req["feed"] == ROUTE
    full = json.loads(req["jsonFeed"])
    assert full["id"] == "f1" and full["feed_type"] == 2 and full["createTime"] == 110
    assert plain(full["title"]) == "原题" and plain(full["contents"]) == "新正文"
    assert full["contents"]["images"] == [{"picUrl": image_url}]
    assert full["images"] == [
        {"picId": "pid", "picUrl": image_url, "width": 88, "display_index": 1}
    ]
    assert full["videos"] == [
        {
            "fileId": "vid",
            "playUrl": video_url,
            "display_index": 0,
            "cover": {"picUrl": image_url},
        }
    ]
    assert "statistics" not in full and full["poster"] == {"id": ME}
    assert set(req) == {"feed", "jsonFeed"}


def test_cli_edit_retains_original_image_without_new_upload(gw):
    """只比对 CLI 1.0.10 编辑回环中可复现的 jsonFeed 字段，不重建客户端排版。"""
    url = "https://offline.invalid/image"
    gw.feed.update(
        title="old",
        createTime="100",
        images=[{"picId": "old-image", "picUrl": url, "width": 44, "height": 77}],
    )
    result = gw.run("txcm_publish", action="edit", feed_id="f1", content="new body")
    assert result["ok"]
    req = gw.only_write("alter_feed")
    assert set(req) == {"feed", "jsonFeed"}
    feed = json.loads(req["jsonFeed"])
    assert feed["id"] == "f1" and feed["createTime"] == 100 and feed["feed_type"] == 2
    assert feed["title"] == {
        "contents": [{"pattern_id": "", "text_content": {"text": "old"}, "type": 1}]
    }
    assert feed["contents"] == {
        "contents": [
            {"pattern_id": "", "text_content": {"text": "new body"}, "type": 1}
        ]
    }
    assert feed["images"] == [
        {
            "display_index": 0,
            "height": 77,
            "picId": "old-image",
            "picUrl": url,
            "width": 44,
        }
    ]


def test_edit_keeps_explicit_positions_for_multiple_images(gw):
    images = [
        {"picId": "a", "picUrl": "https://offline.invalid/a", "display_index": 3},
        {"picId": "b", "picUrl": "https://offline.invalid/b", "display_index": 1},
    ]
    gw.feed.update(images=images, imageCount=2)
    result = gw.run("txcm_publish", action="edit", feed_id="f1", title="新标题")
    assert result["ok"]
    req = gw.only_write("alter_feed")
    assert set(req) == {"feed", "jsonFeed"}
    assert json.loads(req["jsonFeed"])["images"] == images


@pytest.mark.parametrize("replace", [False, True])
def test_edit_markdown_preserves_mode_and_source(gw, replace):
    gw.feed["contents"] = {"isMarkdown": True, "sourceMarkdown": "# 旧源码"}
    opts = {"markdown_content": "# 新源码"} if replace else {"title": "改题"}
    assert gw.run("txcm_publish", action="edit", feed_id="f1", **opts)["ok"]
    full = json.loads(gw.only_write("alter_feed")["jsonFeed"])
    assert full["contents"] == {
        "is_markdown": True,
        "source_markdown": "# 新源码" if replace else "# 旧源码",
    }
    assert plain(full["title"]) == ("原题" if replace else "改题")


def test_edit_short_inherits_type_and_accepts_empty_title_wrapper(gw):
    gw.feed.update(feedType=1, title={"contents": None})
    assert gw.run("txcm_publish", action="edit", feed_id="f1", content="仍是短帖")["ok"]
    assert json.loads(gw.only_write("alter_feed")["jsonFeed"])["feed_type"] == 1


@pytest.mark.parametrize(
    "changes, opts",
    [
        ({"feedType": None}, {"content": "x"}),
        ({"poster": {"id": OTHER}}, {"content": "x"}),
        ({"feedType": 1}, {"title": "不升级"}),
        ({"title": None}, {"content": "x"}),
        ({"contents": None}, {"content": "x"}),
        ({"contents": {"isMarkdown": True}}, {"title": "x"}),
        ({"contents": {"isMarkdown": True, "sourceMarkdown": "#"}}, {"content": "x"}),
        ({"isMarkdown": True, "contents": {"isMarkdown": False}}, {"title": "x"}),
        ({"contents": {"videos": [{"fileId": "vid"}]}}, {"title": "x"}),
        ({}, {"markdown_content": "不改类型"}),
        ({"images": [{"picUrl": "https://offline.invalid/no-id"}]}, {"content": "x"}),
        ({"videos": [{"playUrl": "https://offline.invalid/no-id"}]}, {"title": "x"}),
        ({"imageCount": 2, "images": []}, {"title": "x"}),
        ({"files": [{"name": "其他附件"}]}, {"content": "x"}),
    ],
)
def test_edit_refuses_lossy_or_foreign_originals(gw, changes, opts):
    gw.feed.update(changes)
    result = gw.run("txcm_publish", action="edit", feed_id="f1", **opts)
    assert not result["ok"] and result["error"] and not gw.write_calls


@pytest.mark.parametrize(
    "images, reason",
    [
        ([{"picId": "p", "url": "https://offline.invalid/unlabelled"}], "原图 URL"),
        (
            [
                {
                    "picId": "p",
                    "picUrl": "https://offline.invalid/thumb",
                    "vecImageUrl": [
                        {"levelType": 1, "url": "https://offline.invalid/thumb"}
                    ],
                }
            ],
            "原图 URL",
        ),
        (
            [
                {
                    "picId": "p",
                    "picUrl": "https://offline.invalid/a",
                    "display_index": 1,
                },
                {"picId": "q", "picUrl": "https://offline.invalid/b"},
            ],
            "展示位置",
        ),
        (
            [
                {
                    "picId": "p",
                    "picUrl": "https://offline.invalid/a",
                    "displayIndex": 1,
                    "display_index": 2,
                }
            ],
            "展示位置",
        ),
    ],
)
def test_edit_rejects_unconfirmed_original_or_display_position(gw, images, reason):
    gw.feed["images"] = images
    result = gw.run("txcm_publish", action="edit", feed_id="f1", content="新正文")
    assert not result["ok"] and reason in result["error"] and not gw.write_calls


def test_self_lookup_never_uses_other_members_or_host_sender(gw):
    del gw.guild["guildUserInfo"]["uint64Tinyid"]
    gw.guild["msgGuildInfo"]["uint64Tinyid"] = OTHER
    gw.routes["get_user_info"] = {"msgUserInfo": {"other": {"tinyId": OTHER}}}
    opts = {"action": "comment", "feed_id": "f1", "content": "文本"}
    denied = gw.run("txcm_comment", **opts)
    assert not denied["ok"] and "tiny_id" in denied["error"] and not gw.write_calls
    assert gw.sent("get_user_info") == [{"guildId": "101"}]
    gw.routes["get_user_info"] = {"msgUserInfo": {"uint64Tinyid": ME}}
    assert gw.run("txcm_comment", **opts)["ok"]
    assert gw.only_write("do_comment")["comment"]["postUser"] == {"id": ME}


@pytest.mark.parametrize(
    "action, opts, name",
    [
        ("comment", {}, "do_comment"),
        ("reply", {"comment_id": "c1"}, "do_reply"),
        ("reply", {"comment_id": "c1", "reply_id": "r1"}, "do_reply"),
        ("reply", {"comment_id": "c1", "reply_id": "r2"}, "do_reply"),
    ],
)
def test_comment_and_reply_match_scoped_targets(gw, action, opts, name):
    """评论和指定回复的正文以 CLI 1.0.10 回环向量为准，schema 不解释内层 JSON。"""
    text = "中文\n文本" if action == "comment" else "回复"
    result = gw.run("txcm_comment", action=action, feed_id="f1", content=text, **opts)
    assert result["ok"]
    req = gw.only_write(name)
    assert req["feed"] == ROUTE and req[action + "Type"] == 1
    msg = req[action]
    assert msg["postUser"] == {"id": ME}
    if action == "comment":
        assert msg["content"] == "中文\n文本"
        assert json.loads(req["jsonComment"]) == {
            "contents": [
                {"pattern_id": "", "text_content": {"text": "中文\n文本"}, "type": 1}
            ]
        }
    else:
        assert "content" not in msg
        assert json.loads(req["jsonReply"]) == {
            "contents": [
                {"pattern_id": "", "text_content": {"text": "回复"}, "type": 1}
            ]
        }
        assert req["comment"] == {
            "id": "c1",
            "postUser": {"id": MEMBER},
            "createTime": "111",
        }
    if "reply_id" in opts:
        assert msg["targetReplyId"] == opts["reply_id"]
        assert msg["targetUser"] == {"id": ME if opts["reply_id"] == "r1" else OTHER}
    else:
        assert "targetReplyId" not in msg and "targetUser" not in msg
    if opts.get("reply_id") == "r2":
        assert gw.sent("get_next_page_replies") == [
            {
                "feedId": "f1",
                "commentId": "c1",
                "channelSign": SIGN,
                "attachInfo": "only-c1",
                "pageSize": 20,
            }
        ]
    else:
        assert not gw.sent("get_next_page_replies")


@pytest.mark.parametrize("action, number", [("delete_own", 0), ("delete_admin", 2)])
@pytest.mark.parametrize("is_reply", [False, True])
def test_delete_one_verified_comment_or_reply(gw, action, number, is_reply):
    author = ME if number == 0 else OTHER
    row = gw.reply if is_reply else gw.comment
    row["postUser"] = {"id": author}
    kind = "reply" if is_reply else "comment"
    opts = {"reply_id": "r2"} if is_reply else {}
    result = gw.run(
        "txcm_comment",
        action=action,
        caller=ADMIN,
        feed_id="f1",
        comment_id="c1",
        **opts,
    )
    assert result["ok"]
    req = gw.only_write("do_" + kind)
    assert req["feed"] == ROUTE and req[kind + "Type"] == number
    assert req[kind] == {
        "id": row["id"],
        "postUser": {"id": author},
        "createTime": row["createTime"],
    }
    assert req["comment"]["id"] == "c1" and "json" + kind.title() not in req


@pytest.mark.parametrize("rid", [None, "r2"])
def test_self_delete_refuses_other_authors(gw, rid):
    opts = {"reply_id": rid} if rid else {}
    result = gw.run(
        "txcm_comment",
        caller=ADMIN,
        action="delete_own",
        feed_id="f1",
        comment_id="c1",
        **opts,
    )
    assert not result["ok"] and "自删目标" in result["error"] and not gw.write_calls


@pytest.mark.parametrize(
    "action, target, code",
    [
        ("like", "feed", 1),
        ("unlike", "feed", 3),
        ("like", "comment", 3),
        ("unlike", "comment", 4),
        ("like", "reply", 5),
        ("unlike", "reply", 6),
    ],
)
def test_reaction_targets_and_enum(gw, action, target, code):
    args = {"action": action, "target": target, "feed_id": "f1"}
    if target != "feed":
        args["comment_id"] = "c1"
    if target == "reply":
        args["reply_id"] = "r2"
    assert gw.run("txcm_react", **args)["ok"]
    if target == "feed":
        assert gw.only_write("do_feed_prefer") == {
            "action": code,
            "feedId": "f1",
            **SIGN,
        }
    else:
        req = gw.only_write("do_like")
        item_id, author = ("c1", MEMBER) if target == "comment" else ("r2", OTHER)
        assert req["feed"] == ROUTE
        assert req["likeType"] == code and req["comment"]["id"] == "c1"
        assert req["like"] == {"id": item_id, "status": int(action == "like")}
        assert req[target]["postUser"] == {"id": author}
        assert req[target]["likeInfo"] == {**req["like"], "count": 8}


PIN = {
    "guildId": "101",
    "feedId": "f1",
    "userId": ME,
    "createTime": "110",
    "topType": 1,
}


@pytest.mark.parametrize(
    "action, name, expected",
    [
        ("delete", "del_feed", {"feed": ROUTE}),
        ("pin", "top_feed_action", {**PIN, "action": 1}),
        ("unpin", "top_feed_action", {**PIN, "action": 2}),
        ("essence", "batch_essence", {"feedIds": ["f1"], "action": 1}),
        ("unessence", "batch_essence", {"feedIds": ["f1"], "action": 2}),
        ("push", "push_essence_feed", {"feedId": "f1"}),
        (
            "move",
            "move_feed",
            {
                "guildId": "101",
                "originalChannelId": "202",
                "channelId": "203",
                "feedId": "f1",
            },
        ),
    ],
)
def test_admin_routes_one_feed(gw, action, name, expected):
    opts = {"target_channel": "归档"} if action == "move" else {}
    caller = ADMIN if action == "delete" else LISTED
    result = gw.run(
        "txcm_feed_admin", caller=caller, action=action, feed_id="f1", **opts
    )
    assert result["ok"] and gw.only_write(name) == expected


def test_read_discussion_ids_remain_usable_on_later_pages(gw):
    def comments(req):
        if "attachInfo" not in req:
            return {
                "vecComment": [thread_entry("c0", OTHER, "109")],
                "attchInfo": "next-comments",
                "extInfo": {"attachInfo": "same-query"},
            }
        assert req["attachInfo"] == "next-comments"
        assert req["extInfo"] == {"attachInfo": "same-query"}
        return {"vecComment": [gw.comment]}

    gw.routes["get_feed_comments"] = comments

    def read(**args):
        page = asyncio.run(
            reads.dispatch(gw.plugin, LISTED, "txcm_feed", {"feed_id": "f1", **args})
        )
        assert page["ok"]
        return page

    first = read(action="comments")
    comment = read(action="comments", cursor=first["next"])["items"][0]
    replies = read(
        action="replies",
        comment_id=comment["comment_id"],
        cursor=comment["reply_cursor"],
    )
    target = replies["items"][0]
    result = gw.run(
        "txcm_comment",
        action="reply",
        feed_id=replies["feed_id"],
        comment_id=comment["comment_id"],
        reply_id=target["reply_id"],
        content="回应",
    )
    assert result["ok"]
    bound = gw.only_write("do_reply")["reply"]
    assert bound["targetUser"]["id"] == target["author_id"]
    assert bound["targetReplyId"] == target["reply_id"]


@pytest.mark.parametrize(
    "tool, opts",
    [
        (
            "txcm_publish",
            {
                "action": "publish",
                "guild": "101",
                "channel": "202",
                "content": "x",
                "poster_id": OTHER,
            },
        ),
        ("txcm_publish", {"action": "publish", "guild": "101", "content": "x"}),
        (
            "txcm_publish",
            {
                "action": "edit",
                "feed_id": "f1",
                "content": "x",
                "markdown_content": "x",
            },
        ),
        (
            "txcm_comment",
            {"action": "comment", "feed_id": "f1", "content": "x", "postUser": OTHER},
        ),
        (
            "txcm_comment",
            {"action": "reply", "feed_id": "f1", "content": "x", "reply_id": "r2"},
        ),
        ("txcm_comment", {"action": "delete_admin", "feed_id": "f1"}),
        (
            "txcm_react",
            {"action": "like", "feed_id": "f1", "target": "reply", "comment_id": "c1"},
        ),
        (
            "txcm_react",
            {"action": "like", "feed_id": "f1", "target": "feed", "comment_id": "c1"},
        ),
        ("txcm_feed_admin", {"action": "move", "feed_id": "f1"}),
        ("txcm_feed_admin", {"action": "push", "feed_id": ["f1", "f2"]}),
        (
            "txcm_feed_admin",
            {"action": "essence", "feed_id": "f1", "feedIds": ["f1", "f2"]},
        ),
    ],
)
def test_missing_ambiguous_or_injected_arguments_do_not_call_gateway(gw, tool, opts):
    result = gw.run(tool, caller=ADMIN, **opts)
    assert not result["ok"] and result["error"] and gw.calls == []


@pytest.mark.parametrize(
    "tool, action",
    [
        ("txcm_comment", "delete_admin"),
        ("txcm_comment", "delete_own"),
        ("txcm_feed_admin", "delete"),
    ],
)
def test_high_risk_preflight_before_any_reads(gw, tool, action):
    opts = {"action": action, "feed_id": "f1"}
    denied = gw.run(tool, **opts)
    assert "管理员" in denied["error"] and gw.calls == []
    gw.plugin._set_cfg("enable_high_risk_tools", False)
    denied = gw.run(tool, caller=ADMIN, **opts)
    assert "高风险" in denied["error"] and gw.calls == []


@pytest.mark.parametrize(
    "caller",
    [
        main.Caller(),
        main.Caller("x", "umo", False, True),
        main.Caller("x", "umo", True, False),
    ],
)
def test_background_or_unlisted_caller_cannot_write(gw, caller):
    result = gw.run(
        "txcm_react", caller=caller, action="like", target="feed", feed_id="f1"
    )
    assert not result["ok"]
    assert gw.calls == []


def test_write_switch_off_stops_before_reads(gw):
    gw.plugin._set_cfg("enable_write_tools", False)
    result = gw.run(
        "txcm_publish", caller=ADMIN, action="edit", feed_id="f1", title="x"
    )
    assert not result["ok"]
    assert gw.calls == []


@pytest.mark.parametrize(
    "case",
    [
        "feed",
        "route",
        "author",
        "comment",
        "reply",
        "cursor",
        "foreign_reply",
        "missing_time",
        "same_board",
        "ambiguous_board",
    ],
)
def test_cannot_write_to_unresolved_or_mismatched_target(gw, case):
    tool = "txcm_comment"
    args = {
        "action": "reply",
        "feed_id": "f1",
        "comment_id": "c1",
        "reply_id": "r2",
        "content": "x",
    }
    if case == "feed":
        gw.feed["feedId"] = "elsewhere"
    elif case == "route":
        args["channel"] = "归档"
    elif case == "author":
        del gw.feed["poster"]
    elif case == "comment":
        args["comment_id"] = "another"
    elif case == "reply":
        args["reply_id"] = "another"
    elif case == "cursor":
        del gw.comment["attachInfo"]
    elif case == "foreign_reply":
        gw.reply["commentId"] = "other-parent"
    elif case == "missing_time":
        del gw.comment["createTime"]
    else:
        tool = "txcm_feed_admin"
        args = {"action": "move", "feed_id": "f1", "target_channel": "讨论"}
        if case == "ambiguous_board":
            group = gw.routes["get_guild_channel_list"]["guildInfoList"][0]
            group["channelList"][1]["channelName"] = "讨论"
    result = gw.run(tool, **args)
    assert not result["ok"] and result["error"] and not gw.write_calls


def test_account_switch_during_preparation_cannot_reuse_old_post(gw):
    def switch(req):
        gw.plugin._set_cfg("qq_ai_connect_token", "different-offline-fixture")
        return {"feed": gw.feed}

    gw.routes["get_feed_detail"] = switch
    denied = gw.run("txcm_comment", action="comment", feed_id="f1", content="写入")
    assert not denied["ok"] and "切换" in denied["error"] and not gw.write_calls


def test_timeout_after_dispatch_is_not_retried(gw):
    def timeout(req):
        raise TimeoutError

    gw.routes["do_reply"] = timeout
    result = gw.run(
        "txcm_comment", action="reply", feed_id="f1", comment_id="c1", content="仅一次"
    )
    assert not result["ok"] and result["outcome"] == "unknown"
    assert "待核实" in result["error"]
    gw.only_write("do_reply")


def test_invalid_comment_page_does_not_send_another_request(gw):
    gw.routes["get_feed_comments"] = {
        "vecComment": [],
        "attachInfo": "opaque",
        "extInfo": {"outsideSchema": True},
    }
    result = gw.run(
        "txcm_comment", action="reply", feed_id="f1", comment_id="c1", content="x"
    )
    assert not result["ok"] and "extInfo" in result["error"]
    assert len(gw.sent("get_feed_comments")) == 1 and not gw.write_calls


@pytest.mark.parametrize(
    "body", [{"content": "文" * 1001}, {"markdown_content": "# 正文"}]
)
def test_invalid_short_post_is_never_split_or_sent(gw, body):
    result = gw.run(
        "txcm_publish", action="publish", guild="101", channel="202", **body
    )
    assert not result["ok"] and result["error"] and not gw.write_calls


def test_business_rejection_is_not_a_successful_comment(gw):
    gw.routes["do_comment"] = {"retCode": 20006}
    result = gw.run("txcm_comment", action="comment", feed_id="f1", content="x")
    assert not result["ok"] and "20006" in result["error"] and result["items"] == []
    gw.only_write("do_comment")


def test_admin_cannot_impersonate_owner_to_delete_reply(gw):
    gw.feed["poster"] = {"id": OTHER}
    result = gw.run(
        "txcm_comment",
        caller=ADMIN,
        action="delete_admin",
        feed_id="f1",
        comment_id="c1",
        reply_id="r2",
    )
    assert not result["ok"] and "帖主" in result["error"] and not gw.write_calls


@pytest.mark.parametrize("primary_is_thumbnail", [False, True])
def test_edit_selects_original_not_thumbnail(gw, primary_is_thumbnail):
    small, large = "https://offline.invalid/small", "https://offline.invalid/original"
    gw.feed["images"] = [
        {
            "picId": "pid",
            "vecImageUrl": [
                {"levelType": 1, "url": small},
                {"levelType": 0, "url": large},
            ],
        }
    ]
    if primary_is_thumbnail:
        gw.feed["images"][0]["picUrl"] = small
    result = gw.run("txcm_publish", action="edit", feed_id="f1", title="新标题")
    assert result["ok"]
    req = gw.only_write("alter_feed")
    assert json.loads(req["jsonFeed"])["images"][0]["picUrl"] == large
    assert set(req) == {"feed", "jsonFeed"}
