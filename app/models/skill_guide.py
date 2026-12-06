"""/txcm guide 的语义工具用法和权限说明。"""

from __future__ import annotations

SECTIONS: dict[str, str] = {
    "login": (
        '连接：用 txcm_introspect {"kind":"status"} 查看公共状态。需要授权时由管理员执行 /txcm login；'
        "/txcm token 和 /txcm skill_update 也仅限管理员。只有官方资料下载、本地化并写入成功才算更新技能。"
    ),
    "risk": (
        "权限：公共元信息不需要插件白名单。账号可见的频道、帖子和成员只给 AstrBot 管理员或插件白名单；"
        "账号通知、私信会话和历史仅管理员可读。普通写要求交互身份、管理员或白名单，以及 enable_write_tools。"
        "标记通知已读和给账号本人发通知还要求管理员。删帖、删版块、删评论或回复（含自删）、退出频道、处理申请、"
        "踢人、禁言或解禁、从角色移除成员、授予或撤销频道管理员均为高风险：仅管理员可做，"
        "且须同时开启 enable_write_tools 和 enable_high_risk_tools。角色批次按最高风险校验。"
        "两个开关默认关闭；定时或后台唤醒不能写。插件白名单不能放宽宿主权限。"
    ),
    "guild": (
        '频道：txcm_guild {"action":"list"} 列出已加入的频道；指定 guild 后，用 info、channels、join_setting 查资料、版块或加入设置。'
        "guild 支持真实 ID、展示号或完整名称。txcm_guild_edit 的 update 至少传 new_name 或 new_profile；number 需要 new_number。"
        "txcm_channel_edit 的 create 用 new_name 创建论坛版块，rename 用 channel 和 new_name，delete 只指定 channel。重名时用真实 ID。"
    ),
    "join_guild": (
        "加入与退出：txcm_membership 的 action=join 只接收真实频道 ID（guild）。收到 need_verification 时，"
        "先向用户收集附言或单题答案填 comment，多题或测验用 answers 逐项填写 question 和 answer。"
        "action=leave 退出已加入的频道。修改加入条件用 txcm_guild_edit 的 action=join_setting、guild、join_type；"
        "问答审核或多题验证填 questions，测验填 quiz。"
    ),
    "member": (
        '成员：txcm_members {"action":"search","guild":"name:读书会","keyword":"小林"} 查真实 tiny_id。'
        "list 需要 guild；info 省略 tiny_id 查绑定账号。txcm_moderate 的 mute 传 guild、tiny_id、duration_seconds（时长秒数），"
        "unmute 不传时长；kick 用 tiny_ids，可选 blacklist，仅踢一人时可选 revoke。"
        "txcm_role 的 create 用 guild、new_name，update 再传 role_id；add/remove 用 changes，每项含 role_id、tiny_ids。"
        '管理员身份组的 role_id 是字符串 "2"。'
    ),
    "feed": (
        '查帖：txcm_search {"scope":"feeds","guild":"name:读书会","query":"活动"} 搜频道内帖子。'
        "跨频道用 scope=global；语义搜索用 scope=semantic，只有实际返回 130001 才提示当前不可用。"
        '频道内组合问答用 txcm_search {"scope":"ask","guild":"name:读书会","channel":"活动","query":"在哪里签到？","limit":3}。'
        "channel 可省略。工具从搜索首页按相关度选帖（limit 默认 5，最多 8），再从每帖前 20 条评论中按相关度选出最多 5 条。"
        "items 返回帖子及其入选评论，不分页，不传 cursor。"
        "txcm_feeds 传 guild 看主页（默认 hot），另传 channel 看版块（默认 latest，也可 replied）。"
        "txcm_feed 的 action=detail/comments/replies 都需要 feed_id，回复页还要 comment_id。"
    ),
    "markdown": (
        "发帖与编辑：txcm_publish 的 action=publish 需要 guild、channel 和正文。纯文本用 content，Markdown 用 markdown_content，"
        "两者互斥。新帖有 title 为长帖，发 Markdown 新帖必须有 title。action=edit 指定自己的 feed_id 和新标题或正文，"
        "保留原帖类型、正文格式及媒体；不能无损保留时停止。插件不上传本地文件，也不接受 CLI 的附件或提及参数。"
    ),
    "del_reply": (
        "评论与点赞：txcm_comment 的 action=comment 需要 feed_id 和 content；reply 还需 comment_id，可用 reply_id 回复指定回复。"
        "delete_own 或 delete_admin 传 feed_id、comment_id；要删回复时再传 reply_id。管理删除回复还要求绑定账号是帖主。"
        "txcm_react 的 like/unlike 指定 feed_id 和 target（feed、comment 或 reply）；目标为回复时同时提供 comment_id、reply_id。"
    ),
    "feed_admin": (
        "帖子管理：txcm_feed_admin 需要 feed_id；action 可选 delete、pin、unpin、essence、unessence、push、move。"
        "置顶针对频道，push 推送已有精华帖；move 还需同频道的目标版块 target_channel。"
    ),
    "share_url": (
        "分享：txcm_share 的 action=guild 用 guild，action=feed 用 feed_id，action=resolve 用 pd.qq.com 链接 url。"
        "原帖缺少可用分享信息时，不能自行拼造链接。"
    ),
    "notification": (
        "通知仅限管理员。txcm_notice 的 action=interactions/system/digest 分别读互动、系统通知和摘要。"
        "mark_read 传 scope、business_type（摘要业务类型去掉 BUSINESS_TYPE_ 前缀并转小写）及毫秒时间戳字符串 read_timestamp_ms；"
        "scope=guild 另传 guild_id，global 不带频道 ID。deal 用系统通知的原始 notice_id 和 decision=agree/refuse。"
        "mark_read 需要写开关，deal 需要两个写开关。读取通知不会将其标为已读；插件不订阅通知，也不使用 CLI 本地编号。"
    ),
    "dm": (
        "私信：仅管理员可用 txcm_message 的 action=sessions 列会话，或用 history 读取历史。history 传该会话的 guild_id、channel_id、begin_seq、end_seq，"
        "序号用十进制字符串。send 需要发件人所在的 source_guild_id、收件人的 peer_tiny_id 和 text；不要把私信会话 ID 当来源频道。"
        "send 是普通写，不授予读取收件箱的权限。notify_self 用 text 通知绑定账号本人，需要管理员和写开关。"
    ),
    "pagination": (
        "分页：next 非空时，用原查询参数把 next 作为 cursor；不要跨账号、用户、会话或目标复用账号游标。"
        "评论页的 next 只翻评论；从某条评论的回复预览继续时，用它的 reply_cursor。total 为 null 表示总数未知。"
    ),
    "cli": (
        "协议参考：txcm_introspect 用 kind 选择 status、tools、schema、cli、map 或 endpoints。"
        "tools/cli 可用 query 筛选，schema 传网关 tool_name，map 传 CLI command，endpoints 可传 topic。"
        "用户可在聊天中用 /txcm call 或 /txcm ccall 调用原始协议，按目标操作和参数检查权限。"
        "模型只使用语义工具，网关目录和官方 CLI 资料不能作为 AstrBot 调用步骤。"
    ),
    "error_codes": (
        "结果：先看 ok 和 error。151 表示登录态验证失败；153 表示限流。只读查询可稍后重试。"
        "写入返回 outcome=unknown 表示结果待核实；先查目标状态，不要自动重发或报告成功。"
    ),
}

_DEFAULT_TOPIC_ORDER = tuple(SECTIONS)
_TOPIC_ALIASES = {
    "endpoint": "cli",
    "media": "markdown",
    "inline": "markdown",
    "feed_type": "markdown",
    "alter_feed": "markdown",
}


def skill_guide_text(topic: str = "") -> str:
    """按主题返回使用规则；未指定或无法识别主题时返回全文。"""
    key = str(topic or "").strip().lower()
    key = _TOPIC_ALIASES.get(key, key)
    if key in SECTIONS:
        return SECTIONS[key]
    return "\n".join(SECTIONS[name] for name in _DEFAULT_TOPIC_ORDER)
