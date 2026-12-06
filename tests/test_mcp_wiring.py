"""用真实 AstrBot 的注册接口、命令过滤器和离线传输验证 MCP 与权限。"""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import pathlib
import sys
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

PLUGIN_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR.parent))

main = importlib.import_module(f"{PLUGIN_DIR.name}.main")
constants = importlib.import_module(f"{PLUGIN_DIR.name}.app.core.constants")
device_login = importlib.import_module(f"{PLUGIN_DIR.name}.app.services.device_login")
mcp_client = importlib.import_module(f"{PLUGIN_DIR.name}.app.services.mcp_client")
skill_guide = importlib.import_module(f"{PLUGIN_DIR.name}.app.models.skill_guide")

TOKEN = "tok:v1_abc"
ENDPOINT = "https://example.invalid/mcp"


def make_instance(context=None):
    from astrbot.core.provider.func_tool_manager import FunctionToolManager

    if context is None:
        context = main.Context.__new__(main.Context)
        context.provider_manager = SimpleNamespace(llm_tools=FunctionToolManager())
    return main.TencentChannelCommunityPlugin(
        context,
        {
            "account_settings": {"qq_ai_connect_token": TOKEN},
            "connection_settings": {
                "mcp_endpoint": ENDPOINT,
                "min_request_interval_ms": 0,
            },
        },
    )


def message_event(sender="user", *, platform="qq", room="room", role="member"):
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata

    msg = AstrBotMessage()
    msg.type = MessageType.GROUP_MESSAGE
    msg.self_id = "bot"
    msg.sender = MessageMember(sender, "Test")
    msg.group_id = room
    msg.message = []
    event = main.AstrMessageEvent(
        "", msg, PlatformMetadata(platform, "", platform), room
    )
    event.role = role
    event.is_at_or_wake_command = True
    return event


def admin_caller():
    return main.Caller.from_event(message_event(role="admin"))


def run_context(inst, event):
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.astr_agent_context import AstrAgentContext

    return ContextWrapper(context=AstrAgentContext(context=inst.context, event=event))


def ack_response(url, payload, headers):
    return {
        "jsonrpc": "2.0",
        "id": payload["id"],
        "result": {"content": [{"type": "text", "text": "code(0):0"}]},
    }


def guild_list_response(name, cookie=""):
    guild = {"uint64GuildId": "17", "msgGuildInfo": {"bytesGuildName": name}}
    data = {"msgRspSortGuilds": [guild], "bytesCookie": cookie}
    return {"result": {"structuredContent": data}}


@pytest.fixture
def gateway():
    inst = make_instance()
    inst._post_json = AsyncMock(side_effect=ack_response)
    return inst


@pytest.fixture
def registered(gateway):
    asyncio.run(gateway.initialize())
    return gateway.context.get_llm_tool_manager()


def run_command(inst, event, text, core_config=None):
    return asyncio.run(run_command_async(inst, event, text, core_config))


async def run_command_async(inst, event, text, core_config=None):
    event.message_str = "txcm " + text
    group = inst.txcm.parent_group
    name = text.split()[0]
    command = next(cmd for cmd in group.sub_command_filters if cmd.command_name == name)
    cfg = core_config or {}
    if not group.filter(event, cfg) or not command.filter(event, cfg):
        return None

    handler = command.get_handler_md().handler
    results = handler(inst, event, **event.get_extra("parsed_params"))
    return "\n".join([result.get_plain_text() async for result in results])


def install_fake_transport(inst, calls, *, tool_result=None):
    """替换 _post_json，记录每次调用的 method / url / headers。"""

    async def fake_post(url, payload, headers=None):
        calls.append((payload.get("method"), url, dict(headers or {})))
        method = payload.get("method")
        if method == "initialize":
            return {"result": {"serverInfo": {"name": "fake"}}}
        if method == "notifications/initialized":
            return {}
        return tool_result if tool_result is not None else {"result": {}}

    inst._post_json = fake_post


def test_initialize_sends_notification_and_never_uses_authorization_header():
    inst = make_instance()
    calls = []
    install_fake_transport(inst, calls)

    asyncio.run(inst._initialize_mcp())

    assert [method for method, _, _ in calls] == [
        "initialize",
        "notifications/initialized",
    ]
    for method, url, headers in calls:
        assert parse_qs(urlsplit(url).query)["token"] == [TOKEN], (
            f"{method} 必须把 token 放在 query"
        )
        assert "Authorization" not in headers, f"{method} 不能带 Authorization 头"


