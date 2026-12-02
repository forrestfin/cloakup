# 猎聘页面夹具（2026-11-29 只读采样）

来源：本机 CloakBrowser（`profiles/liepin-trial`，已登录的猎头端账号），2026-11-29 09:26–09:29 上海时间。全程整页跳转 6 次，只点开过一条“对方已读、没有未读来信”的会话（`data-tlg-ext.unread=false`，无 `sup`），其余只读 DOM。
采样脚本在页面里先打码再导出：文本只保留固定界面用词，其余汉字/字母换成“某”、数字换成 9；属性值按字符类别打码，`data-tlg-ext` 这类 URL 编码 JSON 只保留键名。**候选人数据没有落盘。**
本目录的夹具由打码骨架改写而来：结构、类名、属性名照抄；所有人名、公司、职位、消息文字、编号都是虚构的。标“合成”的夹具没有在真实页面上见到，按已知的同类结构推测，相关逻辑实现时视为待核实。

| 夹具 | 来源页面 | 真实/合成 |
|---|---|---|
| `home_notice.html` | 首页 `https://h.liepin.com/`：常驻合规公告 + “我的权益”数据块 | 真实结构 |
| `chat_list.html` | 沟通页 `https://h.liepin.com/im/showmsgnewpage` 会话列表 | 前三行真实结构；“有未读来信”行、“非候选人”行为合成 |
| `chat_read.html` | 沟通页点开一条会话后的会话区（头部、消息、工具栏、输入框） | 真实结构 |
| `jobs.html` | 职位列表 `https://h.liepin.com/job/showlistpage` | 真实结构 |
| `login.html` | 登录页 | 合成（未退出登录采样） |
| `risk_dialog.html` | 含“违规”的模态弹窗 | 合成（测试用；真实风控弹窗字样尚未见到） |
| `job_detail.html` | 职位详情 `https://h.liepin.com/job/gethjobdetail?...&tab1=Details`（11-30 骨架采集，外联演练 Task 3） | 真实结构（类名、层次照抄骨架；li 内标签与值的先后顺序骨架里看不出，按“标签：<span>值</span>”写）；文字虚构 |
| `search.html` | 找人页 `https://h.liepin.com/search/getConditionItem`（11-30 骨架采集 124336，外联演练 Task 5b） | 真实结构（条件区、结果工具栏、卡片行层次和类名照抄骨架）；文字虚构。卡片 `data-tlg-ext` 里的 `res_id_encode`／`resIdEncode` 键为合成（骨架只留属性名）；第 3 张卡片的“继续沟通”、antd 下拉弹出层（测试里按点击插入）为合成 |
| `resume.html` | 简历详情 `https://h.liepin.com/resume/showresumedetail/?...res_id_encode=...`（新标签页，骨架 124336） | 真实结构；文字虚构。“立即开聊”按钮为合成（用来检查永不点击）。促销弹窗（测试里插在 `<!--PROMO-->` 处）为合成：骨架没采到弹窗（123756 深度 14），按摸底描述“金领券低至3.4折 立即抢!”加右上角关闭 × 做成 antd 弹窗 |
| `greetings.html` | 打招呼语设置 `https://h.liepin.com/im/mycommonlanguage?sayhi=true`，通用列表（骨架 124542） | 真实结构；文字虚构（选中项文字照摸底记录） |
| `chat_inbound.html` | 沟通页点开一条候选人先来信的会话（12-01 第 3a 批 Task 2；由 `chat_read.html` 改写，消息区结构取自 12-01 骨架 111150：我方气泡带 `svg.im-ui-message-item-loadingicon-send.hide` 与已读状态） | 我方气泡为真实结构；**候选人来信气泡为合成，待核实**（任务 0 未见到来信，按“我方气泡去掉 `im-ui-message-item-send`、`im-ui-txt` 不带 `send`、没有已读状态与发送中图标，保留头像 `.userAvatar`”写；不带 `-send` 又没有头像的气泡判为看不出方向）；文末 `<!--NEW-->` 供测试插入新消息 |
| `chat_greeting_tab.html` | 沟通页切到“新招呼”标签（12-01 任务 0，骨架 133219） | 标签选中态、第一个 `.im-ui-contacts-wrap` 里的空状态 `nest-result`（“暂无会话”）为真实结构；“全部”的行留在第二个列表里不可见——**怎么隐藏的骨架里看不出，这里用 `display: none` 合成，待核实**；有行时的样子（测试在 `<!--GREETING_ROWS-->` 处插入与“全部”同构的行）为合成，待核实 |
| （无单独文件）“我发起的”标签 | 测试里由 `tests/test_liepin_chat.py::initiated_rows` 从 `chat_greeting_tab.html` 改写：选中态换到第三个标签、可见的行与其他标签同构（12-02 第 3b 批 Task 6） | **合成，待核实**：没有采到“我发起的”下的真实行结构、行上时间写法；会话头部称呼、消息时间提示（`.im-ui-system-tip.format-time`）在系统发起会话里的写法也待核实 |
| `greetings_by_job.html`、`greetings_by_job_empty.html` | 同页“按职位设置”标签（骨架 124559，采样时为空） | 空的那份是真实结构；有条目的那份条目结构（`.by-position-setting-item`、`-title`、`-content`）为合成，待核实 |

