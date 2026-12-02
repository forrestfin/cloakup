# 猎聘第 3a 批（回复、追聊、索要简历）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让猎聘任务在候选人主动发起的会话里自动回复、追聊、（先人工一次再自动）索要简历，首聊仍关闭，并纳入验证后发布。

**Architecture:** 猎聘写入做成平台适配成员接进现有主循环（收件同步 → Harness 决策 → 执行网关授权 → 占位 → 发送 → 回执核验）。`PlatformAdapter` 增加 `outreach_enabled`／`origin_gate`／`contact_filter` 三个开关，BOSS 取默认值、行为不变；猎聘最后一个任务才把 `writes_enabled` 打开，R1 发布豁免随之失效。

**Tech Stack:** Python 3.12、pytest（异步用例）、node 假 DOM 夹具（`tests/liepin_dom.py`）、Postgres（线上）。

**Spec:** `docs/superpowers/specs/2026-12-01-liepin-batch3a-replies-design.md`（上位：`docs/superpowers/specs/2026-11-28-liepin-sourcing-design.md`；页面事实：`data/analysis/2026-11-30-liepin-page-recon.md` 第 6 节）

## Global Constraints

- CLAUDE.md 全部有效；跟随所在文件的紧凑单行写法，不顺手重排格式；只用 `.venv/bin/python`。
- 每个任务结束：`.venv/bin/python -m pytest tests -q` 全过、`.venv/bin/ruff check .` 干净、一个提交（英文祈使句标题 + 正文写根因与影响，不加署名行）；不提交 `data/`、`.env*`、`.tmp_incident/`、`AGENTS.md` 与他人未入库的 `docs/superpowers/*`。
- **BOSS 行为不变**：任务 1–6 不改任何现有 BOSS 断言；BOSS 适配取三个新开关的默认值（`outreach_enabled=True`、`origin_gate=False`、`contact_filter=False`）。
- 猎聘 `writes_enabled` 在任务 7 之前保持 False；任务 2–6 的猎聘写入代码用替身适配（`writes_enabled=True`）测试。
- 永不点击（登记为禁止目标并有用例）：切换沟通职位、索要手机 `.action-phone`、索要微信 `.action-wechat`、超级聊聊、推荐职位 `.action-recommend`、图片上传、立即沟通。
- 候选人身份不进模型；Harness 载荷不变（约束 7）。代码、正则、提示词不写岗位或行业词（约束 8）。
- 重试、等待用 `pacing.jitter`，有上限；新的暂停／写平台路径写 `logbook.log`（带 `actor`、`reason`）；改 `autopilot.py`／`workbench.py` 事件文字同步 `daily_report.EVENT_RULES` 与 `tests/test_daily_report.py`；需要管理员处理的状态在 `attention.reconcile` 生成待办并在解除后自动关闭。
- 测试名或注释写日期和现场（如“12-01 3a 设计 5.3”）。
- 节奏上限照 12-01 收回后的值（猎聘每小时页面操作 40、整页跳转 6；时段工作日 9:30–12:00、13:30–18:00）。

## Review Focus

1. 管理员手动发起的会话里候选人后来回了消息（最早一条仍是我方、无系统发送记录）→ 仍判 `admin_manual`，不回复（任务 3 用例 `test_admin_started_chat_stays_untouched_after_candidate_replies`）。
2. 输入后、点发送前候选人又发来一条（指纹变化）→ 不点发送、`SendAborted`，不留草稿（任务 2 用例 `test_send_aborts_when_conversation_changes_before_click`）。
3. 点了发送但新出现的我方消息文字与输入不同（平台过滤或截断）→ 不算回执，返回 None，主循环记 `delivery_unknown`、不重发（任务 2 用例 `test_send_without_matching_bubble_is_unknown`）。
4. “新招呼”标签点不开或列表为空 → 本轮不导入新会话、不报页面级问题，已接手会话照常处理（任务 2 用例 `test_new_greeting_tab_missing_imports_nothing`）。
5. 全角数字、空格或横线隔开的手机号、`wx`／“微信号”加字母数字等变体 → 仍拦截（任务 4 用例 `test_contact_variants_are_blocked`）。