def test_tools_call_adds_authorization_header_on_top_of_query_token():
    inst = make_instance()
    calls = []
    install_fake_transport(
        inst,
        calls,
        tool_result={
            "result": {
                "isError": False,
                "content": [
                    {"type": "text", "text": "code(0):0"},
                    {"type": "text", "text": 'message(返回信息):{"ok":true}'},
                ],
            }
        },
    )

    parsed = asyncio.run(
        inst.call_mcp_tool("get_guild_feeds", {"guildId": "1"}, caller=admin_caller())
    )

    tool_calls = [item for item in calls if item[0] == "tools/call"]
    assert len(tool_calls) == 1
    _, url, headers = tool_calls[0]
    assert parse_qs(urlsplit(url).query)["token"] == [TOKEN]
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert parsed["code"] == 0
    assert parsed["message"] == {"ok": True}


def test_transient_failure_is_retried_then_succeeds(monkeypatch):
    """第一次超时，第二次成功——重试必须真的发生。"""
    inst = make_instance()
    monkeypatch.setattr(mcp_client, "MCP_RETRY_BACKOFF_SECONDS", 0)
    attempts = {"count": 0}

    async def fake_post(url, payload, headers=None):
        if payload.get("method") == "initialize":
            return {"result": {"serverInfo": {}}}
        if payload.get("method") == "notifications/initialized":
            return {}
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise main.TencentChannelError("请求腾讯频道端点超时。")
        return {
            "result": {
                "isError": False,
                "content": [{"type": "text", "text": "code(0):0"}],
            }
        }

    inst._post_json = fake_post
    parsed = asyncio.run(
        inst.call_mcp_tool("get_guild_feeds", {"guildId": "1"}, caller=admin_caller())
    )
    assert attempts["count"] == 2
    assert parsed["code"] == 0


def test_non_retryable_error_is_not_retried():
    """api info not exist 表示工具名不对，不该浪费重试。"""
    inst = make_instance()
    attempts = {"count": 0}

    async def fake_post(url, payload, headers=None):
        if payload.get("method") == "initialize":
            return {"result": {"serverInfo": {}}}
        if payload.get("method") == "notifications/initialized":
            return {}
        attempts["count"] += 1
        return {
            "result": {
                "isError": True,
                "_meta": {
                    "AdditionalFields": {
                        "retCode": 130001,
                        "errMsg": "api info not exist",
                    }
                },
                "content": [{"type": "text", "text": "code(130001):130001"}],
            }
        }

    inst._post_json = fake_post
    with pytest.raises(main.TencentChannelError, match="130001"):
        asyncio.run(
            inst.call_mcp_tool(
                "get_guild_feeds", {"guildId": "1"}, caller=admin_caller()
            )
        )
    assert attempts["count"] == 1


def test_plugin_class_keeps_gateway_mixins():
    """拆分出的网关能力（MCP 客户端 / 设备码登录）必须仍混入插件类。"""
    assert issubclass(main.TencentChannelCommunityPlugin, mcp_client.McpClientMixin)
    assert issubclass(main.TencentChannelCommunityPlugin, device_login.DeviceLoginMixin)


def test_skill_guide_default_output_covers_every_section():
    """新增 topic 段落却忘了加进默认顺序，会导致该段永远不出现在完整说明里。"""
    missing = [
        name
        for name in skill_guide.SECTIONS
        if name not in skill_guide._DEFAULT_TOPIC_ORDER
    ]
    assert not missing, f"未纳入默认顺序的 topic: {missing}"
    for name in skill_guide._DEFAULT_TOPIC_ORDER:
        assert skill_guide.skill_guide_text(name) == skill_guide.SECTIONS[name]


@pytest.mark.parametrize(
    "name, arguments, admin, write, high, allowed",
    [
        ("get-guild-feeds", {"guildId": "1"}, False, False, False, True),
        ("get_notice_list", {}, False, True, True, False),
        ("get_interact_notice", {}, False, True, True, False),
        ("query_user_guild_digest", {}, False, True, True, False),
        ("query_guild_channel_msg", {}, False, True, True, False),
        ("query_normal_dm_list", {}, False, True, True, False),
        ("query_normal_dm_list", {}, True, False, False, True),
        ("apply_media_upload_status_sync", {}, True, False, True, False),
        ("apply_media_upload_status_sync", {}, False, True, False, False),
        ("do_comment", {"commentType": 1}, False, True, False, True),
        ("do-comment", {"commentType": 0}, False, True, True, False),
        ("do_comment", {"commentType": 2}, True, True, False, False),
        ("do_reply", {"replyType": 1}, False, False, True, False),
        ("do_reply", {"replyType": 0}, True, False, True, False),
        ("do_reply", {"replyType": 2}, True, True, True, True),
        ("del_feed", {}, True, False, True, False),
        ("delete_channel", {}, True, True, False, False),
        ("modify_member_shut_up", {}, False, True, True, False),
        ("leave_guild", {}, False, True, True, False),
        ("kick_guild_member", {}, False, True, True, False),
        ("deal_notice", {}, False, True, True, False),
        ("get_future_tool", {}, True, True, True, False),
    ],
)
def test_gateway_checks_actual_target_before_throttle(
    gateway, name, arguments, admin, write, high, allowed
):
    gateway.config["tool_settings"] = {
        "write_allow_users": ["user"],
        "enable_write_tools": write,
        "enable_high_risk_tools": high,
    }
    caller = main.Caller.from_event(message_event(role="admin" if admin else "member"))
    call = gateway.call_mcp_tool(name, arguments, caller=caller)
    if not allowed:
        with pytest.raises(main.TencentChannelError):
            asyncio.run(call)
        gateway._post_json.assert_not_awaited()
        assert gateway._last_call_at == 0
        return
    assert asyncio.run(call)["code"] == 0
    gateway._post_json.assert_awaited_once()
    payload = gateway._post_json.await_args.args[1]
    assert payload["method"] == "tools/call"
    assert payload["params"] == {"name": name.replace("-", "_"), "arguments": arguments}


