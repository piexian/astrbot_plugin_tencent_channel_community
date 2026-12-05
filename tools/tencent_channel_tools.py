import json
from typing import Any

from astrbot.api import logger
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from pydantic.dataclasses import dataclass

from ..app.core.permissions import Access, Caller


@dataclass(config={"arbitrary_types_allowed": True})
class TencentChannelFunctionTool(FunctionTool):
    plugin: Any = None

    async def call(self, context, **kwargs) -> ToolExecResult:
        logger.debug(f"[txcm] LLM 工具调用：{self.name} args_keys={sorted(kwargs)}")
        if self.plugin is None:
            return json.dumps(
                {
                    "ok": False,
                    "error": "腾讯频道插件未完成初始化。",
                    "hint": "请重载插件后重试。",
                },
                ensure_ascii=False,
            )

        try:
            caller = Caller.from_tool_context(context)
            if self.name in ("txcm_call_tool", "txcm_call_cli_command"):
                caller.require(Access.ADMIN_ONLY, self.plugin._cfg)
            if self.name == "txcm_status":
                return await self.plugin.tool_status()
            if self.name == "txcm_list_tools":
                return await self.plugin.tool_list_tools(**kwargs)
            if self.name == "txcm_get_tool_schema":
                return await self.plugin.tool_get_tool_schema(**kwargs)
            if self.name == "txcm_list_guilds":
                return await self.plugin.tool_list_guilds(caller)
            if self.name == "txcm_guild_channels":
                return await self.plugin.tool_guild_channels(caller, **kwargs)
            if self.name == "txcm_search_feeds":
                return await self.plugin.tool_search_feeds(caller, **kwargs)
            if self.name == "txcm_latest_feeds":
                return await self.plugin.tool_latest_feeds(caller, **kwargs)
            if self.name == "txcm_read_feed":
                return await self.plugin.tool_read_feed(caller, **kwargs)
            if self.name == "txcm_do_comment":
                return await self.plugin.tool_do_comment(caller, **kwargs)
            if self.name == "txcm_ask_channel":
                return await self.plugin.tool_ask_channel(caller, **kwargs)
            if self.name == "txcm_call_tool":
                return await self.plugin.tool_call_tool(caller, **kwargs)
            if self.name == "txcm_list_cli_commands":
                return await self.plugin.tool_list_cli_commands(**kwargs)
            if self.name == "txcm_get_cli_mapping":
                return await self.plugin.tool_get_cli_mapping(**kwargs)
            if self.name == "txcm_call_cli_command":
                return await self.plugin.tool_call_cli_command(caller, **kwargs)
            if self.name == "txcm_endpoint_guide":
                return await self.plugin.tool_endpoint_guide(**kwargs)
            return json.dumps(
                {
                    "ok": False,
                    "error": f"未知腾讯频道工具: {self.name}",
                    "hint": "请调用 txcm_list_tools 或 txcm_list_cli_commands 查看可用工具。",
                },
                ensure_ascii=False,
            )
        except Exception as exc:  # 兜底返回错误 JSON，不向调用方抛出
            logger.warning(f"[txcm] tool {self.name} failed: {exc}")
            return json.dumps(
                {
                    "ok": False,
                    "error": str(exc),
                    "hint": (
                        "检查 Token、工具名和 arguments_json。写操作需在插件配置中启用 "
                        "enable_write_tools，高风险操作还需启用 enable_high_risk_tools。"
                    ),
                },
                ensure_ascii=False,
            )
