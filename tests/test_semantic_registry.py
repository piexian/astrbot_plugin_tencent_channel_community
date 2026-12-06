"""通过 AstrBot 注册的工具及命令验证模型协议，不调用真实账号。"""

import asyncio
import base64
import json

import pytest
from test_mcp_wiring import (
    constants,
    main,
    make_instance,
    message_event,
    run_command,
    run_context,
)


class Host:
    def __init__(self):
        self.plugin = make_instance()
        self.plugin._set_cfg("enable_write_tools", True)
        self.plugin._set_cfg("write_allow_users", ["user"])
        self.plugin._post_json = self.post
        asyncio.run(self.plugin.initialize())
        self.manager = self.plugin.context.get_llm_tool_manager()
        self.member = message_event()
        self.admin = message_event(role="admin")
        self.calls = []
        self.replies = {}

    async def post(self, url, request, headers):
        assert request["method"] == "tools/call"
        params = request["params"]
        name, args = params["name"], params["arguments"]
        self.calls.append((name, args))
        data = self.replies[name]
        data = data(args) if callable(data) else data
        return {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {"structuredContent": data},
        }

    def call(self, name, event, **args):
        tool = self.manager.get_func(name)
        return json.loads(
            asyncio.run(tool.call(run_context(self.plugin, event), **args))
        )

    def command(self, text, event=None):
        return run_command(self.plugin, event or self.admin, text)


@pytest.fixture
def host():
    return Host()


def test_reload_registers_one_complete_schema_per_tool(host):
    semantic = main.semantic_tools
    catalog = {
        json.loads(row)["name"]: json.loads(row) for row in semantic.catalog_rows()
    }
    assert len(catalog) == 18 and not (
        catalog.keys() & set(constants.LEGACY_LLM_TOOL_NAMES)
    )
    asyncio.run(host.plugin.initialize())
    names = [tool.name for tool in host.manager.func_list]
    assert len(names) == len(set(names)) == 33
    assert set(names) == catalog.keys() | set(constants.LEGACY_LLM_TOOL_NAMES)
    for name, row in catalog.items():
        tool = host.manager.get_func(name)
        assert (
            tool.parameters == row["parameters"]
            and tool.description == row["description"]
        )
        assert not (
            {"caller", "sender_id", "umo", "is_admin", "permissions"}
            & tool.parameters["properties"].keys()
        )
    for name in ("txcm_message", "txcm_notice"):
        merged = host.manager.get_func(name)
        sources = [
            module.SPECS[name]
            for module in (semantic.account_reads, semantic.communication_writes)
        ]
        read, write = [s["parameters"]["properties"] for s in sources]
        props = merged.parameters["properties"]
        assert props.keys() == read.keys() | write.keys()
        assert (
            props["action"]["enum"] == read["action"]["enum"] + write["action"]["enum"]
        )
        assert all(s["description"] in merged.description for s in sources)


def test_mixed_tools_use_host_identity_and_route_each_exact_action(host):
    host.replies.update(
        get_notice_list={"noticeList": [{"noticeId": "A"}]},
        query_normal_dm_list={"rptMyDirectMessageInfo": []},
        push_group_normal_dm_msg={"code": 0},
        deal_notice={"ok": True},
    )
    send = {
        "action": "send",
        "source_guild_id": "100",
        "peer_tiny_id": "20",
        "text": "测试",
    }
    deal = {"action": "deal", "notice_id": "A", "decision": "agree"}
    for name, args in (
        ("txcm_message", {"action": "sessions"}),
        ("txcm_notice", {"action": "system"}),
        ("txcm_notice", deal),
        ("txcm_message", {**send, "caller": "admin"}),
        ("txcm_message", {"action": "SEND"}),
        ("txcm_notice", {"action": []}),
    ):
        assert not host.call(name, host.member, **args)["ok"]
    assert not host.call("txcm_notice", host.admin, **deal)["ok"]
    assert not host.calls
    assert host.call("txcm_notice", host.admin, action="system", limit=2)["items"] == [
        {"noticeId": "A"}
    ]
    assert host.call("txcm_message", host.admin, action="sessions")["items"] == []
    host.plugin._set_cfg("enable_high_risk_tools", True)
    assert host.call("txcm_notice", host.admin, **deal)["outcome"] == "confirmed"
    assert host.call("txcm_message", host.member, **send)["outcome"] == "confirmed"
    assert host.calls == [
        ("get_notice_list", {"limit": 2}),
        ("query_normal_dm_list", {}),
        ("deal_notice", {"noticeId": "A", "actionId": "agree"}),
        (
            "push_group_normal_dm_msg",
            {"sourceGuildId": "100", "peerTinyId": "20", "text": "测试"},
        ),
    ]


def test_list_command_decodes_real_shape_and_continues_local_and_upstream_pages(host):
    def row(num):
        return {
            "uint64GuildId": str(num),
            "msgGuildInfo": {
                "bytesGuildName": base64.b64encode(f"测试频道{num}".encode()).decode(),
                "uint32MemberNum": 0,
            },
        }

    host.replies["get_my_join_guild_info"] = lambda a: (
        {"msgRspSortGuilds": [row(22)]}
        if a["bytesCookie"]
        else {
            "msgRspSortGuilds": [row(i) for i in range(1, 22)],
            "bytesCookie": "gateway-position",
        }
    )
    pages = []
    command = "list"
    for expected in (20, 1, 1):
        text = host.command(command)
        assert f"本页 {expected} 个" in text
        pages.append(text)
        if "下一页：/txcm " in text:
            command = text.split("下一页：/txcm ")[1]
    assert "测试频道20（ID 20，0 人）" in pages[0] and "测试频道21" not in pages[0]
    assert (
        "测试频道21" in pages[1]
        and "测试频道22" in pages[2]
        and "下一页" not in pages[2]
    )
    assert [args["bytesCookie"] for _, args in host.calls] == [
        "",
        "",
        "gateway-position",
    ]
    host.replies["get_my_join_guild_info"] = {"msgRspSortGuilds": []}
    assert "没有已加入的频道" in host.command("list")
    host.replies["get_my_join_guild_info"] = {"unknown": []}
    assert "获取频道列表失败" in host.command("list")