@pytest.mark.parametrize(
    "name, arguments",
    [
        ("do_comment", {}),
        ("do_comment", {"commentType": True}),
        ("do_reply", {"replyType": "1"}),
        ("do_reply", {"replyType": 1.5}),
        ("do_reply", {"replyType": 3}),
        ("do_comment", {"commentType": 1, "comment_type": 2}),
        ("change_role_member", {}),
        ("change_role_member", {"changeDetails": []}),
        ("change_role_member", {"changeDetails": [{"roleId": "3"}]}),
        (
            "change_role_member",
            {"changeDetails": [{"roleId": "02", "addTinyids": ["1"]}]},
        ),
        (
            "change_role_member",
            {"changeDetails": [{"roleId": "2", "addTinyids": ["1"]}, None]},
        ),
        (
            "change_role_member",
            {
                "changeDetails": [
                    {"roleId": "3", "addTinyids": ["1"], "removeTinyids": "2"}
                ]
            },
        ),
    ],
)
def test_ambiguous_actions_never_reach_transport_even_as_admin(
    gateway, name, arguments
):
    gateway.config["tool_settings"] = {
        "enable_write_tools": True,
        "enable_high_risk_tools": True,
    }
    with pytest.raises(main.TencentChannelError):
        asyncio.run(gateway.call_mcp_tool(name, arguments, caller=admin_caller()))
    gateway._post_json.assert_not_awaited()
    assert gateway._last_call_at == 0


@pytest.mark.parametrize(
    "second",
    [
        {"roleId": "3", "removeTinyids": ["18"]},
        {"roleId": "2", "addTinyids": ["18"]},
        {"roleId": "2", "removeTinyids": ["18"]},
    ],
)
def test_whitelisted_commands_check_whole_role_batch(gateway, second):
    event = message_event()
    gateway.config["tool_settings"] = {
        "write_allow_sessions": [event.unified_msg_origin],
        "enable_write_tools": True,
        "enable_high_risk_tools": True,
    }
    addition = {"roleId": "3", "addTinyids": ["17"]}
    arguments = {"guildId": "7", "changeDetails": [addition]}
    benign = json.dumps(arguments, separators=(",", ":"))
    result = run_command(gateway, event, f"call change-role-member {benign}")
    assert json.loads(result)["code"] == 0
    assert gateway._post_json.await_args.args[1]["params"]["arguments"] == arguments
    assert (
        json.loads(
            run_command(gateway, event, f"ccall manage.add-role-members {benign}")
        )["result"]["code"]
        == 0
    )
    gateway._post_json.reset_mock()
    arguments["changeDetails"].append(second)
    batch = json.dumps(arguments, separators=(",", ":"))
    for prefix in ("call change_role_member", "ccall manage.add-role-members"):
        assert "仅限 AstrBot 管理员" in run_command(gateway, event, f"{prefix} {batch}")
    gateway._post_json.assert_not_awaited()
    result = run_command(
        gateway, message_event(role="admin"), f"ccall manage.add-role-members {batch}"
    )
    assert json.loads(result)["result"]["code"] == 0
    assert gateway._post_json.await_args.args[1]["params"]["arguments"] == arguments


