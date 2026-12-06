"""由适配器的实际参数表生成模型工具目录，并将混合工具分发到对应动作。"""

from __future__ import annotations

import json

from ..utils.tool_result import error
from . import account_reads, communication_writes, feed_reads, feed_writes, guild_writes

_MODULES = (feed_reads, account_reads, feed_writes, guild_writes)
_HANDLERS = {name: module.dispatch for module in _MODULES for name in module.SPECS}
SPECS = {name: spec for module in _MODULES for name, spec in module.SPECS.items()}
_MIXED_ACTIONS = {}

for name, write_spec in communication_writes.SPECS.items():
    read_spec = account_reads.SPECS[name]
    read_props = read_spec["parameters"]["properties"]
    write_props = write_spec["parameters"]["properties"]
    read_actions = read_props["action"]["enum"]
    write_actions = write_props["action"]["enum"]
    if set(read_actions) & set(write_actions) or (
        read_props.keys() & write_props.keys()
    ) != {"action"}:
        raise ValueError(f"工具 {name} 的读写声明冲突。")
    _MIXED_ACTIONS[name] = {
        **dict.fromkeys(read_actions, account_reads.dispatch),
        **dict.fromkeys(write_actions, communication_writes.dispatch),
    }
    SPECS[name] = {
        "description": read_spec["description"] + write_spec["description"],
        "parameters": {
            **read_spec["parameters"],
            "properties": {
                **read_props,
                **write_props,
                "action": {
                    "type": "string",
                    "description": "选择读取或写入动作。",
                    "enum": [*read_actions, *write_actions],
                },
            },
        },
    }


def catalog_rows() -> list[str]:
    return [
        json.dumps({"name": name, **spec}, ensure_ascii=False, separators=(",", ":"))
        for name, spec in SPECS.items()
    ]


async def dispatch(plugin, caller, name: str, arguments: dict) -> dict:
    if name not in SPECS or not isinstance(arguments, dict):
        return error("未知的语义工具或参数不是对象。")
    if name in _MIXED_ACTIONS:
        action = arguments.get("action")
        routes = _MIXED_ACTIONS[name]
        if not isinstance(action, str) or action not in routes:
            return error(f"{name} 需要明确的 action，可选：{', '.join(routes)}。")
        handler = routes[action]
    else:
        handler = _HANDLERS[name]
    return await handler(plugin, caller, name, arguments)
