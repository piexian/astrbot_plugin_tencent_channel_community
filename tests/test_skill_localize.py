"""skill_localize 纯函数测试：提示词拼装、输出解析、写盘与版本读取。"""

from __future__ import annotations

import importlib
import json
import pathlib
import re
import sys

import pytest

PLUGIN_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR.parent))

skill_localize = importlib.import_module(
    f"{PLUGIN_DIR.name}.app.services.skill_localize"
)


SKILL_MD = (
    "---\nname: tencent-channel-community\ndescription: x\nversion: 1.1.5\n---\n# tcc"
)
FEED_MD = "# feed 用法"


def test_parse_accepts_json_and_filters_paths():
    text = json.dumps(
        {
            "SKILL.md": SKILL_MD + r" 使用 __txcm\_search__ 查询。",
            "references/feed-reference.md": FEED_MD,
            "evil/../path": "x",
            "references/unknown.md": "y",
        }
    )
    payload = skill_localize.parse_localized_payload(text)
    assert set(payload) == {"SKILL.md", "references/feed-reference.md"}


def test_parse_accepts_bundled_skill_and_official_references():
    bundled = PLUGIN_DIR / "skills" / skill_localize.SKILL_DIR_NAME
    files = {
        path: (bundled / path).read_text("utf-8")
        for path in skill_localize.ALLOWED_OUTPUT_PATHS
    }
    assert skill_localize.parse_localized_payload(json.dumps(files)) == files


@pytest.mark.parametrize("path", sorted(skill_localize.ALLOWED_OUTPUT_PATHS))
def test_unknown_tool_in_any_generated_file_keeps_installed_skill(tmp_path, path):
    installed = {"SKILL.md": SKILL_MD, "references/feed-reference.md": FEED_MD}
    skill_dir = skill_localize.write_localized_skill(tmp_path, installed)
    files = {"SKILL.md": SKILL_MD + "\n新版使用 txcm_search。"}
    files[path] = files.get(path, "") + r"请调用__txcm\_search_v2__查询。"

    with pytest.raises(ValueError, match="txcm_search_v2") as error:
        payload = skill_localize.parse_localized_payload(json.dumps(files))
        skill_localize.write_localized_skill(tmp_path, payload)

    assert path in str(error.value)
    assert {
        p.relative_to(skill_dir).as_posix(): p.read_text("utf-8")
        for p in skill_dir.rglob("*.md")
    } == installed


def test_parse_strips_code_fence_and_rejects_missing_skill_md():
    fenced = "```json\n" + json.dumps({"SKILL.md": SKILL_MD}) + "\n```"
    assert "SKILL.md" in skill_localize.parse_localized_payload(fenced)
    try:
        skill_localize.parse_localized_payload(json.dumps({"other": "x"}))
    except ValueError:
        pass
    else:
        raise AssertionError("缺少 SKILL.md 应拒绝")


def test_write_localized_skill_replaces_atomically(tmp_path):
    plugin_dir = tmp_path
    first = skill_localize.write_localized_skill(
        plugin_dir,
        {"SKILL.md": SKILL_MD, "references/feed-reference.md": FEED_MD},
    )
    assert (first / "SKILL.md").is_file()
    # 第二次写入收窄文件集合，旧文件不应残留
    skill_localize.write_localized_skill(plugin_dir, {"SKILL.md": SKILL_MD})
    assert not (first / "references" / "feed-reference.md").exists()
    assert skill_localize.localized_skill_version(plugin_dir) == "1.1.5"
    assert skill_localize.localized_skill_version(tmp_path / "none") is None


def test_failed_switch_restores_previous_skill_directory(tmp_path, monkeypatch):
    old = {"SKILL.md": SKILL_MD, "references/feed-reference.md": FEED_MD}
    skill_dir = skill_localize.write_localized_skill(tmp_path, old)
    new_md = SKILL_MD.replace("1.1.5", "2.0.0")
    rename = pathlib.Path.rename

    def fail_switch(source, target):
        if target == skill_dir and source.name.endswith(".tmp"):
            assert (source / "SKILL.md").read_text("utf-8") == new_md
            raise OSError("模拟换入失败")
        return rename(source, target)

    monkeypatch.setattr(pathlib.Path, "rename", fail_switch)
    with pytest.raises(OSError, match="模拟换入失败"):
        skill_localize.write_localized_skill(
            tmp_path, {"SKILL.md": new_md, "references/manage-member.md": "新版"}
        )
    assert {
        p.relative_to(skill_dir).as_posix(): p.read_text("utf-8")
        for p in skill_dir.rglob("*")
        if p.is_file()
    } == old
    assert skill_localize.localized_skill_version(tmp_path) == "1.1.5"


def test_prompt_keeps_registered_catalog_separate_from_official_cli_examples():
    tools = importlib.import_module(f"{PLUGIN_DIR.name}.app.services.semantic_tools")
    rows = tools.catalog_rows()
    official = "请用 tencent-channel-cli 管理频道：feed.publish-feed -> publish_feed。"
    prompt = skill_localize.build_localize_prompt({"SKILL.md": official}, "2.0.0", rows)
    rules, source = prompt.split("===== SKILL.md =====\n")
    assert source == official and "publish_feed" not in rules
    assert "官方版本：2.0.0" in rules and "白名单" in rules
    assert "\n".join(rows) in rules
    assert set(re.findall(r"\btxcm_[\w-]+", rules, re.ASCII)) == set(tools.SPECS)
    assert '"scope":"ask"' in rules and "enable_high_risk_tools" in rules
    assert "130001" in rules and "outcome=unknown" in rules


@pytest.mark.parametrize(
    "rows",
    [[], ["feed.publish-feed -> publish_feed"], ['{"name":"txcm_unregistered"}']],
)
def test_localization_requires_a_registered_semantic_catalog(rows):
    with pytest.raises(ValueError):
        skill_localize.build_localize_prompt({"SKILL.md": "官方原文"}, "1.1.5", rows)
