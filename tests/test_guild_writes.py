"""通过真实插件的离线 tools/call 检查频道管理请求与拒绝路径。"""

from __future__ import annotations

import asyncio
import json
from importlib import import_module
from pathlib import Path

import pytest
from astrbot.api.star import Context

PACKAGE = Path(__file__).resolve().parents[1].name
Plugin = import_module(f"{PACKAGE}.main").TencentChannelCommunityPlugin
writes = import_module(f"{PACKAGE}.app.services.guild_writes")
Caller = writes.Caller
validate_schema = import_module(f"{PACKAGE}.tools.schema").validate_tool_schema

ADMIN = Caller("owner", "qq:GroupMessage:10", True, True)
LISTED = Caller("editor", "qq:GroupMessage:10", False, True)
GUEST = Caller("other", "qq:GroupMessage:10", False, True)
GUILD, CHANNEL, MEMBERSHIP, MODERATE, ROLE = (
    "txcm_guild_edit",
    "txcm_channel_edit",
    "txcm_membership",
    "txcm_moderate",
    "txcm_role",
)
ROSTER = "get_my_join_guild_info"
CHANNELS = "get_guild_channel_list"
SETTINGS = "get_join_guild_setting"
JOINED = {
    "uint64GuildId": "101",
    "msgGuildInfo": {
        "bytesGuildName": "5rWL6K+V",
        "bytesGuildNumber": "cGQxMjM0NTY3OA==",
    },
}
ROLE_BATCH = [
    {"role_id": "77", "tiny_ids": ["401", "402"]},
    {"role_id": "2", "tiny_ids": ["403"]},
]
QUIZ = {
    "questions": [
        {"question": "选一项", "choices": ["甲", "乙"], "correct_answer": "乙"}
    ],
    "min_answers": 1,
    "min_correct": 1,
}
WIRE_QUIZ = {
    "items": [{"question": "选一项", "answers": ["甲", "乙"], "correctAnswer": "乙"}],
    "minAnswerNum": 1,
    "minCorrectAnswerNum": 1,
}


class OfflineGateway:
    def __init__(self):
        self.plugin = Plugin(
            Context.__new__(Context),
            {
                "mcp_endpoint": "https://offline.invalid/mcp",
                "qq_ai_connect_token": "offline-guild-fixture",
                "min_request_interval_ms": 0,
                "enable_write_tools": True,
                "enable_high_risk_tools": True,
                "write_allow_users": [LISTED.sender_id],
            },
        )
        self.plugin._post_json = self.post
        self.calls = []
        self.responses = {
            ROSTER: {"msgRspSortGuilds": [JOINED]},
            CHANNELS: {
                "guildInfoList": [
                    {
                        "guildId": "101",
                        "channelList": [{"channelId": "202", "channelName": "广场"}],
                    }
                ]
            },
            SETTINGS: {"setting": {"joinType": 1}},
        }

    async def post(self, url, payload, headers=None):
        assert url.startswith("https://offline.invalid/")
        assert payload["jsonrpc"] == "2.0"
        assert payload["method"] == "tools/call"
        params = payload["params"]
        name, args = params["name"], params["arguments"]
        self.calls.append((name, args))
        response = self.responses.get(name, {"retCode": 0})
        if callable(response):
            response = response(args)
        message = "message(返回信息):" + json.dumps(response, ensure_ascii=False)
        return {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {
                "content": [
                    {"type": "text", "text": "code(0):0"},
                    {"type": "text", "text": message},
                ],
            },
        }

    @property
    def writes(self):
        return [
            (name, args)
            for name, args in self.calls
            if name not in (ROSTER, CHANNELS, SETTINGS)
        ]

    def run(self, tool, *, caller=LISTED, guild="name:测试", **args):
        result = asyncio.run(
            writes.dispatch(self.plugin, caller, tool, {"guild": guild, **args})
        )
        assert {"ok", "items", "next", "total", "error"} <= result.keys()
        assert "offline-guild-fixture" not in json.dumps(result)
        return result


@pytest.fixture
def gw():
    return OfflineGateway()


