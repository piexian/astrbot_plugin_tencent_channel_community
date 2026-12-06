"""语义写操作的预授权、账号绑定和单次发送。"""

from __future__ import annotations

import json
import math
import re

from ..core.errors import TencentChannelError, WriteOutcomeUnknown, WriteRejected
from ..core.permissions import Access, Caller, tool_access
from ..utils.mcp_protocol import normalize_tool_name, redact_token
from ..utils.tool_result import error, page


def load_write_json(text: str):
    """写回执不能用重复字段覆盖失败状态，也不能含有不可序列化的数值。"""

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError
        return obj

    def finite(number):
        value = float(number)
        if not math.isfinite(value):
            raise ValueError
        return value

    try:
        return json.loads(
            text, object_pairs_hook=unique, parse_float=finite, parse_constant=finite
        )
    except (TypeError, ValueError, RecursionError):
        raise WriteOutcomeUnknown("写回执的 JSON 损坏或含有歧义") from None


def _code(value) -> int:
    if type(value) is int or (
        isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,19}", value)
    ):
        return int(value)
    raise WriteOutcomeUnknown("回执中的业务状态码无效")


def _confirmed(envelopes: list[dict]) -> bool:
    confirmed = False
    for data in envelopes:
        for key in ("retCode", "code"):
            if key in data:
                number = _code(data[key])
                if number:
                    raise WriteRejected(f"网关拒绝写入（{key}={number}）。")
                confirmed = True
        for key in ("success", "ok", "ack"):
            if key not in data:
                continue
            if data[key] is False:
                raise WriteRejected("网关明确返回写入失败。")
            if data[key] is not True:
                raise WriteOutcomeUnknown("回执中的业务确认标记无效")
            confirmed = True
        if data.get("error"):
            raise WriteRejected("网关返回了业务错误。")
    return confirmed


def _clean(value, token: str):
    if isinstance(value, dict):
        return {
            redact_token(k, token): (
                "***"
                if k.lower().replace("_", "").endswith(("token", "authorization"))
                else _clean(v, token)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_clean(v, token) for v in value]
    return redact_token(value, token) if isinstance(value, str) else value


def write_result(response: dict, token: str, request_id: str) -> dict:
    """检查网关、文本和结构化业务回执，只返回脱敏后的业务数据。"""
    if (
        not isinstance(response, dict)
        or response.get("jsonrpc") != "2.0"
        or "id" not in response
        or response["id"] != request_id
    ):
        raise WriteOutcomeUnknown("JSON-RPC 回执无效或请求编号不符")
    if "error" in response:
        rpc_error = response["error"]
        if (
            "result" in response
            or not isinstance(rpc_error, dict)
            or not isinstance(rpc_error.get("message"), str)
        ):
            raise WriteOutcomeUnknown("JSON-RPC 错误信封损坏")
        code = _code(rpc_error.get("code"))
        if code in (-32700, -32600, -32601, -32602):
            raise WriteRejected(f"网关拒绝请求（JSON-RPC {code}）。")
        raise WriteOutcomeUnknown(f"网关返回 JSON-RPC 错误 {code}")
    raw = response.get("result")
    if not isinstance(raw, dict) or type(raw.get("isError", False)) is not bool:
        raise WriteOutcomeUnknown("没有有效的 MCP 回执")
    meta = raw.get("_meta", {})
    if not isinstance(meta, dict) or not isinstance(
        meta.get("AdditionalFields", {}), dict
    ):
        raise WriteOutcomeUnknown("MCP 回执元数据损坏")
    structured = raw.get("structuredContent")
    if "structuredContent" in raw and not isinstance(structured, dict):
        raise WriteOutcomeUnknown("结构化回执不是对象")
    envelopes = [] if structured is None else [structured]
    message = None
    content = raw.get("content", [])
    if not isinstance(content, list):
        raise WriteOutcomeUnknown("回执内容不是列表")
    for item in content:
        if (
            not isinstance(item, dict)
            or item.get("type") != "text"
            or not isinstance(item.get("text"), str)
        ):
            raise WriteOutcomeUnknown("回执内容格式不明")
        text = item["text"].strip()
        if text.lower().startswith("code("):
            match = re.fullmatch(r"code\([^)]*\):\s*(-?[0-9]+)", text, re.IGNORECASE)
            if not match:
                raise WriteOutcomeUnknown("回执中的业务状态码损坏")
            envelopes.append({"code": match[1]})
            continue
        tagged = text.lower().startswith("message(")
        if tagged:
            match = re.fullmatch(
                r"message\([^)]*\):\s*(.*)", text, re.IGNORECASE | re.DOTALL
            )
            if not match:
                raise WriteOutcomeUnknown("业务消息信封损坏")
            text = match[1]
        message = load_write_json(text) if text.startswith(("{", "[", '"')) else text
        if tagged and isinstance(message, dict):
            envelopes.append(message)
    for outer in (raw, meta, meta.get("AdditionalFields", {})):
        _confirmed([{k: outer[k] for k in ("retCode", "code") if k in outer}])
    confirmed = _confirmed(envelopes)
    if raw.get("isError") or not confirmed:
        raise WriteOutcomeUnknown("网关没有提供明确的业务成功回执")
    return {
        "is_error": False,
        "code": 0,
        "structured": _clean(structured, token),
        "message": _clean(message, token),
    }


class WriteOperation:
    def __init__(self, plugin, caller: Caller, access: Access):
        if not isinstance(caller, Caller) or access not in (
            Access.WRITE,
            Access.HIGH_RISK,
        ):
            raise TencentChannelError("写操作需要可信的调用者和明确的写权限。")
        caller.require(access, plugin._cfg)
        self.plugin = plugin
        self.caller = caller
        self.access = access
        self._token = plugin._token()
        if not self._token:
            raise TencentChannelError("未配置腾讯频道账号。")
        self._sent = False

    def check(self) -> None:
        self.caller.require(self.access, self.plugin._cfg)
        self.plugin._require_current_account(self._token)

    async def send(self, mcp_name: str, arguments: dict, **meta) -> dict:
        meta = _clean(meta, self._token)
        try:
            self.check()
            if self._sent:
                raise TencentChannelError("本次写操作已经发起，不会重复发送。")
            name = normalize_tool_name(mcp_name)
            if not isinstance(arguments, dict) or tool_access(name, arguments) not in (
                Access.WRITE,
                Access.HIGH_RISK,
            ):
                raise TencentChannelError("需要明确的 MCP 写操作和参数对象。")
            self._sent = True
            result = await self.plugin.call_mcp_tool(
                name, arguments, caller=self.caller
            )
            if (
                not isinstance(result, dict)
                or type(result.get("code")) is not int
                or result["code"] != 0
            ):
                raise WriteOutcomeUnknown("没有有效的写入确认")
            ack = result.get("structured")
            if ack is None or ack == {}:
                ack = result.get("message")
            return page(
                [] if ack is None else [ack], **{**meta, "outcome": "confirmed"}
            )
        except WriteOutcomeUnknown as exc:
            return error(
                redact_token(str(exc), self._token), **{**meta, "outcome": "unknown"}
            )
        except TencentChannelError as exc:
            return error(
                redact_token(str(exc), self._token), **{**meta, "outcome": "rejected"}
            )
