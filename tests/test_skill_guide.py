"""核对内置 Skill、命令指南和语义工具的注册声明。"""

from __future__ import annotations

import json
import re
from importlib import import_module
from pathlib import Path

from jsonschema import Draft7Validator

PACKAGE_DIR = Path(__file__).resolve().parents[1]
SKILL_DIR = PACKAGE_DIR / "skills" / "tencent-channel-community"
guide = import_module(f"{PACKAGE_DIR.name}.app.models.skill_guide")
semantic = import_module(f"{PACKAGE_DIR.name}.app.services.semantic_tools")
constants = import_module(f"{PACKAGE_DIR.name}.app.core.constants")


def tool_names(text):
    return set(re.findall(r"\btxcm_[\w-]+", text, re.ASCII))


def test_skill_groups_all_registered_actions_under_their_semantic_name():
    skill = (SKILL_DIR / "SKILL.md").read_text("utf-8")
    assert tool_names(skill) == set(semantic.SPECS)
    assert f"\nversion: {constants.SKILL_VERSION}\n" in skill.split("---", 2)[1]

    rows = re.findall(r"^\| `(txcm_[a-z_]+)` \| (.*?) \|$", skill, re.MULTILINE)
    assert len(rows) == len(semantic.SPECS) == 18
    assert {tool for tool, _ in rows} == set(semantic.SPECS)
    for tool, instructions in rows:
        params = semantic.SPECS[tool]["parameters"]
        fields = params["properties"]
        for key in params["required"]:
            assert key in instructions, (tool, key)
        for selector in ("action", "scope", "kind", "order"):
            if selector not in fields:
                assert f"`{selector}=" not in instructions, tool
                continue
            if selector in params["required"]:
                assert f"`{selector}=" in instructions, tool
                values = set(re.findall(r"[a-z_]+", instructions))
                assert set(fields[selector]["enum"]) <= values, tool


def test_readme_and_guide_show_only_current_tools():
    readme = (PACKAGE_DIR / "README.md").read_text("utf-8")
    workflow = guide.skill_guide_text()
    for text in (readme, workflow):
        assert tool_names(text) == set(semantic.SPECS)
        assert "/txcm call" in text and "/txcm ccall" in text
    for topic in ("migration", "shortcut"):
        assert guide.skill_guide_text(topic) == workflow


def test_examples_match_registered_signatures_and_show_channel_qa():
    skill = (SKILL_DIR / "SKILL.md").read_text("utf-8")
    text = guide.skill_guide_text() + "\n" + skill
    examples = set()
    ask_channel_options = set()
    for match in re.finditer(r"\b(txcm_[a-z_]+) (?=\{)", text):
        tool = match.group(1)
        arguments, _ = json.JSONDecoder().raw_decode(text[match.end() :])
        Draft7Validator(semantic.SPECS[tool]["parameters"]).validate(arguments)
        examples.add(tool)
        if tool == "txcm_search" and arguments["scope"] == "ask":
            assert {"guild", "query", "limit"} <= arguments.keys()
            assert "cursor" not in arguments
            ask_channel_options.add("channel" in arguments)
    assert ask_channel_options == {False, True}
    assert {"txcm_guild", "txcm_members", "txcm_search", "txcm_introspect"} <= examples


def test_each_linked_official_reference_identifies_itself_before_cli_instructions():
    skill = (SKILL_DIR / "SKILL.md").read_text("utf-8")
    references = list((SKILL_DIR / "references").glob("*.md"))
    assert len(references) == 4
    for ref in references:
        assert f"(references/{ref.name})" in skill
        text = ref.read_text("utf-8")
        assert tool_names(text) <= semantic.SPECS.keys()
        first_note = text.split("\n\n")[1]
        assert "官方 CLI 协议资料" in first_note
        assert "不能作为 AstrBot 调用步骤" in first_note