def test_model_schemas_expose_semantic_targets_and_structured_choices():
    assert set(writes.SPECS) == {GUILD, CHANNEL, MEMBERSHIP, MODERATE, ROLE}
    for spec in writes.SPECS.values():
        assert set(spec) == {"description", "parameters"}
        schema = spec["parameters"]
        validate_schema(schema)
        assert set(schema["required"]) == {"action", "guild"}
        text = json.dumps(schema)
        for raw in (
            "arguments_json",
            "changeDetails",
            "msgChannel",
            "uint64GuildId",
            "joinGuildAnswers",
        ):
            assert raw not in text
    fields = writes.SPECS[GUILD]["parameters"]["properties"]
    assert set(fields["quiz"]["required"]) == {
        "questions",
        "min_answers",
        "min_correct",
    }
    assert len(fields["join_type"]["enum"]) == 6


@pytest.mark.parametrize(
    ("options", "flags", "info"),
    [
        ({"new_name": "新频道"}, {"uint32GuildName": 1}, {"name": "新频道"}),
        ({"new_profile": "新简介"}, {"uint32Profile": 1}, {"profile": "新简介"}),
        (
            {"new_name": "新名", "new_profile": "新简介"},
            {"uint32Profile": 1, "uint32GuildName": 1},
            {"name": "新名", "profile": "新简介"},
        ),
    ],
)
def test_guild_edit_only_sets_requested_fields(gw, options, flags, info):
    assert gw.run(GUILD, guild="number:pd12345678", action="update", **options)["ok"]
    assert gw.writes == [
        (
            "update_guild_info",
            {
                "uint64GuildId": "101",
                "filter": {"filter": flags},
                "updateInfo": {"guildInfo": info},
            },
        )
    ]


def test_new_guild_number_is_not_the_guild_id(gw):
    assert gw.run(GUILD, action="number", new_number="TestNum2026")["ok"]
    assert gw.writes == [
        ("modify_guild_number", {"guildId": "101", "guildNum": "TestNum2026"})
    ]


@pytest.mark.parametrize(
    ("join_type", "options", "expected"),
    [
        ("DIRECT", {}, {}),
        ("ADMIN_AUDIT", {}, {}),
        ("DISABLE", {}, {}),
        (
            "QUESTION_WITH_ADMIN_AUDIT",
            {"questions": [{"question": "来意？"}]},
            {"question": {"items": [{"question": "来意？"}]}},
        ),
        (
            "MULTI_QUESTION",
            {"questions": [{"question": "一加一？", "answer": "二"}]},
            {"question": {"items": [{"question": "一加一？", "answer": "二"}]}},
        ),
        ("QUIZ", {"quiz": QUIZ}, {"quiz": WIRE_QUIZ}),
    ],
)
def test_updates_each_supported_join_rule(gw, join_type, options, expected):
    mode = "JOIN_GUILD_TYPE_" + join_type
    assert gw.run(GUILD, action="join_setting", join_type=mode, **options)["ok"]
    wire = {"guildId": "101", "setting": {"joinType": mode, **expected}}
    assert gw.writes == [("update_join_guild_setting", wire)]


@pytest.mark.parametrize(
    ("action", "options", "tool", "expected"),
    [
        (
            "create",
            {"new_name": "测试"},
            "create_channel",
            {"msgChannel": [{"bytesName": "5rWL6K+V", "uint32ChannelType": 7}]},
        ),
        (
            "rename",
            {"channel": "广场", "new_name": "测试"},
            "modify_channel",
            {
                "msgChannel": {"bytesName": "5rWL6K+V", "uint64ChannelId": "202"},
                "msgChannelFilter": {"uint32IsNeedName": 1},
            },
        ),
        (
            "delete",
            {"channel": "id:202"},
            "delete_channel",
            {"uint64ChannelId": ["202"]},
        ),
    ],
)
def test_channel_edit_uses_resolved_target(gw, action, options, tool, expected):
    caller = ADMIN if action == "delete" else LISTED
    assert gw.run(CHANNEL, caller=caller, action=action, **options)["ok"]
    assert gw.writes == [(tool, {"uint64GuildId": "101", **expected})]
    assert all(
        args == {"guildIds": ["101"]} for name, args in gw.calls if name == CHANNELS
    )


