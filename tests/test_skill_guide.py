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
LEGACY = {"txcm_ask_channel", "txcm_call_tool", "txcm_call_cli_command"}


def tool_names(text):
    return set(re.findall(r"\btxcm_[a-z_]+\b", text))


def test_skill_groups_all_registered_actions_under_their_semantic_name():
    skill = (SKILL_DIR / "SKILL.md").read_text("utf-8")
    workflow, migration = skill.split("## 迁移参考")
    assert tool_names(workflow) == set(semantic.SPECS)
    assert tool_names(migration) == LEGACY
    assert f"\nversion: {constants.SKILL_VERSION}\n" in skill.split("---", 2)[1]

    rows = re.findall(r"^\| `(txcm_[a-z_]+)` \| (.*?) \|$", workflow, re.MULTILINE)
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


def test_guide_separates_migration_and_its_examples_match_registered_signatures():
    migration = guide.skill_guide_text("migration")
    workflow = guide.skill_guide_text().replace(migration, "")
    assert tool_names(workflow) == set(semantic.SPECS)
    assert tool_names(migration) == LEGACY
    assert guide.skill_guide_text("shortcut") == migration
    skill = (SKILL_DIR / "SKILL.md").read_text("utf-8")
    examples = set()
    text = workflow + "\n" + skill
    for match in re.finditer(r"\b(txcm_[a-z_]+) (?=\{)", text):
        tool = match.group(1)
        arguments, _ = json.JSONDecoder().raw_decode(text[match.end() :])
        Draft7Validator(semantic.SPECS[tool]["parameters"]).validate(arguments)
        examples.add(tool)
    assert {"txcm_guild", "txcm_members", "txcm_search", "txcm_introspect"} <= examples


def test_each_linked_official_reference_identifies_itself_before_cli_instructions():
    skill = (SKILL_DIR / "SKILL.md").read_text("utf-8")
    references = list((SKILL_DIR / "references").glob("*.md"))
    assert len(references) == 4
    for ref in references:
        assert f"(references/{ref.name})" in skill
        first_note = ref.read_text("utf-8").split("\n\n")[1]
        assert "官方 CLI 协议资料" in first_note
        assert "不能作为 AstrBot 调用步骤" in first_note