## 结构记录

**沟通页**
- 页面上有两个 `.im-ui-contacts-wrap`：一个是加载占位 `.im-ui-contacts-wrap.im-ui-list-loading`（含 `.ant-im-spin`），另一个是真列表。列表选择器用 `.im-ui-contacts-wrap:not(.im-ui-list-loading)`；刚跳转后列表要几秒才出现。
- 会话行：`.im-ui-contact-list-item`（外层 `.im-ui-contact-info`）；当前选中的行多一个类 `active`。
- **会话标识**：行上 `data-tlg-ext` 是 URL 编码 JSON：`{"unread": <bool>, "to_imid": "<32 位十六进制>"}`。`to_imid` 定为 `chat_id`，`CHAT_ID_PATTERN = r'[0-9a-f]{32}'`。`unread` 是来信未读标记，真实页面上是 JSON 布尔值（采样时直接读取得到 `False`；打码导出里显示成带引号只是打码造成的）。
- 行内：收件人 `.im-ui-contact-title-main`（`title` 属性同文字）；副标题 `.im-ui-contact-title-sub`（采样中 4–9 个字，像公司或职位，**不是**“沟通职位”）；时间 `.contact-time`；最后一条消息 `.im-ui-last-message`，其中 `.im-ui-message-read-status` 文字为 `[已读]` 或 `[未读]`——这是**我方最后一条消息**的对方已读状态。
- 头像外层固定有 `.ant-im-badge`，不能据此判断未读；未读来信时按站内同类徽标推测会出现 `sup.ant-scroll-number`/`.ant-badge-count`（合成），以 `data-tlg-ext.unread` 为准。
- 标签栏：`.im-ui-lpt-pro-filter .ant-im-segmented-item-label`：全部／新招呼／我发起的／我回复的／有简历…；选中项 `.ant-im-segmented-item-selected`。
- 顶部导航“沟通”链接内 `i.dot`（`hide` 时无新消息）。
- 采样账号当时共 3 条会话，全是我方发起。

**会话区（点开后）**
- 容器 `.im-ui-chat-container`；头部 `.im-ui-pro-chat-header`：姓名 `.im-ui-pro-chat-header-name`；其后若干 `.im-ui-pro-chat-header-text`（活跃状态 `.im-ui-pro-chat-header-active-state`、当前职位/公司、`.im-ui-pro-chat-header-user-info` 内性别/年龄/学历/年限等，以 `.im-ui-pro-chat-header-split` 分隔）；头部右侧按钮“简历…”。
- **沟通职位**（两处，取头部为准，系统提示作核对）：
  1. 头部 `.im-ui-pro-chat-header-ext-content .im-ui-pro-chat-header-job-content`：`label` 文字“沟通职位:”，职位名在 `a.im-ui-pro-chat-header-job-title > span`。
  2. 消息列表第一条系统提示 `.im-ui-system-tip`，文字“沟通职位：”后接 `a`（`href` 指向 `/job/gethjobdetail`，`data-tlg-ext` JSON 含 `all_text`/`blue_text`/`message_id`/`type`）；职位名取 `a` 的文字。
  - 注意：右侧面板 `.im-ui-pro-slide` 里也有“沟通职位:”字样，**没点开会话时就存在**，读取必须限定在 `.im-ui-pro-chat-header` 和消息列表内。
- 消息列表 `.im-ui-chat-list .im-ui-msg-list-content`；每条 `.im-ui-message-item`；时间 `.im-ui-system-tip.format-time`；正文体 `.im-ui-message-item-body`，我方发出的带 `.im-ui-message-item-send`（另有 `.im-ui-txt.send`），对方的推测为 `-receive`（未见到，合成）；文字 `.im-ui-txt-content .text`。
- **单条已读**：该条消息自身内 `.im-ui-message-read-status`，已读时文字“已读”并带类 `im-ui-message-item-opposite-readed`。
- 消息上没有平台消息编号（只有系统提示链接的 `message_id`），`platform_id` 取空，按 BOSS 同样用内容哈希生成 `external_id`。
- 工具栏 `.im-ui-chat-input .chatwin-action`：`.im-ui-action-button`，标题 `.im-ui-action-button-title`：索要简历（`.action-resume`）、索要手机、索要微信（`.action-wechat`）、超级聊聊。输入框 `.im-ui-input-content textarea`；发送按钮 `button.im-ui-basic-send-btn`（无输入时 `disabled`）。本批只登记，不点击。

