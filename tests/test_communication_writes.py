"""验证通知和消息工具构造的 JSON-RPC 写请求。"""

import asyncio
from importlib import import_module
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1].name
main = import_module(f"{PACKAGE}.main")
writes = import_module(f"{PACKAGE}.app.services.communication_writes")
ADMIN = main.Caller("admin", "test:private:1", True, True)
LISTED = main.Caller("listed", "test:private:1", False, True)
GUILD = "18446744073709551615"
STAMP = "1800000000123"
DM = {
    "action": "send",
    "source_guild_id": GUILD,
    "peer_tiny_id": "12",
    "text": " 正文\n",
}
DEAL = {"action": "deal", "notice_id": "opaque-id/1", "decision": "agree"}
MARK = {
    "action": "mark_read",
    "scope": "guild",
    "guild_id": GUILD,
    "read_timestamp_ms": STAMP,
    "business_type": "member_interaction_notify",
}
SELF = {"action": "notify_self", "text": "任务完成"}


class Wire:
    def __init__(self):
        self.plugin = main.TencentChannelCommunityPlugin(
            main.Context.__new__(main.Context),
            {
                "qq_ai_connect_token": "communication-fixture",
                "enable_write_tools": True,
                "enable_high_risk_tools": True,
                "write_allow_users": [LISTED.sender_id],
                "min_request_interval_ms": 0,
            },
        )
        self.posts = []
        self.plugin._post_json = self.post

    async def post(self, url, request, headers):
        assert request["method"] == "tools/call" and request["jsonrpc"] == "2.0"
        self.posts.append((request["params"]["name"], request["params"]["arguments"]))
        return {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {"structuredContent": {"retCode": 0}},
        }

    def run(self, tool, arguments, caller=ADMIN):
        return asyncio.run(writes.dispatch(self.plugin, caller, tool, arguments))


@pytest.mark.parametrize(
    ("tool", "args", "caller", "upstream", "params"),
    [
        (
            "txcm_message",
            DM,
            LISTED,
            "push_group_normal_dm_msg",
            {"sourceGuildId": GUILD, "peerTinyId": "12", "text": " 正文\n"},
        ),
        ("txcm_message", SELF, ADMIN, "push_qq_msg", {"text": "任务完成"}),
        (
            "txcm_notice",
            DEAL,
            ADMIN,
            "deal_notice",
            {"noticeId": "opaque-id/1", "actionId": "agree"},
        ),
        (
            "txcm_notice",
            {**DEAL, "decision": "refuse"},
            ADMIN,
            "deal_notice",
            {"noticeId": "opaque-id/1", "actionId": "refuse"},
        ),
        (
            "txcm_notice",
            MARK,
            ADMIN,
            "report_user_guild_read_digest",
            {
                "notSendMsg": True,
                "readDataReq": [
                    {
                        "businessType": "BUSINESS_TYPE_MEMBER_INTERACTION_NOTIFY",
                        "readTimestamp": STAMP,
                        "isAllGuild": False,
                        "guildId": GUILD,
                    }
                ],
            },
        ),
        (
            "txcm_notice",
            {
                "action": "mark_read",
                "scope": "global",
                "business_type": "vistor_interaction_notify",
                "read_timestamp_ms": STAMP,
            },
            ADMIN,
            "report_user_guild_read_digest",
            {
                "notSendMsg": True,
                "readDataReq": [
                    {
                        "businessType": "BUSINESS_TYPE_VISTOR_INTERACTION_NOTIFY",
                        "readTimestamp": STAMP,
                        "isAllGuild": True,
                    }
                ],
            },
        ),
    ],
)
def test_communication_requests(tool, args, caller, upstream, params):
    wire = Wire()
    result = wire.run(tool, args, caller)
    assert result == {
        "ok": True,
        "items": [{"retCode": 0}],
        "total": None,
        "next": None,
        "error": None,
        "outcome": "confirmed",
    }
    assert wire.posts == [(upstream, params)]


@pytest.mark.parametrize(
    "tool,args",
    [
        ("txcm_message", {"action": "send", "text": "x", "ref": 1}),
        ("txcm_message", {**DM, "peer_tiny_id": ["1", "2"]}),
        ("txcm_message", {**DM, "source_guild_id": "频道名"}),
        ("txcm_message", {**DM, "source_guild_id": "18446744073709551616"}),
        ("txcm_message", {**DM, "text": "  "}),
        ("txcm_message", {**SELF, "peer_tiny_id": "12"}),
        ("txcm_notice", {**DEAL, "decision": "maybe"}),
        ("txcm_notice", {**DEAL, "notice_id": "#1"}),
        ("txcm_notice", {"action": "deal", "decision": "agree"}),
        ("txcm_notice", {**MARK, "scope": "global"}),
        ("txcm_notice", {k: v for k, v in MARK.items() if k != "guild_id"}),
        ("txcm_notice", {**MARK, "business_type": "unknow"}),
        ("txcm_notice", {**MARK, "read_timestamp_ms": "0"}),
        ("txcm_notice", {**MARK, "read_timestamp_ms": True}),
    ],
)
def test_incomplete_or_ambiguous_targets_make_no_request(tool, args):
    wire = Wire()
    result = wire.run(tool, args)
    assert not result["ok"] and result["error"] and not wire.posts


@pytest.mark.parametrize(
    "tool,args", [("txcm_message", SELF), ("txcm_notice", MARK), ("txcm_notice", DEAL)]
)
def test_private_notice_access_is_admin_only_even_for_raw_calls(tool, args):
    wire = Wire()
    assert not wire.run(tool, args, LISTED)["ok"]
    name = {
        "mark_read": "report_user_guild_read_digest",
        "notify_self": "push_qq_msg",
        "deal": "deal_notice",
    }[args["action"]]
    with pytest.raises(main.TencentChannelError, match="管理员"):
        asyncio.run(wire.plugin.call_mcp_tool(name, {}, caller=LISTED))
    assert not wire.posts


def test_write_switches_block_before_transport():
    wire = Wire()
    wire.plugin._set_cfg("enable_high_risk_tools", False)
    assert not wire.run("txcm_notice", DEAL)["ok"]
    wire.plugin._set_cfg("enable_write_tools", False)
    assert not wire.run("txcm_message", DM, LISTED)["ok"]
    assert not wire.posts