---

### Task 0: 上线前摸底（操作任务，无代码）

前置于任务 2。维护方与管理员在 noVNC 操作，`POST /api/platform-probe` 只读采集；猎聘任务先暂停、执行器停下（`/api/runs/<id>/action {"action":"cancel"}` 后用 `browser_open` 重开浏览器）。

- [ ] **Step 1:** 在沟通页点“新招呼”标签，采集；记下标签元素（`ant-im-segmented-item` 及其 `input`）、该标签下的行与“全部”下的行是否同一种结构、行上 `data-tlg-ext` 的键名（不记值）。再点回“全部”。
- [ ] **Step 2:** 打开一个已读会话后，依次试：切到“新招呼”再切回“全部”、勾选再取消“未读”筛选；每次采集，看会话区是否回到“未选中会话”（`.im-ui-pro-chat-header` 消失）。记下第一个有效的办法；都无效则记“无便宜办法”（按设计第 6 节第 1 条接受先已读后回复）。
- [ ] **Step 3:** 若“新招呼”里有候选人发来消息的会话，打开采集一条候选人消息的结构（非 `send` 气泡的类名、已读标记位置）；没有就记“未见”，夹具按合成结构写并标“待核实”。
- [ ] **Step 4:** 结论写进 `data/analysis/2026-11-30-liepin-page-recon.md` 新增第 7 节（不提交），恢复猎聘任务。

### Task 1: 平台开关拆开与平台参数贯通

**Files:**
- Modify: `cloakup/sourcing_platform.py:17`（`PlatformAdapter` 新字段）
- Modify: `cloakup/autopilot.py:1365,1917,2045,2129`、`cloakup/browser_errands.py:689`
- Modify: `cloakup/decision_runtime.py:127,135,201,275,327,380,472`、`cloakup/autopilot.py:269,299,442,789,800,860`
- Modify: `cloakup/boss_requests.py:103,127,145`、`cloakup/boss_resume.py:79,94`、`cloakup/boss_contact_consent.py:78,93`
- Test: `tests/test_sourcing_platform.py`、`tests/test_platform_isolation.py`、`tests/test_decision_runtime.py`

**Interfaces:**
- Produces: `PlatformAdapter.outreach_enabled: bool = True`、`origin_gate: bool = False`、`contact_filter: bool = False`；所有 `can_send(case_id)` 在猎聘岗位上带 `**_env_kw(adapter_for(platform).environment_id)`；`followup.evaluate(case, person, platform=...)`、`reply_target(person, platform)` 在主循环与决策里都传 `case.get('platform') or 'boss'`。

- [ ] **Step 1: 写失败用例**（`tests/test_platform_isolation.py`）
  - `test_outreach_switch_is_separate_from_writes`（12-01 3a 设计 5.1）：替身适配 `writes_enabled=True, outreach_enabled=False` 的平台：账号执行器一轮里 `first_contact` 入口与开聊批次都不进入；`browser_errands.rehearsal_at_safe_point` 照常执行排队的 `outreach_rehearsal`；BOSS 适配 `outreach_enabled is True`。
  - `test_liepin_member_can_send_uses_its_own_environment`：猎聘成员在跑、BOSS 成员暂停时，`decision_runtime.run_conversation` 对猎聘岗位不提前返回（断言调用了 `can_send(case_id, env='liepin:default')`）。
  - `test_followup_and_reply_target_get_the_case_platform`：猎聘岗位上 `sync_and_follow` 调 `followup.evaluate` 与 `reply_target` 时 `platform=='liepin'`。
