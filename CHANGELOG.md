# 更新日志
<!-- 更新日志只记录插件用户最终可见的功能变化和插件运行行为变化；仓库整理、开发工具、测试、文档与 CI 等内部改动不记录，未发布版本的中间开发过程和阶段性修复不单独记录，按最终交付的插件用户可见行为归纳。 -->

## v0.5.3 (2026-12-06)

- 移除聊天命令 `/txcm skill_update` 和 `/txcm status`。内置 Skill 随插件更新，不再联网检查或调用模型改写。
- v0.5.2 数据目录中的生成版和手动导入的本地 Skill 不受插件更新影响。要保留 v0.5.1 或更早版本写在安装目录中的生成版，请[在升级前备份](README.md#旧版技能迁移)。

## v0.5.2 (2026-12-06)

- `/txcm skill_update` 将本地化 Skill 保存到插件数据目录，不再覆盖安装包内的技能文件。

## v0.5.1 (2026-12-06)

- 移除 15 个旧 LLM 入口，只保留 18 个语义工具。频道内组合问答改用 `txcm_search` 的 `scope="ask"` 模式。
- 原始 MCP 操作和 CLI 映射调用分别通过聊天指令 `/txcm call` 和 `/txcm ccall` 执行，按目标操作检查权限。

## v0.5.0 (2026-12-06)

- 新增 18 个语义工具，保留 15 个旧入口及其原有宿主设置。`/txcm list` 显示绑定账号已加入的频道。
- 账号读取和普通写入支持用户或会话白名单；私信和通知读取仅限管理员，高风险写入需另开开关，定时任务不能写入。
- 账号分页游标绑定调用者与查询，长 schema 按同一快照续读；写请求超时或回执不明时不自动重发。
- 插件现在需要 AstrBot 4.29.4 或更高版本。

## v0.4.0 (2026-09-18)

### 新增

- 语义化只读工具层：`txcm_guild_channels` / `txcm_search_feeds` / `txcm_latest_feeds` / `txcm_read_feed` / `txcm_ask_channel`；`txcm_list_guilds` 自动解码频道名
- `channel_data.py` / `mcp_protocol.py`：base64 与 protobuf 文本解析、字段归一化、凭据脱敏
- 全局限速 `min_request_interval_ms`（默认 400ms）与数据缓存 `cache_ttl_seconds`（默认 300s）
- CI：GitHub Actions（ruff==0.16.8 check / format --check + pytest）与 `ruff.toml` 规则集
- 插件内置本地化版官方 Skill（`skills/tencent-channel-community/`，AstrBot 原生技能体系自动索引）；
  `/txcm skill_update` 拉取官方最新版（版本取 `x-cos-meta-tcc-version` 头）并调用模型重新本地化
  （落实工具名/风险分级/平台差异修正），模型供应商经 `skill_localize_provider` 配置，留空用主 LLM；
  下载或本地化失败保留现有技能，不影响使用

### 修复

- MCP 鉴权按方法区分：Token 走 URL query，仅 `tools/call` 附加 `Authorization`（网关实测：query+头→成功；query 无头→oidb 151；带头的 initialize/tools/list→8011 api info not exist）。修复 v0.3.0 的 `/txcm status`、`/txcm tools`、`/txcm schema`、`txcm_list_tools` 全部 8011 故障
- `initialize` 后补发 `notifications/initialized`；瞬时故障（429/5xx/超时/oidb 抖动）自动重试；未知工具名不重试
- `/txcm cli` 无论关键词只输出一条命令的 `break` 缩进错误
- 评论正文与帖子级 IP 属地分离（protobuf 严格按结构解析），表情/卡片/@提及内联保留并输出 `faces` / `cards` / `mentions` 字段
- 清理 4.0 弃用 API（`sp.get/put` → `await sp.global_get/global_put`）与死代码；`qq_ai_connect_token` 标记 `secret: true`

### 变更

- `main.py`（2692 行）按职责拆分为 `mcp_client` / `device_login` / `constants` / `cli_reference` / `skill_guide` / `errors`，行为等价（AST 逐函数比对）
- 官方用法经内置本地化技能下发，不再注册自定义读取工具；`/txcm guide` 聚焦插件踩坑附录；
  `txcm_call_tool` / `txcm_call_cli_command` 描述注入鉴权要点
- 根目录按 FastAPI 风格归置：模块归入 `app/{core,models,services,utils}`，`tools/`、
  `metadata.yaml`、`_conf_schema.json`、`requirements.txt`、`skills/` 因加载器约定留根
- 配置项与指令用法保持兼容

## v0.3.0 (2026-08-18)

- 补全官方 Skill 知识缺口与运行时增强；收紧限流检测复用、补充 Skill 版本检测错误提示（PR #1）
