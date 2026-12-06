from typing import Any

from astrbot.api import logger
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from pydantic.dataclasses import dataclass

from ..app.core.errors import WriteOutcomeUnknown, WriteRejected
from ..app.core.permissions import Caller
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
            result = await semantic_tools.dispatch(
                self.plugin, caller, self.name, kwargs
            )
            return serialize(result)
        except WriteOutcomeUnknown as exc:
            return serialize(error(str(exc), outcome="unknown"))
        except WriteRejected as exc:
            return serialize(error(str(exc), outcome="rejected"))
        except Exception as exc:
            logger.warning(f"[txcm] tool {self.name} failed: {exc}")
            return serialize(error(str(exc)))
