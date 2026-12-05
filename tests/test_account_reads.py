"""使用真实 AstrBot 插件和内存 HTTP 传输验证账号只读适配。"""

from __future__ import annotations

import asyncio
import json
from importlib import import_module
from pathlib import Path

import pytest
from astrbot.api.star import Context

PACKAGE = Path(__file__).resolve().parents[1].name
Plugin = import_module(f"{PACKAGE}.main").TencentChannelCommunityPlugin
account = import_module(f"{PACKAGE}.app.services.account_reads")
serialize = import_module(f"{PACKAGE}.app.utils.tool_result").serialize
Caller = account.Caller
ADMIN = Caller("operator", "qq:GroupMessage:42", True, True)
LISTED = Caller("reader", "qq:GroupMessage:42", False, True)
GUILD = {
    "uint64GuildId": "101",
    "msgGuildInfo": {"bytesGuildName": "5rWL6K+V"},
    "guildUserInfo": {"uint32Role": 1},
}


class OfflineGateway:
    def __init__(self):
        self.plugin = Plugin(
            Context.__new__(Context),
            {
                "qq_ai_connect_token": "offline-fixture-marker",
                "mcp_endpoint": "https://offline.invalid/mcp",
                "min_request_interval_ms": 0,
                "write_allow_users": [LISTED.sender_id],
            },
        )
        self.plugin._post_json = self.post
        self.replies = {"get_my_join_guild_info": {"msgRspSortGuilds": [GUILD]}}
        self.calls = []
        self.methods = []
        self.tools = [
            {
                "name": "get_guild_info",
                "description": "频道资料",
                "inputSchema": {"type": "object"},
            }
        ]

    async def post(self, url, payload, headers=None):
        method = payload["method"]
        self.methods.append(method)
        if method == "initialize":
            return {"result": {"serverInfo": {"name": "offline"}}}
        if method == "notifications/initialized":
            return {}
        if method == "tools/list":
            return {"result": {"tools": self.tools}}
        assert method == "tools/call"
        name, args = payload["params"]["name"], payload["params"]["arguments"]
        self.calls.append((name, args))
        reply = self.replies[name]
        data = reply(args) if callable(reply) else reply
        return {"result": {"structuredContent": data}}

    def run(self, name, *, caller=ADMIN, **options):
        result = asyncio.run(account.dispatch(self.plugin, caller, name, options))
        assert {"ok", "items", "total", "next", "error"} <= result.keys()
        assert "offline-fixture-marker" not in json.dumps(result)
        return result

    def requests(self, name):
        return [args for tool, args in self.calls if tool == name]


@pytest.fixture
def gw():
    return OfflineGateway()


@pytest.mark.parametrize(
    ("name", "action", "caller", "tool", "items", "cookie_key"),
    [
        (
            "txcm_guild",
            "list",
            LISTED,
            "get_my_join_guild_info",
            {"msgRspSortGuilds": [GUILD]},
            "bytesCookie",
        ),
        (
            "txcm_notice",
            "interactions",
            ADMIN,
            "get_interact_notice",
            {"notices": [{"type": "LIKE"}]},
            "attachInfo",
        ),
    ],
)
def test_account_switch_rejects_previous_upstream_cursor(
    gw, name, action, caller, tool, items, cookie_key
):
    gw.replies[tool] = {**items, cookie_key: "opaque-next"}
    first = gw.run(name, action=action, caller=caller)
    assert first["ok"] and first["next"]
    first_calls = list(gw.calls)

    gw.plugin._set_cfg("qq_ai_connect_token", "offline-fixture-marker-2")
    gw.replies[tool] = items
    stale = gw.run(name, action=action, caller=caller, cursor=first["next"])
    assert not stale["ok"] and "游标" in stale["error"] and stale["items"] == []
    assert gw.calls == first_calls

    fresh = gw.run(name, action=action, caller=caller)
    assert fresh["ok"] and fresh["next"] is None
    assert gw.calls == first_calls * 2


