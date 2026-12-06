"""校验帖子路由和评论、回复的归属。"""

from __future__ import annotations

from ..core.errors import TencentChannelError
from .account_pages import uint


def object_value(value, label):
    if not isinstance(value, dict):
        raise TencentChannelError(f"上游 {label} 不是对象。")
    return value


def unique_value(values, label, *, required=True, numeric=False):
    found = set()
    for value in values:
        if value is None or value == "":
            continue
        if numeric:
            value = uint(value, label)
        elif not isinstance(value, str) or not value.strip():
            raise TencentChannelError(f"上游 {label} 不是有效字符串。")
        found.add(value)
    if len(found) > 1 or (required and not found):
        raise TencentChannelError(f"上游缺少唯一的 {label}。")
    return next(iter(found), None)


def feed_sign(raw: dict, *, required: bool) -> dict[str, str]:
    info = object_value(raw.get("channelInfo", {}), "channelInfo")
    share = object_value(raw.get("share", {}), "share")
    sources = [
        raw,
        object_value(raw.get("channelSign", {}), "channelSign"),
        object_value(info.get("sign", {}), "sign"),
    ]
    for key in ("channelShareInfo", "feedShareInfo"):
        part = object_value(share.get(key, {}), key)
        sources.append(object_value(part.get("channelSign", {}), "channelSign"))
    sign = {}
    for field, aliases in (
        ("guildId", ("guildId", "uint64GuildId", "guild_id")),
        ("channelId", ("channelId", "channel_id")),
    ):
        value = unique_value(
            (s.get(k) for s in sources for k in aliases),
            field,
            numeric=True,
            required=required,
        )
        if value:
            sign[field] = value
    return sign


def check_discussion_parent(
    row: dict, feed: str, sign: dict[str, str], comment: str | None = None
) -> None:
    if ("feedId" in row and row["feedId"] != feed) or (
        comment is not None and "commentId" in row and row["commentId"] != comment
    ):
        raise TencentChannelError("评论或回复的上游归属与指定目标不一致。")
    if any(value != sign[key] for key, value in feed_sign(row, required=False).items()):
        raise TencentChannelError("评论或回复的频道、版块与原帖不一致。")
