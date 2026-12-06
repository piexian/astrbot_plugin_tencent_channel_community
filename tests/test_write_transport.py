"""在 HTTP 发送边界验证非幂等请求和业务回执，不访问网络。"""

import asyncio
import json
from contextlib import asynccontextmanager
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest

PACKAGE = Path(__file__).resolve().parents[1].name
main = import_module(f"{PACKAGE}.main")
common = import_module(f"{PACKAGE}.app.services.write_common")
mcp = import_module(f"{PACKAGE}.app.services.mcp_client")
ADMIN = main.Caller("admin", "test:private:1", True, True)
TOKEN = "private-offline-token-marker"
NAME = "push_group_normal_dm_msg"
ARGS = {"sourceGuildId": "101", "peerTinyId": "9007199254740993", "text": "测试"}
CODE_ZERO = {"type": "text", "text": "code(0):0"}


class Boundary:
    def __init__(self):
        self.plugin = main.TencentChannelCommunityPlugin(
            main.Context.__new__(main.Context),
            {
                "enable_write_tools": True,
                "qq_ai_connect_token": TOKEN,
                "min_request_interval_ms": 0,
                "mcp_endpoint": "https://offline.invalid/mcp",
            },
        )
        self.sent = []
        self.status = 200
        self.result = {"structuredContent": {"code": 0, "receipt": "id-1"}}
        self.failure = None
        self.plugin._get_session = self.session

    async def session(self):
        return SimpleNamespace(post=self.post)

    @asynccontextmanager
    async def post(self, url, **kwargs):
        request = kwargs["json"]
        assert request["method"] == "tools/call"
        self.sent.append((request["params"], kwargs.get("allow_redirects", True)))
        if self.failure == "disconnect":
            raise aiohttp.ServerDisconnectedError(TOKEN)
        if self.failure == "timeout":
            raise TimeoutError(TOKEN)

        async def text():
            if self.failure == "read":
                raise OSError(TOKEN)
            if self.failure == "invalid_json":
                return "{" + TOKEN
            if self.failure in ("duplicate_status", "nonfinite"):
                invalid = (
                    '{"code":9,"code":0}'
                    if self.failure == "duplicate_status"
                    else '{"code":0,"value":NaN}'
                )
                return (
                    '{"jsonrpc":"2.0","id":'
                    + json.dumps(request["id"])
                    + ',"result":{"structuredContent":'
                    + invalid
                    + "}}"
                )
            return json.dumps(
                {"jsonrpc": "2.0", "id": request["id"], "result": self.result}
            )

        yield SimpleNamespace(status=self.status, text=text)
        if self.failure == "save":
            raise OSError(TOKEN)

    def send(self):
        op = common.WriteOperation(self.plugin, ADMIN, common.Access.WRITE)
        return asyncio.run(op.send(NAME, ARGS))


@pytest.mark.parametrize(
    "fault",
    [
        "timeout",
        "disconnect",
        "read",
        "save",
        "invalid_json",
        "duplicate_status",
        "nonfinite",
        500,
        503,
        408,
        307,
        308,
        401,
        403,
        429,
    ],
)
def test_write_transport_posts_once_and_distinguishes_refusal(fault, caplog):
    b = Boundary()
    if isinstance(fault, int):
        b.status = fault
    else:
        b.failure = fault
    result = b.send()
    assert b.sent == [({"name": NAME, "arguments": ARGS}, False)]
    assert not result["ok"] and not result["items"] and result["next"] is None
    if fault in (401, 403, 429):
        assert "拒绝" in result["error"] and result.get("outcome") != "unknown"
    else:
        assert result["outcome"] == "unknown" and "待核实" in result["error"]
    assert TOKEN not in json.dumps(result) and TOKEN not in caplog.text


@pytest.mark.parametrize("entry", ["raw", "cli", "gateway"])
@pytest.mark.parametrize("fault", ["disconnect", "rate_limit"])
def test_other_write_entrypoints_never_replay(entry, fault, monkeypatch):
    b = Boundary()
    if fault == "disconnect":
        b.failure = "disconnect"
        expected = common.WriteOutcomeUnknown
    else:
        b.result = {
            "isError": True,
            "_meta": {"AdditionalFields": {"retCode": 153, "errMsg": TOKEN}},
        }
        expected = common.WriteRejected

    async def no_retry(seconds):
        pytest.fail(f"写请求尝试等待 {seconds} 秒后重发")

    monkeypatch.setattr(asyncio, "sleep", no_retry)
    if entry == "raw":
        call = b.plugin.tool_call_tool(ADMIN, NAME, arguments_json=json.dumps(ARGS))
    elif entry == "cli":
        call = b.plugin.tool_call_cli_command(
            ADMIN, "manage.push-group-dm-msg", arguments_json=json.dumps(ARGS)
        )
    else:
        call = b.plugin.call_mcp_tool(NAME, ARGS, caller=ADMIN)
    with pytest.raises(expected) as caught:
        asyncio.run(call)
    assert TOKEN not in str(caught.value) and TOKEN not in repr(caught.value.data)
    assert b.sent == [({"name": NAME, "arguments": ARGS}, False)]