def test_joined_guild_scopes_cookies_and_page_overflow(gw):
    def result(args):
        assert args["filter"]["userFilter"] == {"uint32Role": 1}
        assert all(value == 1 for value in args["filter"]["filter"].values())
        if args["bytesCookie"] == "second+page/=":
            return {"msgRspSortGuilds": [GUILD], "isEnd": True}
        assert args["bytesCookie"] == ""
        return {
            "msgRspSortGuilds": [
                GUILD,
                {**GUILD, "uint64GuildId": "102"},
                {**GUILD, "guildUserInfo": {"uint32Role": 0}},
            ],
            "bytesCookie": "second+page/=",
        }

    gw.replies["get_my_join_guild_info"] = result
    options = {"action": "list", "scope": "managed", "limit": 1}
    first = gw.run("txcm_guild", caller=LISTED, **options)
    assert first["ok"] and first["total"] is None
    assert [(g["guild_id"], g["name"]) for g in first["items"]] == [("101", "测试")]
    assert first["items"][0]["member_count"] is None
    for change in ({"scope": "all"}, {"caller": ADMIN}, {"limit": 2}):
        wrong = gw.run(
            "txcm_guild",
            **{"caller": LISTED, **options, **change},
            cursor=first["next"],
        )
        assert not wrong["ok"]
    second = gw.run("txcm_guild", caller=LISTED, **options, cursor=first["next"])
    third = gw.run("txcm_guild", caller=LISTED, **options, cursor=second["next"])
    assert second["items"][0]["guild_id"] == "102"
    assert third["items"][0]["guild_id"] == "101" and third["next"] is None
    assert [a["bytesCookie"] for a in gw.requests("get_my_join_guild_info")] == [
        "",
        "",
        "second+page/=",
    ]


def test_guild_info_channel_groups_and_join_setting(gw):
    gw.replies.update(
        get_guild_info={"rspGuildInfo": [GUILD]},
        get_guild_channel_list={
            "guildInfoList": [
                {
                    "guildId": "101",
                    "channelList": [
                        {"channelId": "2", "channelName": "同名"},
                        {"channelId": "3", "channelName": "同名"},
                    ],
                }
            ]
        },
        get_join_guild_setting={"setting": {"joinType": 2}},
    )
    detail = gw.run("txcm_guild", action="info", guild="测试")
    assert detail["items"][0]["name"] == "测试"
    (request,) = gw.requests("get_guild_info")
    assert request["reqGuildInfos"] == [{"guildId": "101"}]
    assert {
        "uint32GuildName",
        "uint32MemberNum",
        "uint32CreateTime",
        "uint32GuildNumber",
        "uint32FaceSeq",
        "uint32Profile",
    } <= request["filter"]["info"].keys()
    channels = gw.run("txcm_guild", action="channels", guild="测试")
    assert [r["channel_id"] for r in channels["items"]] == ["2", "3"]
    assert gw.requests("get_guild_channel_list") == [{"guildIds": ["101"]}]
    setting = gw.run("txcm_guild", action="join_setting", guild="测试")
    assert setting["items"] == [{"guild_id": "101", "setting": {"joinType": 2}}]
    assert gw.requests("get_join_guild_setting") == [{"guildId": "101"}]


def test_member_groups_and_compound_continuation(gw):
    def members(args):
        if "uint64StartIndex" not in args:
            assert args["roleIdIndex"] == "2"
            assert args["uint32GetType"] == "GET_ALL"
            assert args["uint32SortType"] == "ROLE_AND_JOIN_TIME"
            assert args["msgMemberInfoFilter"]["uint32NeedMemberName"] == 1
            return {
                "roleMemberList": [
                    {"roleId": "2", "rptMemberList": [{"uint64Tinyid": 4}]}
                ],
                "rptMsgRobotList": [{"uint64Tinyid": "5"}],
                "rptMsgNormalMemberList": [{"uint64Tinyid": "6"}],
                "uint64NextIndex": "9007199254740993",
                "nextRoleIdIndex": "3",
            }
        assert args["uint64StartIndex"] == "9007199254740993"
        assert args["roleIdIndex"] == "3"
        return {
            "rptMsgNormalMemberList": [{"uint64Tinyid": "7"}],
            "uint64NextIndex": 0,
            "nextRoleIdIndex": 1,
        }

    gw.replies["get_guild_member_list"] = members
    options = {"action": "list", "guild": "101", "limit": 2}
    collected = []
    cursor = ""
    for _ in range(3):
        result = gw.run("txcm_members", caller=LISTED, **options, cursor=cursor)
        assert result["ok"] and result["total"] is None
        collected.extend(r["tiny_id"] for r in result["items"])
        cursor = result["next"]
    assert cursor is None and collected == ["4", "5", "6", "7"]