@pytest.mark.parametrize(
    ("name", "arguments", "cli"),
    [
        (
            "create_guild",
            {
                "guildName": "测试",
                "source": {},
                "guildProfile": "测试",
                "uint32GuildCommunityType": 2,
            },
            "manage.create-theme-private-guild",
        ),
        (
            "upload_guild_avatar",
            {"guildId": "17", "img": "fixture"},
            "manage.upload-guild-avatar",
        ),
        ("upload_guild_avatar_pre", {"img": "fixture"}, None),
        ("apply_media_upload", {"reqHead": {}, "uploadReq": {}}, None),
        ("apply_media_upload_status_sync", {"reqHead": {}, "uploadReq": {}}, None),
    ],
)
def test_admin_raw_only_write_routes(gateway, name, arguments, cli):
    assert name in constants.ADMIN_RAW_ONLY_TOOLS
    mapped = {
        key for key, item in main.CLI_COMMANDS.items() if item.get("tool") == name
    }
    assert mapped == ({cli} if cli else set())
    body = json.dumps(arguments, separators=(",", ":"))
    commands = [f"call {name.replace('_', '-')} {body}"]
    if cli:
        commands.append(f"ccall {cli} {body}")
    member, admin = message_event(), message_event(role="admin")
    gateway.config["tool_settings"] = {
        "write_allow_users": [member.get_sender_id()],
        "enable_write_tools": True,
        "enable_high_risk_tools": False,
    }
    for command in commands:
        assert "仅限 AstrBot 管理员" in run_command(gateway, member, command)
    assert gateway._last_call_at == 0
    with pytest.raises(main.TencentChannelError, match="仅限 AstrBot 管理员"):
        asyncio.run(
            gateway._write_once(name, arguments, main.Caller.from_event(member), TOKEN)
        )
    gateway._set_cfg("enable_write_tools", False)
    for command in commands:
        assert "启用写操作工具" in run_command(gateway, admin, command)
    gateway._post_json.assert_not_awaited()

    gateway._set_cfg("enable_write_tools", True)
    for command in commands:
        result = json.loads(run_command(gateway, admin, command))
        assert result.get("result", result)["code"] == 0
    assert [call.args[1]["params"] for call in gateway._post_json.await_args_list] == [
        {"name": name, "arguments": arguments} for _ in commands
    ]


def test_allowlists_are_exact_and_use_plugin_config(gateway):
    event = message_event()
    query = 'call get-feed-detail {"feedId":"f1"}'
    misleading = {"tool_settings": {"write_allow_users": ["user"]}}
    assert "白名单" in run_command(gateway, event, query, misleading)
    gateway._set_cfg("write_allow_users", "user123")
    assert "白名单" in run_command(gateway, event, query)
    gateway._set_cfg("write_allow_users", ["qq:user", "user123"])
    gateway._set_cfg("write_allow_sessions", [event.unified_msg_origin + "2"])
    assert "白名单" in run_command(gateway, event, query)
    gateway._post_json.assert_not_awaited()
    gateway._set_cfg("write_allow_users", ["user"])
    assert (
        json.loads(run_command(gateway, message_event(platform="other"), query))["code"]
        == 0
    )
    gateway._set_cfg("write_allow_users", [])
    gateway._set_cfg("write_allow_sessions", [event.unified_msg_origin])
    assert (
        json.loads(run_command(gateway, message_event(sender="another"), query))["code"]
        == 0
    )
    assert "白名单" in run_command(gateway, message_event(platform="other"), query)
    assert gateway._post_json.await_count == 2


@pytest.mark.parametrize(
    "state, event_role, cap, allowed",
    [
        ("missing", "admin", True, True),
        ("missing", "admin", False, False),
        ("none", "admin", True, True),
        ("none", "admin", False, False),
        ("none", "member", True, False),
        ("member", "admin", True, False),
        ("admin", "member", True, True),
        ("admin", "admin", False, False),
        ("invalid", "admin", True, False),
    ],
)
def test_admin_only_semantic_tool_uses_current_input_permissions(
    gateway, registered, state, event_role, cap, allowed
):
    from astrbot.core.agent.run_context import ContextWrapper

    event = message_event(role=event_role)
    event.set_extra("_api_key_allow_admin_role", cap)
    gateway._set_cfg("write_allow_users", [event.get_sender_id()])
    ctx = run_context(gateway, event)
    if state == "missing":
        if hasattr(ctx.context, "permissions"):
            ctx = ContextWrapper(context=SimpleNamespace(event=event))
    elif state == "invalid":
        ctx.context.permissions = SimpleNamespace(is_admin=True)
    elif state == "none":
        ctx.context.permissions = None
    else:
        from astrbot.core.agent.runtime import AgentPermissions, AgentRole

        ctx.context.permissions = AgentPermissions(AgentRole(state))
    gateway._post_json.side_effect = [
        {"result": {"structuredContent": {"noticeList": [{"noticeId": "N1"}]}}}
    ]
    notice = registered.get_func("txcm_notice")
    reply = json.loads(asyncio.run(notice.call(ctx, action="system", limit=1)))
    if allowed:
        assert reply["ok"] and reply["items"] == [{"noticeId": "N1"}]
        gateway._post_json.assert_awaited_once()
        assert gateway._post_json.await_args.args[1]["params"] == {
            "name": "get_notice_list",
            "arguments": {"limit": 1},
        }
    else:
        assert not reply["ok"] and not reply["items"]
        assert ("身份" if state == "invalid" else "管理员") in reply["error"]
        gateway._post_json.assert_not_awaited()


