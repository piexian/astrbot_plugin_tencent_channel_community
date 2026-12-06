"""频道管理工具的动作、入参和加入条件。"""

from __future__ import annotations

from dataclasses import dataclass

from ..core.errors import TencentChannelError


@dataclass(frozen=True)
class Action:
    tool: str
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()


ACTIONS = {
    "txcm_guild_edit": {
        "update": Action("update_guild_info", optional=("new_name", "new_profile")),
        "number": Action("modify_guild_number", ("new_number",)),
        "join_setting": Action(
            "update_join_guild_setting", ("join_type",), ("questions", "quiz")
        ),
    },
    "txcm_channel_edit": {
        "create": Action("create_channel", ("new_name",)),
        "rename": Action("modify_channel", ("channel", "new_name")),
        "delete": Action("delete_channel", ("channel",)),
    },
    "txcm_membership": {
        "join": Action("join_guild", optional=("comment", "answers")),
        "leave": Action("leave_guild"),
    },
    "txcm_moderate": {
        "kick": Action("kick_guild_member", ("tiny_ids",), ("blacklist", "revoke")),
        "mute": Action("modify_member_shut_up", ("tiny_id", "duration_seconds")),
        "unmute": Action("modify_member_shut_up", ("tiny_id",)),
    },
    "txcm_role": {
        "create": Action("create_guild_role_group", ("new_name",)),
        "update": Action("modify_guild_role_group", ("role_id", "new_name")),
        "add": Action("change_role_member", ("changes",)),
        "remove": Action("change_role_member", ("changes",)),
    },
}

DIRECT = "JOIN_GUILD_TYPE_DIRECT"
AUDIT = "JOIN_GUILD_TYPE_ADMIN_AUDIT"
DISABLED = "JOIN_GUILD_TYPE_DISABLE"
QUESTION = "JOIN_GUILD_TYPE_QUESTION"
QUESTION_AUDIT = "JOIN_GUILD_TYPE_QUESTION_WITH_ADMIN_AUDIT"
MULTI = "JOIN_GUILD_TYPE_MULTI_QUESTION"
QUIZ = "JOIN_GUILD_TYPE_QUIZ"
JOIN_TYPES = {
    1: DIRECT,
    2: AUDIT,
    3: DISABLED,
    4: QUESTION,
    5: QUESTION_AUDIT,
    6: MULTI,
    7: QUIZ,
}
REVOKE = {
    "3d": "MSG_REVOKE_TYPE_THREE_DAYS",
    "7d": "MSG_REVOKE_TYPE_SEVEN_DAYS",
    "15d": "MSG_REVOKE_TYPE_FIFTEEN_DAYS",
    "30d": "MSG_REVOKE_TYPE_THIRTY_DAYS",
    "all": "MSG_REVOKE_TYPE_ALL_TIME",
}


def _text(description: str, *choices: str) -> dict:
    field = {"type": "string", "description": description}
    if choices:
        field["enum"] = list(choices)
    return field


def _list(description: str, items: dict, minimum: int = 1) -> dict:
    return {
        "type": "array",
        "description": description,
        "items": items,
        "minItems": minimum,
    }


def _object(properties: dict, *required: str) -> dict:
    return {"type": "object", "properties": properties, "required": list(required)}


def _positive(description: str) -> dict:
    return {"type": "integer", "description": description, "minimum": 1}


_GUILD = _text("已加入频道的真实 ID、展示号或完整名称；join 只接受真实 ID。")
_TINY_ID = _text("目标成员的十进制 Tiny ID 字符串。")
_TINY_IDS = _list("目标成员的 Tiny ID 列表，单人也用列表。", _TINY_ID)
_ROLE = _text("身份组的十进制 ID 字符串；管理员身份组为 2。")
_QA = {"question": _text("题目原文。"), "answer": _text("答案原文。")}
_QUIZ_QUESTION = _object(
    {
        "question": _QA["question"],
        "choices": _list("不同的选项原文。", _text("选项。"), 2),
        "correct_answer": _text("正确选项的原文。"),
    },
    "question",
    "choices",
    "correct_answer",
)
_QUIZ = _object(
    {
        "questions": _list("测验题目列表。", _QUIZ_QUESTION),
        "min_answers": _positive("至少要回答几题。"),
        "min_correct": _positive("至少要答对几题。"),
    },
    "questions",
    "min_answers",
    "min_correct",
)
_FIELDS = {
    "new_name": _text("要设置的新名称。"),
    "new_profile": _text("要设置的频道简介。"),
    "new_number": _text("新展示号，10 至 14 位英文字母或数字；不是频道 ID。"),
    "join_type": _text(
        "新的加入方式。", DIRECT, AUDIT, DISABLED, QUESTION_AUDIT, MULTI, QUIZ
    ),
    "questions": _list(
        "问答审核填写题目；多题验证还须为每道题提供答案。", _object(_QA, "question")
    ),
    "quiz": {**_QUIZ, "description": "测验的题目、选项和通过条件。"},
    "channel": _text("目标版块的真实 ID 或完整名称；重名时指定 ID。"),
    "comment": _text("申请附言或单题答案，必须由用户提供。"),
    "answers": _list(
        "用户针对当前多题验证或测验提供的逐题答案。", _object(_QA, "question", "answer")
    ),
    "tiny_id": _TINY_ID,
    "tiny_ids": _TINY_IDS,
    "duration_seconds": _positive("从现在算起的禁言时长，单位为秒。"),
    "blacklist": {
        "type": "boolean",
        "description": "踢出时是否同时拉黑；省略时不拉黑。",
    },
    "revoke": _text("仅踢单人时可撤回其消息；省略时不撤回。", *REVOKE),
    "role_id": _ROLE,
    "changes": _list(
        "每组指定一个身份组及其成员，全批执行相同的 add 或 remove 动作。",
        _object({"role_id": _ROLE, "tiny_ids": _TINY_IDS}, "role_id", "tiny_ids"),
    ),
}


