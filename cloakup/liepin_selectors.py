"""猎聘页面定位登记表（11-29 猎聘第 2 批 Task 6）。

格式同 boss_selectors：名字 → 定位写法、所在页面、用途分类（read 读取类；send 发送类：输入框、发送按钮、会话头部身份核验）、不变量、never_replace。
页面脚本里写 @@名字@@，由 inject 换成登记的写法。写法依据 tests/fixtures/liepin/README.md（2026-11-29 只读采样）；标“合成”的项没在真实页面见到，待核实。
猎聘不做自动定位替换（适配 self_heal=False）：所有条目 never_replace=True，replaceable 恒为 False，没有替换写法（OVERRIDES）。
12-01 第 3a 批 Task 2：沟通页可点击、可输入的目标标 click=True（会话行、列表标签、输入框、发送按钮）；永不点击的目标标 forbidden=True（发送类），
合起来是 CHAT_FORBIDDEN，liepin_chat 点击、输入前当场核对目标不在其中（CHAT_NEVER_CLICK_WORDS 同时核对目标文字）。
12-02 第 3b 批 Task 4：contact.* 是简历详情页开聊弹窗与推荐窗的定位，只归 liepin_contact 使用（liepin_search 的可点与禁区名单不含它们）；
其中 forbidden=True 的合起来是 CONTACT_FORBIDDEN。详情页其余按钮（resume.actions）照旧永不点击。
"""
from __future__ import annotations

import re

PAGES = ('chat', 'home', 'jobs', 'job_detail', 'search', 'resume', 'greeting', 'any')
USES = ('read', 'send')
PAGE_NAMES = {'chat': '沟通页', 'home': '首页', 'jobs': '职位列表页', 'job_detail': '职位详情页', 'search': '找人页', 'resume': '简历详情页', 'greeting': '打招呼语设置页', 'any': '猎聘页面'}
# 页面类型的确认依据：地址路径。
LANDMARKS = {'chat': {'path': '/im/showmsgnewpage'}, 'home': {'path': '/'}, 'jobs': {'path': '/job/showlistpage'}, 'job_detail': {'path': '/job/gethjobdetail'},
             'search': {'path': '/search/getConditionItem'}, 'resume': {'path': '/resume/showresumedetail'}, 'greeting': {'path': '/im/mycommonlanguage'}}
# 会话标识：行上 data-tlg-ext（URL 编码 JSON）里的 to_imid。
CHAT_ID_PATTERN = r'[0-9a-f]{32}'
# 公告排除：页面内嵌的 antd 提示条（首页常驻合规公告，文字含多处“违规”）；弹窗里的同类提示条不排除，风险词照常判定。
NOTICE = '.ant-alert.ant-alert-warning[role="alert"]:not([aria-modal]):not(.ant-modal *)'
# 11-29 审阅修复 A2：常驻公告按原文认，不按位置认。公告整块可见文字去掉所有空白后与下面某一条完全相同才跳过；同一位置换了别的文字，
# 就和别的提示位置一样查（有风险词即停，没有就按看不懂的提示暂停、只能管理员恢复）。
# 11-29 管理员让打开猎聘首页核对后登记的真实原文（末尾“知道了”是提示条上的按钮文字）。公告改版后系统会在首页按风险提示停下，届时对照首页更新这里。
HOME_NOTICE_TEXTS = ('为保障平台用户合法权益，猎聘对各类违法违规行为实行严格监控，严禁以任何形式发布、诱导刷单、诈骗、违规收费、博彩、招转培等违规业务信息。一经查实，将对相关账号予以封号处理；若企业未履行账号监管义务，其主体下相关企业账号亦将受到相应处置。相关规则详见《猎聘用户服务协议》《猎聘平台用户行为规范》《猎聘平台违规行为处理说明》，请各企业严格合规经营知道了',)
# 12-02 第 3b 批 Task 4：站内 antd 组件的类名前缀见过三种，开聊弹窗用哪一种没见过，三种都列上（合成，待核实）。
ANT_PREFIXES = ('ant', 'ant-teno', 'ant-im')
DIALOG_ROOTS = ('[role="dialog"]', '[aria-modal="true"]')


def _ant(pattern):
    return ', '.join(pattern.replace('{p}', p) for p in ANT_PREFIXES)


def _dialog(*inner):
    """弹窗里的 inner（永不点击的区域用：只在 closest／querySelector 里比对，不嵌套定位）。"""
    return ', '.join(root + ' ' + x for x in inner for root in DIALOG_ROOTS)