def test_ambiguous_guild_or_channel_and_taken_name_never_write(gw):
    gw.responses[ROSTER]["msgRspSortGuilds"].append({**JOINED, "uint64GuildId": "303"})
    assert not gw.run(GUILD, action="update", new_name="新名")["ok"]
    listing = gw.responses[CHANNELS]["guildInfoList"][0]["channelList"]
    listing.append({"channelId": "203", "channelName": "广场"})
    for options in (
        {"action": "delete", "channel": "广场"},
        {"action": "rename", "channel": "广场", "new_name": "新版块"},
        {"action": "create", "new_name": "广场"},
        {"action": "rename", "channel": "id:202", "new_name": "广场"},
        {"action": "delete", "channel": "id:204"},
    ):
        assert not gw.run(CHANNEL, guild="id:101", caller=ADMIN, **options)["ok"]
    assert not gw.writes
    assert gw.run(
        CHANNEL, guild="id:101", caller=ADMIN, action="delete", channel="id:203"
    )["ok"]
    assert gw.writes == [
        ("delete_channel", {"uint64GuildId": "101", "uint64ChannelId": ["203"]})
    ]


def test_join_unjoined_id_does_not_list_joined_and_leave_requires_joined(gw):
    assert gw.run(MEMBERSHIP, action="join", guild="id:901")["ok"]
    assert gw.calls == [
        (SETTINGS, {"guildId": "901"}),
        ("join_guild", {"uint64GuildId": "901"}),
    ]
    gw.calls.clear()
    for invalid in ("测试", "number:901", "pd12345678", "0", "０１", str(2**64)):
        assert not gw.run(MEMBERSHIP, action="join", guild=invalid)["ok"]
    assert not gw.calls
    assert not gw.run(MEMBERSHIP, action="leave", guild="id:901", caller=ADMIN)["ok"]
    assert not gw.writes
    assert gw.run(MEMBERSHIP, action="leave", caller=ADMIN)["ok"]
    assert gw.writes == [("leave_guild", {"guildId": "101"})]


@pytest.mark.parametrize("mode", [2, "4", "JOIN_GUILD_TYPE_QUESTION_WITH_ADMIN_AUDIT"])
def test_join_collects_comment_before_submission(gw, mode):
    setting = {"joinGuildType": mode}
    prompts = [] if mode == 2 else [{"question": "从哪里来？"}]
    if prompts:
        setting["question"] = {"items": [{**prompts[0], "answer": "不可代答"}]}
    gw.responses[SETTINGS] = setting
    first = gw.run(MEMBERSHIP, action="join", guild="901")
    assert not first["ok"] and first["need_verification"]
    assert first["questions"] == prompts
    assert not gw.writes and "不可代答" not in str(first)
    assert gw.run(MEMBERSHIP, action="join", guild="901", comment="用户的原话")["ok"]
    assert gw.writes == [
        ("join_guild", {"uint64GuildId": "901", "joinGuildComment": "用户的原话"})
    ]


def test_multi_question_rechecks_current_questions_and_never_submits_an_answer_key(gw):
    form = {
        "items": [{"question": q, "answer": "标准答案"} for q in ("第一题", "第二题")]
    }
    gw.responses[SETTINGS] = {"setting": {"joinType": 6, "question": form}}
    options = {"guild": "901", "action": "join"}
    first = gw.run(MEMBERSHIP, **options)
    assert not first["ok"]
    assert first["questions"] == [{"question": "第一题"}, {"question": "第二题"}]
    assert "标准答案" not in str(first)
    one = {"question": "第一题", "answer": "答一"}
    two = {"question": "第二题", "answer": "答二"}
    for answers in ([one], [one, one], [one, {**two, "question": "旧题"}]):
        assert not gw.run(MEMBERSHIP, **options, answers=answers)["ok"]
    assert not gw.writes
    assert gw.run(MEMBERSHIP, **options, answers=[two, one])["ok"]
    assert gw.writes == [
        ("join_guild", {"uint64GuildId": "901", "joinGuildAnswers": [one, two]})
    ]
    form["items"][1]["question"] = "新题"
    stale = gw.run(MEMBERSHIP, **options, answers=[one, two])
    assert not stale["ok"] and stale["need_verification"] and len(gw.writes) == 1