def _spec(name: str, description: str) -> dict:
    actions = ACTIONS[name]
    fields = {"action": _text("要执行的操作。", *actions), "guild": _GUILD}
    for action in actions.values():
        for key in (*action.required, *action.optional):
            fields[key] = _FIELDS[key]
    return {
        "description": description,
        "parameters": _object(fields, "action", "guild"),
    }


SPECS = {
    "txcm_guild_edit": _spec(
        "txcm_guild_edit",
        "update 至少填写 new_name 或 new_profile；number 填写 new_number；join_setting 填写 join_type，问答另填 questions，测验另填 quiz。建频道和换头像仅保留管理员原始入口。",
    ),
    "txcm_channel_edit": _spec(
        "txcm_channel_edit",
        "create 用 new_name 创建论坛版块；rename 需要 channel 和 new_name；delete 需要 channel，仅限管理员。",
    ),
    "txcm_membership": _spec(
        "txcm_membership",
        "join 用真实频道 ID 申请加入，按当前设置向用户收集附言或答案；leave 退出已加入的频道，仅限管理员。",
    ),
    "txcm_moderate": _spec(
        "txcm_moderate",
        "管理员用 tiny_ids 踢人；用 tiny_id 禁言或解禁，禁言必须指定 duration_seconds。",
    ),
    "txcm_role": _spec(
        "txcm_role",
        "create 用 new_name 创建身份组；update 用 role_id 和 new_name 改名；add/remove 用 changes 指定各组及成员。移除成员和授撤管理员均为高风险。",
    ),
}


def _check(value, spec: dict, path: str) -> None:
    kind = spec["type"]
    if kind == "object":
        if not isinstance(value, dict):
            raise TencentChannelError(f"{path} 必须是对象。")
        if missing := set(spec["required"]) - value.keys():
            raise TencentChannelError(
                f"{path} 缺少参数：{', '.join(sorted(missing))}。"
            )
        if extra := value.keys() - spec["properties"]:
            raise TencentChannelError(
                f"{path} 不接受参数：{', '.join(sorted(map(str, extra)))}。"
            )
        for key, item in value.items():
            _check(item, spec["properties"][key], f"{path}.{key}")
    elif kind == "array":
        if not isinstance(value, list) or len(value) < spec["minItems"]:
            raise TencentChannelError(f"{path} 需要至少 {spec['minItems']} 项。")
        for i, item in enumerate(value):
            _check(item, spec["items"], f"{path}[{i}]")
    elif kind == "string":
        if not isinstance(value, str) or not value.strip():
            raise TencentChannelError(f"{path} 需要非空字符串。")
        if "enum" in spec and value not in spec["enum"]:
            raise TencentChannelError(f"{path} 不在可选范围内。")
    elif kind == "integer":
        if type(value) is not int or value < spec["minimum"]:
            raise TencentChannelError(f"{path} 必须是正整数。")
    elif kind == "boolean" and type(value) is not bool:
        raise TencentChannelError(f"{path} 必须是布尔值。")


def select_action(name: str, arguments: dict) -> Action:
    if (
        not isinstance(name, str)
        or name not in ACTIONS
        or not isinstance(arguments, dict)
    ):
        raise TencentChannelError("未知工具或参数不是对象。")
    action = arguments.get("action")
    if not isinstance(action, str) or action not in ACTIONS[name]:
        raise TencentChannelError(
            f"{name} 仅支持 {', '.join(ACTIONS[name])}。{SPECS[name]['description']}"
        )
    route = ACTIONS[name][action]
    properties = SPECS[name]["parameters"]["properties"]
    keys = ("action", "guild", *route.required)
    _check(
        arguments,
        _object({k: properties[k] for k in (*keys, *route.optional)}, *keys),
        action,
    )
    return route


def distinct(values: list, field: str) -> None:
    if len(set(values)) != len(values):
        raise TencentChannelError(f"{field} 含有重复项。")


def new_join_setting(args: dict) -> dict:
    mode = args["join_type"]
    if ("questions" in args) != (mode in (QUESTION_AUDIT, MULTI)):
        raise TencentChannelError(
            "问答审核和多题验证必须提供 questions，其他类型不能携带 questions。"
        )
    if ("quiz" in args) != (mode == QUIZ):
        raise TencentChannelError("测验必须提供 quiz，其他类型不能携带 quiz。")
    setting = {"joinType": mode}
    if "questions" in args:
        items = args["questions"]
        distinct([q["question"] for q in items], "questions")
        if any(("answer" in q) != (mode == MULTI) for q in items):
            raise TencentChannelError(
                "多题验证每题都需要标准答案；问答审核只接收题目。"
            )
        setting["question"] = {"items": items}
    if "quiz" in args:
        quiz = args["quiz"]
        if not quiz["min_correct"] <= quiz["min_answers"] <= len(quiz["questions"]):
            raise TencentChannelError(
                "至少答对的题数不能超过至少作答的题数，两者均不能超过总题数。"
            )
        distinct([q["question"] for q in quiz["questions"]], "quiz.questions")
        items = []
        for q in quiz["questions"]:
            distinct(q["choices"], "choices")
            if q["correct_answer"] not in q["choices"]:
                raise TencentChannelError("正确答案必须是题目列出的选项。")
            items.append(
                {
                    "question": q["question"],
                    "answers": q["choices"],
                    "correctAnswer": q["correct_answer"],
                }
            )
        setting["quiz"] = {
            "items": items,
            "minAnswerNum": quiz["min_answers"],
            "minCorrectAnswerNum": quiz["min_correct"],
        }
    return setting