@pytest.mark.parametrize("source", ["cron", "background_task", "plugin", "legacy_cron"])
def test_noninteractive_admin_cannot_write(gateway, registered, source):
    base = message_event(role="admin")
    if source == "legacy_cron":
        event = base
        event.platform_meta.name = "cron"
        event.set_extra("cron_job", {"id": "test"})
    else:
        from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent

        event = AgentWakeupEvent(
            context=gateway.context,
            session=base.session,
            platform_meta=base.platform_meta,
            source=source,
            prompt="test",
            role="admin",
            source_event=base,
        )
    gateway.config["tool_settings"] = {
        "write_allow_sessions": [event.unified_msg_origin],
        "enable_write_tools": True,
        "enable_high_risk_tools": True,
    }
    tool = registered.get_func("txcm_message")
    ctx = run_context(gateway, event)
    result = json.loads(asyncio.run(tool.call(ctx, action="notify_self", text="测试")))
    assert not result["ok"] and "后台" in result["error"]
    gateway._post_json.assert_not_awaited()
    assert gateway._last_call_at == 0


def test_revoked_reader_cannot_continue_a_private_guild_page(gateway, registered):
    ctx = run_context(gateway, message_event())
    gateway._set_cfg("write_allow_users", ["user"])
    gateway._post_json.side_effect = [guild_list_response("私有频道", "page-two")]
    tool = registered.get_func("txcm_guild")
    first = json.loads(asyncio.run(tool.call(ctx, action="list")))
    assert first["ok"] and first["next"] and first["items"][0]["name"] == "私有频道"
    gateway._post_json.assert_awaited_once()
    gateway._post_json.reset_mock()

    gateway._set_cfg("write_allow_users", [])
    denied = json.loads(
        asyncio.run(tool.call(ctx, action="list", cursor=first["next"]))
    )
    assert not denied["ok"] and denied["items"] == [] and "白名单" in denied["error"]
    gateway._post_json.assert_not_awaited()


def test_untrusted_calls_cannot_supply_their_own_identity(gateway, registered):
    gateway.config["tool_settings"] = {
        "enable_write_tools": True,
        "enable_high_risk_tools": True,
    }
    with pytest.raises(main.TencentChannelError, match="身份"):
        asyncio.run(gateway.call_mcp_tool("publish_feed", {"is_admin": True}))
    admin = message_event("owner", room="staff", role="admin")
    trusted = main.Caller.from_event(admin)
    ctx = run_context(gateway, message_event())
    gateway._set_cfg("write_allow_users", ["user"])
    tool = registered.get_func("txcm_message")
    args = {"action": "notify_self", "text": "测试"}
    for identity in (
        {"caller": trusted},
        {"is_admin": True},
        {"permissions": {"role": "admin"}},
        {"sender_id": trusted.sender_id},
        {"umo": trusted.umo},
    ):
        denied = json.loads(asyncio.run(tool.call(ctx, **args, **identity)))
        assert not denied["ok"] and "参数" in denied["error"]
    missing = json.loads(asyncio.run(tool.call(None, **args)))
    assert not missing["ok"] and "身份" in missing["error"]
    gateway._post_json.assert_not_awaited()

    accepted = json.loads(asyncio.run(tool.call(run_context(gateway, admin), **args)))
    assert accepted["ok"] and accepted["outcome"] == "confirmed"
    gateway._post_json.assert_awaited_once()
    assert gateway._post_json.await_args.args[1]["params"] == {
        "name": "push_qq_msg",
        "arguments": {"text": "测试"},
    }


@pytest.mark.parametrize("revoke", [False, True])
def test_composite_call_keeps_its_caller_and_rechecks_before_write(
    gateway, registered, revoke
):
    gateway.config["tool_settings"] = {
        "write_allow_users": ["user"],
        "enable_write_tools": True,
    }
    read_started, resume = asyncio.Event(), asyncio.Event()
    sent = []

    async def transport(url, payload, headers):
        params = payload["params"]
        sent.append(params["name"])
        if params["name"] == "get_feed_detail":
            data = {
                "feed": {
                    "id": "f1",
                    "createTime": 1,
                    "poster": {"id": "22"},
                    "channelInfo": {"sign": {"guildId": "17", "channelId": "8"}},
                }
            }
        elif params["name"] == "get_my_join_guild_info":
            read_started.set()
            await resume.wait()
            own = {"uint64GuildId": "17", "guildUserInfo": {"uint64Tinyid": "23"}}
            data = {"msgRspSortGuilds": [own]}
        else:
            assert params["name"] == "do_comment"
            assert params["arguments"]["feed"]["id"] == "f1"
            assert params["arguments"]["comment"]["postUser"] == {"id": "23"}
            return ack_response(url, payload, headers)
        return {"result": {"structuredContent": data}}

    gateway._post_json.side_effect = transport
    tool = registered.get_func("txcm_comment")

    async def interleave():
        async def comment(sender):
            return json.loads(
                await tool.call(
                    run_context(gateway, message_event(sender)),
                    action="comment",
                    feed_id="f1",
                    content="hello",
                )
            )

        pending = asyncio.create_task(comment("user"))
        try:
            await asyncio.wait_for(read_started.wait(), 2)
            denied = await asyncio.wait_for(comment("outsider"), 2)
            assert not denied["ok"] and "白名单" in denied["error"]
            if revoke:
                gateway._set_cfg("write_allow_users", [])
        finally:
            resume.set()
        return await pending

    result = asyncio.run(interleave())
    if revoke:
        assert not result["ok"] and "白名单" in result["error"]
        assert sent == ["get_feed_detail", "get_my_join_guild_info"]
    else:
        assert result["ok"] and result["outcome"] == "confirmed"
        assert sent == ["get_feed_detail", "get_my_join_guild_info", "do_comment"]