def test_quiz_accepts_user_choice_and_threshold_without_grading_for_them(gw):
    quiz = {
        **WIRE_QUIZ,
        "items": [
            *WIRE_QUIZ["items"],
            {"question": "第二题", "answers": ["一", "二"], "correctAnswer": "一"},
        ],
    }
    gw.responses[SETTINGS] = {
        "setting": {"joinType": "JOIN_GUILD_TYPE_QUIZ", "quiz": quiz}
    }
    options = {"guild": "901", "action": "join"}
    prompt = gw.run(MEMBERSHIP, **options)
    assert prompt["questions"] == [
        {"question": "选一项", "choices": ["甲", "乙"]},
        {"question": "第二题", "choices": ["一", "二"]},
    ]
    assert prompt["min_answers"] == 1 and "correctAnswer" not in str(prompt)
    invalid = [{"question": "选一项", "answer": "丙"}]
    assert not gw.run(MEMBERSHIP, **options, answers=invalid)["ok"]
    assert not gw.writes
    answers = [{"question": "第二题", "answer": "二"}]
    assert gw.run(MEMBERSHIP, **options, answers=answers)["ok"]
    assert gw.writes == [
        ("join_guild", {"uint64GuildId": "901", "joinGuildAnswers": answers})
    ]


@pytest.mark.parametrize(
    "response",
    [
        {"setting": {"joinType": 3}},
        {"joinType": 0},
        {"joinType": True},
        {"joinType": 8},
        {"setting": {}},
        {"joinType": 1, "setting": {"joinType": 3}},
        {"guildId": "902", "setting": {"joinType": 1}},
        {"setting": {"joinType": 6}},
        {"setting": {"joinType": 7, "quiz": {"items": [{"question": "题"}]}}},
        {"retCode": 9, "errMsg": "无权查询"},
    ],
)
def test_closed_unknown_or_incomplete_join_rules_never_write(gw, response):
    gw.responses[SETTINGS] = response
    assert not gw.run(MEMBERSHIP, action="join", guild="901")["ok"]
    assert gw.calls == [(SETTINGS, {"guildId": "901"})]


@pytest.mark.parametrize(
    ("revoke", "wire"),
    [
        ("3d", "THREE_DAYS"),
        ("7d", "SEVEN_DAYS"),
        ("15d", "FIFTEEN_DAYS"),
        ("30d", "THIRTY_DAYS"),
        ("all", "ALL_TIME"),
    ],
)
def test_single_kick_uses_blacklist_and_official_revoke_enum(gw, revoke, wire):
    assert gw.run(
        MODERATE,
        caller=ADMIN,
        action="kick",
        tiny_ids=["401"],
        blacklist=True,
        revoke=revoke,
    )["ok"]
    expected = {
        "uint64GuildId": "101",
        "rptMemberTinyid": ["401"],
        "uint32IsBlacklist": 1,
        "revokeOptions": {"msgRevokeType": "MSG_REVOKE_TYPE_" + wire},
    }
    assert gw.writes == [("kick_guild_member", expected)]


def test_kick_batch_does_not_silently_ignore_revoke(gw):
    options = {"caller": ADMIN, "action": "kick", "tiny_ids": ["401", "402"]}
    assert not gw.run(MODERATE, **options, revoke="7d")["ok"] and not gw.writes
    assert gw.run(MODERATE, **options)["ok"]
    expected = {
        "uint64GuildId": "101",
        "rptMemberTinyid": ["401", "402"],
        "uint32IsBlacklist": 0,
    }
    assert gw.writes == [("kick_guild_member", expected)]


def test_mute_converts_duration_and_unmute_sends_zero(gw, monkeypatch):
    monkeypatch.setattr(writes, "time", lambda: 1700000000.25)
    opts = {"caller": ADMIN, "tiny_id": "401"}
    assert gw.run(MODERATE, **opts, action="mute", duration_seconds=120)["ok"]
    assert gw.run(MODERATE, **opts, action="unmute")["ok"]
    assert gw.writes == [
        (
            "modify_member_shut_up",
            {
                "guildId": "101",
                "modifyMemberShutUp": {"tinyId": "401", "timeStamp": stamp},
            },
        )
        for stamp in ("1700000120", "0")
    ]