REGISTRY = {
    # ---- 沟通页：会话列表 ----
    'chat.list': {'selector': '.im-ui-contacts-wrap:not(.im-ui-list-loading)', 'page': 'chat', 'use': 'read', 'label': '沟通页会话列表（排除加载占位）', 'invariants': {'min': 1, 'max': 1}},
    'chat.row': {'selector': '.im-ui-contact-list-item[data-tlg-ext]', 'page': 'chat', 'use': 'read', 'click': True, 'label': '会话行（data-tlg-ext 含 to_imid 与来信未读标记 unread）', 'invariants': {'min': 1, 'attr': ('data-tlg-ext', r'to_imid'), 'within': 'chat.list'}},
    'chat.row_active': {'selector': '.im-ui-contact-list-item.active', 'page': 'chat', 'use': 'read', 'label': '当前选中的会话行', 'invariants': {}},
    'chat.row_name': {'selector': '.im-ui-contact-title-main', 'page': 'chat', 'use': 'read', 'label': '会话行里的收件人称呼', 'invariants': {'min': 1, 'within': 'chat.row'}},
    # 列表行上没有沟通职位：副标题像公司或职位，不能当岗位依据（沟通职位只在点开后的头部和系统提示里）。
    'chat.row_job': {'selector': '.im-ui-contact-title-sub', 'page': 'chat', 'use': 'read', 'label': '会话行副标题（不是沟通职位，不作岗位依据）', 'invariants': {}},
    'chat.row_time': {'selector': '.contact-time', 'page': 'chat', 'use': 'read', 'label': '会话行时间', 'invariants': {}},
    'chat.row_last': {'selector': '.im-ui-last-message', 'page': 'chat', 'use': 'read', 'label': '会话行最后一条消息', 'invariants': {}},
    'chat.row_unread': {'selector': 'sup.ant-scroll-number,.ant-badge-count', 'page': 'chat', 'use': 'read', 'label': '会话行来信未读徽标（合成，待核实；以 data-tlg-ext 的 unread 为准）', 'invariants': {}},
    'chat.row_read': {'selector': '.im-ui-last-message .im-ui-message-read-status', 'page': 'chat', 'use': 'read', 'label': '我方最后一条消息的对方已读状态（[已读]／[未读]）', 'invariants': {}},
    'chat.filter': {'selector': '.im-ui-lpt-pro-filter .ant-im-segmented-item-label', 'page': 'chat', 'use': 'read', 'label': '沟通列表标签栏', 'invariants': {}},
    'chat.filter_selected': {'selector': '.im-ui-lpt-pro-filter .ant-im-segmented-item-selected', 'page': 'chat', 'use': 'read', 'label': '沟通列表选中的标签', 'invariants': {}},
    # 12-01 任务 0：antd 分段控件，顺序 全部、新招呼、我发起的、我回复的、有简历；点“新招呼”读候选人主动打招呼的会话，点回“全部”（两次普通点击，不跳转）也让会话区回到未选中。12-02 第 3b 批 Task 6：有未对上的首聊记录时中间再点“我发起的”（其下行结构未采到，按同构处理，待核实）。
    'chat.tab': {'selector': '.im-ui-lpt-pro-filter label.ant-im-segmented-item', 'page': 'chat', 'use': 'read', 'click': True, 'label': '沟通列表标签（只点“新招呼”“我发起的”和“全部”）', 'invariants': {'max': 5}},
    # 12-01 任务 0（骨架 133219）：“新招呼”为空时列表区是 nest-result（暂无会话），“全部”的行仍在 DOM 里但不可见：只认可见的行和可见的空状态。右侧面板里的 ant-im-empty 不算。
    'chat.list_empty': {'selector': '.im-ui-contacts-wrap .nest-result, .im-ui-contacts-wrap .ant-im-empty', 'page': 'chat', 'use': 'read', 'label': '会话列表空状态（暂无会话）', 'invariants': {}},
    'chat.nav_dot': {'selector': '[data-bar="imchat"] i.dot', 'page': 'any', 'use': 'read', 'label': '顶部导航“沟通”的新消息点（带 hide 类时无新消息）', 'invariants': {}},
    # ---- 沟通页：点开后的会话区 ----
    'chat.container': {'selector': '.im-ui-chat-container', 'page': 'chat', 'use': 'send', 'label': '会话区（会话头部身份核验用）', 'invariants': {}},
    'chat.header': {'selector': '.im-ui-pro-chat-header', 'page': 'chat', 'use': 'send', 'label': '会话头部', 'invariants': {}},
    'chat.header_name': {'selector': '.im-ui-pro-chat-header .im-ui-pro-chat-header-name', 'page': 'chat', 'use': 'send', 'label': '会话头部的收件人称呼', 'invariants': {}},
    # 12-07 采集：头部基本信息里的城市、年龄、学历、工作年限（四段文字）。只在本机与首聊记录的资料摘要比对，分不清同姓的人时用。
    'chat.header_user_info': {'selector': '.im-ui-pro-chat-header .im-ui-pro-chat-header-user-info .im-ui-pro-chat-header-text', 'page': 'chat', 'use': 'read', 'label': '会话头部的城市、年龄、学历、工作年限', 'invariants': {}},
    'chat.header_job': {'selector': '.im-ui-pro-chat-header .im-ui-pro-chat-header-job-content a.im-ui-pro-chat-header-job-title > span', 'page': 'chat', 'use': 'send', 'label': '会话头部的沟通职位（以此为准）', 'invariants': {}},
    # 右侧面板 .im-ui-pro-slide 里也有“沟通职位:”字样（没点开会话时就在），读取限定在头部和消息列表内。
    'chat.system_job': {'selector': '.im-ui-chat-list .im-ui-system-tip:not(.format-time) > a', 'page': 'chat', 'use': 'read', 'label': '消息列表里“沟通职位：”系统提示的职位链接（核对用）', 'invariants': {}},
    'chat.side_panel': {'selector': '.im-ui-pro-slide', 'page': 'chat', 'use': 'read', 'label': '右侧面板（读取沟通职位时排除）', 'invariants': {}},
    'chat.message_list': {'selector': '.im-ui-chat-list .im-ui-msg-list-content', 'page': 'chat', 'use': 'read', 'label': '消息列表', 'invariants': {}},
    'chat.message': {'selector': '.im-ui-message-item', 'page': 'chat', 'use': 'read', 'label': '会话消息', 'invariants': {}},
    'chat.message_time': {'selector': '.im-ui-system-tip.format-time', 'page': 'chat', 'use': 'read', 'label': '消息时间', 'invariants': {}},
    'chat.message_body': {'selector': '.im-ui-message-item-body', 'page': 'chat', 'use': 'read', 'label': '消息气泡（带 im-ui-message-item-send 是我方；不带且带 -receive 或头像是对方：12-01 任务 0 合成，待核实；都不是为看不出方向）', 'invariants': {}},
    'chat.message_avatar': {'selector': '.userAvatar', 'page': 'chat', 'use': 'read', 'label': '气泡里的头像（不带 -send 的气泡有头像才算对方发来）', 'invariants': {}},
    'chat.message_out': {'selector': '.im-ui-message-item-body.im-ui-message-item-send', 'page': 'chat', 'use': 'read', 'label': '我方发出的消息', 'invariants': {}},
    'chat.message_in': {'selector': '.im-ui-message-item-body.im-ui-message-item-receive', 'page': 'chat', 'use': 'read', 'label': '对方发来的消息（类名合成，待核实；没有时以不带 -send 且有头像为准）', 'invariants': {}},
    'chat.message_text': {'selector': '.im-ui-txt-content .text', 'page': 'chat', 'use': 'read', 'label': '消息正文', 'invariants': {}},
    'chat.message_read': {'selector': '.im-ui-message-item .im-ui-message-read-status', 'page': 'chat', 'use': 'read', 'label': '单条消息的对方已读状态', 'invariants': {}},
    'chat.message_sending': {'selector': '.im-ui-message-item-loadingicon-send:not(.hide)', 'page': 'chat', 'use': 'read', 'label': '我方消息的发送中图标（不带 hide 即还没发完）', 'invariants': {}},
    'chat.message_readed': {'selector': '.im-ui-message-item .im-ui-message-item-opposite-readed', 'page': 'chat', 'use': 'read', 'label': '对方已读的单条消息状态', 'invariants': {}},
    'chat.actions': {'selector': '.im-ui-chat-input .chatwin-action .im-ui-action-button', 'page': 'chat', 'use': 'send', 'label': '会话工具栏按钮（索要简历、索要手机等；不点）', 'invariants': {}},
    # 12-01 第 3a 批 Task 5：工具栏“索要简历”按钮，只读是否唯一可点（liepin_requests.inspect）；人工阶段由管理员亲手点，系统不点击（不标 click）。
    'chat.ask_resume': {'selector': '.im-ui-chat-input .action-resume', 'page': 'chat', 'use': 'read', 'label': '索要简历按钮（唯一且可点才点；12-07 起自动阶段由系统点一次，点后加上 im-ui-action-button-disabled；只由 liepin_requests 自己核对后点，不进沟通页通用点击名单）', 'invariants': {'max': 1}},
    # 12-07 现场：点要简历按钮后弹出确认框（标题“确定向对方…简历吗？”，〔取消〕〔确定〕）。只由 liepin_requests 核对标题后点“确定”。
    'chat.ask_resume_confirm': {'selector': '.ant-im-modal-confirm', 'page': 'chat', 'use': 'read', 'label': '要简历的确认框（唯一、标题对得上才处理）', 'invariants': {'max': 1}},
    'chat.ask_resume_confirm_ok': {'selector': '.ant-im-modal-confirm .ant-im-modal-confirm-btns .ant-im-btn-primary', 'page': 'chat', 'use': 'read', 'label': '要简历确认框里的“确定”（唯一才点；只由 liepin_requests 点）', 'invariants': {'max': 1}},
    # 12-07 陈姓候选人现场：候选人发来的简历是消息正文后并列的一张附件卡片，每项一个图标和文字（“在线简历”“附件简历”）；只有对方消息里文字恰为“附件简历”的一项才算收到简历文件。
    # 点那一项弹出“附件预览”（.im-ui-preview-resume-attachment-modal-box，标题栏三个图标依次是下载、放大、关闭，正文是 iframe）。都只由 liepin_resume 当场核对后点，不进沟通页通用点击名单。
    'chat.attachment_card': {'selector': '.im-ui-send-attachment-card', 'page': 'chat', 'use': 'read', 'label': '消息里的附件卡片', 'invariants': {}},
    'chat.attachment_item': {'selector': '.im-ui-send-attachment-card .im-ui-send-attachment-card-info-item', 'page': 'chat', 'use': 'read', 'label': '附件卡片里的一项（文字恰为“附件简历”的才点，只由 liepin_resume 点）', 'invariants': {}},
    'chat.attachment_item_text': {'selector': '.im-ui-send-attachment-card-info-item-content', 'page': 'chat', 'use': 'read', 'label': '附件卡片一项的文字', 'invariants': {}},
    'chat.resume_preview': {'selector': '.im-ui-preview-resume-attachment-modal-box', 'page': 'chat', 'use': 'read', 'label': '附件预览弹窗（唯一才处理）', 'invariants': {'max': 1}},
    'chat.resume_preview_icon': {'selector': '.im-ui-preview-resume-attachment-modal-box .im-ui-preview-modal-title-box .ant-im-space-item', 'page': 'chat', 'use': 'read', 'label': '附件预览标题栏的图标（恰好三个：第一个下载、最后一个关闭；个数不对不点）', 'invariants': {}},
    'chat.editor': {'selector': '.im-ui-input-content textarea.im-ui-textarea', 'page': 'chat', 'use': 'send', 'click': True, 'label': '会话输入框（发送前必须唯一且为空）', 'invariants': {'max': 1}},
    'chat.send': {'selector': 'button.im-ui-basic-send-btn', 'page': 'chat', 'use': 'send', 'click': True, 'label': '发送按钮（无输入时 disabled；必须唯一）', 'invariants': {'max': 1}},
    # ---- 沟通页：永不点击（12-01 第 3a 批全局约束；写入、付费或泄露联系方式）----
    'chat.switch_job': {'selector': '.im-ui-pro-chat-header-job-content button', 'page': 'chat', 'use': 'send', 'forbidden': True, 'label': '会话头部沟通职位旁的“切换沟通职位”按钮（永不点击）', 'invariants': {}},
    'chat.ask_phone': {'selector': '.im-ui-chat-input .action-phone', 'page': 'chat', 'use': 'send', 'forbidden': True, 'label': '索要手机（永不点击）', 'invariants': {}},
    'chat.ask_wechat': {'selector': '.im-ui-chat-input .action-wechat', 'page': 'chat', 'use': 'send', 'forbidden': True, 'label': '索要微信（永不点击）', 'invariants': {}},
    'chat.super_chat': {'selector': '.im-ui-chat-input .action-item-wrap', 'page': 'chat', 'use': 'send', 'forbidden': True, 'label': '超级聊聊（付费，无专属类名，在带剩余次数角标的 action-item-wrap 里；永不点击）', 'invariants': {}},
    'chat.recommend': {'selector': '.im-ui-chat-input .action-recommend', 'page': 'chat', 'use': 'send', 'forbidden': True, 'label': '推荐职位（永不点击）', 'invariants': {}},
    'chat.upload': {'selector': '.im-ui-chat-input .im-ui-upload-container, .im-ui-chat-input input[type="file"]', 'page': 'chat', 'use': 'send', 'forbidden': True, 'label': '图片／文件上传（永不点击）', 'invariants': {}},
    # ---- 首页 ----
    'privileges.outreach': {'selector': '.data-rights .data-rights-item', 'page': 'home', 'use': 'read', 'label': '“我的权益”各项（两个 p：数字、名称；名称为“主动沟通”的一项是今日主动沟通次数）', 'invariants': {}},
    'privileges.detail_link': {'selector': 'a.go-detail-link', 'page': 'home', 'use': 'read', 'label': '“我的权益”详情链接', 'invariants': {}},
    # ---- 职位列表页 ----
    'jobs.row': {'selector': 'tr.ant-table-row[data-row-key]', 'page': 'jobs', 'use': 'read', 'label': '职位行（data-row-key 为职位标识）', 'invariants': {'attr': ('data-row-key', r'^\d+$')}},
    'jobs.title': {'selector': '.job-name a.name-link .name', 'page': 'jobs', 'use': 'read', 'label': '职位名', 'invariants': {'within': 'jobs.row'}},
    'jobs.place': {'selector': '.ellipsis-2', 'page': 'jobs', 'use': 'read', 'label': '职位地点部门说明', 'invariants': {}},
    # ---- 职位详情页（11-30 猎聘外联演练 Task 3；写法取自 11-30 骨架采集 /job/gethjobdetail，只读文字，刷新、编辑、更多操作永不点击）----
    'job_detail.root': {'selector': '.new-job-details .job-details-details', 'page': 'job_detail', 'use': 'read', 'label': '“职位详情”标签页的正文（画出来才读）', 'invariants': {'max': 1}},
    'job_detail.title': {'selector': '.job-details-header-main-title .hjob-title', 'page': 'job_detail', 'use': 'read', 'label': '页面头部的职位名', 'invariants': {'max': 1}},
    'job_detail.company': {'selector': '.job-details-header-main .job-details-header-main-subtitle', 'page': 'job_detail', 'use': 'read', 'label': '页面头部职位名下的企业名', 'invariants': {'max': 1}},
    'job_detail.item': {'selector': '.job-details-details .job-details-details-main > ul:not(.basic-requirements) > li', 'page': 'job_detail', 'use': 'read', 'label': '基本信息各项（标签加值；只取“工作地点”，薪资等不读）', 'invariants': {}},
    'job_detail.requirement': {'selector': '.job-details-details ul.basic-requirements > li', 'page': 'job_detail', 'use': 'read', 'label': '“职位要求”各项（工作年限、学历要求、统招、语言、行业）', 'invariants': {}},
    'job_detail.description': {'selector': '.job-details-details .job-description', 'page': 'job_detail', 'use': 'read', 'label': '“职位描述”正文', 'invariants': {'max': 1}},
    # ---- 找人页（11-30 猎聘外联演练 Task 5b；写法取自 11-30 骨架采集 /search/getConditionItem，124336）----
    # click=True 的条目是 liepin_search 允许点击或输入的全部目标（_act 前还要当场核对目标不在写入按钮、年龄、性别区域里）；其余只读或永不点击。
    'search.form': {'selector': '.search-resume-wrap-v3 .search-top-bar', 'page': 'search', 'use': 'read', 'label': '找人页条件区（画出来才填）', 'invariants': {'max': 1}},
    'search.keyword_mode': {'selector': '.search-auto-complete-box .switch-keyword-type', 'page': 'search', 'use': 'read', 'click': True, 'label': '关键词“包含全部／任意关键词”下拉', 'invariants': {'max': 1}},
    'search.keyword_mode_value': {'selector': '.search-auto-complete-box .switch-keyword-type .ant-select-selection-item', 'page': 'search', 'use': 'read', 'label': '关键词方式当前值', 'invariants': {}},
    'search.keyword': {'selector': '.search-auto-complete-box .auto-input-wrap-v3 input.ant-select-selection-search-input', 'page': 'search', 'use': 'read', 'click': True, 'label': '关键词输入框', 'invariants': {'max': 1}},
    'search.submit': {'selector': '.search-auto-complete-box button.search-btn', 'page': 'search', 'use': 'read', 'click': True, 'label': '“搜索”按钮', 'invariants': {'max': 1}},
    'search.title_box': {'selector': '.job-comp-condition .auto-select-job-shadow-box', 'page': 'search', 'use': 'read', 'label': '职位名称条件框', 'invariants': {'max': 1}},
    'search.company_box': {'selector': '.job-comp-condition .auto-select-comp-shadow-box', 'page': 'search', 'use': 'read', 'label': '公司名称条件框', 'invariants': {'max': 1}},
    'search.box_input': {'selector': '.auto-select-base input.ant-select-selection-search-input', 'page': 'search', 'use': 'read', 'click': True, 'label': '职位名称／公司名称输入框（在条件框内）', 'invariants': {}},
    'search.box_scope': {'selector': '.switch-type', 'page': 'search', 'use': 'read', 'click': True, 'label': '职位名称／公司名称“全部／目前／过往”下拉（在条件框内）', 'invariants': {}},
    'search.box_scope_value': {'selector': '.switch-type .ant-select-selection-item', 'page': 'search', 'use': 'read', 'label': '“全部／目前／过往”当前值', 'invariants': {}},
    'search.box_submit': {'selector': '.shadow-box-submit-btn', 'page': 'search', 'use': 'read', 'click': True, 'label': '条件框里的确定按钮', 'invariants': {}},
    'search.dropdown_option': {'selector': '.ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option', 'page': 'search', 'use': 'read', 'click': True, 'label': '展开的下拉选项（antd 弹出层；合成，待核实）', 'invariants': {}},
    'search.city': {'selector': '.search-filter .sfilter-city', 'page': 'search', 'use': 'read', 'label': '城市条件行（第一行是目前城市，第二行是期望城市）', 'invariants': {}},
    'search.years': {'selector': '.search-filter .sfilter-work-year', 'page': 'search', 'use': 'read', 'label': '工作年限条件行', 'invariants': {'max': 1}},
    'search.education': {'selector': '.search-filter .sfilter-edu .tag-label-group', 'page': 'search', 'use': 'read', 'label': '教育经历选项组', 'invariants': {'max': 1}},
    'search.school': {'selector': '.search-filter .sfilter-additional', 'page': 'search', 'use': 'read', 'label': '院校要求条件行', 'invariants': {'max': 1}},
    'search.enrollment': {'selector': '.sfilter-edu .edu-tz-select', 'page': 'search', 'use': 'read', 'click': True, 'label': '教育经历行里的“统招要求”下拉', 'invariants': {'max': 1}},
    'search.enrollment_value': {'selector': '.sfilter-edu .edu-tz-select .ant-select-selection-item', 'page': 'search', 'use': 'read', 'label': '“统招要求”当前值', 'invariants': {}},
    'search.tag': {'selector': 'label.tag-item', 'page': 'search', 'use': 'read', 'click': True, 'label': '条件选项（城市、年限、学历；在条件行内）', 'invariants': {}},
    'search.years_custom_input': {'selector': '.year-custom-box input.interval-input', 'page': 'search', 'use': 'read', 'click': True, 'label': '工作年限自定义的两个输入框', 'invariants': {}},
    'search.years_custom_submit': {'selector': '.year-custom-box .shadow-box-submit-btn', 'page': 'search', 'use': 'read', 'click': True, 'label': '工作年限自定义的确定按钮', 'invariants': {'max': 1}},
    'search.other_item': {'selector': '.sfilter-other-condition .search-item', 'page': 'search', 'use': 'read', 'label': '其他条件行（年龄、活跃度、性别、跳槽频率；按行标题认）', 'invariants': {}},
    'search.item_title': {'selector': '.search-item-title', 'page': 'search', 'use': 'read', 'label': '条件行标题', 'invariants': {}},
    'search.item_select': {'selector': '.sfilter-other-select', 'page': 'search', 'use': 'read', 'click': True, 'label': '其他条件行里的下拉（活跃度；读选项时还有跳槽频率）', 'invariants': {}},
    'search.item_select_value': {'selector': '.sfilter-other-select .ant-select-selection-item', 'page': 'search', 'use': 'read', 'label': '其他条件行下拉的当前值', 'invariants': {}},
    'search.age': {'selector': '.sfilter-other-condition .age-box', 'page': 'search', 'use': 'read', 'label': '年龄条件（永不使用）', 'invariants': {}},
    'search.gender': {'selector': '.sexSelectStyle', 'page': 'search', 'use': 'read', 'label': '性别条件（永不使用）', 'invariants': {}},
    'search.chips': {'selector': '.search-suck-quick-filter .swiper-slide label', 'page': 'search', 'use': 'read', 'label': '已选条件标签（带 ×）', 'invariants': {}},
    'search.clear': {'selector': '.search-filter .search-clear', 'page': 'search', 'use': 'read', 'click': True, 'label': '条件区“清空”（只在打开时有上次留下的条件时点）', 'invariants': {'max': 1}},
    'search.save_condition': {'selector': '.search-resume-wrap-v3 form.ant-form > div > div > button.ant-btn-link', 'page': 'search', 'use': 'send', 'label': '“保存条件”（写入，永不点击）', 'invariants': {}},
    'search.hide_viewed': {'selector': '.result-list-bar label.hide-view-checkbox', 'page': 'search', 'use': 'read', 'click': True, 'label': '“隐藏已查看”勾选框', 'invariants': {'max': 1}},
    'search.hide_chat': {'selector': '.result-list-bar label.hide-chat-checkbox', 'page': 'search', 'use': 'read', 'click': True, 'label': '“隐藏已沟通”勾选框', 'invariants': {'max': 1}},
    'search.checked': {'selector': '.ant-checkbox-wrapper-checked', 'page': 'search', 'use': 'read', 'label': '勾选框已勾上（antd 类名，合成，待核实）', 'invariants': {}},
    'search.sticky_top': {'selector': '.suck-top-box', 'page': 'search', 'use': 'read', 'label': '页面往下滚后吸顶的搜索栏（12-01 现场：会压住结果工具栏）', 'invariants': {}},
    'search.loading': {'selector': '.ant-spin-nested-loading .ant-spin-spinning, .ant-spin-container.ant-spin-blur', 'page': 'search', 'use': 'read', 'label': '结果区正在加载（antd 转圈遮罩；12-01 现场：勾选后加载期间点击被挡）', 'invariants': {}},
    'search.total': {'selector': '.result-list-bar .resume-num', 'page': 'search', 'use': 'read', 'label': '“共 N 位人选”', 'invariants': {'max': 1}},
    'search.card': {'selector': 'table.new-resume-card tr[data-tlg-ext]', 'page': 'search', 'use': 'read', 'label': '结果卡片行（类名 r-<标识>，data-tlg-ext 为 URL 编码 JSON）', 'invariants': {}},
    'search.card_personal': {'selector': '.new-resume-personal', 'page': 'search', 'use': 'read', 'label': '卡片个人信息块（其后的兄弟块是近期经历）', 'invariants': {}},
    'search.card_name': {'selector': '.new-resume-personal-name', 'page': 'search', 'use': 'read', 'click': True, 'label': '卡片上的脱敏姓名（点它在新标签页打开简历详情）', 'invariants': {}},
    'search.card_name_text': {'selector': '.new-resume-personal-name em', 'page': 'search', 'use': 'read', 'label': '卡片脱敏姓名文字', 'invariants': {}},
    'search.card_detail': {'selector': '.new-resume-personal-detail', 'page': 'search', 'use': 'read', 'label': '卡片年龄、年限、学历、城市', 'invariants': {}},
    'search.card_expect': {'selector': '.new-resume-personal-expect', 'page': 'search', 'use': 'read', 'label': '卡片求职期望', 'invariants': {}},
    'search.card_status': {'selector': '.new-resume-status', 'page': 'search', 'use': 'read', 'label': '卡片在线／活跃状态', 'invariants': {}},
    'search.card_bottom': {'selector': '.card-bottom', 'page': 'search', 'use': 'read', 'label': '卡片底部按钮区（读经历时排除）', 'invariants': {}},
    'search.card_button': {'selector': '.card-bottom-right button', 'page': 'search', 'use': 'send', 'label': '卡片“立即沟通”按钮（写入，永不点击；只读文字判断能否联系）', 'invariants': {}},
    'search.card_check': {'selector': '.card-resume-check', 'page': 'search', 'use': 'send', 'label': '卡片勾选框（批量操作用，永不点击）', 'invariants': {}},
    'search.batch': {'selector': '.result-list-bar button.view-all, .result-list-bar .download-checkbox, .recall-reward-badge, .result-list-bar-left > label.ant-checkbox-wrapper:not(.hide-view-checkbox):not(.hide-chat-checkbox), .quick-search-box li.job', 'page': 'search', 'use': 'send', 'label': '全选、批量查看、隐藏已获取联系方式、奖励角标、正在发布职位快捷条件（永不点击）', 'invariants': {}},
    # ---- 简历详情页（新标签页打开；写法取自 11-30 骨架采集 /resume/showresumedetail/，124336）----
    'resume.root': {'selector': '.resume-detail-basic-info', 'page': 'resume', 'use': 'read', 'label': '简历头部（画出来才读）', 'invariants': {'max': 1}},
    'resume.basic': {'selector': '.resume-detail-basic-info .basic-cont .sep-info', 'page': 'resume', 'use': 'read', 'label': '头部的年限、学历、城市等（不读姓名、联系方式块）', 'invariants': {}},
    'resume.section': {'selector': '.resume-detail-job-expectancy-info-wrap, .resume-detail-template:not(.resume-detail-mismatch-tpl)', 'page': 'resume', 'use': 'read', 'label': '求职意向、工作经历、教育经历、语言、自我评价', 'invariants': {}},
    'resume.skip': {'selector': '.no-authorization-wrap', 'page': 'resume', 'use': 'read', 'label': '附件简历区（不读）', 'invariants': {}},
    'resume.actions': {'selector': '.resume-detail-operation-wrap button, .resume-operation-affixed-wrap button, .fudai-entry-wrap, .c-add-btn, .mismatch-btn, .attachment-btn, .ant-teno-btn, .connect-box', 'page': 'resume',
                       'use': 'send', 'label': '立即沟通、超级聊聊、推荐职位、查看联系方式、收藏、转发、索要附件等（写入或付费，永不点击）', 'invariants': {}},
    # ---- 开聊弹窗与推荐窗（12-02 第 3b 批 Task 4；简历详情页点“立即沟通”之后。全部合成自 11-28 视频，待核实：没有采到真实 DOM，按 antd 弹窗、下拉、单选的惯例写，
    # 类名前缀按站内见过的三种都列上；可点的条目只经 liepin_contact 点，点之前按弹窗标题和文字全等当场核对；forbidden 的条目永不点击）----
    'contact.start': {'selector': '.resume-detail-operation-wrap button.chat-btn', 'page': 'resume', 'use': 'send', 'click': True, 'label': '详情页开聊按钮（文字全等于 CONTACT_START 才点；已变成 CONTACT_CONTINUE 永不点击）', 'invariants': {'max': 1}},
    'contact.title': {'selector': _ant('.{p}-modal-title'), 'page': 'resume', 'use': 'read', 'label': '弹窗标题（按它认是开聊弹窗、推荐窗还是别的弹窗）', 'invariants': {}},
    'contact.close': {'selector': _ant('.{p}-modal-close'), 'page': 'resume', 'use': 'read', 'click': True, 'label': '开聊弹窗、推荐窗右上角的关闭 ×（先按标题认出弹窗才点）', 'invariants': {}},
    'contact.job_select': {'selector': _ant('.{p}-select-selector'), 'page': 'resume', 'use': 'send', 'click': True, 'label': '开聊弹窗里的“开聊职位”下拉', 'invariants': {'max': 1}},
    'contact.job_value': {'selector': _ant('.{p}-select-selection-item'), 'page': 'resume', 'use': 'send', 'label': '“开聊职位”下拉当前显示的职位（发送前核对）', 'invariants': {'max': 1}},
    'contact.dropdown': {'selector': _ant('.{p}-select-dropdown:not(.{p}-select-dropdown-hidden)'), 'page': 'resume', 'use': 'read', 'label': '展开的“开聊职位”下拉弹出层', 'invariants': {}},
    # 12-20 issue #46：下拉是 antd 虚拟列表，只渲染可视区域里的约 7 项；滚动它才渲染后面的。只悬停后用滚轮滚，不点。
    'contact.job_list': {'selector': _ant('.{p}-select-dropdown:not(.{p}-select-dropdown-hidden) .rc-virtual-list-holder'), 'page': 'resume', 'use': 'read', 'label': '展开的“开聊职位”下拉里可滚动的选项列表', 'invariants': {'max': 1}},
    'contact.job_option': {'selector': _ant('.{p}-select-item-option'), 'page': 'resume', 'use': 'send', 'click': True, 'label': '“开聊职位”下拉里的职位选项（只点与岗位绑定职位一致的那一项）', 'invariants': {}},
    # 12-03 按 12-02 采到的真实开聊弹窗改写（原来是按 antd 惯例合成的单选框与底部栏）：打招呼语是 .hpublic-message-select-box-new 里的 div.li-item，
    # 选中的带 li-select-active、文字在 p.lang-text；“立即开聊”在弹窗正文的 .btn-bar 里（button.btn-ok），没有 modal-footer。
    'contact.greeting': {'selector': '.hpublic-message-select-box-new .li-item', 'page': 'resume', 'use': 'send', 'click': True, 'label': '开聊弹窗里的打招呼语选项（只点原文与岗位记录全等的那一条）', 'invariants': {}},
    'contact.submit': {'selector': '.btn-bar button.btn-ok', 'page': 'resume', 'use': 'send', 'click': True, 'label': '开聊弹窗里的开聊按钮（标题是开聊弹窗、文字全等于 CONTACT_SUBMIT、职位与打招呼语核对一致才点）', 'invariants': {}},
    'contact.free_chat': {'selector': _dialog('button:not(' + '):not('.join(_ant('.{p}-modal-close').split(', ')) + ')'), 'page': 'resume', 'use': 'send', 'forbidden': True,
                          'label': '弹窗里关闭 × 以外的按钮：推荐窗的“免费开聊 N/N”等（群发，永不点击；开聊弹窗的开聊按钮另按标题与文字全等放行）', 'invariants': {}},
    'contact.recommend_check': {'selector': _dialog(*_ant('.{p}-checkbox-wrapper').split(', '), *_ant('.{p}-checkbox').split(', ')), 'page': 'resume', 'use': 'send', 'forbidden': True, 'label': '推荐窗里的全选与各候选人勾选框（永不点击）', 'invariants': {}},
    'contact.no_remind': {'selector': _dialog('input[type="checkbox"]'), 'page': 'resume', 'use': 'send', 'forbidden': True, 'label': '推荐窗的“七天内不再提示”等原生勾选框（永不点击）', 'invariants': {}},
    'contact.edit_greeting': {'selector': _dialog('a'), 'page': 'resume', 'use': 'send', 'forbidden': True, 'label': '弹窗里的链接：“修改打招呼语”等（永不点击）', 'invariants': {}},
    'contact.post_job': {'selector': _ant('.{p}-select-dropdown a'), 'page': 'resume', 'use': 'send', 'forbidden': True, 'label': '下拉末尾的“没有合适职位去发职位”链接（永不点击）', 'invariants': {}},
    # ---- 促销弹窗（简历详情页打开时出现的优惠券弹窗；骨架没采到弹窗结构，按 antd 弹窗合成，待核实）----
    'promo.close': {'selector': '.ant-modal-close', 'page': 'any', 'use': 'read', 'click': True, 'label': '促销弹窗右上角的关闭 ×（只点它，不点“立即抢”）', 'invariants': {}},
    # ---- 打招呼语设置页（https://h.liepin.com/im/mycommonlanguage?sayhi=true；写法取自 11-30 骨架采集 124542、124559）----
    'greeting.tab': {'selector': '.call-worlds-wrap .tabs-wrap .tabs .tab', 'page': 'greeting', 'use': 'read', 'click': True, 'label': '分类标签（中性、急切、轻松、自定义、按职位设置；只点“按职位设置”）', 'invariants': {}},
    'greeting.section': {'selector': '.call-worlds-wrap .comm-lang-section', 'page': 'greeting', 'use': 'read', 'label': '通用打招呼语各条', 'invariants': {}},
    'greeting.radio': {'selector': '.call-worlds-wrap .text-radio', 'page': 'greeting', 'use': 'send', 'label': '打招呼语单选（改设置，永不点击）', 'invariants': {}},
    'greeting.selected': {'selector': '.text-radio-active', 'page': 'greeting', 'use': 'read', 'label': '选中的单选（在一条打招呼语内）', 'invariants': {}},
    'greeting.text': {'selector': '.lang-show-left .text', 'page': 'greeting', 'use': 'read', 'label': '一条打招呼语的原文', 'invariants': {}},
    'greeting.by_job': {'selector': '.call-worlds-wrap .by-position-setting', 'page': 'greeting', 'use': 'read', 'label': '“按职位设置”内容区', 'invariants': {'max': 1}},
    'greeting.by_job_item': {'selector': '.by-position-setting-item', 'page': 'greeting', 'use': 'read', 'label': '按职位设置的一条（合成：采样时为空，结构待核实）', 'invariants': {}},
    'greeting.by_job_title': {'selector': '.by-position-setting-item-title', 'page': 'greeting', 'use': 'read', 'label': '按职位设置一条里的职位名（合成，待核实）', 'invariants': {}},
    'greeting.by_job_text': {'selector': '.by-position-setting-item-content', 'page': 'greeting', 'use': 'read', 'label': '按职位设置一条里的打招呼语（合成，待核实）', 'invariants': {}},
    'greeting.write': {'selector': '.call-worlds-wrap .setting-icon, .by-position-setting-add-btn, .by-position-setting button', 'page': 'greeting', 'use': 'send', 'label': '设置、新增、保存（改设置，永不点击）', 'invariants': {}},
    # ---- 区域（风险提示、弹窗识别用）----
    'areas.notice': {'selector': NOTICE, 'page': 'any', 'use': 'read', 'label': '页面内嵌的常驻公告的位置（首页上文字与 HOME_NOTICE_TEXTS 完全相同时，风险提示与记录器才排除）', 'invariants': {}},
    'areas.candidate': {'selector': '.im-ui-contacts-wrap,.im-ui-chat-container,.im-ui-pro-slide', 'page': 'any', 'use': 'read', 'label': '候选人区域（风险提示排除）', 'invariants': {}},
    'areas.dialogs': {'selector': '[aria-modal="true"],[role="dialog"]', 'page': 'any', 'use': 'read', 'label': '模态弹窗（看不懂的弹窗按页面级问题暂停）', 'invariants': {}},
    'areas.dialog_title': {'selector': '.ant-modal-title', 'page': 'any', 'use': 'read', 'label': '弹窗标题（只取 antd 弹窗标题，不取正文：标题会进暂停原因和待办）', 'invariants': {}},
}
for _entry in REGISTRY.values(): _entry['never_replace'] = True
CHAT_FORBIDDEN = ','.join(e['selector'] for e in REGISTRY.values() if e.get('forbidden') and e['page'] == 'chat')
# 沟通页点击目标的文字里出现这些词就不点（界面用词，不是岗位词）。“索要简历”另由第 3a 批索要简历的人工阶段处理，这里不列。
CHAT_NEVER_CLICK_WORDS = ('超级聊聊', '索要手机', '索要微信', '推荐职位', '立即沟通', '切换')
# ---- 开聊弹窗的固定界面用词（12-02 第 3b 批 Task 4；来自 11-28 视频）。文字比较一律全等（去空白与不可见字符之后）----
CONTACT_START, CONTACT_CONTINUE, CONTACT_SUBMIT = '立即沟通', '继续沟通', '立即开聊'
CONTACT_DIALOG_TITLE = '请选择职位开聊'
CONTACT_RECOMMEND_TITLE_PART = '发送打招呼语'
# 推荐窗标题是“已向<称呼>发送打招呼语”：要以这两个字开头、中间至少一个字，才认作推荐窗（fix round 1：不按子串认，免得关错别的弹窗）。
CONTACT_RECOMMEND_TITLE_HEAD = '已向'
CONTACT_SENT_TOAST = '已向候选人发出消息'
# 开聊流程里点击目标（关闭 ×、下拉、职位选项）的文字出现这些词就不点；开聊按钮、打招呼语单选另按文字全等核对。
CONTACT_NEVER_CLICK_WORDS = ('继续沟通', '免费开聊', '全选', '不再提示', '修改打招呼语', '去发职位', '超级聊聊', '推荐职位', '索要附件', '查看联系方式', '批量查看')
# 永不点击的区域：forbidden 的 contact.* 条目。
CONTACT_FORBIDDEN = ','.join(e['selector'] for n, e in REGISTRY.items() if e.get('forbidden') and n.startswith('contact.'))
ENTRIES = REGISTRY
TOKEN = re.compile(r'@@([a-z_]+\.[a-z_]+)@@')


def selector(name):
    return REGISTRY[name]['selector']


def replaceable(name):
    """猎聘不做自动定位替换：恒为 False（名字不在登记表里报错）。"""
    return not REGISTRY[name]['never_replace']


def inject(js):
    """把脚本里的 @@名字@@ 换成登记的定位写法；名字不在登记表里直接报错。"""
    return TOKEN.sub(lambda m: selector(m.group(1)), js)