def test_public_metadata_never_probes_account(gateway, registered):
    gateway._post_json.side_effect = [
        {"result": {"serverInfo": {"name": "fixture"}}},
        {},
        {
            "result": {
                "tools": [
                    {"name": "get_feed_detail", "inputSchema": {"type": "object"}}
                ]
            }
        },
    ]
    gateway._session = MagicMock(closed=False)
    gateway._session.head.return_value.__aenter__.return_value.headers = {
        "x-cos-meta-tcc-version": "1.1.5"
    }
    event = message_event()
    tool = registered.get_func("txcm_introspect")
    reply = asyncio.run(tool.call(run_context(gateway, event), kind="status"))
    status = json.loads(reply)
    assert status["ok"] and status["items"][0]["tool_count"] == 1
    text = run_command(gateway, event, "status")
    assert "Token：已配置" in text and "工具数：1" in text
    assert "已解析频道数" not in text
    for key in ("guild_count", "credential_probe", ENDPOINT, TOKEN):
        assert key not in reply and key not in text
    assert "/txcm ccall" in run_command(gateway, event, "help")
    assert "/txcm login" in run_command(gateway, event, "guide login")
    assert "get_feed_detail" in run_command(gateway, event, "tools get_feed_detail")
    cli = run_command(gateway, event, "cli get-feed-detail")
    assert "feed.get-feed-detail -> get_feed_detail" in cli
    endpoints = run_command(gateway, event, "endpoints mcp-json-rpc")
    assert "mcp_json_rpc" in json.loads(endpoints)
    schema = run_command(gateway, event, "schema get-feed-detail")
    assert json.loads(schema)["name"] == "get_feed_detail"
    mapping = run_command(gateway, event, "map feed.get-feed-detail")
    assert json.loads(mapping)["tool"] == "get_feed_detail"
    assert [call.args[1]["method"] for call in gateway._post_json.await_args_list] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
    ]


def test_host_saved_permissions_remain_an_upper_bound(gateway, tmp_path, monkeypatch):
    from astrbot.core import resource_settings
    from astrbot.core.db.sqlite import SQLiteDatabase
    from astrbot.core.provider import func_tool_manager
    from astrbot.core.star.star import StarMetadata, star_map
    from astrbot.core.utils.shared_preferences import SharedPreferences

    module = f"data.plugins.{PLUGIN_DIR.name}"
    monkeypatch.setattr(
        main.TencentChannelFunctionTool,
        "__module__",
        module + ".tools.tencent_channel_tools",
    )
    monkeypatch.setitem(
        star_map, module + ".main", StarMetadata(name=PLUGIN_DIR.name, author="test")
    )
    db = SQLiteDatabase(str(tmp_path / "host.db"))
    prefs = SharedPreferences(db, str(tmp_path / "preferences.json"))
    monkeypatch.setattr(resource_settings, "sp", prefs)
    monkeypatch.setattr(func_tool_manager, "sp", prefs)
    gateway._set_cfg("write_allow_users", ["user"])
    gateway._post_json = AsyncMock(return_value=guild_list_response("测试"))
    ctx = run_context(gateway, message_event())
    name = "txcm_guild"
    manager = gateway.context.get_llm_tool_manager()

    async def check():
        legacy = {"_default": {name: "admin"}}
        try:
            await prefs.global_put("tool_permissions", legacy)
            await gateway.initialize()
            tools = manager.get_full_tool_set()
            tool = tools.get_tool(name)
            assert tool.resource_ref.source == "plugin"
            assert "requires admin" in await tool.call(ctx, action="list")
            gateway._post_json.assert_not_awaited()
            introspect = tools.get_tool("txcm_introspect")
            query = {"kind": "map", "command": "feed.get-feed-detail"}
            assert json.loads(await introspect.call(ctx, **query))["ok"]
            await resource_settings.update_setting(
                introspect.resource_ref, permission="admin"
            )
            await resource_settings.update_setting(
                tool.resource_ref, permission="member"
            )
            result = json.loads(await tool.call(ctx, action="list"))
            assert result["ok"] and result["items"][0]["guild_id"] == "17"
            await resource_settings.update_setting(
                tool.resource_ref, permission="admin"
            )
            await gateway.initialize()
            tools = manager.get_full_tool_set()
            tool = tools.get_tool(name)
            introspect = tools.get_tool("txcm_introspect")
            assert "requires admin" in await tool.call(ctx, action="list")
            assert "requires admin" in await introspect.call(ctx, **query)
            admin = run_context(gateway, message_event(role="admin"))
            assert json.loads(await introspect.call(admin, **query))["ok"]
            result = json.loads(await tool.call(admin, action="list"))
            assert result["ok"] and result["items"][0]["guild_id"] == "17"
            assert await prefs.global_get("tool_permissions") == legacy
        finally:
            await prefs.close()
            await db.engine.dispose()

    asyncio.run(check())
    assert [
        call.args[1]["params"]["name"] for call in gateway._post_json.await_args_list
    ] == ["get_my_join_guild_info", "get_my_join_guild_info"]