def test_role_name_filters_and_targets(gw):
    assert gw.run(ROLE, action="create", new_name="测试")["ok"]
    assert gw.run(ROLE, action="update", new_name="测试", role_id="77")["ok"]
    params = {"guildId": "101", "filter": {"name": 1}, "info": {"name": "5rWL6K+V"}}
    assert gw.writes == [
        ("create_guild_role_group", params),
        ("modify_guild_role_group", {**params, "roleId": "77"}),
    ]


@pytest.mark.parametrize(
    ("action", "field"), [("add", "addTinyids"), ("remove", "removeTinyids")]
)
def test_role_batch_keeps_every_group_and_member_in_one_write(gw, action, field):
    assert gw.run(ROLE, action=action, changes=ROLE_BATCH, caller=ADMIN)["ok"]
    expected = {
        "guildId": "101",
        "changeDetails": [
            {"roleId": "77", field: ["401", "402"]},
            {"roleId": "2", field: ["403"]},
        ],
    }
    assert gw.writes == [("change_role_member", expected)]


@pytest.mark.parametrize(
    ("tool", "options"),
    [
        (CHANNEL, {"action": "delete", "channel": "广场"}),
        (MEMBERSHIP, {"action": "leave"}),
        (MODERATE, {"action": "kick", "tiny_ids": ["401"]}),
        (MODERATE, {"action": "mute", "tiny_id": "401", "duration_seconds": 60}),
        (MODERATE, {"action": "unmute", "tiny_id": "401"}),
        (ROLE, {"action": "remove", "changes": ROLE_BATCH[:1]}),
        (ROLE, {"action": "add", "changes": ROLE_BATCH}),
        (ROLE, {"action": "remove", "changes": ROLE_BATCH[1:]}),
    ],
)
def test_high_risk_requires_admin_and_both_switches_before_any_read(gw, tool, options):
    assert not gw.run(tool, **options)["ok"]
    gw.plugin._set_cfg("enable_high_risk_tools", False)
    assert not gw.run(tool, caller=ADMIN, **options)["ok"]
    gw.plugin._set_cfg("enable_high_risk_tools", True)
    gw.plugin._set_cfg("enable_write_tools", False)
    assert not gw.run(tool, caller=ADMIN, **options)["ok"]
    assert not gw.calls


@pytest.mark.parametrize(
    ("tool", "options"),
    [
        (GUILD, {"action": "number", "new_number": "TestNum2026"}),
        (CHANNEL, {"action": "create", "new_name": "新版块"}),
        (MEMBERSHIP, {"action": "join", "guild": "901"}),
        (ROLE, {"action": "add", "changes": ROLE_BATCH[:1]}),
    ],
)
def test_ordinary_write_requires_interactive_caller_and_switch(gw, tool, options):
    for caller in (GUEST, None, Caller(), Caller("owner", ADMIN.umo, True, False)):
        assert not gw.run(tool, caller=caller, **options)["ok"]
    gw.plugin._set_cfg("enable_write_tools", False)
    assert not gw.run(tool, caller=ADMIN, **options)["ok"]
    assert not gw.calls
    gw.plugin._set_cfg("enable_write_tools", True)
    gw.plugin._set_cfg("enable_high_risk_tools", False)
    assert gw.run(tool, **options)["ok"] and len(gw.writes) == 1


