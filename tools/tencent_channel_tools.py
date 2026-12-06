from typing import Any

from astrbot.api import logger
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from pydantic.dataclasses import dataclass

from ..app.core.errors import WriteOutcomeUnknown, WriteRejected
from ..app.core.permissions import Access, Caller
from ..app.services import semantic_tools
from ..app.utils.tool_result import error, serialize


@dataclass(config={"arbitrary_types_allowed": True})
class TencentChannelFunctionTool(FunctionTool):
    plugin: Any = None

    async def call(self, context, **kwargs) -> ToolExecResult:
        logger.debug(f"[txcm] LLM 工具调用：{self.name} args_keys={sorted(kwargs)}")
        if self.plugin is None:
            return serialize(
                error("腾讯频道插件未完成初始化。", hint="请重载插件后重试。")
            )

        try:
            caller = Caller.from_tool_context(context)
            if self.name in semantic_tools.SPECS:
                result = await semantic_tools.dispatch(
                    self.plugin, caller, self.name, kwargs
                )
                return serialize(result)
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
            return serialize(error(f"未知腾讯频道工具: {self.name}"))
        except WriteOutcomeUnknown as exc:
            return serialize(error(str(exc), outcome="unknown"))
        except WriteRejected as exc:
            return serialize(error(str(exc), outcome="rejected"))
        except Exception as exc:
            logger.warning(f"[txcm] tool {self.name} failed: {exc}")
            return serialize(error(str(exc)))