def test_real_config_reload_preserves_hidden_settings(tmp_path):
    path = tmp_path / "plugin.json"
    schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text("utf-8"))
    hidden = {
        "mcp_endpoint": "https://fixture.invalid/mcp-custom",
        "device_code_request_url": "https://fixture.invalid/device",
        "device_token_poll_url": "https://fixture.invalid/poll",
        "login_request_payload_json": '{"request":1}',
        "login_poll_payload_json": '{"poll":2}',
        "cache_tool_schema": False,
    }
    leaves = {
        key: item
        for section in schema.values()
        for key, item in section["items"].items()
    }
    invisible = {key for key, leaf in leaves.items() if leaf.get("invisible")}
    assert invisible == {*hidden, "cache_ttl_seconds"}
    old = {
        "connection_settings": {
            "cache_ttl_seconds": 137,
            "min_request_interval_ms": 1500,
        }
    }
    for key, value in hidden.items():
        section, name = constants.CONFIG_PATHS[key]
        old.setdefault(section, {})[name] = value
    path.write_text(json.dumps(old), encoding="utf-8-sig")
    inst = make_instance()
    inst.config = main.AstrBotConfig(str(path), schema=schema)
    for key, special in [
        ("write_allow_users", "sender_id"),
        ("write_allow_sessions", "umo"),
    ]:
        assert inst._cfg(key) == [] and leaves[key]["_special"] == special
    inst._set_cfg("write_allow_users", ["member"])
    inst._save_config()
    inst.config = main.AstrBotConfig(str(path), schema=schema)
    assert {key: inst._cfg(key) for key in hidden} == hidden
    assert inst.config["connection_settings"]["cache_ttl_seconds"] == 137
    assert inst._cfg("min_request_interval_ms") == 1500
    assert inst._cfg("write_allow_users") == ["member"]
    assert inst._cfg("write_allow_sessions") == []


def test_admin_commands_reject_member_and_capped_admin(gateway):
    gateway._set_cfg("write_allow_users", ["user"])
    capped = message_event(role="admin")
    capped.set_extra("_api_key_allow_admin_role", False)
    gateway._get_session = AsyncMock(side_effect=AssertionError("不应创建网络会话"))
    for cmd in ("token replacement", "login", "skill_update"):
        assert run_command(gateway, message_event(), cmd) is None
        assert "管理员" in run_command(gateway, capped, cmd)
    assert gateway._cfg("qq_ai_connect_token") == TOKEN
    assert gateway._login_task is None
    gateway._get_session.assert_not_awaited()
    gateway._post_json.assert_not_awaited()


