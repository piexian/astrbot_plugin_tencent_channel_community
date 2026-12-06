---
name: tencent-channel-community
description: 用 AstrBot 工具查询和管理 QQ 频道、帖子、成员、通知与私信。
version: 1.1.5
---

# 腾讯频道社区管理

## 工具怎么选

下表是 AstrBot 的 18 个语义工具。每次只选一个动作；参数按当前工具声明填写。频道 `guild` 可用已加入频道的真实 ID、展示号或完整名称。版块 `channel` 用 ID 或完整名称；重名时请指定 ID。

| 工具 | 用法 |
|---|---|
| `txcm_guild` | `action=list` 列出已加入的频道；`info`、`channels`、`join_setting` 需要 `guild`。 |
| `txcm_members` | `action=list` 在 `guild` 内列成员；`search` 加 `keyword` 查 Tiny ID；`info` 可指定 `guild` 和 `tiny_id`，省略 `tiny_id` 查绑定账号。 |
| `txcm_search` | `query` 是关键词。`scope=feeds` 需要 `guild`，可限 `channel`；`global` 可选 `kind=all/guild/feed/author`；`semantic` 查 `kind=guild/feed`。只有实际返回 130001 时才提示本次语义搜索不可用。 |
| `txcm_feeds` | 传 `guild` 看主页，默认 `order=hot`；加 `channel` 看版块，默认 `latest`，也可选 `replied`。以返回的 `order` 为准。 |
| `txcm_feed` | `action=detail/comments/replies` 都需要 `feed_id`。读回复还需要 `comment_id`；看完预览后，把该评论的 `reply_cursor` 作为 `cursor`。 |
| `txcm_share` | `action=guild` 传 `guild`；`feed` 传 `feed_id`；`resolve` 传 `url`，只解析 pd.qq.com 链接。原帖缺分享信息时不拼造链接。 |
| `txcm_publish` | `action=publish` 需 `guild`、`channel` 和 `content` 或 `markdown_content`；Markdown 新帖还需 `title`。`edit` 用 `feed_id` 修改自己的帖子，保留原格式及媒体；无法无损保留时停止。 |
| `txcm_comment` | `action=comment` 传 `feed_id`、`content`；`reply` 另需 `comment_id`，可用 `reply_id` 指定要回复的回复。`delete_own/delete_admin` 传帖子和评论 ID，另传回复 ID 时只删该回复。 |
| `txcm_react` | `action=like/unlike` 需 `feed_id`、`target=feed/comment/reply`。评论另需 `comment_id`，回复同时需要 `comment_id` 和 `reply_id`。 |
| `txcm_feed_admin` | 对 `feed_id` 执行 `action=delete/pin/unpin/essence/unessence/push/move`。`push` 推送已有精华帖；`move` 还需同一频道内的 `target_channel`。 |
| `txcm_guild_edit` | 指定 `guild`。`action=update` 至少传 `new_name` 或 `new_profile`；`number` 传 `new_number`；`join_setting` 传 `join_type`，按类型提供 `questions` 或 `quiz`。 |
| `txcm_channel_edit` | 指定 `guild`。`action=create` 传 `new_name` 创建论坛版块；`rename` 传 `channel` 和 `new_name`；`delete` 传 `channel`。 |
| `txcm_membership` | `action=join` 的 `guild` 必须是真实频道 ID。返回 `need_verification` 时，展示题目并收集用户的 `comment` 或逐题 `answers`，不要代答。`leave` 指定已加入的 `guild`。 |
| `txcm_moderate` | 指定 `guild`。`action=kick` 用 `tiny_ids`，可选 `blacklist`，仅踢单人可选 `revoke`；`mute` 用 `tiny_id` 和正整数 `duration_seconds`，`unmute` 只需 `tiny_id`。 |
| `txcm_role` | 指定 `guild`。`action=create` 传 `new_name`，`update` 再传 `role_id`；`add/remove` 用 `changes`，每项指定 `role_id` 和 `tiny_ids`。管理员身份组 ID 是字符串 `"2"`。 |
| `txcm_notice` | `action=interactions/system/digest` 读通知或摘要。`mark_read` 用 `scope`、`business_type` 和摘要的毫秒时间戳字符串 `read_timestamp_ms`；`scope=guild` 另需 `guild_id`。`deal` 用原始 `notice_id` 和 `decision=agree/refuse`。 |
| `txcm_message` | `action=sessions` 列私信会话；`history` 用会话的 `guild_id`、`channel_id` 和序号字符串 `begin_seq`、`end_seq`。`send` 需发件人所在的 `source_guild_id`、收件人 `peer_tiny_id` 和 `text`；`notify_self` 只需 `text`。 |
| `txcm_introspect` | `kind=status/tools/schema/cli/map/endpoints` 查公共元信息。`schema` 用网关 `tool_name`，`map` 用 CLI `command`；查询结果是协议资料，不是新的 AstrBot 工具。 |

例如，在已加入的读书会找活动，用 `txcm_search {"scope":"feeds","guild":"name:读书会","query":"活动"}`。拿到帖子 ID 后，用 `txcm_feed` 读详情或评论。分页时把返回的 `next` 原样传作同一查询的 `cursor`；`total=null` 表示总数未知。

## 谁可以调用

- 公共元信息不需要插件白名单；频道、成员和帖子等账号数据只供 AstrBot 管理员或白名单读取。账号通知、私信会话与历史仅管理员可读。宿主对工具的权限限制仍然生效。
- 普通写需要 `enable_write_tools`。当前消息必须来自管理员、`write_allow_users` 中的发送人或 `write_allow_sessions` 中的会话。通知标已读和给账号本人发通知还要求管理员。两个写开关默认关闭，定时或后台任务不能写。
- 删帖、删版块、删评论或回复（含自删）、退出频道、处理申请、踢人、禁言或解禁、从身份组移除成员，以及授予或撤销频道管理员，都需要管理员同时开启 `enable_write_tools` 和 `enable_high_risk_tools`。批量角色变更按整批最高风险判断。
- 先看 `ok` 和 `error`。写入返回 `outcome=unknown` 时，先核对目标的实际状态，不要自动重发或报告成功。

## 迁移参考

旧工具 `txcm_ask_channel` 用 `guild` 和 `question` 进行频道内组合问答：搜帖后按相关度选帖，再读取并排序评论，返回带作者和时间的回答素材。`txcm_call_tool` 和 `txcm_call_cli_command` 是仅管理员可用的原始 LLM 入口，仍执行目标动作的权限检查。新工具未出现在会话中时，请管理员在宿主检查新名称的启用状态和权限。

[帖子](references/feed-reference.md)、[频道](references/manage-guild.md)、[成员](references/manage-member.md)、[通知](references/notification-reference.md)四份文档仅是腾讯官方 CLI 协议资料，不能作为 AstrBot 调用步骤。插件不运行 CLI 订阅、通知编号、后台守护进程或本地图片上传流程。