- [ ] **Step 2:** `.venv/bin/python -m pytest tests/test_platform_isolation.py -q -k "outreach_switch or own_environment or case_platform"` → FAIL。
- [ ] **Step 3: 实现**：新增三个字段；首聊／开聊批次判断改看 `adapter.outreach_enabled`（`writes_enabled and outreach_enabled`），演练判断改为 `adapter.outreach_enabled` 为 False 时可跑；上列 `can_send`／`evaluate`／`reply_target` 调用补平台（BOSS 调用形状不变，`_env_kw` 对 BOSS 返回 `{}`）。
- [ ] **Step 4:** 全量单测与 ruff 通过。
- [ ] **Step 5: 提交** `Separate first contact from writes and pass the platform through`。

### Task 2: 猎聘沟通页写入适配（`liepin_chat`）

**Files:**
- Modify: `cloakup/liepin_chat.py`、`cloakup/liepin_selectors.py`、`cloakup/boss_chat.py`（只加 `importable`）
- Create: `tests/fixtures/liepin/chat_inbound.html`、`tests/fixtures/liepin/chat_greeting_tab.html`（结构取自 12-01 采集与任务 0，文字虚构；合成部分在 `tests/fixtures/liepin/README.md` 标“待核实”）
- Test: `tests/test_liepin_chat.py`

**Interfaces:**
- Consumes: 任务 0 的标签与取消选中结论。
- Produces:
  - `open_menu(session) -> list[dict]`：行新增 `new_greeting: bool`（该会话在“新招呼”标签下）。
  - `importable(case: dict, row: dict) -> bool`：BOSS 为 `case['job']['label'] in row['text']`（照旧）；猎聘为 `row.get('new_greeting') is True`。
  - `read_conversation(...)` 快照新增：每条消息 `direction`（`out`＝带 `im-ui-message-item-send`；`in`；系统提示不计入）、`status`（`read`／`delivered`／`sending`）、`card: bool`（非文字气泡）；快照顶层 `first_direction: 'in'|'out'|None`（已加载的最早一条非系统消息）。
  - `send_once(session, binding, text, before, *, pre_send=None) -> dict | None`：合同同 `boss_chat.send_once`（回执含 `message_id`、`delivery_status`、`status_evidence`）；中途变化抛 `SendAborted`。
  - `release_selection(session) -> bool`：按任务 0 结论取消选中；无办法时什么都不做、返回 False。
  - 只在 `adapter_for('liepin').writes_enabled` 为 True 时解除未读保护；为 False 时保持第 2 批行为。

- [ ] **Step 1: 写失败用例**（替身适配 `writes_enabled=True`）
  - `test_unread_row_opens_when_writes_enabled`／`test_unread_row_still_refused_when_read_only`。
  - `test_snapshot_marks_direction_read_and_first_direction`：`chat_inbound.html` 上第一条 `in`、我方消息 `out` 且 `status=='read'`、`first_direction=='in'`；带 `loadingicon-send` 无 `hide` 的消息 `status=='sending'`。
  - `test_send_types_once_clicks_once_and_returns_receipt`：输入框唯一且为空 → 输入 → 重读核对 → `pre_send` 返回 True → 点 `button.im-ui-basic-send-btn` 一次 → 新出现文字相同、`hide` 的我方气泡 → 回执 `delivery_status in ('delivered','read')`。
  - `test_send_aborts_when_conversation_changes_before_click`（Review Focus 2）。
  - `test_send_without_matching_bubble_is_unknown`（Review Focus 3）：返回 None、发送只点一次。
  - `test_send_refuses_draft_two_editors_or_pre_send_false`：三种情况都 `SendAborted`、不点击。
  - `test_never_click_targets_are_forbidden`：切换沟通职位、`.action-phone`、`.action-wechat`、超级聊聊、`.action-recommend`、图片上传 `input` 作为点击目标一律拒绝。
  - `test_new_greeting_rows_are_flagged`、`test_new_greeting_tab_missing_imports_nothing`（Review Focus 4）：标签不在时所有行 `new_greeting=False`，不抛页面级错误。
  - `test_importable_boss_unchanged_liepin_by_tab`。
  - `test_release_selection_returns_to_no_conversation`（任务 0 有办法时）或 `test_release_selection_is_a_noop_without_a_cheap_way`（无办法时）。