def envelope(result):
    return {"jsonrpc": "2.0", "id": "req", "result": result}


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"result": {"content": [CODE_ZERO]}},
        {"id": "req", "result": {"content": [CODE_ZERO]}},
        {"jsonrpc": "2.0", "result": {"content": [CODE_ZERO]}},
        {**envelope({"content": [CODE_ZERO]}), "id": "other"},
        {**envelope({"content": [CODE_ZERO]}), "jsonrpc": "1.0"},
        envelope({}),
        envelope({"content": []}),
        envelope({"isError": False, "structuredContent": {}}),
        envelope({"structuredContent": {"data": {"ok": True}}}),
        envelope({"structuredContent": {"message": {"result": {"ack": True}}}}),
        envelope({"_meta": None, "content": [CODE_ZERO]}),
        envelope({"_meta": [], "content": [CODE_ZERO]}),
        envelope({"_meta": {"AdditionalFields": []}, "content": [CODE_ZERO]}),
        envelope({"content": {}, "structuredContent": {"ok": True}}),
        envelope({"content": [CODE_ZERO, None]}),
        envelope(
            {
                "content": [
                    CODE_ZERO,
                    {"type": "text", "text": "message(返回信息):{oops"},
                ]
            }
        ),
        envelope({"structuredContent": {"code": False}}),
        envelope({"structuredContent": {"ack": "yes"}}),
        envelope({"isError": True, "structuredContent": {"ok": True}}),
        {"jsonrpc": "2.0", "id": "req", "error": {"code": -32603, "message": TOKEN}},
    ],
)
def test_unconfirmed_or_corrupt_response_is_unknown(response):
    with pytest.raises(common.WriteOutcomeUnknown, match="待核实") as caught:
        common.write_result(response, TOKEN, "req")
    assert TOKEN not in str(caught.value)


@pytest.mark.parametrize(
    "raw",
    [
        {"content": [CODE_ZERO], "structuredContent": {"retCode": 153}},
        {
            "_meta": {"AdditionalFields": {"retCode": 151}},
            "structuredContent": {"ack": True},
        },
        {
            "structuredContent": {"ok": True},
            "content": [{"type": "text", "text": 'message(返回信息):{"code":7}'}],
        },
        {"structuredContent": {"code": 0, "success": False}},
        {"retCode": 7, "structuredContent": {"ack": True}},
        {"structuredContent": {"ack": True, "error": "denied"}},
        {"content": [CODE_ZERO, {"type": "text", "text": "code(错误):20047"}]},
    ],
)
def test_explicit_business_error_beats_positive_ack(raw):
    with pytest.raises(common.WriteRejected):
        common.write_result(envelope(raw), TOKEN, "req")


@pytest.mark.parametrize(
    "raw",
    [
        {"content": [CODE_ZERO]},
        {"structuredContent": {"ack": True}},
        {
            "structuredContent": {
                "retCode": "0",
                "id": "123",
                "data": {"token": TOKEN, "url": f"test.invalid/?token={TOKEN}"},
            }
        },
        {
            "content": [
                {"type": "text", "text": 'message(返回信息):{"success":true,"id":"3"}'}
            ]
        },
    ],
)
def test_confirmed_write_ack_is_sanitized(raw):
    b = Boundary()
    b.result = raw
    result = b.send()
    assert result["ok"] and result["error"] is None and len(b.sent) == 1
    if "structuredContent" in raw:
        assert result["items"]
    assert TOKEN not in json.dumps(result)


def test_operation_rechecks_account_and_write_permission_before_post():
    b = Boundary()
    op = common.WriteOperation(b.plugin, ADMIN, common.Access.WRITE)
    b.plugin._set_cfg("qq_ai_connect_token", "other-offline-account")
    assert not asyncio.run(op.send(NAME, ARGS))["ok"] and not b.sent

    async def revoke():
        b.plugin._set_cfg("enable_write_tools", False)
        return SimpleNamespace(post=b.post)

    b.plugin._get_session = revoke
    assert not b.send()["ok"] and not b.sent


def test_cannot_resend_uncertain_operation():
    b = Boundary()
    b.failure = "disconnect"
    op = common.WriteOperation(b.plugin, ADMIN, common.Access.WRITE)
    assert asyncio.run(op.send(NAME, ARGS))["outcome"] == "unknown"
    b.failure = None
    assert not asyncio.run(op.send(NAME, ARGS))["ok"] and len(b.sent) == 1


@pytest.mark.parametrize("uncertain", [True, False])
def test_large_receipt_keeps_write_outcome_through_serializer(uncertain):
    b = Boundary()
    b.status = 503 if uncertain else 200
    b.result = {
        "structuredContent": {
            "retCode": 0,
            "data": {"feedId": "id-72", "blob": "长" * 40_000},
        }
    }
    op = common.WriteOperation(b.plugin, ADMIN, common.Access.WRITE)
    result = asyncio.run(op.send(NAME, ARGS, extra="长" * 20_000))
    serialize = import_module(f"{PACKAGE}.app.utils.tool_result").serialize
    encoded = serialize(result, max_chars=250)
    actual = json.loads(encoded)
    assert len(encoded) <= 250 and "limit" not in encoded and len(b.sent) == 1
    if uncertain:
        assert (
            actual["ok"] is False
            and actual["outcome"] == "unknown"
            and "待核实" in actual["error"]
        )
    else:
        assert actual["ok"] is True and actual["outcome"] == "confirmed"
        assert actual["items"] == [{"feedId": "id-72"}] and "勿重发" in actual["note"]


def test_transient_read_keeps_retries_and_normal_redirect_policy(monkeypatch):
    b = Boundary()
    monkeypatch.setattr(mcp, "MCP_RETRY_BACKOFF_SECONDS", 0)
    original = b.post

    @asynccontextmanager
    async def post(url, **kwargs):
        b.status = 503 if not b.sent else 200
        async with original(url, **kwargs) as response:
            yield response

    b.post = post
    result = asyncio.run(b.plugin.call_mcp_tool("get_user_info", {}, caller=ADMIN))
    assert result["structured"]["code"] == 0
    assert len(b.sent) == 2 and all(redirects for _, redirects in b.sent)
