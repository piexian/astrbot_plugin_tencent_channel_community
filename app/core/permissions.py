"""按本次宿主输入和实际 MCP 动作判断访问权限。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any

from astrbot.api.event import AstrMessageEvent

from .constants import (
    ACCOUNT_READ_TOOLS,
    HIGH_RISK_TOOLS,
    PRIVATE_READ_TOOLS,
    WRITE_TOOLS,
)
from .errors import TencentChannelError

try:
    from astrbot.core.agent.runtime import AgentPermissions
except ModuleNotFoundError as exc:
    if exc.name != "astrbot.core.agent.runtime":
        raise
    AgentPermissions = None  # AstrBot 4.16 从事件取得角色。


class Access(Enum):
    ACCOUNT_READ = auto()
    ADMIN_ONLY = auto()
    WRITE = auto()
    HIGH_RISK = auto()


@dataclass(frozen=True)
class Caller:
    sender_id: str = ""
    umo: str = ""
    is_admin: bool = False
    interactive: bool = False

    @classmethod
    def from_event(
        cls, event: AstrMessageEvent | None, permissions: object = None
    ) -> Caller:
        if not isinstance(event, AstrMessageEvent):
            return cls()
        sender_id = event.get_sender_id()
        umo = event.unified_msg_origin
        if not isinstance(sender_id, str) or not sender_id.strip() or not umo:
            return cls()
        if permissions is None and AgentPermissions is not None:
            permissions = AgentPermissions.from_event(event)
        if permissions is None:
            admin = event.is_admin()
        elif AgentPermissions is not None and isinstance(permissions, AgentPermissions):
            admin = permissions.is_admin
        else:
            return cls()
        return cls(
            sender_id,
            umo,
            admin is True and event.get_extra("_api_key_allow_admin_role") is not False,
            getattr(event, "event_kind", "message") == "message"
            and event.get_platform_name() != "cron"
            and event.get_extra("cron_job") is None
            and event.get_extra("background_task_result") is None,
        )

    @classmethod
    def from_tool_context(cls, context: Any) -> Caller:
        owner = getattr(context, "context", None)
        return cls.from_event(
            getattr(owner, "event", None), getattr(owner, "permissions", None)
        )

    def require(self, access: Access, cfg: Callable[[str], Any]) -> None:
        if not self.sender_id or not self.umo:
            raise TencentChannelError("缺少可信的调用者身份。")
        if not self.is_admin:
            if access in (Access.ADMIN_ONLY, Access.HIGH_RISK):
                raise TencentChannelError("此操作仅限 AstrBot 管理员。")
            users, sessions = cfg("write_allow_users"), cfg("write_allow_sessions")
            # 定时事件可能把会话 ID 当成发送人，只接受明确授权的会话。
            listed_user = (
                self.interactive and isinstance(users, list) and self.sender_id in users
            )
            listed_session = isinstance(sessions, list) and self.umo in sessions
            if not (listed_user or listed_session):
                raise TencentChannelError(
                    "此操作仅限管理员或插件白名单中的用户、会话。"
                )
        if access in (Access.WRITE, Access.HIGH_RISK):
            if not self.interactive:
                raise TencentChannelError("定时或后台唤醒不能执行写操作。")
            if cfg("enable_write_tools") is not True:
                raise TencentChannelError("请先在插件配置中启用写操作工具。")
            if access is Access.HIGH_RISK and cfg("enable_high_risk_tools") is not True:
                raise TencentChannelError("请先在插件配置中启用高风险工具。")


def _is_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isdecimal()
        and not value.startswith("0")
    )


def _role_change_access(arguments: dict[str, Any]) -> Access:
    details = arguments.get("changeDetails")
    if (
        arguments.keys() - {"guildId", "changeDetails"}
        or not isinstance(details, list)
        or not details
    ):
        raise TencentChannelError("change_role_member 需要明确的 changeDetails 列表。")
    access = Access.WRITE
    for detail in details:
        if not isinstance(detail, dict) or detail.keys() - {
            "roleId",
            "addTinyids",
            "removeTinyids",
        }:
            raise TencentChannelError("changeDetails 含有无法识别的身份组变更。")
        role = detail.get("roleId")
        add, remove = detail.get("addTinyids", []), detail.get("removeTinyids", [])
        if not _is_id(role) or not (add or remove):
            raise TencentChannelError("每项身份组变更都需要有效的 roleId 和目标成员。")
        for members in (add, remove):
            if not isinstance(members, list) or not all(
                _is_id(member) for member in members
            ):
                raise TencentChannelError("身份组成员必须是 tinyid 字符串列表。")
        if role == "2" or remove:
            access = Access.HIGH_RISK
    return access


def tool_access(name: str, arguments: dict[str, Any]) -> Access:
    if name in ACCOUNT_READ_TOOLS:
        return Access.ACCOUNT_READ
    if name in PRIVATE_READ_TOOLS:
        return Access.ADMIN_ONLY
    if name in HIGH_RISK_TOOLS:
        return Access.HIGH_RISK
    if name == "change_role_member":
        return _role_change_access(arguments)
    if name in ("do_comment", "do_reply"):
        if name == "do_comment":
            key = "commentType"
            fields = {"feed", "comment", "jsonComment", key}
        else:
            key = "replyType"
            fields = {"feed", "comment", "reply", "jsonReply", "extInfo", key}
        action = arguments.get(key)
        if (
            arguments.keys() - fields
            or type(action) is not int
            or action not in (0, 1, 2)
        ):
            raise TencentChannelError(f"{name} 需要无歧义的 {key} 整数值 0、1 或 2。")
        return Access.WRITE if action == 1 else Access.HIGH_RISK
    if name in WRITE_TOOLS:
        return Access.WRITE
    raise TencentChannelError(f"未知 MCP 工具 {name}，没有对应的权限规则。")