- [ ] **Step 2:** `.venv/bin/python -m pytest tests/test_liepin_chat.py -q` → 新用例 FAIL。
- [ ] **Step 3: 实现**：新定位全部登记在 `liepin_selectors`（发送类标 `use: 'send'`、`never_replace`）；轮询用 `pacing.jitter`，最多 8 次；标签切换计入页面操作预算（点击）。
- [ ] **Step 4:** 全量单测与 ruff 通过。
- [ ] **Step 5: 提交** `Add Liepin chat sending, receipts and new-greeting rows`。

### Task 3: 会话来源闸门

**Files:**
- Modify: `cloakup/autopilot.py:826-860`（导入判断与打开后）
- Modify: `cloakup/daily_report.py`（`EVENT_RULES`）
- Test: `tests/test_platform_isolation.py`（或新建 `tests/test_conversation_origin.py`）、`tests/test_daily_report.py`

**Interfaces:**
- Consumes: `P.chat.importable`、快照 `first_direction`（任务 2）、`PlatformAdapter.origin_gate`（任务 1）。
- Produces: 候选人字段 `conversation_origin: 'candidate'|'system'|'admin_manual'`（判定后不改）；审计 `conversation_origin`（`origin`、`chat_id`）；`admin_manual` 的会话之后不再打开（行排序前跳过）。

- [ ] **Step 1: 写失败用例**（替身适配 `origin_gate=True, writes_enabled=True`）
  - `test_candidate_started_chat_is_taken_over`：`first_direction=='in'` → `conversation_origin=='candidate'`，进入 `run_conversation`。
  - `test_admin_started_chat_stays_untouched_after_candidate_replies`（Review Focus 1，现场：12-01 周先生会话）：`first_direction=='out'`、无 `approval_actor=='automation'` 的发送 → `admin_manual`，不调 `run_conversation`，下一轮不再打开。
  - `test_system_started_chat_is_taken_over`：本机 outbox 有自动化 `first_contact` 已发送 → `system`。
  - `test_unknown_origin_writes_nothing_and_retries_later`：`first_direction is None` → 不写来源、不调决策，审计 `conversation_origin_unknown`。
  - `test_import_uses_platform_importable`：猎聘行 `new_greeting=False` 不导入；BOSS 照旧按岗位名。
  - `test_origin_gate_off_keeps_boss_behaviour`：BOSS 不写 `conversation_origin`。
- [ ] **Step 2:** 运行这些用例 → FAIL。
- [ ] **Step 3: 实现**；处理完会话后若 `P.chat` 有 `release_selection` 就调用（结果只记日志）；事件文字同步 `daily_report.EVENT_RULES`（“管理员手动发起的会话不接手”计入日报）。
- [ ] **Step 4:** 全量单测与 ruff 通过。
- [ ] **Step 5: 提交** `Take over only candidate- and system-started Liepin chats`。

### Task 4: 联系方式拦截

**Files:**
- Create: `cloakup/contact_filter.py`、`tests/test_contact_filter.py`
- Modify: `cloakup/autopilot.py`（`dispatch_reply` 起草后、`authorize_automation` 前）、`cloakup/attention.py`（新待办）、`cloakup/daily_report.py`
- Test: `tests/test_attention.py`、`tests/test_daily_report.py`

**Interfaces:**
- Produces: `contact_filter.find(text: str) -> list[str]`，返回命中类别（`url`、`wechat`、`weibo`、`email`、`phone`），无命中返回 `[]`；候选人字段 `contact_blocked={'at','categories','source_id'}`；待办 kind `contact_blocked`，按 `source_id`（事实／问答标识，无则消息 id）去重；候选人后续成功发出一条消息或管理员关闭即关闭。

