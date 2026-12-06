"""通过 AstrBot 注册的工具及命令验证模型协议，不调用真实账号。"""

import asyncio
import base64
import json

import pytest
from jsonschema import Draft7Validator
from test_mcp_wiring import (
    install_fake_transport,
    main,
    make_instance,
    message_event,
    run_command,
    run_context,
)


class Host:
    def __init__(self, context=None):
        self.plugin = make_instance(context)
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


@pytest.mark.parametrize("reload_plugin", [False, True], ids=["initial", "reload"])
def test_manager_and_openai_schema_only_expose_semantic_tools(host, reload_plugin):
    manager = host.manager
    if reload_plugin:
        asyncio.run(host.plugin.terminate())
        host = Host(host.plugin.context)
        assert host.manager is manager

    specs = main.semantic_tools.SPECS
    registered = [tool.name for tool in host.manager.func_list]
    assert len(registered) == len(set(registered)) == 18
    assert set(registered) == specs.keys()
    assert {"txcm_call_tool", "txcm_call_cli_command"}.isdisjoint(registered)

    exposed = host.manager.get_func_desc_openai_style()
    functions = {tool["function"]["name"]: tool["function"] for tool in exposed}
    assert len(exposed) == len(functions) == 18
    assert all(tool["type"] == "function" for tool in exposed)
    assert functions == {name: {"name": name, **spec} for name, spec in specs.items()}
    for function in functions.values():
        schema = function["parameters"]
        Draft7Validator.check_schema(schema)
        assert schema["type"] == "object"
        fields = schema["properties"].keys()
        assert set(schema.get("required", [])) <= fields
        assert {
            "caller",
            "sender_id",
            "umo",
            "is_admin",
            "permissions",
            "arguments_json",
        }.isdisjoint(fields)
    search = functions["txcm_search"]["parameters"]["properties"]
    assert "ask" in search["scope"]["enum"]

    host.replies["get_notice_list"] = {"noticeList": [{"noticeId": "N1"}]}
    notice = host.call("txcm_notice", host.admin, action="system", limit=1)
    assert notice["ok"] and notice["items"] == [{"noticeId": "N1"}]
    assert host.calls == [("get_notice_list", {"limit": 1})]


def test_mixed_tools_expose_both_action_schemas(host):
    semantic = main.semantic_tools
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


def test_schema_command_returns_small_schema_and_executable_large_schema_guide(host):
    small = {
        "name": "small_tool",
        "inputSchema": {
            "type": "object",
            "properties": {"keyword": {"type": "string"}},
            "required": ["keyword"],
        },
    }
    schema = {"type": "object", "description": "中文内容" * 3000}
    calls = []
    tools = [small, {"name": "long", "inputSchema": schema}]
    install_fake_transport(host.plugin, calls, tool_result={"result": {"tools": tools}})
    assert json.loads(host.command("schema small-tool", host.member)) == small
    guide = json.loads(host.command("schema long", host.member))["next_call"]
    assert guide == {
        "name": "txcm_introspect",
        "arguments": {"kind": "schema", "tool_name": "long"},
    }
    chunks = []
    args = dict(guide["arguments"])
    for _ in range(20):
        part = host.call(guide["name"], host.member, **args)
        assert part["ok"]
        chunks.append(part["items"][0]["fragment"])
        if not part["next"]:
            break
        args["cursor"] = part["next"]
    assert not part["next"] and len(chunks) > 1
    assert json.loads("".join(chunks)) == schema
    assert [method for method, _, _ in calls] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
    ]


@pytest.mark.parametrize("entry", ["call", "ccall", "txcm_message"])
def test_writes_preserve_large_ack_and_distinguish_unknown_from_rejection(host, entry):
    name = "push_group_normal_dm_msg"
    wire = {"sourceGuildId": "100", "peerTinyId": "20", "text": "测试"}
    body = json.dumps(wire, separators=(",", ":"))

    def invoke():
        if entry == "call":
            return host.command(f"call {name} {body}", host.member)
        if entry == "ccall":
            return host.command(f"ccall manage.push-group-dm-msg {body}", host.member)
        return host.call(
            entry,
            host.member,
            action="send",
            source_guild_id="100",
            peer_tiny_id="20",
            text="测试",
        )

    host.replies[name] = {"code": 0, "data": {"msgId": "ack-1", "blob": "长" * 40_000}}
    confirmed = invoke()
    if entry != "txcm_message":
        confirmed = json.loads(confirmed)
    assert confirmed["ok"] and confirmed["outcome"] == "confirmed"
    assert confirmed["items"] == [{"msgId": "ack-1"}] and "勿重发" in confirmed["note"]
    assert len(json.dumps(confirmed, ensure_ascii=False)) < 4000

    def disconnect(args):
        raise ConnectionResetError

    host.replies[name] = disconnect
    unknown = invoke()
    host.replies[name] = {"retCode": 153}
    rejected = invoke()
    if entry == "txcm_message":
        assert not unknown["ok"] and unknown["outcome"] == "unknown"
        assert "待核实" in unknown["error"]
        assert not rejected["ok"] and rejected["outcome"] == "rejected"
        assert "153" in rejected["error"]
    else:
        assert unknown.startswith("写入结果待核实") and "调用失败" not in unknown
        assert rejected.startswith("调用失败")
        assert "拒绝" in rejected and "153" in rejected
    assert host.calls == [(name, wire)] * 3
