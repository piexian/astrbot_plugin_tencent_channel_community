import asyncio
import base64
import json
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import aiohttp
import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.star import Context, Star
from astrbot.core.star.filter.command import GreedyStr

from .app.core.constants import (
    CONFIG_DEFAULTS,
    CONFIG_PATHS,
    DEFAULT_GUILD_LIST_ARGUMENTS,
    DEFAULT_MCP_ENDPOINT,
    PLUGIN_NAME,
)
from .app.core.errors import TencentChannelError, WriteOutcomeUnknown
from .app.core.permissions import Access, Caller, tool_access
from .app.models.cli_reference import CLI_COMMANDS, ENDPOINT_GUIDE
from .app.models.skill_guide import skill_guide_text
from .app.services import semantic_tools, skill_localize, skill_source
from .app.services.device_login import DeviceLoginMixin
from .app.services.mcp_client import McpClientMixin
from .app.utils import mcp_protocol, tool_result
from .tools import TencentChannelFunctionTool


def _json_dumps(
    data: dict,
    limit: int = 4000,
    *,
    introspect: dict | None = None,
    confirmed: dict | None = None,
) -> str:
    text = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)
    if len(text) <= limit:
        return text
    if confirmed is not None:
        receipt = confirmed.get("structured") or confirmed.get("message")
        data = tool_result.page(
            [] if receipt is None else [receipt],
            outcome="confirmed",
            note="写入已确认，请勿重发。",
        )
    elif introspect is not None:
        data = tool_result.error(
            "结果过长，请用 txcm_introspect 分页查询，并将返回的 next 作为 cursor 续读。",
            next_call={"name": "txcm_introspect", "arguments": introspect},
        )
    return tool_result.serialize(data, max_chars=limit)


def _dump_mcp_result(
    name: str, arguments: dict, result: dict, mapping: dict | None = None
) -> str:
    access = tool_access(mcp_protocol.normalize_tool_name(name), arguments)
    return _json_dumps(
        {"mapping": mapping, "result": result} if mapping is not None else result,
        confirmed=result if access in (Access.WRITE, Access.HIGH_RISK) else None,
    )