def test_member_list_requested_scope_and_missing_wire_field(gw):
    gw.replies["get_guild_member_list"] = {
        "rptMsgNormalMemberList": [{"uint64Tinyid": "42"}],
        "bytesTransBuf": "opaque",
    }
    result = gw.run(
        "txcm_members", action="list", guild="101", scope="specified", tiny_ids=["42"]
    )
    assert (
        result["ok"] is False
        and result["partial"]
        and "bytesTransBuf" in result["error"]
    )
    assert result["items"][0]["tiny_id"] == "42" and result["next"] is None
    (req,) = gw.requests("get_guild_member_list")
    assert req["uint32GetType"] == "GET_SPEC_MEMBER" and req["uint64TinyidList"] == [
        "42"
    ]
    gw.replies["get_guild_member_list"] = {"roleMemberList": []}
    assert gw.run("txcm_members", action="list", guild="101", scope="admin")["ok"]
    assert gw.requests("get_guild_member_list")[-1]["uint32GetType"] == "GET_ADMIN"


def test_member_search_position_filter_and_binding(gw):
    gw.replies["guild_member_search"] = lambda a: {
        "rptMemberList": [{"tinyId": "8"}],
        "memberNum": 1,
        "nextPos": "9007199254740995" if a["pos"] == "0" else 0,
    }
    opts = {"action": "search", "guild": "测试", "keyword": "昵称", "limit": 7}
    first = gw.run("txcm_members", **opts)
    assert first["total"] is None and first["items"][0]["tiny_id"] == "8"
    assert not gw.run(
        "txcm_members", **{**opts, "keyword": "不同"}, cursor=first["next"]
    )["ok"]
    second = gw.run("txcm_members", **opts, cursor=first["next"])
    assert second["ok"] and second["next"] is None
    expected = {
        "guildId": "101",
        "keyword": "昵称",
        "num": 7,
        "sourceId": "ALL_MEMBER_LIST",
        "fillOption": {"avatar": True},
    }
    assert gw.requests("guild_member_search") == [
        {**expected, "pos": "0"},
        {**expected, "pos": "9007199254740995"},
    ]


@pytest.mark.parametrize("guild", [None, "测试"])
@pytest.mark.parametrize("tiny_id", [None, "42"])
def test_user_info_filter_and_target(gw, guild, tiny_id):
    gw.replies["get_user_info"] = {
        "msgUserInfo": {
            "bytesNickName": "5rWL6K+V",
            "accessToken": "offline-fixture-marker",
        }
    }
    opts = {k: v for k, v in (("guild", guild), ("tiny_id", tiny_id)) if v}
    result = gw.run("txcm_members", caller=LISTED, action="info", **opts)
    assert result["items"] == [{"nickname": "测试"}] and result["target"] == (
        tiny_id or "self"
    )
    (req,) = gw.requests("get_user_info")
    assert req.get("uint64MemberTinyid") == tiny_id
    assert req.get("guildId") == ("101" if guild else None)
    assert req["msgFilter"]["uint32NickName"] == 1
    assert ("uint32MemberName" in req["msgFilter"]) == bool(guild)


def test_notice_sources_filters_and_cookies(gw):
    gw.replies.update(
        get_interact_notice=lambda a: {
            "notices": [{"type": "LIKE"}],
            "attachInfo": "follow" if "attachInfo" not in a else "",
        },
        get_notice_list={"noticeList": [{"noticeId": "215"}]},
        query_user_guild_digest={
            "datas": [{"businessType": "test"}],
            "nextCallTimeStamp": 99,
        },
    )
    all_notices = gw.run("txcm_notice", action="interactions", limit=2)
    opts = {"action": "interactions", "guild": "测试", "limit": 2}
    assert not gw.run("txcm_notice", **opts, cursor=all_notices["next"])["ok"]
    first = gw.run("txcm_notice", **opts)
    assert gw.run("txcm_notice", **opts, cursor=first["next"])["next"] is None
    assert gw.requests("get_interact_notice") == [
        {"pageNum": 2},
        {"guildID": "101", "pageNum": 2},
        {"guildID": "101", "pageNum": 2, "attachInfo": "follow"},
    ]
    system = gw.run("txcm_notice", action="system", limit=8)
    assert system["items"] == [{"noticeId": "215"}] and system["total"] is None
    assert gw.requests("get_notice_list") == [{"limit": 8}]
    digest = gw.run("txcm_notice", action="digest")
    assert (
        digest["items"] == [{"businessType": "test"}]
        and digest["next_call_timestamp"] == 99
    )
    assert gw.requests("query_user_guild_digest") == [{}]