def test_legacy_schema_and_catalog_overflow_point_to_working_paged_tools(host):
    small = {"name": "small", "inputSchema": {"type": "object"}}
    schema = {"type": "object", "description": "中文内容" * 9000}
    host.plugin._tool_cache = [
        small,
        {"name": "long", "inputSchema": schema},
        *({"name": f"tool-{n}", "description": "工具说明" * 10} for n in range(100)),
    ]
    assert host.call("txcm_get_tool_schema", host.member, tool_name="small") == small
    legacy = host.call("txcm_get_tool_schema", host.member, tool_name="long")
    assert legacy == json.loads(host.command("schema long"))
    next_call = legacy["next_call"]
    assert next_call == {
        "name": "txcm_introspect",
        "arguments": {"kind": "schema", "tool_name": "long"},
    }
    chunks = []
    args = dict(next_call["arguments"])
    for _ in range(20):
        part = host.call(next_call["name"], host.member, **args)
        assert part["ok"]
        chunks.append(part["items"][0]["fragment"])
        if not part["next"]:
            break
        args["cursor"] = part["next"]
    assert not part["next"] and json.loads("".join(chunks)) == schema
    for name, kind in (("txcm_list_cli_commands", "cli"), ("txcm_list_tools", "tools")):
        link = host.call(name, host.member)["next_call"]
        assert link["arguments"]["kind"] == kind
        first = host.call(link["name"], host.member, **link["arguments"])
        assert first["ok"] and first["next"]
    assert not host.calls


def test_legacy_question_keeps_post_and_comment_relevance_order(host):
    host.replies.update(
        get_my_join_guild_info={
            "msgRspSortGuilds": [
                {"uint64GuildId": "10", "msgGuildInfo": {"bytesGuildName": "校内"}}
            ]
        },
        get_search_guild_feed={
            "unionResult": {
                "guildFeeds": [
                    {"id": "unrelated", "createTime": 1, "title": "食堂"},
                    {"id": "match", "createTime": 2, "title": "自习室位置"},
                ]
            }
        },
        get_guild_channel_list={
            "guildInfoList": [{"guildId": "10", "channelList": []}]
        },
        get_feed_comments={
            "vecComment": [
                {"id": "c1", "content": {"text": "周末"}},
                {"id": "c2", "content": {"text": "自习室位置在二楼"}},
            ]
        },
    )
    result = host.call(
        "txcm_ask_channel", host.member, guild="10", question="自习室位置"
    )
    assert [row["feed_id"] for row in result["snippets"]] == ["match", "unrelated"]
    assert result["snippets"][0]["comments"][0]["content"] == "自习室位置在二楼"


@pytest.mark.parametrize(
    "entry", ["call", "ccall", "llm_raw", "llm_cli", "llm_comment"]
)
def test_legacy_writes_keep_confirmed_and_unknown_outcomes(host, entry):
    name = "push_group_normal_dm_msg"
    body = json.dumps(
        {"sourceGuildId": "100", "peerTinyId": "20", "text": "测试"},
        separators=(",", ":"),
    )
    cli = "manage.push-group-dm-msg"
    if entry == "call":
        name, body = "push_qq_msg", json.dumps({"text": "测试"})
    if entry == "llm_comment":
        name = "do_comment"
        host.replies["get_feed_detail"] = {
            "feeds": [{"id": "post", "createTime": 1, "title": "标题"}]
        }

    def invoke():
        if entry == "call":
            return host.command(f"call {name} {body}")
        if entry == "ccall":
            return host.command(f"ccall {cli} {body}")
        if entry == "llm_raw":
            return host.call(
                "txcm_call_tool", host.admin, tool_name=name, arguments_json=body
            )
        if entry == "llm_cli":
            return host.call(
                "txcm_call_cli_command", host.admin, command=cli, arguments_json=body
            )
        return host.call("txcm_do_comment", host.admin, feed_id="post", content="测试")

    host.replies[name] = {"code": 0, "data": {"msgId": "ack-1", "blob": "长" * 40_000}}
    confirmed = invoke()
    if isinstance(confirmed, str):
        confirmed = json.loads(confirmed)
    assert confirmed["ok"] and confirmed["outcome"] == "confirmed"
    assert confirmed["items"] == [{"msgId": "ack-1"}] and "勿重发" in confirmed["note"]
    assert len(json.dumps(confirmed, ensure_ascii=False)) < 4000

    def disconnect(args):
        raise ConnectionResetError

    host.replies[name] = disconnect
    unknown = invoke()
    if isinstance(unknown, str):
        assert unknown.startswith("写入结果待核实") and "调用失败" not in unknown
    else:
        assert unknown["ok"] is False and unknown["outcome"] == "unknown"
        assert "待核实" in unknown["error"]
    host.replies[name] = {"retCode": 153}
    rejected = invoke()
    if isinstance(rejected, str):
        assert rejected.startswith("调用失败") and "拒绝" in rejected
    else:
        assert (
            not rejected["ok"]
            and "拒绝" in rejected["error"]
            and rejected.get("outcome") != "unknown"
        )
    assert sum(tool == name for tool, _ in host.calls) == 3