- [ ] **Step 1: 写失败用例**
  - `test_contact_variants_are_blocked`（Review Focus 5）：`'加我 wx: abc_123'`、`'１３８ ００１３ ８０００'`、`'138-0013-8000'`、`'h t t p s://x.cn'`、`'a@b.com'`、`'微博@某某'` 都命中；`'5 年以上'`、`'2021.09-2025.09'`、`'薪资面议'` 不命中。
  - `test_blocked_reply_is_not_sent_and_raises_a_todo`（替身适配 `contact_filter=True`）：不调 `send_once`、不写 `operations` 占位、`logbook` 有 `type='contact_blocked'`、`attention.reconcile` 出一条待办，文字不含号码原文。
  - `test_same_fact_only_raises_one_todo`。
  - `test_filter_off_for_boss`。
- [ ] **Step 2:** 运行 → FAIL。
- [ ] **Step 3: 实现**（规则只用通用样式，不写岗位词；全角转半角后再匹配）。
- [ ] **Step 4:** 全量单测与 ruff 通过。
- [ ] **Step 5: 提交** `Block contact details in Liepin messages before sending`。

### Task 5: 猎聘索要简历（人工阶段）

**Files:**
- Create: `cloakup/liepin_requests.py`、`tests/test_liepin_requests.py`
- Modify: `cloakup/liepin_adapter.py`（`requests=liepin_requests`）、`cloakup/decision_runtime.py`（等管理员期间不给文字版索要）、`cloakup/attention.py`
- Test: `tests/test_decision_runtime.py`、`tests/test_attention.py`

**Interfaces:**
- Consumes: 任务 2 的 `read_conversation`；`boss_requests` 的合同。
- Produces:
  - `LIEPIN_ASK_RESUME_AUTO = False`；`ADMIN_PENDING_DAYS = 7`。
  - `async inspect(session) -> dict`：`{'buttons': {'ask_resume': {'enabled': bool}}, 'requests': [], 'cards': []}`（只看 `.action-resume`）。
  - `available(case, person, observed) -> dict`：按钮唯一可点、本会话无索要记录（含 `admin_pending`）、额度允许（沿用 `boss_requests` 同类上限，按平台计）时返回 `{'ask_resume': '…'}`；永不返回交换类。
  - `reconcile(store, case, person, observed) -> None`：出现我方新的非文字消息时把 `admin_pending` 记为 `verified_by_page`（只记录线索）；超过 `ADMIN_PENDING_DAYS` 记 `expired` 并关闭待办。
  - `async execute(manager, job, session, case, person, kind) -> str`：自动开关关时：`ActionLedger.claim`（资源 `candidate:<id>:platform-request`、能力 `ask_resume`）、`platform_actions` 追加 `{'kind':'ask_resume','status':'admin_pending','operation_id':…}`，返回 `'admin_pending'`，**不点击**；自动开关开时抛 `SourcingError('自动索要简历尚未上线', error_level='item', error_code='ask_resume_auto_not_ready')`。
  - 待办 kind `liepin_ask_resume`：标题“请在猎聘会话里点一次‘索要简历’”，正文写“点之前先通知维护方采集页面结构”；`admin_pending` 解除（管理员确认、页面线索或过期）即关闭。
  - `decision_runtime.capabilities`：候选人有 `admin_pending` 时去掉 `ask_resume`、`request_resume`、`invite_resume`。

- [ ] **Step 1: 写失败用例**
  - `test_execute_records_admin_pending_and_never_clicks`（点击计数为 0、占位存在、返回 `'admin_pending'`）。
  - `test_available_offers_only_resume_and_not_twice`。
  - `test_pending_suppresses_text_resume_requests_but_not_answers`。
  - `test_pending_expires_after_seven_days_and_closes_todo`。
  - `test_auto_switch_on_raises_item_error`。
  - `test_attention_todo_opens_and_closes`。
- [ ] **Step 2:** 运行 → FAIL。
- [ ] **Step 3: 实现**；`liepin_requests.py` 加入 `agent_workspace.PLATFORM_RUNTIME_FILES['liepin']`。
- [ ] **Step 4:** 全量单测与 ruff 通过。
- [ ] **Step 5: 提交** `Hand the first Liepin resume request to the admin`。

### Task 6: 卡片类来信转人工