def test_dm_history_uses_session_ids_and_sequence_window(gw):
    gw.replies.update(
        query_normal_dm_list={
            "rptMyDirectMessageInfo": [
                {
                    "guildId": "801",
                    "channelId": "802",
                    "lastestMsgSeq": {"uint64Seq": "9007199254740999"},
                }
            ]
        },
        query_guild_channel_msg={
            "guildChannelMsg": {"msgs": [{"text": "第一条"}, {"text": "第二条"}]}
        },
    )
    (s,) = gw.run("txcm_message", action="sessions")["items"]
    opts = {
        "action": "history",
        "guild_id": s["guild_id"],
        "channel_id": s["channel_id"],
        "begin_seq": "9007199254740998",
        "end_seq": s["latest_seq"],
        "limit": 1,
    }
    first = gw.run("txcm_message", **opts)
    assert first["items"] == [{"text": "第一条"}] and first["total"] is None
    assert not gw.run(
        "txcm_message", **{**opts, "channel_id": "803"}, cursor=first["next"]
    )["ok"]
    second = gw.run("txcm_message", **opts, cursor=first["next"])
    assert second["items"] == [{"text": "第二条"}] and second["next"] is None
    req = {
        "directMessageFlag": 1,
        "guildChannelParam": {
            "guildId": "801",
            "channelId": "802",
            "beginSeq": "9007199254740998",
            "endSeq": "9007199254740999",
        },
    }
    assert gw.calls == [
        ("query_normal_dm_list", {}),
        ("query_guild_channel_msg", req),
        ("query_guild_channel_msg", req),
    ]


@pytest.mark.parametrize(
    ("name", "options", "caller"),
    [
        ("txcm_guild", {"action": "list"}, Caller()),
        ("txcm_guild", {"action": "list"}, None),
        (
            "txcm_members",
            {"action": "info"},
            Caller("guest", "qq:GroupMessage:42", False, True),
        ),
        ("txcm_notice", {"action": "interactions", "guild": "测试"}, LISTED),
        ("txcm_notice", {"action": "system"}, LISTED),
        ("txcm_notice", {"action": "digest"}, LISTED),
        ("txcm_message", {"action": "sessions"}, LISTED),
        (
            "txcm_message",
            {
                "action": "history",
                "guild_id": "801",
                "channel_id": "802",
                "begin_seq": "0",
                "end_seq": "2",
            },
            LISTED,
        ),
    ],
)
def test_denied_caller_never_reaches_transport(gw, name, options, caller):
    result = gw.run(name, caller=caller, **options)
    assert not result["ok"] and result["error"] and not gw.methods


@pytest.mark.parametrize(
    ("name", "options"),
    [
        ("txcm_members", {"action": "search", "guild": "101"}),
        ("txcm_members", {"action": "list", "guild": "101", "scope": "specified"}),
        ("txcm_members", {"action": "info", "tiny_id": "07", "guild": "101"}),
        ("txcm_guild", {"action": "info"}),
        ("txcm_guild", {"action": "list", "limit": True}),
        ("txcm_notice", {"action": "system", "guild": "101"}),
        ("txcm_notice", {"action": "mark_read"}),
        ("txcm_message", {"action": "send"}),
        (
            "txcm_message",
            {
                "action": "history",
                "guild_id": "801",
                "channel_id": "802",
                "begin_seq": "5",
                "end_seq": "4",
            },
        ),
        (
            "txcm_message",
            {
                "action": "history",
                "guild_id": "801",
                "channel_id": "802",
                "begin_seq": "0",
            },
        ),
        ("txcm_introspect", {"kind": "schema"}),
        ("txcm_guild", {"action": "list", "is_admin": True}),
    ],
)
def test_bad_arguments_are_not_sent(gw, name, options):
    result = gw.run(name, **options)
    assert not result["ok"] and result["error"] and not gw.methods


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"different": []},
        {"noticeList": {}},
        {"noticeList": [{"noticeId": "1"}, None]},
        {"retCode": "37", "errMsg": "不允许", "noticeList": []},
    ],
)
def test_bad_payload_is_not_an_empty_success(gw, data):
    gw.replies["get_notice_list"] = data
    result = gw.run("txcm_notice", action="system")
    assert not result["ok"] and result["error"] and result["next"] is None
    gw.replies["get_notice_list"] = {"noticeList": []}
    assert gw.run("txcm_notice", action="system") == {
        "ok": True,
        "items": [],
        "total": None,
        "next": None,
        "error": None,
    }


