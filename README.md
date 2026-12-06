# 腾讯频道社区管理工具 (astrbot_plugin_tencent_channel_community)

通过腾讯频道官方 MCP 接口，在 AstrBot 中查询和管理 QQ 频道、版块、成员及帖子。

## 环境要求

- Python >= 3.12，AstrBot >= 4.29.4，aiohttp >= 3.9.0。

## 安装

- AstrBot 插件市场搜索「腾讯频道社区管理工具」；或从链接安装：
  `https://github.com/piexian/astrbot_plugin_tencent_channel_community`

## 快速开始

由 AstrBot 管理员扫码绑定腾讯频道账号：

```text
/txcm login            # 扫码授权，自动保存 Token
/txcm status           # 查看网关连接、Token 配置与 Skill 版本
/txcm list             # 查看绑定账号已加入的频道
```

## 指令

```text
/txcm help                                  # 帮助
/txcm status                                # 状态
/txcm login | /txcm token <token>           # 授权
/txcm tools [关键词]                         # MCP 工具列表
/txcm schema <tool>                         # 工具 schema
/txcm call <tool> <JSON>                    # 调用 MCP 工具
/txcm cli [关键词] | /txcm map <cli命令>     # CLI 命令映射
/txcm ccall <domain.action> <JSON>          # 按 CLI 命令名映射调用，JSON 使用 MCP 入参
/txcm endpoints [topic]                     # 接口参考
/txcm guide [topic]                         # 插件使用指引与踩坑附录
/txcm skill_update                          # 刷新并本地化官方 Skill
/txcm list [cursor]                         # 分页列出绑定账号已加入的频道；工具列表用 /txcm tools
```

## LLM 工具

### v0.5.0 新工具（18 个）

| 用途 | 工具与动作 |
|------|------------|
| 浏览与分享 | `txcm_search` 搜索频道帖子、全局内容或语义匹配的 ID；`txcm_feeds` 浏览频道主页（默认热门）或指定版块；`txcm_feed` 读帖子、评论和回复；`txcm_share` 获取频道或帖子分享链接、解析 `pd.qq.com` 链接。帖子需有原链接或上游分享参数。 |
| 发帖与互动 | `txcm_publish` 发纯文本帖或 Markdown 长帖，编辑自己的帖子时保留已有媒体；`txcm_comment` 评论、定向回复或删除评论及回复；`txcm_react` 点赞或取消点赞；`txcm_feed_admin` 删除、置顶或取消置顶、加精或取消加精、推送精华帖、在同频道内移动帖子。 |
| 频道与版块 | `txcm_guild` 列出已加入频道，查资料、版块和加入设置；`txcm_guild_edit` 改名称、简介、展示号和加入设置；`txcm_channel_edit` 在已有频道创建论坛版块、改名或删除版块；`txcm_membership` 加入或退出频道，加入时提供真实频道 ID 及所需附言或答案。 |
| 成员与身份组 | `txcm_members` 列出、搜索成员或查资料；`txcm_role` 创建身份组、改名、添加或移除成员；`txcm_moderate` 踢人、禁言或解禁。 |
| 通知与私信 | `txcm_notice` 查互动通知、系统通知和摘要，标记已读或处理指定申请；`txcm_message` 查私信会话和历史、向单个收件人发私信或向账号本人发通知。 |
| 元信息 | `txcm_introspect` 按 `kind` 查公共状态、MCP 工具、schema、CLI 命令、映射或端点说明。 |

账号数据分页时，把返回的 `next` 作为 `cursor` 传回。游标绑定腾讯账号、AstrBot 用户、会话、动作、原查询和目标；继续读某条评论的回复，用该评论的 `reply_cursor`。长 schema 按首次取得的快照分段返回，保持 `tool_name` 不变并依次拼接 `fragment`；快照失效后从首页重查。

### 旧入口（保留 15 个）

| 旧工具 | 新版用法 |
|--------|----------|
| `txcm_status`、`txcm_list_tools`、`txcm_get_tool_schema`、`txcm_list_cli_commands`、`txcm_get_cli_mapping`、`txcm_endpoint_guide` | 相应用途可选 `txcm_introspect`。 |
| `txcm_list_guilds`、`txcm_guild_channels` | 可用 `txcm_guild` 的 `list`、`channels` 动作。 |
| `txcm_search_feeds`、`txcm_latest_feeds`、`txcm_read_feed`、`txcm_do_comment` | 分别对应 `txcm_search`、`txcm_feeds`、`txcm_feed`、`txcm_comment`。 |
| `txcm_ask_channel` | 继续用于组合问答，按相关度排列帖子和评论。 |
| `txcm_call_tool`、`txcm_call_cli_command` | 管理员可按 MCP 工具名或 CLI 映射调用原始操作，仍须满足目标操作的权限。 |