**Files:**
- Modify: `cloakup/autopilot.py`（`sync_and_follow` 打开会话后）、`cloakup/liepin_readonly.py` 中 `resume` 成员的猎聘实现（`is_permission_text` 仍 False、`inspect_permissions` 返回任务 5 的 `inspect` 结果）、`cloakup/attention.py`、`cloakup/daily_report.py`
- Test: `tests/test_platform_isolation.py`、`tests/test_attention.py`

**Interfaces:**
- Consumes: 快照 `card`（任务 2）。
- Produces: 候选人字段 `manual_review={'kind':'card','at':…,'message_id':…}`；有未处理的 `manual_review` 时本轮不调 `run_conversation`；待办 kind `liepin_manual_card`（“请人工查看并下载归档／由顾问处理”），管理员关闭即清除字段并恢复处理。

- [ ] **Step 1: 写失败用例**：`test_inbound_card_holds_the_chat_and_raises_a_todo`、`test_closing_the_todo_resumes_the_chat`、`test_outbound_card_does_not_trigger_review`、`test_first_message_card_still_counts_as_candidate_origin`。
- [ ] **Step 2:** 运行 → FAIL。
- [ ] **Step 3: 实现**。
- [ ] **Step 4:** 全量单测与 ruff 通过。
- [ ] **Step 5: 提交** `Send Liepin card messages to a person instead of replying`。

### Task 7: 打开猎聘写入、纳入发布验收

**Files:**
- Modify: `cloakup/liepin_adapter.py`（`writes_enabled=True, outreach_enabled=False, origin_gate=True, contact_filter=True`，`chat=liepin_chat` 的写入成员替换 `liepin_readonly` 占位）
- Modify: `cloakup/agent_workspace.py:343`（`simulate_bundle` 调 `capabilities(..., platform=...)`；猎聘模拟控件用任务 5 的 `inspect` 形状）、`PLATFORM_RUNTIME_FILES['liepin']`（新增文件）、`SHARED_RUNTIME_FILES`（加 `contact_filter.py`）
- Modify: `CLAUDE.md`（猎聘第 3a 批一段：开关、会话准入、联系方式拦截、索要简历人工阶段、R1 已去掉）
- Test: `tests/test_agent_workspace.py`、`tests/test_platform_isolation.py`、`tests/test_browser_errands.py`

- [ ] **Step 1: 写失败用例**：`test_liepin_is_no_longer_release_exempt`（`release_exempt` 对猎聘任务为 False、启动要求已发布版本）；`test_liepin_simulation_uses_liepin_capabilities`（模拟里没有交换联系方式类能力）；`test_rehearsal_still_runs_with_writes_on`；`test_liepin_first_contact_stays_off`。
- [ ] **Step 2:** 运行 → FAIL。
- [ ] **Step 3: 实现**。
- [ ] **Step 4:** 全量单测与 ruff 通过。
- [ ] **Step 5: 提交** `Turn on Liepin replies and put Liepin under the release gate`。

### Task 8: 上线（操作任务）

- [ ] **Step 1: 只读演练**：把本地 `cloakup/` 拷到容器 `/tmp/newpkg`（`chmod -R a+rX`），脚本放 `.tmp_incident/`：对线上猎聘会话列出每条的来源判定（周先生、盛女士、李女士应为 `admin_manual` 或不在“新招呼”）、会被接手的会话、Harness 将发出的回复原文（只算不发）。结果交管理员确认原文。
- [ ] **Step 2:** 管理员确认猎聘场景模板草稿并保存 → 重建（`scripts/docker_up.py --reuse-runtime`）→ 猎聘任务草案 → `test`（mode=validate，9 个场景）→ `publish`；BOSS 同样重新验收发布（冷静期 12-02 0 点后由管理员恢复）。
- [ ] **Step 3:** 管理员恢复猎聘任务；第一天看 `data/logs/`：回执、`delivery_unknown`、风险提示、页面操作预算、待办。
- [ ] **Step 4:** 第一次 `liepin_ask_resume` 待办出现时：管理员点之前通知维护方，按 5.6 采集点前点后结构；自动阶段另起计划。