# 插件元数据以 metadata.yaml 为准（优先级高于已废弃的 @register 装饰器），
# 这里不再重复声明名称/描述/版本，避免两处漂移。
class TencentChannelCommunityPlugin(McpClientMixin, DeviceLoginMixin, Star):
    def __init__(self, context: Context, config: AstrBotConfig | dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self._session: aiohttp.ClientSession | None = None
        self._server_info: dict[str, Any] | None = None
        self._tool_cache: list[dict[str, Any]] | None = None
        self._schema_snapshots: dict[str, tuple[float, str]] = {}
        self._login_task: asyncio.Task | None = None
        self._throttle_lock = asyncio.Lock()
        self._last_call_at = 0.0

    async def initialize(self) -> None:
        self.context.add_llm_tools(
            *(
                TencentChannelFunctionTool(name=name, **spec, plugin=self)
                for name, spec in semantic_tools.SPECS.items()
            ),
        )
        logger.info(f"[{PLUGIN_NAME}] Tencent Channel LLM tools registered")

    async def terminate(self) -> None:
        if self._login_task and not self._login_task.done():
            self._login_task.cancel()
        if self._session:
            await self._session.close()
            self._session = None

    def _cfg(self, key: str, default: Any = None) -> Any:
        path = CONFIG_PATHS.get(key)
        fallback = CONFIG_DEFAULTS.get(key, default)
        if path:
            section = self.config.get(path[0], {})
            if isinstance(section, dict) and path[1] in section:
                return section[path[1]]
        return self.config.get(key, fallback)

    def _set_cfg(self, key: str, value: Any) -> None:
        path = CONFIG_PATHS.get(key)
        if path:
            section = self.config.get(path[0])
            if not isinstance(section, dict):
                section = {}
                self.config[path[0]] = section
            section[path[1]] = value
            return
        self.config[key] = value

    def _save_config(self) -> None:
        save_config = getattr(self.config, "save_config", None)
        if callable(save_config):
            save_config()

    def _format_guilds(self, result: dict) -> str:
        if not result["ok"]:
            return f"获取频道列表失败：{result['error']}"
        guilds = result["items"]
        lines = [
            f"已加入频道（本页 {len(guilds)} 个）："
            if guilds
            else "本页没有已加入的频道。"
        ]
        for guild in guilds:
            details = [f"ID {guild['guild_id']}"]
            if guild["guild_number"]:
                details.append(f"频道号 {guild['guild_number']}")
            if guild["member_count"] is not None:
                details.append(f"{guild['member_count']} 人")
            lines.append(f"{guild['name'] or '未命名频道'}（{'，'.join(details)}）")
        if result["next"]:
            lines.append(f"下一页：/txcm list {result['next']}")
        return "\n".join(lines)

    async def _status_payload(self) -> dict[str, Any]:
        await self._initialize_mcp()
        tools = await self._list_mcp_tools()
        payload: dict[str, Any] = {
            "endpoint": (
                DEFAULT_MCP_ENDPOINT
                if self._cfg("mcp_endpoint") == DEFAULT_MCP_ENDPOINT
                else "自定义 MCP 端点"
            ),
            "token_configured": bool(self._token()),
            "tool_count": len(tools),
            "cli_command_count": len(CLI_COMMANDS),
            "write_tools_enabled": self._cfg("enable_write_tools") is True,
            "high_risk_tools_enabled": self._cfg("enable_high_risk_tools") is True,
        }
        payload["skill_update"] = await self._check_skill_update()
        payload["skill_update"].pop("error", None)
        return payload

    def _resolve_cli_command_key(self, command: str) -> str:
        """把用户输入的 CLI 命令归一化为 domain.action。

        Args:
            command: CLI 命令名，支持 feed.publish-feed、feed publish-feed 或单独 action。

        Returns:
            CLI_COMMANDS 中的标准 key。

        Raises:
            TencentChannelError: 命令不存在或单独 action 匹配到多个域。
        """
        raw = str(command or "").strip().lower()
        if raw.startswith("tencent-channel-cli "):
            raw = raw[len("tencent-channel-cli ") :].strip()
        raw = raw.replace("/", ".")
        parts = [part for part in raw.split() if part]
        if len(parts) >= 2 and parts[0] in {"feed", "manage"}:
            raw = f"{parts[0]}.{parts[1]}"
        raw = raw.replace(" ", ".")

        if "." in raw:
            domain, action = raw.split(".", 1)
            key = f"{domain}.{action.replace('_', '-')}"
            if key in CLI_COMMANDS:
                return key
        else:
            action = raw.replace("_", "-")
            matches = [key for key in CLI_COMMANDS if key.endswith(f".{action}")]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise TencentChannelError(
                    f"命令 {command} 同时匹配多个域，请写成 feed.{action} 或 manage.{action}。"
                )

        raise TencentChannelError(f"未找到 CLI 命令映射: {command}")

    def _cli_mapping_payload(self, command: str) -> dict[str, Any]:
        key = self._resolve_cli_command_key(command)
        item = dict(CLI_COMMANDS[key])
        item["command"] = key
        item["supported_by_plugin"] = bool(item.get("tool"))
        if item.get("tool"):
            item["call_note"] = (
                f"用 /txcm schema {item['tool']} 查看参数，再用 /txcm ccall {key} <JSON> 调用。"
            )
        else:
            item["call_note"] = (
                "这是 CLI 本地流程或快捷命令，插件提供组合工具但不模拟 CLI 交互状态机。"
            )
        return item

    def _endpoint_payload(self, topic: str = "") -> dict[str, Any]:
        topic = str(topic or "").strip().lower()
        if topic:
            key = topic.replace("-", "_")
            if key not in ENDPOINT_GUIDE:
                raise TencentChannelError(f"未找到接口参考: {topic}")
            return {key: ENDPOINT_GUIDE[key]}
        return ENDPOINT_GUIDE

    def _skill_cache_dir(self) -> Path | None:
        """官方 Skill 缓存目录；定位失败时返回 None，仅保留内置踩坑附录。"""
        try:
            from astrbot.api.star import StarTools

            return Path(StarTools.get_data_dir(PLUGIN_NAME)) / "skill"
        except Exception:
            pass
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

            return Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME / "skill"
        except Exception:
            return None

    async def _ensure_skill_source(self, *, force: bool = False) -> dict[str, Any]:
        cache_dir = self._skill_cache_dir()
        if cache_dir is None:
            return {"error": "无法定位插件数据目录，官方 Skill 缓存不可用"}
        session = await self._get_session()
        proxy = str(self._cfg("proxy", "") or "").strip() or None
        refresh = await skill_source.refresh_skill_cache(
            cache_dir, session, proxy, force=force
        )
        logger.debug(f"[txcm] 官方 Skill 缓存刷新结果：{refresh}")
        return refresh

    async def _localize_official_skill(self, *, force: bool = False) -> dict[str, Any]:
        """下载官方 Skill 并调用模型本地化；任何失败保留现有技能。"""
        refresh = await self._ensure_skill_source(force=force)
        if refresh.get("error"):
            return {**refresh, "stage": "download"}
        official_version = str(
            refresh.get("latest_version") or refresh.get("cached_version") or ""
        )
        if not official_version:
            return {"error": "无法确定官方 Skill 版本", "stage": "download"}
        plugin_dir = Path(__file__).resolve().parent
        current = skill_localize.localized_skill_version(plugin_dir)
        if not force and current == official_version:
            return {
                "skipped": "本地化技能已是该版本",
                "localized_version": current,
                "official_version": official_version,
            }
        cache_dir = self._skill_cache_dir()
        files = skill_source.official_files(cache_dir) if cache_dir else {}
        if not files.get("SKILL.md"):
            return {"error": "官方缓存缺少 SKILL.md", "stage": "download"}
        provider_id = str(self._cfg("skill_localize_provider", "") or "").strip()
        if provider_id:
            provider = self.context.get_provider_by_id(provider_id)
        else:
            provider = await self.context.get_using_provider_async()
        if provider is None:
            return {
                "error": "未配置可用的 LLM 供应商",
                "stage": "localize",
                "official_version": official_version,
            }
        prompt = skill_localize.build_localize_prompt(
            files, official_version, semantic_tools.catalog_rows()
        )
        logger.debug(
            f"[txcm] Skill 本地化：provider={'自定义' if provider_id else '主 LLM'} "
            f"official=v{official_version} prompt_chars={len(prompt)} "
            f"official_files={sorted(files)}"
        )
        response = await provider.text_chat(
            prompt=prompt,
            system_prompt=skill_localize.SYSTEM_PROMPT,
        )
        completion_text = str(response.completion_text or "")
        try:
            payload = skill_localize.parse_localized_payload(completion_text)
        except ValueError as exc:
            return {
                "error": str(exc),
                "stage": "localize",
                "official_version": official_version,
            }
        skill_localize.write_localized_skill(plugin_dir, payload)
        logger.debug(f"[txcm] Skill 本地化写盘完成：{sorted(payload)}")
        return {
            "localized_version": official_version,
            "official_version": official_version,
            "files": sorted(payload),
        }

    def _help_text(self) -> str:
        return (
            "腾讯频道社区管理工具指令：\n"
            "/txcm status - 查看网关状态和 Token 是否已配置\n"
            "/txcm token <token> - 管理员写入 QQ AI Connect Token\n"
            "/txcm login - 管理员发起设备码登录\n"
            "/txcm tools [关键词] - 列出 MCP 工具\n"
            "/txcm cli [关键词] - 列出 CLI 命令与 MCP 映射\n"
            "/txcm map <domain.action> - 查看 CLI 命令映射\n"
            "/txcm endpoints [topic] - 查看接口参考\n"
            "/txcm schema <工具名> - 查看工具 schema\n"
            "/txcm list [cursor] - 分页查看已加入频道，按回复中的命令继续\n"
            "/txcm call <工具名> <JSON> - 调用原始 MCP 工具\n"
            "/txcm ccall <domain.action> <JSON> - 按 CLI 命令名调用 MCP 工具\n"
            "/txcm guide [topic] - 查看插件使用指引\n"
            "/txcm skill_update - 管理员刷新并本地化官方 Skill"
        )

    @filter.command_group("txcm")
    def txcm(self):
        """腾讯频道社区管理工具指令组。"""

    @txcm.command("help")
    async def txcm_help(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """显示腾讯频道插件帮助。"""
        yield event.plain_result(self._help_text())

    @txcm.command("status")
    async def txcm_status(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """检查腾讯频道 MCP 状态。"""
        try:
            payload = await self._status_payload()
        except TencentChannelError as exc:
            yield event.plain_result(f"腾讯频道状态检查失败：{exc}")
            return

        lines = [
            "腾讯频道 MCP 状态",
            f"端点：{payload['endpoint']}",
            f"Token：{'已配置' if payload['token_configured'] else '未配置'}",
            f"工具数：{payload['tool_count']}",
            f"CLI 映射：{payload['cli_command_count']} 条",
            f"写操作：{'开启' if payload['write_tools_enabled'] else '关闭'}",
            f"高风险操作：{'开启' if payload['high_risk_tools_enabled'] else '关闭'}",
        ]
        skill = payload.get("skill_update")
        if isinstance(skill, dict):
            current = skill.get("current_version", "?")
            latest = skill.get("latest_version")
            if latest:
                tag = "（有新版）" if skill.get("update_available") else "（最新）"
                lines.append(f"Skill 版本：当前 {current}，官方 {latest} {tag}")
            else:
                hint = skill.get("error_hint") or skill.get("error") or "未知原因"
                lines.append(f"Skill 版本：当前 {current}，官方版本检测失败（{hint}）")
        yield event.plain_result("\n".join(lines))

    @txcm.custom_filter(filter.PermissionTypeFilter, filter.PermissionType.ADMIN)
    @txcm.command("token")
    async def txcm_token(
        self,
        event: AstrMessageEvent,
        token: GreedyStr,
    ) -> AsyncGenerator[MessageEventResult, None]:
        """写入 QQ AI Connect Token。"""
        caller = Caller.from_event(event)
        if not caller.is_admin or not caller.interactive:
            yield event.plain_result("只有交互会话中的 AstrBot 管理员可以更改 Token。")
            return
        value = str(token or "").strip()
        if value.lower().startswith("bearer "):
            value = value[7:].strip()
        if not value:
            yield event.plain_result("用法：/txcm token <QQ_AI_CONNECT_TOKEN>")
            return

        self._set_cfg("qq_ai_connect_token", value)
        self._save_config()
        try:
            await self.call_mcp_tool(
                "get_my_join_guild_info", DEFAULT_GUILD_LIST_ARGUMENTS, caller=caller
            )
            yield event.plain_result("Token 已写入配置，凭证探测成功。")
        except TencentChannelError as exc:
            yield event.plain_result(f"Token 已写入配置，但凭证探测失败：{exc}")

    @txcm.custom_filter(filter.PermissionTypeFilter, filter.PermissionType.ADMIN)
    @txcm.command("login")
    async def txcm_login(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        """发起设备码登录并后台自动轮询。"""
        caller = Caller.from_event(event)
        if not caller.is_admin or not caller.interactive:
            yield event.plain_result("只有交互会话中的 AstrBot 管理员可以发起登录。")
            return
        if self._login_task and not self._login_task.done():
            yield event.plain_result("已有腾讯频道登录轮询任务正在运行。")
            return

        try:
            data = await self._request_device_code()
        except TencentChannelError as exc:
            yield event.plain_result(str(exc))
            return

        device_code = str(data.get("device_code") or data.get("deviceCode") or "")
        if not device_code:
            yield event.plain_result("设备码申请成功，但响应中没有 device_code。")
            return
        device_id = str(data.get("device_id") or data.get("deviceId") or "")
        if not device_id:
            yield event.plain_result("设备码申请成功，但响应中没有 device_id。")
            return

        interval = int(
            data.get("interval") or self._cfg("login_poll_interval_seconds", 3)
        )
        expires_in = int(
            data.get("expires_in_s")
            or data.get("expires_in")
            or self._cfg("login_timeout_seconds", 420)
        )
        link = str(data.get("verification_uri") or data.get("verificationUri") or "")
        qr_code = str(data.get("qr_code") or data.get("qrcode") or "")

        lines = ["腾讯频道登录已创建，后台会自动轮询授权结果。"]
        if link:
            lines.append(f"授权链接：<{link}>")
        lines.append(f"有效期：{expires_in} 秒")

        if qr_code:
            try:
                base64.b64decode(qr_code, validate=False)
                yield event.chain_result([Comp.Image.fromBase64(qr_code)])
            except Exception:  # 兜底降级为文本提示，不中断登录输出
                logger.warning(f"[{PLUGIN_NAME}] login qr_code is not valid base64")
        yield event.plain_result("\n".join(lines))

        self._login_task = asyncio.create_task(
            self._login_poll_loop(event, device_code, device_id, interval, expires_in)
        )

    @txcm.command("tools")
    async def txcm_tools(
        self,
        event: AstrMessageEvent,
        query: GreedyStr = "",
    ) -> AsyncGenerator[MessageEventResult, None]:
        """列出腾讯频道 MCP 工具。"""
        try:
            tools = await self._list_mcp_tools()
        except TencentChannelError as exc:
            yield event.plain_result(f"获取工具列表失败：{exc}")
            return

        keyword = str(query or "").strip().lower()
        lines = []
        for tool in tools:
            name = str(tool.get("name") or "")
            desc = str(tool.get("description") or "")
            if keyword and keyword not in name.lower() and keyword not in desc.lower():
                continue
            lines.append(f"- {name}: {desc[:80]}")
            if len(lines) >= 60:
                lines.append(
                    "可加关键词过滤，或用 txcm_introspect 的 tools 动作分页查看完整目录。"
                )
                break
        yield event.plain_result("\n".join(lines) if lines else "未找到匹配工具。")

    @txcm.command("cli")
    async def txcm_cli(
        self,
        event: AstrMessageEvent,
        query: GreedyStr = "",
    ) -> AsyncGenerator[MessageEventResult, None]:
        """列出 CLI 命令与 MCP 映射。"""
        keyword = str(query or "").strip().lower()
        lines = []
        for command, item in CLI_COMMANDS.items():
            text = " ".join(
                [
                    command,
                    str(item.get("tool") or ""),
                    str(item.get("group") or ""),
                    str(item.get("risk") or ""),
                    str(item.get("description") or ""),
                    str(item.get("note") or ""),
                ]
            ).lower()
            if keyword and keyword not in text:
                continue
            tool = item.get("tool") or "本地流程"
            lines.append(
                f"- {command} -> {tool} [{item.get('group')}/{item.get('risk')}] "
                f"{item.get('description')}"
            )
            if item.get("note"):
                lines.append(f"  {item['note']}")
            if len(lines) >= 90:
                lines.append(
                    "可加关键词过滤，或用 txcm_introspect 的 cli 动作分页查看完整目录。"
                )
                break
        yield event.plain_result("\n".join(lines) if lines else "未找到匹配命令。")

    @txcm.command("map")
    async def txcm_map(
        self,
        event: AstrMessageEvent,
        command: GreedyStr = "",
    ) -> AsyncGenerator[MessageEventResult, None]:
        """查看单条 CLI 命令映射。"""
        if not str(command or "").strip():
            yield event.plain_result("用法：/txcm map feed.publish-feed")
            return
        try:
            payload = self._cli_mapping_payload(str(command))
        except TencentChannelError as exc:
            yield event.plain_result(str(exc))
            return
        yield event.plain_result(_json_dumps(payload))

    @txcm.command("endpoints")
    async def txcm_endpoints(
        self,
        event: AstrMessageEvent,
        topic: GreedyStr = "",
    ) -> AsyncGenerator[MessageEventResult, None]:
        """查看接口参考。"""
        try:
            payload = self._endpoint_payload(str(topic or ""))
        except TencentChannelError as exc:
            yield event.plain_result(str(exc))
            return
        yield event.plain_result(
            _json_dumps(
                payload, introspect={"kind": "endpoints", "topic": str(topic or "")}
            )
        )

    @txcm.command("schema")
    async def txcm_schema(
        self,
        event: AstrMessageEvent,
        tool_name: str,
    ) -> AsyncGenerator[MessageEventResult, None]:
        """查看腾讯频道 MCP 工具 schema。"""
        normalized = mcp_protocol.normalize_tool_name(tool_name)
        try:
            tools = await self._list_mcp_tools()
        except TencentChannelError as exc:
            yield event.plain_result(str(exc))
            return
        for tool in tools:
            name = mcp_protocol.normalize_tool_name(str(tool.get("name") or ""))
            if name == normalized:
                text = _json_dumps(
                    tool, introspect={"kind": "schema", "tool_name": name}
                )
                yield event.plain_result(text)
                return
        yield event.plain_result(f"未找到 MCP 工具: {tool_name}")

    @txcm.command("list")
    async def txcm_list(
        self, event: AstrMessageEvent, cursor: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        """分页列出当前账号已加入的频道。"""
        result = await semantic_tools.dispatch(
            self,
            Caller.from_event(event),
            "txcm_guild",
            {"action": "list", "cursor": cursor},
        )
        yield event.plain_result(self._format_guilds(result))

    @txcm.command("call")
    async def txcm_call(
        self,
        event: AstrMessageEvent,
        tool_name: str,
        raw_json: GreedyStr,
    ) -> AsyncGenerator[MessageEventResult, None]:
        """调用腾讯频道 MCP 原始工具。"""
        arguments = mcp_protocol.parse_json_text(str(raw_json or "{}"), fallback=None)
        if not isinstance(arguments, dict):
            yield event.plain_result(
                '参数必须是 JSON object，例如：/txcm call get_guild_info {"guildId":"..."}'
            )
            return

        try:
            result = await self.call_mcp_tool(
                tool_name, arguments, caller=Caller.from_event(event)
            )
        except WriteOutcomeUnknown as exc:
            yield event.plain_result(str(exc))
            return
        except TencentChannelError as exc:
            yield event.plain_result(f"调用失败：{exc}")
            return
        yield event.plain_result(_dump_mcp_result(tool_name, arguments, result))

    @txcm.command("ccall")
    async def txcm_ccall(
        self,
        event: AstrMessageEvent,
        command: str,
        raw_json: GreedyStr,
    ) -> AsyncGenerator[MessageEventResult, None]:
        """按 CLI 命令名定位 MCP 工具并调用。"""
        arguments = mcp_protocol.parse_json_text(str(raw_json or "{}"), fallback=None)
        if not isinstance(arguments, dict):
            yield event.plain_result(
                '参数必须是 JSON object，例如：/txcm ccall feed.get-feed-detail {"feedId":"..."}'
            )
            return

        try:
            mapping = self._cli_mapping_payload(command)
            tool_name = mapping.get("tool")
            if not tool_name:
                raise TencentChannelError(mapping["call_note"])
            result = await self.call_mcp_tool(
                tool_name, arguments, caller=Caller.from_event(event)
            )
        except WriteOutcomeUnknown as exc:
            yield event.plain_result(str(exc))
            return
        except TencentChannelError as exc:
            yield event.plain_result(f"调用失败：{exc}")
            return
        yield event.plain_result(
            _dump_mcp_result(tool_name, arguments, result, mapping)
        )

    @txcm.command("guide")
    async def txcm_guide(
        self,
        event: AstrMessageEvent,
        topic: GreedyStr = "",
    ) -> AsyncGenerator[MessageEventResult, None]:
        """查看踩坑附录使用规则。"""
        yield event.plain_result(skill_guide_text(str(topic or "")))

    @txcm.custom_filter(filter.PermissionTypeFilter, filter.PermissionType.ADMIN)
    @txcm.command("skill_update")
    async def txcm_skill_update(
        self,
        event: AstrMessageEvent,
    ) -> AsyncGenerator[MessageEventResult, None]:
        """拉取官方 Skill 并调用模型本地化为插件内置技能。"""
        caller = Caller.from_event(event)
        if not caller.is_admin or not caller.interactive:
            yield event.plain_result("只有交互会话中的 AstrBot 管理员可以刷新 Skill。")
            return
        result = await self._localize_official_skill(force=True)
        if result.get("error"):
            yield event.plain_result(
                f"Skill 本地化失败（{result.get('stage') or 'unknown'}）：{result['error']}"
                "；现有技能保持不变。"
            )
            return
        if result.get("skipped"):
            yield event.plain_result(
                f"官方 Skill {result.get('official_version')} 未变化，本地化技能仍为"
                f" {result.get('localized_version')}。"
            )
            return
        yield event.plain_result(
            f"Skill 本地化完成：v{result.get('localized_version')}"
            f"（{', '.join(result.get('files', []))}）"
        )