AstrBot 按工具名保存启停和权限设置，升级不会更改旧工具的设置。新名称没有显式限制时，沿用宿主默认权限。要让新工具沿用旧工具的禁用或仅管理员限制，请在工具管理中为对应的新名称单独设置。调用时仍须同时满足宿主权限和插件规则。

## 权限与配置

在 AstrBot WebUI 的插件配置中设置白名单。两份名单默认都为空，命中任意一份即可获得白名单权限：

- `write_allow_users` 精确匹配裸 `sender_id`，不附加平台前缀；不同平台的同号用户都会获得权限。
- `write_allow_sessions` 精确匹配完整会话 UMO（统一消息来源）。授权群会话后，群内所有人都能使用开放给白名单的操作。

| 操作 | 插件要求 |
|------|----------|
| 查公共状态、工具列表、schema、CLI 对照和端点 | 不要求管理员或白名单；公共状态不返回账号频道数或私有内容。 |
| 读取绑定账号可见的频道、版块、成员、帖子、评论和回复 | AstrBot 管理员或白名单，无需开启写操作。 |
| 读取账号通知、摘要、私信会话或历史消息 | 仅 AstrBot 管理员。 |
| 普通写入，如发帖、评论或向指定收件人发送私信 | 管理员或白名单，并开启 `enable_write_tools`。发送私信要指定来源频道、收件人和正文；标记通知已读、给账号本人发通知还要求管理员身份。 |
| 高风险写入 | 仅管理员，且必须同时开启 `enable_write_tools` 和 `enable_high_risk_tools`。包括删除帖子、评论、回复或版块，踢人、禁言及解禁、退出频道、处理加入申请、从身份组移除成员、授予或撤销频道管理员。批量变更按其中最高风险判断。 |

两个写开关默认关闭。命令和 LLM 工具都按实际请求检查权限；`/txcm token`、`/txcm login` 和 `/txcm skill_update` 仅管理员可用。定时任务和后台唤醒不能写入。

如果写请求可能已经送达，但遇到超时、断连或回执不明，插件会返回“写入结果待核实”，不自动重发。请先核对频道中的实际结果。

除了扫码绑定，管理员也可以在 WebUI 填写 `qq_ai_connect_token`。高级端点、登录请求体和 schema 缓存开关在 WebUI 隐藏，升级保留已有配置。

## 说明

- **创建频道不同于创建版块。** 插件暂不提供创建频道、换头像或传输图片和视频文件的完整流程。开启写操作的管理员可单独调用 `create_guild`、`upload_guild_avatar_pre`、`upload_guild_avatar`、`apply_media_upload`、`apply_media_upload_status_sync` 这 5 个原始 MCP 工具；它们只提供网关原语，不代为上传本地文件。
- 插件内置本地化 Skill，v0.5.0 对应的官方 Skill 版本仍是 `1.1.5`。`/txcm skill_update` 从[腾讯官方 Skill 包](https://connect.qq.com/skills/tencent-channel-community.zip)获取更新并调用模型本地化；`skill_localize_provider` 留空时使用主 LLM，刷新失败保留现有技能。
- 版本历史见 [CHANGELOG.md](CHANGELOG.md)。

## 测试

在 Python 3.12 虚拟环境中运行：

```bash
python -m pip install -r requirements.txt "astrbot==4.30.3" pytest "jsonschema==4.26.0" "ruff==0.16.8"
export ASTRBOT_ROOT="$(mktemp -d)"
python -m pytest -q
ruff check .
ruff format --check .
```

## 项目结构

```text
astrbot_plugin_tencent_channel_community/
├── main.py                 # 插件类：LLM 工具注册、/txcm 指令、语义化与检索工具
├── metadata.yaml           # AstrBot 插件元数据（加载器约定，留根）
├── _conf_schema.json       # WebUI 配置 schema（约定留根）
├── requirements.txt        # 依赖声明（约定留根）
├── assets/
│   └── qq_face_map.json    # 官方表情 id → 名字表（来源见文件内注释）
├── skills/                 # 内置本地化技能（AstrBot 原生索引，约定留根）
│   └── tencent-channel-community/
├── app/
│   ├── core/               # 配置、权限与错误类型
│   ├── models/             # CLI 对照与使用指引
│   ├── services/           # MCP、登录、Skill 及频道业务读写
│   └── utils/              # 频道数据解析、返回格式与分页游标
├── tools/                  # LLM 工具定义（tencent_channel_tools.py  schema.py）
├── tests/                  # pytest：纯函数 + 接线回归（conftest.py 在此）
└── CHANGELOG.md
```

插件类通过 mixin 组合能力：`mcp_client` / `device_login` 只提供方法，依赖 `main.py`
插件类的 `_cfg()` / `_set_cfg()` / `_save_config()` 与实例属性（会话、缓存、限速状态）。

## 支持

- [AstrBot 插件开发文档](https://docs.astrbot.app/dev/star/plugin-new.html)
- [腾讯频道 Skill 仓库](https://github.com/tencent-connect/tencent-channel-community)