def test_overflow_rejects_changed_window(gw):
    gw.replies["query_user_guild_digest"] = {
        "datas": [{"businessType": "a"}, {"businessType": "b"}]
    }
    first = gw.run("txcm_notice", action="digest", limit=1)
    gw.replies["query_user_guild_digest"]["datas"].reverse()
    stale = gw.run("txcm_notice", action="digest", limit=1, cursor=first["next"])
    assert not stale["ok"] and "变化" in stale["error"]


def test_metadata_is_public_and_filters_before_slicing(gw):
    def meta(kind, **kwargs):
        return gw.run("txcm_introspect", caller=Caller(), kind=kind, **kwargs)

    gw.tools += [{"name": f"notice_{i}", "description": "通知"} for i in range(4)]
    (status,) = meta("status")["items"]
    assert status["tool_count"] == 5 and "guild_count" not in status
    first = meta("tools", query="通知", limit=2)
    assert first["total"] == 4 and [t["name"] for t in first["items"]] == [
        "notice_0",
        "notice_1",
    ]
    gw.plugin._set_cfg("qq_ai_connect_token", "offline-fixture-marker-2")
    second = gw.run(
        "txcm_introspect",
        caller=LISTED,
        kind="tools",
        query="通知",
        limit=2,
        cursor=first["next"],
    )
    assert second["next"] is None and second["items"][1]["name"] == "notice_3"
    assert meta("tools", query="不存在")["total"] == 0
    assert (
        meta("cli", query="manage.get-guild-info")["items"][0]["tool"]
        == "get_guild_info"
    )
    assert (
        meta("map", command="manage get-guild-info")["items"][0]["command"]
        == "manage.get-guild-info"
    )
    assert (
        meta("endpoints", topic="mcp-json-rpc")["items"][0]["topic"] == "mcp_json_rpc"
    )
    assert (
        not meta("map", command="missing")["ok"]
        and not meta("endpoints", topic="missing")["ok"]
    )
    assert meta("schema", tool_name="get-guild-info")["items"][0]["inputSchema"] == {
        "type": "object"
    }
    assert not meta("schema", tool_name="missing")["ok"]
    assert not gw.calls and set(gw.methods) == {
        "initialize",
        "notifications/initialized",
        "tools/list",
    }


def test_uncached_parallel_schema_readers_reassemble_their_first_response(gw):
    gw.plugin._set_cfg("cache_tool_schema", False)
    names = ("do_reply", "do_like")
    served = {name: [] for name in names}

    async def changing_catalog(url, payload, headers=None):
        if payload["method"] != "tools/list":
            return await gw.post(url, payload, headers)
        revision = gw.methods.count("tools/list") + 1
        gw.tools = []
        for name in names:
            schema = {
                "type": "object",
                "title": name,
                "properties": {
                    f"字段{i}": {
                        "type": "string",
                        "format": f"int64_custom_{revision * 100 + i}",
                        "description": '字段说明"\n' * 240,
                    }
                    for i in range(19)
                },
            }
            served[name].append(
                json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
            )
            gw.tools.append({"name": name, "inputSchema": schema})
        response = await gw.post(url, payload, headers)
        await asyncio.sleep(0)
        return response

    gw.plugin._post_json = changing_catalog

    async def query(name, cursor=""):
        opts = {"kind": "schema", "tool_name": name, "cursor": cursor}
        result = await account.dispatch(gw.plugin, Caller(), "txcm_introspect", opts)
        return json.loads(serialize(result))

    async def finish(name, current):
        assert current["ok"] and current["next"]
        first_fragment = current["items"][0]["fragment"]
        (original,) = [text for text in served[name] if text.startswith(first_fragment)]
        assert len(original) > 36_789
        text = ""
        for part in range(current["total"]):
            assert current["ok"] and current["schema_chars"] == len(original)
            (row,) = current["items"]
            assert row["offset"] == len(text)
            text += row["fragment"]
            if part + 1 < current["total"]:
                assert current["next"]
                await asyncio.sleep(0)
                current = await query(name, current["next"])
        assert current["next"] is None and text == original
        return text

    async def read_concurrently():
        first_pages = []
        for _ in range(2):
            first_pages.extend(await asyncio.gather(*(query(name) for name in names)))
        assert gw.methods.count("tools/list") == 4
        wrong_tool = await query("do_like", first_pages[0]["next"])
        assert not wrong_tool["ok"]
        results = await asyncio.gather(
            *(
                finish(name, first)
                for name, first in zip(names * 2, first_pages, strict=True)
            )
        )
        assert len(set(results)) == 4

    asyncio.run(read_concurrently())
    gw.plugin._set_cfg("cache_tool_schema", True)
    cached = gw.run(
        "txcm_introspect", caller=Caller(), kind="schema", tool_name="do_reply"
    )
    assert cached["ok"] and served["do_reply"][-1].startswith(
        cached["items"][0]["fragment"]
    )
    assert gw.methods.count("tools/list") == 4 and not gw.calls