@pytest.mark.parametrize(
    ("tool", "options"),
    [
        (GUILD, {"action": "update"}),
        (GUILD, {"action": "number", "new_number": "太短"}),
        (GUILD, {"action": "create", "image_path": "/unused"}),
        (GUILD, {"action": "avatar", "image_url": "https://offline.invalid/img"}),
        (CHANNEL, {"action": "rename", "new_name": "新版块"}),
        (CHANNEL, {"action": "create", "new_name": "   "}),
        (CHANNEL, {"action": "create", "new_name": "新版块", "channel": "id:202"}),
        (MEMBERSHIP, {"action": "join", "guild": "901", "comment": "已改直接加入"}),
        (MODERATE, {"action": "kick", "tiny_ids": ["401", "0"]}),
        (MODERATE, {"action": "kick", "tiny_ids": ["401"], "blacklist": "false"}),
        (MODERATE, {"action": "mute", "tiny_id": "401", "duration_seconds": True}),
        (MODERATE, {"action": "mute", "tiny_id": "401", "duration_seconds": 0}),
        (MODERATE, {"action": "unmute", "tiny_id": "401", "duration_seconds": 60}),
        (ROLE, {"action": "update", "new_name": "身份组"}),
        (ROLE, {"action": "create", "new_name": "组" * 16}),
        (
            ROLE,
            {
                "action": "update",
                "role_id": "2",
                "new_name": "管理员",
                "changes": ROLE_BATCH,
            },
        ),
    ],
)
def test_invalid_or_cross_action_parameters_never_write(gw, tool, options):
    result = gw.run(tool, caller=ADMIN, **options)
    assert not result["ok"] and result["error"] and not gw.writes


@pytest.mark.parametrize(
    ("mode", "options"),
    [
        ("DIRECT", {"questions": [{"question": "题"}]}),
        ("MULTI_QUESTION", {"questions": [{"question": "题"}]}),
        ("RICH_TEXT_WITH_ADMIN_AUDIT", {}),
        ("QUIZ", {"quiz": {**QUIZ, "min_correct": 2}}),
        (
            "QUIZ",
            {
                "quiz": {
                    **QUIZ,
                    "questions": [
                        {
                            "question": "题",
                            "choices": ["一", "二"],
                            "correct_answer": "三",
                        }
                    ],
                }
            },
        ),
    ],
)
def test_incomplete_or_mismatched_join_settings_never_write(gw, mode, options):
    mode = "JOIN_GUILD_TYPE_" + mode
    assert not gw.run(GUILD, action="join_setting", join_type=mode, **options)["ok"]
    assert not gw.writes


@pytest.mark.parametrize(
    "extra",
    [
        {"changes": [ROLE_BATCH[0], {"role_id": "02", "tiny_ids": ["403"]}]},
        {"changes": [ROLE_BATCH[0], {"role_id": "88", "tiny_ids": []}]},
        {"changes": [{**ROLE_BATCH[0], "removeTinyids": ["402"]}]},
        {
            "changes": ROLE_BATCH[:1],
            "changeDetails": [{"roleId": "2", "addTinyids": ["403"]}],
        },
    ],
)
def test_invalid_role_batch_is_rejected_even_for_admin(gw, extra):
    assert not gw.run(ROLE, action="add", caller=ADMIN, **extra)["ok"]
    assert not gw.calls


@pytest.mark.parametrize("change", ["switch_account", "revoke_whitelist"])
def test_change_during_target_read_blocks_write(gw, change):
    def roster(_):
        if change == "switch_account":
            gw.plugin._set_cfg("qq_ai_connect_token", "offline-replacement-account")
        else:
            gw.plugin._set_cfg("write_allow_users", [])
        return {"msgRspSortGuilds": [JOINED]}

    gw.responses[ROSTER] = roster
    if change == "switch_account":
        result = gw.run(CHANNEL, action="delete", channel="id:202", caller=ADMIN)
    else:
        result = gw.run(CHANNEL, action="create", new_name="新版块")
    assert not result["ok"] and [name for name, _ in gw.calls] == [ROSTER]


@pytest.mark.parametrize("failure", ["timeout", "rejected"])
def test_sent_write_is_not_replayed_or_reported_successful(gw, failure):
    def receipt(_):
        if failure == "timeout":
            raise TimeoutError
        return {"retCode": 19}

    gw.responses["modify_guild_number"] = receipt
    result = gw.run(GUILD, action="number", new_number="TestNum2026")
    assert not result["ok"] and result["error"]
    assert (result.get("outcome") == "unknown") == (failure == "timeout")
    assert [name for name, _ in gw.calls] == [ROSTER, "modify_guild_number"]
