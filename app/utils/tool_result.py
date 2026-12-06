"""只读工具的返回格式和绑定查询的续页游标。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
from typing import Any

from ..core.errors import TencentChannelError

_CURSOR_KEY = secrets.token_bytes(32)
_MAX_CURSOR_BYTES = 32_768


def page(
    items: list, *, total: int | None = None, next: str | None = None, **meta
) -> dict:
    return {
        **meta,
        "ok": True,
        "items": items,
        "total": total,
        "next": next,
        "error": None,
    }


def error(message: str, **meta) -> dict:
    return {
        **meta,
        "ok": False,
        "items": [],
        "total": None,
        "next": None,
        "error": str(message),
    }


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _short_write_result(result: dict, max_chars: int) -> str:
    if result["outcome"] == "unknown":
        summary = error("写入结果待核实，请勿重发。", outcome="unknown")
    else:
        summary = page(
            [], outcome="confirmed", note="写入已确认，过长的回执已省略，请勿重发。"
        )
        if len(_json(summary)) > max_chars:
            del summary["note"]
        id_fields = (
            "id",
            "receipt",
            "receiptId",
            "feedId",
            "feed_id",
            "commentId",
            "comment_id",
            "replyId",
            "reply_id",
            "noticeId",
            "notice_id",
            "msgId",
            "msgSeq",
            "message_id",
            "guildId",
            "guild_id",
            "channelId",
            "channel_id",
            "roleId",
            "role_id",
        )
        receipt = next((row for row in result["items"] if isinstance(row, dict)), {})
        ids = {}
        for source in (receipt, receipt.get("data"), result):
            if not isinstance(source, dict):
                continue
            for key in id_fields:
                value = source.get(key)
                if (
                    key in ids
                    or type(value) not in (str, int)
                    or not 0 < len(str(value)) <= 128
                ):
                    continue
                candidate = {**ids, key: value}
                if len(_json({**summary, "items": [candidate]})) <= max_chars:
                    ids = candidate
        summary["items"] = [ids] if ids else []
    if result["outcome"] == "unknown" and len(_json(summary)) > max_chars:
        summary["error"] = "待核实"
    encoded = _json(summary)
    if len(encoded) > max_chars:
        raise ValueError("输出限制不足以容纳写入状态。")
    return encoded


def serialize(result: dict, *, max_chars: int = 16_000) -> str:
    """限制正文而不截断 ID、游标或 JSON；放不下完整条目时明确报错。"""

    if result.get("outcome") in ("confirmed", "unknown"):
        encoded = _json(result)
        return (
            encoded
            if len(encoded) <= max_chars
            else _short_write_result(result, max_chars)
        )

    def shorten(node, limit):
        nonlocal truncated
        if isinstance(node, list):
            return [shorten(item, limit) for item in node]
        if isinstance(node, dict):
            clipped = {}
            for key, value in node.items():
                if (
                    key in {"content", "text", "description", "title"}
                    and isinstance(value, str)
                    and len(value) > limit
                ):
                    clipped[key] = value[:limit] + "…"
                    truncated = True
                else:
                    clipped[key] = shorten(value, limit)
            return clipped
        return node

    for limit in (min(max_chars, 8192), 512, 128, 32):
        truncated = False
        candidate = shorten(result, limit)
        if truncated:
            candidate["text_truncated"] = True
        encoded = _json(candidate)
        if len(encoded) <= max_chars:
            return encoded
    message = result.get("error") or "本页超出输出限制，请减小 limit 后重新查询。"
    encoded = _json(error(str(message)[:256]))
    if len(encoded) > max_chars:
        raise ValueError("输出限制不足以容纳错误结果。")
    return encoded


def account_scope(plugin, caller, scope: dict) -> dict:
    """用本进程的密钥绑定账号、发送人和会话，不把它们写入游标。"""
    sender = getattr(caller, "sender_id", None)
    umo = getattr(caller, "umo", None)
    if not isinstance(sender, str) or not sender or not isinstance(umo, str) or not umo:
        raise TencentChannelError("缺少可信的调用者身份。")
    token = plugin._token()
    if not token:
        raise TencentChannelError("未配置腾讯频道账号，无法分页。")
    identity = _json([token, sender, umo]).encode()
    owner = hmac.digest(_CURSOR_KEY, b"account-scope\0" + identity, hashlib.sha256)
    return {**scope, "_owner": owner.hex()}


def _signature(data: bytes, scope: dict) -> bytes:
    binding = json.dumps(
        scope, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()
    return hmac.digest(_CURSOR_KEY, binding + b"\0" + data, hashlib.sha256)


def make_cursor(value: str | int | None, *, scope: dict) -> str | None:
    if value is None or value == "":
        return None
    if type(value) not in (str, int):
        raise TencentChannelError("上游游标不是字符串或整数。")
    data = str(value).encode()
    if len(data) > _MAX_CURSOR_BYTES:
        raise TencentChannelError("上游游标过长，无法继续分页。")
    return base64.urlsafe_b64encode(_signature(data, scope) + data).decode().rstrip("=")


def read_cursor(token: str | None, *, scope: dict) -> str:
    """首次查询返回空串；过期、篡改或属于其他查询的游标一律拒绝。"""
    if token is None or token == "":
        return ""
    if not isinstance(token, str) or len(token) > 2 * _MAX_CURSOR_BYTES:
        raise TencentChannelError("无效游标。")
    try:
        raw = base64.b64decode(
            token + "=" * (-len(token) % 4), altchars=b"-_", validate=True
        )
        signature, data = raw[:32], raw[32:]
        if not data or base64.urlsafe_b64encode(raw).decode().rstrip("=") != token:
            raise ValueError
        if not hmac.compare_digest(signature, _signature(data, scope)):
            raise ValueError
        return data.decode()
    except (ValueError, binascii.Error) as exc:
        raise TencentChannelError(
            "游标无效、已过期或与本次查询不匹配，请重新从首页查询。"
        ) from exc