**首页**
- 常驻合规公告：`section > div.ant-alert.ant-alert-warning[role="alert"]`（`data-show` 属性），文字含多处“违规”。外层 section 类名是哈希（如 `_40231g1aSC`），不可用。公告排除选择器定为 `.ant-alert.ant-alert-warning[role="alert"]:not([aria-modal]):not(.ant-modal *)`，即页面内嵌的 antd 提示条；弹窗类（`.ant-modal`、`[role="dialog"]`、`[aria-modal="true"]`）里的风险词照常判定。
- “我的权益”数据块：`.data-section` 内 `.data-rights .data-rights-item`，每项两个 `p`：第一个是数字，第二个是名称；名称为“主动沟通”的那一项即今日主动沟通**剩余**次数（采样为两位数；“剩余”还是“已用”待第 3 批对照 `https://h.liepin.com/profile/myRight` 核实）。旁边链接 `a.go-detail-link` 指向 `/profile/myRight`。额度直接从首页读，不额外跳转。

**职位列表**
- antd 表格：`tr.ant-table-row[data-row-key]`，`data-row-key` 为 8 位数字，定为职位标识 `encrypt_id`；职位名 `.job-name a.name-link .name`（`a` 的 `title` 同文字）；第三列 `.ellipsis-2`（地点/部门说明）；列表页默认显示正在发布的职位（底部按钮“…正在发布职位”）。

**未见到、按待核实处理**
- 登录页：按设计文档，掉登录会跳到 `/account/login`（或 `passport.liepin.com`）；被挤下线的提示文字未见到——出现看不懂的模态弹窗时按 `unknown_dialog` 页面级暂停。
- 非候选人（其他猎头）会话：采样时没有。会话行上**没有**沟通职位（任何会话都没有），列表级无法区分候选人与其他猎头；沟通职位只在点开后的系统提示里。合成夹具里的“非候选人”行与普通行同构，只是点开后没有“沟通职位”系统提示。处理规则见第 2 批 Task 7 的裁定：列表行不导入（行文字不含岗位名），点开后没有沟通职位就按身份未核实放下。

**找人页、简历详情、打招呼语（11-30 外联演练 Task 5b）**
- 找人页条件区：关键词方式下拉 `.switch-keyword-type`、关键词输入 `.auto-input-wrap-v3`、`button.search-btn`；职位名称／公司名称在 `.auto-select-job-shadow-box`／`.auto-select-comp-shadow-box`，各有输入、`.switch-type`（全部／目前／过往）和 `.shadow-box-submit-btn`。
- `.search-filter` 下：两行 `.sfilter-city`（目前、期望城市，常用城市 `label.tag-item`，其他城市要开弹层，本批不用）、`.sfilter-work-year`（7 个选项，含自定义 `.year-custom-box` 两个输入框）、`.sfilter-edu`（7 个选项，统招下拉 `.edu-tz-select`）、`.sfilter-additional`（院校）、行业与当前职位（联想选择）、`.sfilter-other-condition`（年龄 `.age-box`、活跃度、性别 `.sexSelectStyle`、跳槽频率；按行标题认）。行标题文字骨架里没有，夹具按摸底记录写。
- 已选条件标签在 `form` 里 `.search-suck-quick-filter`，旁边的 `button.ant-btn-link` 是“保存条件”（写入，永不点击）。
- 结果工具栏 `.result-list-bar`：全选、批量查看 `button.view-all`、`.hide-view-checkbox`、`.hide-chat-checkbox`、`.download-checkbox`、“共 N 位人选” `.resume-num`。勾上时的类名（`ant-checkbox-wrapper-checked`）是 antd 惯例，未在骨架里见到。
- 卡片：`table.new-resume-card tr[data-tlg-ext]`，行类名 `r-<标识>`；姓名 `.new-resume-personal-name em`；`.new-resume-personal-detail`（年龄、年限、学历、城市）、`.new-resume-personal-expect`；近期经历是个人信息块后面类名为哈希的兄弟块；底部 `.card-bottom-right button` 是“立即沟通”（永不点击）。卡片上没有指向简历详情的链接，点姓名在新标签页打开详情。
- 简历详情：头部 `.resume-detail-basic-info`（姓名 `h4.name`、`.sep-info`、联系方式 `dl.connect-box`），操作区 `.resume-detail-operation-wrap`（立即沟通、超级聊聊、推荐职位……永不点击），各段 `.resume-detail-job-expectancy-info-wrap`、`.resume-detail-template`（工作、教育、语言、自我评价；附件简历区 `.no-authorization-wrap` 不读）。
- 打招呼语：`.call-worlds-wrap .tabs .tab`（第 5 个是“按职位设置”），通用列表 `.comm-lang-section`，选中的 `.text-radio-active`，原文 `.lang-show-left .text`；“按职位设置”下 `.by-position-setting`（提示 `.by-position-setting-tip`、新增 `.by-position-setting-add-btn`）。