def test_admin_skill_refresh_uses_download_result(gateway, tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    data_dir = tmp_path / "data" / "plugin_data" / constants.PLUGIN_NAME
    cache = data_dir / "skill"
    plugin_dir = tmp_path / "data" / "plugins" / constants.PLUGIN_NAME
    monkeypatch.setattr(main, "__file__", str(plugin_dir / "main.py"))
    relative_dir = pathlib.Path("skills/tencent-channel-community")
    bundled = plugin_dir / relative_dir / "SKILL.md"
    bundled.parent.mkdir(parents=True)
    bundled.write_text("内置技能", encoding="utf-8")
    skill_md = "---\nversion: 1.1.5\n---\n# skill"
    reference = "references/feed-reference.md"
    localized = {"SKILL.md": skill_md + " 本地版", reference: "本地化参考"}
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("tencent-channel-community/SKILL.md", skill_md)
        zf.writestr(f"tencent-channel-community/{reference}", "官方参考")
    session = MagicMock(closed=False)
    session.head.return_value.__aenter__.return_value.headers = {
        "x-cos-meta-tcc-version": "1.1.5"
    }
    response = session.get.return_value.__aenter__.return_value
    response.status = 200
    response.read = AsyncMock(return_value=archive.getvalue())
    gateway._session = session
    provider = SimpleNamespace(
        text_chat=AsyncMock(
            return_value=SimpleNamespace(completion_text=json.dumps(localized))
        )
    )
    gateway.context.get_using_provider_async = AsyncMock(return_value=provider)
    build = MagicMock(wraps=main.skill_localize.build_localize_prompt)
    monkeypatch.setattr(main.skill_localize, "build_localize_prompt", build)
    admin = message_event(role="admin")
    result = run_command(gateway, admin, "skill_update")
    assert "本地化完成：v1.1.5" in result
    assert (data_dir / relative_dir).relative_to(tmp_path).as_posix() in result
    assert main.skill_source.official_files(cache) == {
        "SKILL.md": skill_md,
        reference: "官方参考",
    }
    output_dir = data_dir / relative_dir
    output = output_dir / "SKILL.md"
    installed = output.read_bytes()
    assert installed == localized["SKILL.md"].encode("utf-8")
    assert (output_dir / reference).read_text("utf-8") == localized[reference]
    assert bundled.read_text("utf-8") == "内置技能"
    assert not (bundled.parent / "references").exists()
    assert "skipped" in asyncio.run(gateway._localize_official_skill())
    provider.text_chat.assert_awaited_once()
    (files, version, rows) = build.call_args.args
    assert files["SKILL.md"] == skill_md and version == "1.1.5"
    catalog = [json.loads(row) for row in rows]
    assert catalog == [
        {"name": name, **spec} for name, spec in main.semantic_tools.SPECS.items()
    ]
    assert all(row in provider.text_chat.await_args.kwargs["prompt"] for row in rows)

    invalid = {"SKILL.md": skill_md + "\n请调用 `txcm_unregistered`。"}
    provider.text_chat.return_value = SimpleNamespace(
        completion_text=json.dumps(invalid)
    )
    failed = run_command(gateway, admin, "skill_update")
    assert "本地化失败（localize）" in failed
    assert "txcm_unregistered" in failed
    assert provider.text_chat.await_count == 2
    assert output.read_bytes() == installed

    session.head.return_value.__aenter__.return_value.headers = {}
    assert "本地化失败（download）" in run_command(gateway, admin, "skill_update")
    assert provider.text_chat.await_count == 2
    assert output.read_bytes() == installed
    assert (output_dir / reference).read_text("utf-8") == localized[reference]


def test_skill_update_stops_if_plugin_data_directory_is_unavailable(
    gateway, tmp_path, monkeypatch
):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    plugin_data = tmp_path / "data" / "plugin_data"
    plugin_data.parent.mkdir()
    plugin_data.write_text("占用父目录名", encoding="utf-8")
    gateway._get_session = AsyncMock(side_effect=AssertionError("不应创建网络会话"))

    result = run_command(gateway, message_event(role="admin"), "skill_update")

    assert "本地化失败（storage）" in result and "插件数据目录" in result
    gateway._get_session.assert_not_awaited()


@pytest.mark.parametrize("login", ["token", "device"])
def test_account_change_via_command_invalidates_previous_list_cursor(gateway, login):
    event = message_event(role="admin")
    next_token = "second-test-account"
    request_url = "https://fixture.invalid/device"
    poll_url = "https://fixture.invalid/poll"
    gateway._set_cfg("device_code_request_url", request_url)
    gateway._set_cfg("device_token_poll_url", poll_url)

    async def transport(url, payload, headers):
        if url == request_url:
            device = {"device_code": "offline-code", "interval": 1}
            return {"data": {"code": 0, "data": device}}
        if url == poll_url:
            assert payload["device_code"] == "offline-code"
            return {"data": {"code": 0, "data": {"access_token": next_token}}}
        assert payload["method"] == "tools/call"
        assert payload["params"]["name"] == "get_my_join_guild_info"
        assert payload["params"]["arguments"]["bytesCookie"] == ""
        if headers["Authorization"] == f"Bearer {TOKEN}":
            return guild_list_response("旧账号", "old-position")
        assert headers["Authorization"] == f"Bearer {next_token}"
        return guild_list_response("新账号")

    gateway._post_json.side_effect = transport
    first = run_command(gateway, event, "list")
    assert "旧账号" in first
    continuation = first.split("下一页：/txcm ")[1]

    async def device_login():
        event.send = AsyncMock()
        assert "登录已创建" in await run_command_async(gateway, event, "login")
        await asyncio.wait_for(gateway._login_task, 5)
        assert "登录成功" in event.send.await_args.args[0].get_plain_text()

    if login == "token":
        assert "凭证探测成功" in run_command(gateway, event, f"token {next_token}")
    else:
        asyncio.run(device_login())

    gateway._post_json.reset_mock()
    denied = run_command(gateway, event, continuation)
    assert "游标" in denied and "旧账号" not in denied
    gateway._post_json.assert_not_awaited()
    fresh = run_command(gateway, event, "list")
    assert "新账号" in fresh and "旧账号" not in fresh and "下一页" not in fresh
    gateway._post_json.assert_awaited_once()