def test_schema_snapshot_eviction_and_expiry_require_a_new_first_page(gw, monkeypatch):
    now = 0
    monkeypatch.setattr(account.rows, "monotonic", lambda: now)
    gw.plugin._set_cfg("cache_tool_schema", False)

    def query(cursor=""):
        return gw.run(
            "txcm_introspect",
            caller=Caller(),
            kind="schema",
            tool_name="example",
            cursor=cursor,
        )

    cursors = []
    for revision in range(account.rows._SCHEMA_SNAPSHOT_LIMIT + 1):
        schema = {"const": f"{revision}:" + "x" * 5000}
        gw.tools = [{"name": "example", "inputSchema": schema}]
        first = query()
        assert first["ok"] and first["next"]
        cursors.append(first["next"])
    evicted = query(cursors[0])
    assert not evicted["ok"] and "首页" in evicted["error"]
    assert query(cursors[-1])["ok"]
    now += account.rows._SCHEMA_SNAPSHOT_TTL
    expired = query(cursors[-1])
    assert not expired["ok"] and "首页" in expired["error"]
    assert gw.methods.count("tools/list") == len(cursors)
    restarted = query()
    assert restarted["next"] and query(restarted["next"])["ok"]
    assert not query(cursors[-1])["ok"]
    assert gw.methods.count("tools/list") == len(cursors) + 1
    gw.tools[0]["inputSchema"] = {
        "const": "x" * account.rows._SCHEMA_SNAPSHOT_MAX_CHARS
    }
    oversized = query()
    assert not oversized["ok"] and "上限" in oversized["error"]


def test_mcp_text_payload_and_gateway_error_metadata(gw):
    fields = {"retCode": 0, "private_marker": "offline-fixture-marker"}

    async def post(url, payload, headers=None):
        assert payload["params"]["name"] == "get_notice_list"
        return {
            "result": {
                "content": [
                    {"type": "text", "text": "code(0):0"},
                    {
                        "type": "text",
                        "text": 'message(返回信息):{"noticeList":[{"noticeId":"22"}]}',
                    },
                ],
                "_meta": {"AdditionalFields": fields},
            }
        }

    gw.plugin._post_json = post
    assert gw.run("txcm_notice", action="system")["items"] == [{"noticeId": "22"}]
    fields.update(retCode=401, errMsg="token=offline-fixture-marker")
    denied = gw.run("txcm_notice", action="system")
    assert not denied["ok"] and "401" in denied["error"] and denied["items"] == []


def test_member_partial_page_and_conflicting_end_flags(gw):
    data = {
        "rptMsgNormalMemberList": [{"uint64Tinyid": "12"}],
        "nextIndex": "7",
        "isEnd": True,
        "hasMore": True,
    }
    gw.replies["get_guild_member_list"] = data
    bad = gw.run("txcm_members", action="list", guild="101")
    assert not bad["ok"] and bad["items"][0]["tiny_id"] == "12" and not bad["next"]
    data.update(hasMore=False)
    last = gw.run("txcm_members", action="list", guild="101")
    assert last["ok"] and last["next"] is None
